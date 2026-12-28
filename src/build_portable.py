"""Build a portable ZIP without reading local credentials, live tasks or backups."""

import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZipFile, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parents[1]

# Use a fixed file list. The real manifest and config/.env must never enter a portable copy.
INCLUDE = """
queue .gitignore README.md AGENTS.md requirements.txt requirements-cos.txt
config/training_watch.example.json config/.env.example
src/start_queue.command src/view_cos.command src/build_portable.py src/init_queue.py
src/training_api_client.py src/training_queue.py src/training_session.py
src/training_watch.py src/training_menu.py src/training_outputs.py src/training_cos_reader.py
src/training_cos_mutator.py src/training_output_actions.py
src/training_download_menu.py src/training_downloads.py src/training_transfer.py src/training_receiver.py
docs/usage.md examples/training_queue.example.json examples/training_tasks.example.json
examples/demo.sh examples/train.sh
tests/test_training_menu.py tests/test_training_queue.py tests/test_training_session.py
tests/test_training_downloads.py tests/test_training_outputs.py tests/test_training_output_actions.py
tests/test_training_watch.py tests/sample_data.py tests/test_layout.py tests/test_portability.py
""".split()
TEMPLATE = {"待提交": [], "待确认": []}


def build(root=ROOT):
    target = root / "archives/training_queue_portable.zip"
    target.parent.mkdir(exist_ok=True)
    with NamedTemporaryFile(dir=target.parent, delete=False) as f:
        tmp = Path(f.name)
    try:
        with ZipFile(tmp, "w", ZIP_DEFLATED, compresslevel=9) as z:
            for rel in sorted(INCLUDE):
                path = root / rel
                if path.resolve() != path or not path.is_file():
                    raise ValueError(f"文件缺失或含符号链接，已停止打包 {rel}")
                z.write(path, f"training_queue/{rel}")
            z.writestr("training_queue/tasks/training_tasks.json",
                       json.dumps(TEMPLATE, ensure_ascii=False, indent=2) + "\n")
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)
    return target


if __name__ == "__main__":
    print(build())
