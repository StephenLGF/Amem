# LLM + 我的记忆 >= 我

**AMem 1.x** 是给多个 Agent 共用的本地记忆，不依赖 Elasticsearch。「我的记忆」不是模型记得我是谁，而是我做过什么、为什么这么决定、后来哪些做法被验证或推翻。

- **Codex 对话**：一次排查试过什么、排除了什么、最后为什么选这个方案。
- **飞书对话**：团队明确确认过的需求或决策。对话是来源，不能仅凭一段聊天认定结论正确。
- **代码、文档和日报**：某个版本实际实现了什么、设计依据是什么、今天交付了什么。

## 核心设计

| 机制 | 怎么工作 |
| --- | --- |
| 采集 | 来源 Agent 选取有权共享、值得保留的材料，调用 `amem ingest`，注明项目和来源。AMem 脱敏后登记入队；不主动拉取群聊或会话历史。 |
| 提炼 | `distill` 用模型生成可回指原文的片段，附摘要、关键词、日期和出处。首次提炼记录来源可信度；提炼时间不同于事件发生或知识生效的时间。 |
| 检索 | Markdown 原文留在本机，可用 Obsidian 查看。SQLite 统一检索有原文依据的片段，提炼后就能搜，不等认证。`search` 不调用模型；`ask` 可以用模型综合回答。 |
| 演变与认证 | 有可信代码或正式文档证明前后变更，就记录演变。不明原因的多来源分歧才用 `amem exam run` 直接核对证据；不跑模型考试，认证只加分，不晋级。证据不足时保留分歧。 |
| 热上下文 | 启用兼容的任务适配器后，按父任务和子任务 ID 共享目标、阻塞和下一步。它只用于即时交接，不替代长期记忆，也不广播完整对话。 |

## 依赖与快速上手

需要 Python **3.9+**（含标准库 SQLite）、Bash；用 Git 获取源码。Obsidian 可选。只查已有证据不需要模型；提炼或生成综合回答需要能访问的 OpenAI 兼容模型。只有补读指定飞书／Lark 文档时，才需要已登录且有权限的 `lark-cli`。

```sh
git clone --branch 1.0 https://github.com/StephenLGF/Amem.git
cd Amem
export PATH="$PWD/bin:$PATH"
amem --version
amem setup
amem ingest ./notes.md --project demo --agent codex
amem distill --project demo --limit 1
amem search "缓存" --scope memory --workspace demo --json
amem ask "缓存失效后怎么排查？" --project demo --llm
```

将 `notes.md` 换成有权提交的本地材料，搜索词换成材料里的词。默认知识库是 `~/agent-memory`；可用 `AMEM_REPO` 指定独立试用目录。要登记结构化事实或补充人工确认，用 `amem submit --file 记录.json`。

Agent 客户端可挂载 stdio MCP：命令填本机 `amem` 的绝对路径，参数填 `["mcp"]`。找证据用 `memory_search`，需要综合回答用 `memory_query`。

进一步阅读：[来源评分和演变](docs/source-trust-evolution.md) · [指定文档与代码补证](docs/active-acquisition.md) · [定时提炼与回归](docs/scheduling.md) · [1.1.0 发布说明](docs/release-1.1.0.md)
