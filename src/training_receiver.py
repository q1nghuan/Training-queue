"""目标机的一次性接收程序。只用标准库，通过 SSH 标准输入接收清单和临时地址。"""

import ctypes
import errno
import fcntl
import hashlib
import http.client
import json
import os
import queue
import re
import select
import stat
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import PurePosixPath

HOST = ""  # Pinned by the sending process, independent of the signed URL.
BLOCK = 2**20
PART_BYTES = 8 * BLOCK
PARALLEL = 8
# Extra queued ranges allow fast connections to continue while the next write waits
# for a slower part. No other thread can move the durable resume offset.
WINDOW = 2 * PARALLEL
REFRESH_AFTER = 12 * 60  # The COS reader issues 15-minute tickets.
NETWORK = (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException)
STAMP = "user.training_cos"
RESERVE = 1024**3


class Refuse(Exception):
    pass


def require(condition, message):
    if not condition:
        raise Refuse(message)


def relative(path):
    return (isinstance(path, str) and path.isprintable() and "\\" not in path
            and all(p not in ("", ".", "..") and not p.startswith(".qdl-")
                    and len(p.encode()) <= 255 for p in path.split("/")))


def validate(files, prefix="training-outputs/"):
    require(isinstance(files, list) and 0 < len(files) <= 5000, "文件数量应在 1 到 5000 之间")
    names = set()
    for f in files:
        path, key = f["path"], f["key"]
        require(relative(path) and relative(key) and key.startswith(prefix)
                and path.split("/")[-1] == key.split("/")[-1], "文件路径不安全")
        require(type(f["size"]) is int and f["size"] >= 0
                and re.fullmatch(r'"?[A-Za-z0-9_-]+"?', f["etag"]), "文件信息异常")
        require(path not in names, "有多个文件指向同一目标，请分开下载")
        names.add(path)
    require(not any(str(p) in names for name in names for p in PurePosixPath(name).parents),
            "文件与目录重名")


def emit(kind, *data):
    print(json.dumps([kind, *data]), flush=True)


@contextmanager
def directory(path, *, create=False):
    """逐层打开目录，拒绝在检查与写入之间被替换成软链接的路径。"""
    require(path.startswith("/") and relative(path[1:]), "请选择有效的绝对目录")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in path[1:].split("/"):
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    break
                os.mkdir(part, mode=0o750, dir_fd=fd)
                child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        else:
            yield fd, True
            return
        yield fd, False
    finally:
        os.close(fd)


def identity(f):
    raw = [f[x] for x in ("path", "key", "size", "etag")]
    return hashlib.sha256(json.dumps(raw).encode()).hexdigest()


def stamp(f, st):
    return f"{identity(f)}:{st.st_mtime_ns}".encode()


def partial(f):
    return ".qdl-" + identity(f) + ".part"


def inspect_file(fd, f):
    name = f["path"].split("/")[-1]
    try:
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        try:
            part = os.stat(partial(f), dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return 0, False
        require(stat.S_ISREG(part.st_mode) and part.st_nlink == 1 and part.st_size <= f["size"],
                "临时文件不安全或大小不符")
        return part.st_size, False
    if stat.S_ISREG(st.st_mode) and st.st_size == f["size"] and hasattr(os, "getxattr"):
        file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
        try:
            if os.getxattr(file, STAMP) == stamp(f, st):
                return st.st_size, True
        except OSError:
            pass
        finally:
            os.close(file)
    raise Refuse("同名文件已存在，未覆盖。请修改子目录")


def preflight(root, files):
    devices = {}
    saved = []
    for f in files or [None]:
        parent = root if not f else str(PurePosixPath(root, f["path"]).parent)
        with directory(parent) as (fd, exists):
            require(os.access(".", os.W_OK | os.X_OK, dir_fd=fd), "目标目录或上级目录不可写")
            device = os.fstat(fd).st_dev
            if device not in devices:
                statfs = os.fstatvfs(fd)
                devices[device] = [statfs.f_bavail * statfs.f_frsize, 0]
            if f:
                done, skip = inspect_file(fd, f) if exists else (0, False)
                devices[device][1] += f["size"] - done
                saved.append((done, skip))
    free = sum(d[0] for d in devices.values())
    needed = sum(d[1] for d in devices.values())
    fits = all(not n or n + RESERVE <= available for available, n in devices.values())
    return saved, (free, needed, fits)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise Refuse("COS 发生重定向，已停止传输")


class Connections:
    """Reuse verified COS TLS connections inside a single file transfer only."""

    def __init__(self):
        self.idle = []
        self.lock = threading.Lock()
        self.closed = False
        self.proxy = bool(urllib.request.getproxies().get("https"))

    @contextmanager
    def open(self, request):
        with self.lock:
            if self.closed:
                raise ConnectionError
            conn = self.idle.pop() if self.idle else None
        if conn is None:
            conn = http.client.HTTPSConnection(HOST, timeout=8)
        try:
            conn.request("GET", request.selector, headers=dict(request.header_items()))
            with conn.getresponse() as response:
                if response.status in (401, 403, 408, 429, 500, 502, 503, 504):
                    raise ConnectionError
                yield response
                if not response.will_close and response.length == 0:
                    with self.lock:
                        if not self.closed:
                            self.idle.append(conn)
                            conn = None
        except OSError:
            raise ConnectionError from None
        finally:
            if conn is not None:
                conn.close()

    def close(self):
        with self.lock:
            self.closed = True
            for conn in self.idle:
                conn.close()
            self.idle.clear()


def get_range(url, f, offset, end=None, connections=None):
    parsed = urllib.parse.urlsplit(url)
    require(HOST and parsed.scheme == "https" and parsed.netloc == HOST and not parsed.fragment
            and urllib.parse.unquote(parsed.path) == "/" + f["key"]
            and "X-Amz-Signature=" in parsed.query, "临时地址不匹配")
    end = f["size"] if end is None else end
    require(0 <= offset < end <= f["size"], "COS 分片范围错误")
    request = urllib.request.Request(url, headers={
        "Range": f"bytes={offset}-{end-1}", "If-Match": f["etag"],
        "Accept-Encoding": "identity"})
    if connections is not None and not connections.proxy:
        return connections.open(request)
    try:
        return urllib.request.build_opener(NoRedirect()).open(request, timeout=15)
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code in (412, 416):
            raise Refuse("COS 对象已变化，请刷新文件清单") from None
        raise


def check_range(response, f, start, end):
    require(response.status == 206 and
            response.headers.get("Content-Range") == f'bytes {start}-{end-1}/{f["size"]}'
            and response.headers.get("ETag") == f["etag"]
            and response.headers.get("Content-Length") == str(end-start),
            "COS 对象已变化或不支持分段下载")


def fetch_part(url, f, start, end, blocks, cancel, connections):
    """Each worker owns one bounded range. Only the caller touches the partial file."""
    pos = start
    for attempt in range(3):
        if cancel.is_set():
            return
        try:
            with get_range(url, f, pos, end, connections) as response:
                check_range(response, f, pos, end)
                then, initial = time.monotonic(), pos
                while pos < end and not cancel.is_set():
                    data = response.read(min(BLOCK, 256 * 1024, end-pos))
                    if not data:
                        raise ConnectionError
                    require(len(data) <= end-pos, "COS 分片长度异常")
                    blocks.put(data)
                    pos += len(data)
                    # A trickle of packets never hits a socket timeout, yet can block
                    # every subsequent write. Switch once using the exact next byte.
                    elapsed = time.monotonic() - then
                    if (attempt == 0 and elapsed >= 4 and pos < end
                            and pos - initial < elapsed * 512 * 1024):
                        raise TimeoutError
            return
        except NETWORK:
            if attempt == 2:
                raise
            # Retry only the missing tail. Never enqueue a byte twice.
            if cancel.wait(0.25 * (attempt+1)):
                return


def parallel_blocks(f, offset, ticket):
    """Read ahead at most WINDOW × PART_BYTES. Yield only a contiguous byte prefix."""
    pending = deque()
    cancel = threading.Event()
    connections = Connections()
    pool = ThreadPoolExecutor(max_workers=PARALLEL)
    try:
        while offset < f["size"] or pending:
            while offset < f["size"] and len(pending) < WINDOW:
                end = min(offset + PART_BYTES, f["size"])
                blocks = queue.SimpleQueue()
                future = pool.submit(fetch_part, ticket(), f, offset, end, blocks, cancel, connections)
                pending.append((blocks, future, end-offset))
                offset = end
            blocks, future, remaining = pending[0]
            while remaining:
                alive()
                try:
                    data = blocks.get(timeout=0.4)
                except queue.Empty:
                    if future.done():
                        future.result()
                    yield None  # heartbeat, including during connect and backoff
                    continue
                remaining -= len(data)
                yield data
            future.result()
            pending.popleft()
    finally:
        cancel.set()
        connections.close()
        pool.shutdown(wait=False, cancel_futures=True)


def verifier(crc, f):
    if crc is not None:
        try:
            update = ctypes.CDLL("liblzma.so.5").lzma_crc64
            update.argtypes = ctypes.c_char_p, ctypes.c_size_t, ctypes.c_uint64
            update.restype = ctypes.c_uint64
        except (AttributeError, OSError):
            raise Refuse("目标机缺少 liblzma.so.5，无法核对 CRC64") from None
        state = 0

        def verify(data):
            nonlocal state
            if data is None:
                return state == int(crc)
            state = update(data, len(data), state)
        return verify
    etag = f["etag"].strip('"').lower()
    require(re.fullmatch("[0-9a-f]{32}", etag), "COS 缺少可校验的 CRC64 或单段 MD5")
    digest = hashlib.md5()
    return lambda data: digest.hexdigest() == etag if data is None else digest.update(data)


def alive():
    # 上游只有收到 ticket 后才会发送一行。传输时 EOF 表示暂停或窗口已关闭。
    if select.select([sys.stdin], [], [], 0)[0]:
        raise EOFError


def receive(stream, f, i, offset):
    emit("ticket", i)
    url, crc = json.loads(input())
    issued = time.monotonic()

    def ticket():
        nonlocal url, issued
        if time.monotonic() - issued >= REFRESH_AFTER:
            emit("ticket", i)
            url, new_crc = json.loads(input())
            require(new_crc == crc, "COS 校验值已变化，已停止传输")
            issued = time.monotonic()
        return url

    verify = verifier(crc, f)
    # 续传前把已写入的部分计入同一份校验值。
    stream.seek(0)
    last = 0
    while data := stream.read(BLOCK):
        alive()
        verify(data)
        if time.monotonic() - last > 5:
            emit("progress", i, offset)
            last = time.monotonic()
    size = f["size"]

    tick = 0

    def commit(data, direct=True):
        nonlocal offset, tick
        if data:
            verify(data)
            stream.write(data)
            offset += len(data)
        if direct and time.monotonic() - tick >= 0.35:
            emit("progress", i, offset)
            tick = time.monotonic()

    def pump(body, direct):
        while offset < size:
            if direct:
                alive()
            data = body.read(min(BLOCK, size - offset))
            if not data:
                raise ConnectionError
            commit(data, direct)

    if offset < size:
        workers = min(PARALLEL, (size-offset+PART_BYTES-1) // PART_BYTES)
        emit("direct", i, workers)
        body = None
        try:
            if workers > 1:
                with closing(parallel_blocks(f, offset, ticket)) as blocks:
                    for data in blocks:
                        commit(data)
            else:
                body = get_range(ticket(), f, offset)
        except NETWORK:
            # Only the contiguous, checksummed prefix is committed. Discard read-ahead
            # and ask the configured relay for the remaining range.
            alive()
            emit("relay", i, offset)
            pump(sys.stdin.buffer, False)
        if body is not None:
            with body:
                check_range(body, f, offset, size)
                pump(body, True)
    alive()
    require(offset == size, "传输长度不符，已保留临时文件")
    if not verify(None):
        raise Refuse("校验失败，已保留临时文件，请检查后再重试")
    stream.flush()
    os.fsync(stream.fileno())
    require(os.fstat(stream.fileno()).st_size == size, "目标文件长度不符")


def write_file(fd, f, i):
    name = f["path"].split("/")[-1]
    part = partial(f)
    flags = os.O_NOFOLLOW | os.O_RDWR | os.O_CREAT | os.O_NONBLOCK
    with os.fdopen(os.open(part, flags, 0o600, dir_fd=fd), "r+b") as out:
        try:
            fcntl.flock(out, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refuse("其他窗口正在下载该文件") from None
        st = os.fstat(out.fileno())
        require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_size <= f["size"],
                "临时文件异常")
        receive(out, f, i, st.st_size)
        st = os.fstat(out.fileno())
        if hasattr(os, "setxattr"):
            try:
                os.setxattr(out.fileno(), STAMP, stamp(f, st))
            except OSError:
                pass  # 无扩展属性的文件系统仍能写入。下次遇到同名文件时拒绝覆盖。
        require(os.path.samestat(st, os.stat(part, dir_fd=fd, follow_symlinks=False)),
                "临时文件发生变化")
        os.link(part, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        os.unlink(part, dir_fd=fd)
        os.fsync(fd)


def serve(roots, prefix="training-outputs/"):
    request = json.loads(input())
    root, files = request["root"], request["files"]
    require(root in roots, "请在本机下载配置中授权同一 SSH 别名和根目录")
    if files or request["op"] != "check":
        validate(files, prefix)
    saved, summary = preflight(root, files)
    if request["op"] == "verify":
        emit("verified", [complete for _, complete in saved])
        return
    emit("space", *summary)
    if request["op"] == "check":
        return
    require(request["op"] == "start" and summary[2], "空间不足，下载后需保留 1 GiB")
    for i, f in enumerate(files):
        if not saved[i][1]:
            with directory(str(PurePosixPath(root, f["path"]).parent), create=True) as (fd, _):
                write_file(fd, f, i)
        emit("progress", i, f["size"])
    emit("done")


def io_error(exc):
    if exc.errno == errno.EIO:
        return "目标服务器发生磁盘 I/O 错误（EIO），请检查存储和临时文件"
    return "无法写入目标，请检查目录权限、软链接、可用空间及同名文件"


if __name__ == "__main__":
    try:
        HOST = sys.argv[2]
        serve(json.loads(sys.argv[1]), sys.argv[3])
    except Refuse as exc:
        emit("error", str(exc))
    except (EOFError, BrokenPipeError):
        pass
    except NETWORK:
        emit("retry", "目标机读取 COS 失败，检查网络或临时地址有效期")
    except OSError as exc:
        emit("error", io_error(exc))
    except Exception:
        emit("error", "传输响应异常，已保留可续传的临时文件")
