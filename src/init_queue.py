"""Create local working files without overwriting an existing queue or its settings."""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def initialize(root=ROOT):
    for name in ("config", "tasks"):
        directory = root / name
        if directory.is_symlink():
            raise ValueError(f"请先检查目录链接 {name}")
        directory.mkdir(mode=0o700, exist_ok=True)
    files = {
        "config/training_watch.local.json": (root / "config/training_watch.example.json").read_bytes(),
        "tasks/training_tasks.json": '{"待提交": [], "待确认": []}\n'.encode(),
        "tasks/demo.sh": (root / "examples/demo.sh").read_bytes(),
    }
    for name, data in files.items():
        path = root / name
        if path.is_symlink():
            raise ValueError(f"请先检查文件链接 {name}")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            if not path.is_file():
                raise ValueError(f"需要普通文件 {name}") from None
            continue
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        print(f"已创建 {name}")


if __name__ == "__main__":
    try:
        initialize()
    except (OSError, ValueError) as exc:
        raise SystemExit(f"初始化失败，{exc}") from None
    print("本地文件已就绪，已保留现有配置与任务。可执行 ./queue --offline 检查清单。")
