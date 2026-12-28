"""用内存 HTTP 服务验证提交流程，测试不会访问平台。"""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4

import httpx

import training_queue as queue
from sample_data import demo_values


class QueueTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.journal = Path(tmp.name) / "queue.sqlite3"
        manifest = Path(__file__).resolve().parents[1] / "examples" / "training_queue.example.json"
        self.jobs = demo_values(queue.load_jobs(manifest))
        self.actor = str(uuid4())
        self.requests = []
        self.created = {}
        self.mode = "ok"
        self.client = httpx.Client(base_url="https://learning.invalid",
                                   transport=httpx.MockTransport(self.handle),
                                   headers={"X-Learning-Expected-Actor": self.actor})
        self.addCleanup(self.client.close)
        self.api = queue.QueueAPI(self.client, {"id": self.actor})

    def handle(self, req):
        path = req.url.path
        self.assertEqual(req.headers["X-Learning-Expected-Actor"], self.actor)
        if path == "/auth/me" and req.method == "GET":
            return httpx.Response(200, json={"id": self.actor})
        if path == "/api/foundation/actions" and req.method == "GET":
            return httpx.Response(200, json={
                "owner": "learning-platform", "subject": self.actor,
                "schema_version": "platform-foundation-actions/v1",
                "actions": [{"action_id": "learning:cos-training.start",
                             "eligible": self.mode != "no_permission"}],
            })
        if path == queue.JOBS and req.method == "GET":
            self.assertEqual(req.url.params["all_submitters"], "false")
            row = self.created.get(req.url.params["job_id"])
            rows = [row] if row else []
            return httpx.Response(200, json=rows, headers={"X-Total-Count": str(len(rows))})
        self.assertEqual(req.method, "POST")
        spec = json.loads(req.content)
        name = spec["name"]
        self.assertEqual(spec, self.jobs[name])
        self.requests.append((path, name))
        if path == queue.PREVIEW:
            mismatch = self.mode == "wrong_gpu" and name == list(self.jobs)[-1]
            return httpx.Response(200, json={
                "payload": {"Name": name, "ResourceGroupId": spec["resource_group_id"],
                            "TrainingMode": "DDP", "EncodedStartCmdInfo": "private-command",
                            "ResourceConfigInfos": [{"GpuType": spec["gpu_type"]}]},
                "totals": {"nodes": 1, "cpu": 4, "gpu": 2 if mismatch else 1, "memory_gb": 16},
                "capacity": {"status": "insufficient", "matching_nodes": 0},
                "transfers": [{"path": "/workspace/code", "mode": "mount", "bytes": 500}],
            })
        self.assertTrue(path.startswith(queue.JOBS + "/"))
        uid = path.split("/")[-1]
        if self.mode == "unconfirmed":
            raise httpx.ReadTimeout("response lost")
        record = {"id": uid, "created_by": self.actor, "state": "QUEUED",
                  "remote_id": "train-example", "spec": spec}
        if self.mode == "wrong_actor":
            return httpx.Response(200, json={**record, "created_by": str(uuid4())})
        self.assertNotIn(uid, self.created)
        self.created[uid] = record
        if self.mode == "lost_receipt":
            raise httpx.ReadTimeout("registered but response lost")
        return httpx.Response(201, json=record)

    def process(self, **kwargs):
        out = io.StringIO()
        with redirect_stdout(out):
            queue.run(self.api, self.jobs, journal=self.journal, **kwargs)
        self.assertNotIn("private-command", out.getvalue())
        self.assertNotIn("echo example", out.getvalue())
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def test_preview_does_not_reserve_or_submit(self):
        output = self.process()
        self.assertEqual(self.requests, [(queue.PREVIEW, n) for n in self.jobs])
        self.assertEqual(output[-1]["capacity"], "insufficient")
        self.assertFalse(self.journal.exists())

    def test_selecting_one_job_does_not_send_its_sibling(self):
        manifest = Path(__file__).resolve().parents[1] / "examples" / "training_queue.example.json"
        original = list(self.jobs)
        with self.assertRaises(queue.TrainingError):
            queue.load_jobs(manifest, ["unknown"])
        self.jobs = demo_values(queue.load_jobs(manifest, [original[0]]))
        self.process(submit=True)
        self.assertEqual([r["spec"]["name"] for r in self.created.values()], [original[0]])

    def test_bad_second_preview_blocks_entire_batch(self):
        self.mode = "wrong_gpu"
        with self.assertRaises(queue.TrainingError):
            self.process(submit=True)
        self.assertEqual(self.requests, [(queue.PREVIEW, n) for n in self.jobs])

    def test_insufficient_queues_in_order_then_skips_replays(self):
        self.process(submit=True)
        self.assertEqual(self.requests[:2], [(queue.PREVIEW, n) for n in self.jobs])
        self.assertEqual([name for _, name in self.requests[2:]], list(self.jobs))
        self.assertEqual(len(self.created), 2)
        self.requests.clear()
        for options in ({"status": True}, {"submit": True}):
            output = self.process(**options)
            self.assertEqual([r["id"] for r in output[1:]], list(self.created))
        self.assertEqual(self.requests, [])
        self.jobs[next(iter(self.jobs))]["command"] += " --changed"
        with self.assertRaises(queue.TrainingError):
            self.process(submit=True)
        self.assertEqual(self.requests, [])

    def test_timeout_after_acceptance_is_reconciled(self):
        self.mode = "lost_receipt"
        output = self.process(submit=True)
        self.assertEqual(len(self.created), 2)
        self.assertEqual(output[-1]["state"], "QUEUED")

    def test_unknown_outcome_requires_same_id_retry(self):
        self.mode = "unconfirmed"
        with self.assertRaises(queue.TrainingError):
            self.process(submit=True)
        original_path = self.requests[-1][0]
        self.requests.clear()
        self.mode = "ok"
        with self.assertRaises(queue.TrainingError):
            self.process(submit=True)
        self.assertEqual(self.requests, [])
        self.process(submit=True, retry=True)
        self.assertEqual(self.requests[2][0], original_path)
        self.assertEqual(len(self.created), 2)

    def test_permission_and_receipt_identity_checks(self):
        self.mode = "no_permission"
        with self.assertRaises(queue.TrainingError):
            self.process(submit=True)
        self.assertEqual(self.requests, [])
        self.mode = "wrong_actor"
        with self.assertRaises(queue.TrainingError):
            self.process(submit=True)
        self.assertEqual(self.process(status=True)[1]["phase"], "unconfirmed")


if __name__ == "__main__":
    unittest.main()
