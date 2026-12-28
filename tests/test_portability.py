"""Regression tests for a clean checkout, fail-closed cloud settings and local privacy."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import init_queue
import training_api_client as client
import training_cos_reader as reader
import training_outputs as outputs
import training_queue as queue
import training_transfer as transfer
import training_watch as watch
from sample_data import demo_config


class SetupTests(unittest.TestCase):
    def test_repeated_init_preserves_edits_and_creates_no_credentials(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            root = Path(tmp)
            for rel in ("config/training_watch.example.json", "examples/demo.sh"):
                dest = root / rel
                dest.parent.mkdir()
                shutil.copyfile(watch.ROOT / rel, dest)
            init_queue.initialize(root)
            self.assertFalse((root / "config/.env").exists())
            config = root / "config/training_watch.local.json"
            tasks = root / "tasks/training_tasks.json"
            self.assertEqual(watch.local_rows(tasks), [])
            self.assertEqual(watch.settings(config)["username"], "")
            watch.add_task(tasks, watch.settings(config), "my-job", "@demo.sh")
            script = root / "tasks/demo.sh"
            script.write_text("echo changed")
            config.write_text(json.dumps(demo_config()))
            before = [p.read_bytes() for p in (config, tasks, script)]
            init_queue.initialize(root)
            self.assertEqual(before, [p.read_bytes() for p in (config, tasks, script)])
            self.assertTrue(watch.local_rows(tasks)[0]["_draft"])

    def test_starter_tasks_are_drafts_and_have_expected_mounts(self):
        example = watch.ROOT / "examples/training_tasks.example.json"
        cfg = watch.settings(watch.CONFIG)
        self.assertFalse(watch.read_tasks(example, cfg))
        jobs = watch.read_tasks(example, cfg, include_drafts=True)
        self.assertEqual(list(jobs), ["demo", "train-example"])
        self.assertEqual([m["usage"] for m in jobs["demo"]["mounts"]], ["USER_CODE", "OUTPUT"])
        mount = jobs["train-example"]["mounts"][1]
        self.assertEqual(mount["usage"], "USER_DATA")
        self.assertTrue(mount["read_only"])
        self.assertIn(mount["mount_path"], jobs["train-example"]["command"])

    def test_local_menu_works_without_login_or_credentials(self):
        with (patch.dict(os.environ, {}, clear=True), patch("builtins.input", return_value="q"),
              patch("sys.stdin.isatty", return_value=True), patch("sys.stdout", io.StringIO()) as out,
              patch.object(watch, "account_options", side_effect=AssertionError("read credentials")),
              patch.object(watch, "login", side_effect=AssertionError("unexpected network"))):
            self.assertEqual(watch.main(["--menu", "--config", str(watch.CONFIG),
                                         "--tasks", str(watch.ROOT / "examples/training_tasks.example.json")]), 0)
            self.assertIn("待确认 2", out.getvalue())

    def test_unconfigured_platform_fails_before_password_prompt_or_network(self):
        with (patch.dict(os.environ, {}, clear=True), patch.object(watch, "ENV_FILE", None),
              patch.object(client.httpx, "Client", side_effect=AssertionError("unexpected HTTP")),
              patch.object(watch, "_secret", side_effect=AssertionError("password prompt")),
              redirect_stderr(io.StringIO()) as err):
            self.assertEqual(watch.main(["--config", str(watch.CONFIG), "--status"]), 1)
            self.assertIn("learning_url", err.getvalue())

    def test_only_https_origins_with_no_user_info_are_allowed(self):
        with patch.dict(os.environ, {"LEARNING_URL": "https://learn.invalid/",
                                    "LEARNING_AUTH_URL": "https://auth.invalid:8443"}):
            self.assertEqual(client.service_origins(), ("https://learn.invalid", "https://auth.invalid:8443"))
            for bad in ("http://example.invalid", "https://other@host.invalid", "https://example.invalid/api",
                        "https://example.invalid#x", "https://example.invalid:bad", "https://foo.invalid?q=x"):
                with self.subTest(bad=bad), self.assertRaises(client.TrainingError):
                    client.service_origins(bad)

    def test_no_template_request_leaves_the_machine(self):
        spec = queue.load_jobs(watch.ROOT / "examples/training_queue.example.json")["example-a"]
        api = queue.QueueAPI(Mock(), {})
        for operation in (lambda: api.preview(spec), lambda: api.start("example", spec)):
            with self.assertRaisesRegex(client.TrainingError, "REPLACE_"):
                operation()
        api._client.post.assert_not_called()


class StorageTests(unittest.TestCase):
    def setUp(self):
        for module, names in ((reader, ("BUCKET", "REGION", "ROOT", "INTERNAL", "USE_MODULE")),
                              (outputs, ("SSH_HOST", "CONFIG_DIR"))):
            for name in names:
                self.addCleanup(setattr, module, name, getattr(module, name))
        self.cfg = demo_config()
        self.output = self.cfg["defaults"]["mounts"][-1]
        self.output.update(bucket="example-bucket", region="test-region", source_path="outputs/project/")

    def test_missing_bucket_blocks_both_local_and_ssh_connections(self):
        cfg = watch.settings(watch.CONFIG)
        with patch.object(outputs.subprocess, "Popen") as spawn:
            for ssh_host in ("", "example-relay"):
                cfg["cos"]["ssh_host"] = ssh_host
                outputs.configure_storage(cfg)
                with self.assertRaisesRegex(client.TrainingError, "OUTPUT"):
                    outputs.Connection()
            spawn.assert_not_called()

    def test_configured_prefix_is_enforced_on_reader_and_receiver(self):
        outputs.configure_storage(self.cfg)
        self.assertEqual(reader.ROOT, "outputs/project/")
        reader.check_key("outputs/project/task/console.log")
        for path in ("outputs/other/", "outputs/project/../task", "outputs/project//task"):
            with self.assertRaises(ValueError):
                reader.check_key(path)
        command = shlex.split(transfer.receiver_command(["/models"]))
        self.assertEqual(command[-2:], ["example-bucket.cos.test-region.myqcloud.com", reader.ROOT])
        command[0] = sys.executable
        req = dict(op="verify", root="/models", files=[
            dict(path="file", size=1, etag="tag", key="outputs/other/file")])
        result = subprocess.run(command, input=json.dumps(req) + "\n", text=True, capture_output=True,
                                check=True, timeout=10)
        self.assertEqual(json.loads(result.stdout)[0], "error")

    def test_invalid_storage_and_ssh_options_are_rejected(self):
        for host in ("-v", "host;cmd", "user@host"):
            self.cfg["cos"]["ssh_host"] = host
            with self.assertRaises(client.TrainingError):
                outputs.configure_storage(self.cfg)
        self.cfg["cos"]["ssh_host"] = ""
        for path in ("", "/", "/absolute/", "outputs/../other/", "outputs//other/"):
            self.output["source_path"] = path
            with self.assertRaises(client.TrainingError):
                outputs.configure_storage(self.cfg)

    def test_worker_command_never_contains_credentials(self):
        self.cfg["cos"].update(ssh_host="test-relay", internal=True)
        outputs.configure_storage(self.cfg)
        with patch.dict(os.environ, {"COS_SECRET_KEY": "private-value", "COS_SECRET_ID": "private-id"}):
            command, cwd = outputs.worker_args()
        self.assertIsNone(cwd)
        self.assertEqual(command[-2], "test-relay")
        for secret in ("private-value", "private-id"):
            self.assertNotIn(secret, str(command))
        self.assertEqual(json.loads(shlex.split(command[-1])[-1]),
                         ["example-bucket", "test-region", "outputs/project/", True, False])
