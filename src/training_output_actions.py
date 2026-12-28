"""本机产出上传和删除：通过独立进程执行。"""

import hashlib
import json
import os
import select
import stat
import subprocess
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path

import training_cos_mutator as mutator
import training_cos_reader as reader
from training_api_client import TrainingError
from training_outputs import worker_args


MESSAGES = {
    "config": "请检查 COS 主机上的 boto3、凭据和存储桶配置",
    "denied": "COS 拒绝本次操作，当前凭据可能没有对应权限",
    "selection": "文件或路径无效，请刷新后重新选择",
    "root": "不能操作产出根目录",
    "empty": "所选目录没有可删除的对象",
    "large": "单次最多操作 5000 个对象，请选择更小的目录",
    "too_big": "单个文件过大，请分割后再上传",
    "changed": "COS 对象已变化，操作已停止；请刷新后重新核对",
    "source": "本地文件发生变化，已停止上传",
    "cancelled": "已取消，已完成的对象不会回滚",
    "uncertain": "上传已进入提交或校验阶段，结果未确认；请刷新核对，勿直接重试",
    "uncertain_delete": "删除请求已发出，结果未确认；请刷新核对，勿直接重试",
    "operation": "COS 操作失败，请检查连接和权限",
}


def signature(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def sources(paths, prefix):
    """文件夹保留自身名称，拒绝软链接和特殊文件，不跟随目录软链接。"""
    reader.check_key(prefix)
    if not prefix.endswith("/"):
        raise TrainingError("请选择 COS 目录")
    files, keys = [], set()

    def add(path, relative):
        try:
            st = path.lstat()
        except OSError:
            raise TrainingError("无法读取本地文件，请检查路径和权限") from None
        if not stat.S_ISREG(st.st_mode):
            raise TrainingError("不支持软链接或特殊文件，请重新选择")
        key = prefix + relative
        try:
            reader.check_key(key)
        except ValueError:
            raise TrainingError("文件名含不支持的字符，请重命名后重试") from None
        if key.endswith("/") or key in keys:
            raise TrainingError("多个本地文件将上传到同一位置，请分开选择")
        keys.add(key)
        files.append({"path": str(path), "key": key, "size": st.st_size, "sig": signature(st)})
        if len(files) > mutator.LIMIT:
            raise TrainingError(MESSAGES["large"])

    for raw in paths:
        path = Path(raw).expanduser().absolute()
        try:
            st = path.lstat()
        except OSError:
            raise TrainingError("找不到本地文件或文件夹，请检查路径") from None
        if stat.S_ISREG(st.st_mode):
            add(path, path.name)
        elif stat.S_ISDIR(st.st_mode):
            def onerror(_):
                raise TrainingError("无法读取文件夹，请检查权限")
            for current, dirs, names in os.walk(path, followlinks=False, onerror=onerror):
                dirs.sort()
                names.sort()
                for directory in dirs:
                    if (Path(current) / directory).is_symlink():
                        raise TrainingError("文件夹内含软链接，请移除后重试")
                for name in names:
                    child = Path(current) / name
                    add(child, (Path(path.name) / child.relative_to(path)).as_posix())
        else:
            raise TrainingError("不支持软链接或特殊文件，请重新选择")
    if not files:
        raise TrainingError("没有找到可上传的文件；空文件夹无法单独上传")
    return files


def choose_finder(folder=False):
    """唤起 macOS 文件选择器；其它终端可以使用路径输入。"""
    if sys.platform != "darwin":
        raise TrainingError("此系统不支持 Finder 选择，请使用输入路径")
    script = ("set picked to choose folder with prompt \"选择要上传的文件夹\"\n"
              "return POSIX path of picked" if folder else
              "set picked to choose file with prompt \"选择要上传的文件\" "
              "with multiple selections allowed\n"
              "set paths to {}\nrepeat with p in picked\n"
              "set end of paths to POSIX path of p\nend repeat\n"
              "set AppleScript's text item delimiters to linefeed\nreturn paths as text")
    try:
        result = subprocess.run(["osascript", "-e", script], capture_output=True,
                                text=True, check=False)
    except OSError:
        raise TrainingError("无法打开 Finder，请使用输入路径") from None
    if result.returncode:
        if "-128" in result.stderr:
            return []
        raise TrainingError("无法打开 Finder，请使用输入路径")
    return [line for line in result.stdout.splitlines() if line]


class Connection:
    def __init__(self, stop):
        args, cwd = worker_args(mutator)
        try:
            self.proc = subprocess.Popen(args, cwd=cwd, stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        except OSError:
            raise TrainingError("无法启动 COS 进程，请检查本机环境或 SSH 配置") from None
        self.stop, self.buffer = stop, bytearray()

    def close(self):
        with suppress(OSError):
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc.stdout.close()

    def send(self, data):
        self.write_block((json.dumps(data, ensure_ascii=True) + "\n").encode(), lambda _: None,
                         cancellable=False)

    def read(self, *, cancellable=True):
        deadline = time.monotonic() + 3600
        while b"\n" not in self.buffer:
            if cancellable and self.stop.is_set():
                raise TrainingError(MESSAGES["cancelled"])
            if time.monotonic() > deadline:
                raise TrainingError("等待 COS 响应超时，请刷新目录后核对")
            ready, _, _ = select.select([self.proc.stdout], [], [], 0.4)
            if not ready:
                continue
            data = os.read(self.proc.stdout.fileno(), 65536)
            if not data:
                raise TrainingError(MESSAGES["operation"])
            self.buffer.extend(data)
            if len(self.buffer) > 8 * 1024 * 1024:
                raise TrainingError("COS 返回结果过大，请选择更小的目录")
        line, _, rest = self.buffer.partition(b"\n")
        self.buffer = bytearray(rest)
        try:
            response = json.loads(line)
        except (ValueError, UnicodeError):
            raise TrainingError(MESSAGES["operation"]) from None
        if not isinstance(response, dict):
            raise TrainingError(MESSAGES["operation"])
        if "error" in response:
            raise TrainingError(MESSAGES.get(response["error"], MESSAGES["operation"]))
        return response

    def write_block(self, data, sent, *, cancellable=True):
        fd = self.proc.stdin.fileno()
        os.set_blocking(fd, False)
        view = memoryview(data)
        while view:
            if cancellable and self.stop.is_set():
                raise TrainingError(MESSAGES["cancelled"])
            readable, writable, _ = select.select([self.proc.stdout], [fd], [], 0.4)
            if readable:
                # 远端在上传分片时可能提前失败，不能一直阻塞在写入管道上。
                self.read(cancellable=True)
                raise TrainingError(MESSAGES["operation"])
            if writable:
                try:
                    count = os.write(fd, view)
                except BlockingIOError:
                    continue
                except (OSError, BrokenPipeError):
                    raise TrainingError(MESSAGES["operation"]) from None
                view = view[count:]
                sent(count)
        os.set_blocking(fd, True)


class Operation:
    """工作线程不访问 curses，主线程可取消未提交部分并显示进度。"""

    def __init__(self, action, **kwargs):
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.state = {"phase": "连接中", "completed": 0, "bytes": 0, "size": 0, "current": "",
                      "error": "", "result": None}
        self.thread = threading.Thread(target=self._run, args=(action, kwargs), daemon=True)
        self.thread.start()

    def update(self, **fields):
        with self.lock:
            self.state.update(fields)

    def status(self):
        with self.lock:
            return dict(self.state)

    def cancel(self):
        self.stop.set()

    def _run(self, action, kwargs):
        conn = None
        try:
            if action in ("upload-plan", "delete-plan"):
                conn = Connection(self.stop)
                conn.send({"op": action, "keys": kwargs["keys"]})
                self.update(phase="正在核对 COS 对象")
                result = conn.read()["data"]
                self.update(result=result, phase="完成")
            elif action == "upload":
                self._upload(kwargs["files"], kwargs["items"])
            elif action == "delete":
                conn = Connection(self.stop)
                self._delete(conn, kwargs["items"])
        except Exception as exc:  # 工作线程只展示明确允许的提示，不输出异常中的敏感信息。
            error = str(exc) if isinstance(exc, TrainingError) else MESSAGES["operation"]
            self.update(error=error, phase="已停止")
        finally:
            if conn:
                conn.close()

    def _upload(self, files, items):
        # 每个文件独立提交：前一个完成后重新启动远端进程。
        by_key = {item["key"]: item["expected"] for item in items}
        for index, item in enumerate(files):
            if self.stop.is_set():
                raise TrainingError(MESSAGES["cancelled"])
            self.update(current=item["key"], phase="正在上传", bytes=0, size=item["size"])
            connection = Connection(self.stop)
            committed = False
            try:
                flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(item["path"], flags)
                with os.fdopen(fd, "rb") as source:
                    if signature(os.fstat(source.fileno())) != item["sig"]:
                        raise TrainingError(MESSAGES["source"])
                    connection.send({"op": "upload", "key": item["key"], "size": item["size"],
                                     "expected": by_key[item["key"]]})
                    if not connection.read().get("ready"):
                        raise TrainingError(MESSAGES["operation"])
                    digest = hashlib.sha256()
                    transferred = 0

                    def advance(n):
                        nonlocal transferred
                        transferred += n
                        self.update(bytes=transferred)

                    while transferred < item["size"]:
                        block = source.read(min(1024 * 1024, item["size"] - transferred))
                        if not block:
                            raise TrainingError(MESSAGES["source"])
                        digest.update(block)
                        connection.write_block(block, advance)
                    if (signature(os.fstat(source.fileno())) != item["sig"]
                            or signature(os.lstat(item["path"])) != item["sig"]):
                        raise TrainingError(MESSAGES["source"])
                    if self.stop.is_set():
                        raise TrainingError(MESSAGES["cancelled"])
                    self.update(phase="正在提交，等待校验")
                    committed = True
                    connection.send({"commit": True, "sha256": digest.hexdigest()})
                    while True:
                        response = connection.read(cancellable=False)
                        if response.get("phase") == "verifying":
                            self.update(phase="正在校验")
                        if response.get("done"):
                            break
                self.update(completed=index + 1)
            except TrainingError as exc:
                if committed and str(exc) in (MESSAGES["operation"], "等待 COS 响应超时，请刷新目录后核对"):
                    raise TrainingError(MESSAGES["uncertain"]) from None
                raise
            finally:
                connection.close()
        self.update(result=True, phase="完成")

    def _delete(self, conn, items):
        conn.send({"op": "delete", "items": items})
        self.update(phase="正在复核对象")
        if not conn.read().get("ready"):
            raise TrainingError(MESSAGES["operation"])
        for index, item in enumerate(items):
            if self.stop.is_set():
                conn.send({"next": False})
                conn.read(cancellable=False)
                raise TrainingError(MESSAGES["cancelled"])
            self.update(phase="正在删除", current=item["key"])
            conn.send({"next": True})
            try:
                reply = conn.read(cancellable=False)
                if reply.get("phase") != "committing":
                    raise TrainingError(MESSAGES["operation"])
                reply = conn.read(cancellable=False)
                if reply.get("deleted") != index + 1:
                    raise TrainingError(MESSAGES["operation"])
            except TrainingError as exc:
                if str(exc) in (MESSAGES["operation"], "等待 COS 响应超时，请刷新目录后核对"):
                    raise TrainingError(MESSAGES["uncertain_delete"]) from None
                raise
            self.update(completed=index + 1)
        if not conn.read(cancellable=False).get("done"):
            raise TrainingError(MESSAGES["uncertain_delete"])
        self.update(result=True, phase="完成")
