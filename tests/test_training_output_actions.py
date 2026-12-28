"""COS writes are tested against local fakes only; no real cloud objects are modified."""

import base64
from contextlib import redirect_stdout
import hashlib
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import training_cos_mutator as remote
import training_output_actions as actions
import training_outputs as outputs
from training_api_client import TrainingError


class Missing(Exception):
    response = {"ResponseMetadata": {"HTTPStatusCode": 404}}


class FakeCOS:
    def __init__(self, objects=None):
        self.objects = dict(objects or {})
        self.parts = {}
        self.deleted = []
        self.aborted = False

    def head_object(self, *, Bucket, Key):
        if Key not in self.objects:
            raise Missing()
        data = self.objects[Key]
        return {"ContentLength": len(data), "ETag": '"' + hashlib.md5(data).hexdigest() + '"',
                "VersionId": "v1", "ResponseMetadata": {"HTTPHeaders": {}}}

    def list_objects(self, *, Bucket, Prefix, Marker, MaxKeys):
        return {"Contents": [{"Key": k} for k in sorted(self.objects) if k.startswith(Prefix)],
                "IsTruncated": False}

    def get_bucket_versioning(self, *, Bucket):
        return {"Status": "Enabled"}

    def create_multipart_upload(self, *, Bucket, Key):
        return {"UploadId": "fake"}

    def upload_part(self, *, Bucket, Key, UploadId, PartNumber, Body, ContentMD5):
        assert base64.b64decode(ContentMD5) == hashlib.md5(Body).digest()
        self.parts[PartNumber] = Body
        return {"ETag": f'"part-{PartNumber}"'}

    def complete_multipart_upload(self, *, Bucket, Key, UploadId, MultipartUpload):
        self.objects[Key] = b"".join(self.parts[n] for n in sorted(self.parts))
        return {"VersionId": "v1"}

    def put_object(self, *, Bucket, Key, Body):
        self.objects[Key] = Body
        return {"VersionId": "v1"}

    def abort_multipart_upload(self, *, Bucket, Key, UploadId):
        self.aborted = True

    def get_object(self, *, Bucket, Key, IfMatch):
        assert self.head_object(Bucket=Bucket, Key=Key)["ETag"] == IfMatch
        return {"Body": BytesIO(self.objects[Key])}

    def delete_object(self, *, Bucket, Key):
        self.deleted.append(Key)
        del self.objects[Key]


class SourceTests(unittest.TestCase):
    def test_folder_structure_and_symlink_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "model"
            (root / "step").mkdir(parents=True)
            (root / "step" / "a.pt").write_bytes(b"abc")
            (root / "empty").write_bytes(b"")
            rows = actions.sources([root], "training-outputs/demo/")
            self.assertEqual([r["key"] for r in rows], ["training-outputs/demo/model/empty",
                                                       "training-outputs/demo/model/step/a.pt"])
            os.symlink(root / "empty", root / "linked")
            with self.assertRaises(TrainingError):
                actions.sources([root], "training-outputs/demo/")

    def test_reject_duplicate_destination_and_out_of_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a"
            path.write_text("hi")
            with self.assertRaises(TrainingError):
                actions.sources([path, path], "training-outputs/demo/")
            with self.assertRaises(ValueError):
                actions.sources([path], "workspace/demo/")


class RemoteTests(unittest.TestCase):
    def test_only_safe_reads_retry_transient_errors(self):
        class Unavailable(Exception):
            response = {"ResponseMetadata": {"HTTPStatusCode": 503}}

        attempts = []
        def flaky(**kwargs):
            attempts.append(kwargs)
            if len(attempts) < 3:
                raise Unavailable()
            return "ok"

        with patch.object(remote.time, "sleep"):
            self.assertEqual(remote.safe_read(flaky, Bucket="fake"), "ok")
        self.assertEqual(len(attempts), 3)

    def test_delete_plan_includes_markers_and_never_scope_escapes(self):
        data = {"training-outputs/demo/run/": b"", "training-outputs/demo/run/COMPLETE": b"ok",
                "training-outputs/demo/run/a": b"hello", "workspace/demo/x": b"no"}
        client = FakeCOS(data)
        plan = remote.delete_plan(client, ["training-outputs/demo/run/", "training-outputs/demo/run/a"])
        self.assertEqual([i["key"] for i in plan["items"]], sorted(k for k in data if k.startswith("training-")))
        self.assertEqual(plan["versioning"], "Enabled")
        for unsafe in ("training-outputs/", "workspace/demo/", "training-outputs/demo/../"):
            with self.subTest(unsafe=unsafe), self.assertRaises((ValueError, remote.Problem)):
                remote.delete_plan(client, [unsafe])

    def test_changed_object_stops_before_deleting_anything(self):
        key = "training-outputs/demo/a"
        client = FakeCOS({key: b"one"})
        items = remote.delete_plan(client, [key])["items"]
        client.objects[key] = b"different"
        with self.assertRaisesRegex(remote.Problem, "changed"):
            remote.delete(client, {"items": items})
        self.assertEqual(client.deleted, [])

    def test_delete_only_selected_versions_and_supports_cancel(self):
        keys = ["training-outputs/demo/a", "training-outputs/demo/b"]
        client = FakeCOS({keys[0]: b"a", keys[1]: b"b"})
        items = remote.delete_plan(client, keys)["items"]
        inp = SimpleNamespace(buffer=BytesIO(b'{"next":true}\n{"next":false}\n'))
        result = StringIO()
        with patch("sys.stdin", inp), redirect_stdout(result):
            remote.delete(client, {"items": items})
        self.assertEqual(client.deleted, [keys[0]])
        self.assertIn('"cancelled":true', result.getvalue())

    def test_upload_integrity_and_cancellation_abort(self):
        key = "training-outputs/demo/model.safetensors"
        data = (b"part-data\x00" * 900000) + b"end"  # Exercises two multipart segments.
        trailer = json.dumps({"commit": True, "sha256": hashlib.sha256(data).hexdigest()}).encode() + b"\n"
        client = FakeCOS()
        inp, output = SimpleNamespace(buffer=BytesIO(data + trailer)), StringIO()
        with patch("sys.stdin", inp), redirect_stdout(output):
            remote.upload(client, {"key": key, "size": len(data), "expected": None})
        self.assertEqual(client.objects[key], data)
        self.assertEqual(len(client.parts), 2)
        self.assertIn('"done":true', output.getvalue())
        client = FakeCOS()
        inp = SimpleNamespace(buffer=BytesIO(data[:10]))
        with patch("sys.stdin", inp), redirect_stdout(StringIO()), self.assertRaises(remote.Problem):
            remote.upload(client, {"key": key, "size": len(data), "expected": None})
        self.assertTrue(client.aborted)
        self.assertNotIn(key, client.objects)

    def test_post_commit_corruption_is_uncertain_not_success(self):
        key, data = "training-outputs/demo/a", b"abc"
        trailer = json.dumps({"commit": True, "sha256": hashlib.sha256(data).hexdigest()}).encode() + b"\n"
        client = FakeCOS()
        client.get_object = lambda **_: {"Body": BytesIO(b"wrong")}
        with (patch("sys.stdin", SimpleNamespace(buffer=BytesIO(data + trailer))),
              redirect_stdout(StringIO()), self.assertRaisesRegex(remote.Problem, "uncertain")):
            remote.upload(client, {"key": key, "size": len(data), "expected": None})
        self.assertIn(key, client.objects)
        self.assertFalse(client.aborted)


# A separate Python process exercises the exact SSH-pipe protocol against an on-disk fake.
FAKE_BOTO = r'''
import base64, hashlib, io, json, os
from pathlib import Path
DB = Path("fake_cos.json")
class Error(Exception):
    response = {"ResponseMetadata": {"HTTPStatusCode": 404}}
class Fake:
    def __init__(self): self.parts = {}
    def data(self): return json.loads(DB.read_text()) if DB.exists() else {}
    def head_object(self, Bucket, Key):
        d = self.data()
        if Key not in d: raise Error()
        b = base64.b64decode(d[Key])
        return {"ContentLength":len(b), "ETag":'"'+hashlib.md5(b).hexdigest()+'"',
                "VersionId":"fake-version", "ResponseMetadata":{"HTTPHeaders":{}}}
    def get_bucket_versioning(self, Bucket): return {"Status":"Enabled"}
    def list_objects(self, Bucket, Prefix, Marker, MaxKeys):
        return {"Contents":[{"Key":k} for k in self.data() if k.startswith(Prefix)],"IsTruncated":False}
    def create_multipart_upload(self, Bucket, Key): return {"UploadId":"fake"}
    def upload_part(self, Bucket, Key, UploadId, PartNumber, Body, ContentMD5):
        assert base64.b64decode(ContentMD5) == hashlib.md5(Body).digest()
        self.parts[PartNumber] = Body
        return {"ETag":"part"}
    def complete_multipart_upload(self, Bucket, Key, UploadId, MultipartUpload):
        d=self.data(); d[Key]=base64.b64encode(b''.join(self.parts.values())).decode(); DB.write_text(json.dumps(d))
        return {"VersionId":"fake-version"}
    def abort_multipart_upload(self, **kwargs): pass
    def put_object(self, Bucket, Key, Body):
        d=self.data(); d[Key]=base64.b64encode(Body).decode(); DB.write_text(json.dumps(d))
        return {"VersionId":"fake-version"}
    def get_object(self, Bucket, Key, IfMatch): return {"Body":io.BytesIO(base64.b64decode(self.data()[Key]))}
    def delete_object(self, Bucket, Key):
        d=self.data(); del d[Key]; DB.write_text(json.dumps(d))
def client(*args, **kwargs): return Fake()
'''


class PipeTests(unittest.TestCase):
    def test_real_subprocess_upload_plan_upload_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "boto3.py").write_text(FAKE_BOTO)
            (root / "download_cos.py").write_text(
                'BUCKET="test-bucket"\nREGION="test-region"\n'
                'SECRET_ID="fake"\nSECRET_KEY="fake"\nSESSION_TOKEN=None\ndef settings(): pass\n')
            (root / "botocore").mkdir()
            (root / "botocore" / "__init__.py").write_text("")
            (root / "botocore" / "config.py").write_text("class Config:\n def __init__(self, **kw): pass\n")
            file = root / "source.txt"
            file.write_bytes(b"transfer through a real subprocess\x00" * 1000)
            files = actions.sources([file], "training-outputs/demo/test/")
            key = files[0]["key"]

            def run(action, **kwargs):
                task = actions.Operation(action, **kwargs)
                task.thread.join(timeout=20)
                self.assertFalse(task.thread.is_alive(), "local test process hung")
                state = task.status()
                self.assertFalse(state["error"], state["error"])
                return state["result"]

            with (patch.object(outputs, "CONFIG_DIR", str(root)), patch.object(outputs, "SSH_HOST", ""),
                  patch.object(outputs.reader, "BUCKET", "test-bucket"),
                  patch.object(outputs.reader, "REGION", "test-region")):
                plan = run("upload-plan", keys=[key])
                self.assertIsNone(plan["items"][0]["expected"])
                self.assertTrue(run("upload", files=files, items=plan["items"]))
                stored = json.loads((root / "fake_cos.json").read_text())
                self.assertEqual(base64.b64decode(stored[key]), file.read_bytes())
                plan = run("delete-plan", keys=[key])
                self.assertTrue(run("delete", items=plan["items"]))
                self.assertEqual(json.loads((root / "fake_cos.json").read_text()), {})


if __name__ == "__main__":
    unittest.main()
