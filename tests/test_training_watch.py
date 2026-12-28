"""Offline scheduler tests. All requests use an in-memory HTTP transport."""

from contextlib import redirect_stdout, closing, nullcontext
from io import StringIO
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

import httpx

import training_queue as queue
import training_watch as watch
from sample_data import demo_config


class Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        tty = patch("sys.stdin.isatty", return_value=False)
        tty.start()
        self.addCleanup(tty.stop)
        env_file = patch.object(watch, "ENV_FILE", self.root / ".env")
        env_file.start()
        self.addCleanup(env_file.stop)
        self.config = demo_config()
        config_file = self.root / "test-config.json"
        config_file.write_text(json.dumps(self.config))
        local_config = patch.object(watch, "LOCAL_CONFIG", config_file)
        local_config.start()
        self.addCleanup(local_config.stop)
        (self.root / "train.sh").write_text("echo example")
        self.path = self.root / "队列.json"
        self.path.write_text("[]")
        self.actor = str(uuid4())
        self.rows = {}
        self.done = set()
        self.include_finished_in_default = False
        self.hidden = set()
        self.attempts = []
        self.previews = []
        self.peak = 0
        self.mode = ""
        self.responses = []
        self.out = StringIO()
        self.enter_output = redirect_stdout(self.out)
        self.enter_output.__enter__()
        self.addCleanup(self.enter_output.__exit__, None, None, None)
        self.dbfile = self.root / "requests.sqlite3"
        self.db = queue.open_journal(self.dbfile)
        self.addCleanup(self.db.close)
        self.client = httpx.Client(base_url="https://test.invalid",
                                   headers={"X-Learning-Expected-Actor": self.actor},
                                   transport=httpx.MockTransport(self.handle))
        self.addCleanup(self.client.close)
        self.api = queue.QueueAPI(self.client, {"id": self.actor})
        self.w = watch.Watcher(self.api, self.db, 2)
        self.jobs = self.make_jobs("A", "B", "C", "D")

    def make_jobs(self, *names):
        rows = [{"name": x, "command": "private-command " + x} for x in names]
        return watch.tasks_from(rows, self.root, self.config)

    def put(self, name, state="PENDING", uid=None, actor=None):
        uid = uid or str(uuid4())
        self.rows[uid] = {"id": uid, "created_by": actor or self.actor,
                          "state": state, "spec": {"name": name}, "remote_id": "train-" + name}
        return uid

    def finish(self, uid, state="SUCCEEDED"):
        self.rows[uid]["state"] = state
        self.done.add(uid)

    def handle(self, req):
        self.assertEqual(req.headers["X-Learning-Expected-Actor"], self.actor)
        path = req.url.path
        if path == "/auth/me":
            return httpx.Response(200, json={"id": self.actor})
        if path == "/api/foundation/actions":
            return httpx.Response(200, json={
                "owner": "learning-platform", "subject": self.actor,
                "schema_version": "platform-foundation-actions/v1",
                "actions": [{"action_id": "learning:cos-training.start", "eligible": True}],
            })
        if req.method == "GET":
            self.assertEqual(path, queue.JOBS)
            q = req.url.params
            self.assertEqual("false", q["all_submitters"])
            self.assertEqual("true", q["summary_only"])
            if self.responses:
                item = self.responses.pop(0)
                if item is not None:
                    return item
            finished = q["finished"] == "true"
            rows = [row for uid, row in self.rows.items() if uid not in self.hidden
                    and ((uid in self.done) == finished or (self.include_finished_in_default and not finished))
                    and row["created_by"] == self.actor
                    and ("job_id" not in q or uid == q["job_id"])
                    and q.get("name", "") in row["spec"]["name"]]
            start, limit = int(q["skip"]), int(q["limit"])
            return httpx.Response(200, json=rows[start:start+limit],
                                  headers={"X-Total-Count": str(len(rows))})
        self.assertEqual(req.method, "POST")
        spec = json.loads(req.content)
        name = spec["name"]
        if path == queue.PREVIEW:
            self.previews.append(name)
            if self.mode == "manual_race":
                self.put("from-web", "RUNNING")
            if self.mode == "bad_preview":
                return httpx.Response(422, text="private-body")
            return httpx.Response(200, json={
                "payload": {"Name": name, "TrainingMode": spec["training_mode"],
                            "ResourceGroupId": spec["resource_group_id"],
                            "ResourceConfigInfos": [{"GpuType": spec["gpu_type"]}]},
                "totals": {k: spec[k] for k in ("nodes", "cpu", "gpu", "memory_gb")},
                "capacity": {"status": "unknown" if self.mode == "unknown" else "insufficient",
                             "matching_nodes": 0}})
        self.assertTrue(path.startswith(queue.JOBS + "/"))
        uid = path.split("/")[-1]
        self.attempts.append((name, uid))
        if self.mode == "lost_before":
            raise httpx.ReadTimeout("private URL")
        self.assertNotIn(uid, self.rows)
        self.put(name, "QUEUED", uid)
        self.peak = max(self.peak, sum(row["created_by"] == self.actor and u not in self.done
                                       for u, row in self.rows.items()))
        if self.mode in {"lag", "lag_timeout"}:
            self.hidden.add(uid)
        if self.mode in {"lost_after", "lag_timeout"}:
            raise httpx.ReadTimeout("private URL")
        return httpx.Response(201, json=self.rows[uid])

    def names(self):
        return [n for n, _ in self.attempts]

    def test_fill_two_then_one_per_finish_in_order(self):
        self.w.tick(self.jobs)
        self.assertEqual(self.names(), ["A", "B"])
        for _, uid in self.attempts:
            self.rows[uid]["state"] = "RUNNING"
        for _ in range(3):
            self.w.tick(self.jobs)
        self.assertEqual(self.previews, ["A", "B"])
        self.finish(self.attempts[0][1], "FAILED")
        self.w.tick(self.jobs)
        self.assertEqual(self.names(), ["A", "B", "C"])
        self.finish(self.attempts[1][1], "STOPPED")
        self.w.tick(self.jobs)
        self.assertEqual(self.names(), list(self.jobs))
        self.assertEqual(self.peak, 2)
        self.assertNotIn("private-command", self.out.getvalue())

    def test_all_own_nonterminal_rows_consume_slots_even_with_unknown_states(self):
        running = self.put("running", " running ")
        expected = {running}
        for state in ("PENDING", "QUEUED", "SUBMISSION_UNKNOWN", "STARTING", "SCHEDULING",
                      "STOPPING", "UNKNOWN", "NEW_STATE", "NOT_RUNNING", "CANCELLING",
                      "STOP_FAILED", "排队中", "启动中"):
            expected.add(self.put("web-" + state, state))
        self.put("another-person", "RUNNING", actor=str(uuid4()))
        self.put("previous", "SUCCEED")
        active, _ = self.w.snapshot()
        self.assertEqual(set(active), expected)
        self.w.tick(self.jobs)
        self.assertFalse(self.previews)
        self.assertFalse(self.attempts)

    def test_wait_for_a_free_slot_among_historical_jobs(self):
        self.include_finished_in_default = True
        for i in range(10):
            self.finish(self.put(f"failed-{i}"), "FAILED")
        self.finish(self.put("stopped"), "STOPPED")
        self.finish(self.put("previous"), "SUCCEED")
        self.assertTrue(watch.is_terminal(" succeed "))
        manual = self.put("manual", "RUNNING")
        jobs = self.make_jobs("job-a", "job-b")
        self.assertEqual(len(watch.account_jobs(self.api)), 13)
        self.w.tick(jobs)
        self.assertEqual(self.names(), ["job-a"])
        self.assertIn("云端占用 1/2（RUNNING × 1），可补位 1 个，本地待提交 2 项", self.out.getvalue())
        self.assertNotIn("SUCCEED × 1", self.out.getvalue())
        for state in ("QUEUED", "QUEUED", "PENDING", "STARTING", "RUNNING"):
            self.rows[self.attempts[0][1]]["state"] = state
            self.w.tick(jobs)
        self.assertIn("云端占用 2/2（QUEUED × 1、RUNNING × 1），可补位 0 个，本地待提交 1 项",
                      self.out.getvalue())
        self.assertEqual(self.names(), ["job-a"])
        self.assertEqual(self.previews, ["job-a"])
        self.finish(manual, "SUCCEED")
        self.w.tick(jobs)
        self.assertEqual(self.names(), list(jobs))
        self.assertEqual(self.peak, 2)

    def test_queued_job_releases_only_when_it_ends(self):
        self.put("web", "RUNNING")
        jobs = self.make_jobs("Sample", "Example")
        self.w.tick(jobs)
        self.w.tick(jobs)
        self.assertEqual(self.names(), ["Sample"])
        self.finish(self.attempts[0][1], "FAILED")
        self.w.tick(jobs)
        self.assertEqual(self.names(), ["Sample", "Example"])
        self.assertEqual(self.peak, 2)

    def test_thirteen_terminal_rows_in_personal_list_do_not_block_two_jobs(self):
        self.include_finished_in_default = True
        states = ["FAILED"] * 8 + ["SUCCEEDED", "STOPPED", " cancelled ", "CANCELED", "COMPLETED"]
        for i, state in enumerate(states):
            self.finish(self.put(f"old-{i}"), state)
        jobs = self.make_jobs("job-a", "job-b")
        self.w.tick(jobs)
        self.assertEqual(self.names(), list(jobs))
        self.assertIn("云端占用 0/2，可补位 2 个", self.out.getvalue())
        self.w.tick(jobs)
        self.assertEqual(self.peak, 2)
        self.assertIn("云端占用 2/2（QUEUED × 2），可补位 0 个，本地待提交 0 项", self.out.getvalue())
        self.assertEqual(len(self.attempts), 2)

    def test_explicit_terminal_variants_release_slots(self):
        for state in (" SUCCEED ", "succeeded", "success", "completed", "FINISHED", "FAILED",
                      "STOPPED", "cancelled", "CANCELED", "TERMINATED", "ABORTED", "TIMED_OUT",
                      "ExecuteFailed", "执行失败", "训练失败", "训练完成", "已完成", "已停止", "已取消"):
            self.put("old-" + state, state)
        self.assertFalse(self.w.snapshot()[0])

    def test_mixed_history_and_unconfirmed_names_still_block_duplicate_jobs(self):
        self.include_finished_in_default = True
        self.finish(self.put("A"), "SUCCEED")
        self.put("B", "SUBMISSION_UNKNOWN")
        self.w.tick(self.jobs)
        self.assertEqual(self.names(), ["C"])
        self.assertIn("云端占用 1/2", self.out.getvalue())
        self.assertIn("A 在平台已有同名任务", self.out.getvalue())
        self.assertIn("B 在平台已有同名任务", self.out.getvalue())

    def test_twelve_ended_one_queued_leave_one_slot_open(self):
        self.include_finished_in_default = True
        for i in range(12):
            self.finish(self.put(f"old-{i}"), "FAILED")
        queued = self.put("web", "QUEUED")
        self.w.tick(self.jobs)
        self.assertEqual(self.names(), ["A"])
        self.assertIn("云端占用 1/2（QUEUED × 1），可补位 1 个", self.out.getvalue())
        self.finish(queued, "STOPPED")
        self.w.tick(self.jobs)
        self.assertEqual(self.names(), ["A", "B"])
        self.w.tick(self.jobs)
        self.assertEqual(len(self.attempts), 2)
        self.assertEqual(self.peak, 2)

    def test_terminal_receipt_seen_in_default_list_survives_disappearance_and_restart(self):
        self.include_finished_in_default = True
        uid = queue.reserve(self.db, self.actor, self.jobs["A"])
        self.finish(self.put("A", uid=uid), "FAILED")
        active, saved = self.w.snapshot()
        self.assertEqual(active, {})
        self.assertEqual(saved["A"]["state"], "FAILED")
        self.assertEqual(saved["A"]["completed"], uid)
        self.hidden.add(uid)
        with closing(queue.open_journal(self.dbfile)) as db:
            watch.Watcher(self.api, db, 2).tick(self.jobs)
        self.assertEqual(self.names(), ["B", "C"])

    def test_failure_and_no_receipt_skip_and_leave_both_slots_available(self):
        uid = queue.reserve(self.db, self.actor, self.jobs["A"])
        queue.remember(self.db, {"id":uid, "state":"FAILED", "remote_id":"train-old"})
        queue.reserve(self.db, self.actor, self.jobs["B"])
        self.w.tick(self.jobs)
        self.assertEqual(self.names(), ["C", "D"])
        self.assertIn("云端占用 0/2，可补位 2 个，本地待提交 2 项", self.out.getvalue())
        self.assertNotIn("按原请求编号重试", self.out.getvalue())
        self.assertNotIn("待核对", self.out.getvalue())

    def test_check_is_read_only_and_shows_occupancy_across_pages(self):
        self.include_finished_in_default = True
        for i in range(104):
            self.finish(self.put(f"old-{i}"), "FAILED")
        self.put("manual", "NEW_SERVER_STATE")
        self.put("running", "RUNNING")
        lines = "\n".join(watch.preview_lines(self.api, self.make_jobs("A"), journal=self.dbfile))
        self.assertIn("云端占用 2/2（NEW_SERVER_STATE × 1、RUNNING × 1），可补位 0 个", lines)
        self.assertIn("NEW_SERVER_STATE × 1", lines)
        self.assertIn("RUNNING × 1", lines)
        self.assertNotIn("FAILED", lines)
        self.assertFalse(self.attempts)
        self.w.tick(self.jobs)
        self.assertFalse(self.attempts)

    def test_monitor_status_from_snapshots_and_new_receipts(self):
        monitor = watch.MenuMonitor()
        watcher = watch.Watcher(self.api, self.db, 2, on_active=monitor.record_cloud)
        self.put("manual", "RUNNING")
        self.finish(self.put("previous"), "SUCCEED")
        self.assertIsNone(monitor.cloud)
        watcher.tick(self.make_jobs("new"))
        self.assertEqual(monitor.cloud[1:], (1, 1, 0))
        self.assertEqual(self.names(), ["new"])
        self.finish(self.attempts[0][1], "FAILED")
        watcher.tick({})
        self.assertEqual(monitor.cloud[1:], (1, 0, 0))

    def test_activity_reports_confirmed_submissions_and_terminal_states_once(self):
        activity = watch.ActivityFeed()
        monitor = watch.MenuMonitor(activity=activity)
        watcher = watch.Watcher(self.api, self.db, 2,
                                on_active=lambda rows: monitor.reconcile(self.api, rows),
                                on_submission=monitor.record_submission)
        watcher.tick(self.make_jobs("A"))
        first = self.attempts[0][1]
        messages = [message for _, message, _ in activity.snapshot()[1]]
        self.assertEqual(messages, ["训练已提交  A"])
        self.finish(first, "SUCCEED")
        watcher.tick({})
        watcher.tick({})
        messages = [message for _, message, _ in activity.snapshot()[1]]
        self.assertEqual(messages, ["训练完成  A", "训练已提交  A"])

        watcher.tick(self.make_jobs("B"))
        second = self.attempts[-1][1]
        self.finish(second, "FAILED")
        watcher.tick({})
        messages = [message for _, message, _ in activity.snapshot()[1]]
        self.assertEqual(messages[:2], ["训练失败  B", "训练已提交  B"])

    def test_missing_task_is_not_reported_finished_until_platform_confirms(self):
        uid = self.put("external", "RUNNING")
        activity = watch.ActivityFeed()
        monitor = watch.MenuMonitor(activity=activity)
        monitor.reconcile(self.api, watch.account_jobs(self.api).values())
        self.assertEqual(activity.snapshot()[1], ())
        self.hidden.add(uid)
        monitor.reconcile(self.api, watch.account_jobs(self.api).values())
        self.assertEqual(activity.snapshot()[1], ())
        self.hidden.remove(uid)
        self.finish(uid, "FAILED")
        monitor.reconcile(self.api, watch.account_jobs(self.api).values())
        self.assertEqual([event[1] for event in activity.snapshot()[1]], ["训练失败  external"])

    def test_new_task_that_fails_between_snapshots_is_reported_once(self):
        old = self.put("old", "RUNNING")
        self.finish(old, "SUCCEED")
        activity = watch.ActivityFeed()
        monitor = watch.MenuMonitor(activity=activity, history_interval=0)
        monitor.reconcile(self.api, watch.account_jobs(self.api).values())
        self.assertEqual(activity.snapshot()[1], ())
        fast = self.put("fast", "RUNNING")
        self.finish(fast, "FAILED")
        monitor.reconcile(self.api, watch.account_jobs(self.api).values())
        monitor.reconcile(self.api, watch.account_jobs(self.api).values())
        self.assertEqual([event[1] for event in activity.snapshot()[1]], ["训练失败  fast"])

    def test_stale_running_snapshot_does_not_report_completion_before_submission(self):
        activity = watch.ActivityFeed()
        monitor = watch.MenuMonitor(activity=activity, history_interval=0)
        monitor.reconcile(self.api, [])
        uid = self.put("short", "RUNNING")
        stale = dict(id=uid, name="short", state="RUNNING")
        self.finish(uid, "FAILED")
        monitor.reconcile(self.api, [stale])
        self.assertEqual([event[1] for event in activity.snapshot()[1]], ["训练已提交  short"])
        monitor.reconcile(self.api, [])
        self.assertEqual([event[1] for event in activity.snapshot()[1]],
                         ["训练失败  short", "训练已提交  short"])

    def test_history_lookup_failure_does_not_stop_submission(self):
        activity = watch.ActivityFeed()
        monitor = watch.MenuMonitor(activity=activity)
        watcher = watch.Watcher(self.api, self.db, 2,
                                on_active=lambda rows: monitor.reconcile(self.api, rows),
                                on_submission=monitor.record_submission)
        original = self.api.jobs

        def jobs(**filters):
            if filters.get("finished") and not filters.get("name") and not filters.get("job_id"):
                raise httpx.ReadTimeout("private URL")
            return original(**filters)

        with patch.object(self.api, "jobs", side_effect=jobs):
            watcher.tick(self.make_jobs("A"))
        self.assertEqual(self.names(), ["A"])
        messages = [event[1] for event in activity.snapshot()[1]]
        self.assertIn("训练已提交  A", messages)
        self.assertEqual(sum("历史任务查询失败" in message for message in messages), 1)
        self.assertNotIn("private URL", str(messages))

    def test_preview_ignores_missing_receipt_and_counts_it_once_when_returned(self):
        self.put("manual", "RUNNING")
        uid = queue.reserve(self.db, self.actor, self.jobs["A"])
        queue.reserve(self.db, "someone-else", self.jobs["B"])
        def preview():
            return "\n".join(watch.preview_lines(self.api, {}, journal=self.dbfile))
        lines = preview()
        self.assertIn("云端占用 1/2（RUNNING × 1），可补位 1 个", lines)
        self.assertNotIn("预留", lines)
        self.assertNotIn(uid, lines)
        self.assertFalse(self.attempts)
        self.put("A", "QUEUED", uid)
        self.assertIn("云端占用 2/2（QUEUED × 1、RUNNING × 1），可补位 0 个", preview())
        self.finish(uid, "SUCCEED")
        self.assertIn("云端占用 1/2（RUNNING × 1），可补位 1 个", preview())
        self.assertIsNone(self.db.execute("SELECT state FROM requests WHERE id=?", (uid,)).fetchone()[0])

    def test_history_lookup_counts_pending_and_caches_succeed(self):
        uid = queue.reserve(self.db, self.actor, self.jobs["A"])
        self.finish(self.put("A", uid=uid), "PENDING")
        active, saved = self.w.snapshot()
        self.assertIn(uid, active)
        self.assertIsNone(saved["A"]["completed"])
        self.rows[uid]["state"] = "RUNNING"
        self.assertIn(uid, self.w.snapshot()[0])
        self.rows[uid]["state"] = "SUCCEED"
        active, saved = self.w.snapshot()
        self.assertNotIn(uid, active)
        self.assertEqual(saved["A"]["completed"], uid)

    def test_manual_during_preview_is_counted(self):
        self.mode = "manual_race"
        self.put("initial", "RUNNING")
        self.w.tick(self.jobs)
        self.assertFalse(self.attempts)
        self.assertEqual(self.previews, ["A"])

    def test_name_checks_distinguish_exact_and_substring(self):
        self.finish(self.put("A"))
        self.put("B", "RUNNING")
        self.finish(self.put("C-more"))
        self.w.tick(self.jobs)
        self.assertEqual(self.names(), ["C"])

    def test_restart_changed_name_digest_and_old_journal(self):
        uid = queue.reserve(self.db, self.actor, self.jobs["A"])
        self.put("A", uid=uid)
        self.finish(uid)
        self.w.tick(self.jobs)
        self.assertEqual(self.names(), ["B", "C"])
        self.jobs["A"]["command"] = "edited"
        with closing(queue.open_journal(self.dbfile)) as db:
            restarted = watch.Watcher(self.api, db, 2)
            self.finish(self.attempts[0][1])
            restarted.tick(self.jobs)
        self.assertEqual(self.names(), ["B", "C", "D"])
        self.assertIn("配置已变", self.out.getvalue())

    def test_missing_platform_rows_do_not_reserve_slots_or_repeat_acknowledged_jobs(self):
        self.mode = "lag"
        self.w.tick(self.jobs)
        self.assertEqual(self.names(), ["A", "B"])
        self.assertFalse(self.w.snapshot()[0])
        self.mode = ""
        for _, uid in self.attempts:
            self.finish(uid, "SUCCEED")
        with closing(queue.open_journal(self.dbfile)) as db:
            w = watch.Watcher(self.api, db, 2)
            w.tick(self.jobs)
            self.assertEqual(self.names(), ["A", "B", "C", "D"])
            self.hidden.clear()
            w.tick(self.jobs)
            self.assertEqual(self.names(), ["A", "B", "C", "D"])
            self.assertEqual(self.peak, 2)

    def test_timeout_after_accepted_is_reconciled(self):
        self.mode = "lost_after"
        self.w.tick(self.jobs)
        self.w.tick(self.jobs)
        self.assertEqual(self.names(), ["A", "B"])
        self.assertEqual(self.peak, 2)

    def test_uncertain_never_reposted_when_eventually_found(self):
        self.mode = "lag_timeout"
        with self.assertRaises(watch.TrainingError):
            self.w.tick(self.jobs)
        self.mode = ""
        self.hidden.clear()
        self.w.tick(self.jobs)
        self.assertEqual(self.names(), ["A", "B"])
        self.w.tick(self.jobs)
        with self.assertRaises(watch.TrainingError):
            self.w.tick(self.jobs, retry="A")
        self.assertEqual(self.names(), ["A", "B"])
        self.assertEqual(self.peak, 2)

    def test_no_receipt_skipped_after_restart_and_removed_from_ready(self):
        name = "job-b"
        self.path.write_text(json.dumps([{"name":name, "command":"echo test"}]))
        jobs = watch.read_tasks(self.path, self.config)
        uid = queue.reserve(self.db, self.actor, jobs[name])
        self.finish(self.put("job-a"), "SUCCEED")
        self.include_finished_in_default = True
        args = SimpleNamespace(status=False, check=False, submit=True, once=True, retry_unconfirmed=None)
        for _ in range(3):
            watch.run(self.api, self.path, self.config, args, self.dbfile)
        self.assertFalse(self.attempts)
        self.assertFalse(self.previews)
        self.assertEqual(watch.local_rows(self.path), [])
        self.assertIn("云端占用 0/2，可补位 2 个，本地待提交 0 项", self.out.getvalue())
        self.assertEqual(self.db.execute("SELECT id FROM requests").fetchone()[0], uid)

    def test_timeout_never_retries_even_after_a_slot_becomes_available(self):
        jobs = self.make_jobs("A")
        self.mode = "lost_before"
        with self.assertRaises(watch.TrainingError):
            self.w.tick(jobs)
        self.mode = ""
        self.put("web", "RUNNING")
        queued = self.put("Sample", "QUEUED")
        self.w.tick(jobs)
        self.finish(queued, "FAILED")
        self.w.tick(jobs)
        self.w.tick(jobs)
        self.assertEqual(self.names(), ["A"])
        self.assertIn("可补位 1 个，本地待提交 0 项", self.out.getvalue())

    def test_missing_id_but_same_name_in_history_or_active_list_is_not_retried(self):
        jobs = self.make_jobs("A", "B")
        for spec in jobs.values():
            queue.reserve(self.db, self.actor, spec)
        self.put("A", "PENDING")
        self.finish(self.put("B"), "FAILED")
        self.w.tick(jobs)
        self.assertFalse(self.attempts)

    def test_matching_record_arrives_during_retry_preview(self):
        jobs = self.make_jobs("A")
        uid = queue.reserve(self.db, self.actor, jobs["A"])
        preview = self.api.preview
        def arrive(spec):
            self.put("A", "PENDING", uid)
            return preview(spec)
        with patch.object(self.api, "preview", side_effect=arrive):
            self.w.tick(jobs, retry="A")
        self.assertFalse(self.attempts)
        self.assertEqual(self.w.snapshot()[1]["A"]["state"], "PENDING")

    def test_retry_skips_changed_payload_and_removed_entry(self):
        jobs = self.make_jobs("A", "B")
        for spec in jobs.values():
            queue.reserve(self.db, self.actor, spec)
        jobs.pop("A")
        jobs["B"]["command"] += " --changed"
        self.w.tick(jobs)
        self.assertFalse(self.attempts)
        self.assertFalse(self.previews)
        self.assertIn("配置已变", self.out.getvalue())
        self.assertIn("云端占用 0/2，可补位 2 个", self.out.getvalue())

    def test_retry_requires_successful_complete_lookup_and_current_auth(self):
        jobs = self.make_jobs("A")
        uid = queue.reserve(self.db, self.actor, jobs["A"])
        for err in (httpx.Response(401), httpx.Response(503),
                    httpx.Response(200, json=[], headers={"X-Total-Count": "1"})):
            self.responses.extend([None, err])
            with self.assertRaises(watch.TrainingError):
                self.w.tick(jobs, retry="A")
            self.assertFalse(self.attempts)
        self.w.tick(jobs, retry="A")
        self.assertEqual(self.attempts, [("A", uid)])

    def expiring_menu(self):
        env = self.root / ".env"
        env.write_text("LEARNING_USERNAME=demo\nLEARNING_PASSWORD=dummy\n")
        self.path.write_text(json.dumps({"待提交": [{"name": n, "command": "echo test"} for n in ("A", "B")],
                                         "待确认": [{"name": "C", "command": "echo draft"}]}))
        app = watch.QueueMenu(self.path, self.config, "demo", fullscreen=True, env_file=env)
        self.addCleanup(app.close)
        app.api = self.api
        return app, queue.QueueAPI(self.client, {"id": self.actor, "username": "demo"})

    def test_worker_resumes_with_new_occupancy_and_only_ready_tasks(self):
        app, fresh = self.expiring_menu()
        self.responses.append(httpx.Response(401))
        processed = threading.Event()
        original = watch.remove_ready

        def done(*args):
            result = original(*args)
            processed.set()
            return result

        def renew(*args, **kwargs):
            self.put("manual", "QUEUED")
            return nullcontext(fresh)

        with (patch.object(watch, "JOURNAL", self.dbfile),
              patch.object(watch, "remove_ready", side_effect=done),
              patch.object(queue.QueueAPI, "login", side_effect=renew) as login):
            app.online("start")
            self.assertTrue(processed.wait(3))
            with app.monitor.guard:
                self.assertTrue(app.monitor.running)
                self.assertIs(app.api, fresh)
                self.assertEqual(self.names(), ["A"])
                self.assertEqual(self.peak, 2)
                self.assertEqual(app.monitor.cloud[1:], (0, 2, 0))
                self.assertEqual(list(watch.read_tasks(self.path, self.config)), ["B"])
                self.assertEqual([r["name"] for r in app.rows() if r.get("_draft")], ["C"])
            app.monitor.stop()
            login.assert_called_once()
        self.assertIn("已自动重新登录", str(app.events))
        self.assertNotIn("dummy", str(app.events))

    def test_auth_lost_in_post_reconciles_original_id_without_a_second_post(self):
        app, fresh = self.expiring_menu()
        original = self.api.start
        self.put("manual", "RUNNING")

        def accepted_then_expired(uid, spec):
            original(uid, spec)
            raise watch.TrainingHTTPError(401, "expired")

        with (patch.object(self.api, "start", side_effect=accepted_then_expired),
              patch.object(queue.QueueAPI, "login", return_value=nullcontext(fresh)) as login,
              self.assertRaises(StopIteration)):
            watch.poll(self.w, self.path, self.config, session=app.session,
                       sleep=lambda _: next(iter(())))
        login.assert_called_once()
        self.assertEqual(self.names(), ["A"])
        row = self.db.execute("SELECT id,state FROM requests WHERE name='A'").fetchone()
        self.assertEqual((row["id"], row["state"]), (self.attempts[0][1], "QUEUED"))
        self.assertEqual(list(watch.read_tasks(self.path, self.config)), ["B"])

    def test_unrecorded_401_post_is_not_resent_even_if_slots_remain(self):
        app, fresh = self.expiring_menu()
        with (patch.object(self.api, "start", side_effect=watch.TrainingHTTPError(401, "expired")) as start,
              patch.object(queue.QueueAPI, "login", return_value=nullcontext(fresh)),
              self.assertRaises(StopIteration)):
            watch.poll(self.w, self.path, self.config, session=app.session,
                       sleep=lambda _: next(iter(())))
        start.assert_called_once()
        self.assertEqual(self.names(), ["B"])
        self.assertEqual(list(watch.read_tasks(self.path, self.config)), [])
        self.assertIn("不自动重发", self.out.getvalue())

    def test_manual_pause_during_login_wins_over_recovery(self):
        app, fresh = self.expiring_menu()
        self.responses.append(httpx.Response(401))

        def paused(*args, **kwargs):
            app.monitor.stop_event.set()
            return nullcontext(fresh)

        with patch.object(queue.QueueAPI, "login", side_effect=paused):
            watch.poll(self.w, self.path, self.config, control=app.monitor, session=app.session)
        self.assertFalse(self.attempts)
        self.assertEqual(list(watch.read_tasks(self.path, self.config)), ["A", "B"])

    def test_rejected_relogin_stops_worker_preserving_ready_and_drafts(self):
        app, _ = self.expiring_menu()
        original = self.path.read_bytes()
        self.responses.append(httpx.Response(401))
        with (patch.object(watch, "JOURNAL", self.dbfile),
              patch.object(queue.QueueAPI, "login", side_effect=watch.TrainingHTTPError(401, "denied")) as login):
            app.online("start")
            self.assertTrue(app.monitor.expired.wait(3))
            app.monitor.thread.join(2)
            self.assertFalse(app.monitor.running)
            login.assert_called_once()
        self.assertIn("自动补位已停止", app.monitor.failure)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse(self.attempts)

    def test_unauthorized_post_stops_poll_and_login_does_not_resend(self):
        self.path.write_text('[{"name":"first","command":"echo test"}]')
        with patch.object(self.api, "start", side_effect=watch.TrainingHTTPError(401, "登录过期")):
            with self.assertRaises(watch.TrainingHTTPError) as caught:
                watch.poll(self.w, self.path, self.config, sleep=lambda _: self.fail("认证失败后不应轮询"))
        self.assertEqual(caught.exception.status_code, 401)
        uid = self.db.execute("SELECT id FROM requests WHERE name='first'").fetchone()[0]
        watch.Watcher(self.api, self.db, 2).tick(watch.read_tasks(self.path, self.config))
        self.assertFalse(self.attempts)
        self.assertEqual(self.db.execute("SELECT id FROM requests").fetchone()[0], uid)

    def test_explicit_retry_sends_only_original_uuid(self):
        self.put("other", "RUNNING")
        self.mode = "lost_before"
        with self.assertRaises(watch.TrainingError):
            self.w.tick(self.jobs)
        self.mode = ""
        self.w.tick(self.jobs, status=True)
        self.assertEqual(len(self.attempts), 1)
        self.w.tick(self.jobs, retry="A")
        self.assertEqual(self.names(), ["A", "A"])
        self.assertEqual(*self.attempts)
        self.assertEqual(self.peak, 2)

    def test_retry_cannot_bypass_two_other_slots(self):
        queue.reserve(self.db, self.actor, self.jobs["A"])
        self.put("other", "RUNNING")
        self.put("another", "QUEUED")
        self.w.tick(self.jobs)
        self.assertIn("云端占用 2/2（QUEUED × 1、RUNNING × 1），可补位 0 个",
                      self.out.getvalue())
        self.assertNotIn("3/2", self.out.getvalue())
        with self.assertRaisesRegex(watch.TrainingError, "没有可用名额"):
            self.w.tick(self.jobs, retry="A")
        self.assertFalse(self.attempts)

    def test_only_read_or_preview(self):
        for mode in ("check", "status"):
            args = SimpleNamespace(check=mode == "check", status=mode == "status", submit=False)
            watch.add_task(self.path, self.config, mode, "echo hello")
            watch.run(self.api, self.path, self.config, args, self.dbfile)
        self.assertEqual(self.previews, ["check"])
        self.assertFalse(self.attempts)

    def test_invalid_preview_or_data_blocks(self):
        for mode in ("bad_preview", "unknown"):
            self.mode = mode
            with self.assertRaises(watch.TrainingError):
                self.w.tick(self.jobs)
        self.assertFalse(self.attempts)
        self.assertNotIn("private-body", self.out.getvalue())
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 0)

    def test_bad_page_or_wrong_actor_fails_closed(self):
        foreign = self.rows[self.put("other", actor="foreign")]
        for rows in ([], [foreign]):
            self.responses.append(httpx.Response(200, json=rows, headers={"X-Total-Count": "1"}))
            with self.assertRaises(watch.TrainingError):
                self.w.tick(self.jobs)
        self.assertFalse(self.attempts)

    def test_multiple_pages(self):
        for i in range(108):
            self.put(f"manual-{i}", "RUNNING" if i >= 106 else "PENDING")
        self.assertEqual(len(watch.account_jobs(self.api)), 108)
        self.w.tick(self.jobs)
        self.assertFalse(self.previews)

    def test_file_lock_and_single_slot(self):
        lock = self.root / "worker.lock"
        with watch.file_lock(lock, "busy"):
            with self.assertRaises(watch.TrainingError), watch.file_lock(lock, "busy"):
                self.fail("lock failure")
        with watch.file_lock(lock, "busy"):
            w = watch.Watcher(self.api, self.db, 1)
            w.tick(self.jobs)
            self.rows[self.attempts[0][1]]["state"] = "RUNNING"
            w.tick(self.jobs)
        self.assertEqual(self.names(), ["A"])

    def test_live_add_and_backoff_without_login_loop(self):
        delays = []
        self.responses.append(httpx.Response(503))
        def update(delay):
            delays.append(delay)
            if len(delays) == 1:
                watch.add_task(self.path, self.config, "A", "echo test", draft=False)
            elif len(delays) == 2:
                watch.add_task(self.path, self.config, "B", "echo test", draft=False)
            else:
                self.responses.append(httpx.Response(401))
        with self.assertRaises(watch.TrainingHTTPError) as caught:
            watch.poll(self.w, self.path, self.config, sleep=update)
        self.assertEqual(caught.exception.status_code, 401)
        self.assertEqual(delays, [30, 15, 15])
        self.assertEqual(self.names(), ["A", "B"])

    def test_file_expansion_defaults_overrides_and_offline_cli(self):
        script = self.root / "custom.sh"
        script.write_bytes(b"#!/bin/sh\r\necho ok\r\n")
        with patch.object(queue.QueueAPI, "login", side_effect=AssertionError("unexpected login")):
            self.assertEqual(watch.main(["--tasks", str(self.path), "--add", "new", "@custom.sh"]), 0)
            self.assertEqual(watch.main(["--tasks", str(self.path), "--offline"]), 0)
            self.assertEqual(watch.read_tasks(self.path, self.config), {})
            self.assertEqual(watch.main(["--tasks", str(self.path), "--confirm", "new"]), 0)
            with patch("builtins.input", return_value="0"):
                self.assertEqual(watch.main(["--menu", "--tasks", str(self.path)]), 0)
        spec = watch.read_tasks(self.path, self.config)["new"]
        self.assertEqual(spec["command"], "#!/bin/sh\necho ok\n")
        self.assertEqual(spec["gpu"], 1)
        self.assertEqual(spec["mounts"][0]["source_path"], "workspace/demo/")
        self.assertFalse(spec["workspace"]["archive_all"])
        self.assertEqual(spec["mounts"][-1]["source_path"], "training-outputs/demo/")
        custom = watch.tasks_from([{"name": "x", "command": "hello", "gpu": 2}],
                                  self.root, self.config)
        self.assertEqual(custom["x"]["gpu"], 2)
        with self.assertRaises(watch.TrainingError):
            watch.add_task(self.path, self.config, "new", "second")
        self.assertEqual(len(watch.read_tasks(self.path, self.config)), 1)

    def test_invalid_commands_and_limits(self):
        for cmd in ("", "@missing.sh", "@../file.sh", "@a.txt", "x\x00"):
            with self.assertRaises(watch.TrainingError):
                watch.tasks_from([{"name":"n", "command":cmd}], self.root, self.config)
        for limit in (0, 3, 1.5, True):
            with self.assertRaises(watch.TrainingError):
                watch.settings(watch.CONFIG, limit=limit)
        self.assertEqual(watch.read_tasks(self.path, self.config), {})

    def test_edited_queue_during_preview_is_rechecked_before_post(self):
        self.w.tick(self.jobs, reload_jobs=lambda: self.make_jobs("D"))
        self.assertEqual(self.previews, ["A"])
        self.assertFalse(self.attempts)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 0)
        self.w.tick(self.make_jobs("D"))
        self.assertEqual(self.names(), ["D"])

    def test_submit_once_and_explicit_access(self):
        for name in self.jobs:
            watch.add_task(self.path, self.config, name, "echo hello", draft=False)
        args = SimpleNamespace(check=False, status=False, submit=False,
                               once=True, retry_unconfirmed=None)
        with self.assertRaises(watch.TrainingError):
            watch.run(self.api, self.path, self.config, args, self.dbfile)
        self.assertFalse(self.attempts)
        args.submit = True
        watch.run(self.api, self.path, self.config, args, self.dbfile)
        self.assertEqual(self.names(), ["A", "B"])
        self.assertEqual([r["name"] for r in watch.local_rows(self.path)], ["C", "D"])
        self.rows[self.attempts[1][1]]["state"] = "RUNNING"
        self.finish(self.attempts[0][1])
        watch.run(self.api, self.path, self.config, args, self.dbfile)
        self.assertEqual(self.names(), ["A", "B", "C"])
        self.assertEqual([r["name"] for r in watch.local_rows(self.path)], ["D"])

    def test_two_queues_confirm_hold_and_dequeue_without_sending_metadata(self):
        args = SimpleNamespace(status=False, check=False, submit=True, once=True, retry_unconfirmed=None)
        for name in ("first", "second", "third"):
            watch.add_task(self.path, self.config, name, "echo ok")
        def send_once():
            watch.run(self.api, self.path, self.config, args, self.dbfile)
        send_once()
        self.assertFalse(self.attempts)
        self.assertFalse(self.previews)
        self.assertEqual(watch.read_tasks(self.path, self.config), {})
        for name in ("second", "first"):
            self.assertEqual(watch.main(["--tasks", str(self.path), "--confirm", name]), 0)
        self.assertEqual(list(watch.read_tasks(self.path, self.config)), ["second", "first"])
        self.assertEqual(watch.main(["--tasks", str(self.path), "--hold", "second"]), 0)
        self.assertEqual(list(watch.read_tasks(self.path, self.config)), ["first"])
        self.assertEqual(watch.main(["--tasks", str(self.path), "--confirm", "second"]), 0)
        with patch.object(self.api, "start", wraps=self.api.start) as start:
            send_once()
            self.assertTrue(all("_draft" not in c.args[1] for c in start.call_args_list))
        self.assertEqual(self.names(), ["first", "second"])
        self.assertEqual(watch.read_json(self.path),
                         {"待提交": [], "待确认": [{"name": "third", "command": "echo ok"}]})
        for _, uid in self.attempts:
            self.finish(uid, "SUCCEED")
        send_once()
        self.assertEqual(self.names(), ["first", "second"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 2)

    def test_dequeue_preserves_external_edit_and_new_draft_while_post_is_in_flight(self):
        self.path.write_text('[{"name":"A","command":"echo original"},{"name":"B","command":"echo B"}]')
        send = self.api.start
        def edit(uid, spec):
            watch.change_task(self.path, self.config, index=0, command="echo edited")
            watch.add_task(self.path, self.config, "C", "echo C")
            return send(uid, spec)
        args = SimpleNamespace(status=False, check=False, submit=True, once=True, retry_unconfirmed=None)
        with patch.object(self.api, "start", side_effect=edit):
            watch.run(self.api, self.path, self.config, args, self.dbfile)
        self.assertEqual(self.names(), ["A"])
        self.assertEqual(watch.read_json(self.path)["待提交"][0]["command"], "echo edited")
        self.assertEqual(watch.read_json(self.path)["待确认"][0]["name"], "C")
        watch.run(self.api, self.path, self.config, args, self.dbfile)
        self.assertEqual(self.names(), ["A", "B"])

    def test_legacy_receipt_cleanup_is_idempotent_and_preserves_unconfirmed_drafts(self):
        self.path.write_text('[{"name":"A","command":"echo A"}]')
        spec = watch.read_tasks(self.path, self.config)["A"]
        uid = queue.reserve(self.db, self.actor, spec)
        self.put("A", "RUNNING", uid)
        watch.add_task(self.path, self.config, "draft", "echo new")
        args = SimpleNamespace(status=False, check=False, submit=True, once=True, retry_unconfirmed=None)
        watch.run(self.api, self.path, self.config, args, self.dbfile)
        self.assertEqual(watch.read_tasks(self.path, self.config), {})
        self.assertEqual([r["name"] for r in watch.local_rows(self.path)], ["draft"])
        self.assertFalse(watch.remove_ready(self.path, self.config, spec))
        self.assertFalse(self.attempts)

    def test_history_merges_pages_excludes_other_people_and_formats_dates(self):
        self.include_finished_in_default = True
        queued = self.put("second", "PENDING")
        live = self.put("first", "RUNNING")
        self.rows[queued]["created_at"] = "2024-01-17T03:05:00Z"
        self.rows[live].update(created_at="2024-01-17T00:52:14+00:00",
                               started_at="2024-01-17T08:53:20+08:00",
                               observed_at="2024-01-17T08:58:55+08:00")
        self.put("someone-else", "RUNNING", actor=str(uuid4()))
        for i in range(115):
            uid = self.put(f"done-{i}")
            self.rows[uid]["created_at"] = f"2024-01-16T16:{i//60:02}:{i%60:02}Z"
            self.finish(uid, "SUCCEED")
        self.rows[uid]["finished_at"] = "2024-01-17T01:01:30Z"
        live_rows, past = watch.training_history(self.api)
        self.assertEqual([r["name"] for r in live_rows], ["first", "second"])
        self.assertEqual(live_rows[0]["submitted"], "2024-01-17 08:52:14")
        self.assertEqual(live_rows[0]["started"], "2024-01-17 08:53:20")
        self.assertEqual(live_rows[0]["observed"], "2024-01-17 08:58:55")
        self.assertEqual(watch.history_duration(live_rows[0]), "6分钟")
        self.assertFalse(live_rows[0]["ended"])
        self.assertEqual(past[0]["ended"], "2024-01-17 09:01:30")
        self.assertEqual([r["name"] for r in past], [f"done-{i}" for i in reversed(range(115))])
        self.assertFalse(self.attempts)
        self.assertFalse(self.previews)

    def test_duration_uses_sync_minus_submission_and_drops_partial_minutes(self):
        for observed, expected in [
                ("2024-01-16 22:00:00", "0秒"), ("2024-01-16 22:00:59", "59秒"),
                ("2024-01-16 22:01:00", "1分钟"), ("2024-01-16 22:59:59", "59分钟"),
                ("2024-01-16 23:00:59", "1小时"), ("2024-01-18 01:15:59", "27小时15分"),
                ("2024-01-16 21:59:59", "—"), ("", "—"), ("bad", "—"), (None, "—")]:
            row = dict(submitted="2024-01-16 22:00:00", observed=observed,
                       started="2024-01-16 22:00:30", ended="2024-01-16 22:10:00")
            self.assertEqual(watch.history_duration(row), expected)
        self.assertEqual(watch.history_duration(dict(submitted="", observed="2024-01-16 22:10:00")), "—")

    def test_log_has_one_heartbeat_per_poll_without_state_changes(self):
        for _ in range(3):
            self.w.tick({})
        self.assertEqual(self.out.getvalue().count("云端占用 0/2"), 3)

    def test_status_only_current_running_one_per_line_no_history_or_local_data(self):
        self.path.write_text('malformed JSON')
        self.put("first-job", "RUNNING")
        self.put("second-job", "running")
        self.put("not-ready", "QUEUED")
        self.put("still-pending", "PENDING")
        self.put("failed", "FAILED")
        self.put("other-account", "RUNNING", actor=str(uuid4()))
        self.finish(self.put("old-run"))
        with (patch.object(watch, "login", return_value=nullcontext(self.api)),
              patch.object(watch, "open_journal", side_effect=AssertionError("must not read history")),
              patch.object(self.api, "jobs", wraps=self.api.jobs) as calls):
            self.assertEqual(watch.main(["--tasks", str(self.path), "--status"]), 0)
        calls.assert_called_once_with(mine=True, finished=False, skip=0, limit=100)
        lines = [line for line in self.out.getvalue().splitlines() if "RUNNING" in line]
        self.assertEqual(len(lines), 2)
        self.assertIn("first-job", lines[0])
        self.assertIn("second-job", lines[1])
        for hidden in ("not-ready", "still-pending", "failed", "other-account", "old-run", "本地待提交"):
            self.assertNotIn(hidden, self.out.getvalue())

    def test_menu_reuses_login_through_queries_preview_and_invalid_input(self):
        self.path.write_text('[{"name":"private-local","command":"echo ok"}]')
        self.put("waiting", "QUEUED")
        with (patch.object(watch, "login", return_value=nullcontext(self.api)) as login,
              patch("builtins.input", side_effect=["", "abc", "3", "2", "3", "0"])):
            self.assertEqual(watch.main(["--tasks", str(self.path), "--menu"]), 0)
        login.assert_called_once()
        self.assertEqual(self.out.getvalue().count("正在运行与排队  1 项"), 2)
        self.assertEqual(self.previews, ["private-local"])
        self.assertIn("waiting", self.out.getvalue())
        self.assertFalse(self.attempts)

    def test_menu_recovers_after_session_expiry(self):
        self.responses.append(httpx.Response(401))
        with (patch.object(watch, "login", side_effect=lambda _, **kwargs: nullcontext(self.api)) as login,
              patch("builtins.input", side_effect=["3", "7", "3", "0"])):
            watch.main(["--tasks", str(self.path), "--menu"])
        self.assertEqual(login.call_count, 2)
        self.assertIn("401", self.out.getvalue())
        self.assertIn("正在运行与排队  0 项", self.out.getvalue())
        self.assertIn("本地清单  0 项", self.out.getvalue())

    def test_local_menu_add_edit_cancel_delete_no_login(self):
        self.path.write_text('[{"name":"first","command":"echo test","gpu":2}]')
        choices = [
            "4", "second", "echo two", "5", "1", "renamed", "",
            "5", "1", "", "echo new", "7", "6", "1", "n",
            "6", "2", "y", "5", "1", "renamed", "@missing.sh",
            "6", "99", "7", "0",
        ]
        with (patch.object(watch, "login", side_effect=AssertionError("local operation logged in")),
              patch("builtins.input", side_effect=choices)):
            self.assertEqual(watch.main(["--tasks", str(self.path), "--menu"]), 0)
        self.assertIn("取消删除", self.out.getvalue())
        self.assertIn("任务编号无效", self.out.getvalue())
        self.assertIn("启动文件不可读", self.out.getvalue())
        self.assertEqual(watch.local_rows(self.path),
                         [{"name":"renamed","command":"echo new","gpu":2}])
        self.assertFalse(self.attempts)

    def test_cli_edit_delete_restore_invalid_file_and_preserve_order(self):
        self.path.write_text('[{"name":"broken","command":"@bad.sh"},'
                             '{"name":"other","command":"echo test"}]')
        args = ["--tasks", str(self.path)]
        self.assertEqual(watch.main(args+["--list"]), 0)
        self.assertEqual(watch.main(args+["--edit","broken","--command","echo fixed"]), 0)
        self.assertEqual(watch.main(args+["--edit","broken","--new-name","new"]), 0)
        self.assertEqual(list(watch.read_tasks(self.path, self.config)), ["new", "other"])
        self.assertEqual(watch.main(args+["--delete","new"]), 0)
        self.assertEqual(watch.main(args+["--delete","other"]), 0)
        self.assertEqual(watch.local_rows(self.path), [])

    def test_stale_selection_and_duplicate_rename_do_not_write(self):
        watch.add_task(self.path, self.config, "first", "echo ok")
        before = watch.local_rows(self.path)
        watch.add_task(self.path, self.config, "second", "echo ok")
        latest = self.path.read_bytes()
        for changes in (dict(expected=before, delete=True), dict(expected=before, name="temp"),
                        dict(name="second")):
            with self.assertRaises(watch.TrainingError):
                watch.change_task(self.path, self.config, index=0, **changes)
        self.assertEqual(latest, self.path.read_bytes())

    def test_background_runs_in_same_menu_and_stops_cleanly(self):
        self.path.write_text('[{"name":"first","command":"echo test"}]')
        started = threading.Event()
        choices = iter(["1", "3", "4", "next", "echo later", "7", "8", "0"])
        def answer(prompt):
            choice = next(choices)
            if choice == "3":
                self.assertTrue(started.wait(3), "worker did not start")
            return choice
        original = watch.send_registered
        def signal_after(*args):
            receipt = original(*args)
            started.set()
            return receipt
        with (patch.object(watch, "JOURNAL", self.dbfile),
              patch.object(watch, "login", return_value=nullcontext(self.api)) as login,
              patch.object(watch, "send_registered", side_effect=signal_after),
              patch("builtins.input", side_effect=answer)):
            self.assertEqual(watch.main(["--tasks", str(self.path), "--menu"]), 0)
        login.assert_called_once()
        self.assertEqual(self.names(), ["first"])
        self.assertIn("自动补位已停止", self.out.getvalue())
        self.assertIn("正在运行与排队  1 项", self.out.getvalue())
        self.assertEqual(watch.local_rows(self.path), [{"name":"next", "command":"echo later", "_draft":True}])
        self.assertFalse(any(t.name == "training-watch" for t in threading.enumerate()))

    def test_pause_during_preview_does_not_send(self):
        self.path.write_text('[{"name":"first","command":"echo test"}]')
        control = watch.MenuMonitor()
        original = self.api.preview
        def pause(spec):
            response = original(spec)
            control.stop_event.set()
            return response
        with patch.object(self.api, "preview", side_effect=pause):
            watch.poll(self.w, self.path, self.config, control=control)
        self.assertEqual(self.previews, ["first"])
        self.assertFalse(self.attempts)

    def test_arrow_selection_move_release_boundaries_commit_and_cancel(self):
        def pick(*actions):
            keys = iter(actions)
            return watch.pick_order(4, lambda *a: next(keys))
        self.assertEqual(pick("down","down","up","save"), [0,1,2,3])
        self.assertEqual(pick("down","toggle","up","up","save"), [1,0,2,3])
        self.assertEqual(pick("toggle","down","down","down","down","save"), [1,2,3,0])
        self.assertEqual(pick("toggle","down","toggle","down","toggle","down","save"), [1,0,3,2])
        self.assertIsNone(pick("down","toggle","up","cancel"))

    def test_save_order_changes_dispatch_not_active_jobs(self):
        rows = [{"name":name, "command":"echo " + name, "cpu":i+16} for i,name in enumerate("ABC")]
        self.path.write_text(json.dumps(rows))
        self.put("web", "RUNNING")
        watch.save_order(self.path, rows, [2,0,1])
        self.assertEqual(watch.local_rows(self.path), [rows[2],rows[0],rows[1]])
        self.w.tick(watch.read_tasks(self.path, self.config))
        self.assertEqual(self.names(), ["C"])
        self.assertEqual(self.peak, 2)
        self.assertTrue(any(row["spec"]["name"] == "web" for row in self.rows.values()))

    def test_reorder_during_preview_waits_for_the_new_front(self):
        newest = dict(reversed(list(self.jobs.items())))
        self.w.tick(self.jobs, reload_jobs=lambda: newest)
        self.assertFalse(self.attempts)
        self.w.tick(newest, reload_jobs=lambda: newest)
        self.assertEqual(self.names(), ["D", "C"])

    def test_stale_invalid_or_cancelled_sort_never_overwrites(self):
        for n in "AB":
            watch.add_task(self.path, self.config, n, "echo ok", draft=False)
        rows = watch.local_rows(self.path)
        original = self.path.read_bytes()
        watch.save_order(self.path, rows, None)
        watch.save_order(self.path, rows, [0,1])
        for bad in ([0], [0,0], [1,3]):
            with self.assertRaises(watch.TrainingError):
                watch.save_order(self.path, rows, bad)
        self.assertEqual(self.path.read_bytes(), original)
        watch.add_task(self.path, self.config, "C", "echo ok", draft=False)
        with self.assertRaises(watch.TrainingError):
            watch.save_order(self.path, rows, [1,0])
        self.assertEqual(list(watch.read_tasks(self.path, self.config)), list("ABC"))

    def test_noninteractive_sort_menu_then_list(self):
        for n in "ABC":
            watch.add_task(self.path, self.config, n, "echo ok", draft=False)
        with (patch.dict("os.environ", {"TERM": "dumb"}),
              patch("builtins.input", side_effect=["9","3 2 1","7","9","","0"]),
              patch.object(watch, "login", side_effect=AssertionError("unexpected login"))):
            self.assertEqual(watch.main(["--menu", "--tasks", str(self.path)]), 0)
        self.assertEqual(list(watch.read_tasks(self.path, self.config)), list("CBA"))
        self.assertIn("已取消排序", self.out.getvalue())

    def test_script_mounts_follow_file_not_job_name_or_queue_order(self):
        row = {"name": "renamed", "command": "@train.sh"}
        ordinary = {"name": "example-job", "command": "echo other"}
        explicit = dict(row, name="override", mounts=[self.config["defaults"]["mounts"][0]])
        for rows in ([row, ordinary, explicit], [explicit, ordinary, row]):
            jobs = watch.tasks_from(rows, self.root, self.config)
            self.assertEqual(len(jobs["renamed"]["mounts"]), 3)
            self.assertEqual(jobs[ordinary["name"]]["mounts"], self.config["defaults"]["mounts"])
            self.assertEqual(jobs["override"]["mounts"], explicit["mounts"])
        self.assertEqual(len(self.config["defaults"]["mounts"]), 2)
        menu = watch.QueueMenu(self.path, self.config, "test", fullscreen=False)
        self.addCleanup(menu.close)
        self.assertIn("datasets/demo/", "\n".join(menu.details(row)))
        self.assertNotIn("datasets/demo/", "\n".join(menu.details(ordinary)))

    def test_script_mount_conflict_rejected_and_identical_mount_not_duplicated(self):
        raw = self.config["script_mounts"][0]["mount"]
        row = {"name": "test", "command": "@train.sh"}
        self.config["defaults"]["mounts"].insert(1, raw.copy())
        jobs = watch.tasks_from([row], self.root, self.config)
        self.assertEqual(jobs["test"]["mounts"].count(raw), 1)
        self.config["defaults"]["mounts"][1]["source_path"] = "workspace/other/"
        with self.assertRaisesRegex(watch.TrainingError, "冲突"):
            watch.tasks_from([row], self.root, self.config)

    def test_script_data_must_be_read_only(self):
        self.config["script_mounts"][0]["mount"]["read_only"] = False
        path = self.root / "invalid.json"
        path.write_text(json.dumps(self.config), encoding="utf-8")
        with self.assertRaisesRegex(watch.TrainingError, "只读 COS"):
            watch.settings(path)


if __name__ == "__main__":
    unittest.main()
