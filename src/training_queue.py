"""按清单批量预检或提交 Learning 独立 COS 训练。默认只预检。"""

import argparse
from contextlib import closing
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4

import httpx

from training_api_client import JOBS, TrainingAPI, TrainingError, TrainingHTTPError, _checked, _secret, service_origins


PREVIEW = JOBS.removesuffix("/jobs") + "/preview"
JOURNAL = Path.home() / ".local/state/training-queue/requests.sqlite3"


def emit(**values):
    print(json.dumps(values, ensure_ascii=False, allow_nan=False), flush=True)


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise TrainingError(f"JSON 字段重复：{key}")
        result[key] = value
    return result


def load_jobs(path, only=None):
    doc = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_keys)
    return parse_jobs(doc, only)


def parse_jobs(doc, only=None):
    """Validate a manifest after resolving local command files, if any."""
    if not isinstance(doc, dict) or set(doc) - {"defaults", "setup", "jobs"}:
        raise TrainingError("清单顶层仅支持 defaults、setup、jobs")
    defaults, setup, jobs = doc.get("defaults", {}), doc.get("setup", []), doc.get("jobs")
    if not isinstance(defaults, dict) or not isinstance(jobs, list) or not jobs:
        raise TrainingError("defaults 必须是对象，jobs 必须是非空数组")
    if not isinstance(setup, list) or not all(isinstance(s, str) for s in setup):
        raise TrainingError("setup 应为所有任务通用的启动命令行数组")
    result = {}
    for i, job in enumerate(jobs, 1):
        if not isinstance(job, dict):
            raise TrainingError(f"第 {i} 项必须是任务对象")
        spec = {**defaults, **job}
        name = job.get("name")
        if not isinstance(name, str) or not name.strip() or name != name.strip() or name in result:
            raise TrainingError(f"第 {i} 项任务名称为空、首尾有空格或与其他任务重名")
        command = job.get("command")
        if not isinstance(command, str) or not command.strip():
            raise TrainingError(f"{name} 缺少启动命令 command")
        spec["command"] = "\n".join([*setup, command])
        for key in ("resource_group_id", "training_mode"):
            if not isinstance(spec.get(key), str) or not spec[key].strip():
                raise TrainingError(f"{name} 缺少 {key}")
        for key in ("nodes", "cpu", "memory_gb", "gpu"):
            value = spec.get(key)
            if (type(value) not in (int, float) or not math.isfinite(value)
                    or value < 0 or (key != "gpu" and value == 0)
                    or (key in ("nodes", "gpu") and type(value) is not int)):
                raise TrainingError(f"{name} 的 {key} 数值无效")
        if spec["gpu"] and not spec.get("gpu_type"):
            raise TrainingError(f"{name} 缺少 GPU 型号")
        if not (spec.get("framework_environment") or spec.get("image_url")):
            raise TrainingError(f"{name} 缺少训练镜像")
        mounts = spec.get("mounts", [])
        if not isinstance(mounts, list) or not all(isinstance(m, dict) for m in mounts):
            raise TrainingError(f"{name} 的 mounts 必须是对象数组")
        if not spec.get("shared_folders") and not any(m.get("usage") != "OUTPUT" for m in mounts):
            raise TrainingError(f"{name} 缺少输入挂载")
        result[name] = spec
    if only:
        missing = set(only) - result.keys()
        if missing:
            raise TrainingError("清单中找不到任务：" + "、".join(sorted(missing)))
        return {name: spec for name, spec in result.items() if name in only}
    return result


def digest(spec):
    raw = json.dumps(spec, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def check_receipt(row, uid, actor, name):
    if (not isinstance(row, dict) or row.get("id") != uid or row.get("created_by") != actor
            or not isinstance(row.get("state"), str) or not row["state"]):
        raise TrainingError("任务回执与账号或请求编号不匹配")
    if row.get("spec") is not None and row["spec"].get("name") != name:
        raise TrainingError("任务回执中的任务名称不匹配")
    return {k: row.get(k) for k in ("id", "remote_id", "state")}


def require_configured(spec):
    """The template works offline but must never reach the live preview or submission API."""
    fields = {k: v for k, v in spec.items() if k not in {"command", "name"}}
    if "REPLACE_" in json.dumps(fields):
        raise TrainingError("任务仍含 REPLACE_ 占位符，请先填写本地资源、镜像和挂载配置")


class QueueAPI(TrainingAPI):
    """复用现有 OIDC 登录，写操作只在本程序的显式提交分支调用。"""

    def verify(self):
        actor = self.person["id"]
        who = _checked(self._client.get("/auth/me")).json()
        actions = _checked(self._client.get("/api/foundation/actions")).json()
        if (not actor or who.get("id") != actor or actions.get("subject") != actor
                or actions.get("owner") != "learning-platform"
                or actions.get("schema_version") != "platform-foundation-actions/v1"):
            raise TrainingError("无法确认人员身份或权限归属")
        allowed = [a["eligible"] for a in actions["actions"]
                   if a.get("action_id") == "learning:cos-training.start"]
        if len(allowed) != 1 or allowed[0] is not True:
            raise TrainingError("当前账号没有独立 COS 训练权限")

    def preview(self, spec):
        require_configured(spec)
        response = self._client.post(PREVIEW, json=spec)
        data = _checked(response).json()
        payload, totals, capacity = data["payload"], data["totals"], data["capacity"]
        if (payload.get("Name") != spec["name"]
                or payload.get("ResourceGroupId") != spec["resource_group_id"]
                or payload.get("TrainingMode") != spec["training_mode"]):
            raise TrainingError("预览返回的名称、资源组或训练模式不一致")
        if spec["training_mode"] in ("DDP", "MPI"):
            nodes = spec["nodes"]
            if (totals.get("nodes") != nodes
                    or any(not math.isclose(totals[k], nodes * spec[k])
                           for k in ("cpu", "gpu", "memory_gb"))
                    or (spec["gpu"] and not any(
                        item.get("GpuType") == spec["gpu_type"]
                        for item in payload["ResourceConfigInfos"]))):
                raise TrainingError("请求预览的资源总量或 GPU 型号与清单不一致")
        if capacity.get("status") not in {"sufficient", "insufficient", "unknown"}:
            raise TrainingError("预检未返回可识别的资源状态")
        # 回执内可能含编码后的命令或环境，只输出可核对的字段。
        return {
            "totals": {k: totals.get(k) for k in ("nodes", "cpu", "memory_gb", "gpu")},
            "capacity": capacity["status"],
            "matching_nodes": capacity.get("matching_nodes"),
            "observed_at": capacity.get("observed_at"),
            "transfers": [{k: item.get(k) for k in ("path", "mode", "bytes", "partial")}
                          for item in data.get("transfers", [])],
        }

    def lookup(self, uid, name):
        for finished in (False, True):
            rows = self.jobs(job_id=uid, mine=True, finished=finished)["items"]
            if rows:
                if len(rows) != 1 or rows[0].get("name") != name:
                    raise TrainingError("查询结果与原任务不匹配")
                return check_receipt(rows[0], uid, self.person["id"], name)
        return None

    def start(self, uid, spec):
        require_configured(spec)
        response = self._client.post(f"{JOBS}/{uid}", json=spec)
        if not response.is_success:
            _checked(response)
        return check_receipt(response.json(), uid, self.person["id"], spec["name"])


def open_journal(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS requests (
        actor TEXT NOT NULL, name TEXT NOT NULL, digest TEXT NOT NULL,
        id TEXT UNIQUE NOT NULL, state TEXT, remote_id TEXT,
        PRIMARY KEY (actor, name))""")
    return db


def remember(db, row):
    with db:
        db.execute("UPDATE requests SET state=:state, remote_id=:remote_id WHERE id=:id", row)


def preflight(api, jobs, *, submitting):
    for name, spec in jobs.items():
        try:
            report = api.preview(spec)
        except TrainingError as exc:
            raise TrainingError(f"{name} 预检失败，{exc}") from None
        except (httpx.HTTPError, KeyError, TypeError, AttributeError, ValueError):
            raise TrainingError(f"{name} 预检请求失败或返回格式异常") from None
        emit(name=name, phase="preview", **report)
        if submitting and report["capacity"] == "unknown":
            raise TrainingError(f"{name} 资源余量未知，请稍后重新预检")


def reserve(db, actor, spec):
    # 在网络请求前提交本地事务。并发运行时，只有插入成功的进程可以首次发送。
    uid = str(uuid4())
    with db:
        cur = db.execute(
            "INSERT OR IGNORE INTO requests(actor,name,digest,id) VALUES(?,?,?,?)",
            (actor, spec["name"], digest(spec), uid),
        )
        if not cur.rowcount:
            raise TrainingError("另一进程已登记该任务，请先在平台核对")
    return uid


def reconcile(api, db, jobs, *, status, retry):
    pending = {}
    actor = api.person["id"]
    for name, spec in jobs.items():
        saved = db.execute("SELECT * FROM requests WHERE actor=? AND name=?",
                           (actor, name)).fetchone()
        if saved is None:
            if status:
                emit(name=name, phase="not_recorded")
            else:
                pending[name] = None
            continue
        uid = saved["id"]
        if not status and saved["digest"] != digest(spec):
            raise TrainingError(f"{name} 已有不同配置的请求 {uid}，新任务请换平台任务名")
        current = api.lookup(uid, name)
        if current:
            remember(db, current)
            emit(name=name, phase="registered", **current)
        elif saved["state"] is not None:
            emit(name=name, phase="last_known", id=uid, state=saved["state"],
                 remote_id=saved["remote_id"])
        elif status:
            emit(name=name, phase="unconfirmed", id=uid)
        elif retry:
            pending[name] = uid
        else:
            raise TrainingError(f"{name} 原请求 {uid} 尚未查到，未重发。请先用 --status 核对")
    return pending


def send_registered(api, db, uid, spec):
    """Send a reserved request once. A lost response may still mean a billable job."""
    name = spec["name"]
    try:
        receipt = api.start(uid, spec)
    except (TrainingError, httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as err:
        if isinstance(err, TrainingHTTPError) and err.status_code in (401, 403):
            raise
        try:
            receipt = api.lookup(uid, name)
        except TrainingHTTPError as query_error:
            if query_error.status_code in (401, 403):
                raise
            receipt = None
        except (TrainingError, httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            receipt = None
        if not receipt:
            detail = f"（{err}）" if isinstance(err, TrainingError) else ""
            raise TrainingError(f"{name} 未收到平台回执{detail}，请求编号 {uid}") from None
    remember(db, receipt)
    return receipt


def run(api, jobs, *, submit=False, status=False, retry=False, journal=JOURNAL):
    api.verify()
    actor = api.person["id"]
    emit(phase="authenticated", jobs=len(jobs))
    if not submit and not status:
        preflight(api, jobs, submitting=False)
        api.verify()
        return

    with closing(open_journal(journal)) as db:
        pending = reconcile(api, db, jobs, status=status, retry=retry)
        if status:
            return
        # 整批待提交任务均通过预检后，才允许创建其中第一个。
        preflight(api, {name: jobs[name] for name in pending}, submitting=True)
        for name, old_id in pending.items():
            api.verify()
            spec = jobs[name]
            uid = old_id or reserve(db, actor, spec)
            emit(name=name, phase="sending", id=uid)
            receipt = send_registered(api, db, uid, spec)
            emit(name=name, phase="registered", **receipt)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("manifest", type=Path, help="含 defaults、setup 和 jobs 的 JSON 清单")
    parser.add_argument("--username", default=os.getenv("LEARNING_USERNAME"), help="学习平台账号")
    parser.add_argument("--only", action="append", metavar="NAME",
                        help="仅处理指定平台任务名，可重复，仍按清单顺序处理")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--offline", action="store_true", help="仅本地检查清单，无需登录")
    mode.add_argument("--status", action="store_true", help="用已记录的请求编号查询本批任务")
    mode.add_argument("--submit", action="store_true",
                      help="正式提交所有待处理任务，余量不足时允许平台排队")
    parser.add_argument("--retry-unconfirmed", action="store_true",
                        help="仅配合 --submit，按原 UUID 重试仍查不到回执的任务")
    args = parser.parse_args(argv)
    if args.retry_unconfirmed and not args.submit:
        parser.error("--retry-unconfirmed 仅可配合 --submit 使用")
    try:
        jobs = load_jobs(args.manifest, args.only)
        if args.offline:
            for name, spec in jobs.items():
                emit(name=name, phase="offline", nodes=spec["nodes"], gpu=spec["gpu"],
                     gpu_type=spec.get("gpu_type"), sha256=digest(spec))
            return 0
        service_origins()
        username = args.username
        if not username and sys.stdin.isatty():
            username = input("学习平台账号：").strip()
        if not username:
            raise TrainingError("请指定 --username 或 LEARNING_USERNAME")
        with QueueAPI.login(username, _secret("LEARNING_PASSWORD", "认证中心密码："),
                            mfa=lambda: _secret("LEARNING_MFA_CODE", "动态验证码：")) as api:
            run(api, jobs, submit=args.submit, status=args.status, retry=args.retry_unconfirmed)
        return 0
    except TrainingError as exc:
        message = str(exc)
    except json.JSONDecodeError as exc:
        message = f"JSON 无法解析，行 {exc.lineno} 列 {exc.colno}"
    except (OSError, sqlite3.Error, EOFError):
        message = "无法读取清单、终端或本地请求记录"
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        message = "请求失败或平台响应格式异常。如已发送任务，请先用 --status 核对"
    print(json.dumps({"error": message}, ensure_ascii=False), file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
