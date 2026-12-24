# REM 项目探针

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
