"""只读 COS 请求。临时单文件下载地址仅通过受保护的管道传输。"""

import json
import logging
import os
import re
import sys
from datetime import timedelta, timezone

BUCKET = REGION = ""
INTERNAL = USE_MODULE = False
ROOT = "training-outputs/"
TAIL_BYTES = 64 * 1024
TAIL_LINES = 40
BEIJING = timezone(timedelta(hours=8))


def configure(bucket, region, root, internal, use_module):
    """The client and the isolated worker use the same non-secret connection settings."""
    global BUCKET, REGION, ROOT, INTERNAL, USE_MODULE
    if not (isinstance(root, str) and root.endswith("/") and root.isprintable()
            and "\\" not in root and all(p not in ("", ".", "..") for p in root[:-1].split("/"))):
        raise ValueError("prefix")
    BUCKET, REGION, ROOT = bucket, region, root
    INTERNAL, USE_MODULE = internal, use_module


def public_host():
    for name in (BUCKET, REGION):
        if not isinstance(name, str) or not re.fullmatch("[a-z0-9][a-z0-9-]*[a-z0-9]", name):
            raise ValueError("bucket or region")
    return f"{BUCKET}.cos.{REGION}.myqcloud.com"


def connect(*, public=False, writing=False):
    import boto3
    from botocore.config import Config

    public_host()
    if USE_MODULE:
        # Compatibility with an explicitly configured, trusted download_cos.py.
        import download_cos as config
        config.settings()
        if (config.BUCKET, config.REGION) != (BUCKET, REGION):
            raise ValueError("bucket")
        key, secret, token = config.SECRET_ID, config.SECRET_KEY, config.SESSION_TOKEN
    else:
        key, secret, token = (os.getenv(k) for k in ("COS_SECRET_ID", "COS_SECRET_KEY", "COS_SESSION_TOKEN"))
    if not key or not secret:
        raise ValueError("credentials")
    endpoint = (f"https://cos-internal.{REGION}.tencentcos.cn" if INTERNAL and not public else
                f"https://cos.{REGION}.myqcloud.com")
    return boto3.client(
        "s3", region_name=REGION, endpoint_url=endpoint,
        aws_access_key_id=key, aws_secret_access_key=secret, aws_session_token=token or None,
        config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"},
                      request_checksum_calculation="when_required",
                      response_checksum_validation="when_required",
                      connect_timeout=8 if writing else 6, read_timeout=90 if writing else 12,
                      retries={"total_max_attempts": 1 if writing else 2}))


def check_key(key):
    if (not isinstance(key, str) or not key.startswith(ROOT) or "\\" in key
            or not key.isprintable() or "//" in key
            or any(part in (".", "..") for part in key.split("/"))):
        raise ValueError("path")


def readable(key):
    name = key.rsplit("/", 1)[-1].lower()
    return name.endswith((".log", ".txt")) or name == "performance.jsonl"


def modified(obj):
    stamp = obj.get("LastModified")
    return stamp.astimezone(BEIJING).strftime("%Y-%m-%d %H:%M:%S") if stamp else ""


def listing(client, prefix):
    """仅列出当前层。目录占位对象不显示，COS 的分页与终端翻页相互独立。"""
    check_key(prefix)
    if not prefix.endswith("/"):
        raise ValueError("directory")
    marker = ""
    entries = {}
    while True:
        page = client.list_objects(Bucket=BUCKET, Prefix=prefix, Delimiter="/",
                                   Marker=marker, MaxKeys=1000)
        for folder in page.get("CommonPrefixes", []):
            key = folder["Prefix"]
            if key.startswith(prefix) and key != prefix:
                entries[key] = (key[len(prefix):], None, "")
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if key.startswith(prefix) and not key.endswith("/"):
                entries[key] = (key[len(prefix):], obj["Size"], modified(obj))
        if str(page.get("IsTruncated")).lower() != "true":
            break
        next_marker = page.get("NextMarker")
        if not next_marker or next_marker <= marker:
            raise ValueError("pagination")
        marker = next_marker
    return sorted(entries.values(), key=lambda entry: (entry[1] is not None, entry[0].casefold()))


def preview(client, key):
    check_key(key)
    if not readable(key):
        raise ValueError("binary")
    meta = client.head_object(Bucket=BUCKET, Key=key)
    size = meta["ContentLength"]
    lines = []
    if size:
        start = max(0, size - TAIL_BYTES)
        body = client.get_object(Bucket=BUCKET, Key=key, Range=f"bytes={start}-{size-1}")["Body"]
        try:
            text = body.read(TAIL_BYTES).decode("utf-8", "replace")
            lines = text.splitlines()[-TAIL_LINES:]
        finally:
            body.close()
    return [size, modified(meta), lines]


def tree(client, prefix):
    """只读对象目录，不取正文。防止误选整个训练桶。"""
    check_key(prefix)
    if prefix == ROOT or not prefix.endswith("/"):
        raise ValueError("directory")
    marker, items = "", []
    while True:
        page = client.list_objects(Bucket=BUCKET, Prefix=prefix, Marker=marker, MaxKeys=1000)
        rows = page.get("Contents", [])
        for obj in rows:
            key = obj["Key"]
            check_key(key)
            if not key.startswith(prefix):
                raise ValueError("prefix")
            if not key.endswith("/"):
                items.append([key, obj["Size"], obj["ETag"]])
        if len(items) > 5000:
            raise OverflowError
        if str(page.get("IsTruncated")).lower() != "true":
            return items
        last = page.get("NextMarker") or (rows[-1]["Key"] if rows else "")
        if last <= marker:
            raise ValueError("pagination")
        marker = last


def metadata(client, key):
    check_key(key)
    if key.endswith("/"):
        raise ValueError("file")
    obj = client.head_object(Bucket=BUCKET, Key=key)
    headers = obj["ResponseMetadata"]["HTTPHeaders"]
    crc = headers.get("x-amz-hash-crc64ecma") or headers.get("x-cos-hash-crc64ecma")
    return [key, obj["ContentLength"], obj["ETag"], crc]


def stream(client, key, offset, size, tag):
    """直连失败时，通过既有 SSH 管道只转发剩余字节。此请求独占一个读取进程。"""
    check_key(key)
    if not 0 <= offset < size or key.endswith("/"):
        raise ValueError("range")
    reply = client.get_object(Bucket=BUCKET, Key=key, IfMatch=tag, Range=f"bytes={offset}-{size-1}")
    body = reply["Body"]
    try:
        if reply["ContentLength"] != size - offset or reply["ETag"] != tag:
            raise ValueError("object")
        while data := body.read(1024 * 1024):
            sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
    finally:
        body.close()


def main():
    logging.disable(logging.CRITICAL)
    try:
        client = connect()
    except Exception:  # noqa: BLE001 - 配置加载失败时禁止把异常正文或凭据带回本机。
        print(json.dumps({"error": "config"}), flush=True)
        return
    signer = None
    for raw in sys.stdin:
        try:
            action, key, *params = json.loads(raw)
            if action == "stream":
                try:
                    stream(client, key, *params)
                except Exception:
                    pass  # 二进制管道只能以 EOF 表示中断。
                return
            if action == "ticket":
                data = metadata(client, key)
                if signer is None:
                    signer = connect(public=True)
                data.append(signer.generate_presigned_url(
                    "get_object", Params={"Bucket": BUCKET, "Key": key}, ExpiresIn=900))
            else:
                handler = {"list": listing, "preview": preview, "tree": tree, "meta": metadata}[action]
                data = handler(client, key)
            reply = {"data": data}
        except OverflowError:
            reply = {"error": "large"}
        except Exception as exc:  # noqa: BLE001 - 仅返回下方列出的公开状态。
            # 不转发服务端错误正文、签名或认证信息。
            response = getattr(exc, "response", None) or {}
            status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            reply = {"error": {403: "denied", 404: "missing"}.get(status, "read")}
        print(json.dumps(reply, ensure_ascii=True), flush=True)


if __name__ == "__main__":
    main()
