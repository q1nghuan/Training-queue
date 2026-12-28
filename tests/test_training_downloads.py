"""下载单元测试。模拟平台、COS 和 SSH，所有文件都在一次性目录内。"""

import errno
import hashlib
import io
import json
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import training_cos_reader as reader
import training_downloads as dl
import training_receiver as receiver
import training_transfer as transfer
from training_api_client import TrainingError
from training_transfer import Location
from sample_data import DESTINATIONS

UID = "00000000-0000-4000-8000-000000000001"
BASE = f"training-outputs/demo/test/{UID}/changes/workspace/code/Example/checkpoints/cfg/exp/"
ROW = dict(id=UID, name="sample", state="SUCCEED", submitted="2024-01-17 10:15:30", ended="",
           started="", remote_id="", observed="")
DATA = {"model.safetensors": 15250000000, "metadata.pt": 4659, "assets/x/norm_stats.json": 4902,
        "COMPLETE": 27, "optimizer.pt": 26840000000}


def inventory():
    return dict(job_id=UID, configured=True, items=[
        dict(step=step, path="cos://" + reader.BUCKET + "/" + BASE + str(step) + "/",
             marked_complete=True, files=[dict(name=k, size=v) for k, v in DATA.items()])
        for step in (19999, 20000)])


def tree(action, key):
    assert action == "tree"
    return [(key + k, v, '"abcd-1"') for k, v in DATA.items()]


def test_file(data=b"test", path="folder/test.log"):
    return dict(path=path, key=BASE + path, size=len(data), etag='"' + hashlib.md5(data).hexdigest() + '"')


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.cps = dl.checkpoints(ROW, inventory())
        self.cos = Mock()
        self.cos.request.side_effect = tree

    def test_download_types_size_order_and_structure(self):
        self.assertEqual([c.step for c in self.cps], ["20000", "19999"])
        self.assertEqual(self.cps[0].folder, "Example/exp")
        short = dl.model_files(self.cos, self.cps[:1], "inference")
        self.assertEqual(dl.download_size(sum(x["size"] for x in short)), "15.25 GB")
        self.assertEqual({x["path"] for x in short},
                         {"20000/model.safetensors", "20000/metadata.pt", "20000/assets/x/norm_stats.json"})
        both = dl.model_files(self.cos, self.cps, "full")
        self.assertEqual(len(both), 10)
        self.assertTrue(all(f["path"].endswith("/COMPLETE") for f in both[-2:]))
        self.assertEqual(dl.download_size(sum(x["size"] for x in both) // 2), "42.09 GB")
        subset = dl.model_files(self.cos, self.cps[:1], "custom",
                                {(self.cps[0].prefix, "COMPLETE"), (self.cps[0].prefix, "optimizer.pt")})
        self.assertEqual([f["path"] for f in subset], ["20000/optimizer.pt"])
        self.assertEqual(dl.with_folder(subset, "p/exp")[0]["path"], "p/exp/20000/optimizer.pt")

    def test_incomplete_is_never_preferred_over_complete(self):
        payload = inventory()
        payload["items"][-1]["marked_complete"] = False
        self.assertEqual(dl.checkpoints(ROW, payload)[0].step, "19999")

    def test_selected_job_and_source_must_match(self):
        for changed in (dict(state="FAILED"), dict(id="not-this-job")):
            with self.assertRaises(TrainingError):
                dl.checkpoints({**ROW, **changed}, inventory())
        for path in ("cos://elsewhere/test/", BASE.replace(UID, "other")+"19999/", "../19999/", BASE+"28/"):
            payload = inventory()
            payload["items"][0]["path"] = path
            with self.assertRaises(TrainingError):
                dl.checkpoints(ROW, payload)
        self.cos.request.side_effect = lambda a, k: tree(a,k)[:-1]
        with self.assertRaises(TrainingError):
            dl.model_files(self.cos, self.cps, "full")

    def test_browser_combines_directories_and_drops_partial_markers(self):
        first = self.cps[0].prefix
        fs, count = dl.output_files(self.cos, {first, first + "metadata.pt", self.cps[1].prefix})
        self.assertEqual((len(fs), count), (10, 0))
        self.cos.request.side_effect = lambda a, k: tree(a, k) if a == "tree" else (k, 27, '"a"', None)
        fs, count = dl.output_files(self.cos, {first+"COMPLETE", first+"metadata.pt"})
        self.assertEqual((len(fs), count), (1, 1))
        self.assertEqual(fs[0]["path"], "metadata.pt")
        with self.assertRaises(TrainingError):
            dl.output_files(self.cos, {first+"COMPLETE"})

    def test_profiles_are_distinct_but_share_one_host_and_store_no_secrets(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(transfer, "LOCATIONS", Path(tmp)/"places"):
            self.assertEqual(transfer.locations(), [])
            transfer.save_locations(DESTINATIONS, [])
            rows = transfer.locations()
            self.assertEqual([r.host for r in rows], ["gpu-test"] * 2)
            self.assertNotEqual(rows[0].root, rows[1].root)
            transfer.save_locations(rows[::-1], rows)
            self.assertEqual(transfer.locations(), rows[::-1])
            self.assertEqual(set(json.loads(transfer.LOCATIONS.read_text())[0]), {"host", "name", "root"})
            with self.assertRaises(TrainingError):
                transfer.save_locations(rows, rows)
            with self.assertRaises(TrainingError):
                transfer.save_locations([rows[0]] * 2, rows[::-1])
        for host, root in [("-o", "/ok"), ("user;cmd", "/ok"), ("a", "/"), ("b", "/foo/../bar")]:
            with self.assertRaises(TrainingError):
                Location("x", host, root)


class ReceiverTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = str(Path(tmp.name).resolve())
        self.folder = Path(self.root) / "folder"
        self.f = test_file()
        self.target = Path(self.root) / self.f["path"]

    def test_preflight_has_no_side_effects_and_respects_space(self):
        saved, (_, need, _) = receiver.preflight(self.root, [self.f])
        self.assertEqual((saved, need), ([(0, False)], 4))
        self.assertFalse(self.folder.exists())
        with patch("os.fstatvfs", return_value=Mock(f_bavail=1, f_frsize=4096)):
            self.assertFalse(receiver.preflight(self.root, [self.f])[1][-1])

    def test_verify_does_not_treat_a_complete_size_part_as_final(self):
        self.folder.mkdir()
        (self.folder / receiver.partial(self.f)).write_bytes(b"test")
        request = json.dumps({"root": self.root, "op": "verify", "files": [self.f]})
        with patch("builtins.input", return_value=request), patch.object(receiver, "emit") as emit:
            receiver.serve([self.root])
        emit.assert_called_once_with("verified", [False])
        self.assertFalse(self.target.exists())

    def test_disk_io_errors_are_reported_distinctly(self):
        self.assertIn("磁盘 I/O 错误", receiver.io_error(OSError(errno.EIO, "io error")))
        self.assertNotIn("磁盘 I/O 错误", receiver.io_error(OSError(errno.EACCES, "denied")))

    def test_rejects_traversal_symlinks_collisions_and_non_cos(self):
        for name in ("../test.log", "/root/test.log", "folder//test.log", ".qdl-abc.part", "a\\b"):
            with self.assertRaises(receiver.Refuse):
                receiver.validate([dict(self.f, path=name)])
        with self.assertRaises(receiver.Refuse):
            receiver.validate([dict(self.f, key="workspace/test.log")])
        with self.assertRaises(receiver.Refuse):
            receiver.validate([self.f, self.f])
        self.folder.symlink_to(self.root)
        with self.assertRaises(OSError):
            receiver.preflight(self.root, [self.f])
        self.folder.unlink()
        self.folder.mkdir()
        self.target.write_bytes(b"safe")
        with self.assertRaises(receiver.Refuse):
            receiver.preflight(self.root, [self.f])
        self.assertEqual(self.target.read_bytes(), b"safe")

    def write(self, data, offset):
        response = io.BytesIO(data)
        response.status = 206
        response.headers = {"Content-Range": f"bytes {offset}-3/4", "ETag": self.f["etag"],
                            "Content-Length": str(4 - offset)}
        with (patch.object(receiver, "get_range", return_value=response) as get,
              patch.object(receiver, "alive"), patch.object(receiver, "emit"),
              patch("builtins.input", return_value='["mock",null]'),
              receiver.directory(str(self.folder), create=True) as (fd, _)):
            receiver.write_file(fd, self.f, 0)
            get.assert_called_once_with("mock", self.f, offset)

    def test_interrupted_file_resumes_then_installs_atomically(self):
        with self.assertRaises(ConnectionError):
            self.write(b"te", 0)
        self.assertFalse(self.target.exists())
        self.assertEqual(receiver.preflight(self.root, [self.f])[1][1], 2)
        self.write(b"st", 2)
        self.assertEqual(self.target.read_bytes(), b"test")
        self.assertEqual(list(self.folder.iterdir()), [self.target])

    def test_corrupt_download_does_not_publish(self):
        with self.assertRaises(receiver.Refuse):
            self.write(b"bad!", 0)
        self.assertFalse(self.target.exists())
        self.assertEqual((self.folder / receiver.partial(self.f)).read_bytes(), b"bad!")
        self.assertEqual(receiver.preflight(self.root, [self.f])[0], [(4, False)])

    @patch.object(receiver, "HOST", "bucket.invalid")
    def test_rejects_untrusted_or_wrong_object_url_before_request(self):
        for url in ("http://example.invalid", "https://"+receiver.HOST+"/other?X-Amz-Signature=abc"):
            with self.assertRaises(receiver.Refuse):
                receiver.get_range(url, self.f, 0)

    def test_received_url_never_appears_in_ssh_command(self):
        url = "https://example.invalid/?X-Amz-Signature=private-test"
        fake = Mock()
        fake.request.return_value = [self.f["key"], 4, self.f["etag"], None, url]
        a, b = socket.socketpair()
        with a, b:
            b.sendall(b'["space",10000000000,4,true]\n["ticket",0]\n["direct",0,8]\n["progress",0,4]\n["done"]\n')
            channels = transfer.Channels()
            route = Mock()
            with patch.object(channels, "channel", return_value=a):
                channels.exchange(DESTINATIONS[0], [self.f], cos=fake, progress=Mock(),
                                  stop=threading.Event(), route=route)
            request, ticket = b.recv(8192).decode().splitlines()
        route.assert_called_once_with("COS 直连 · 最多 8 路并行")
        self.assertNotIn(url, request)
        self.assertIn(url, ticket)
        self.assertNotIn(url, transfer.receiver_command([self.root]))

    def test_verify_protocol_requires_one_boolean_per_file(self):
        for response, expected in ((b'["verified",[true]]\n', [True]),
                                   (b'["verified",[false]]\n', [False]),
                                   (b'["verified",[]]\n', None),
                                   (b'["verified",[1]]\n', None)):
            a, b = socket.socketpair()
            with a, b:
                b.sendall(response)
                channels = transfer.Channels()
                with patch.object(channels, "channel", return_value=a):
                    if expected is None:
                        with self.assertRaises(TrainingError):
                            channels.exchange(DESTINATIONS[0], [self.f], verify=True)
                    else:
                        self.assertEqual(channels.exchange(DESTINATIONS[0], [self.f], verify=True), expected)
                request = json.loads(b.recv(8192))
                self.assertEqual(request["op"], "verify")

    def test_cos_reader_tree_and_range_relay(self):
        cos = Mock()
        key = self.f["key"]
        cos.list_objects.side_effect = [
            {"Contents":[{"Key":BASE, "Size":0}], "NextMarker":BASE, "IsTruncated":True},
            {"Contents":[{"Key":key, "Size":4, "ETag":"abc"}]}]
        self.assertEqual(reader.tree(cos, BASE), [[key, 4, "abc"]])
        cos.get_object.return_value = dict(Body=io.BytesIO(b"st"), ETag="abc", ContentLength=2)
        out = io.BytesIO()
        with patch.object(sys, "stdout", Mock(buffer=out)):
            reader.stream(cos, key, 2, 4, "abc")
        self.assertEqual(out.getvalue(), b"st")
        cos.get_object.assert_called_once_with(Bucket=reader.BUCKET, Key=key, IfMatch="abc", Range="bytes=2-3")


class ParallelReceiverTests(unittest.TestCase):
    def setUp(self):
        self.data = bytes(range(139))
        self.f = test_file(self.data)
        self.stream = tempfile.TemporaryFile()
        self.addCleanup(self.stream.close)
        self.stream.write(self.data[:7])
        self.requested = []
        self.replies = []
        for p in (
            patch.object(receiver, "BLOCK", 4),
            patch.object(receiver, "PART_BYTES", 16),
            patch.object(receiver, "alive"),
            patch.object(receiver, "emit", side_effect=lambda *v: self.replies.append(v)),
            patch("builtins.input", return_value='["mock",null]'),
        ):
            p.start()
            self.addCleanup(p.stop)

    def written(self):
        self.stream.seek(0)
        return self.stream.read()

    def response(self, url, f, start, end, connections=None):
        self.requested.append((start, end))
        obj = io.BytesIO(self.data[start:end])
        obj.status = 206
        obj.headers = {"Content-Range": f"bytes {start}-{end-1}/{len(self.data)}",
                       "Content-Length": str(end-start), "ETag": self.f["etag"]}
        return obj

    def test_parallel_out_of_order_resume_hashes_only_the_contiguous_prefix(self):
        gate = threading.Barrier(receiver.PARALLEL, timeout=3)

        def get(url, f, start, end, connections=None):
            if start < 7 + 16 * receiver.PARALLEL:
                gate.wait()
            return self.response(url, f, start, end)

        with patch.object(receiver, "get_range", side_effect=get):
            receiver.receive(self.stream, self.f, 0, 7)
        self.assertEqual(self.written(), self.data)
        self.assertIn(("direct", 0, receiver.PARALLEL), self.replies)
        self.assertEqual(sorted(self.requested), [(a, min(a+16, 139)) for a in range(7, 139, 16)])

    @patch.object(receiver, "HOST", "bucket.invalid")
    def test_connection_reuse_and_exact_range_headers(self):
        url = "https://" + receiver.HOST + "/" + self.f["key"] + "?X-Amz-Signature=testing"
        pool = receiver.Connections()
        pool.proxy = False
        replies = []
        for start in (7, 23):
            obj = self.response(url, self.f, start, start + 16)
            obj.will_close, obj.length = False, 0
            replies.append(obj)
        with patch.object(receiver.http.client, "HTTPSConnection") as https:
            conn = https.return_value
            conn.getresponse.side_effect = replies
            for start in (7, 23):
                with receiver.get_range(url, self.f, start, start + 16, pool) as res:
                    receiver.check_range(res, self.f, start, start + 16)
                    self.assertEqual(len(res.read()), 16)
                headers = conn.request.call_args.kwargs["headers"]
                self.assertEqual(headers["Range"], f"bytes={start}-{start+15}")
                self.assertEqual(headers["If-match"], self.f["etag"])
            https.assert_called_once_with(receiver.HOST, timeout=8)
            pool.close()
            conn.close.assert_called_once()

    def test_slow_connection_retries_from_next_byte(self):
        blocks = receiver.queue.SimpleQueue()
        stop = Mock()
        stop.is_set.return_value = False
        stop.wait.return_value = False
        with patch.object(receiver, "get_range", side_effect=self.response), \
                patch.object(receiver.time, "monotonic", side_effect=[0, 5, 6, 7, 8, 9]):
            receiver.fetch_part("mock", self.f, 7, 23, blocks, stop, None)
        self.assertEqual(self.requested, [(7, 23), (11, 23)])
        self.assertEqual(b"".join(blocks.get_nowait() for _ in range(4)), self.data[7:23])

    def test_range_disconnect_retries_only_tail(self):
        def get(url, f, start, end, connections=None):
            obj = self.response(url, f, start, end)
            if start == 23:
                obj.truncate(8)
            return obj

        with patch.object(receiver, "get_range", side_effect=get):
            receiver.receive(self.stream, self.f, 0, 7)
        self.assertIn((31, 39), self.requested)
        self.assertEqual(self.written(), self.data)

    def test_wrong_etag_cannot_publish_chunks_or_fall_back(self):
        def get(url, f, start, end, connections=None):
            obj = self.response(url, f, start, end)
            if start == 23:
                obj.headers["ETag"] = '"changed"'
            return obj

        with patch.object(receiver, "get_range", side_effect=get), self.assertRaises(receiver.Refuse):
            receiver.receive(self.stream, self.f, 0, 7)
        self.assertEqual(self.written(), self.data[:23])
        self.assertNotIn("relay", [v[0] for v in self.replies])

    def test_pause_preserves_prefix_then_resumes(self):
        def check_pause():
            if self.stream.tell() >= 27:
                raise EOFError

        with patch.object(receiver, "get_range", side_effect=self.response):
            with patch.object(receiver, "alive", side_effect=check_pause), self.assertRaises(EOFError):
                receiver.receive(self.stream, self.f, 0, 7)
            self.assertEqual(self.written(), self.data[:27])
            receiver.receive(self.stream, self.f, 0, 27)
        self.assertEqual(self.written(), self.data)

    def test_exhausted_network_retries_relay_only_uncommitted_data(self):
        def get(url, f, start, end, connections=None):
            if start == 39:
                raise TimeoutError
            return self.response(url, f, start, end)
        with patch.object(receiver, "get_range", side_effect=get), \
                patch.object(receiver.sys, "stdin", Mock(buffer=io.BytesIO(self.data[39:]))):
            receiver.receive(self.stream, self.f, 0, 7)
        self.assertIn(("relay", 0, 39), self.replies)
        self.assertEqual(self.written(), self.data)

    def test_ticket_refresh_without_restarting_file(self):
        with patch.object(receiver, "REFRESH_AFTER", 0), \
                patch.object(receiver, "get_range", side_effect=self.response):
            receiver.receive(self.stream, self.f, 0, 7)
        self.assertGreater(self.replies.count(("ticket", 0)), 1)
        self.assertEqual(self.written(), self.data)


class QueueTests(unittest.TestCase):
    def test_history_rechecks_current_files_after_mount_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "history.sqlite3"
            first = dl.Downloads(history=path)
            self.addCleanup(first.close)
            job = dl.Download("model", DESTINATIONS[1], [test_file()], state="已完成", transferred=4)
            first._save_history(job)
            restored = dl.Downloads(history=path)
            self.addCleanup(restored.close)
            job = restored.items[0]
            self.assertEqual(job.display_state, "待核验")

            def exchange(dest, files, *, verify=False):
                return [False] if verify else [100, 2, True]

            with patch.object(restored.channels, "exchange", side_effect=exchange):
                self.assertTrue(restored.recheck_completed())
                restored._verification_worker.join(3)
            self.assertEqual((job.state, job.display_state, job.display_transferred), ("已完成", "待续传", 2))
            self.assertIn("按 R 续传", job.detail)

            with patch.object(restored.channels, "exchange", return_value=[True]):
                self.assertTrue(restored.recheck_completed())
                restored._verification_worker.join(3)
            self.assertEqual((job.display_state, job.display_transferred), ("已完成", 4))

            with patch.object(restored.channels, "exchange", side_effect=TrainingError("离线")):
                self.assertTrue(restored.recheck_completed())
                restored._verification_worker.join(3)
            self.assertEqual(job.display_state, "待核验")
            self.assertNotIn("缺少", job.detail)

    def test_old_history_check_cannot_override_a_new_attempt(self):
        downloads = dl.Downloads()
        self.addCleanup(downloads.close)
        job = dl.Download("model", DESTINATIONS[1], [test_file()], state="已完成", transferred=4)
        downloads.items.append(job)
        entered, release = threading.Event(), threading.Event()

        def exchange(dest, files, *, verify=False):
            entered.set()
            self.assertTrue(release.wait(3))
            return [False] if verify else [100, 2, True]

        with patch.object(downloads.channels, "exchange", side_effect=exchange):
            self.assertTrue(downloads.recheck_completed())
            self.assertTrue(entered.wait(3))
            # A newly completed retry must not inherit an earlier check result.
            with downloads._lock:
                job.generation += 1
                job.inspection = "ok"
            release.set()
            downloads._verification_worker.join(3)
        self.assertEqual(job.display_state, "已完成")

    def test_finished_download_remains_in_history_and_can_be_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "history.sqlite3"
            activity = Mock()
            downloads = dl.Downloads(activity, history=path)
            self.addCleanup(downloads.close)
            job = dl.Download("model · 20000", DESTINATIONS[1], [test_file()])

            def exchange(dest, files, *, progress=None, verify=False, **kwargs):
                if verify:
                    return [True] * len(files)
                progress(0, files[0]["size"])
                return True

            with patch.object(downloads.channels, "exchange", side_effect=exchange):
                downloads.add(job)
                worker = downloads._worker
                if worker:
                    worker.join(3)
            self.assertEqual(job.state, "已完成")
            activity.add.assert_called_with("下载完成  model · 20000  → models-b", "success")
            restored = dl.Downloads(history=path)
            self.addCleanup(restored.close)
            self.assertEqual(len(restored.items), 1)
            saved = restored.items[0]
            self.assertEqual((saved.state, saved.dest, saved.files), ("已完成", job.dest, job.files))
            self.assertFalse(restored.active)
            restored.remove(saved)
            again = dl.Downloads(history=path)
            self.addCleanup(again.close)
            self.assertEqual(again.items, [])

    def test_interrupted_download_returns_paused_and_can_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "history.sqlite3"
            first = dl.Downloads(history=path)
            self.addCleanup(first.close)
            job = dl.Download("interrupted", DESTINATIONS[0], [test_file()], state="下载中")
            first._save_history(job)
            restored = dl.Downloads(history=path)
            self.addCleanup(restored.close)
            saved = restored.items[0]
            self.assertEqual(saved.state, "已暂停")
            self.assertIn("续传", saved.detail)
            with patch.object(restored.channels, "exchange",
                              side_effect=lambda dest, files, **kw: [True]*len(files) if kw.get("verify") else True):
                restored.add(saved)
                worker = restored._worker
                if worker:
                    worker.join(3)
            self.assertEqual(saved.state, "已完成")
            again = dl.Downloads(history=path)
            self.addCleanup(again.close)
            self.assertEqual(again.items[0].state, "已完成")

    def test_removing_just_finished_job_does_not_restore_its_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "history.sqlite3"
            downloads = dl.Downloads(history=path)
            self.addCleanup(downloads.close)
            job = dl.Download("finished", DESTINATIONS[0], [test_file()])
            entered, release, remover_started = threading.Event(), threading.Event(), threading.Event()
            save = downloads._save_history

            def delayed_save(current):
                if current.state == "已完成":
                    entered.set()
                    self.assertTrue(release.wait(3))
                return save(current)

            def remove():
                remover_started.set()
                downloads.remove(job)

            with patch.object(downloads, "_save_history", side_effect=delayed_save), \
                    patch.object(downloads.channels, "exchange",
                                 side_effect=lambda dest, files, **kw: [True]*len(files) if kw.get("verify") else True):
                downloads.add(job)
                self.assertTrue(entered.wait(3))
                worker = downloads._worker
                remover = threading.Thread(target=remove)
                remover.start()
                self.assertTrue(remover_started.wait(3))
                release.set()
                remover.join(3)
                if worker:
                    worker.join(3)
            again = dl.Downloads(history=path)
            self.addCleanup(again.close)
            self.assertEqual(again.items, [])

    def test_download_failure_is_not_reported_as_complete(self):
        activity = Mock()
        downloads = dl.Downloads(activity)
        self.addCleanup(downloads.close)
        job = dl.Download("broken", DESTINATIONS[1], [test_file()])
        with patch.object(downloads.channels, "exchange", side_effect=TrainingError("连接中断")):
            downloads.add(job)
            worker = downloads._worker
            if worker:
                worker.join(3)
        self.assertEqual(job.state, "失败")
        activity.add.assert_called_once_with("下载失败  broken  → models-b", "warning")

    def test_received_done_without_final_file_is_a_failure(self):
        activity = Mock()
        downloads = dl.Downloads(activity)
        self.addCleanup(downloads.close)
        job = dl.Download("incomplete", DESTINATIONS[1], [test_file()])
        with patch.object(downloads.channels, "exchange",
                          side_effect=lambda dest, files, **kw: [False] if kw.get("verify") else True):
            downloads.add(job)
            worker = downloads._worker
            if worker:
                worker.join(3)
        self.assertEqual(job.state, "失败")
        self.assertIn("尚未全部完成", job.detail)
        activity.add.assert_called_once_with("下载失败  incomplete  → models-b", "warning")

    def test_unconfirmed_transfer_does_not_become_completed(self):
        downloads = dl.Downloads()
        self.addCleanup(downloads.close)
        job = dl.Download("no-confirmation", DESTINATIONS[0], [test_file()])
        with patch.object(job.stop, "wait", return_value=False), \
                patch.object(downloads.channels, "exchange", return_value=False) as exchange:
            downloads.add(job)
            worker = downloads._worker
            if worker:
                worker.join(3)
        self.assertEqual(job.state, "失败")
        self.assertEqual(exchange.call_count, 3)

    def test_resume_speed_excludes_existing_bytes_and_smooths_bursts(self):
        dlq = dl.Downloads()
        self.addCleanup(dlq.close)
        job = dl.Download("resumed", DESTINATIONS[0], [test_file(), test_file(b"x"*256, "folder/b")])
        job.index, job.transferred = 1, 104

        def exchange(dest, files, *, progress=None, verify=False, **kwargs):
            if verify:
                return [True] * len(files)
            progress(0, 4)
            self.assertEqual(job.transferred, 104)
            progress(1, 100)
            progress(1, 150)
            self.assertEqual(job.speed, 10)
            progress(1, 150)
            self.assertEqual(job.speed, 5)
            progress(1, 150)
            self.assertEqual(job.speed, 0)
            return True

        with patch.object(dlq.channels, "exchange", side_effect=exchange), \
                patch.object(dl.time, "monotonic", side_effect=[0, 0, 5, 10, 16]):
            dlq._transfer(job)

    def test_cancel_requeue_and_collision(self):
        downloads = dl.Downloads()
        self.addCleanup(downloads.close)
        job = dl.Download("one", DESTINATIONS[0], [test_file()])
        other = dl.Download("two", DESTINATIONS[1], [test_file()])
        waiting = threading.Event()
        launched = []

        def exchange(dest, files, *, stop, progress=None, verify=False, **kwargs):
            if verify:
                return [True] * len(files)
            launched.append(dest)
            if len(launched) == 1:
                waiting.set()
                stop.wait(4)
                return
            progress(0,4)
            return True

        with patch.object(downloads.channels, "exchange", side_effect=exchange):
            downloads.add(job)
            self.assertTrue(waiting.wait(2))
            with self.assertRaises(TrainingError):
                downloads.add(dl.Download("same", job.dest, job.files))
            downloads.add(other)
            self.assertEqual(other.state, "排队中")
            worker = downloads._worker
            downloads.pause(job)
            worker.join(3)
            self.assertEqual((job.state, other.state), ("已暂停","已完成"))
            downloads.add(job)
            worker = downloads._worker
            if worker:
                worker.join(3)
            self.assertEqual(job.state, "已完成")
            self.assertEqual(launched, [job.dest, other.dest, job.dest])
            self.assertEqual(len(downloads.items), 2)
