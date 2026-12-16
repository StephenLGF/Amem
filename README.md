# LLM + 我的记忆 >= 我

**AMem 1.x** 是给多个 Agent 共用的本地记忆，不依赖 Elasticsearch。「我的记忆」不是模型记得我是谁，而是我做过什么、为什么这么决定、后来哪些做法被验证或推翻。

- **Codex 对话**：一次排查试过什么、排除了什么、最后为什么选这个方案。
- **飞书对话**：团队明确确认过的需求或决策。对话是来源，不能仅凭一段聊天认定结论正确。
- **代码、文档和日报**：某个版本实际实现了什么、设计依据是什么、今天交付了什么。

## 系统架构与数据流

```text
Codex 对话、飞书对话、代码、文档
  └─ 来源 Agent 选材并 ingest → 本地 Markdown 原文
       └─ distill → 片段 + 摘要 + 关键词 + 原文定位 ─┐
可直接核对的日报事件、资产和记录                    │
  └─ 带出处 submit → 本地事实记录 ──────────────────┤
                                                    ▼
                                      SQLite 本地证据检索（不需要 ES）
                                                    └─ CLI / MCP → Agent

任务压缩摘要、进展、阻塞、下一步
  └─ 兼容适配器 → 本机热库 → 按父任务 / 子任务 ID 读取
                      └─ 不自动写入长期知识
```

Markdown 保存原材料，索引用于快速定位证据，热库负责短期交接。这不是三套彼此同步的知识库。原始对话里一句「已经修好」先是**来源的说法**，不是修复完成的证明；只有证据能支持它时，才按能证明的范围使用。

## 事实和演变知识有什么区别？

| 类型 | 例子 | 怎么记录 |
| --- | --- | --- |
| **事实：当时发生了什么** | 「周一提交了变更 A」或「周二发布了需求文档第 2 版」。 | 记时间、对象和出处；可核对的日报和资产记录可以直接提交，不走知识认证。后来发现记录错了，可以纠正，但不能用今天的状态覆盖昨天发生的事。 |
| **演变知识：在什么条件下，规则是什么** | 「旧版缓存保留 24 小时，新版改为 7 天」。 | 保留各版本的结论、适用范围、来源及时间；有代码提交或正式文档证明变化时，连接前后版本。补录时间与实际变更时间分开。 |

同一条缓存规则，如果一份飞书对话说「准备改成 7 天」，它只证明有人提出过变化；如果代码提交显示配置已改，才说明该提交里的规则变了，也不等于已经部署。**能用可信转变节点解释前后差异，就记录演变；只有同一范围的多来源说法仍冲突，才用 `amem exam run` 核对。** 证据不足留待人工；认证只加分，不改变原文、来源可信分或存储位置。

## 各机制的职责

| 机制 | 怎么工作 |
| --- | --- |
| 采集 | 来源 Agent 选取有权共享、值得保留的材料，调用 `amem ingest`，注明项目和来源。AMem 脱敏后登记入队；不主动拉取群聊或会话历史。 |
| 提炼 | `distill` 用模型生成可回指原文的片段，附摘要、关键词、日期和出处。首次提炼记录来源可信度；提炼时间不同于事件发生或知识生效的时间。 |
| 检索 | Markdown 原文留在本机，可用 Obsidian 查看。SQLite 统一检索有原文依据的片段，提炼后就能搜，不等认证。`search` 不调用模型；`ask` 可以用模型综合回答。 |
| 演变与认证 | 有可信代码或正式文档证明前后变更，就记录演变。不明原因的多来源分歧才用 `amem exam run` 直接核对证据；不跑模型考试，认证只加分，不晋级。证据不足时保留分歧。 |
| 热上下文 | 启用兼容的任务适配器后，按父任务和子任务 ID 共享目标、阻塞和下一步。它只用于即时交接，不替代长期记忆，也不广播完整对话。 |

## 依赖与快速上手

macOS 和 Linux 使用 Python **3.9+**（含标准库 SQLite）和 Bash。Windows 原生使用 Python **3.11 或 3.13** 和下方 Windows 依赖。用 Git 获取源码。Obsidian 可选。只查已有证据不需要模型；提炼或生成综合回答需要能访问的 OpenAI 兼容模型。只有补读指定飞书／Lark 文档时，才需要已登录且有权限的 `lark-cli`。

### Windows 原生（PowerShell）

安装 Git 和 Python，确保终端能运行 `python`。无需 WSL 或 Git Bash 即可使用 CLI 和 MCP。首次安装建议使用独立虚拟环境。

```powershell
git clone --branch 1.0 https://github.com/StephenLGF/Amem.git
Set-Location Amem
python -m venv .venv
$env:AMEM_PYTHON = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $env:AMEM_PYTHON -m pip install -r requirements-windows.txt
$env:Path = "$PWD\bin;$env:Path"
amem.cmd --version
$env:AMEM_REPO = "$HOME\amem-demo"
amem.cmd status
```

以上环境变量仅影响当前终端。重新打开 PowerShell 时，在源码目录重新设置 `AMEM_PYTHON` 和 `Path`，试用库还需设置 `AMEM_REPO`。下文的 CLI 命令在 PowerShell 中可用 `amem.cmd` 调用。配置 MCP、访问权限和计划任务见 [Windows 使用说明](docs/windows.md)。

### macOS / Linux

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
