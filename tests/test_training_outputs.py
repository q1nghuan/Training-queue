"""Exercise the read-only output browser without SSH or platform credentials."""

import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from io import BytesIO, StringIO
from unittest.mock import Mock, patch

import training_cos_reader as reader
import training_outputs as outputs
import training_watch as watch
from training_outputs import Outputs


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        for obj, attr, value in ((outputs, "CONFIG_DIR", ""), (outputs, "SSH_HOST", ""),
                                 (reader, "BUCKET", "test-bucket"), (reader, "REGION", "test-region")):
            change = patch.object(obj, attr, value)
            change.start()
            self.addCleanup(change.stop)

    def test_no_host_uses_isolated_local_python(self):
        with patch.object(outputs.subprocess, "Popen") as spawn:
            conn = outputs.Connection()
            self.assertEqual(spawn.call_args.args[0][:5], [sys.executable, "-I", "-B", "-u", "-c"])
            self.assertIsNone(spawn.call_args.kwargs["cwd"])
            conn.close()

    def test_optional_credential_module_loaded_only_from_explicit_directory(self):
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(outputs, "CONFIG_DIR", tmp),
              patch.object(outputs.subprocess, "Popen") as spawn):
            conn = outputs.Connection()
            self.assertEqual(spawn.call_args.args[0][:4], [sys.executable, "-B", "-u", "-c"])
            self.assertEqual(spawn.call_args.kwargs["cwd"], tmp)
            conn.close()

    def test_explicit_ssh_host_and_quoted_directory(self):
        with (patch.object(outputs, "SSH_HOST", "relay-test"),
              patch.object(outputs, "CONFIG_DIR", "/path with space"),
              patch.object(outputs.subprocess, "Popen") as spawn):
            conn = outputs.Connection()
            args = spawn.call_args.args[0]
            self.assertEqual(args[0], "ssh")
            self.assertEqual(args[-2], "relay-test")
            self.assertIn("cd '/path with space' &&", args[-1])
            self.assertIn("StrictHostKeyChecking=yes", args)
            self.assertIsNone(spawn.call_args.kwargs["cwd"])
            conn.close()


class ReaderTests(unittest.TestCase):
    def test_directory_pagination_and_beijing_time(self):
        client = Mock()
        stamp = datetime(2024, 1, 16, 16, 10, tzinfo=timezone.utc)
        root = "training-outputs/"
        client.list_objects.side_effect = [
            {"Contents": [{"Key": root, "Size": 0}, {"Key": root + "a.txt", "Size": 6,
                                                       "LastModified": stamp}],
             "CommonPrefixes": [{"Prefix": root + "b/"}],
             "IsTruncated": True, "NextMarker": root + "b/"},
            {"CommonPrefixes": [{"Prefix": root + "demo/"}, {"Prefix": "workspace/"}]},
        ]
        self.assertEqual(reader.listing(client, root),
                         [("b/", None, ""), ("demo/", None, ""), ("a.txt", 6, "2024-01-17 00:10:00")])
        client.list_objects.assert_called_with(Bucket=reader.BUCKET, Prefix=root, Delimiter="/",
                                               MaxKeys=1000, Marker=root + "b/")

    def test_no_workspace_parent_or_binary_access(self):
        client = Mock()
        for prefix in ("", "/", "workspace/demo/", "training-outputs/../", "training-outputs/./",
                       "training-outputs-x/", "training-outputs/demo\\x/"):
            with self.subTest(prefix=prefix), self.assertRaises(ValueError):
                reader.listing(client, prefix)
        for key in ("workspace/test.log", "training-outputs/demo/../x.log",
                    "training-outputs/demo/model.pt", "training-outputs/demo/model.safetensors"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                reader.preview(client, key)
        self.assertEqual(client.method_calls, [])

    def test_bounded_tail_and_empty_file(self):
        client = Mock()
        key = "training-outputs/demo/job/console.log"
        client.head_object.return_value = {"ContentLength": 100000}
        data = BytesIO("\n".join(str(i) for i in range(80)).encode())
        client.get_object.return_value = {"Body": data}
        self.assertEqual(reader.preview(client, key)[2], [str(i) for i in range(40, 80)])
        client.get_object.assert_called_once_with(Bucket=reader.BUCKET, Key=key,
                                                  Range="bytes=34464-99999")
        self.assertTrue(data.closed)
        client.head_object.return_value = {"ContentLength": 0}
        self.assertEqual(reader.preview(client, key), [0, "", []])
        self.assertEqual(client.get_object.call_count, 1)

    def test_remote_error_message_does_not_leak(self):
        client = Mock()
        client.list_objects.side_effect = RuntimeError("secret")
        result = StringIO()
        with (patch.object(reader, "connect", return_value=client),
              patch("sys.stdin", StringIO('["list", "training-outputs/"]\n')),
              redirect_stdout(result)):
            reader.main()
        self.assertEqual(result.getvalue().strip(), '{"error": "read"}')


class BrowserTests(unittest.TestCase):
    def test_single_root_and_skip_single_subfolders_binary_metadata_only(self):
        browser = Outputs()
        browser.request = Mock(side_effect=[
            [("demo/", None, ""), ("../", None, ""), ("bad/key", 5, "")],
            [("job/", None, "")], [("id/", None, "")],
            [("model.pt", 1024**3, "")],
        ])
        browser.refresh()
        self.assertEqual(browser.current.prefix, "training-outputs/")
        self.assertEqual(len(browser.current.entries), 1)
        browser.enter(browser.current.entries[0])
        self.assertEqual(browser.current.prefix, "training-outputs/demo/job/id/")
        details = browser.details(browser.current.entries[0], preview=True)
        self.assertIn("1.0 GiB", "\n".join(details))
        self.assertEqual(browser.request.call_count, 4)
        self.assertTrue(browser.back())
        self.assertFalse(browser.back())

    def test_refresh_preserves_selected_name_and_handles_empty_filter(self):
        browser = Outputs()
        a, b = ("job-a/", None, ""), ("job-b/", None, "")
        browser.request = Mock(side_effect=[[b], [a, b], []])
        browser.refresh()
        browser.current.query = "JOB"
        browser.refresh()
        self.assertEqual(browser.current.pos, 1)
        browser.refresh()
        self.assertEqual(browser.current.pos, 0)
        self.assertFalse(browser.current.visible)

    def test_text_outputs_only_main_menu_reads_local_counts_and_neither_logs_in(self):
        for mode, keys in (("--outputs", ["q"]), ("--menu", ["o", "q", "0"])):
            result = StringIO()
            with (self.subTest(mode=mode), patch("sys.stdin.isatty", return_value=False),
                  patch.object(watch, "ENV_FILE", None),
                  patch("training_outputs.Connection") as conn,
                  patch.object(watch, "login", side_effect=AssertionError("training login")),
                  patch.object(watch, "local_rows", return_value=[{"_draft": True}]) as read,
                  patch("builtins.input", side_effect=keys), redirect_stdout(result)):
                conn.return_value.request.return_value = [("demo/", None, "")]
                self.assertEqual(watch.main([mode, "--config", str(watch.CONFIG), "--tasks", str(watch.CONFIG)]), 0)
                if mode == "--outputs":
                    read.assert_not_called()
                else:
                    read.assert_called_once_with(watch.CONFIG.resolve())
                    self.assertIn("待确认 1", result.getvalue())
                self.assertIn("training-outputs/", result.getvalue())
                conn.return_value.request.assert_called_once_with("list", "training-outputs/")
                conn.return_value.close.assert_called_once()
