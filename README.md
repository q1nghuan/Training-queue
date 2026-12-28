# Training Queue

用中文终端菜单或命令行管理云训练。任务先加入「待确认」，核对后再移入「待提交」。开启自动补位后，程序按队列顺序提交任务，同时统计账号下正在运行和排队的任务。

**本地试用只需要 macOS 或 Linux、Bash 和 Python 3.10+**，Python 需带 `venv` 和 `pip`。云端功能需要兼容 Learning 独立训练接口和 OIDC 登录的服务。COS 文件管理和 SSH 下载可单独配置。

## 第一次运行

已克隆仓库的用户可以直接在仓库根目录执行下面两条命令。还没有本地副本时，从 GitHub 的 **Code** 菜单复制地址，执行 `git clone <仓库地址> training-queue` 和 `cd training-queue`。

```bash
./queue --init
./queue --list
```

`--init` 在仓库内创建 `.venv`、安装依赖，并生成本地配置、空队列和 `tasks/demo.sh`。重复执行会保留现有配置、任务与脚本。若电脑有多个 Python，可用 `PYTHON=python3.12 ./queue --init` 指定首次创建虚拟环境的解释器。

试读两项示例，检查结果应显示 **待提交 0 项、待确认 2 项**。这两条命令不会登录、运行训练脚本或改动自己的队列。

```bash
./queue --tasks examples/training_tasks.example.json --offline
./queue --tasks examples/training_tasks.example.json --inspect train-example
```

随后运行 `./queue` 打开菜单。未配置平台地址时直接进入本地模式。按 **T** 管理任务，按 **A** 添加，按 **Ctrl+F** 选择脚本，按 **Esc** 返回。macOS 也可以双击 `src/start_queue.command`。

## 在本地登记任务

```bash
./queue --add demo @demo.sh
./queue --inspect demo
./queue --offline
./queue --list
```

新任务会留在「待确认」。体验完可用 `./queue --delete demo` 移除本地条目。实际使用时，把自己的启动脚本放在 `tasks/` 里。比如 `tasks/jobs/run.sh` 对应 `@jobs/run.sh`。提交时会重新读取脚本文本，脚本引用的代码和数据需要在云端可用。

## 连接自己的平台

1. 编辑 `config/training_watch.local.json`，填入 `learning_url` 和 `auth_url` 两个 HTTPS 源站。也可以设置环境变量 `LEARNING_URL` 和 `LEARNING_AUTH_URL`。启动时会校验登录跳转和账号归属。
2. 根据平台训练表单替换所有 `REPLACE_` 占位符，核对资源组、镜像、GPU 数量和型号、桶名、地域、输入与输出目录。模板里的 `demo/` 是示例路径。没有额外数据挂载时可把 `script_mounts` 改为 `[]`。
3. 登录时按提示输入账号和密码。若希望保存账号或启用密码自动续登，按[使用指南](docs/usage.md#登录)创建本机的 `config/.env`。不要把密码写进任务脚本或 JSON。
4. 使用 `./queue --check` 登录并预检两栏任务。预检会把任务配置和启动命令发给平台，不创建训练任务。

| 目的 | 命令 |
| --- | --- |
| 确认任务，放入待提交队尾 | `./queue --confirm 任务名` |
| 暂缓待提交任务 | `./queue --hold 任务名` |
| 查询运行中的任务及完整历史 | `./queue --status`、`./queue --history` |
| 正式提交一轮 | `./queue --submit --once` |
| 持续自动补位 | `./queue --submit`，按 Ctrl+C 停止补位 |
| 管理 COS 训练产出 | `./queue --outputs` |
| 查看命令参数 | `./queue --help` |

**云端提交可能产生费用。** 自动补位默认关闭。开启后，确认的任务可能在下一轮提交。停止补位不会终止已经创建的云训练。默认最多同时保留 2 个未结束任务，结合账号配额可改成 1 个。

## 文件和隐私

| 位置 | 用途 |
| --- | --- |
| [config/training_watch.example.json](config/training_watch.example.json) | 可分享的配置模板 |
| `config/training_watch.local.json`、`config/.env` | 本机平台配置与可选登录信息，Git 忽略 |
| `tasks/` | 当前队列与私人启动脚本，Git 忽略 |
| [examples/](examples/) | 离线示例，请将实际任务另存到 `tasks/` |
| `~/.local/state/training-queue/` | 请求记录、下载位置和下载历史 |

详见[使用指南](docs/usage.md)，包括平台要求、挂载规则、检查点下载、异常恢复和测试方法。使用 AI 助手登记任务时可参考 [AGENTS.md](AGENTS.md)。
