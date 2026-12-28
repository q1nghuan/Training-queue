# Training Queue

克隆后按下面四步开始使用。前两步只需做一次。

## 1. 初始化

需要 macOS 或 Linux、Bash 和 Python 3.10+。若已在仓库根目录，可跳过第一行。

```bash
cd Training-queue
./queue --init
pwd
```

初始化会安装依赖并生成本地配置和空队列。记下 `pwd` 输出的绝对路径，第 4 步会用到。

## 2. 填写个人配置

编辑 `config/training_watch.local.json`。**只查训练历史时，填好两个平台地址即可。** 要提交训练，还需替换 `REPLACE_` 占位符和 `demo/` 示例路径。

- 填写[训练平台和认证中心地址](docs/usage.md#平台和认证中心地址)，分别对应 `learning_url` 和 `auth_url`。
- 配置[训练资源和镜像](docs/usage.md#资源与镜像)，包括资源组 ID、GPU 型号和数量、训练镜像。
- 配置 [COS 挂载](docs/usage.md#代码和数据挂载)，填写桶名、地域以及代码、数据和输出目录。

登录时可以直接输入账号和密码。若想在本机记住账号，先创建 `config/.env`。

```bash
cp -n config/.env.example config/.env
chmod 600 config/.env
```

用编辑器填写 `config/.env`。密码留空时每次登录会提示输入，填入后会以明文保存在本机。

```dotenv
LEARNING_USERNAME=你的账号
LEARNING_PASSWORD=
```

## 3. 启动队列

```bash
./queue
```

按提示登录，在全屏主菜单按 **R** 查看训练历史。需要浏览 COS 产出或下载模型时，参照 [COS 与 SSH 配置](docs/usage.md#可选的-cos-与-ssh)。

<a name="sop-prompts"></a>

## 4. 日常使用 AI 登记任务

把 `<队列目录>` 换成第 1 步得到的路径。以后让 AI 写训练脚本时，附上这一句话即可。

```text
写完训练脚本后，阅读 <队列目录>/AGENTS.md，按照 SOP 将新任务添加到本地训练队列。
```

AI 会把任务加入「待确认」并做离线检查。按 **T** 查看任务，选中「待确认」里的新任务，核对后按 **C** 确认。

准备提交时，按 **Esc** 返回主菜单，按 **P** 启动自动补位。**如果补位已开启，确认后的任务可能在下一轮提交。**

[详细使用指南](docs/usage.md) · [常见问题](docs/usage.md#常见问题) · [AI 操作 SOP](AGENTS.md)
