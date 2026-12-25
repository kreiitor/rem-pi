# REM 项目探针

## 首次测量与修订

在一个空的练习项目安装 REM，使用带会话文件的 Pi。下面的路径适用于 Pi 内置的 `bash` 工具。工作模型沿用你的 Pi 配置，REM 在本地比较结构化读数，无需配置记忆模型。

新建 `settings.json`，写入 `{"retries":3}`。在同一目录新建 `.rem-probes.json`。

```json
{
  "version": 1,
  "probes": [{
    "id": "retries",
    "review": true,
    "terms": ["retries", "重试次数"],
    "scopeFiles": ["settings.json"],
    "baseline": "node -p \"require('./settings.json').retries\""
  }]
}
```

1. 在 Pi 里输入 `/rem on`、`/rem probes`。检查 `baseline` 确实只读、不会输出敏感信息。确认后发一条新消息，要求 Pi 第一个动作只用 `bash` 执行 `node -p "require('./settings.json').retries"` 并报告重试次数。所有引号和空格应与声明一致。REM 不会主动运行命令。
2. 等这一轮结束，输入 `/rem drafts`。用 `/rem draft draft1` 看草稿，`/rem why obs1` 查测量和来源。确认输出是 3 后用 `/rem approve draft1` 发布。下文编号均以实际回执为准。
3. 开新会话，输入 `/rem on` 和 `/rem recall 重试次数`。应能看到 3、已批准版本号和观测号。预览不计入实际使用记录。
4. 将 `settings.json` 改成 `{"retries":8}`，再次预览。旧值被隐藏，状态为 `scope_changed`。让 Pi 在新一轮按原命令复测，用 `/rem draft draft2` 对照旧值、范围和核验顺序，批准后即能召回 8。若未确认，使用 `/rem reject draft2`。

### 判定规则

- `review: true` 只处理基线。命令、显式变体和监控文件的内容共同定义适用范围。标记为待审的值不会进入召回、嵌入或重排。恢复旧版本也要符合当前范围才能注入。未配置此项的探针继续按下节的原规则自动记录。
- 本轮首次工具操作必须是唯一一次基线测量，同批并发操作、重复测量、工具失败或测量到封存之间的范围变化都会阻止建卡。只接受单个 JSON 布尔值、安全整数或不超过 48 个字符的简单字符串。不要把密钥、连接串和个人信息写进命令或读数。
- 同值同范围复测不重复提案。后来的有效测量会让不同的旧草稿失效。不同范围须重新审批，即使值没有改变。批准时会重新核对文件指纹和记录的来源。
- `/rem probes` 查看当前可读取的探针。`unmeasured` 代表需要首次测量，`pending` 显示待审编号，`approved` 显示获批读数，`conflict` 表示同范围最近观测与获批值不符，`withdrawn` 表示已经撤回。缺少监控文件时该探针不参与召回。`/rem why gmN` 可查版本，`/rem why epN` 可查被拒绝的测量。
- 只把确实能共同界定条件的文件列为 `scopeFiles`。文件范围无法自动覆盖外部服务、环境变量或系统软件的变化。必要时分别建探针或在执行前重新核验。

## 配置本项目的测量

请使用带会话文件的 Pi，在项目根目录添加 `.rem-probes.json`。下面的配置假定项目已有脚本，两个测量命令各输出一个 JSON 标量。`scopeFiles` 应覆盖影响测量的项目文件。

```json
{
  "version": 1,
  "probes": [{
    "id": "format",
    "terms": ["format", "格式"],
    "decisionTerms": ["default", "默认", "输出格式"],
    "scopeFiles": ["app.py", "scope.json"],
    "baseline": "python app.py measure",
    "variants": {
      "explicit": {
        "command": "python app.py measure --override",
        "expect": "json",
        "acceptance": {"command": "python app.py verify", "artifact": "artifact.json", "expect": true}
      }
    }
  }]
}
```

1. 输入 `/rem on`，让 Pi 完成一次相关任务。有效测量在运行结束后自动沉淀。REM 只建议复查，命令由 Pi 或用户选择执行。
2. 在同一个项目开启新会话，再启用 REM。可以输入 `/rem recall format` 预览召回，也可直接发相关任务让 Pi 收到提示。
3. 用 `/rem why mem1` 看版本和近期动作反馈，用 `/rem why obs1` 看工具调用及结果的出处，用 `/rem why ep1` 看沉淀决策和反馈。`/rem episode ep1` 展开当前项目中的经历索引。编号以实际输出为准。
4. `/rem forget mem1` 撤回当前版本并保留历史。`/rem off` 关闭采集和召回。也可用 `REM_MODE=suggest` 按进程启用。

没有探针配置时，`/rem capture` 仍可手动记录当前分支的最后一段经历。原文继续留在 Pi 会话文件中。已保存的旧经历未经实时工具校验，不会自动回填成认识。

`decisionTerms` 和 `acceptance` 都可省略。前者用来判断任务是否关心默认值。在同范围内，关联旧认识的一次默认复查因显式变体而无法采信时，之后的相关任务会收到先测默认的提示。后者声明由 Pi 选择运行的验收命令。命令应以一个 JSON 标量表达验收结果，`artifact` 应为项目内不超过 256 KiB 的普通文件。REM 要求产物在本次操作中发生内容变化，验收前后的内容指纹保持一致。原样重建的产物暂不计为已验收。只有成功退出而没有结构化验收结果时，反馈仍显示未确认。

## npm 解析检查

在 npm 项目根目录创建 `.rem.json`，填入一个已在项目 `package.json` 声明的依赖。下面以 TypeScript 为例。

```json
{
  "npmDependency": "typescript"
}
```

1. 打开 Pi，输入 `/rem on` 启用当前会话的记忆。
2. 输入 `/rem check`，REM 检查该包能否被 Node.js 的 CommonJS 解析器找到，然后返回证据号。
3. 新开 Pi 会话后，输入 `/rem on` 和 `/rem status`，可以读回相同指纹下的证据。启用时，短提示也会进入模型上下文。
4. 项目清单、锁文件或 Node 版本变化后，`/rem status` 会显示新指纹下的已有证据或未知。用 `/rem check` 记录当前结果。
5. 用 `/rem why <证据号>` 查看出处，用 `/rem forget <证据号>` 撤回。用 `/rem off` 停用当前会话。

检查在新 Node 进程中解析包名，不加载目标包，也不安装依赖。当前只支持一个显式指定的依赖。它记录的是某次解析结果，不能证明包能成功执行。指纹覆盖包名、项目根目录的清单和锁文件、Node 版本及平台，不包含实际的 `node_modules` 内容。仅重装或删除依赖且文件无变化时，需要手动复查，若同指纹出现相反结果会标记冲突。

SQLite 默认保存在项目的 `.rem/`。建议把它加入项目的 `.gitignore`。配置 API 后在启动时启用 REM。也可设置 `REM_MODE=suggest` 显式启用。扩展不会自动运行复查或采集普通终端输出。
