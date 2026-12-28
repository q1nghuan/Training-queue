"""Exercise login and recovery with local dummy credentials and in-memory clients."""

from contextlib import contextmanager, nullcontext
import os
from pathlib import Path
import stat
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from sample_data import demo_config
import training_session as auth
import training_watch as watch


def client(actor="demo"):
    api = Mock(person={"id": actor, "username": "test-user"})
    api.jobs.return_value = {"items": [], "total": 0}
    return api


def denied(code=401):
    return watch.TrainingHTTPError(code, "mock auth failure")


class LoginTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.env = root / ".env"
        self.env.write_text("LEARNING_USERNAME=test-user\nLEARNING_PASSWORD='test-only'\n", encoding="utf-8")
        self.tasks = root / "training_tasks.json"
        self.tasks.write_text("[]")
        self.app = watch.QueueMenu(self.tasks, demo_config(), "test-user",
                                   fullscreen=True, env_file=self.env)
        for p in (
            patch.dict(os.environ, {"LEARNING_PASSWORD": "", "LEARNING_MFA_CODE": "", "LEARNING_USERNAME": ""}),
            patch.object(watch, "ENV_FILE", self.env),
            patch.object(watch.QueueAPI, "login", side_effect=AssertionError("unexpected network login")),
            patch.object(auth.subprocess, "run", side_effect=AssertionError("unexpected system notification")),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.app.close)

    def test_file_is_private_literal_and_only_used_for_selected_account(self):
        self.env.write_text("LEARNING_USERNAME=test-user\nLEARNING_PASSWORD='a ${HOME} # $中文'\n"
                            "LEARNING_MFA_CODE=old\nTRAINING_TEST_ONLY=not-exported\n", encoding="utf-8")
        self.env.chmod(0o644)
        self.assertEqual(auth.file_credentials(self.env), ("test-user", "a ${HOME} # $中文"))
        self.assertEqual(auth.account_options(None, "default", self.env), ("test-user", self.env))
        self.assertEqual(auth.account_options("someone", "default", self.env), ("someone", None))
        self.assertFalse(os.getenv("LEARNING_PASSWORD"))
        self.assertNotIn("TRAINING_TEST_ONLY", os.environ)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.env.stat().st_mode), 0o600)
            link = self.env.with_name("linked")
            link.symlink_to(self.env)
            with self.assertRaises(watch.TrainingError):
                auth.file_credentials(link)

    def test_local_commands_never_open_credentials(self):
        with patch.object(auth, "file_credentials", side_effect=AssertionError("read .env")), \
                patch("builtins.print"):
            for flag in ("--list", "--offline"):
                self.assertEqual(watch.main(["--tasks", str(self.tasks), flag]), 0)

    def test_idle_recovery_reads_updated_password_and_closes_both_sessions(self):
        self.app.cfg["poll_seconds"] = 0.05
        first, fresh = client(), client()
        refreshed = threading.Event()
        closed = []

        def query(**kwargs):
            refreshed.set()
            return {"items": [], "total": 0}
        fresh.jobs.side_effect = query
        first_active = iter([{"items": [], "total": 0}, denied()])

        def first_query(**kwargs):
            if kwargs.get("finished"):
                return {"items": [], "total": 0}
            result = next(first_active)
            if isinstance(result, Exception):
                raise result
            return result

        first.jobs.side_effect = first_query

        @contextmanager
        def opened(api):
            try:
                yield api
            finally:
                closed.append(api)

        with patch.object(watch.QueueAPI, "login", side_effect=[opened(first), opened(fresh)]) as login:
            self.app.startup_login(lambda *_: self.fail("unexpected prompt"))
            self.assertEqual(login.call_args.args, ("test-user", "test-only"))
            self.env.write_text("LEARNING_USERNAME=test-user\nLEARNING_PASSWORD=updated-only\n")
            self.assertTrue(refreshed.wait(2))
            with self.app.monitor.guard:
                self.assertIs(self.app.api, fresh)
                self.assertFalse(self.app.monitor.running)
                self.assertEqual(self.app.monitor.cloud[1:], (0, 0, 0))
            self.assertEqual(login.call_count, 2)
            self.assertEqual(login.call_args.args, ("test-user", "updated-only"))
            self.assertEqual(closed, [first])
            self.app.close()
        self.assertEqual(closed, [first, fresh])
        fresh.start.assert_not_called()
        self.assertNotIn("updated-only", str(self.app.events))
        self.assertNotIn("test-only", str(self.app.events))

    def test_403_does_not_login_or_retry(self):
        self.app.api = client()
        self.app.api.verify.side_effect = denied(403)
        with self.assertRaises(watch.TrainingHTTPError):
            self.app.online("history")
        self.assertTrue(self.app.monitor.expired.is_set())
        self.assertIn("403", self.app.monitor.failure)
        self.app.api.jobs.assert_not_called()

    def test_bad_initial_password_only_tried_once(self):
        with patch.object(watch.QueueAPI, "login", side_effect=denied()) as login:
            with self.assertRaises(watch.TrainingHTTPError):
                self.app.startup_login()
        login.assert_called_once()
        self.assertIsNone(self.app.api)
        self.assertIsNone(self.app._refresh_thread)

    def test_failed_renewal_pauses_background_and_never_loops(self):
        self.app.cfg["poll_seconds"] = 0.03
        self.app.api = client()
        self.app.api.jobs.side_effect = denied()
        with patch.object(watch.QueueAPI, "login", side_effect=denied()) as login:
            self.app._start_refresh()
            self.assertTrue(self.app.monitor.expired.wait(2))
            self.assertFalse(self.app._refresh_stop.wait(0.12))
            login.assert_called_once()
        self.assertIn("拒绝", self.app.monitor.failure)
        self.assertNotIn("test-only", self.app.monitor.failure)

    def test_mfa_must_be_entered_interactively(self):
        self.env.write_text("LEARNING_PASSWORD=test-only\nLEARNING_MFA_CODE=stale\n")
        self.app.api = client()
        self.app.api.verify.side_effect = denied()

        def challenge(user, password, *, mfa, **services):
            self.assertEqual(mfa(), "new-code")
            return nullcontext(client())

        with patch.object(watch.QueueAPI, "login", side_effect=challenge), \
                patch.object(auth.subprocess, "run", side_effect=None) as note:
            with self.assertRaisesRegex(auth.RenewalError, "动态验证码"):
                self.app.online("history")
            self.assertTrue(self.app.monitor.expired.is_set())
            self.assertNotIn("test-only", str(note.call_args))
            prompt = Mock(return_value="new-code")
            self.app.online("history", prompt)
            prompt.assert_called_once_with("动态验证码", True)
            self.assertFalse(self.app.monitor.expired.is_set())

    def test_actor_change_fails_closed(self):
        self.app.api = client()
        self.app.api.verify.side_effect = denied()
        wrong = client("somebody-else")
        with patch.object(watch.QueueAPI, "login", return_value=nullcontext(wrong)):
            with self.assertRaisesRegex(auth.RenewalError, "原会话"):
                self.app.online("history")
        self.assertTrue(self.app.monitor.expired.is_set())
        wrong.jobs.assert_not_called()

    def test_repeated_401_after_login_does_not_try_another_password(self):
        self.app.api = client()
        self.app.api.jobs.side_effect = denied()
        fresh = client()
        fresh.jobs.side_effect = denied()
        with patch.object(watch.QueueAPI, "login", return_value=nullcontext(fresh)) as login:
            with self.assertRaises(watch.TrainingHTTPError):
                self.app.online("history")
            login.assert_called_once()
        self.assertTrue(self.app.monitor.expired.is_set())

    def test_foreground_renewal_reloads_model_query_only(self):
        self.app.api = client()
        self.app.api.checkpoints.side_effect = denied()
        fresh = client()
        fresh.checkpoints.return_value = ["checkpoint"]
        with patch.object(watch.QueueAPI, "login", return_value=nullcontext(fresh)) as login:
            self.assertEqual(self.app.online("checkpoints", job_id="model-1"), ["checkpoint"])
            login.assert_called_once()
        fresh.checkpoints.assert_called_once_with("model-1")
        fresh.start.assert_not_called()
        self.assertFalse(self.app.monitor.running)
