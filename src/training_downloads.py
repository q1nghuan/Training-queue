"""将平台检查点和 COS 多选统一成相对文件清单，串行下载，避免同时写入同一目录。"""

import json
import os
import sqlite3
import threading
import time
from collections import deque
from contextlib import closing
from dataclasses import asdict, dataclass, field
from uuid import UUID, uuid4

import training_cos_reader as reader
from training_api_client import TrainingError
from training_outputs import Outputs, file_size
from training_receiver import Refuse, relative, validate
from training_transfer import Channels, Location, Retry

SUCCESS = {"SUCCEED", "SUCCEEDED", "SUCCESS", "COMPLETED", "FINISHED", "已完成", "训练完成"}


def download_size(size):
    # 与网页的十进制 GB 对齐。磁盘余量继续用 GiB。
    return f"{size / 10**9:.2f} GB" if size >= 10**9 else file_size(size)


@dataclass(frozen=True)
class Checkpoint:
    step: str
    prefix: str
    files: dict
    complete: bool

    @property
    def folder(self):
        parts = self.prefix.strip("/").split("/")
        if "checkpoints" in parts:
            i = len(parts) - 1 - parts[::-1].index("checkpoints")
            if i > 0 and i + 2 < len(parts):
                return parts[i-1] + "/" + parts[-2]
        return parts[-2]

    @property
    def total(self):
        return sum(self.files.values())


def checkpoints(row, inventory, output_prefix=None):
    output_prefix = output_prefix or reader.ROOT
    if row["state"] not in SUCCESS or inventory["job_id"] != row["id"]:
        raise TrainingError("检查点与已成功的训练不匹配")
    result = []
    for item in inventory["items"] if inventory["configured"] else []:
        path = item["path"].removeprefix("cos://" + reader.BUCKET + "/").strip("/")
        if "://" in path or not relative(path):
            raise TrainingError("检查点的存储桶或路径不匹配")
        if not path.startswith(reader.ROOT):
            if item["path"].startswith("cos://"):
                raise TrainingError("检查点不在配置的输出目录内")
            # 平台也可能只给出相对于该任务产出目录的路径。
            uid = row["id"]
            if uid in path.split("/"):
                path = path.split(uid + "/", 1)[-1]
            path = output_prefix.rstrip("/") + "/" + row["name"] + "/" + uid + "/" + path
        reader.check_key(path)
        step = path.rsplit("/", 1)[-1]
        if (row["id"] not in path.split("/") or not step.isdecimal()
                or int(step) != int(item["step"])):
            raise TrainingError("检查点的任务编号或步数不匹配")
        files = {f["name"]: f["size"] for f in item["files"]}
        if not files:
            continue
        if (len(files) != len(item["files"]) or
                any(not relative(k) or type(n) is not int or n < 0 for k, n in files.items())):
            raise TrainingError("检查点文件名或大小异常")
        result.append(Checkpoint(step, path + "/", files, bool(item["marked_complete"] and "COMPLETE" in files)))
    return sorted(result, key=lambda c: (c.complete, int(c.step)), reverse=True)


def inference(name):
    return name == "model.safetensors" or name == "metadata.pt" or name.startswith("assets/")


def checked_files(rows):
    try:
        validate(rows, reader.ROOT)
    except Refuse as exc:
        raise TrainingError(str(exc)) from None
    # COMPLETE 必须晚于所有数据文件落盘。
    return sorted(rows, key=lambda f: (f["path"].split("/")[-1] == "COMPLETE", f["path"]))


def model_files(cos, selected, mode, custom=None):
    files = []
    for cp in selected:
        tree = cos.request("tree", cp.prefix)
        actual = {key[len(cp.prefix):]: (size, tag) for key, size, tag in tree
                  if key.startswith(cp.prefix)}
        if {k: v[0] for k, v in actual.items()} != cp.files:
            raise TrainingError("COS 与平台文件清单不一致，请刷新后核对")
        if mode == "inference":
            if "model.safetensors" not in cp.files:
                raise TrainingError("此检查点的权重布局不同，请选完整版或自定义文件")
            names = {name for name in cp.files if inference(name)}
        elif mode == "custom":
            names = {name for name in cp.files if (cp.prefix, name) in custom}
        else:
            names = set(cp.files)
        names.discard("COMPLETE")
        if cp.complete and names and names | {"COMPLETE"} == set(cp.files):
            names.add("COMPLETE")
        for name in names:
            size, tag = actual[name]
            files.append(dict(path=cp.step + "/" + name, size=size, etag=tag, key=cp.prefix + name))
    return checked_files(files)


def output_files(cos, keys):
    """跨目录勾选时保留公共父目录以下的层级。所选子项与父目录去重。"""
    keys = sorted(set(keys))
    parents = [key.rstrip("/").rsplit("/", 1)[0] for key in keys]
    base = os.path.commonpath(parents) + "/"
    reader.check_key(base)
    items = {}
    for key in keys:
        reader.check_key(key)
        if key.endswith("/"):
            for path, size, tag in cos.request("tree", key):
                if not path.startswith(key):
                    raise TrainingError("目录返回了不匹配的文件")
                items[path] = (size, tag)
        elif key not in items:
            path, size, tag, _ = cos.request("meta", key)
            if path != key:
                raise TrainingError("文件信息不匹配")
            items[path] = (size, tag)
        if len(items) > 5000:
            raise TrainingError("一次最多下载 5000 个文件，请缩小选择范围")
    omitted = 0
    for key in list(items):
        if key.endswith("/COMPLETE"):
            prefix = key[:-len("COMPLETE")]
            all_files = cos.request("tree", prefix)
            if len(all_files) < 2 or any(items.get(k) != (s, t) for k, s, t in all_files):
                omitted += 1
                del items[key]
    if not items:
        raise TrainingError("目录为空，或只选中了 COMPLETE。请选择所需文件或整步目录")
    files = checked_files([dict(key=key, size=s, etag=t, path=key[len(base):])
                           for key, (s, t) in items.items()])
    return files, omitted


def with_folder(files, folder):
    if not folder:
        return files
    if not relative(folder):
        raise TrainingError("请输入相对目录，例如 Example/run01。留空直接使用根目录")
    return checked_files([dict(f, path=folder + "/" + f["path"]) for f in files])


@dataclass(eq=False)
class Download:
    name: str
    dest: Location
    files: list
    state: str = "排队中"
    detail: str = ""
    transferred: int = 0
    speed: float = 0
    index: int = 0
    stop: threading.Event = field(default_factory=threading.Event)
    created: str = field(default_factory=lambda: time.strftime("%m-%d %H:%M"))
    record_id: str = field(default_factory=lambda: str(uuid4()))
    inspection: str = field(default="", repr=False)
    observed: int | None = field(default=None, repr=False)
    generation: int = field(default=0, repr=False)
    total: int = field(init=False)

    def __post_init__(self):
        self.total = sum(f["size"] for f in self.files)

    @property
    def active(self):
        return self.state in {"排队中", "下载中", "重连中", "暂停中"}

    @property
    def display_state(self):
        if self.state == "已完成":
            return {"pending": "待核验", "checking": "核验中", "missing": "待续传"}.get(
                self.inspection, self.state)
        return self.state

    @property
    def display_transferred(self):
        return self.observed if self.inspection == "missing" and self.observed is not None else self.transferred

    @property
    def percent(self):
        if self.display_state == "已完成":
            return 100
        return min(99, self.display_transferred * 100 // max(1, self.total))

    @property
    def rate(self):
        if self.state not in {"下载中", "重连中"}:
            return ""
        speed = round(self.speed) if self.state == "下载中" else 0
        return f"{file_size(speed)}/s" if speed > 0 else "0.0 MiB/s"

    @property
    def sizes(self):
        return f"{file_size(self.display_transferred)}/{file_size(self.total)}"

    def summary(self, compact=False):
        size = "" if compact else f"  {self.sizes}"
        return f"{self.display_state} {self.percent:3}%  {self.name}  → {self.dest.name}{size}  {self.rate}".rstrip()

    def details(self):
        added = self.created if self.created == "加入时间未知" else self.created + "  加入下载队列"
        return [self.name, self.summary(), self.detail, added,
                self.dest.host + "  " + self.dest.root, "",
                *[f"{file_size(f['size'])}  {f['path']}" for f in self.files]]


class Downloads:
    def __init__(self, activity=None, *, history=None):
        self.channels = Channels()
        self.activity = activity
        self.history = history
        self.items = []
        self._worker = None
        self._verification_worker = None
        self._lock = threading.Lock()
        self._history_warned = False
        self._load_history()

    def _history_error(self):
        if self.activity and not self._history_warned:
            self.activity.add("下载历史读写失败，请检查本机状态目录", "warning")
        self._history_warned = True

    def _load_history(self):
        if not self.history or not self.history.exists():
            return
        try:
            with closing(sqlite3.connect(self.history.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
                records = db.execute("SELECT id, record FROM downloads ORDER BY rowid").fetchall()
            for record_id, raw in records:
                try:
                    data = json.loads(raw)
                    files = data["files"]
                    validate(files, reader.ROOT)
                    dest = Location(**data["dest"])
                    state = data["state"]
                    if state not in {"排队中", "下载中", "重连中", "暂停中", "已暂停", "失败", "已完成"}:
                        raise ValueError("invalid state")
                    job = Download(data["name"], dest, files, state=state,
                                   detail=data["detail"], transferred=data["transferred"],
                                   index=data["index"], created=data["created"], record_id=data["record_id"])
                    if (not isinstance(job.name, str) or not job.name.isprintable()
                            or not isinstance(job.created, str) or not isinstance(job.detail, str)
                            or type(job.transferred) is not int or not 0 <= job.transferred <= job.total
                            or type(job.index) is not int or not 0 <= job.index < len(files)
                            or str(UUID(job.record_id)) != job.record_id or record_id != job.record_id):
                        raise ValueError("invalid record")
                    if job.active:
                        job.state, job.detail = "已暂停", "上次退出时中断，按 R 续传"
                    elif job.state == "已完成":
                        job.inspection = "pending"
                        job.detail = "历史记录，尚未核验当前目标文件"
                    self.items.append(job)
                except (ValueError, TypeError, KeyError, AttributeError, Refuse, TrainingError):
                    self._history_error()
        except (OSError, sqlite3.Error):
            self._history_error()

    def _save_history(self, job):
        if not self.history:
            return
        try:
            self.history.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            data = {key: getattr(job, key) for key in
                    ("name", "state", "detail", "transferred", "index", "created", "record_id")}
            data["files"] = [{key: f[key] for key in ("path", "key", "size", "etag")} for f in job.files]
            data["dest"] = asdict(job.dest)
            with closing(sqlite3.connect(self.history, timeout=2)) as db, db:
                db.execute("CREATE TABLE IF NOT EXISTS downloads (id TEXT PRIMARY KEY, record TEXT NOT NULL)")
                db.execute("INSERT INTO downloads VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET record=excluded.record",
                           (job.record_id, json.dumps(data, ensure_ascii=False)))
            os.chmod(self.history, 0o600)
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
            self._history_error()

    def remove(self, job):
        with self._lock:
            if job.active:
                raise TrainingError("请先暂停下载")
            if self.history and self.history.exists():
                try:
                    with closing(sqlite3.connect(self.history, timeout=2)) as db, db:
                        db.execute("DELETE FROM downloads WHERE id = ?", (job.record_id,))
                except (OSError, sqlite3.Error):
                    raise TrainingError("无法删除本机下载记录") from None
            self.items.remove(job)

    @property
    def active(self):
        return any(d.active for d in self.items)

    def add(self, job):
        with self._lock:
            paths = {job.dest.root + "/" + f["path"] for f in job.files}
            for other in self.items:
                if other is job and other.active:
                    raise TrainingError("下载已在队列中")
                if other.active and job.dest.host == other.dest.host and any(
                        other.dest.root + "/" + f["path"] in paths for f in other.files):
                    raise TrainingError("相同目标已在下载队列中")
            if job not in self.items:
                self.items.append(job)
            job.stop.clear()
            job.state, job.detail, job.speed = "排队中", "", 0
            job.inspection, job.observed = "", None
            job.generation += 1
            self._save_history(job)
            if self._worker is None:
                self._worker = threading.Thread(target=self._run, daemon=True, name="cos-download")
                self._worker.start()

    def recheck_completed(self, selected=None):
        """Recheck current destination paths without blocking the terminal or rewriting history."""
        with self._lock:
            if self._verification_worker and self._verification_worker.is_alive():
                return False
            jobs = [job for job in (self.items if selected is None else selected)
                    if job in self.items and job.state == "已完成"]
            if not jobs:
                return False
            for job in jobs:
                if job.inspection in {"", "pending", "checking"}:
                    job.inspection = "checking"
            checks = [(job, job.generation) for job in jobs]
            self._verification_worker = threading.Thread(
                target=self._recheck, args=(checks,), daemon=True, name="cos-history-check")
            self._verification_worker.start()
            return True

    def _recheck(self, jobs):
        for job, generation in jobs:
            try:
                verified = self.channels.exchange(job.dest, job.files, verify=True)
                if (not isinstance(verified, list) or len(verified) != len(job.files)
                        or any(type(value) is not bool for value in verified)):
                    raise TrainingError("目标核验响应异常")
                if all(verified):
                    inspection, detail, observed = "ok", "当前目标文件已核验", None
                else:
                    _, need, _ = self.channels.exchange(job.dest, job.files)
                    if type(need) is not int or not 0 <= need <= job.total:
                        raise TrainingError("目标核验响应异常")
                    inspection, detail, observed = "missing", "当前目标缺少最终文件，按 R 续传", job.total - need
            except Exception:
                # A failed or malformed response cannot establish that files are missing.
                inspection, detail, observed = "pending", "无法核验当前目标，按 V 重试并检查 SSH", None
            with self._lock:
                if job in self.items and job.state == "已完成" and job.generation == generation:
                    job.inspection, job.detail, job.observed = inspection, detail, observed

    def pause(self, job):
        with self._lock:
            if job.active:
                job.stop.set()
                job.state = "已暂停" if job.state == "排队中" else "暂停中"
                self._save_history(job)

    def _run(self):
        while True:
            with self._lock:
                job = next((d for d in self.items if d.state == "排队中"), None)
                if job is None:
                    self._worker = None
                    return
                job.state = "下载中"
            try:
                confirmed = self._transfer(job)
            except Exception as exc:
                # 不显示 urllib、子进程、原始 API 响应或签名 URL。
                detail = str(exc) if isinstance(exc, TrainingError) else "连接中断，请检查 SSH 和 COS"
                outcome = "失败"
            else:
                if confirmed is True:
                    detail, outcome = "", "已完成"
                else:
                    detail, outcome = "目标文件未确认完成，可按 R 续传", "失败"
            with self._lock:
                job.detail = detail
                job.state = "已暂停" if job.stop.is_set() else outcome
                if job.state == "已完成":
                    job.inspection, job.observed = "ok", None
                self._save_history(job)
                if self.activity:
                    if job.state == "已完成":
                        self.activity.add(f"下载完成  {job.name}  → {job.dest.name}", "success")
                    elif job.state == "失败":
                        self.activity.add(f"下载失败  {job.name}  → {job.dest.name}", "warning")

    def _transfer(self, job):
        offsets = [0]
        for f in job.files:
            offsets.append(offsets[-1] + f["size"])
        samples = deque()

        def progress(i, size):
            now = time.monotonic()
            # Ignore earlier files already counted when resuming this job. The first
            # report for each part file includes existing bytes, not new throughput.
            if i < job.index:
                return
            if i != job.index or (samples and size < samples[-1][1]):
                samples.clear()
                job.speed = 0
            job.index, job.transferred = i, offsets[i] + size
            # Parts can arrive out of order. Smooth bursts over the last ten seconds.
            while len(samples) > 1 and samples[1][0] <= now - 10:
                samples.popleft()
            if not samples or now - samples[-1][0] >= 0.2:
                samples.append((now, size))
            start, baseline = samples[0]
            if now - start >= 1:
                job.speed = max(0, (size - baseline) / (now - start))

        for attempt in range(3):
            if job.stop.is_set():
                return False
            cos = Outputs()
            try:
                job.state, job.detail, job.speed = "下载中", "", 0
                samples.clear()
                received = self.channels.exchange(job.dest, job.files, cos=cos, progress=progress, stop=job.stop,
                                                  route=lambda msg: setattr(job, "detail", msg))
                if job.stop.is_set():
                    return False
                if received is not True:
                    raise Retry("未收到完整传输确认")
                job.detail = "正在核验目标文件"
                verified = self.channels.exchange(job.dest, job.files, stop=job.stop, verify=True)
                if job.stop.is_set():
                    return False
                if (not isinstance(verified, list) or len(verified) != len(job.files)
                        or any(value is not True for value in verified)):
                    raise TrainingError("目标文件尚未全部完成或核验未通过，已保留可续传部分")
                return True
            except (Retry, OSError):
                if attempt == 2:
                    raise
                job.state, job.detail = "重连中", f"准备第 {attempt+1}/2 次续传"
            finally:
                cos.close()
            job.stop.wait(2 ** (attempt + 1))

    def close(self):
        for job in self.items:
            self.pause(job)
        worker = self._worker
        if worker:
            worker.join(timeout=3)
        if self._verification_worker:
            self._verification_worker.join(timeout=3)
        self.channels.close()
