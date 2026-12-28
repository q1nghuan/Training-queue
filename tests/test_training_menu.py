"""Exercise the keyboard UI without logging in, touching the user's queue or sending jobs."""

from contextlib import contextmanager, nullcontext, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import training_watch as watch
import training_transfer as transfer
from sample_data import DESTINATIONS, demo_config

try:
    import curses
    from training_menu import TerminalMenu, width
except ImportError:
    curses = None


class Window:
    """Collect drawn rows and feed individual wide-character key events."""

    def __init__(self, keys, size):
        self.keys = iter(keys)
        self.size = size
        self.frames = []
        self.draws = []
        self.wait = 450

    def getmaxyx(self):
        return self.size

    def erase(self):
        self.lines = {}

    def addstr(self, y, x, text, style):
        self.lines[(y, x)] = (text.rstrip(), style)

    def refresh(self):
        self.frames.append(list(self.lines.values()))
        self.draws.append(self.lines.copy())

    def move(self, *args):
        pass

    def keypad(self, flag):
        pass

    def timeout(self, wait):
        self.wait = wait

    def get_wch(self):
        if self.wait == 0:
            raise curses.error("end of escape")
        key = next(self.keys)
        if callable(key):
            key()
            raise curses.error("idle timeout")
        return key


@unittest.skipUnless(curses, "no native curses")
class KeyboardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "training_tasks.json"
        history = patch("training_download_menu.DOWNLOAD_HISTORY", Path(tmp.name) / "downloads.sqlite3")
        history.start()
        self.addCleanup(history.stop)
        for name in ("places", "locations.json"):
            with patch.object(transfer, "LOCATIONS", self.path.parent / name):
                transfer.save_locations(DESTINATIONS, [])
        self.initial = [{"name":"alpha", "command":"echo first", "cpu":20},
                        {"name":"beta", "command":"echo second", "cpu":24}]
        self.path.write_text(json.dumps(self.initial))
        self.app = watch.QueueMenu(self.path, demo_config(), "tester", fullscreen=True)
        self.addCleanup(self.app.close)
        deny = patch.object(watch.QueueAPI, "login", side_effect=AssertionError("unexpected login"))
        deny.start()
        self.addCleanup(deny.stop)

    def play(self, *keys, size=(22, 80), colored=False, skip_login=True, outputs_only=False):
        events = ["\x1b"] if skip_login and self.app.api is None and not outputs_only else []
        for item in keys:
            events.extend(item if isinstance(item, str) else [item])
        win = Window(events, size)
        with (patch.dict(os.environ, {"LEARNING_PASSWORD": "", "LEARNING_MFA_CODE": ""}),
              patch.object(curses, "has_colors", return_value=colored),
              patch.object(curses, "use_default_colors"),
              patch.object(curses, "init_pair") as pairs,
              patch.object(curses, "color_pair", side_effect=lambda i: i << 8),
              patch.object(curses, "curs_set"),
              patch.object(curses, "set_escdelay", create=True)):
            menu = TerminalMenu(win, self.app, watch.OPERATION_ERRORS, watch.public_error)
            self.assertEqual(menu.run(outputs_only=outputs_only), 0)
        self.assertEqual(list(win.keys), [], "menu quit before the supplied keys were used")
        self.frames = win.frames
        self.draws = win.draws
        self.colors = [call.args[1] for call in pairs.call_args_list]
        self.last_draw = win.lines
        self.text = "\n".join(s for frame in win.frames for s, _ in frame)
        self.focus = [s for frame in win.frames for s, style in frame if style & curses.A_REVERSE]

    def test_home_and_action_menu_focus_esc_restore(self):
        d, u = curses.KEY_DOWN, curses.KEY_UP
        self.play(d, u, "\r", d, "\r", d, "\r", "\x15will-cancel", "\x1b\x1b\x1bq")
        self.assertTrue(any("本地任务管理" in s for s in self.focus))
        self.assertTrue(any("训练历史" in s for s in self.focus))
        self.assertTrue(any("beta" in s for s in self.focus))
        self.assertTrue(sum("修改任务" in s for s in self.focus) >= 2)
        self.assertEqual(self.app.rows(), self.initial)

    def test_locations_edit_one_server_two_roots_and_return_to_model_page(self):
        with patch.object(transfer, "LOCATIONS", self.path.parent/"locations.json"):
            self.play("ds", curses.KEY_DOWN, "f", "aextra\rgpu-other\r/test\r",
                      "j\x1b\x1b\x1bq")
            places = transfer.locations()
        self.assertEqual(places[0].name, "models-b")
        self.assertEqual(places[2].root, "/test")
        self.assertIn("下载队列", self.text)
        self.assertIn("下载位置", self.text)

    def test_model_page_checks_success_and_never_starts_on_enter(self):
        from test_training_downloads import ROW, inventory, tree
        self.app.api = object()
        def online(action, prompt, **kwargs):
            if action == "history":
                return [], [dict(ROW, state="FAILED", name="other"), ROW]
            self.assertEqual((action,kwargs),("checkpoints",{"job_id":ROW["id"]}))
            return inventory()
        with (patch.object(self.app, "online", side_effect=online),
              patch("training_outputs.Connection") as conn, patch("training_downloads.Downloads.add") as add,
              patch("training_transfer.LOCATIONS", self.path.parent/"places"),
              patch("training_transfer.Channels.exchange", return_value=[10**12, 10**9, True])):
            conn.return_value.request.side_effect = tree
            self.play("d", lambda: None, "\r\r\r\r\rj\x1b\x1b\x1b\x1bq")
            self.assertFalse(add.called)
            self.assertNotIn("other", self.text)
            self.assertIn("15.25 GB", self.text)
            self.assertIn("42.09 GB", self.text)
            self.assertIn("Y 确认加入", self.text)
            self.play("d", lambda: None, "\r\r\r", curses.KEY_DOWN, "\re\x15test/exp\ry\x1bq")
            job = add.call_args.args[0]
            self.assertEqual(job.dest.name, "models-b")
            self.assertEqual(len(job.files), 3)
            self.assertTrue(all(f["path"].startswith("test/exp/20000/") for f in job.files))

    def test_history_detail_download_multi_step_full(self):
        from test_training_downloads import ROW, inventory, tree
        self.app.api = object()
        with (patch.object(self.app, "online", side_effect=[([], [ROW]), inventory()]),
              patch("training_outputs.Connection") as conn, patch("training_downloads.Downloads.add") as add,
              patch("training_transfer.LOCATIONS", self.path.parent/"places"),
              patch("training_transfer.Channels.exchange", return_value=[10**12, 10**9, True])):
            conn.return_value.request.side_effect = tree
            self.play("r\rda\r", curses.KEY_DOWN, "\r\ry\x1b\x1bq")
            self.assertEqual(len(add.call_args.args[0].files), 10)
            self.assertIn("任务详情", self.text)

    def test_cos_multi_download_shortcut_and_history(self):
        import training_downloads as downloads
        def request(action, key):
            if action == "list":
                return [(f"{letter}.log", 10, "") for letter in "abcd"]
            self.assertEqual(action, "meta")
            return key, 10, '"abcdef"', None
        def add(queue, job):
            job.state = "已完成"
            queue.items.append(job)
        with (patch("training_outputs.Connection") as conn,
              patch.object(downloads.Downloads, "add", autospec=True, side_effect=add) as enqueue,
              patch("training_transfer.LOCATIONS", self.path.parent/"places"),
              patch("training_transfer.Channels.exchange", return_value=[10**12, 10, True])):
            conn.return_value.request.side_effect = request
            self.play("o ", curses.KEY_DOWN, " d\ryd\ry", curses.KEY_DOWN, "d\ry",
                      curses.KEY_DOWN, "d\ryj\x1bqq", size=(24, 100))
            self.assertEqual(len(enqueue.call_args_list[0].args[1].files), 2)
        self.assertFalse(any("已完成" in s for s, _ in self.frames[-1]))
        self.assertIn("下载任务  ·  4 项", self.text)
        self.assertTrue(any("d.log" in s for s in self.focus))

    def test_cos_delete_requires_review_and_exact_confirmation(self):
        calls = []

        def operation(action, **kwargs):
            calls.append((action, kwargs))
            items = [{"key": key, "expected": {"size": 2, "etag": '"fake"', "version": "v1"}}
                     for key in kwargs.get("keys", [])]
            result = {"items": items, "versioning": "Enabled"} if action == "delete-plan" else True
            status = {"phase": "完成", "completed": len(kwargs.get("items", [])), "bytes": 0,
                      "current": "", "error": "", "result": result}
            job = Mock()
            job.thread.is_alive.return_value = False
            job.status.return_value = status
            return job

        with (patch("training_outputs.Connection") as conn,
              patch("training_menu.OutputOperation", side_effect=operation)):
            conn.return_value.request.return_value = [("a.log", 2, "")]
            self.play("k\r错误\rq", size=(24, 100), outputs_only=True)
            self.assertEqual([call[0] for call in calls], ["delete-plan"])
            self.assertIn("删除预览", self.text)
            calls.clear()
            self.play("k\r删除\rq", size=(24, 100), outputs_only=True)
            self.assertEqual([call[0] for call in calls], ["delete-plan", "delete"])
            self.assertEqual(calls[1][1]["items"][0]["key"], "training-outputs/a.log")
            self.assertIn("历史版本仍保留", self.text)

    def test_cos_upload_from_local_path_requires_confirmation(self):
        calls = []

        def operation(action, **kwargs):
            calls.append((action, kwargs))
            items = [{"key": key, "expected": None} for key in kwargs.get("keys", [])]
            result = {"items": items, "versioning": "Enabled"} if action == "upload-plan" else True
            status = {"phase": "完成", "completed": len(kwargs.get("files", [])), "bytes": 0,
                      "current": "", "error": "", "result": result}
            job = Mock()
            job.thread.is_alive.return_value = False
            job.status.return_value = status
            return job

        local = self.path.parent / "model.txt"
        local.write_text("local fake data")
        with (patch("training_outputs.Connection") as conn,
              patch("training_menu.OutputOperation", side_effect=operation)):
            conn.return_value.request.return_value = []
            self.play("u", curses.KEY_DOWN, curses.KEY_DOWN, "\r", str(local), "\r\r",
                      curses.KEY_DOWN, "\rq", size=(24, 100), outputs_only=True)
            self.assertEqual([call[0] for call in calls], ["upload-plan", "upload"])
            self.assertEqual(calls[1][1]["files"][0]["key"], "training-outputs/model.txt")
            self.assertIn("上传预览", self.text)

    def test_cos_upload_overwrite_requires_exact_word(self):
        calls = []

        def operation(action, **kwargs):
            calls.append(action)
            items = [{"key": key, "expected": {"size": 1, "etag": '"e"', "version": "v1"}}
                     for key in kwargs.get("keys", [])]
            result = {"items": items, "versioning": "Enabled"} if action == "upload-plan" else True
            job = Mock()
            job.thread.is_alive.return_value = False
            job.status.return_value = {"phase": "完成", "completed": len(kwargs.get("files", [])),
                                       "bytes": 0, "current": "", "error": "", "result": result}
            return job

        local = self.path.parent / "model.txt"
        local.write_text("local fake data")
        with (patch("training_outputs.Connection") as conn,
              patch("training_menu.OutputOperation", side_effect=operation)):
            conn.return_value.request.return_value = [("model.txt", 1, "")]
            self.play("u", curses.KEY_DOWN, curses.KEY_DOWN, "\r", str(local), "\r\r\rq",
                      size=(24, 100), outputs_only=True)
            self.assertEqual(calls, ["upload-plan"])
            calls.clear()
            self.play("u", curses.KEY_DOWN, curses.KEY_DOWN, "\r", str(local), "\r\r覆盖\rq",
                      size=(24, 100), outputs_only=True)
            self.assertEqual(calls, ["upload-plan", "upload"])
            self.assertIn("同名上传会产生新版本", self.text)

    def test_cos_small_screen_shows_upload_and_delete_shortcuts(self):
        with patch("training_outputs.Connection") as conn:
            conn.return_value.request.return_value = []
            self.play("q", size=(13, 44), outputs_only=True)
        self.assertIn("U上传", self.text)
        self.assertIn("K删除", self.text)

    def test_download_footer_keeps_rate_last_and_one_queue_shortcut(self):
        from training_downloads import Download

        job = Download("sample-job · 20000", DESTINATIONS[1],
                       [{"path": "model.safetensors", "size": 15250000000}],
                       state="下载中", transferred=764 * 1024**2)
        with patch("training_download_menu.Downloads") as queue:
            queue.return_value.items = [job]
            queue.return_value.active = False
            self.play(lambda: setattr(job, "speed", 7.75 * 1024**2), "j\x1bq", size=(24, 131))
        home = [frame for frame in self.frames if any("主菜单" in text for text, _ in frame)]
        progress = []
        for frame in home:
            self.assertEqual(sum("J 下载" in text for text, _ in frame), 1)
            line = next(text for text, _ in frame if "sample-job" in text)
            self.assertTrue(line.startswith("下载中 █░"))
            self.assertIn("5%  sample-job · 20000  → models-b", line)
            self.assertIn("764.0 MiB/14.2 GiB", line)
            progress.append(line)
        self.assertTrue(progress[0].endswith("0.0 MiB/s"))
        self.assertTrue(progress[1].endswith("7.8 MiB/s"))
        self.assertEqual(progress[0][:-12], progress[1][:-12])
        self.assertTrue(any("下载中 █░" in s and s.endswith("7.8 MiB/s") for s in self.focus))

    def test_footer_shows_only_the_current_active_download(self):
        from training_downloads import Download

        def job(name, state):
            return Download(name, DESTINATIONS[1], [{"path": "model", "size": 10}], state=state)

        active, waiting, finished = job("active", "下载中"), job("waiting", "排队中"), job("finished", "已完成")
        with patch("training_download_menu.Downloads") as queue:
            queue.return_value.items = [active, waiting, finished]
            queue.return_value.active = False
            self.play(lambda: setattr(active, "state", "已完成"),
                      lambda: setattr(waiting, "state", "已完成"), "j\x1bq", size=(24, 131))
        homes = [frame for frame in self.frames if any("主菜单" in text for text, _ in frame)]
        self.assertTrue(any("下载中" in s and "active" in s for s, _ in homes[0]))
        self.assertFalse(any("waiting" in s or "finished" in s for s, _ in homes[0]))
        self.assertTrue(any("排队中" in s and "waiting" in s for s, _ in homes[1]))
        self.assertFalse(any("active" in s or "finished" in s for s, _ in homes[1]))
        self.assertFalse(any(any(name in s for name in ("active", "waiting", "finished")) for s, _ in homes[2]))
        self.assertIn("下载任务  ·  3 项", self.text)

    def test_small_task_screen_keeps_ticker_and_active_progress(self):
        from training_downloads import Download
        job = Download("small", DESTINATIONS[1], [{"path": "model", "size": 10}], state="下载中")
        self.app.activity.add("训练完成  task", "success")
        with patch("training_download_menu.Downloads") as queue:
            queue.return_value.items = [job]
            queue.return_value.active = False
            self.play("t\x1bq", size=(13, 44))
        task_screen = next(frame for frame in self.frames if any("本地任务管理" == s for s, _ in frame))
        self.assertTrue(any("动态" in s and "训练完成" in s for s, _ in task_screen))
        self.assertTrue(any("下载中" in s and "small" in s for s, _ in task_screen))

    def test_ticker_rotates_one_event_at_a_time_and_prioritizes_new_events(self):
        self.app.api = object()
        self.app.activity.add("训练完成  first", "success")
        self.app.activity.add("训练失败  second", "warning")
        clock = Mock(monotonic=Mock(side_effect=[0, 4, 8, 9]))
        with patch("training_menu.time", clock):
            self.play(lambda: None, lambda: None, lambda: self.app.activity.add("下载完成  newest", "success"),
                      "q", size=(24, 80))
        lines = [s for frame in self.frames for s, _ in frame if s.startswith("动态  ")]
        self.assertIn("训练失败  second", lines[0])
        self.assertIn("训练完成  first", lines[1])
        self.assertIn("训练失败  second", lines[2])
        self.assertIn("下载完成  newest", lines[3])
        self.assertTrue(all(sum(term in line for term in ("first", "second", "newest")) == 1 for line in lines))

    def test_ticker_shortens_long_event_without_horizontal_scrolling(self):
        self.app.api = object()
        self.app.activity.add("训练完成  " + "非常长的任务名称" * 10, "success")
        clock = Mock(monotonic=Mock(side_effect=[0, 5]))
        with patch("training_menu.time", clock):
            self.play(lambda: None, "q", size=(24, 44))
        lines = [s for frame in self.frames for s, _ in frame if s.startswith("动态  ")]
        self.assertEqual(lines[0], lines[1])
        self.assertIn("训练完成", lines[0])
        self.assertTrue(lines[0].endswith("…"))

    def test_key_hints_use_at_most_two_lines(self):
        with patch("training_outputs.Connection") as connection:
            connection.return_value.request.return_value = [("demo/", None, "")]
            self.play("t\x1bo\x1bq", size=(26, 131))
        for title, heading in (("本地任务管理", "待提交"), ("训练产出  ·  COS", "目录与文件")):
            frame = next(draw for draw in self.draws if any(text == title for text, _ in draw.values())
                         and any(heading in text for text, _ in draw.values()))
            self.assertTrue(any("Esc 返回" in text for (y, _), (text, _) in frame.items() if y == 25))
            self.assertFalse(any("Esc 返回" in text for (y, _), (text, _) in frame.items() if y < 24))
            self.assertTrue(any("动态" in text for (y, _), (text, _) in frame.items() if y < 24))

    def test_download_rows_fit_even_when_labels_are_wide(self):
        from training_download_menu import DownloadScreens
        from training_downloads import Download
        from training_menu import width
        from training_transfer import Location

        job = Download("很长的训练名" * 10 + " · 20000", Location("位置" * 25, "gpu", "/data"),
                       [{"size": 100}], state="下载中", transferred=99, speed=217.875 * 1024)
        for cols in (37, 41, 52, 68, 73, 77, 95, 128, 200):
            line = "".join(s for _, s in DownloadScreens.progress(job, cols))
            self.assertEqual(width(line), cols)
            self.assertTrue(line.endswith("217.9 KiB/s"))
            self.assertIn("99%", line)
            if cols >= 41:
                self.assertIn("20000", line)
        job.state = "重连中"
        self.assertTrue(job.summary().endswith("0.0 MiB/s"))
        job.state = "已完成"
        line = "".join(s for _, s in DownloadScreens.progress(job, 128))
        self.assertIn("█" * 20 + " 100%", line)
        self.assertNotIn("KiB/s", line)

    def test_missing_history_file_can_be_resumed_from_queue(self):
        from training_downloads import Download

        job = Download("model · 20000", DESTINATIONS[1], [{"path": "model", "size": 10}],
                       state="已完成", transferred=10, inspection="missing", observed=6)
        with patch("training_download_menu.Downloads") as queue:
            queue.return_value.items = [job]
            queue.return_value.active = False
            queue.return_value.channels.exchange.return_value = [100, 4, True]
            self.play("jr\x1bq", size=(24, 131))
            queue.return_value.add.assert_called_once_with(job)
        self.assertIn("待续传", self.text)
        self.assertIn("6 B/10 B", self.text)
        self.assertIn("V 核验", self.text)

    def test_home_status_is_in_footer_and_follows_queue_edits(self):
        self.app.events.append("旧巡检消息")
        self.play("c", lambda: self.path.write_text(json.dumps({
            "待提交": self.initial[:1], "待确认": self.initial[1:]
        })), "q")
        for old in ("检查平台配置", "从本地任务管理开始", "未结束任务上限", "秒巡检", "旧巡检消息"):
            self.assertNotIn(old, self.text)
        self.assertIn("待提交 2", self.text)
        self.assertTrue(self.last_draw[18, 2][0].startswith("tester"))
        self.assertNotIn("账号", self.text)
        self.assertIn("待提交 1   待确认 1", self.last_draw[18, 2][0])
        self.assertIn("本地模式", self.last_draw[18, 2][0])
        self.assertIn("补位已暂停", self.text)
        self.assertNotIn("运行中 0", self.text)
        self.play("tc\x1bq")
        self.assertIn("待提交 0   待确认 2", self.last_draw[18, 2][0])

    def test_narrow_menu_keeps_all_items_and_cloud_counts(self):
        self.app.username = "很长的名字" * 18
        self.app.api = object()
        self.app.monitor.record_cloud([{"state": s} for s in (
            "RUNNING", "QUEUED", "STARTING", "SUCCEED", "STOPPED", "FAILED")])
        self.play("q", size=(13, 44))
        self.assertIn("退出", self.last_draw[8, 2][0])
        self.assertTrue(self.last_draw[10, 2][0].startswith("很长的名字"))
        self.assertIn("…", self.last_draw[10, 2][0])
        self.assertIn("待提交 2", self.last_draw[9, 2][0])
        self.assertIn("运行1 排队1 其他1", self.last_draw[10, 2][0])
        self.assertIn("补位已暂停", self.text)

    def test_home_user_and_cloud_share_a_row_and_query_sits_above_keys(self):
        self.app.api = object()
        self.play(lambda: self.app.monitor.record_cloud([{"state": "RUNNING"}]),
                  "q", size=(26, 131))
        first = self.draws[0]
        self.assertEqual(first[24, 129-width("云端查询中…")][0], "云端查询中…")
        info = self.last_draw[23, 2][0]
        for text in ("tester", "云端", "运行中 1", "排队中 0", "待提交 2", "待确认 0"):
            self.assertIn(text, info)
        self.assertNotRegex(info, r"更新|\d\d:\d\d")
        self.assertIn("J 下载队列", next(t for (y, x), (t, _) in self.last_draw.items()
                                         if y == 25 and x + width(t) == 129))

    def test_high_contrast_colors_respect_terminal_capacity(self):
        for count, red, cyan, yellow, green, white in (
                (256, 203, 51, 226, 46, 231), (16, 9, 14, 11, 10, 15),
                (8, curses.COLOR_RED, curses.COLOR_CYAN, curses.COLOR_YELLOW,
                 curses.COLOR_GREEN, curses.COLOR_WHITE)):
            with patch.object(curses, "COLORS", count, create=True):
                self.play("q", colored=True)
            self.assertIn(red, self.colors)
            self.assertEqual(self.colors.count(cyan), 2)
            self.assertEqual(self.colors[2], yellow)
            self.assertEqual(self.colors[1], green)
            self.assertEqual(self.colors[6], white)
            self.assertTrue(all(color < count for color in self.colors))

    def test_color_footer_has_distinct_user_running_and_waiting_styles(self):
        self.app.api = object()
        self.app.monitor.record_cloud([{"state": "RUNNING"}, {"state": "QUEUED"}])
        for size in ((13, 44), (22, 80)):
            self.play("q", size=size, colored=True)
            styles = {text.strip(): style for text, style in self.last_draw.values()}
            running = next(v for k, v in styles.items() if k.startswith("运行"))
            queued = next(v for k, v in styles.items() if k.startswith("排队"))
            self.assertEqual(len({styles["tester"], running, queued, styles["待提交 2"]}), 4)
            self.assertEqual(queued, styles["待确认 0"])
            self.assertNotIn("账号", self.text)
            self.assertTrue(any("本地任务管理" in x for x in self.focus))

    @staticmethod
    def status_page(state):
        row = dict(id=str(uuid4()), name="remote", created_by="demo", state=state)
        return {"total": 1, "items": [row]}

    def test_startup_password_and_mfa_are_masked_before_home_and_session_is_reused(self):
        api = Mock(person={"id": "demo", "username": "tester"})
        api.jobs.return_value = self.status_page("RUNNING")
        before = self.path.read_bytes()

        @contextmanager
        def auth(username, password, *, mfa, **services):
            self.assertEqual(username, "tester")
            self.assertEqual(password, "test-only-secret")
            self.assertEqual(mfa(), "123456")
            yield api

        with patch.object(watch.QueueAPI, "login", side_effect=auth) as login:
            self.play("test-only-secret\r123456\rur\x1bq", skip_login=False)
        login.assert_called_once()
        self.assertLess(self.text.index("认证中心密码"), self.text.index("动态验证码"))
        self.assertLess(self.text.index("动态验证码"), self.text.index("训练队列  /  主菜单"))
        self.assertIn("运行中 1", self.text)
        self.assertNotIn("test-only-secret", self.text)
        self.assertNotIn("123456", self.text)
        self.assertNotIn("U 登录", self.text)
        self.assertEqual(api.jobs.call_count, 4)  # 启动读取未结束与历史，进入历史再各读一次。
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.app.monitor.running)

    def test_startup_empty_password_and_wrong_password_then_retry(self):
        api = Mock(person={"id": "demo", "username": "tester"})
        api.jobs.return_value = self.status_page("QUEUED")
        fail = watch.TrainingHTTPError(401, "登录失败")
        with patch.object(watch.QueueAPI, "login", side_effect=[fail, nullcontext(api)]) as login:
            self.play("\rbad-test-password\r\rgood-test-password\rq", skip_login=False)
        self.assertEqual(login.call_count, 2)
        self.assertIn("请输入认证中心密码", self.text)
        self.assertIn("Enter 重试", self.text)
        self.assertIn("排队中 1", self.text)
        self.assertNotIn("test-password", self.text)
        self.assertFalse(self.app.monitor.expired.is_set())

    def test_startup_offline_escape_cleans_session_and_skips_submissions(self):
        api = Mock(person={"id": "demo", "username": "tester"})
        api.jobs.side_effect = watch.httpx.ReadTimeout("private details")
        with patch.object(watch.QueueAPI, "login", return_value=nullcontext(api)) as login:
            self.play("demo-pass\r\x1but\x1bq", skip_login=False)
        login.assert_called_once()
        self.assertIn("登录未完成", self.text)
        self.assertIn("本地模式", self.text)
        self.assertIn("待确认", self.text)
        self.assertNotIn("private details", self.text)
        self.assertIsNone(self.app.api)
        self.assertIsNone(self.app._refresh_thread)
        api.preview.assert_not_called()

    def test_outputs_only_does_not_prompt_for_login(self):
        with patch("training_outputs.Connection") as conn:
            conn.return_value.request.return_value = [("demo/", None, "")]
            self.play("q", outputs_only=True)
        self.assertNotIn("登录学习平台", self.text)
        self.assertIn("training-outputs/", self.text)

    def test_startup_logs_in_and_idle_refresh_tracks_cloud_without_submitting(self):
        api = Mock(person={"id": "demo", "username": "tester"})
        refreshed = threading.Event()
        before = self.path.read_bytes()
        self.app.cfg["poll_seconds"] = 0.03

        page = self.status_page("QUEUED")
        active_calls = []

        def jobs(**filters):
            if filters.get("finished"):
                return {"total": 0, "items": []}
            active_calls.append(True)
            if len(active_calls) > 1:
                refreshed.set()
                page["items"][0]["state"] = "RUNNING"
            return page

        def idle():
            self.assertTrue(refreshed.wait(2))
            with self.app.monitor.guard:
                self.assertFalse(self.app.monitor.running)

        api.jobs.side_effect = jobs
        with patch.object(watch, "login", return_value=nullcontext(api)) as login:
            self.play(idle, "q", skip_login=False)
        login.assert_called_once()
        self.assertIn("排队中 1", self.text)
        self.assertIn("运行中 1   排队中 0", self.last_draw[19, 2][0])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertTrue(all(c.kwargs["mine"] for c in api.jobs.call_args_list))
        self.assertTrue(any(c.kwargs["finished"] for c in api.jobs.call_args_list))
        self.assertEqual({c[0] for c in api.method_calls}, {"verify", "jobs"})
        worker = self.app._refresh_thread
        self.app.close()
        self.assertFalse(worker.is_alive())

    def test_pausing_submission_keeps_read_only_status_alive(self):
        self.app.cfg["poll_seconds"] = 0.03
        api = Mock(person={"id": "demo"})
        self.app.api = api
        refreshed = threading.Event()

        def jobs(**filters):
            refreshed.set()
            return self.status_page("SUCCEED")

        def worker(*args, control, **kwargs):
            control.record_cloud([{"state": "RUNNING"}])
            control.stop_event.wait(3)

        api.jobs.side_effect = jobs
        with patch.object(watch, "run", side_effect=worker):
            self.app.online("start")
            self.assertTrue(self.app.monitor.running)
            self.assertFalse(refreshed.wait(0.12))
            self.app.monitor.stop()
            self.assertTrue(refreshed.wait(2))
        with self.app.monitor.guard:
            self.assertEqual(self.app.monitor.cloud[1:], (0, 0, 0))
        self.assertFalse(self.app.monitor.running)
        api.preview.assert_not_called()

    def test_refresh_preserves_last_success_then_requires_login_on_expiry(self):
        self.app.cfg["poll_seconds"] = 0.05
        api = Mock(person={"id": "demo"})
        failure = threading.Event()
        recovered = Mock(person={"id": "demo"})
        recovered.jobs.return_value = self.status_page("PENDING")
        active_calls = []

        def jobs(**filters):
            if filters.get("finished"):
                return {"total": 0, "items": []}
            active_calls.append(True)
            if len(active_calls) == 1:
                return self.status_page("RUNNING")
            if len(active_calls) == 2:
                failure.set()
                raise watch.httpx.ReadTimeout("internal details")
            raise watch.TrainingHTTPError(401, "expired")

        api.jobs.side_effect = jobs
        with patch.object(watch, "login", side_effect=[nullcontext(api), nullcontext(recovered)]) as login:
            self.app.online("cloud")
            original = self.app.monitor.cloud
            self.assertTrue(failure.wait(2))
            with self.app.monitor.guard:
                self.assertEqual(self.app.monitor.cloud, original)
                self.assertIn("刷新失败", self.app.cloud_summary())
                self.assertNotIn("internal details", self.app.cloud_summary())
            self.assertTrue(self.app.monitor.expired.wait(2))
            self.assertIn("按 R 重新登录", self.app.cloud_summary())
            self.assertFalse(self.app._refresh_stop.wait(0.12))
            self.assertEqual(len(active_calls), 3)
            self.assertEqual(login.call_count, 1)
            self.app.online("cloud")
            self.assertEqual(self.app.monitor.cloud[1:], (0, 1, 0))
            self.assertFalse(self.app.monitor.cloud_stale)
            self.assertEqual(login.call_count, 2)

    def test_empty_check_needs_no_login_and_bad_queue_does_not_block_home(self):
        self.path.write_text("[]")
        self.play("tK\x1b\x1bq", size=(13, 44))
        self.assertIn("K检查", self.text)
        self.assertIn("本地清单为空", self.text)
        self.assertIn("本地模式", self.text)
        self.path.write_text("{")
        self.play("q")
        self.assertIn("清单读取失败", self.text)

    def test_task_check_previews_both_groups_even_when_filtered(self):
        self.path.write_text(json.dumps({"待提交": self.initial[:1], "待确认": self.initial[1:]}))
        before = self.path.read_bytes()
        checked = []

        class PreviewAPI:
            person = {"id": "demo", "username": "tester"}

            def verify(self):
                pass

            def jobs(self, **filters):
                return {"total": 3, "items": [
                    dict(state=s, name=s, created_by="demo", id=str(uuid4()))
                    for s in ("RUNNING", "QUEUED", "SUCCEED")]}

            def preview(self, spec):
                checked.append(spec["name"])
                return {"capacity": "sufficient", "matching_nodes": 3}

        self.app.api = PreviewAPI()
        with patch.object(watch, "JOURNAL", self.path.parent / "not-used.sqlite3"):
            self.play("t/beta\rK\x1b\x1b\x1bq")
            self.assertEqual(checked, ["alpha", "beta"])
            self.assertIn("只检查配置，未提交任务", self.text)
            self.assertIn("运行中 1   排队中 1", self.last_draw[19, 2][0])
            self.assertNotIn("更新", self.last_draw[19, 2][0])
            self.play("t\rk\x1b\x1b\x1bq")
            self.assertEqual(checked, ["alpha", "beta"] * 2)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.app.monitor.running)

    def test_outputs_keep_focus_across_pages_refresh_filter_and_return(self):
        root = [(f"run-{i:02}/", None, "") for i in range(32)] + [("demo/", None, "")]
        path = "training-outputs/demo/"
        def read(action, key):
            if key == "training-outputs/":
                return root
            if key == path:
                return [("changes/", None, ""), ("console.log", 502, "2024-01-17 10:30:20")]
            self.assertEqual((action, key), ("preview", path + "console.log"))
            return [502, "2024-01-17 10:30:20", ["last line"]]
        with patch("training_outputs.Connection") as conn:
            conn.return_value.request.side_effect = read
            self.play(curses.KEY_DOWN, curses.KEY_DOWN, "\r", curses.KEY_NPAGE,
                      curses.KEY_END, curses.KEY_RIGHT, "/CONSOLE\rV\x1b\rR\x1b",
                      "\x1b", curses.KEY_LEFT, "R\x1bq", size=(22, 100))
        self.assertIn("第 2/3 页", self.text)
        self.assertIn(path + "console.log", self.text)
        self.assertIn("2024-01-17 10:30:20", self.text)
        self.assertIn("last line", self.text)
        self.assertGreaterEqual(sum("demo/" in s for s in self.focus), 3)
        self.assertTrue(any("▶" in s and "console.log" in s for s in self.focus))
        self.assertIn("训练产出", self.focus[-1])
        self.assertNotIn("workspace/", self.text)
        self.assertEqual(self.app.rows(), self.initial)
        conn.return_value.close.assert_called_once()

    def test_outputs_failure_retry_empty_folder_and_cancel(self):
        with patch("training_outputs.Connection") as conn:
            conn.return_value.request.side_effect = [
                watch.TrainingError("连接中断"), [("demo/", None, "")], []]
            self.play("O\x1bR/\x1b\rV\x1b\x1bqq", size=(13, 44))
        self.assertIn("连接中断", self.text)
        self.assertIn("暂无文件", self.text)
        self.assertIn("training-outputs/demo/", self.text)
        self.assertEqual(conn.call_count, 2)
        self.assertEqual(conn.return_value.close.call_count, 2)
        self.assertEqual(self.app.rows(), self.initial)

    def test_arrow_edit_then_arrow_delete(self):
        d = curses.KEY_DOWN
        self.play("\r", d, "\r", d, "\r\x15新名称\r\x15echo new\r",
                  curses.KEY_UP, "\r", d, d, d, "\r", d, "\r\x1bq")
        self.assertEqual(self.app.rows(), [{"name":"新名称", "command":"echo new", "cpu":24}])

    def test_enter_alone_never_deletes_or_starts_a_job(self):
        self.play("p\rtd\rd\x1b\x1bq")
        self.assertIn("确认启动自动补位", self.text)
        self.assertIn("确认删除", self.text)
        self.assertEqual(self.app.rows(), self.initial)

    def test_shortcuts_add_search_edit_view_and_delete(self):
        self.play("TA混合任务\recho added\r/bEt\rE\x15beta-2\r\rV\x1b",
                  curses.KEY_END, "D", curses.KEY_DOWN, "\r\x1bq")
        self.assertIn("echo second", self.text)
        self.assertIn("混合任务", self.text)
        self.assertEqual(self.app.rows(), [self.initial[0], dict(self.initial[1], name="beta-2")])

    def test_script_picker_and_cancel_in_empty_queue(self):
        self.path.write_text("[]")
        for name in ("Example.sh", "Sample.sh"):
            (self.path.parent/name).write_text("echo example")
        self.play("\r\rnew\r\x06\x1b\x06", curses.KEY_DOWN, "\r\r\x1bq")
        self.assertEqual(self.app.rows(), [{"name":"new","command":"@Sample.sh","_draft":True}])

    def test_move_from_highlight_cancel_then_commit(self):
        before = self.path.read_bytes()
        self.play("t", curses.KEY_DOWN, " ", curses.KEY_UP, "\x1b\x1bq")
        self.assertEqual(before, self.path.read_bytes())
        self.play("t", curses.KEY_DOWN, " ", curses.KEY_UP, "\r\x1bq")
        self.assertTrue(any("◆" in s and "beta" in s for s in self.focus))
        self.assertEqual(self.app.rows(), self.initial[::-1])

    def test_validation_can_be_corrected_without_losing_the_form(self):
        self.play("taalpha\recho ok\r", curses.KEY_UP, "\x15unique\r\r\x1bq")
        self.assertIn("同名任务", self.text)
        self.assertEqual(self.app.rows()[-1], {"name":"unique", "command":"echo ok", "_draft":True})

    def test_small_terminal_long_names_and_home_end(self):
        items = [{"name":"训练-" + str(i) + "很长" * 50, "command":"echo ok"} for i in range(30)]
        self.path.write_text(json.dumps(items))
        self.play("t", curses.KEY_END, curses.KEY_HOME, "\x1bq", size=(13,44))
        self.assertTrue(any("训练-29" in t for t in self.focus))
        self.assertEqual(self.app.rows(), items)

    def test_login_escape_and_one_session_read_only(self):
        class FakeAPI:
            person = {"id":"demo"}
            def verify(self):
                pass
            def jobs(self, **filters):
                seen.append(filters)
                return {"total":2, "items":[
                    {"state":s, "name":n, "created_by":"demo", "id":str(uuid4())}
                    for s, n in [("RUNNING","on-cloud"), ("PENDING","waiting-job")]]}

        seen = []
        with (patch.dict(os.environ, {"LEARNING_PASSWORD":""}),
              patch.object(watch.QueueAPI, "login", return_value=nullcontext(FakeAPI())) as login):
            self.play("r\x1brfake-test-secret\r\x1br\x1bq")
        self.assertEqual(login.call_count, 1)
        self.assertNotIn("fake-test-secret", self.text)
        self.assertIn("on-cloud", self.text)
        self.assertIn("waiting-job", self.text)
        self.assertIn("运行中 2   排队中 2", self.last_draw[19, 2][0])
        self.assertEqual([f["finished"] for f in seen], [False, True]*2)
        self.assertTrue(all(f["mine"] for f in seen))

    def test_log_and_start_confirmation_cancel(self):
        self.app.events.append("last message")
        self.play("p\x1bl\x1bq")
        self.assertIn("last message", self.text)
        self.assertFalse(self.app.monitor.running)

    def test_log_streams_while_idle_and_pauses_scrolling_until_end(self):
        self.app.events.append("initial message")
        self.play("l", lambda: self.app.events.append("live without key"), " ",
                  lambda: self.app.events.append("new while paused"), curses.KEY_END,
                  "\x1bq")
        logs = [" ".join(s for s, _ in f) for f in self.frames
                if any("巡检日志  ·" in s for s, _ in f)]
        self.assertNotIn("live without key", logs[0])
        self.assertIn("live without key", logs[1])
        self.assertIn("暂停滚动", logs[-2])
        self.assertNotIn("new while paused", logs[-2])
        self.assertIn("new while paused", logs[-1])
        self.assertIn("实时跟随", logs[-1])

    def test_two_panes_confirm_to_tail_and_move_back_without_login(self):
        self.play("taadded\recho later\rc\x1bq")
        self.assertIn("待确认  ·  1 项", self.text)
        self.assertIn("待提交  ·  3 项", self.text)
        self.assertEqual(list(watch.read_tasks(self.path, self.app.cfg)), ["alpha", "beta", "added"])
        self.play("t", curses.KEY_END, "c\x1bq")
        self.assertEqual(list(watch.read_tasks(self.path, self.app.cfg)), ["alpha", "beta"])
        self.assertTrue(self.app.rows()[-1]["_draft"])
        self.play("t", curses.KEY_HOME, "\t\r\r\x1bq")
        self.assertEqual(list(watch.read_tasks(self.path, self.app.cfg)), ["alpha", "beta", "added"])

    def test_draft_sort_stays_in_its_panel_and_dequeue_redraws_while_idle(self):
        for name in ("c", "d"):
            watch.change_task(self.path, self.app.cfg, name=name, command="echo new", notify=False)
        self.play("t\t", curses.KEY_DOWN, " ", curses.KEY_UP, "\r\x1bq")
        self.assertEqual([r["name"] for r in self.app.rows()], ["alpha", "beta", "d", "c"])
        spec = watch.read_tasks(self.path, self.app.cfg)["alpha"]
        self.play("t", lambda: watch.remove_ready(self.path, self.app.cfg, spec), "\x1bq")
        self.assertIn("待提交  ·  2 项", self.text)
        self.assertIn("待提交  ·  1 项", self.text)
        self.assertEqual([r["name"] for r in self.app.rows()], ["beta", "d", "c"])

    def test_history_pins_live_across_pages_and_opens_dated_details(self):
        self.app.api = object()
        def row(name, state):
            return dict(name=name, id=str(uuid4()), state=state, remote_id="train-"+name,
                        submitted="2024-01-17 08:30:00", started="2024-01-17 08:31:20",
                        ended="2024-01-17 08:50:02" if state == "SUCCEED" else "",
                        observed="2024-01-17 08:51:14")
        active = [row("run-A", "RUNNING"), row("queue-B", "PENDING")]
        past = [row(f"old-{i}", "SUCCEED") for i in range(24)]
        with patch.object(self.app, "online", return_value=(active,past)) as fetch:
            self.play("r", curses.KEY_NPAGE, "\r\x1b\t\t", curses.KEY_LEFT, "\x1bq",
                      size=(16,80))
        fetch.assert_called_once()
        second = [f for f in self.frames if any("第 2/" in s for s, _ in f)]
        self.assertGreaterEqual(len(second), 3)
        for frame in second:
            self.assertTrue(any("run-A" in s for s, _ in frame))
            self.assertTrue(any("queue-B" in s for s, _ in frame))
        self.assertIn("提交时间  2024-01-17 08:30:00", self.text)
        self.assertNotIn("结束时间", self.text)
        self.assertNotIn("开始时间", self.text)
        self.assertIn("最近同步  2024-01-17 08:51:14", self.text)
        self.assertIn("持续时间  21分钟", self.text)
        self.assertIn("train-old-5", self.text)

    def test_history_has_only_submission_and_sync_at_every_width(self):
        from test_training_downloads import ROW
        self.app.api = object()
        row = dict(ROW, submitted="2024-01-16 17:54:46", observed="2024-01-17 09:51:14",
                   started="2024-01-16 18:31:20", ended="2024-01-17 08:50:02")
        with patch.object(self.app, "online", return_value=([], [row])):
            for cols, start, end in [(44, "17:54", "09:51"), (80, "01-16 17:54", "01-17 09:51"),
                                     (131, row["submitted"], row["observed"]),
                                     (165, row["submitted"], row["observed"])]:
                self.play("r\x1bq", size=(24, cols))
                line = next(s for s in self.focus if "SUCCEED" in s)
                self.assertIn(start, line)
                self.assertIn(end, line)
                self.assertTrue(line.endswith("15小时56分"), line)
                self.assertEqual(width(line), cols - 4)
                self.assertLess(line.index(start), line.index(end))
                self.assertNotIn("18:31", self.text)
                self.assertNotIn("08:50", self.text)
                self.assertEqual(self.text.count(end), 1)
        self.assertIn("开始时间（提交）", self.text)
        self.assertIn("结束时间（最近同步）", self.text)
        self.assertIn("持续时间", self.text)

    def test_history_bottom_right_id_and_hints_with_downloads(self):
        from test_training_downloads import ROW
        from training_downloads import Download
        self.app.api = object()
        job = Download("test", DESTINATIONS[0], [{"path": "model", "size": 1024}], state="下载中")
        for cols, remote in [(131, "train-1000000000000000000"), (44, ""), (44, "train-1000000000000000000")]:
            row = dict(ROW, remote_id=remote, name="长任务名"*30, observed="2024-01-17 10:16:29")
            with (patch.object(self.app, "online", return_value=([], [row])),
                  patch("training_download_menu.Downloads") as queue):
                queue.return_value.items = [job]
                queue.return_value.active = False
                self.play("r\x1bq", size=(24, cols))
            screen = next(frame for frame in self.draws if any("持续时间" in t for t, _ in frame.values()))
            footer = {y: t for (y, x), (t, _) in screen.items() if y >= 21 and x + width(t) == cols-2}
            self.assertTrue(footer[21].endswith(remote or row["id"]))
            self.assertIn("翻历史", footer[22])
            self.assertIn("返回", footer[23])
            self.assertIn("下载中", screen[20, 2][0])
            self.assertTrue(any("…" in t and t.endswith("59秒") for t, _ in screen.values()))
            self.assertTrue(any("正在连接学习平台" in t and y == 23 and x+width(t) == cols-2
                                for frame in self.draws for (y, x), (t, _) in frame.items()))

    def test_history_colors_preserve_the_selected_row(self):
        from test_training_downloads import ROW
        self.app.api = object()
        states = ["RUNNING", "PENDING", "SUCCEED", "FAILED", "STOPPED"]
        rows = [dict(ROW, state=s, name="task-" + str(i)) for i, s in enumerate(states)]
        with patch.object(self.app, "online", return_value=(rows[:2], rows[2:])):
            self.play("r\t\x1bq", size=(24, 131), colored=True)
        frames = [frame for frame in self.frames if any(s == "RUNNING" for s, _ in frame)]
        for frame, selected in zip(frames, ["RUNNING", "SUCCEED"], strict=True):
            styles = {text: style for text, style in frame if text in states}
            self.assertEqual(len({styles[s] & curses.A_COLOR for s in states}), 5)
            self.assertTrue(styles[selected] & curses.A_REVERSE)
            self.assertTrue(all(styles[s] & curses.A_COLOR for s in states))

    def test_background_messages_go_to_menu_not_terminal(self):
        ready = threading.Event()

        def worker(*args, control, **kwargs):
            watch.log("巡检事件")
            ready.set()
            control.stop_event.wait(3)

        self.app.api = object()
        with patch.object(watch, "run", side_effect=worker), redirect_stdout(StringIO()) as out:
            self.app.online("start")
            try:
                self.assertTrue(ready.wait(2))
                self.play("l\x1btv\x1b\x1bpq")
            finally:
                self.app.monitor.stop()
        self.assertIn("巡检事件", self.text)
        self.assertIn("任务详情", self.text)
        self.assertNotIn("巡检事件", out.getvalue())

    def test_esc_in_move_dialog_returns_to_operation_menu(self):
        self.play("t\r \x1b\x1b\x1bq")
        self.assertIn("移动中", self.text)
        self.assertGreaterEqual(self.text.count("任务操作"), 2)
        self.assertEqual(self.app.rows(), self.initial)


if __name__ == "__main__":
    unittest.main()
