#!/bin/bash
# Finder 双击打开菜单。确认启动自动补位后才会提交任务。
cd -- "$(dirname -- "$0")/.." || exit 1
export PYTHONDONTWRITEBYTECODE=1
mode=--menu
if [[ "${1:-}" == "--outputs" ]]; then mode=--outputs; fi
/bin/bash ./queue "$mode"
rc=$?
if [[ "$rc" -ne 0 && -t 0 ]]; then read -r -p '回车关闭。'; fi
exit "$rc"
