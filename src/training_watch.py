"""学习平台 COS 训练队列。./queue 打开菜单，--offline 本地检查，--submit 启动自动补位。"""

import argparse
from collections import Counter, deque
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
from uuid import UUID

try:
    import httpx
except ImportError:
    raise SystemExit('缺少 httpx，请用当前 Python 执行 -m pip install "httpx>=0.28,<1"')

from training_api_client import TrainingError, TrainingHTTPError, _secret, service_origins
from training_outputs import configure_storage, text_outputs
from training_session import QueueSession, RenewalError, account_options, auth_failure
from training_queue import (
    JOURNAL, QueueAPI, check_receipt, digest, open_journal, parse_jobs,
    remember, reserve, send_registered, unique_keys,
)

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config" / "training_watch.example.json"
LOCAL_CONFIG = ROOT / "config" / "training_watch.local.json"
ENV_FILE = ROOT / "config" / ".env"
TASKS = ROOT / "tasks" / "training_tasks.json"
READY, DRAFT = "待提交", "待确认"
LOCAL_TIME = timezone(timedelta(hours=8))
ACCOUNT_LIMIT = 2
# 只对明确结束的状态释放名额。不能按前缀匹配，例如 STOPPING 还没结束。
TERMINAL_STATES = frozenset({
    "FAILED", "STOPPED", "SUCCEED", "SUCCEEDED", "SUCCESS", "COMPLETED", "FINISHED",
    "CANCELLED", "CANCELED", "TERMINATED", "ABORTED", "TIMED_OUT",
    "EXECUTEFAILED", "EXECUTE_FAILED", "执行失败", "训练失败", "训练完成", "已完成",
    "已停止", "已取消", "已终止",
})
_output = threading.local()


def log(message):
    line = f"[{datetime.now():%m-%d %H:%M:%S}] {message}"
    if getattr(_output, "sink", None) is not None:
        _output.sink(line)
        return
    prefix = "" if threading.current_thread() is threading.main_thread() else "\n"
    print(prefix + line, flush=True)


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique_keys)
    except json.JSONDecodeError as exc:
        raise TrainingError(f"{path.name} 格式有误，第 {exc.lineno} 行第 {exc.colno} 列") from None
    except (OSError, UnicodeError):
        raise TrainingError(f"无法读取 {path.name}，请检查文件和 UTF-8 编码") from None


def settings(path, interval=None, limit=None):
    cfg = read_json(path)
    keys = {"username", "max_active", "poll_seconds", "defaults", "setup", "script_mounts",
            "learning_url", "auth_url", "cos"}
    if not isinstance(cfg, dict) or set(cfg) - keys or not isinstance(cfg.get("defaults"), dict):
        raise TrainingError("请检查默认配置文件的字段和 defaults")
    if not isinstance(cfg.get("username", ""), str):
        raise TrainingError("username 必须是账号名")
    if not all(isinstance(cfg.get(k, ""), str) for k in ("learning_url", "auth_url")):
        raise TrainingError("learning_url 和 auth_url 应为 HTTPS 地址")
    rules = cfg.get("script_mounts", [])
    if not isinstance(rules, list):
        raise TrainingError("script_mounts 必须是数组")
    for rule in rules:
        scripts = rule.get("scripts") if isinstance(rule, dict) else None
        if (not isinstance(scripts, list) or not scripts
                or not all(isinstance(s, str) and s.endswith(".sh") for s in scripts)):
            raise TrainingError("script_mounts 的 scripts 应列出相对 .sh 文件名")
        mount = rule.get("mount")
        if (not isinstance(mount, dict) or mount.get("usage") != "USER_DATA"
                or mount.get("kind") != "COS" or mount.get("read_only") is not True
                or not all(isinstance(mount.get(k), str) and mount[k].strip()
                           for k in ("bucket", "region", "source_path", "mount_path"))):
            raise TrainingError("script_mounts 需要完整的只读 COS 训练数据挂载")
    cfg["max_active"] = cfg.get("max_active", 2) if limit is None else limit
    cfg["poll_seconds"] = cfg.get("poll_seconds", 15) if interval is None else interval
    if type(cfg["max_active"]) is not int or not 1 <= cfg["max_active"] <= ACCOUNT_LIMIT:
        raise TrainingError("max_active 只能填 1 或 2")
    if type(cfg["poll_seconds"]) is not int or cfg["poll_seconds"] < 1:
        raise TrainingError("poll_seconds 必须是正整数")
    return cfg


def script_inputs(script, cfg):
    """Append only this launcher's extra inputs, leaving the shared defaults intact."""
    extra = [rule["mount"] for rule in cfg.get("script_mounts", []) if script in rule["scripts"]]
    if not extra:
        return None
    base = cfg["defaults"].get("mounts", [])
    if not isinstance(base, list) or not all(isinstance(m, dict) for m in base):
        raise TrainingError("默认 mounts 必须是对象数组")
    mounts = list(base)
    for mount in extra:
        if mount in mounts:
            continue
        if any(str(m.get("mount_path", "")).rstrip("/") == mount["mount_path"].rstrip("/") for m in mounts):
            raise TrainingError(f"{script} 的训练数据与已有容器挂载目录冲突")
        output = next((i for i, m in enumerate(mounts) if m.get("usage") == "OUTPUT"), len(mounts))
        mounts.insert(output, mount)
    return mounts


def tasks_from(rows, directory, cfg):
    if not isinstance(rows, list):
        raise TrainingError("训练任务清单须为 JSON 数组，暂时没有任务可以填 []")
    if not rows:
        return {}
    jobs = []
    for idx, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise TrainingError(f"第 {idx} 项须填写 name 和 command")
        item = row.copy()
        item.pop("_draft", None)  # 本地分栏标记不进入平台请求或配置摘要。
        cmd = item.get("command")
        if isinstance(cmd, str) and cmd.startswith("@"):
            # 只读取清单目录中的启动脚本，不在本机执行任何训练命令。
            relative = Path(cmd[1:])
            script = (directory / relative).resolve()
            if (relative.is_absolute() or not script.is_relative_to(directory.resolve())
                    or script.suffix != ".sh"):
                raise TrainingError(f"第 {idx} 项的 @ 文件必须是清单目录中的相对 .sh 路径")
            # A job's explicit mounts still replace the entire default list.
            if "mounts" not in item:
                mounts = script_inputs(script.relative_to(directory.resolve()).as_posix(), cfg)
                if mounts is not None:
                    item["mounts"] = mounts
            try:
                item["command"] = script.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeError):
                raise TrainingError(f"第 {idx} 项启动文件不可读，请检查 {relative}") from None
        if "\x00" in str(item.get("command", "")):
            raise TrainingError(f"第 {idx} 项启动命令包含空字符")
        jobs.append(item)
    return parse_jobs({"defaults": cfg["defaults"], "setup": cfg.get("setup", []), "jobs": jobs})


def read_tasks(path, cfg, *, include_drafts=False):
    rows = local_rows(path)
    if not include_drafts:
        rows = [row for row in rows if not row.get("_draft")]
    return tasks_from(rows, path.parent, cfg)


@contextmanager
def file_lock(path, busy):
    """An OS lock is released on exit, including a crash. Do not unlink a live lock."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("a+b") as f:
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise TrainingError(busy) from None
        yield


def local_rows(path):
    # 兼容旧清单。新格式分栏保存在一个文件内，确认与出队都只需一次原子替换。
    if path == TASKS and not path.exists():
        return []
    data = read_json(path)
    if isinstance(data, list):
        data = {READY: data, DRAFT: []}
    if (not isinstance(data, dict) or set(data) != {READY, DRAFT}
            or not all(isinstance(group, list) and all(isinstance(row, dict) and "_draft" not in row
                                                      for row in group) for group in data.values())):
        raise TrainingError("训练任务清单应包含「待提交」和「待确认」两个数组，或使用旧版任务数组")
    return data[READY] + [dict(row, _draft=True) for row in data[DRAFT]]


def queue_data(rows):
    return {READY: [r for r in rows if not r.get("_draft")],
            DRAFT: [{k: v for k, v in r.items() if k != "_draft"} for r in rows if r.get("_draft")]}


def show_local(rows):
    print(f"\n本地清单  {len(rows)} 项")
    number = 0
    for title, group in queue_data(rows).items():
        print(f"{title}  {len(group)} 项")
        for row in group:
            number += 1
            cmd = row.get("command")
            label = cmd if isinstance(cmd, str) and cmd.startswith("@") else "自定义命令"
            print(f"  {number}. {row.get('name') or '未命名'}  ·  {label}")


def inspect_task(row, directory, cfg):
    """复用提交时的解析逻辑，只返回供离线核对的字段，不输出脚本正文。"""
    spec = next(iter(tasks_from([row], directory, cfg).values()))
    mount_fields = ("usage", "bucket", "source_path", "mount_path", "read_only")
    return {
        "name": spec["name"],
        "queue": DRAFT if row.get("_draft") else READY,
        "script": row["command"] if row["command"].startswith("@") else None,
        "nodes": spec["nodes"],
        "gpu": spec["gpu"],
        "gpu_type": spec.get("gpu_type"),
        "mounts": [{k: m.get(k) for k in mount_fields if k in m} for m in spec.get("mounts", [])],
        "archive_all": (spec.get("workspace") or {}).get("archive_all"),
        "digest": digest(spec)[:10],
    }


@contextmanager
def edit_rows(path, expected):
    """Serialize local changes and refuse to overwrite a newer version."""
    with file_lock(path.with_name("." + path.name + ".lock"), "另一进程正在修改清单，请稍后再试"):
        rows = local_rows(path)
        if expected is not None and rows != expected:
            raise TrainingError("清单已被其他窗口修改，本次未保存，请重新选择")
        original = [row.copy() for row in rows]
        yield rows
        if rows == original:
            return
        if local_rows(path) != original:
            raise TrainingError("清单已变动，未覆盖当前文件")
        f = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False)
        temp = Path(f.name)
        try:
            with f:
                json.dump(queue_data(rows), f, ensure_ascii=False, indent=2, allow_nan=False)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def change_task(path, cfg, *, index=None, expected=None, name=None, command=None, delete=False,
                notify=True, draft=True):
    with edit_rows(path, expected) as rows:
        if index is not None and not 0 <= index < len(rows):
            raise TrainingError("任务编号超出范围")
        if delete:
            if index is None:
                raise TrainingError("请指定要删除的本地任务")
            item = rows.pop(index)
            action = "已从本地清单删除"
        else:
            item = rows[index].copy() if index is not None else ({"_draft": True} if draft else {})
            if name is not None:
                item["name"] = name
            if command is not None:
                item["command"] = command
            tasks_from([item], path.parent, cfg)
            if any(i != index and row.get("name") == item["name"] for i, row in enumerate(rows)):
                raise TrainingError("清单已有同名任务，请换一个任务名")
            if index is None:
                rows.append(item)
                action = "已加入待确认" if draft else "已加入待提交"
            else:
                rows[index] = item
                action = "已修改本地任务"
    if notify:
        log(f"{action} {item.get('name', '未命名')}。已登记的云端任务不受影响。")


def add_task(path, cfg, name, command, *, draft=True):
    change_task(path, cfg, name=name, command=command, draft=draft)


def move_task(path, cfg, rows, index, *, confirm):
    """确认后排到上栏末尾，暂缓后排到下栏末尾。"""
    with edit_rows(path, rows) as current:
        item = current.pop(index)
        if confirm != bool(item.get("_draft")):
            raise TrainingError("任务已在目标栏中")
        if confirm:
            item.pop("_draft")
            tasks_from([item], path.parent, cfg)
            if any(r.get("name") == item["name"] for r in current):
                raise TrainingError("清单已有同名任务，请先改名")
            dest = sum(not r.get("_draft") for r in current)
        else:
            item["_draft"] = True
            dest = len(current)
        current.insert(dest, item)
    return dest


def remove_ready(path, cfg, spec):
    """仅移除本次提交的原配置，保留并发编辑、新增条目与整个待确认栏。"""
    with edit_rows(path, None) as rows:
        for index, row in enumerate(rows):
            if row.get("_draft") or row.get("name") != spec["name"]:
                continue
            current = tasks_from([row], path.parent, cfg)[spec["name"]]
            if digest(current) != digest(spec):
                return False
            rows.pop(index)
            return True
    return False


def pick_order(count, next_key, *, cursor=0, moving=False):
    """Keep the ordering as an index permutation until the user explicitly saves."""
    order = list(range(count))
    while True:
        key = next_key(order, cursor, moving)
        if key == "cancel":
            return None
        if key == "save":
            return order
        if key == "toggle":
            moving = not moving
        if key in ("up", "down"):
            dest = cursor + (-1 if key == "up" else 1)
            if 0 <= dest < count:
                if moving:
                    order[cursor], order[dest] = order[dest], order[cursor]
                cursor = dest




def save_order(path, rows, order, *, notify=True):
    if order is None:
        if notify:
            print("已取消排序，清单未修改。")
        return
    if sorted(order) != list(range(len(rows))):
        raise TrainingError("顺序必须包含每个任务的编号各一次")
    if any(rows[i].get("_draft") != rows[j].get("_draft") for i, j in enumerate(order)):
        raise TrainingError("只能在同一栏内排序，跨栏请用确认或暂缓")
    if order == list(range(len(rows))):
        if notify:
            print("顺序未变。")
        return
    with edit_rows(path, rows) as current:
        current[:] = [current[i] for i in order]
    if notify:
        print("已保存本地顺序，已提交的云端任务不受影响。")
        show_local(current)


def reorder_menu(path):
    rows = local_rows(path)
    if len(rows) < 2:
        show_local(rows)
        print("至少有两个任务时可以排序。")
        return
    show_local(rows)
    text = input("请输入完整的新编号顺序，用空格分隔（回车取消）  ").strip()
    if text and not all(s.isdecimal() for s in text.split()):
        raise TrainingError("请输入用空格分隔的编号")
    save_order(path, rows, [int(s)-1 for s in text.split()] if text else None)


def local_menu(action, path, cfg):
    if action == "9":
        reorder_menu(path)
        return
    if action == "4":
        name = input("任务名（回车取消）  ").strip()
        if name:
            command = input("单行启动命令或 @script.sh（回车取消）  ").strip()
            if command:
                add_task(path, cfg, name, command)
        return
    rows = local_rows(path)
    show_local(rows)
    if not rows or action == "7":
        return
    number = input("输入本地任务编号（回车取消）  ").strip()
    if not number:
        return
    if not number.isdecimal() or not 1 <= int(number) <= len(rows):
        raise TrainingError("任务编号无效")
    index = int(number) - 1
    row = rows[index]
    if action == "c":
        confirm = bool(row.get("_draft"))
        move_task(path, cfg, rows, index, confirm=confirm)
        print("已确认，移至待提交队尾。" if confirm else "已暂缓，移至待确认。")
        return
    old = row.get("name") or "未命名"
    if action == "6":
        answer = input(f"仅从本地删除「{old}」？已提交的训练不会停止 [y/N]  ")
        if answer.strip().lower() in {"y", "yes", "是"}:
            change_task(path, cfg, index=index, expected=rows, delete=True)
        else:
            print("已取消删除。")
        return
    print(f"修改「{old}」，留空保留原值。改名后巡检可能将它作为新任务提交。")
    if sys.stdin.isatty() and sys.stdout.isatty() and row.get("command"):
        print("当前启动命令  " + str(row["command"]))
    name = input("新任务名  ").strip()
    command = input("新启动命令或 @script.sh  ").strip()
    if name or command:
        change_task(path, cfg, index=index, expected=rows, name=name or None, command=command or None)
    else:
        print("未作修改。")


def account_jobs(api, *, finished=False, **filters):
    """Read a complete personal snapshot. Abort on partial pages or actor changes."""
    found = {}
    total = None
    while total is None or len(found) < total:
        page = api.jobs(mine=True, finished=finished, skip=len(found), limit=100, **filters)
        items, count = page["items"], page["total"]
        if (type(count) is not int or count < 0 or not isinstance(items, list)
                or (total is not None and count != total) or len(found) + len(items) > count
                or (not items and len(found) < count)):
            raise TrainingError("任务分页正在变化或返回不完整，暂停本轮补位")
        total = count
        for item in items:
            uid, name = item["id"], item["name"]
            if (not isinstance(name, str) or not name.strip() or str(UUID(uid)) != uid
                    or uid in found or filters.get("job_id", uid) != uid):
                raise TrainingError("任务列表包含重复或不匹配的记录")
            check_receipt(item, uid, api.person["id"], name)
            found[uid] = item
    return found


def is_terminal(state):
    return (state or "").strip().upper() in TERMINAL_STATES


def platform_jobs(api, saved):
    """占用只取平台实查结果。本地请求编号只用于补查，不生成占位记录。"""
    listed = account_jobs(api)
    for name, row in saved.items():
        uid = row["id"]
        current = listed.get(uid)
        if not current:
            if row.get("completed") or is_terminal(row["state"]):
                continue
            for finished in (False, True):
                current = account_jobs(api, finished=finished, job_id=uid).get(uid)
                if current:
                    break
        if not current:
            continue
        if current["name"] != name:
            raise TrainingError("平台任务名称与本地请求记录不符")
        listed[uid] = current
    return listed


def can_retry(row, spec):
    """只有未获回执且配置未变的请求可以复用原编号。"""
    return (row["state"] is None and not row["remote_id"] and not row["completed"]
            and row["digest"] == digest(spec))


def occupied_jobs(rows):
    return {uid: row for uid, row in rows.items() if not is_terminal(row["state"])}


def free_slots(active, limit):
    return max(0, limit - len(active))


def occupancy_summary(active, limit):
    counts = Counter(row["state"].strip().upper() for row in active.values())
    detail = "、".join(f"{state} × {n}" for state, n in sorted(counts.items()))
    text = f"云端占用 {len(active)}/{limit}" + (f"（{detail}）" if detail else "")
    return f"{text}，可补位 {free_slots(active, limit)} 个"


def running_lines(api):
    # R 只展示运行中的训练。自动补位和 C 预检还要考虑排队等未结束的任务。
    running = [row for row in account_jobs(api).values() if row["state"].strip().upper() == "RUNNING"]
    if not running:
        return ["本人当前没有正在运行的训练。"]
    return [f"本人正在运行的训练  {len(running)} 个"] + [
        f"  {number}. {job['name']}  ·  RUNNING  ·  {job.get('remote_id') or job['id']}"
        for number, job in enumerate(running, 1)]


def show_running(api):
    print("\n" + "\n".join(running_lines(api)))


def job_time(row, *keys):
    """按北京时间展示带时区的 ISO 时间或 Unix 秒/毫秒。缺失字段不推算。"""
    for key in keys:
        raw = row.get(key)
        if not raw:
            continue
        try:
            if type(raw) in (int, float):
                dt = datetime.fromtimestamp(raw / 1000 if raw > 1e11 else raw, LOCAL_TIME)
            else:
                dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                if dt.tzinfo is not None:
                    dt = dt.astimezone(LOCAL_TIME)
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, OSError, OverflowError):
            continue
    return ""


def training_history(api):
    # 部分平台版本在默认列表中也返回已完成记录，两次查询按请求编号合并。
    rows = account_jobs(api)
    for uid, item in account_jobs(api, finished=True).items():
        old = rows.get(uid)
        if old and old["name"] != item["name"]:
            raise TrainingError("训练历史的请求编号与任务名称不匹配")
        if old and job_time(old, "observed_at") > job_time(item, "observed_at"):
            old, item = item, old
        rows[uid] = {**(old or {}), **{k: v for k, v in item.items() if v is not None}}
    live, past = [], []
    for item in rows.values():
        state = item["state"].strip().upper()
        row = dict(name=item["name"], id=item["id"], remote_id=item.get("remote_id"),
                   state=state, submitted=job_time(item, "submitted_at", "created_at"),
                   started=job_time(item, "started_at", "start_time"),
                   ended=job_time(item, "finished_at", "ended_at", "completed_at", "stopped_at", "end_time"),
                   observed=job_time(item, "observed_at", "updated_at"))
        (past if is_terminal(state) else live).append(row)
    live.sort(key=lambda r: (r["state"] == "RUNNING", r["submitted"]), reverse=True)
    past.sort(key=lambda r: r["submitted"], reverse=True)
    return live, past


def history_duration(row):
    """按列表展示的北京时间计算，包含排队，跨天时小时数继续累加。"""
    try:
        elapsed = datetime.fromisoformat(row["observed"]) - datetime.fromisoformat(row["submitted"])
    except (TypeError, ValueError):
        return "—"
    if elapsed < timedelta(0):
        return "—"
    minutes, seconds = divmod(int(elapsed.total_seconds()), 60)
    if not minutes:
        return f"{seconds}秒"
    hours, minutes = divmod(minutes, 60)
    if not hours:
        return f"{minutes}分钟"
    return f"{hours}小时" + (f"{minutes}分" if minutes else "")


def history_times(row):
    return [f"提交时间  {row['submitted'] or '平台未提供'}",
            f"最近同步  {row['observed'] or '平台未提供'}",
            f"持续时间  {history_duration(row)}"]


def history_details(row):
    return [row["name"], f"状态  {row['state']}", "", *history_times(row),
            "", f"腾讯云任务编号  {row['remote_id'] or '—'}", f"平台请求编号  {row['id']}"]


def history_lines(groups):
    yield "训练历史  ·  北京时间"
    for title, group in zip(("正在运行与排队", "历史任务"), groups):
        yield f"{title}  {len(group)} 项"
        for i, row in enumerate(group, 1):
            yield f"  {i}. {row['name']}  ·  {row['state']}  ·  {row['remote_id'] or row['id']}"
            yield "     " + "  ·  ".join(history_times(row))


def preview_lines(api, jobs, *, journal=None, limit=ACCOUNT_LIMIT, on_active=None):
    path = journal or JOURNAL
    saved = {}
    if path.is_file():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT * FROM requests WHERE actor=?", (api.person["id"],))
            saved = {row["name"]: dict(row) for row in rows}
    active = occupied_jobs(platform_jobs(api, saved))
    if on_active:
        on_active(active.values())
    yield occupancy_summary(active, limit)
    if not jobs:
        yield "本地清单为空。"
    for name, spec in jobs.items():
        report = api.preview(spec)
        yield f"{name}  预检已返回  资源 {report['capacity']}  匹配节点 {report['matching_nodes']}"
    yield "只检查配置，未提交任务。"


class Watcher:
    def __init__(self, api, db, limit, *, on_active=None, on_submission=None):
        self.api, self.db = api, db
        self.on_active = on_active
        self.on_submission = on_submission
        self.actor = api.person["id"]
        self.limit = limit
        self.seen_names = set()
        self.last_report = None
        # 缓存已确认结束的请求，避免每轮重复查询历史任务。
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS watch_finished (id TEXT PRIMARY KEY)")

    def snapshot(self):
        records = self.db.execute(
            """SELECT r.*, f.id AS completed FROM requests r
               LEFT JOIN watch_finished f ON r.id=f.id WHERE r.actor=?""",
            (self.actor,),
        ).fetchall()
        saved = {row["name"]: dict(row) for row in records}
        listed = platform_jobs(self.api, saved)
        self.seen_names.update(row["name"] for row in listed.values())
        for name, row in saved.items():
            uid = row["id"]
            current = listed.get(uid)
            if not current:
                continue
            if (current["state"], current["remote_id"]) != (row["state"], row["remote_id"]):
                remember(self.db, current)
                row.update(state=current["state"], remote_id=current["remote_id"])
            if is_terminal(current["state"]) and not row["completed"]:
                with self.db:
                    self.db.execute("INSERT OR IGNORE INTO watch_finished VALUES (?)", (uid,))
                row["completed"] = uid
                log(f"{name} 已结束，平台状态 {current['state']}")
        active = occupied_jobs(listed)
        if self.on_active:
            self.on_active(active.values())
        return active, saved

    def prior_name(self, name):
        if name not in self.seen_names:
            history = account_jobs(self.api, finished=True, name=name)
            if any(row["name"] == name for row in history.values()):
                self.seen_names.add(name)
        return name in self.seen_names

    def describe(self, jobs, active, saved):
        pending = []
        notes = []
        for name, spec in jobs.items():
            old = saved.get(name)
            if old:
                if old["digest"] != digest(spec):
                    notes.append(f"{name} 配置已变，已跳过。新实验请更换任务名")
                elif can_retry(old, spec):
                    notes.append(f"{name} 无回执且平台未查到原请求，不占名额，不自动重发")
            elif name in self.seen_names:
                notes.append(f"{name} 在平台已有同名任务，已跳过")
            else:
                pending.append(name)
        text = f"巡检  {occupancy_summary(active, self.limit)}，本地待提交 {len(pending)} 项"
        report = (text, tuple(notes), tuple(pending))
        log(text)
        if report != self.last_report:
            for note in notes:
                log(note)
            self.last_report = report
        return pending

    def tick(self, jobs, *, status=False, retry=None, reload_jobs=None, dequeue=None):
        if status:
            return show_running(self.api)
        active, saved = self.snapshot()
        pending = self.describe(jobs, active, saved)
        expected = jobs.copy()

        def finish_local(name):
            if dequeue and dequeue(jobs[name]):
                expected.pop(name)
                log(f"{name} 已移出待提交队列")

        if retry is not None:
            old = saved.get(retry)
            if retry not in jobs or not old or not can_retry(old, jobs[retry]):
                raise TrainingError("仅可重试清单中配置未变且没有回执的原请求")
            pending = [retry]
        elif dequeue:
            # 回执写入后若上次未及更新文件，下一轮按相同配置收尾。无回执也不重发。
            for name, spec in jobs.items():
                if name in saved and saved[name]["digest"] == digest(spec):
                    finish_local(name)

        batch_limit = free_slots(active, self.limit)
        sent = 0
        for name in pending:
            uid = saved[name]["id"] if retry else None
            if sent >= batch_limit:
                if retry:
                    raise TrainingError("当前没有可用名额，未重试")
                break
            if self.prior_name(name):
                log(f"已跳过 {name}，平台有同名记录。新实验请换任务名。")
                continue
            spec = jobs[name]
            report = self.api.preview(spec)
            if report["capacity"] == "unknown":
                raise TrainingError(f"{name} 资源状态暂时未知，保留在队首")
            self.api.verify()
            active, latest_saved = self.snapshot()
            if not free_slots(active, self.limit):
                return
            if name in self.seen_names:
                continue
            if uid:
                # 预检期间原请求可能已到达，或同名任务已经结束。
                latest_row = latest_saved.get(name)
                if (not latest_row or latest_row["id"] != uid or not can_retry(latest_row, spec)
                        or self.prior_name(name)):
                    continue
            elif name in latest_saved:
                continue
            if reload_jobs is not None:
                latest = reload_jobs()
                # A dict compares equal after a pure reorder, but the queue head changed.
                if latest is None or list(expected.items()) != list(latest.items()):
                    log("清单顺序、内容已改动，或巡检已暂停。本轮停止发送。")
                    return
            if uid:
                log(f"平台未查到 {name}，正在按原请求编号重试 {uid}")
            else:
                uid = reserve(self.db, self.actor, spec)
                log(f"正在提交 {name}  请求编号 {uid}")
            receipt = send_registered(self.api, self.db, uid, spec)
            sent += 1
            if self.on_submission:
                self.on_submission(dict(receipt, name=name))
            if self.on_active:
                # 只更新显示，不把新回执计入调度或改变本轮补位逻辑。
                self.on_active((active | {uid: receipt}).values())
            log(f"已登记 {name}  {receipt['state']}  {receipt.get('remote_id') or uid}")
            self.seen_names.add(name)
            finish_local(name)
        if sent:
            self.last_report = None


def poll(watcher, path, cfg, *, sleep=time.sleep, control=None, session=None):
    interval = cfg["poll_seconds"]
    stop_hint = "可在主菜单暂停" if control else "按 Ctrl+C 停止"
    log(f"自动补位已启动，每 {interval} 秒读取 {path.name}。{stop_hint}后续提交。")
    delay = interval

    def reload_jobs():
        if control and control.stop_event.is_set():
            return None
        return read_tasks(path, cfg)

    def patrol(api):
        # 重登后从头核对清单和原编号。发送中过期的请求已登记在 SQLite，不能直接重发。
        jobs = reload_jobs()
        if jobs is None:
            return False
        renewed = watcher.api is not api
        watcher.api = api
        watcher.tick(jobs, reload_jobs=reload_jobs, dequeue=lambda spec: remove_ready(path, cfg, spec))
        if renewed and not (control and control.stop_event.is_set()):
            log("重登后已重新核对云端任务和本地队列，自动补位继续运行")
        return True

    while True:
        try:
            with control.guard if control else nullcontext():
                proceed = session.perform(patrol) if session else patrol(watcher.api)
                if not proceed:
                    return
        except RenewalError:
            raise
        except TrainingHTTPError as exc:
            if exc.status_code in (401, 403):
                raise
            log(f"{exc}。本轮暂停，稍后重新核对。")
            delay = max(interval, min(120, delay * 2))
        except httpx.HTTPError:
            log("平台连接异常，暂停提交并保留本地记录，稍后重查。")
            delay = max(interval, min(120, delay * 2))
        except TrainingError as exc:
            log(f"{exc}。稍后重查。")
            delay = interval
        except (ValueError, KeyError, TypeError, AttributeError):
            log("平台响应或清单格式异常，暂停本轮补位。")
            delay = interval
        else:
            delay = interval
        if control:
            if control.stop_event.wait(delay):
                return
        else:
            sleep(delay)


def run(api, path, cfg, args, journal=None, *, control=None, session=None):
    with control.guard if control else nullcontext():
        if session:
            session.perform(lambda client: client.verify())
            api = session.api
        else:
            api.verify()
    if args.status:
        return show_running(api)
    if getattr(args, "history", False):
        print("\n".join(history_lines(training_history(api))))
        return
    if args.check:
        for line in preview_lines(api, read_tasks(path, cfg, include_drafts=True),
                                  journal=journal, limit=cfg["max_active"]):
            log(line)
        return
    journal = journal or JOURNAL
    with closing(open_journal(journal)) as db:
        watcher = Watcher(api, db, cfg["max_active"],
                          on_active=(lambda rows: control.reconcile(watcher.api, rows)) if control else None,
                          on_submission=control.record_submission if control else None)
        if not args.submit:
            raise TrainingError("缺少正式提交选项")
        key = hashlib.sha256(api.person["id"].encode()).hexdigest()
        with file_lock(journal.with_name(key + ".lock"), "本机当前账号已有巡检进程在运行"):
            if args.once or args.retry_unconfirmed:
                watcher.tick(read_tasks(path, cfg), retry=args.retry_unconfirmed,
                             reload_jobs=lambda: read_tasks(path, cfg),
                             dequeue=lambda spec: remove_ready(path, cfg, spec))
                return
            poll(watcher, path, cfg, control=control, session=session)


OPERATION_ERRORS = (TrainingError, httpx.HTTPError, OSError, sqlite3.Error,
                    ValueError, KeyError, TypeError, AttributeError)


def public_error(exc):
    if isinstance(exc, TrainingError):
        return str(exc)
    if isinstance(exc, (OSError, sqlite3.Error)):
        return "无法读写本地文件或记录，请检查路径和权限"
    return "连接失败或响应格式异常，请核对网络和平台状态"


def services(cfg):
    return {"learning": cfg.get("learning_url") or os.getenv("LEARNING_URL"),
            "auth": cfg.get("auth_url") or os.getenv("LEARNING_AUTH_URL")}


def login(username, prompt=None, *, password=None, learning=None, auth=None):
    learning, auth = service_origins(learning, auth)
    if not username and sys.stdin.isatty():
        username = (prompt("学习平台账号", False) if prompt else input("学习平台账号  ")).strip()
    if not username:
        raise TrainingError("请在默认配置填写 username 或指定 --username")
    def secret(key, title):
        if prompt and not os.getenv(key):
            return prompt(title, True)
        return _secret(key, title + "  ")

    return QueueAPI.login(username, password or secret("LEARNING_PASSWORD", "认证中心密码"),
                          learning=learning, auth=auth,
                          mfa=lambda: secret("LEARNING_MFA_CODE", "动态验证码"))


class ActivityFeed:
    """近期事件由后台线程写入，界面读取快照。"""

    def __init__(self):
        self._items = deque(maxlen=100)
        self._lock = threading.Lock()
        self._revision = 0

    def add(self, text, role="user"):
        with self._lock:
            self._revision += 1
            self._items.append((datetime.now().strftime("%H:%M:%S"), str(text), role))

    def snapshot(self):
        with self._lock:
            return self._revision, tuple(reversed(self._items))


class MenuMonitor:
    """One worker per menu. Keep SQLite in its own thread and serialize account access."""

    def __init__(self, log_sink=None, activity=None, *, history_interval=15):
        self.thread = None
        self.log_sink = log_sink
        self.guard = threading.Lock()
        self.stop_event = threading.Event()
        self.expired = threading.Event()
        self.forbidden = False
        self.cloud = None
        self.last_cloud_at = 0.0
        self.cloud_stale = False
        self.failure = ""
        self.activity = activity
        self._known = {}
        self._cloud_initialized = False
        self._finished_ids = set()
        self._finished_initialized = False
        self._history_interval = history_interval
        self._history_next = 0.0
        self._history_problem = False

    def reset_cloud(self):
        self._known.clear()
        self._cloud_initialized = False
        self._finished_ids.clear()
        self._finished_initialized = False
        self._history_next = 0.0
        self._history_problem = False

    def _finished_event(self, name, state):
        if not self.activity:
            return
        if state in {"SUCCEED", "SUCCEEDED", "SUCCESS", "COMPLETED", "FINISHED", "已完成", "训练完成"}:
            self.activity.add(f"训练完成  {name}", "success")
        elif state in {"FAILED", "EXECUTEFAILED", "EXECUTE_FAILED", "TIMED_OUT", "执行失败", "训练失败"}:
            self.activity.add(f"训练失败  {name}", "warning")
        else:
            self.activity.add(f"训练已结束  {name}  {state}", "stopped")

    def record_submission(self, receipt):
        uid, name = receipt.get("id"), receipt.get("name")
        if uid and name and uid not in self._known:
            if self.activity:
                self.activity.add(f"训练已提交  {name}", "ready")
            self._known[uid] = (name, "PENDING")

    def reconcile(self, api, rows):
        """核对结束列表，确认转态并发现两个巡检间已结束的任务。"""
        rows = list(rows)
        present = {row.get("id"): row for row in rows}
        now = time.monotonic()
        if self.activity and now >= self._history_next:
            self._history_next = now + self._history_interval
            try:
                finished = account_jobs(api, finished=True, timeout=5)
            except OPERATION_ERRORS:
                if self.activity and not self._history_problem:
                    self.activity.add("历史任务查询失败，结束动态可能延迟", "warning")
                self._history_problem = True
            else:
                if self.activity and self._history_problem:
                    self.activity.add("历史任务查询已恢复", "success")
                self._history_problem = False
                ordered = sorted(finished.items(), key=lambda item: job_time(
                    item[1], "finished_at", "ended_at", "completed_at", "observed_at", "created_at"))
                for uid, row in ordered:
                    state = row["state"].strip().upper()
                    if not is_terminal(state):
                        continue
                    if (self._finished_initialized and uid not in self._finished_ids
                            and uid not in self._known
                            and (uid not in present or is_terminal(present[uid]["state"]))):
                        self._finished_event(row["name"], state)
                    self._finished_ids.add(uid)
                    if uid not in present:
                        rows.append(row)
                        present[uid] = row
                self._finished_initialized = True
        for uid, (name, state) in list(self._known.items()):
            if uid in present or is_terminal(state):
                continue
            try:
                found = account_jobs(api, finished=True, job_id=uid, timeout=5)
            except OPERATION_ERRORS:
                continue
            row = found.get(uid)
            if row and row.get("name") == name:
                rows.append(row)
        self.record_cloud(rows)

    def record_cloud(self, rows):
        """历史、预检和巡检共用一次查询的结果。主菜单读快照时不阻塞后台线程。"""
        rows = list(rows)
        for row in rows:
            uid, name = row.get("id"), row.get("name")
            state = (row.get("state") or "").strip().upper()
            if not uid or not name or not state:
                continue
            previous = self._known.get(uid)
            if self.activity and self._cloud_initialized:
                if previous is None and not is_terminal(state):
                    self.activity.add(f"训练已提交  {name}", "ready")
                elif previous and not is_terminal(previous[1]) and is_terminal(state):
                    self._finished_event(name, state)
            if previous or not is_terminal(state):
                self._known[uid] = (name, state)
        self._cloud_initialized = True
        states = Counter(row["state"].strip().upper() for row in rows if not is_terminal(row["state"]))
        running = sum(states[s] for s in ("RUNNING", "运行中", "正在运行"))
        queued = sum(states[s] for s in ("QUEUED", "QUEUEING", "QUEUING", "PENDING", "排队中", "排队"))
        other = sum(states.values()) - running - queued
        self.cloud = (datetime.now(LOCAL_TIME), running, queued, other)
        self.last_cloud_at = time.monotonic()
        self.cloud_stale = False

    @property
    def running(self):
        return self.thread is not None and self.thread.is_alive()

    def fail_auth(self, exc):
        self.stop_event.set()
        self.forbidden = getattr(exc, "status_code", None) == 403
        self.failure = public_error(exc)
        self.expired.set()

    def start(self, session, path, cfg, options):
        if self.running:
            print("自动补位已经在运行。")
            return
        self.stop_event.clear()
        self.failure = ""

        def worker():
            _output.sink = self.log_sink
            try:
                run(session.api, path, cfg, options, control=self, session=session)
            except OPERATION_ERRORS as exc:
                if auth_failure(exc):
                    self.fail_auth(exc)
                self.failure = f"自动补位已停止。{public_error(exc)}"
                log(self.failure)
            finally:
                _output.sink = None

        self.thread = threading.Thread(target=worker, name="training-watch")
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join()
            self.thread = None


class QueueMenu:
    """Shared session for the interactive terminal and the plain text fallback."""

    history_details = staticmethod(history_details)
    history_duration = staticmethod(history_duration)

    def __init__(self, path, cfg, username, *, fullscreen, env_file=None):
        self.path, self.cfg, self.username = path, cfg, username
        self.events = deque(maxlen=500)
        self.activity = ActivityFeed()
        self.monitor = MenuMonitor(self.events.append if fullscreen else None, self.activity,
                                   history_interval=cfg["poll_seconds"])
        self.fullscreen = fullscreen
        self._refresh_stop = threading.Event()
        self._refresh_thread = None
        self._local_stamp = None
        self._local_parts = ()
        self.session = QueueSession(username, env_file, self._report, services=services(cfg))
        self.auto_login = all(self.session.services.values())

    @property
    def api(self):
        return self.session.api

    @api.setter
    def api(self, value):
        self.session.api = value

    def _report(self, message):
        if self.fullscreen:
            self.events.append(f"[{datetime.now():%m-%d %H:%M:%S}] {message}")
        else:
            log(message)

    def close(self):
        self._refresh_stop.set()
        self.monitor.stop()
        if self._refresh_thread:
            self._refresh_thread.join()
            self._refresh_thread = None
        self.session.close()

    def _start_refresh(self):
        """全屏菜单登录一次后复用会话。暂停补位只停止发送任务的线程。"""
        if not self.fullscreen or self._refresh_thread is not None:
            return
        self._refresh_thread = threading.Thread(target=self._refresh_cloud, name="training-cloud-status")
        self._refresh_thread.start()

    def _refresh_cloud(self):
        monitor = self.monitor
        interval = self.cfg["poll_seconds"]
        delay = interval
        while not self._refresh_stop.wait(delay):
            delay = interval
            # 账号会话按顺序访问。自动补位运行时已经有实时快照，不再请求一次。
            with monitor.guard:
                if self._refresh_stop.is_set():
                    return
                if self.api is None or monitor.expired.is_set() or monitor.running:
                    continue
                remaining = monitor.last_cloud_at + interval - time.monotonic()
                if remaining > 0:
                    delay = remaining
                    continue
                try:
                    self.session.perform(lambda api: monitor.reconcile(api, account_jobs(api, timeout=5).values()))
                except OPERATION_ERRORS as exc:
                    if auth_failure(exc):
                        monitor.fail_auth(exc)
                        self._report(monitor.failure)
                    else:
                        # 暂时失败时保留上一次成功的状态和时间，下个周期再查。
                        monitor.cloud_stale = True

    def rows(self):
        return local_rows(self.path)

    def local_parts(self):
        # 仅在文件改变时重新读内容。
        try:
            if self.path == TASKS and not self.path.exists():
                return (("ready", "待提交 0"), ("waiting", "   待确认 0"))
            stat = self.path.stat()
            stamp = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
            if stamp != self._local_stamp:
                rows = self.rows()
                drafts = sum(bool(row.get("_draft")) for row in rows)
                self._local_parts = (("ready", f"待提交 {len(rows) - drafts}"),
                                     ("waiting", f"   待确认 {drafts}"))
                self._local_stamp = stamp
            return self._local_parts
        except (OSError, TrainingError):
            self._local_stamp = None
            return (("warning", "清单读取失败，按 T 查看"),)

    def cloud_display(self, *, compact=False):
        """返回跟随用户名的状态和独立的操作或连接提示。"""
        history_key = "R" if self.fullscreen else "3"
        if self.session.renewing:
            return [], ("waiting", "会话已过期，正在自动重新登录…")
        if self.monitor.expired.is_set():
            if self.monitor.forbidden:
                return [], ("warning", "平台拒绝访问，请核对账号和训练权限")
            return [], ("warning", f"云端登录已失效，按 {history_key} 重新登录")
        snapshot = self.monitor.cloud
        if snapshot is None:
            if self.monitor.cloud_stale:
                return [], ("warning", "云端刷新失败，稍后自动重试")
            if self.api is not None or self.monitor.running:
                return [], ("user", "云端查询中…")
            return [("muted", "本地模式")], ("user", f"{history_key} 登录并查看训练历史")
        _, running, queued, other = snapshot
        parts = [("label", "云端 " if compact else "云端   "),
                 ("running", f"运行{running}" if compact else f"运行中 {running}"),
                 ("waiting", f" 排队{queued}" if compact else f"   排队中 {queued}")]
        if other:
            parts.append(("label", f" 其他{other}" if compact else f"   其他未结束 {other}"))
        if self.monitor.cloud_stale:
            return parts, ("warning", "云端刷新失败，保留上次结果")
        return parts, None

    def cloud_parts(self, *, compact=False):
        parts, note = self.cloud_display(compact=compact)
        if note:
            parts.append((note[0], ("   " if parts else "") + note[1]))
        return parts

    def local_summary(self):
        return "".join(text for _, text in self.local_parts())

    def cloud_summary(self, *, compact=False):
        return "".join(text for _, text in self.cloud_parts(compact=compact))

    def scripts(self):
        directory = self.path.parent.resolve()
        return sorted("@" + p.name for p in directory.glob("*.sh")
                      if p.is_file() and not p.name.startswith(".")
                      and p.resolve().is_relative_to(directory))

    def update(self, rows, index, **fields):
        change_task(self.path, self.cfg, index=index, expected=rows, notify=False, **fields)

    def move(self, rows, index):
        return move_task(self.path, self.cfg, rows, index, confirm=bool(rows[index].get("_draft")))

    def reorder(self, rows, index, next_key):
        group = [i for i, r in enumerate(rows) if r.get("_draft") == rows[index].get("_draft")]
        order = pick_order(len(group), next_key, cursor=group.index(index), moving=True)
        if order is None:
            return None
        full = list(range(len(rows)))
        for src, dst in enumerate(order):
            full[group[src]] = group[dst]
        save_order(self.path, rows, full, notify=False)
        return full.index(index)

    def details(self, row):
        spec = next(iter(tasks_from([row], self.path.parent, self.cfg).values()))
        paths = [
            f"{m['source_path']} → {m['mount_path']}  {'只读' if m.get('read_only') else '任务内可写'}"
            for m in spec.get("mounts", [])
            if m.get("usage") != "OUTPUT" and m.get("source_path") and m.get("mount_path")
        ]
        return [spec["name"], f"{spec['nodes']} 节点 × {spec['gpu']} 卡  ·  {spec.get('gpu_type', '')}",
                f"CPU {spec['cpu']} 核  ·  内存 {spec['memory_gb']} GiB",
                spec.get("framework_environment") or spec.get("image_url", ""),
                *(["", "输入挂载", *paths] if paths else []),
                "", "启动命令", *spec["command"].splitlines()]

    def _clear_session(self):
        self.session.close()
        self.monitor.cloud = None
        self.monitor.reset_cloud()
        self.monitor.cloud_stale = False
        self.monitor.failure = ""
        self.monitor.forbidden = False
        self.monitor.expired.clear()

    def startup_login(self, prompt=None):
        """登录并读取本人任务。中途取消或失败时，不留下半初始化的会话。"""
        if self.api is not None:
            return
        ready = False
        try:
            self.online("cloud", prompt)
            ready = True
        finally:
            if not ready:
                with self.monitor.guard:
                    self._clear_session()

    def online(self, action, prompt=None, *, job_id=None):
        def query(api):
            api.verify()
            if action == "cloud":
                self.monitor.reconcile(api, account_jobs(api).values())
                return []
            if action == "status":
                return running_lines(api)
            if action == "history":
                groups = training_history(api)
                self.monitor.record_cloud([*groups[0], *groups[1]])
                return groups
            if action == "checkpoints":
                return api.checkpoints(job_id)
            if action == "check":
                return list(preview_lines(api, jobs, limit=self.cfg["max_active"],
                                          on_active=self.monitor.record_cloud))
            raise TrainingError("未知菜单操作")

        with self.monitor.guard:
            try:
                if action == "start" and self.monitor.running:
                    return ["自动补位已经在运行。"]
                if action in ("start", "check"):
                    jobs = read_tasks(self.path, self.cfg, include_drafts=action == "check")
                    if action == "check" and not jobs:
                        return ["本地清单为空，添加任务后再检查。", "按 R 可在主菜单查看训练历史。"]
                if self.monitor.expired.is_set():
                    self._clear_session()
                if self.api is None:
                    self.session.connect(login, prompt)
                    self.username = self.session.username
                if action == "start":
                    opts = argparse.Namespace(submit=True, check=False, status=False,
                                              once=False, retry_unconfirmed=None)
                    self.monitor.start(self.session, self.path, self.cfg, opts)
                    self._start_refresh()
                    return ["已启动自动补位。"]
                result = self.session.perform(query)
                self._start_refresh()
                return result
            except (TrainingHTTPError, RenewalError) as exc:
                if auth_failure(exc):
                    # 仍持有账号锁，先发停止信号。不能在这里 join 等待同一把锁的巡检线程。
                    self.monitor.fail_auth(exc)
                    self._report(self.monitor.failure)
                raise


def text_menu(app):
    """Line-oriented controls for terminals without cursor navigation."""
    actions = {"1": "start", "2": "check", "k": "check", "3": "history"}
    if app.auto_login and sys.stdin.isatty() and sys.stdout.isatty():
        print(f"登录学习平台   {app.username or ''}   Ctrl+C 进入本地模式")
        try:
            app.startup_login()
        except (KeyboardInterrupt, EOFError):
            print("\n已进入本地模式。")
        except OPERATION_ERRORS as exc:
            print(f"登录未完成。{public_error(exc)}。已进入本地模式。")
    while True:
        try:
            print("\n训练队列   3 训练历史   O 训练产出（COS）   1 启动补位   8 暂停补位   0 退出")
            print("本地任务管理   7 清单   4 添加   5 修改   6 删除   9 排序   C 确认或暂缓   K 检查全部配置")
            print(f"{app.username or '未指定'}   {app.cloud_summary()}")
            print(f"{app.local_summary()}   补位{'运行中' if app.monitor.running else '已暂停'}")
            choice = input("请选择操作  ").strip().lower()
            if choice in {"0", "q"}:
                return 0
            if choice == "8":
                app.monitor.stop()
                print("自动补位已停止，已登记的云端任务继续运行。")
            elif choice == "o":
                text_outputs()
            elif choice in {"4", "5", "6", "7", "9", "c"}:
                with app.monitor.guard:
                    local_menu(choice, app.path, app.cfg)
            elif choice in actions:
                result = app.online(actions[choice])
                for message in (history_lines(result) if choice == "3" else result):
                    print(message)
            elif choice:
                print("请输入菜单编号、C、K 或 O。")
        except EOFError:
            return 0
        except KeyboardInterrupt:
            app.monitor.stop()
            print("\n本次操作和自动补位已停止，已登记的云端任务继续运行。")
        except OPERATION_ERRORS as exc:
            print(f"操作未完成。{public_error(exc)}")


def menu(path, cfg, username, *, outputs_only=False, env_file=None):
    fullscreen = sys.stdin.isatty() and sys.stdout.isatty() and os.getenv("TERM") != "dumb"
    if fullscreen:
        try:
            import curses
        except ImportError:
            fullscreen = False
        else:
            try:
                curses.setupterm()
            except curses.error:
                fullscreen = False
    app = QueueMenu(path, cfg, username, fullscreen=fullscreen, env_file=env_file)
    try:
        if fullscreen:
            from training_menu import TerminalMenu
            return curses.wrapper(lambda screen: TerminalMenu(screen, app, OPERATION_ERRORS,
                                                              public_error).run(outputs_only=outputs_only))
        if outputs_only:
            text_outputs()
            return 0
        return text_menu(app)
    finally:
        app.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                     epilog="首次安装请运行 ./queue --init，已有文件将保留。")
    parser.add_argument("--tasks", type=Path, default=TASKS, help="任务清单 JSON 文件")
    parser.add_argument("--config", type=Path, default=LOCAL_CONFIG if LOCAL_CONFIG.exists() else CONFIG,
                        help="本地配置 JSON 文件")
    parser.add_argument("--username", default=os.getenv("LEARNING_USERNAME"), help="学习平台账号")
    parser.add_argument("--interval", type=int, help="巡检间隔秒数，默认 15")
    parser.add_argument("--limit", type=int, choices=(1, 2), help="本人云端未结束任务上限，含排队，默认 2")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--menu", action="store_true", help="打开交互菜单，方向键选择、回车确认、Esc 返回")
    modes.add_argument("--outputs", action="store_true", help="打开 COS 训练产出管理页面")
    modes.add_argument("--bridge", metavar="HOST", help="临时向中转机提供指定 SSH 目标的下载连接")
    modes.add_argument("--offline", action="store_true", help="只检查本地清单，默认行为")
    modes.add_argument("--list", action="store_true", help="按编号显示本地清单")
    modes.add_argument("--inspect", metavar="NAME", help="离线显示指定任务的队列、脚本、资源与实际挂载配置")
    modes.add_argument("--add", nargs=2, metavar=("NAME", "COMMAND"), help="新增到待确认，可用 @script.sh")
    modes.add_argument("--confirm", metavar="NAME", help="确认任务并移入待提交队尾")
    modes.add_argument("--hold", metavar="NAME", help="把待提交任务放回待确认")
    modes.add_argument("--edit", metavar="NAME", help="按原名修改本地任务，配合 --new-name 或 --command")
    modes.add_argument("--delete", metavar="NAME", help="按名称删除本地条目，保留云端任务")
    parser.add_argument("--new-name", help="修改后的平台任务名称")
    parser.add_argument("--command", help="修改后的启动命令或 @script.sh")
    modes.add_argument("--check", action="store_true", help="登录并预检，禁止提交")
    modes.add_argument("--status", action="store_true", help="仅列出本人 RUNNING 任务，每行一个")
    modes.add_argument("--history", action="store_true", help="列出本人当前与历史训练和时间")
    modes.add_argument("--submit", action="store_true", help="开始自动提交，持续读取清单直到 Ctrl+C")
    parser.add_argument("--once", action="store_true", help="配合 --submit 只补位一轮")
    parser.add_argument("--retry-unconfirmed", metavar="NAME", help="配合 --submit 仅重试原编号一次")
    args = parser.parse_args(argv)
    if (args.edit is not None) != (args.new_name is not None or args.command is not None):
        parser.error("--edit 需要搭配 --new-name 或 --command")
    if (args.once or args.retry_unconfirmed is not None) and not args.submit:
        parser.error("--once 和 --retry-unconfirmed 需要明确指定 --submit")
    if args.retry_unconfirmed is not None and not args.retry_unconfirmed.strip():
        parser.error("必须指定要重试的任务名")
    try:
        cfg = settings(args.config, args.interval, args.limit)
        if args.menu or args.outputs or args.bridge is not None:
            configure_storage(cfg)
        if args.bridge is not None:
            from training_transfer import bridge
            bridge(args.bridge)
            return 0
        path = args.tasks.resolve()
        username = args.username or cfg.get("username")
        if args.list:
            show_local(local_rows(path))
            return 0
        targets = (args.edit, args.delete, args.confirm, args.hold, args.inspect)
        target = next((arg for arg in targets if arg is not None), None)
        if target is not None:
            rows = local_rows(path)
            matches = [i for i, row in enumerate(rows) if row.get("name") == target]
            if len(matches) != 1:
                raise TrainingError("清单中找不到唯一的同名任务，请用 --list 核对")
            if args.inspect is not None:
                info = inspect_task(rows[matches[0]], path.parent, cfg)
                print(json.dumps(info, ensure_ascii=False, indent=2))
                return 0
            if args.confirm is not None or args.hold is not None:
                move_task(path, cfg, rows, matches[0], confirm=args.confirm is not None)
                show_local(local_rows(path))
                return 0
            change_task(path, cfg, index=matches[0], expected=rows, name=args.new_name,
                        command=args.command, delete=args.delete is not None)
            return 0
        if args.add:
            add_task(path, cfg, *args.add)
            return 0
        env_file = None
        if (args.menu and all(services(cfg).values())) or args.submit or args.check or args.status or args.history:
            username, env_file = account_options(args.username, cfg.get("username"), ENV_FILE)
        if args.menu or args.outputs:
            return menu(path, cfg, username, outputs_only=args.outputs, env_file=env_file)
        if not (args.status or args.history):
            print(f"账号 {username or '未指定'}  未结束任务上限 {cfg['max_active']}  巡检间隔 {cfg['poll_seconds']} 秒")
            rows = local_rows(path)
            drafts = sum(bool(r.get("_draft")) for r in rows)
            print(f"清单 {path}  待提交 {len(rows)-drafts} 项  待确认 {drafts} 项")
            jobs = read_tasks(path, cfg, include_drafts=not args.submit)
            if not args.submit:
                for name, spec in jobs.items():
                    print(f"  {name}  {spec['nodes']} 节点 × {spec['gpu']} 卡  配置 {digest(spec)[:10]}")
        if not (args.submit or args.status or args.history or args.check):
            print("本地检查完成，未登录或提交。")
            return 0
        with closing(QueueSession(username, env_file, log, services=services(cfg))) as session:
            session.connect(login)
            if args.submit:
                run(session.api, path, cfg, args, session=session)
            else:
                session.perform(lambda api: run(api, path, cfg, args))
        return 0
    except KeyboardInterrupt:
        log("已停止本地操作。已登记的云端任务继续运行。")
        return 130
    except TrainingError as exc:
        error = str(exc)
    except (OSError, sqlite3.Error, EOFError):
        error = "无法读取或写入配置、终端或本地记录，请检查路径和权限"
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        error = "网络、平台响应或清单格式异常。如有发送中的请求，请先在平台按原编号核对"
    print(f"已停止。{error}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
