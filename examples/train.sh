#!/bin/sh
# 需要自行在 USER_CODE 挂载中提供 train.py 并按项目修改参数。
set -eu
cd /workspace/code
exec python3 train.py --data /workspace/data --output /opt/ml/output
