#!/bin/bash
# 旧快捷方式直接打开队列自带的训练产出界面。
cd -- "$(dirname -- "$0")" || exit 1
exec "$PWD/start_queue.command" --outputs
