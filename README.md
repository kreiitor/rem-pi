# REM for Pi

REM 给 Pi 提供可追溯、可修订的跨会话项目记忆。它记录一次请求中发生的事情，把可能改变下次决定的经验交给你审批。没弄清的问题也能留给下一次会话。

例如，显式设置连接池大小为 8，验收通过。下次有人想删掉这行配置，得先知道不设置时会用多少。REM 可以留下这个问题和检查时机。拿到新证据后，再把读数和出处接回同一条记录。

## 安装到 Pi

需要 Pi CLI、Node.js 24 或更高版本、带 SQLite 的 Python 3.12 和 Git。Python 引擎只用标准库。请在需要记忆的项目根目录安装。

```sh
pi install git:github.com/kreiitor/rem-pi --local
pi
```

使用本地发行包时，解压后运行 `pi install ../rem-pi --local`，将相对路径换成含 `package.json` 的实际目录。Git 安装取远端版本。省略 `--local` 会安装到个人配置。Pi 提示信任项目时，请先核对项目来源。

Python 不在 PATH 上时，用 `REM_PYTHON` 指定解释器。默认数据库位于项目的 `.rem/`，请将它加入项目的 `.gitignore`，或用 `REM_DATA_DIR` 指向项目外的私有目录。

## 第一次生成记忆

在带会话文件的 Pi 里执行 `/rem on`，让 Pi 完成一次普通任务。随后逐行输入下面的命令，把示例编号换成实际返回的编号。这个过程无需配置记忆模型。

```text
/rem question 连接池大小 | 能否删除显式配置并保持现有行为 | 在写入配置前用干净进程检查默认值
/rem draft draft1
/rem approve draft1
/rem recall 连接池大小
```

新开会话后，如果 REM 没有自动启动，先输入 `/rem on`。`/rem recall` 用来预览，实际提问才会触发上下文注入。用 `/rem why gm1` 查出处，`/rem forget gm1` 撤回。如何接入已有只读工具，见[把问题留到下一次会话](GUIDE.md#把问题留到下一次会话)。

如需跟踪已知命令的结果和文件依赖，可以试用 [Node 配置示例](PROBES.md#首次测量与修订)。它使用 Pi 自带的 `bash` 工具和项目声明的命令。运行 `/rem probes` 查看配置。

## 从普通任务提取记忆

用已有的兼容 Chat Completions 服务即可。配置 API 后重开 Pi，执行 `/rem setup` 检查配置。下列例子假定用户已经启动本地服务，地址和模型名要填服务实际提供的值。

PowerShell

```powershell
$env:REM_MEMORY_BASE_URL = 'http://127.0.0.1:8080/v1'
$env:REM_MEMORY_MODEL = 'your-model-id'
pi
```

macOS 或 Linux 的 POSIX shell

```sh
export REM_MEMORY_BASE_URL='http://127.0.0.1:8080/v1'
export REM_MEMORY_MODEL='your-model-id'
pi
```

服务要求密钥时，在启动 Pi 的环境中设置 `REM_MEMORY_API_KEY`。远程服务使用 HTTPS，并通过 `REM_MEMORY_ALLOW_REMOTE=1` 明确授权。抽取和改写会发送经历摘录，语义检索和相关性筛选也可能自动发送任务文本及卡片摘要。获批卡片注入后会提供给 Pi 工作模型。请在授权前检查项目的数据边界。Pi 工作模型继续使用原有配置，REM 默认使用项目内的 SQLite。

1. 让 Pi 完成一次有工具结果的任务。带会话文件的 Pi 会自动保存经历。
2. 输入 `/rem distill`，从最近经历生成候选。`skipped` 会列出只保留经历的原因。用 `/rem draft draftN` 检查下次会影响的决定、证据和适用范围，再用 `/rem approve draftN` 批准。
3. 同项目新开会话。用 `/rem recall <任务描述>` 预览命中。得到新观察后用 `/rem rewrite gmN` 提案并再次审批。

暂时不配置 API 时，可以手动 `/rem on`，用标识符和 BM25 召回已发布的记忆。要加入语义通道，填写 `REM_MEMORY_EMBED_BASE_URL` 与 `REM_MEMORY_EMBED_MODEL`，重开 Pi 后用 `/rem setup` 确认。在 `/rem recall <任务描述>` 可看到返回的卡片及命中通道。共用地址、模型授权及回退规则见 [参数表](GUIDE.md#安装后的参数)。

## 环境变化与跨会话整理

同一份配置里，改了日志开关是否还需要重测批次大小？如果你确认读取逻辑只依赖指定 JSON 字段，可以声明[字段和证据依赖](PROBES.md#字段和证据依赖)。REM 在 Pi 打开或编辑相关文件时重新判断哪些记录可以使用。对环境变量、服务状态等文件外条件，可要求每轮重新验证。REM 只给出建议，不会自动执行项目命令。

可以用 `REM_CONTEXT` 给经历绑定少量非敏感的环境标签。标签冲突时不召回旧结论，标签不全时只给复核提示。用 `/rem dream` 在本地比较已审批的通用记忆，查看疑似重复、读数冲突和范围差异。默认只预览，合并前先用 `/rem why` 核对双方证据。详见[环境与整理](GUIDE.md#环境与整理)。

## 使用指南

- [配置、审查、召回和集成接口](GUIDE.md)
- [可选的项目探针和 npm 解析检查](PROBES.md)
