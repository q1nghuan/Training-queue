# Training Queue

用中文终端菜单或命令行管理云训练。任务先放进「待确认」，确认后进入「待提交」。启动自动补位后，程序按顺序提交任务，并把账号下已经运行和排队的任务计入上限。

想让 AI 助手代操作，可以直接复制[首次安装与只读验收、日常登记任务的 SOP 提示词](#sop-prompts)。

## 克隆后要配置什么

**只在本地管理队列，运行 `./queue --init` 就够了。** 要提交训练，请完成第 1～4 节。直接浏览 COS 文件或把模型下载到另一台机器时，再看第 5 节。

| 想做的事 | 需要准备 | 如何验证 |
| --- | --- | --- |
| 离线登记任务、检查脚本引用 | Bash、Python 3.10+ 和本机启动脚本 | `./queue --list`、`./queue --offline` |
| 登录、查训练历史 | 训练平台与认证中心地址、平台账号及独立训练权限 | `./queue --history` |
| 在线预检、提交训练 | 上一行的配置，加上资源组、镜像、算力、云端代码、数据和输出目录 | `./queue --check` 只预检 |
| 直接查看日志、管理 COS 文件 | 唯一的默认 COS 输出挂载、可访问该桶的主机、boto3 和 COS 凭据 | `./queue --outputs` |
| 从菜单下载模型到服务器 | 平台登录、COS 访问、目标服务器的 SSH 别名和可写目录 | 主菜单按 **D → S → T** 测试已有位置 |

云端训练需要兼容 **Learning 独立训练 API 和 OIDC 登录流程**的服务。仅有腾讯云 COS 账号可以配置文件管理。通过训练平台提交任务通常只需填写挂载信息，无需在本机配置 COS 密钥或 SSH 下载位置。

## 1. 安装并试运行

支持 macOS 和 Linux。准备 Git、Bash、带 `venv` 和 `pip` 的 Python 3.10+。从仓库的 **Code** 菜单复制地址，替换下面的 `<仓库地址>`。已克隆的用户从仓库根目录执行 `./queue --init` 即可。

```bash
git clone '<仓库地址>' training-queue
cd training-queue
./queue --init
./queue --list
```

初始化会创建 `.venv` 并安装 [Python 依赖](requirements.txt)。已有配置、任务和脚本会保留。多版本 Python 环境可在首次创建虚拟环境时运行 `PYTHON=python3.12 ./queue --init`。

| 本地文件 | 作用 | 何时需要修改 |
| --- | --- | --- |
| `config/training_watch.local.json` | 初始化时从[公共模板](config/training_watch.example.json)生成 | 登录和提交前，填自己的平台、资源和挂载 |
| `config/.env` | 可选的账号密码文件，初始化不会创建 | 希望记住账号或自动续登时手动创建 |
| `tasks/training_tasks.json` | 初始化时生成的空队列 | 用菜单或命令管理即可 |
| `tasks/demo.sh` | 只打印一行文本的演示脚本 | 实际训练时另存自己的 `.sh` |

用仓库自带的示例验证安装。下面两条命令只读取示例，既不会执行训练脚本，也不会更改自己的队列。

```bash
./queue --tasks examples/training_tasks.example.json --offline
./queue --tasks examples/training_tasks.example.json --inspect train-example
```

第一条应显示 **待提交 0 项、待确认 2 项**。第二条应显示 `@train.sh` 以及代码、数据、输出三个挂载。示例里有 `REPLACE_` 占位符，离线试用时可以保留。

运行 `./queue` 打开菜单。尚未设置平台地址时直接进入本地模式。按 **T** 管理任务，按 **A** 添加，按 **Ctrl+F** 选择脚本，按 **Esc** 返回。macOS 用户也可以双击 [start_queue.command](src/start_queue.command)。

## 2. 配置平台地址和登录账号

### 2.1 找到两个服务地址

向管理员确认训练平台和认证中心的 HTTPS 地址，以及账号是否有独立训练权限。登录时浏览器可能从训练平台跳转至另一个域名或端口。两个服务即使共用域名，也要分别核对端口。

在 `config/training_watch.local.json` 中修改下面三个同名字段，**保留文件其余内容**。示例域名仅展示格式。地址只写协议、主机和必要的端口，不带页面路径、登录参数或验证码。

```json
{
  "learning_url": "https://learning.example.org",
  "auth_url": "https://auth.example.org:8443",
  "username": ""
}
```

- `learning_url` 是能看到训练列表的服务地址。例如训练页面是 `https://learning.example.org/start-training?mode=cloud`，只取 `https://learning.example.org`。
- `auth_url` 是账号认证服务地址。若跳转到 `https://auth.example.org:8443/oauth/authorize`，保留 `:8443`，去掉后面的路径。
- `username` 可以留空，届时会询问账号。也可以在下节的本地文件中填写。

也可以在启动队列的终端设置环境变量，将 JSON 中对应地址留空。每个地址优先使用 JSON 中的非空值。下面两个示例地址都要替换成自己的地址。

```bash
export LEARNING_URL='https://learning.example.org'
export LEARNING_AUTH_URL='https://auth.example.org:8443'
```

程序会校验 HTTPS 地址、登录跳转和账号归属。独立运行 `src/training_api_client.py` 或 `src/training_queue.py` 时，请用上面的环境变量提供地址。这两个独立入口不会自动读取队列的 JSON 或 `config/.env`。

### 2.2 选择登录方式

**偶尔使用**时，直接在终端执行 `./queue --history`，按提示输入账号、密码和动态验证码。成功后会显示当前任务与历史记录，账号没有任务时列表可以为空。这一步不要求先填训练镜像和资源组。

**希望记住账号**时，在仓库根目录创建仅自己可读写的文件。下面的命令会保留已有文件。

```bash
if [ ! -e config/.env ]; then
    (umask 077 && cp config/.env.example config/.env)
fi
chmod 600 config/.env
```

用编辑器打开 `config/.env`，将 `your-account` 改成自己的平台账号。

```dotenv
LEARNING_USERNAME=your-account
LEARNING_PASSWORD=
```

密码留空时交互输入。如果要在会话过期后自动续登，可在该文件填写密码，注意它会以明文保存在本机。动态验证码按提示输入，自动续登遇到二次验证时需回到菜单按 **R** 登录。

**`config/.env` 只读取上面两个字段。** 把平台地址或 COS 密钥填进该文件不会生效。账号优先级从高到低为 `--username`、终端环境变量 `LEARNING_USERNAME`、`config/.env`、JSON 的 `username`。首次登录优先使用终端提供的 `LEARNING_PASSWORD`。当指定账号与文件里的账号不一致时，程序不会使用文件里的密码。

## 3. 配置实际训练资源和挂载

建议先打开一条自己有权限、能正常运行的同类训练任务，或请管理员提供对应的训练表单参数。在 `config/training_watch.local.json` 中逐项核对。公共模板里的数值和 `demo/` 路径仅供演示。

### 3.1 资源与镜像

下表中的字段都位于 `defaults` 内。JSON 数值不用引号，布尔值用 `true` 或 `false`。

| 字段 | 应填的值 | 到哪里核对 |
| --- | --- | --- |
| `resource_group_id` | 替换 `REPLACE_RESOURCE_GROUP`，填写可用资源组的 ID | 资源组详情中的 ID，显示名称可能与 ID 不同 |
| `training_mode`、`nodes` | 训练模式和节点数，模板为 `DDP`、`1` | 平台训练模式和启动器支持的并行方式 |
| `cpu`、`memory_gb`、`gpu` | 每节点 CPU 核数、内存 GiB 和 GPU 卡数，模板为 `4`、`16`、`1` | 可申请的节点规格和账号配额 |
| `gpu_type` | 替换 `REPLACE_GPU_TYPE`，填写平台识别的完整 GPU 型号 | 资源组可选型号。多卡训练还要核对脚本的每节点进程数 |
| `image_kind`、`framework`、`image_type` | 模板使用 `preset`、`PYTORCH`、`PRE_SET` | 平台所选镜像类型和训练框架 |
| `framework_environment` | 替换 `REPLACE_FRAMEWORK_ENVIRONMENT` | 所选镜像对应的框架环境标识 |
| `preset_image_id` | 替换 `REPLACE_IMAGE_ID` | 同一预设镜像的 ID |
| `image_url` | 替换 `REPLACE_IMAGE_URL` | 同一镜像的完整地址，包含版本标签 |

使用模板中的预设镜像模式时，应从同一条镜像记录取得这些值。使用其他镜像模式时按实际平台的任务规格调整字段。程序在本地要求 `framework_environment` 和 `image_url` 至少有一个非空，平台还会检查字段组合。

### 3.2 代码、数据和输出

`defaults.mounts` 是所有任务共用的挂载。逐项将 `REPLACE_BUCKET` 改为实际完整桶名，将 `REPLACE_REGION` 改为该桶的地域代码。各挂载可以使用不同的桶。对每一项都要核对两个路径。

- `source_path` 是桶内的相对目录。例如对象地址为 `cos://example-bucket/workspace/my-project/train.py`，代码目录填 `workspace/my-project/`，不带协议、桶名和开头的斜杠。
- `mount_path` 是训练容器内使用的绝对路径。若代码挂在 `/workspace/code`，脚本应能访问 `/workspace/code/train.py`。

| 用途 | 在哪里填 | 示例路径与权限 |
| --- | --- | --- |
| `USER_CODE` 训练代码 | `defaults.mounts` | `workspace/my-project/` → `/workspace/code`，模板只读 |
| `USER_DATA` 数据集 | 按脚本使用 `script_mounts`，或放进公共挂载 | `datasets/my-project/` → `/workspace/data`，按脚本追加时必须只读 |
| `ENVIRONMENT` 可选环境包 | 项目需要时在 `defaults.mounts` 新增 | 挂载到启动脚本实际读取的路径，通常只读 |
| `OUTPUT` 训练产出 | `defaults.mounts` | `training-outputs/my-project/` → `/opt/ml/output`，需可写 |

[示例脚本](examples/train.sh) 会在 `/workspace/code` 运行 `train.py`，从 `/workspace/data` 读数据，把文件写到 `/opt/ml/output`。仓库不包含你的训练代码、数据、权重和运行环境。队列只把启动命令交给平台，需要提前在云端准备好这些文件。

**检查 `script_mounts`。** 模板只在引用 `@train.sh` 时额外挂载示例数据。使用 `@jobs/run.sh` 时，在对应规则里写 `"scripts": ["jobs/run.sh"]`，不含 `@` 或 `tasks/`。若没有额外挂载，把顶层 `script_mounts` 设为 `[]`，同时调整脚本中对数据目录的引用。任务单独指定 `mounts` 时会替换整组默认挂载，需列出全部输入和输出。

### 3.3 归档和队列节奏

| 配置路径 | 默认值 | 调整建议 |
| --- | --- | --- |
| `defaults.workspace.archive_all` | `false` | 需要归档整个工作区变更时才开启，先确认归档范围和体积 |
| `defaults.workspace.archive_paths`、`download_paths` | `[]` | 按平台工作区规则填写需要归档、下载的路径。确认训练产出实际写入预期目录 |
| `max_active` | `2` | 可填 1 或 2。账号下运行中和排队中的任务都会占用名额，也包括从网页提交的任务 |
| `poll_seconds` | `15` | 巡检间隔，单位为秒，填写正整数 |

需要临时试用另一份配置时，可用 `./queue --config config/alternate.local.json --offline` 指定完整 JSON 路径。启动器会切换到仓库根目录，`--config` 和 `--tasks` 的相对路径以此为准。

修改 JSON 后需重启菜单才能加载新配置。macOS 上若复用了 tmux 会话，先确认下载和自动补位状态，再退出菜单并重新打开。

## 4. 验证配置，再决定是否提交

在仓库根目录执行以下检查。第一条核对 JSON 语法，第二条查找遗留的占位符和演示路径。若仍有输出，逐项确认是否已替换。

```bash
.venv/bin/python -m json.tool config/training_watch.local.json >/dev/null
grep -nE 'REPLACE_|demo/' config/training_watch.local.json
```

把你的 UTF-8 启动脚本放在 `tasks/` 中。下面以 `tasks/train.sh` 为例。若从示例开始，先用 `cp -n examples/train.sh tasks/train.sh` 复制一份，再按实际训练入口修改它。任务名用未使用过的新名字。

```bash
sh -n tasks/train.sh
./queue --add my-first-run @train.sh
./queue --inspect my-first-run
./queue --offline
./queue --list
```

- 示例使用 `sh`，Bash 脚本改用 `bash -n`。语法检查不会启动训练。
- `--inspect` 应显示「待确认」、脚本引用、GPU 数量、实际挂载和归档设置。提交时会重新读取脚本，修改后请再次核对。
- `--offline` 只验证本地解析与引用，不校验云端权限、镜像、路径是否存在，也允许模板占位符。
- 确认可以将命令发给平台后，运行 **`./queue --check`**。它会预检「待提交」和「待确认」两栏的所有任务，向平台发送配置和启动命令，不创建训练任务。清单为空时不会检验具体训练配置。

**正式提交可能产生费用。** 自动补位默认关闭。若其他窗口已开启补位，任务一经确认就可能被提交。先检查「待提交」里是否还有其他任务。

| 操作 | 命令 |
| --- | --- |
| 确认任务，移入待提交队尾 | `./queue --confirm my-first-run` |
| 暂缓任务，移回待确认 | `./queue --hold my-first-run` |
| 正式补位一轮，可能按空位提交多项 | `./queue --submit --once` |
| 持续自动补位 | `./queue --submit`，按 Ctrl+C 停止后续补位 |
| 查询运行中任务和完整历史 | `./queue --status`、`./queue --history` |
| 只移除本地条目，保留脚本与云端任务 | `./queue --delete my-first-run` |

## 5. COS 文件管理和 SSH 下载（可选）

### 5.1 选择读取 COS 的主机

`./queue --outputs` 不依赖训练平台登录。它根据 `defaults.mounts` 中唯一的 COS `OUTPUT` 挂载确定桶、地域和可访问前缀。请填非空的桶内子目录，不可用桶根目录。顶层 `cos` 决定在哪台机器运行 COS 客户端。

| 配置 | 本机直连 | SSH 中转 |
| --- | --- | --- |
| `cos.ssh_host` | 留空字符串 | 填本机 SSH 配置中的 Host 别名，如 `cos-relay` |
| `cos.internal` | 公网访问填 `false` | 中转机能访问 COS 内网地址时才填 `true` |
| `cos.config_dir` | 使用环境变量时留空 | 使用环境变量时同样留空。已有凭据模块时填中转机上受信任的绝对目录 |
| 安装依赖 | 执行 `.venv/bin/python -m pip install -r requirements-cos.txt` | 在中转机为非交互 SSH 使用的 `python3` 安装 [boto3](requirements-cos.txt) |

在实际访问 COS 的主机上，由密钥管理器提供环境变量 `COS_SECRET_ID`、`COS_SECRET_KEY`。临时凭据还需 `COS_SESSION_TOKEN`。使用中转机时，确认 SSH 免交互登录可用，且这些变量在远端非交互进程中可见。本机的 `config/.env` 不会传给中转机。

用环境变量提供 COS 凭据时，程序用隔离模式启动 Python。可先在实际访问 COS 的机器上确认依赖是否可用。下面两条命令按连接方式任选其一，中转机示例中的 `cos-relay` 请替换成自己的别名。

```bash
# 本机直连
.venv/bin/python -I -c 'import boto3; print(boto3.__version__)'

# SSH 中转
ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes cos-relay "python3 -I -c 'import boto3; print(boto3.__version__)'"
```

如果已有 `download_cos.py`，可将 `cos.config_dir` 设为它所在的目录。程序会在该主机上执行模块的 `settings()`，并校验桶和地域，详见[凭据模块说明](docs/usage.md#可选的-cos-与-ssh)。

用 `./queue --outputs` 检查能否列出自己的输出目录。只浏览时无需上传或删除权限。全屏菜单中 **U** 会进入上传流程，**K** 会进入删除流程。

### 5.2 设置模型下载位置

1. 在运行队列的电脑配置目标服务器的 SSH 别名，先在终端确认主机指纹和登录权限。目标机需有 `python3`、可写目录和足够磁盘空间。
2. 运行 `./queue`，依次按 **D → S → A**，填位置名称、目标机 SSH 别名和绝对根目录，如 `/srv/models`。路径不能以斜杠结尾。这里的目标机负责保存文件，可以与 COS 中转机不同。
3. 按 **T** 测试连接和空间。回到模型列表选择检查点，核对最终目录后按 **Y** 加入下载队列。按 **J** 查看进度和历史。

## SOP Prompts

在能访问本机终端的 AI 助手里打开仓库目录，按场景复制下面任意一段。尚未克隆时，把仓库的 HTTPS 克隆地址和目标目录附在第一段前。不要把密码、动态验证码、私钥或 COS 密钥发到对话里。

### 首次安装并验证登录、训练历史和 COS

如果已有个人配置，可以附上本机文件路径。只测试已配置好的副本时，直接复制即可。

```text
请帮我安装或检查 Training Queue，验证登录、训练历史和 COS 产出能否读取。全程不要提交训练。

1. 已在仓库中就使用当前副本。若我给了克隆地址，请克隆到指定的新目录，保留已有目录。先读 README.md 和 AGENTS.md，检查 Python 3.10+、Bash 和 Git。首次使用运行 ./queue --init。
2. 保留已有配置。若我提供了个人 JSON 和登录模板，把它们分别安装为 config/training_watch.local.json 和 config/.env，权限设为 600。仅可替换初始化生成且未经修改的本地示例 JSON。不要修改公共模板、提交个人配置或回显凭据。
3. 根据 README 核对平台与认证中心地址、资源组、镜像、GPU、挂载和 COS 访问方式。按使用场景列出缺少的字段、填写位置和获取方式。不要猜测地址或索取明文密码、验证码和密钥。未填训练资源时仍可单独验证登录和历史。
4. 执行 ./queue --list 和 ./queue --offline。若工作清单为空，可用 ./queue --tasks examples/training_tasks.example.json --offline 测试示例，不要把示例加进工作清单。
5. 已确认两个平台地址且有登录条件时，执行 ./queue --history。只统计运行与排队数量、历史总数和各状态数量。需要我交互登录时，让我在本机终端完成。登录失败不要反复重试。
6. 若已配置 COS，独立执行 printf 'q\n' | ./queue --outputs，读取首页后退出。区分目录为空、读取失败和未配置。首页最多显示 20 项，不要将首页条数当成总数。
7. 再执行 ./queue --list，核对前后清单。分别汇报安装、登录、历史、COS 的通过项、失败原因或未测原因，以及下一步。隐藏账号、地址、桶名、任务名和日志正文。

安装和配置后只做只读检查。不要运行无参数的 ./queue、执行训练脚本、在线预检、确认任务、启动自动补位或操作 COS 文件的上传、删除和下载。不要打断现有会话。某一项失败时继续完成其他独立检查。
```

### 将已有启动脚本登记到待确认

替换开头两行。以 `tasks/train.sh` 为例，第二行只填 `train.sh`。若脚本在子目录，如 `jobs/train.sh`，还要检查 `script_mounts` 中的路径是否同步更新。

```text
任务名 = my-first-run
脚本相对路径 = train.sh

请按本仓库 AGENTS.md 和 README.md 把上述任务加入「待确认」，只做离线核验。
1. 在仓库根目录执行 ./queue --list，检查「待提交」和「待确认」两栏。若已有同名同脚本任务，保留状态和位置，直接核验。若同名但脚本不同，先告知我，不要覆盖。
2. 确认脚本在 tasks/ 下，按脚本解释器用 bash -n 或 sh -n 做语法检查。缺失或检查失败时先报告，禁止执行脚本。
3. 只在名称未占用且检查通过时执行 ./queue --add "任务名" "@脚本相对路径"。将引号内的内容替换为开头的实际值，保留 @，不带 tasks/ 前缀。
4. 用 ./queue --inspect "任务名"、./queue --offline 和 ./queue --list 核验。检查任务只出现一次，核对分栏、节点数、GPU 数、代码和数据挂载、读写权限、输出目录与归档设置。对照脚本实际使用的路径，指出缺失的挂载、未替换的示例值和无法离线验证的事项。
5. 简要报告核验结果和是否提交。不要登录、读取凭据、打开交互菜单、执行 --check、--confirm、--submit 或开启自动补位。
```

## 常见问题

| 现象 | 优先检查 |
| --- | --- |
| 打开菜单一直是本地模式 | 检查 `learning_url` 和 `auth_url` 是否都已填写，是否改到了本地 JSON，修改后是否重启菜单 |
| 登录跳转不匹配或没有权限 | 核对认证中心的域名和端口，确认账号具备独立 COS 训练权限 |
| 离线通过，在线预检提示占位符 | 检查资源组、镜像和所有挂载，包括命中当前脚本的 `script_mounts` |
| 云端找不到代码或数据 | 对照 `--inspect` 的实际挂载，核对桶内目录、容器路径和脚本相对路径 |
| 已确认但没有提交 | 查看自动补位开关、账号占用、同名历史和巡检日志。确认任务本身不会开启补位 |
| 能查训练历史，不能浏览 COS | 单独检查 `OUTPUT` 挂载、执行主机上的 boto3、COS 凭据和目录权限 |

## 本地文件与隐私

Git 会忽略 `config/training_watch.local.json`、`config/.env`、`tasks/` 和 `.venv/`。公共模板和 `examples/` 会随仓库分发，请把自己的配置和启动脚本保存在本地文件中。请求记录、下载位置和历史保存在 `~/.local/state/training-queue/`。

运行 `./queue --help` 查看参数。更多快捷键、请求中断恢复、桥接下载和测试方法见[使用指南](docs/usage.md)。使用 AI 助手登记任务时可参考 [AGENTS.md](AGENTS.md)。
