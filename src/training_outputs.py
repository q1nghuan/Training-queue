"""训练产出浏览。可在本机或指定的 SSH 主机上读取 COS。"""

import json
import os
import re
import select
import shlex
import subprocess
import sys
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

import training_cos_reader as reader
from training_api_client import TrainingError

SSH_HOST = ""
CONFIG_DIR = ""


def configure_storage(cfg):
    """One OUTPUT mount determines the bucket, region and permitted path for this process."""
    global SSH_HOST, CONFIG_DIR
    options = cfg.get("cos", {})
    if not isinstance(options, dict) or set(options) - {"ssh_host", "config_dir", "internal"}:
        raise TrainingError("请检查 cos 配置字段")
    host, folder, internal = (options.get("ssh_host", ""), options.get("config_dir", ""),
                              options.get("internal", False))
    if not isinstance(host, str) or (host and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}", host)):
        raise TrainingError("cos.ssh_host 只能填写 SSH 别名")
    if not isinstance(folder, str) or (folder and not (folder.startswith("/") and folder.isprintable())):
        raise TrainingError("cos.config_dir 必须是受信任的绝对目录")
    if type(internal) is not bool:
        raise TrainingError("cos.internal 必须是布尔值")
    outputs = [m for m in cfg["defaults"].get("mounts", [])
               if isinstance(m, dict) and m.get("usage") == "OUTPUT" and m.get("kind") == "COS"]
    if len(outputs) > 1:
        raise TrainingError("请仅配置一个默认 COS 输出目录")
    mount = outputs[0] if outputs else {}
    bucket, region = mount.get("bucket", ""), mount.get("region", "")
    root = mount.get("source_path", "")
    if not mount or any(isinstance(v, str) and v.startswith("REPLACE_") for v in (bucket, region, root)):
        bucket, region, root = "", "", "training-outputs/"
    if not isinstance(root, str):
        raise TrainingError("COS 输出前缀必须是非空目录")
    try:
        reader.configure(bucket, region, root.rstrip("/") + "/", internal, bool(folder))
    except ValueError:
        raise TrainingError("请检查 COS 输出前缀，须指定桶内的非空相对目录") from None
    SSH_HOST, CONFIG_DIR = host, folder


def direct_cos():
    return not SSH_HOST


def storage_host():
    try:
        return reader.public_host()
    except ValueError:
        raise TrainingError("请先在本地配置中填写 OUTPUT 挂载的 COS 桶名、地域和目录") from None


def worker_args(writer=None):
    """Only code and non-secret settings cross SSH. Credentials stay on the COS host."""
    storage_host()
    reader_source = Path(reader.__file__).read_text(encoding="utf-8")
    source = ("import json,sys,types\n"
              "m=types.ModuleType('training_cos_reader')\n"
              f"exec({reader_source!r},m.__dict__)\n"
              "m.configure(*json.loads(sys.argv[1]))\n"
              "sys.modules['training_cos_reader']=m\n")
    source += Path(writer.__file__).read_text(encoding="utf-8") if writer else "m.main()"
    options = json.dumps([reader.BUCKET, reader.REGION, reader.ROOT, reader.INTERNAL, bool(CONFIG_DIR)])
    # Only an explicitly selected directory may supply a local Python credentials module.
    flags = ["-B", "-u", "-c"] if CONFIG_DIR else ["-I", "-B", "-u", "-c"]
    if direct_cos():
        return [sys.executable, *flags, source, options], CONFIG_DIR or None
    command = shlex.join(["python3", *flags, source, options])
    if CONFIG_DIR:
        command = "cd " + shlex.quote(CONFIG_DIR) + " && " + command
    return ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
            "-o", "StrictHostKeyChecking=yes", "-o", "ForwardAgent=no", SSH_HOST, command], None


def file_size(length):
    if length is None:
        return "目录"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if length < 1024 or unit == "TiB":
            return f"{length} B" if unit == "B" else f"{length:.1f} {unit}"
        length /= 1024


def printable(value):
    return "".join(c if c.isprintable() else " " for c in value)


class Connection:
    """两种入口共用独立的只读进程。仅通过标准输入传递操作名和对象键。"""

    def __init__(self):
        args, cwd = worker_args()
        self.read_error = ("读取 COS 失败，请检查本机 Python 环境和 COS 配置后按 R 重试" if direct_cos()
                           else "无法读取 COS，请检查 SSH 连接和中转机配置后按 R 重试")
        try:
            self.proc = subprocess.Popen(
                args, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
        except OSError:
            raise TrainingError(self.read_error) from None

    def close(self):
        proc = self.proc
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        with suppress(OSError):
            proc.stdin.close()
        proc.stdout.close()

    def forward(self, sock, obj, offset, stop, progress):
        reader.check_key(obj["key"])
        args = ["stream", obj["key"], offset, obj["size"], obj["etag"]]
        self.proc.stdin.write((json.dumps(args) + "\n").encode())
        self.proc.stdin.flush()
        remaining, deadline = obj["size"] - offset, time.monotonic() + 40
        sock.settimeout(30)
        try:
            while remaining and not stop.is_set():
                if not select.select([self.proc.stdout], [], [], 0.5)[0]:
                    if time.monotonic() > deadline:
                        raise TimeoutError
                    continue
                data = os.read(self.proc.stdout.fileno(), min(1024 * 1024, remaining))
                if not data:
                    raise ConnectionError
                sock.sendall(data)
                remaining -= len(data)
                progress(obj["size"] - remaining)
                deadline = time.monotonic() + 40
        finally:
            sock.settimeout(0.5)

    def request(self, action, key):
        reader.check_key(key)
        proc = self.proc
        try:
            proc.stdin.write((json.dumps([action, key]) + "\n").encode())
            proc.stdin.flush()
            deadline = time.monotonic() + 35
            buf = bytearray()
            while not buf.endswith(b"\n"):
                left = deadline - time.monotonic()
                if left <= 0 or not select.select([proc.stdout], [], [], left)[0]:
                    raise TrainingError("读取训练产出超时，请按 R 重连")
                data = os.read(proc.stdout.fileno(), 65536)
                if not data:
                    raise OSError("reader disconnected")
                buf.extend(data)
            reply = json.loads(buf)
        except (OSError, ValueError):
            raise TrainingError(self.read_error) from None
        if not isinstance(reply, dict) or "data" not in reply:
            error = reply.get("error") if isinstance(reply, dict) else None
            message = {"config": "请检查 COS 主机上的 boto3、凭据和存储桶配置",
                       "denied": "当前 COS 账号无法读取此目录或文件",
                       "large": "目录超过 5000 个文件，请选更小的子目录",
                       "missing": "文件已不存在，请刷新目录"}.get(error, "读取 COS 失败，请刷新后再试")
            raise TrainingError(message)
        return reply["data"]


@dataclass(frozen=True)
class Entry:
    name: str
    size: int | None
    modified: str

    @property
    def folder(self):
        return self.size is None

    @property
    def previewable(self):
        return not self.folder and reader.readable(self.name)


@dataclass
class Folder:
    prefix: str
    entries: list[Entry]
    pos: int = 0
    query: str = ""

    @property
    def visible(self):
        if not self.query:
            return self.entries
        term = self.query.casefold()
        return [entry for entry in self.entries if term in entry.name.casefold()]


class Outputs:
    def __init__(self):
        self.connection = None
        self.current = Folder(reader.ROOT, [])
        self.parents = []

    def close(self):
        if self.connection:
            self.connection.close()
            self.connection = None

    def request(self, action, key):
        if self.connection is None:
            self.connection = Connection()
        try:
            return self.connection.request(action, key)
        except TrainingError:
            self.close()
            raise

    def load(self, prefix):
        entries = []
        for name, size, stamp in self.request("list", prefix):
            if (not name or "/" in name.rstrip("/") or name.endswith("/") != (size is None)
                    or name.rstrip("/") in ("", ".", "..") or "\\" in name):
                continue
            entries.append(Entry(name, size, stamp))
        return Folder(prefix, entries)

    def refresh(self):
        old = self.current
        rows = old.visible
        name = rows[old.pos].name if rows else None
        new = self.load(old.prefix)
        new.query = old.query
        rows = new.visible
        new.pos = next((i for i, row in enumerate(rows) if row.name == name),
                       max(0, min(old.pos, len(rows) - 1)))
        self.current = new

    def enter(self, entry):
        folder = self.load(self.current.prefix + entry.name)
        # 用户选择目录后，跳过只有一个子目录的中间层。根目录始终完整显示。
        for _ in range(10):
            if len(folder.entries) != 1 or not folder.entries[0].folder:
                break
            folder = self.load(folder.prefix + folder.entries[0].name)
        self.parents.append(self.current)
        self.current = folder

    def back(self):
        if not self.parents:
            return False
        self.current = self.parents.pop()
        return True

    def details(self, entry, *, preview=False):
        key = self.current.prefix + entry.name if entry else self.current.prefix
        lines = [f"cos://{reader.BUCKET}/{key}"]
        if not entry or entry.folder:
            return lines
        size, stamp, body = entry.size, entry.modified, None
        if preview and entry.previewable:
            size, stamp, body = self.request("preview", key)
        lines += ["", f"大小  {file_size(size)}", f"修改时间（北京）  {stamp or '—'}"]
        if body is not None:
            if size:
                lines += ["", "末尾最多 40 行（限 64 KiB）", *body]
            else:
                lines += ["", "文件暂时为空，训练可能尚未归档。"]
        elif preview:
            lines += ["", "只显示文件信息，未读取文件内容。"]
        return lines


def text_outputs():
    """不能使用 curses 的终端也从配置的输出目录开始。"""
    browser = Outputs()
    try:
        browser.refresh()
        while True:
            folder = browser.current
            rows = folder.visible
            first = folder.pos // 20 * 20
            print("\n训练产出  " + printable(folder.prefix))
            for i, row in enumerate(rows[first:first+20], first + 1):
                print(f"  {i}  {file_size(row.size):>10}   {printable(row.name)}")
            key = input("序号打开  N/P 翻页  B 返回  R 刷新  Q 主菜单  ").strip().lower()
            if key == "q" or (key == "b" and not browser.back()):
                return
            if key == "r":
                browser.refresh()
            elif key in ("p", "n"):
                folder.pos = max(0, min(len(rows)-1, first + (20 if key == "n" else -20)))
            elif key.isdecimal() and 0 < int(key) <= len(rows):
                folder.pos = int(key)-1
                entry = rows[folder.pos]
                if entry.folder:
                    browser.enter(entry)
                else:
                    for line in browser.details(entry, preview=True):
                        print(printable(line))
                    input("按回车返回  ")
    finally:
        browser.close()
