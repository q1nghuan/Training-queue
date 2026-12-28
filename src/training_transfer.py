"""下载位置与 SSH 通道。本机可临时向中转机提供限定目录的接收程序。"""

import hashlib
import json
import os
import re
import secrets
import shlex
import socket
import socketserver
import subprocess
import tempfile
import threading
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from pathlib import Path

import training_cos_reader as reader
import training_outputs as outputs
import training_receiver as receiver
from training_api_client import TrainingError
from training_outputs import Connection, direct_cos

STATE = Path.home() / ".local/state/training-queue"
LOCATIONS = STATE / "destinations.json"
SSH = ["ssh", "-T", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=8",
       "-o", "ServerAliveInterval=20", "-o", "ServerAliveCountMax=3",
       "-o", "ForwardAgent=no", "-o", "NumberOfPasswordPrompts=1"]
BATCH = ["-o", "BatchMode=yes"]


@dataclass(frozen=True)
class Location:
    name: str
    host: str
    root: str

    def __post_init__(self):
        if not self.name.strip() or not self.name.isprintable():
            raise TrainingError("请填写下载位置名称")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}", self.host):
            raise TrainingError("请填 SSH 配置中的 Host 别名")
        if not self.root.startswith("/") or not receiver.relative(self.root[1:]):
            raise TrainingError("根目录须为绝对路径，不能含 .. 或末尾斜杠")


def locations():
    if not LOCATIONS.exists():
        return []
    try:
        return [Location(**row) for row in json.loads(LOCATIONS.read_text(encoding="utf-8"))]
    except (ValueError, TypeError, OSError):
        raise TrainingError(f"无法读取 {LOCATIONS}，请检查下载位置配置") from None


def save_locations(rows, previous):
    if len({row.name.casefold() for row in rows}) != len(rows):
        raise TrainingError("位置名称已存在，同一服务器可以设置多个不同名称")
    if locations() != previous:
        raise TrainingError("其他窗口已更改下载配置，请重新打开")
    LOCATIONS.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=LOCATIONS.parent, delete=False) as fp:
        fp.write(json.dumps([asdict(row) for row in rows], ensure_ascii=False, indent=2).encode())
    os.replace(fp.name, LOCATIONS)


class LoginRequired(TrainingError):
    pass


class Retry(TrainingError):
    pass


def receiver_command(roots):
    source = Path(receiver.__file__).read_text(encoding="utf-8")
    host = outputs.storage_host() if reader.BUCKET else ""
    return shlex.join(["python3", "-I", "-B", "-u", "-c", source, json.dumps(roots), host, reader.ROOT])


def link_path(host):
    return STATE / "links" / host


class Channels:
    """一个 SSH 别名共享一次认证，选择位置时检查可达性，退出时关闭主连接。"""

    def __init__(self):
        self.folder = None
        self.masters = {}
        self._connect_lock = threading.Lock()
        self._closed = False

    def close(self):
        with self._connect_lock:
            self._closed = True
            masters, self.masters = list(self.masters.items()), {}
            folder, self.folder = self.folder, None
        for host, path in masters:
            with suppress(OSError, subprocess.TimeoutExpired):
                subprocess.run([*SSH, *BATCH, "-S", path, "-O", "exit", host],
                               timeout=3, capture_output=True)
        if folder:
            folder.cleanup()

    def connect(self, host, *, interactive=False):
        # History checks and the download worker can request the same master at once.
        with self._connect_lock:
            if self._closed:
                raise TrainingError("下载连接已关闭")
            self._connect(host, interactive=interactive)

    def _connect(self, host, *, interactive=False):
        if direct_cos() and link_path(host).is_socket():
            return
        if host in self.masters and Path(self.masters[host]).is_socket():
            return
        if self.folder is None:
            self.folder = tempfile.TemporaryDirectory(prefix="qdl-", dir="/tmp")
        path = self.folder.name + "/" + hashlib.sha256(host.encode()).hexdigest()[:16]
        opts = ["-o", "BatchMode=no"] if interactive else BATCH
        with tempfile.TemporaryFile() as errors:
            result = subprocess.run([*SSH, *opts, "-M", "-S", path, "-o", "ControlPersist=no",
                                     "-o", "ClearAllForwardings=yes", "-fN", host],
                                    stdout=subprocess.DEVNULL, stderr=None if interactive else errors)
            errors.seek(0)
            denied = b"Permission denied" in errors.read()
        if result.returncode:
            if direct_cos():
                raise TrainingError(f"COS 主机无法连接 {host}。请在可访问两端的电脑上执行 ./queue --bridge {host} 并保持窗口打开")
            if not interactive and denied:
                raise LoginRequired("需要 SSH 登录")
            raise TrainingError(f"无法连接 {host}，请先在本机终端检查 ssh {host} 和主机指纹")
        self.masters[host] = path

    def command(self, host, roots):
        return [*SSH, *BATCH, "-S", self.masters[host], host, receiver_command(roots)]

    @contextmanager
    def channel(self, location):
        host = location.host
        if self._closed:
            raise TrainingError("下载连接已关闭")
        if direct_cos() and link_path(host).is_socket():
            with socket.socket(socket.AF_UNIX) as sock:
                sock.settimeout(10)
                try:
                    sock.connect(str(link_path(host)))
                except OSError:
                    raise TrainingError(f"下载连接不可用，请在桥接端重启 ./queue --bridge {host}") from None
                yield sock
            return
        self.connect(host)
        local, remote = socket.socketpair()
        with local, remote:
            with subprocess.Popen(self.command(host, [location.root]), stdin=remote, stdout=remote,
                                  stderr=subprocess.DEVNULL) as proc:
                remote.close()
                try:
                    yield local
                finally:
                    with suppress(OSError):
                        local.shutdown(socket.SHUT_RDWR)
                    if proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            proc.kill()

    def exchange(self, dest, files=(), *, cos=None, progress=None, stop=None, route=None, verify=False):
        """预检只查询目录与余量。确认后，逐文件签发 GET 地址，不写入日志或磁盘。"""
        check = cos is None and not verify
        operation = "verify" if verify else "check" if check else "start"
        with self.channel(dest) as sock:
            sock.settimeout(0.5)
            def send(obj):
                sock.settimeout(15)
                sock.sendall((json.dumps(obj) + "\n").encode())
                sock.settimeout(0.5)

            send(dict(root=dest.root, op=operation, files=files))
            buf = bytearray()
            idle = 0
            while stop is None or not stop.is_set():
                if b"\n" not in buf:
                    try:
                        data = sock.recv(65536)
                    except socket.timeout:
                        idle += 1
                        if idle >= (40 if check else 360):
                            raise Retry("等待目标机响应超时") from None
                        continue
                    if not data or len(buf) > 65536:
                        raise Retry("SSH 下载连接中断，请检查目标机的 Python 3 与 SSH 连接")
                    idle = 0
                    buf.extend(data)
                    continue
                line, _, buf = buf.partition(b"\n")
                kind, *values = json.loads(line)
                if kind == "space" and check:
                    return values
                if kind == "verified" and verify:
                    if (len(values) != 1 or not isinstance(values[0], list)
                            or len(values[0]) != len(files)
                            or any(type(value) is not bool for value in values[0])):
                        raise TrainingError("目标核验响应异常")
                    return values[0]
                if kind == "error":
                    raise TrainingError(values[0])
                if kind == "retry":
                    raise Retry(values[0])
                if kind == "ticket" and not check and not verify:
                    f = files[values[0]]
                    key, length, tag, crc, url = cos.request("ticket", f["key"])
                    if (key, length, tag) != (f["key"], f["size"], f["etag"]):
                        raise TrainingError("COS 文件已变化，请刷新清单后重新选择")
                    if not stop.is_set():
                        send([url, crc])
                if kind == "direct" and not check and not verify and route:
                    _, workers = values
                    route(f"COS 直连 · 最多 {workers} 路并行" if workers > 1 else "COS 直连")
                if kind == "relay" and not check and not verify:
                    i, offset = values
                    if route:
                        route("COS 流式中转")
                    reader = Connection()
                    try:
                        reader.forward(sock, files[i], offset, stop, lambda n: progress(i, n))
                    finally:
                        reader.close()
                if kind == "progress" and not check and not verify:
                    progress(*values)
                if kind == "done" and not check and not verify:
                    return True
            return False


# 中转机只接收临时的 Unix 域套接字。访问范围在本机上由固定的接收程序限制。
REGISTER = """
import fcntl, os, pathlib, stat, sys
sock, host = sys.argv[1:]
p = pathlib.Path.home()/'.local/state/training-queue/links'
p.mkdir(mode=0o700, parents=True, exist_ok=True)
slot = p/host
lock = open(p/(host+'.lock'), 'a')
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    st = os.stat(sock, follow_symlinks=False)
    if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid():
        raise SystemExit(1)
    if slot.is_symlink():
        slot.unlink()
    slot.symlink_to(sock)
    print('已连接中转机。保持窗口打开，Ctrl+C 断开。',flush=True)
    sys.stdin.buffer.read(1)
finally:
    if slot.is_symlink() and str(slot.readlink()) == sock:
        slot.unlink()
    pathlib.Path(sock).unlink(missing_ok=True)
"""


def bridge(host):
    if direct_cos():
        raise TrainingError("请在能连接目标机的电脑上配置 cos.ssh_host 后运行 --bridge")
    roots = sorted({row.root for row in locations() if row.host == host})
    if not roots:
        raise TrainingError("请先在本机的 D → S 下载配置里添加此 SSH 别名和目录")
    channels = Channels()
    try:
        print("本次允许中转机向以下位置下载，关闭窗口将断开连接", flush=True)
        for root in roots:
            print(" ", host, root, flush=True)
        outputs.storage_host()
        channels.connect(host, interactive=True)
        command = channels.command(host, roots)

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                subprocess.run(command, stdin=self.request, stdout=self.request, stderr=subprocess.DEVNULL)

        path = channels.folder.name + "/receiver"
        remote = "/tmp/qdl-" + secrets.token_hex(16) + ".sock"
        with socketserver.ThreadingUnixStreamServer(path, Handler) as server:
            server.daemon_threads = True
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                proc = subprocess.run([*SSH, *BATCH, "-o", "ExitOnForwardFailure=yes",
                                       "-R", remote + ":" + path, outputs.SSH_HOST,
                                       shlex.join(["python3", "-I", "-B", "-c", REGISTER, remote, host])])
                if proc.returncode:
                    raise TrainingError("下载连接结束，请检查 COS 主机连接和已有同名通道")
            except KeyboardInterrupt:
                print("已断开下载连接")
            finally:
                server.shutdown()
    finally:
        channels.close()
