# 使用指南

## 运行环境与账号

`./queue` 使用仓库内的虚拟环境。首次运行 `./queue --init` 会通过 pip 安装 [requirements.txt](../requirements.txt) 中的依赖。若已经自行安装依赖，也可直接运行 `python3 src/init_queue.py` 初始化工作文件。启动器会切换到仓库根目录，传给 `--tasks` 和 `--config` 的相对路径以此为准。

全屏菜单需要 Python 的 `curses` 和支持 UTF-8 的终端。无光标控制时会回退到文本菜单。macOS 安装了 tmux 时，无参数启动会按安装路径复用会话。按 **Ctrl+B** 后按 **D** 可以分离，重新运行 `./queue` 回到同一菜单。需要加载新配置时先暂停自动补位，确认下载状态，再退出重开。

### 登录

平台需支持 Learning 的 OIDC 授权码流程、`/auth/me`、`/api/foundation/actions` 以及 `/api/v1/cloud-training/standalone/` 下的任务、预检与检查点接口。账号需要相应的训练权限。单独的腾讯云 COS 账号可以用于文件管理。

在 `config/training_watch.local.json` 中设置 `learning_url` 和 `auth_url`，格式如 `https://learning.example.org` 和 `https://auth.example.org`。换成自己信任的服务地址，可带端口，不含登录路径和查询参数。JSON 中的非空地址优先于环境变量。确认服务地址后再输入凭据。

默认在终端交互登录。要保存账号，可在仓库根目录执行以下命令，然后用编辑器打开 `config/.env`。

```bash
if [ ! -e config/.env ]; then
    (umask 077 && cp config/.env.example config/.env)
fi
chmod 600 config/.env
```

- 账号依次取自 `--username`、环境变量 `LEARNING_USERNAME`、本地 `.env` 和本地 JSON 的 `username`。
- `LEARNING_PASSWORD` 留空会在登录时询问。只有要自动续登时才需要在本地文件中保存明文密码。密码可用单引号包住，文件中的变量不会插值。环境变量中的密码优先。
- 需要二次验证时按提示输入动态验证码。会话失效且无法自动恢复时，返回主菜单按 **R** 重新登录。
- 本地列表、登记、查看详情与离线检查均可在无账号时使用。`--offline` 验证本地解析和引用关系，不能确认云端路径、配额或真实镜像可用性。

## 资源和挂载

编辑 `config/training_watch.local.json`。资源组、训练模式、镜像信息和各挂载项应与平台表单一致。示例设为单节点、单 GPU、4 核 CPU 和 16 GiB 内存。设定不同 GPU 数后，请同步调整启动脚本中的进程数。

| 配置 | 用法 |
| --- | --- |
| `defaults` | 每个任务的默认参数。任务同名字段会替换整个字段，包括数组和嵌套对象 |
| `defaults.mounts` | 输入代码、数据或环境和输出的挂载。COS 的 `source_path` 是桶内相对前缀，`mount_path` 是容器内绝对路径 |
| `script_mounts` | 仅对匹配的 `@脚本` 增加只读 `USER_DATA`。按脚本相对路径匹配，与任务名无关 |
| `defaults.workspace` | 归档全部变更或指定的路径。模板关闭全量归档，请核对训练输出写入位置 |
| `setup` | 可选的字符串数组，逐行加在启动命令之前 |
| `max_active`、`poll_seconds` | 本账号未结束任务上限为 1 或 2，默认每 15 秒巡检一次 |

[训练脚本示例](../examples/train.sh) 假定代码挂载里有 `train.py`，数据挂到 `/workspace/data`，产出写到 `/opt/ml/output`。复制脚本到 `tasks/` 并按自己的项目修改。若脚本改名，记得同步更新 `script_mounts[].scripts`，不带 `@`。任务自己指定 `mounts` 时需列全输入和输出。启动脚本内容会发给平台，勿在其中写入凭据。

## 管理队列

| 主菜单按键 | 操作 |
| --- | --- |
| **T** | 本地任务管理。**A** 新增，**E** 编辑，**V** 详情，**Tab** 换栏，**空格** 排序，**C** 确认或暂缓，**K** 在线预检 |
| **R** | 查看本人的当前与历史训练，时间按北京时间显示 |
| **P** | 启动或暂停自动补位，启动前有确认提示 |
| **L** | 查看本次巡检日志 |
| **O** | 浏览 COS 产出、预览日志、上传或删除文件 |
| **D**、**J** | 选择模型和下载位置，查看下载队列与历史 |
| **Q** 或 **Esc** | 返回上一级或退出 |

本地清单为 `tasks/training_tasks.json`。任务分为「待提交」与「待确认」。旧版 JSON 数组整体视作待提交，请先用 `--list` 核对。更换启动脚本可执行 `./queue --edit 任务名 --command @new.sh`。每轮训练用新的平台任务名，避免与已有回执冲突。

自动补位会计入账号在其他地方提交的未结束任务，排队也占名额。收到回执后程序从本地待提交队列移除相应条目。云端资源不足时平台可能排队。若请求发出后连接中断，请用 `./queue --history` 和平台网页核对。保留本机 `requests.sqlite3`，其中记录了请求编号。确定原请求仍未登记且确实要重试时，才使用 `./queue --submit --retry-unconfirmed 任务名` 按原编号重试。

## 可选的 COS 与 SSH

**只登记任务或通过平台接口提交训练时可跳过此节。** 文件浏览以默认挂载中唯一的 COS `OUTPUT` 项为准。请指定自己有权限的非空目录前缀，如 `training-outputs/team-a/`。桶、地域与可访问范围同时用于浏览、上传、删除和下载核对。

1. **本机直连**。将 `cos.ssh_host` 留空，在本机运行 `.venv/bin/python -m pip install -r requirements-cos.txt`。在启动队列的环境里由自己的密钥管理器提供 `COS_SECRET_ID`、`COS_SECRET_KEY` 和可选的 `COS_SESSION_TOKEN`。队列的 `config/.env` 仅用于平台账号。
2. **SSH 中转**。在 `cos.ssh_host` 填写本机 SSH 配置里的 Host 别名。先在终端确认主机指纹和免交互连接。中转机上的 `python3` 需要可导入 [boto3](../requirements-cos.txt)，并在远端非交互环境里提供上述 COS 变量。默认使用公网 COS 地址，中转机具备内网访问条件时可将 `cos.internal` 设为 `true`。
3. **兼容现有凭据模块**。默认将 `cos.config_dir` 留空。如果已有自己的 `download_cos.py`，可指定它在 COS 主机上的受信任绝对目录。程序会导入该模块并调用 `settings()`，读取 `BUCKET`、`REGION`、`SECRET_ID`、`SECRET_KEY`、`SESSION_TOKEN`，其中桶和地域必须匹配输出配置。此方式会执行目录中的 Python 代码。
4. **模型下载**。在主菜单依次按 **D → S → A**，填写名称、目标机 SSH 别名和绝对根目录。目标机需要 Python 3 和可写目录，建议使用 Linux。按 **T** 测试，核对目标路径后按 **Y** 才会开始下载。**J** 查看历史，**P** 暂停，**R** 续传，**V** 核验。下载期间会使用临时签名链接。若中转机运行队列但无法连接下载目标，可在能访问两端的电脑配置相同的输出目录、SSH 别名和目标路径，设置中转机别名，运行 `./queue --bridge 目标别名`，关闭窗口即可断开。
5. **上传与删除**。在 **O** 页面按 **U** 上传到当前目录，按 **K** 删除选中对象。覆盖和删除需要再次输入确认词。请先核对路径、权限和备份。校验大文件时可能需要系统的 `liblzma`。

## 独立命令和测试

批量提交工具使用独立的 `defaults / setup / jobs` 清单。普通运行只预检，指定 `--submit` 会尝试提交整批任务，不走交互队列的待确认流程。只读客户端可以查看任务或下载检查点。这两个独立入口通过环境变量读取平台地址与账号。

```bash
.venv/bin/python src/training_queue.py examples/training_queue.example.json --offline
.venv/bin/python src/training_api_client.py --help
PYTHONPATH=src .venv/bin/python -B -m unittest discover -s tests
```

`python3 src/build_portable.py` 根据固定的文件清单生成 `archives/training_queue_portable.zip`，内含空队列，排除本地配置、工作脚本和历史文件。分发前检查是否误改了受版本控制的模板。
