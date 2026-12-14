# 跨 Agent 隔离验收与候选考试内测说明

本文说明候选知识从提交到正式检索、再到复考撤回的受控链路。这里的“晋级”只指提炼候选经考试后进入正式事实索引和受管 Markdown；人工核对过的日报事件、资产定位记录仍按原入口直写，不属于候选晋级。

## 结论与默认边界

- 已有端到端入口：`ingest → distill → exam run → exam promote → ask/search → exam recheck`。旧文档中“没有考试入口”“尚未接通逐候选考试”的描述已不再适用。
- **默认不自动晋级。** `ingest` 只登记原文，`distill` 默认 `staged`，`exam run`、`exam recheck`、`exam batch`、`ask` 和 MCP 查询都不自动写正式事实。
- 只有本机操作者显式执行 `amem exam promote ID`，或明确给 `amem exam batch` 加 `--auto-promote`，才会尝试晋级；两者都不能绕过最新有效回执、原文绑定、证据、冲突和路径安全门禁。
- MCP 不提供考试通过或正式晋级工具。来源 Agent 可以提交和查询，但不能凭 `memory_submit`、自报 `observed`、`commit=true`、`memory_promote` 或一次查询自行完成候选晋级。
- 本轮验收只用临时 Vault、真实 CLI/MCP 子进程和 `127.0.0.1` 假模型；没有读写生产库、修改本机配置或发起真实外部模型请求。

## 接口速查

以下命令都可显式传 `--memory-repo DIR`。`exam` 各命令支持 `--json`；失败时保留状态原因，考试失败、晋级拒绝、复考未通过或 batch 有未准入项时退出码为 1，不能把“进程启动了”当作通过。

| 操作 | 接口 | 写入与用途 |
| --- | --- | --- |
| 交原始文件 | `amem ingest FILE --project P --agent codex --json` | 脱敏后放入 `sessions/inputs/`，状态 `pending`，不写正式事实 |
| 提炼候选 | `amem distill --limit 1 --project P --json` | 调模型提炼，默认只写 `prepared_candidate`，`extracted=0` |
| 查候选 | `amem exam list --project P --json` | 只读；查看 `exam_eligible`、`review_reason`、最新回执和 `valid_pass` |
| 单条盲考 | `amem exam run ID --project P --json` | 命题、盲答、判卷三次独立调用；只追加私有 SQLite 回执，不晋级 |
| 查回执和审计 | `amem exam show ID --json` | 只读；查看候选、全部考试回执、晋级/撤回绑定及复考计划 |
| 显式晋级 | `amem exam promote ID --project P --operator 审核人 --json` | 事务内复验后写一条绑定事实及受管投影；`--operator` 只是审计标签，不是授权凭证 |
| 复考 | `amem exam recheck ID --project P --json` | 重新读取当前原文并考试；明确失败或原文变化只撤回该候选绑定的事实 |
| 限量考试 | `amem exam batch --limit 3 --project P --json` | 默认最多 3 条、上限 30 条，**不晋级**；`--auto-promote` 是单独显式选择 |
| 正式检索 | `amem ask "问题" --keywords "短 关键词" --project P --no-llm --json` | 只读；`--no-llm` 不产生模型结论，也不会开考或晋级 |
| MCP 提交 | `memory_submit`，参数同 `amem submit` JSON | `learn`、`remember`、`claim_kind=inferred` 进入人工复核候选；高优对话只优先排队提炼 |
| MCP 查询 | `memory_query`，建议内测先传 `use_model:false` | 正式证据优先；未过考参考必须标记 `verified=false`，查询本身不晋级 |

手动撤回没有单独的 `exam revoke` 子命令。正常回退使用 `exam recheck`：新的明确失败、证据失效或原文指纹变化会调用同一受控撤回接口，删除绑定事实、同步受管投影并追加审计。临时模型失败不会撤回既有事实，也不会冒充通过。

## 默认准入与人工复核策略

### 可以进入盲考的提炼候选

候选必须来自 `origin=distill`，处于可考试状态，并且候选、SQLite 来源登记和 Vault 内普通 Markdown 原文的项目、路径、指纹一致。引文必须逐字存在于当前原文，摘要中的数字、英文标识、方向和适用条件继续通过既有安全校验；考试和晋级时都会重验。

三次模型调用分别是：

1. **命题**：v2 从能唯一定位的完整原文断言生成一个谓词填空题。自动通过只覆盖明确支持的句式（如阶段/步骤数、仅适用环境以及有限单谓词句式）；不识别、存在歧义或缺少原文边界时留待复核。禁止复制候选或诱导自证。
2. **盲答**：只接收原文以及题目的 `id/question`，不接收候选摘要、标准答案、命题引文或评分上下文。
3. **判卷**：重新对照原文、标准答案、盲答和候选，模型判卷只能否决，不能覆盖本地闸门。程序还会对实际盲答、数值和单位、必要条件以及同一原文断言逐项作独立核对，才产生有效通过回执。

最新失败、候选内容变化、来源指纹变化或规则版本变化都会使旧通过回执失效。晋级事务还会复验冲突、重复事实和受管 Markdown；投影被手改、写入失败或写后复验失败时回滚，不应手工改库绕过。

### 以下情况必须人工处理

- `learn`、`remember`、带 `claim_kind=inferred` 的 `daily/doc`，以及模型或 TB 提交的结构化草稿：`origin=submission`，原因是 `submission_requires_manual_review`，不能直接走提炼候选考试晋级。
- `tasks/`、`evals/` 工作材料，以及缺引文、引文不在原文、项目不一致、状态不允许、来源缺失或指纹过期的候选。
- 符号链接、越出 Vault、非普通文件、路径不安全、编码异常或超过考试原文大小限制的来源。
- 冲突待复核、重复需复核、受管投影被手改或发布绑定不一致；这些结果不是“重试直到成功”的理由。
- 临时模型超时、传输失败或无效响应：考试记录失败；复考显示 `pending_review`，需要恢复模型后显式重试，不视为知识真伪结论。
- 高优对话：`priority=high` 必须附 `session` 证据，只让原始输入优先进入待提炼队列。可观察日报事件仍按原规则记录，但这不等于对话中的一般结论已晋级。

### 复考与计划任务

- `exam recheck ID` 每次都会取得新回执，不复用旧“通过”。明确失败时返回 `quarantined` 并只撤回该候选绑定的事实；其他同源事实不连带删除。
- `exam recheck ID --every 86400` 会先立即复考，再把这一项显式加入每 86400 秒复考计划；`--no-schedule` 停用该项计划。
- `amem exam batch --due-only --limit 3` 只处理已逐项登记且到期的计划，限量、可重入、不晋级，不扫描未登记的旧历史。
- 维护 worker 的复考默认关闭，只有部署者显式设置 `AMEM_CANDIDATE_RECHECK=1` 才启用。不要为内测打开该开关，也不要把 `self_exam` 检索回归当成候选考试或晋级审批。

## 模型成本与本地数据

| 操作 | 模型调用量 | 说明 |
| --- | --- | --- |
| `distill` | 每个原文分块 1 次 | 与分块大小和来源长度有关；失败重试策略由所用提炼后端决定 |
| `exam run` | 每个候选 3 次 | 命题、盲答、判卷；来源安全预检失败时为 0 次 |
| `exam recheck` | 通常每候选 3 次 | 原文失效时不调用模型；临时失败也只记录实际已执行阶段 |
| `exam batch --limit N` | 最多约 `3 × N` 次考试调用 | 不含此前的提炼费用；默认仍不晋级 |
| `ask --no-llm` / MCP `use_model:false` | 0 次 | 只读本地证据，不生成模型结论 |

考试单条原文上限为 2 MiB，每场 1 题。真实 token 数、时延和费用取决于模型服务与原文长度，本机 mock 不产生外部费用。回执会保留脱敏后的题干、答案和必要证据片段用于审计，但不是完整原文；临时试验仍应使用无敏感信息材料，并保护 `.amem/` 私有索引。

## 隔离临时试验与回退

最稳妥的自动验收是直接运行文末测试；它会自行创建临时 Vault 和本机 mock，不需要配置真实模型。手工试验时，应让 `HOME`、Vault 和模型地址都指向临时资源，避免继承生产配置：

```sh
export PATH="$PWD/bin:$PATH"
TRIAL_ROOT="$(mktemp -d)"
TRIAL_VAULT="$TRIAL_ROOT/vault"
mkdir -p "$TRIAL_ROOT/home"
export HOME="$TRIAL_ROOT/home"
export AMEM_REPO="$TRIAL_VAULT"
# 仅示例：必须是你自己启动、能按 AMem JSON 协议应答的本机测试服务。
export AMEM_LLM_BASE_URL="http://127.0.0.1:8765/v1"
export AMEM_LLM_MODEL="local-acceptance-mock"
unset AMEM_LLM_API_KEY MOARK_API_KEY AMEM_PUBLISH_MODE AMEM_CANDIDATE_RECHECK

printf '# 无害试验\n\n蓝莓缓存清理需要双人复核。\n' > "$TRIAL_ROOT/note.md"
amem ingest "$TRIAL_ROOT/note.md" --project trial --agent codex --json
amem distill --limit 1 --project trial --json
amem exam list --project trial --json
CID='从 exam list 输出复制的候选 ID'
amem exam run "$CID" --project trial --json
amem exam show "$CID" --json
# 确认回执、原文和操作者后，才执行这一步：
amem exam promote "$CID" --project trial --operator local-reviewer --json
amem ask '蓝莓缓存如何清理？' --keywords '蓝莓 缓存清理' --project trial --no-llm --json
```

`unset AMEM_PUBLISH_MODE` 是为了使用默认 `staged`，不要在内测设置 `direct`。以上模型地址只是本机占位，普通 echo 服务不能替代符合提炼、命题、盲答和判卷 schema 的假模型；可复用 `tests/test_exam_acceptance.py` 中的 `LoopbackExamModel`。

回退时不要用 SQL 或手删 Markdown：

```sh
# 立即重新考试；新的明确失败或证据变化会撤回绑定事实并审计。
amem exam recheck "$CID" --project trial --json
# 停用该候选的按期计划；此命令本身也会先立即复考。
amem exam recheck "$CID" --project trial --no-schedule --json
amem exam show "$CID" --json
```

临时模型故障导致的非零退出不是撤回命令，需排除故障后再复考。试验结束后停止占用该 Vault 的进程，确认 `TRIAL_ROOT` 确是本轮 `mktemp` 输出，再删除整个临时目录；不要对真实 `AMEM_REPO` 执行清理命令。

## 跨 Agent 接入注意

- 每个 Agent 的 CLI/MCP 都必须显式指向预期的绝对 Vault 路径。不同 Vault 之间不会共享候选、回执或正式事实；不要让客户端静默回退到默认 `~/agent-memory`。
- `agent`、`operator` 是审计标签，不是身份认证或操作系统隔离。真正的权限边界仍由本机账号、文件权限、客户端配置和 Vault 路径授权提供。
- 共享同一 Vault 不等于共享晋级权限。来源 Agent 只应调用提交/查询接口，由本机审核者检查 `exam show` 后执行 `promote`。
- `memory_query` 的 `repo/document` 只读补证仍需预授权精确路径或 URL；它不会把补证自动入库。内测优先省略这两项并传 `use_model:false`。

## 尚未实机联通与验收限制

- 本轮证明的是编排、隔离、门禁和撤回行为，不证明真实模型的命题质量、盲答能力、语义正确率、成本或延迟；真实外部模型未联通。
- 已验证真实 stdio MCP 子进程，但 Antigravity、Codex、Claude Code、DSH 等客户端的实机挂载、版本差异和权限配置未逐项联通。
- 未对真实共享生产 Vault 做多 Agent 并发写入或真实企业飞书/Lark 文档授权验收；不得据此宣称生产联调完成。
- 定时维护的实际 launchd/cron 部署未在本轮联通；默认关闭不变，旧历史不会自动纳入复考。

## 本轮可复现证据

测试文件：[`tests/test_exam_acceptance.py`](../tests/test_exam_acceptance.py)。在源码根目录执行：

```sh
/usr/bin/python3 -B -m unittest discover -s tests -p 'test_exam_acceptance.py'
```

发布回归覆盖 4 项 CLI/MCP 隔离场景：

1. 真实 CLI 完成 ingest、提炼、候选、三阶段盲考、显式晋级、正式检索，并在临时原文变化后复考撤回、确认正式证据消失；同时断言盲答问题项仅含 `id/question`，载荷没有候选摘要或标准答案字段。
2. 真实 MCP stdio 完成高优对话、推断提交和只读查询，确认正式事实为零、推断来源需要人工复核，且另一个 Agent 指向的独立 Vault 读不到前者证据。
3. 明确判卷失败使考试和晋级均返回失败，正式事实与发布绑定保持为零；随后 batch 即使通过也保持默认不晋级。

4. 模拟判卷给错答全通过，CLI 仍拒绝显式与批量晋级，正式事实、索引和投影不变。

这些测试不外推为真实模型或生产实机验收结论。程序仅核验受支持的句式，不能可靠识别跨段的旧规则与更正；审核者仍须核对证据的版本和上下文。
