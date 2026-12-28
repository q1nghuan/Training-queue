"""COS 写操作助手：在独立进程中运行，永不输出凭据或服务端异常正文。"""

import base64
import ctypes
import ctypes.util
import hashlib
import json
import logging
import math
import sys
import time

import training_cos_reader as reader

BUCKET, ROOT = reader.BUCKET, reader.ROOT
LIMIT = 5000
MIB = 1024 * 1024


class Problem(Exception):
    pass


def connect():
    try:
        return reader.connect(writing=True)
    except Exception:
        raise Problem("config") from None


def valid_key(key):
    reader.check_key(key)
    if key == ROOT:
        raise Problem("root")


def safe_read(method, **kwargs):
    """只重试幂等读取，不重试上传提交或删除请求。"""
    for attempt in range(3):
        try:
            return method(**kwargs)
        except Exception as exc:
            response = getattr(exc, "response", None) or {}
            status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            retryable = (status in {429, 500, 502, 503, 504} or type(exc).__name__ in {
                "ConnectTimeoutError", "ReadTimeoutError", "EndpointConnectionError",
                "ConnectionClosedError", "SSLError", "TimeoutError"})
            if not retryable or attempt == 2:
                raise
            time.sleep(0.25 * (2 ** attempt))


def snapshot(client, key):
    valid_key(key)
    try:
        obj = safe_read(client.head_object, Bucket=BUCKET, Key=key)
    except Exception as exc:
        response = getattr(exc, "response", None) or {}
        status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if status == 404:
            return None
        raise
    return {"size": obj["ContentLength"], "etag": obj["ETag"],
            "version": obj.get("VersionId")}


def versioning(client):
    try:
        return safe_read(client.get_bucket_versioning, Bucket=BUCKET).get("Status", "Disabled")
    except Exception:
        return "Unknown"


def upload_plan(client, keys):
    if not isinstance(keys, list) or not keys or len(keys) > LIMIT or len(set(keys)) != len(keys):
        raise Problem("selection")
    if any(key.endswith("/") for key in keys):
        raise Problem("selection")
    return {"items": [{"key": key, "expected": snapshot(client, key)} for key in keys],
            "versioning": versioning(client)}


def delete_plan(client, keys):
    if not isinstance(keys, list) or not keys or len(keys) > LIMIT:
        raise Problem("selection")
    found = set()
    for key in keys:
        valid_key(key)
        if key.endswith("/"):
            marker = ""
            while True:
                page = safe_read(client.list_objects, Bucket=BUCKET, Prefix=key, Marker=marker, MaxKeys=1000)
                rows = page.get("Contents", [])
                for obj in rows:
                    candidate = obj["Key"]
                    valid_key(candidate)
                    if not candidate.startswith(key):
                        raise Problem("selection")
                    found.add(candidate)  # 包括目录占位对象和 COMPLETE。
                if len(found) > LIMIT:
                    raise Problem("large")
                if str(page.get("IsTruncated")).lower() != "true":
                    break
                next_marker = page.get("NextMarker") or (rows[-1]["Key"] if rows else "")
                if next_marker <= marker:
                    raise Problem("selection")
                marker = next_marker
        else:
            found.add(key)
    if not found:
        raise Problem("empty")
    if len(found) > LIMIT:
        raise Problem("large")
    items = [{"key": key, "expected": snapshot(client, key)} for key in sorted(found)]
    if any(item["expected"] is None for item in items):
        raise Problem("changed")
    return {"items": items, "versioning": versioning(client)}


def send(data):
    sys.stdout.write(json.dumps(data, ensure_ascii=True, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def read_json():
    raw = sys.stdin.buffer.readline(4 * MIB)
    if not raw or not raw.endswith(b"\n"):
        raise Problem("cancelled")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise Problem("selection")
    return data


def read_bytes(size):
    chunks = []
    while size:
        block = sys.stdin.buffer.read(min(size, MIB))
        if not block:
            raise Problem("cancelled")
        chunks.append(block)
        size -= len(block)
    return b"".join(chunks)


def crc_function():
    lib = ctypes.CDLL(ctypes.util.find_library("lzma") or "liblzma.so.5")
    update = lib.lzma_crc64
    update.argtypes = (ctypes.c_char_p, ctypes.c_size_t, ctypes.c_uint64)
    update.restype = ctypes.c_uint64
    return update


def verify(client, key, size, crc, digest, completed):
    obj = safe_read(client.head_object, Bucket=BUCKET, Key=key)
    if obj["ContentLength"] != size:
        raise Problem("verify")
    version = completed.get("VersionId")
    if version and obj.get("VersionId") != version:
        raise Problem("verify")
    headers = obj.get("ResponseMetadata", {}).get("HTTPHeaders", {})
    remote_crc = headers.get("x-cos-hash-crc64ecma") or headers.get("x-amz-hash-crc64ecma")
    if remote_crc is not None:
        if int(remote_crc) != crc:
            raise Problem("verify")
        return
    # 有些兼容接口不返回 CRC：重新读取并核对 SHA-256，不把 ETag 当作分片 MD5。
    body = safe_read(client.get_object, Bucket=BUCKET, Key=key, IfMatch=obj["ETag"])["Body"]
    check = hashlib.sha256()
    try:
        while block := body.read(MIB):
            check.update(block)
    finally:
        body.close()
    if check.hexdigest() != digest:
        raise Problem("verify")


def upload(client, request):
    key, size, expected = request["key"], request["size"], request["expected"]
    valid_key(key)
    if key.endswith("/") or type(size) is not int or size < 0:
        raise Problem("selection")
    part_size = max(8 * MIB, math.ceil(size / (9999 * MIB)) * MIB)
    if part_size > 64 * MIB:
        raise Problem("too_big")
    if snapshot(client, key) != expected:
        raise Problem("changed")
    crc_update = crc_function()
    upload_id = None
    commit = False
    try:
        if size:
            upload_id = client.create_multipart_upload(Bucket=BUCKET, Key=key)["UploadId"]
        send({"ready": True})
        remaining, part_number, parts, digest, crc = size, 1, [], hashlib.sha256(), 0
        while remaining:
            block = read_bytes(min(remaining, part_size))
            digest.update(block)
            crc = crc_update(block, len(block), crc)
            md5 = base64.b64encode(hashlib.md5(block).digest()).decode("ascii")
            response = client.upload_part(Bucket=BUCKET, Key=key, UploadId=upload_id,
                                          PartNumber=part_number, Body=block, ContentMD5=md5)
            parts.append({"PartNumber": part_number, "ETag": response["ETag"]})
            remaining -= len(block)
            part_number += 1
        trailer = read_json()
        if not trailer.get("commit"):
            raise Problem("cancelled")
        if trailer.get("sha256") != digest.hexdigest():
            raise Problem("source")
        if snapshot(client, key) != expected:
            raise Problem("changed")
        send({"phase": "committing"})
        commit = True
        if size:
            completed = client.complete_multipart_upload(Bucket=BUCKET, Key=key, UploadId=upload_id,
                                                          MultipartUpload={"Parts": parts})
        else:
            completed = client.put_object(Bucket=BUCKET, Key=key, Body=b"")
        send({"phase": "verifying"})
        verify(client, key, size, crc, digest.hexdigest(), completed)
        send({"done": True})
    except Exception:
        if commit:
            raise Problem("uncertain") from None
        if upload_id:
            try:
                client.abort_multipart_upload(Bucket=BUCKET, Key=key, UploadId=upload_id)
            except Exception:
                pass  # 残留分片可能需要 COS 生命周期清理。
        raise


def delete(client, request):
    items = request["items"]
    if not isinstance(items, list) or not items or len(items) > LIMIT:
        raise Problem("selection")
    keys = [item["key"] for item in items]
    if len(set(keys)) != len(keys):
        raise Problem("selection")
    for item in items:
        if item["expected"] is None or snapshot(client, item["key"]) != item["expected"]:
            raise Problem("changed")
    send({"ready": True})
    for n, item in enumerate(items, 1):
        if not read_json().get("next"):
            send({"cancelled": True, "count": n - 1})
            return
        if snapshot(client, item["key"]) != item["expected"]:
            raise Problem("changed")
        send({"phase": "committing", "key": item["key"]})
        try:
            # 不传 VersionId：版本控制开启时创建删除标记，不永久删除历史版本。
            client.delete_object(Bucket=BUCKET, Key=item["key"])
        except Exception:
            raise Problem("uncertain_delete") from None
        send({"deleted": n})
    send({"done": True})


def main():
    logging.disable(logging.CRITICAL)
    try:
        client = connect()
        request = read_json()
        operation = request.get("op")
        if operation == "upload-plan":
            send({"data": upload_plan(client, request["keys"])})
        elif operation == "delete-plan":
            send({"data": delete_plan(client, request["keys"])})
        elif operation == "upload":
            upload(client, request)
        elif operation == "delete":
            delete(client, request)
        else:
            raise Problem("selection")
    except Problem as exc:
        send({"error": str(exc)})
    except Exception as exc:
        response = getattr(exc, "response", None) or {}
        status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        send({"error": "denied" if status == 403 else "operation"})


if __name__ == "__main__":
    main()
