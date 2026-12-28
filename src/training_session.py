"""One account per running queue. All network calls share the menu's account lock."""

from contextlib import ExitStack
import os
import stat
import subprocess
import sys
import time

import httpx

from training_api_client import TrainingError, TrainingHTTPError
from training_queue import QueueAPI


def file_credentials(path):
    """Read only the two login fields. Never export file contents to the shell or SSH."""
    if path is None:
        return None, None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, encoding="utf-8-sig") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise TrainingError("config/.env 必须是普通文件")
            if os.name == "posix":
                if info.st_uid != os.getuid() or info.st_nlink != 1:
                    raise TrainingError("config/.env 须由当前用户持有，且不能是链接")
                if stat.S_IMODE(info.st_mode) != 0o600:
                    os.fchmod(fd, 0o600)
            try:
                from dotenv import dotenv_values
            except ImportError:
                raise TrainingError("读取 config/.env 需要 python-dotenv，请按 README.md 安装") from None
            values = dotenv_values(stream=stream, interpolate=False)
    except FileNotFoundError:
        return None, None
    except (OSError, UnicodeError):
        raise TrainingError("无法读取 config/.env，请检查权限及 UTF-8 编码") from None
    return (values.get("LEARNING_USERNAME") or "").strip() or None, values.get("LEARNING_PASSWORD")


def account_options(preferred, default, path):
    """An explicit account override must not use another person's file password."""
    file_user, password = file_credentials(path)
    file_user = file_user or default
    username = preferred or file_user
    return username, path if password and file_user and username == file_user else None


class RenewalError(TrainingError):
    """Terminal for the current automatic run, including network failures during login."""


def auth_failure(exc):
    return isinstance(exc, RenewalError) or (
        isinstance(exc, TrainingHTTPError) and exc.status_code in (401, 403)
    )


def require_interactive_mfa():
    # A worker never reads stdin. Use a fixed message, with no account or login details.
    if sys.platform == "darwin":
        try:
            subprocess.run(
                ["/usr/bin/osascript", "-e",
                 'display notification "请返回队列按 R 登录并输入动态验证码" with title "训练队列"'],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=3, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    raise RenewalError("需要动态验证码，请回主菜单重新登录")


class QueueSession:
    """Own the current API context. Replace it only after verifying the original actor."""

    def __init__(self, username, env_file, report, *, services=None):
        self.services = services or {}
        self.username = username
        self.env_file = env_file
        self.report = report
        self.api = None
        self._stack = ExitStack()
        self.renewing = False
        self._retry_at = 0.0

    def close(self):
        self._stack.close()
        self.api = None

    def _file_password(self):
        username, password = file_credentials(self.env_file)
        if username and username != self.username:
            raise TrainingError("config/.env 账号已变，请核对后重启队列")
        return password

    def connect(self, login, prompt=None):
        # An initial password failure is surfaced directly, with no automatic retry.
        password = None if os.getenv("LEARNING_PASSWORD") else self._file_password()
        if password:
            auth = login(self.username, prompt, password=password, **self.services)
        else:
            auth = login(self.username, prompt, **self.services) if prompt else login(self.username, **self.services)
        self.api = self._stack.enter_context(auth)
        self.username = self.api.person.get("username") or self.username
        self._retry_at = 0.0

    def _renew(self):
        if time.monotonic() < self._retry_at:
            raise RenewalError("短时间内再次收到 401，已停止自动登录")
        try:
            password = self._file_password()
            if not password:
                raise RenewalError("登录已过期，未配置可用的自动登录密码")
            self.renewing = True
            self.report("登录态已过期，正在自动重新登录")
            actor = self.api.person["id"]
            with ExitStack() as stack:
                fresh = stack.enter_context(QueueAPI.login(
                    self.username, password, mfa=require_interactive_mfa, **self.services,
                ))
                if (not actor or fresh.person["id"] != actor
                        or fresh.person.get("username", self.username) != self.username):
                    raise RenewalError("重新登录的账号与原会话不一致，已停止操作")
                fresh.verify()
                previous, self._stack = self._stack, stack.pop_all()
                self.api = fresh
                previous.close()
            self._retry_at = time.monotonic() + 60
            self.report("已自动重新登录，账号和权限核验通过，正在重新查询云端任务")
        except RenewalError:
            raise
        except TrainingHTTPError as exc:
            if exc.status_code == 403:
                raise
            if exc.status_code == 401:
                raise RenewalError("自动登录被拒绝，请检查 config/.env 密码或验证要求") from None
            raise RenewalError(f"自动登录失败，HTTP {exc.status_code}，请手动重新登录") from None
        except TrainingError as exc:
            raise RenewalError(str(exc)) from None
        except (httpx.HTTPError, OSError, KeyError, ValueError, TypeError, AttributeError):
            raise RenewalError("自动登录失败，请检查网络后重新登录") from None
        finally:
            self.renewing = False

    def perform(self, operation):
        """Only safe reads or a complete journal-aware patrol, never a raw submission."""
        try:
            return operation(self.api)
        except TrainingHTTPError as exc:
            if exc.status_code != 401 or self.env_file is None:
                raise
        self._renew()
        return operation(self.api)
