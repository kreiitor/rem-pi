# REM for Pi

REM 帮 Pi 在新会话中找回既有项目结论、适用条件和核验方法。经历可追溯到 Pi 会话中的原始条目。记忆模型整理候选，用户审批后才用于后续会话。有新证据时可修订或撤回旧判断。

例如，项目把默认重试次数从 3 改为 8。启用[需要审批的项目探针](PROBES.md#首次测量与修订)后，REM 发现配置文件已变就会暂停引用 3。Pi 重新核验后，REM 提供带出处的修订草稿。你批准后，新会话才能引用 8。

## 安装到 Pi

需要 Pi CLI、Node.js 24 或更高版本、带 SQLite 的 Python 3.12 和 Git。Python 引擎只用标准库。请在需要记忆的项目根目录安装。

```sh
pi install git:github.com/kreiitor/rem-pi --local
pi
```

已有本地检出时，也可运行 `pi install ../rem-pi --local`，将相对路径换成实际位置。省略 `--local` 会安装到个人配置。Pi 提示信任项目时，请先核对项目来源。

Python 不在 PATH 上时，用 `REM_PYTHON` 指定解释器。默认数据库位于项目的 `.rem/`，请将它加入项目的 `.gitignore`，或用 `REM_DATA_DIR` 指向项目外的私有目录。

## 第一次生成记忆

可以先用 [Node 配置示例](PROBES.md#首次测量与修订) 试用。它使用 Pi 自带的 `bash` 工具和项目声明的命令，REM 无需额外的模型地址或密钥。运行 `/rem on`，再用 `/rem probes` 查看配置。初次测量、再次测量和审批均可追溯到实际会话。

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
2. 输入 `/rem distill`，从最近经历生成候选。用 `/rem draft draftN` 检查出处和范围，再用 `/rem approve draftN` 批准。
3. 同项目新开会话。用 `/rem recall <任务描述>` 预览命中。得到新观察后用 `/rem rewrite gmN` 提案并再次审批。

暂时不配置 API 时，可以手动 `/rem on`，用标识符和 BM25 召回已发布的记忆。要加入语义通道，填写 `REM_MEMORY_EMBED_BASE_URL` 与 `REM_MEMORY_EMBED_MODEL`，重开 Pi 后用 `/rem setup` 确认。在 `/rem recall <任务描述>` 可看到返回的卡片及命中通道。共用地址、模型授权及回退规则见 [参数表](GUIDE.md#安装后的参数)。

## 环境变化与跨会话整理

同一份配置里，改了日志开关是否还需要重测批次大小？如果你确认读取逻辑只依赖指定 JSON 字段，可以声明[字段和证据依赖](PROBES.md#字段和证据依赖)。REM 在 Pi 打开或编辑相关文件时重新判断哪些记录可以使用。对环境变量、服务状态等文件外条件，可要求每轮重新验证。REM 只给出建议，不会自动执行项目命令。

可以用 `REM_CONTEXT` 给经历绑定少量非敏感的环境标签。标签冲突时不召回旧结论，标签不全时只给复核提示。用 `/rem dream` 在本地比较已审批的通用记忆，查看疑似重复、读数冲突和范围差异。默认只预览，合并前先用 `/rem why` 核对双方证据。详见[环境与整理](GUIDE.md#环境与整理)。

## 使用指南

- [配置、审查、召回和集成接口](GUIDE.md)
- [可选的项目探针和 npm 解析检查](PROBES.md)
