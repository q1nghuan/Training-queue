"""Portable read-only Learning API client for a person using an agent. Requires httpx."""

import argparse
import getpass
import hashlib
import json
import os
import re
import sys
import tempfile
import zipfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx

JOBS = "/api/v1/cloud-training/standalone/jobs"


class TrainingError(Exception):
    """A public error. Do not include credentials, redirects or response bodies."""


class TrainingHTTPError(TrainingError):
    """Expose only the status code and a local, public explanation."""

    def __init__(self, status_code, reason):
        self.status_code = status_code
        super().__init__(f"HTTP {status_code} · {reason}")


def _checked(response, status=200):
    if response.status_code != status:
        reason = {
            401: "登录失败、验证码无效或会话已过期",
            403: "当前账号无权执行此操作",
            404: "任务不存在或当前账号无权访问",
            409: "任务或归档已变化，请重新查询",
            429: "请求过于频繁，请稍后再试",
        }.get(response.status_code, "接口返回异常")
        raise TrainingHTTPError(response.status_code, reason)
    return response


def _redirect(response, expected):
    if response.status_code not in (302, 303):
        _checked(response, 303)
    location = response.headers.get("location", "")
    if location.partition("?")[0] != expected or "#" in location:
        raise TrainingError("登录跳转与配置的服务地址不匹配")
    return location, parse_qs(urlsplit(location).query, keep_blank_values=True)


def _origin(url):
    if not url:
        raise TrainingError("请先设置 learning_url 和 auth_url，或 LEARNING_URL 和 LEARNING_AUTH_URL")
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError:
        raise TrainingError("请检查 HTTPS 地址和端口") from None
    if (
        parts.scheme != "https"
        or not parts.hostname
        or any(c.isspace() or not c.isprintable() for c in url)
        or parts.username is not None
        or "\\" in url
        or url.rstrip("/") != "https://" + parts.netloc
    ):
        raise TrainingError("服务地址必须是可信的 HTTPS 源站")
    return url.rstrip("/")


def service_origins(learning=None, auth=None):
    return (_origin(learning or os.getenv("LEARNING_URL")),
            _origin(auth or os.getenv("LEARNING_AUTH_URL")))


class TrainingAPI:
    def __init__(self, client, person):
        self._client = client
        self.person = person

    @classmethod
    @contextmanager
    def login(cls, username, password, *, mfa=None, learning=None, auth=None):
        """Use the existing OIDC code flow. MFA is an optional zero-argument callback."""
        learning, auth = service_origins(learning, auth)
        if not username or not password:
            raise TrainingError("需要账号和密码")
        # Cookies do not distinguish ports. Keep the two services in separate jars.
        with httpx.Client(base_url=learning, timeout=60, trust_env=False) as client:
            callback = learning + "/auth/callback"
            authorize, params = _redirect(client.get("/auth/login"), auth + "/oauth/authorize")
            if (
                params.get("redirect_uri") != [callback]
                or params.get("client_id") != ["learning-platform"]
                or params.get("response_type") != ["code"]
                or params.get("code_challenge_method") != ["S256"]
                or not params.get("code_challenge", [""])[0]
                or len(params.get("state", [])) != 1
                or not params["state"][0]
            ):
                raise TrainingError("训练平台登录请求不完整")
            with httpx.Client(base_url=auth, timeout=30, trust_env=False) as identity:
                session = _checked(
                    identity.post(
                        "/api/v1/auth/session/login",
                        json={"username": username, "password": password},
                    )
                ).json()
                del password
                if session.get("mfa_required"):
                    if not mfa or not session.get("mfa_challenge"):
                        raise TrainingError("当前账号需要动态验证码")
                    session = _checked(
                        identity.post(
                            "/api/v1/auth/session/verify",
                            json={"challenge": session["mfa_challenge"], "code": mfa()},
                        )
                    ).json()
                if session.get("mfa_enrollment_required"):
                    raise TrainingError("请先在认证中心完成二次验证绑定")
                user = session.get("user") or {}
                if not user.get("id") or user.get("username") != username:
                    raise TrainingError("认证中心返回的账号不匹配")
                url, result = _redirect(identity.get(authorize), callback)
                if (
                    result.get("state") != params["state"]
                    or "error" in result
                    or len(result.get("code", [])) != 1
                    or not result["code"][0]
                ):
                    raise TrainingError("授权未完成或登录状态不匹配")
            _checked(client.get(url), 303)
            person = _checked(client.get("/auth/me")).json()
            if person.get("id") != str(user["id"]):
                raise TrainingError("训练平台会话与登录账号不一致")
            client.headers["X-Learning-Expected-Actor"] = person["id"]
            try:
                yield cls(client, person)
            finally:
                # Unified logout would revoke the person's other sessions as well.
                client.cookies.clear()

    def jobs(self, *, name=None, mine=False, finished=False, skip=0, limit=20, job_id=None,
             timeout=None):
        params = dict(
            skip=skip, limit=limit, summary_only=True, all_submitters=not mine, finished=finished
        )
        if name:
            params["name"] = name
        if job_id:
            params["job_id"] = str(UUID(job_id))
        options = {} if timeout is None else {"timeout": timeout}
        response = _checked(self._client.get(JOBS, params=params, **options))
        rows = []
        for job in response.json():
            # Older servers may include the caller's own launch command and environment.
            row = {
                key: job.get(key)
                for key in (
                    "id",
                    "remote_id",
                    "created_by",
                    "created_by_name",
                    "state",
                    "created_at",
                    "observed_at",
                )
            }
            # 不透传启动命令、环境或原始云端响应。历史页只补充可用的时间字段。
            for key in ("submitted_at", "started_at", "finished_at", "ended_at", "completed_at",
                        "stopped_at", "updated_at", "start_time", "end_time"):
                if isinstance(job.get(key), (str, int, float)):
                    row[key] = job[key]
            row["name"] = job["spec"]["name"]
            rows.append(row)
        return {"total": int(response.headers["X-Total-Count"]), "items": rows}

    def job(self, job_id):
        job_id = str(UUID(job_id))
        rows = self.jobs(job_id=job_id)["items"]
        if len(rows) != 1 or rows[0]["id"] != job_id:
            raise TrainingError("未找到指定任务")
        return rows[0]

    def checkpoints(self, job_id, *, latest_complete=False):
        job_id = str(UUID(job_id))
        result = _checked(
            self._client.get(
                f"{JOBS}/{job_id}/checkpoints", params={"latest_complete": latest_complete}
            )
        ).json()
        if result["job_id"] != job_id:
            raise TrainingError("检查点归属不匹配")
        if latest_complete:
            complete = [x for x in result["items"] if x["marked_complete"]]
            highest = max((x["step"] for x in complete), default=None)
            result["items"] = [x for x in complete if x["step"] == highest]
        return result

    def latest(self, job_id):
        inventory = self.checkpoints(job_id, latest_complete=True)
        if not inventory["configured"]:
            raise TrainingError("该任务未配置可读取的 COS 输出")
        items = inventory["items"]
        if not items:
            raise TrainingError("未找到带 COMPLETE 标记的检查点")
        if len(items) > 1:
            raise TrainingError("最高步数有多个目录，请查询 checkpoints 并指定完整 checkpoint ID")
        return items[0]

    def download(self, job_id, output, *, checkpoint="latest", file=None):
        """Download a step ZIP or one exact relative name, without replacing existing files."""
        job_id = str(UUID(job_id))
        if checkpoint == "latest":
            item = self.latest(job_id)
        else:
            item = next(
                (x for x in self.checkpoints(job_id)["items"] if x["id"] == checkpoint), None
            )
        if not item or not re.fullmatch("[a-f0-9]{64}", item["id"]):
            raise TrainingError("无效的检查点 ID，请刷新清单")
        path = f"{JOBS}/{job_id}/checkpoints/{item['id']}/download"
        params = {}
        if file is not None:
            index = next((i for i, f in enumerate(item["files"]) if f["name"] == file), None)
            if index is None:
                raise TrainingError("清单中没有指定的相对文件名")
            params["file"] = index
        target = Path(output)
        if target.exists() or target.is_symlink():
            raise TrainingError("目标文件已存在，请另选路径")
        digest = hashlib.sha256()
        tmp = None
        try:
            with self._client.stream("GET", path, params=params) as response:
                _checked(response)
                media = "application/zip" if file is None else "application/octet-stream"
                if response.headers.get("content-type", "").split(";")[0] != media:
                    raise TrainingError("下载未返回预期文件类型")
                with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
                    tmp = Path(stream.name)
                    for block in response.iter_bytes(1024 * 1024):
                        stream.write(block)
                        digest.update(block)
                    size = stream.tell()
            if file is not None:
                if size != item["files"][index]["size"]:
                    raise TrainingError("下载的文件长度不符")
            else:
                _check_zip(tmp, item)
            os.link(tmp, target)
            return {
                "job_id": job_id,
                "checkpoint": item["id"],
                "step": item["step"],
                "file": str(target),
                "size": size,
                "sha256": digest.hexdigest(),
            }
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)


def _check_zip(path, item):
    folder = item["path"].rstrip("/").rsplit("/", 1)[-1]
    expected = sorted((folder + "/" + f["name"], f["size"]) for f in item["files"])
    with zipfile.ZipFile(path) as archive:
        actual = sorted((entry.filename, entry.file_size) for entry in archive.infolist())
        if actual != expected or archive.testzip() is not None:
            raise TrainingError("ZIP 内容与清单不符或校验失败")


def _secret(key, prompt):
    if value := os.environ.pop(key, None):
        return value
    if not sys.stdin.isatty():
        raise TrainingError(f"请通过本地密钥管理器提供 {key}")
    return getpass.getpass(prompt)


def main():
    parser = argparse.ArgumentParser(description="独立 COS 训练只读 API")
    parser.add_argument("--username", default=os.getenv("LEARNING_USERNAME"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("me")
    jobs = commands.add_parser("jobs")
    jobs.add_argument("--name")
    jobs.add_argument("--mine", action="store_true")
    jobs.add_argument("--finished", action="store_true")
    jobs.add_argument("--skip", type=int, default=0)
    jobs.add_argument("--limit", type=int, default=20)
    for name in ("job", "checkpoints", "latest", "download"):
        cmd = commands.add_parser(name)
        cmd.add_argument("job_id")
        if name == "download":
            cmd.add_argument("--output", required=True)
            cmd.add_argument("--checkpoint", default="latest")
            cmd.add_argument("--file", help="清单中的完整相对文件名，省略则下载整步 ZIP")
    args = vars(parser.parse_args())
    username = args.pop("username")
    if not username:
        parser.error("请指定 --username 或 LEARNING_USERNAME")
    command = args.pop("command")
    try:
        service_origins()
        with TrainingAPI.login(
            username,
            _secret("LEARNING_PASSWORD", "认证中心密码："),
            mfa=lambda: _secret("LEARNING_MFA_CODE", "动态验证码："),
        ) as api:
            result = api.person if command == "me" else getattr(api, command)(**args)
            print(json.dumps(result, ensure_ascii=False))
        return 0
    except TrainingError as exc:
        message = str(exc)
    except (
        ValueError,
        KeyError,
        TypeError,
        OSError,
        httpx.HTTPError,
        zipfile.BadZipFile,
        EOFError,
    ):
        message = "请求或下载失败，请核对网络、账号、任务编号、响应格式和目标路径"
    print(json.dumps({"error": message}, ensure_ascii=False), file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
