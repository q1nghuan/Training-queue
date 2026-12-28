"""Offline checks for the portable queue."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from zipfile import ZipFile

import build_portable
import training_watch as watch

ROOT = Path(__file__).resolve().parents[1]


class QueueLayoutTests(unittest.TestCase):
    def test_portable_package_excludes_private_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for rel in build_portable.INCLUDE:
                f = root / rel
                f.parent.mkdir(exist_ok=True)
                f.write_text("example")
            (root / "tasks").mkdir()
            for rel in ("config/.env", "config/.env.bak", "config/training_watch.local.json",
                        "tasks/training_tasks.json", "tasks/private.sh"):
                (root / rel).write_text("private-content")
            with ZipFile(build_portable.build(root)) as z:
                self.assertFalse(any(b"private-content" in z.read(n) for n in z.namelist()))
                self.assertNotIn("training_queue/config/.env", z.namelist())
                self.assertNotIn("training_queue/config/training_watch.local.json", z.namelist())
                self.assertEqual(json.loads(z.read("training_queue/tasks/training_tasks.json"))["待确认"], [])
                self.assertEqual(json.loads(z.read("training_queue/tasks/training_tasks.json"))["待提交"], [])
                self.assertIn("training_queue/src/training_session.py", z.namelist())

    def test_entrypoints_and_defaults(self):
        self.assertEqual(watch.TASKS, ROOT / "tasks/training_tasks.json")
        self.assertEqual(watch.CONFIG, ROOT / "config/training_watch.example.json")
        for relative in ("queue", "src/start_queue.command", "src/view_cos.command"):
            self.assertTrue(os.access(ROOT / relative, os.X_OK), relative)

    def test_launcher_outside_installation(self):
        with tempfile.TemporaryDirectory(prefix="queue test ") as tmp:
            tasks = Path(tmp) / "training_tasks.json"
            tasks.write_text("[]", encoding="utf-8")
            script = tasks.with_name("check.sh")
            script.write_text("echo PRIVATE_LAUNCH_CONTENT\n", encoding="utf-8")

            def run(*args):
                return subprocess.check_output(
                    [ROOT / "queue", "--config", watch.CONFIG, "--tasks", tasks, *args],
                    cwd=tmp, encoding="utf-8", timeout=15,
                )

            run("--add", "check-layout", "@check.sh")
            before = tasks.read_bytes()
            info = json.loads(run("--inspect", "check-layout"))
            self.assertEqual(info["queue"], watch.DRAFT)
            self.assertEqual(info["script"], "@check.sh")
            self.assertNotIn("PRIVATE_LAUNCH_CONTENT", str(info))
            self.assertIn(info["digest"], run("--offline"))
            self.assertEqual(tasks.read_bytes(), before)

    def test_named_mounts_in_inspection(self):
        cfg = watch.settings(watch.CONFIG)
        for rule in cfg.get("script_mounts", []):
            for script in rule["scripts"]:
                with self.subTest(script=script):
                    row = {"name": "test-layout", "command": "@" + script, "_draft": True}
                    info = watch.inspect_task(row, ROOT / "examples", cfg)
                    mount = rule["mount"]
                    self.assertTrue(any(
                        all(item[k] == mount[k] for k in ("source_path", "mount_path", "read_only"))
                        for item in info["mounts"]
                    ))
