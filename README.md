# AMem 2.1.0 本地记忆

**本版更新：** [来源可信评分、演变节点与无模型分歧认证](docs/source-trust-evolution.md)；[TB 父子任务热上下文](docs/hot-context.md)。

Agent 给当前任务找资料，默认用 **`amem search`**；需要跨来源归纳并生成带引用的回答时，再用 `amem ask --llm`。

| 我要做什么 | 用哪个入口 |
| --- | --- |
| 按关键词查共享记忆（Agent 默认入口） | `amem search "关键词" --scope memory --workspace 项目 --limit 5 --json`；MCP 用 `memory_search` |
| 根据多条证据生成带引用的回答 | `amem ask "问题" --project 项目 --llm`；MCP 用 `memory_query` |
| 提交一条可独立理解的记录 | `amem submit --file 记录.json`，格式见 `amem submit --help` |
| 交一份尚未提炼的本地文件 | `amem ingest 文件 --project 项目 --agent 来源` |

## 本机使用

需要 Python 3.9 或更新版。下载或克隆代码后，在源码目录运行：

```sh
export PATH="$PWD/bin:$PATH"
export AMEM_REPO="$HOME/amem-vault"
amem --help
```

首次有效提交会创建所需的目录。把源码仓和知识库分开；不要把真实输入、密钥或本机配置提交到 Git。定时任务由部署者配置，见[定时提炼和检索回归](docs/scheduling.md)。

### 配置模型

`amem setup` 用于交互配置 LLM，可选 Moark 或其他 OpenAI 兼容服务（含本机服务）。输入 API Base URL、模型名和可选 API Key；密钥不回显，本机配置文件权限为 `0600`，不提交到 Git。已有配置默认保留，`AMEM_LLM_*` 环境变量优先。配置不会发起网络测试；自动化应通过密钥管理器注入环境变量，不要把密钥当命令参数。只使用本地查询时不必配置模型。

```sh
amem setup
amem setup --help
```

## Agent 先检索，再回答

`amem search` 不调用 LLM，也不需要配置模型。把当前任务转成辨识度高的短词或短语，例如模块名、行为、错误码；不要把整句自然语言直接当关键词。知道项目时，加 `--workspace` 限定范围。

```sh
amem search "检索回退" --scope memory --workspace memory-cli --limit 5 --json
```

- 先看 `entries[].entry`（摘要或摘录），引用前核对 `source` 和存在时的 `quote`。对索引结果，`retrieval: "elasticsearch"` 表示来自 ES；不要把搜索命中本身当作已认证或已过考。
- `--scope memory` 适合先查知识；要查归档原文，改用 `--scope history`。零命中先换词或调整范围；确实需要理解长问句、跨多条证据总结或出日报，再用 `amem ask --llm`。
- 临时或敏感查询传 `--no-history`，不记录检索词。

**2.0 的索引排序**：关键词精确命中 > 摘要命中 > 原文片段命中；同层按 ES 相关度排序，有当前有效考试回执的证据只在同层小幅加分。JSON 里的 `match_field` 说明命中哪一层（`keyword` / `summary` / `fragment`）；`certified` 不等于相关度。摘要和关键词命中时，也要看返回的原文片段是否足以回答眼下的问题。

`--date 2026-12-14`（MCP 的 `date`）按证据来源日期精确筛选，只适用于 `all` / `memory` 中已核验的知识；不会退回未按日期校验的原始笔记。ES 不可用时，已核验的本地证据仍按同样字段优先级检索，但没有 ES 相关度分。未认证预备片段自动写入 ES 是独立接入项。

## 内测快速上手（给来源 Agent）

1. 先确认你拿到的是用户授权、自己能解释来源的材料，并选对项目。文件进入共享库之前仍应删去凭据、私密信息和无关段落；不要提交整份原生聊天记录。
2. 由来源 Agent 主动提交，不让 AMem 回头拉取：

   ```sh
   amem ingest ./testrun-notes.md --project demo-project --agent codex
   amem status --pipeline --expected-agents codex --json
   ```

   将 `codex` 换为实际来源，例如 `claude`、`cursor`、`antigravity`、`dsh` 或 `tb`。接收回执表示文件已登记或此前已接收，不代表已提炼或已纳入正式知识。

3. 已经能写成一条独立记录时，用统一 JSON 入口。下面是沙盒演示；正常使用时替换为真实日期、稳定键和可复查的证据引用。把它保存为 `entry.json`，然后提交：

   ```json
   {
     "kind": "daily",
     "agent": "codex",
     "project": "demo-project",
     "key": "test-plan-smoke-2026-01-15",
     "date": "2026-01-15",
     "title": "核对测试计划列表刷新",
     "summary": "人工核对了本轮两条用例的刷新回执。",
     "status": "done",
     "evidence": [{"type": "file", "ref": "reports/test-plan-smoke.md"}]
   }
   ```

   ```sh
   amem submit --file ./entry.json --json
   ```

   部署内测前先让人查看原证据、日期、项目和结论，再提交可直接观察的记录。普通 Agent 的回复或字段不是人工确认。若结论还在推断阶段，设 `claim_kind: inferred`，或使用 `learn` / `remember` 送预备库。字段见 `amem submit --help`。同一条记录重交沿用稳定的 `key`，不要靠改键制造重复条目。

## 问答先看正式证据

`amem ask` 默认在已配置模型时让模型理解提问：它自行决定查哪些资料，给出带引用编号的结论；问题含糊、引用不足或证据不够时明确说「资料不足」，不编答案。未配置模型或加 `--no-llm` 时退回本地检索，此模式**只给证据、不生成结论**，输出会标 `evidence_only` 并写明「未生成结论」，别把证据列表当答案。

`amem ask` 和 `memory_query` 优先使用正式证据。没有匹配的正式证据时，可以返回有可核对来源的本地预备事实，标为 **未过考 · 预备库参考**。这是只读参考，不是正式结论；查询不会让候选晋级、入正式库或自动开考。

只查已由其他 Agent 提交的本地资料，不启用模型：

```sh
amem ask "测试计划详情为什么没有刷新？" --project demo-project --no-llm
```

MCP 传 use_model: false 可关闭模型；ask/chat 的 --llm 或 MCP use_model: true 让已配置模型归纳库内证据。缺证时，ask/chat 可用 --repo 指定本机 Git 根目录读取代码，或用 --doc 指定一篇飞书/Lark 需求或设计文档。MCP 的 repo/document 只能引用本机配置中预授权的精确路径/URL。两种补证都不自动写库，其原文或候选可由负责的 Agent 用 amem ingest/submit 显式提交后再提炼和验收。不会拉取群消息、历史、PR、卡片或任意网页，旧参数不能恢复该行为。直接找原文用 amem search 或 memory_search；命中不等于已过考。

问问题时最好带项目名、模块与可观察行为；如果长问句没有命中，缩短成辨识度高的词组后再核对原文：

```sh
amem ask "测试计划详情为什么没有刷新？" --project demo-project --keywords "测试计划 刷新" --no-llm
amem ask "刷新是在哪里触发的？" --project demo-project --no-llm --repo "$(pwd -P)"
# DOC_URL 由使用者先设为有权访问的那一篇飞书/Lark HTTPS 链接。
amem ask "需求规定何时刷新？" --project demo-project --no-llm --doc "${DOC_URL:?请先设置文档链接}"
```

`--repo` 示例须从要查的本机 Git 根目录运行；`--doc` 需要当前客户端已有访问权及可用的本机 `lark-cli`。二选一。显式文档补证仍会发起一次只读 Lark 请求，`--no-llm` 不是断网模式。

### MCP 客户端

以 stdio 启动 `amem mcp`。下面是常见客户端的配置形状，路径和 URL 都是占位值；不需要补证时，省略两项 `AMEM_QUERY_*` 授权。使用绝对可执行文件路径（若客户端 PATH 找得到 `amem`，也可用命令名）。

```json
{
  "mcpServers": {
    "amem": {
      "command": "/absolute/path/to/amem",
      "args": ["mcp"],
      "env": {
        "AMEM_REPO": "/absolute/path/to/memory-vault",
        "AMEM_QUERY_CODE_ROOTS": "/absolute/path/to/approved-git-root",
        "AMEM_QUERY_DOCUMENTS": "<exact-authorized-document-url>"
      }
    }
  }
}
```

按关键词检索优先用 `memory_search`，参数例：`{"query":"检索回退","scope":"memory","workspace":"memory-cli","limit":5}`，不调用模型。需要综合回答时用 `memory_query`，例如 `{"query":"为什么需要检索回退？","project":"memory-cli","use_model":true}`；仅在必要时额外传已授权的 `repo` 或 `document`，不要授权父目录、整站或通配 URL。多个 Git 根按系统路径分隔符连接，多个文档 URL 用空白分隔。结构化提交用 `memory_submit`，参数与 CLI JSON 同一套。MCP 不替代 Git 路径权限和文档客户端的授权。

## 提交和归档

- `submit` 用来交结构化记录。经人核对、有明确日期且可以直接观察的日报事件，以及可回查的资产定位事实（如文档的用途和位置），提交时附来源，经 AMem 校验格式与路由后直写。来源引用不等于证明其真伪，直写也不等于通过知识考试。
- 归纳、推断、预测，以及 `learn`、`remember` 所提交的知识，先进入预备库（日报或资产记录含推断时可标记 `claim_kind: inferred`）。新候选不会因认证加分自动晋级；现有正式记录不受影响。模型或 TB 送来的草稿默认也进同一个预备库；不能靠自报「已确认」绕过人工确认。
- `daily` 可传 `priority: high` 并附 `session` 证据，让原始对话优先进入待提炼队列；高优不是正式知识晋级。可观察日报事件仍按原规则记录，对话中的可复用结论先提炼；只有无法用可信转变解释的多来源分歧才做证据认证。
- `ingest` 面向 Agent 提交尚未提炼的本地原始文件：脱敏暂存、排到待提炼队列，不直接写成正式事实，也不会开考。日常无需手动跑后台归档。用 `amem distill list` 查看来源 ID，再用 `amem distill SOURCE_ID` 对单条来源执行提炼。详见[提炼逻辑](docs/distill-logic.md)。
- 提炼候选已有受控考试与晋级入口：`amem exam list/run/show/promote/recheck/batch`。考试默认只追加回执，只有显式 `exam promote` 或单独选择 `batch --auto-promote` 才可能写正式事实；查询命中、保存成功和运行检索评测都不是准入证明。详见 [记忆写入与验收](docs/memory-admission.md)。

### 候选考试与受控晋级（内测）

`distill` 默认 `staged`。默认 `exam run` 只做无模型证据排异。可信的代码或正式文档明确支持某个同范围结论时才给认证加分；找不到证据就留待人工，不自动晋级或写入正式索引。旧式模型考试与晋级作为迁移兼容入口，仅在明确设置 `AMEM_LEGACY_EXAM=1` 时使用。

```sh
amem exam list --project demo-project --json
amem exam run 候选ID --project demo-project --json
amem exam show 候选ID --json
amem exam promote 候选ID --project demo-project --operator local-reviewer --json
amem exam recheck 候选ID --project demo-project --json
```

所有 `exam` 命令支持 `--memory-repo` 和 `--json`，失败有状态原因和非零退出码。`batch` 默认限量且不晋级；按期复考须逐项 `--every` 登记，维护复考默认关闭。MCP 提交和查询不会自行晋级，`learn`、`remember`、推断性提交及工作材料仍需人工复核。隔离试验、模型成本、回退命令和未实机联通项见[跨 Agent 隔离验收与候选考试内测说明](docs/candidate-exam.md)。


## 检索历史（只在本机）

```sh
amem search history --limit 20
amem search history --project demo-project --limit 20 --json
amem search -- history
amem ask "一次性问题" --no-llm --no-history
```

从这一版开始，顶层 CLI `amem search` 和 `amem ask` 会记录成功执行的非空查询，含零命中。历史按 Vault 分开，只留最近 500 条，存放在本机用户私有状态目录而不进入 Vault/Git。记录只包含脱敏限长的查询、时间、项目短名、范围和命中数；明显包含路径或链接的查询整体隐藏。不保存答案、引文、命中文件路径或其他工具参数。MCP、交互式 `chat`、内部检索轮次和此前的查询不记录。

`amem search history` 只读，不运行检索或模型，也不为自身新增记录。可按项目显式导出 JSON 供后续整理提示词；历史不是正式知识，不会自动进索引或被送给模型。敏感查询请传 `--no-history`；设置 `AMEM_NO_SEARCH_HISTORY=1` 可停止后续记录，已有记录仍可查看。

## 定时提炼和固定检索回归

- 定时提炼只消费 `amem ingest` 等已登记在 `sessions/inputs/` 内的待处理来源，跨天仍待处理的会继续；已处理记录不会再次被同一定时任务提炼。已配置的 TB 后端负责提炼，结果进预备库，不自动入正式知识。无合格待处理输入时不发起 TB 工作。
- 定期 `self_exam` 目前只运行固定检索回归，检验已设定问题的证据检索行为；它不负责逐条审查新候选，不给候选判真实通过或触发晋级。用户仍可按既有授权显式运行维护命令，但定时工作不会自动拉历史、扫描旧档案或清理旧积压。

## 看每一步有没有跑

Agent 提交文件时带上 `--agent codex`（或设置 `AMEM_AGENT`）。例如：

```sh
amem ingest 对话.md --project demo-project --agent codex
amem status --pipeline --since 2026-12-14 --expected-agents codex,dsh --json
```

日志只保留时间、已知 Agent 标签、项目短名、来源散列、来源日期、后端、阶段和结果，不写原文、题干或答案。报表把没有观测到的预期 Agent 与明确耗时待处理的来源日期分开。没写日志不等于失败；历史队列快照是当前状态，旧数据不会伪造历史调用。

日报、资产直写使用 `admit` 记录；候选生成使用 `prepare`；只有存在未解释的多来源分歧时才需要证据认证。`exam run` 的回执只证明该次考试结果，不等于已晋级；正式写入以显式 `promote` 的结果和发布审计为准。定期 `self_exam` 日志仍是检索回归，不是候选正式过考或晋级。没有运行就没有结果；查预备库仍是只读。


## 内测已知限制

- 正式环境中其他 Agent 的实机提交回执、真实企业飞书/Lark 文档授权尚待联调。单条问题能用不代表整个客户端或企业权限已经打通；先用无敏感信息的单条样例验证。
- 自然中文长问句的召回还没有全面验证。优先带项目，并用短关键词或明确的证据链接复核；检索不到不代表没有这段历史。
- 旧历史库不会自动拉取；过去归档和老架构留下的内容可能有重复、陈旧或错项目，不承诺无噪。先核对来源和日期，不能把预备库参考当已过考答案。
- 候选考试和受控晋级接口已接通；本轮以临时 Vault、真实 CLI/MCP 子进程和本机 mock 验证了 3 项隔离验收。真实模型质量与成本、各 Agent 客户端实机挂载、生产共享库并发及定时复考部署仍未联通，不能把 mock 通过当作生产验收；固定检索回归也不是候选准入证明。

- 日报支持「今日日报」「今天的日报」和显式日期。带日期的技术问题仍走普通检索；可用 `amem ask '2026-01-15 日报' --no-llm` 明确日期。
