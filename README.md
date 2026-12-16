# LLM + 我的记忆 >= 我

**AMem** 是给多个 Agent 共用的本地记忆。这里的「我的记忆」，不是模型记得我是谁，而是我做过什么、为什么这么决定、后来哪些做法被验证或推翻。例如：

- **Codex 对话**：一次排查试过哪些方案，最后为什么选其中一个。
- **飞书对话**：团队确认过的需求、决策和待办；聊天记录是线索，不自动当成已验证的结论。
- **代码、文档和日报**：某个版本真正实现了什么、设计依据是什么、当天交付了什么。

来源 Agent 只提交有权共享、值得保留的片段；AMem 不自动拉取群聊或会话历史。模型可以换，这些经验、决定和证据不用从头讲。

**长期知识**用来查规则、决策和证据；**热上下文**用来交接正在进行的工作。

原文留在本机 Markdown 知识库，可用 Obsidian 浏览。搜索结果带出处。配置同机 Elasticsearch 后，ES 保存可搜索的摘要、关键词和证据片段，不保存完整对话。

## 系统架构与数据流

```text
Codex 对话、飞书对话、代码、文档
  └─ 来源 Agent 选材并 ingest → 本地 Markdown 原文
       └─ distill → 片段 + 摘要 + 关键词 + 原文定位 ─┐
可直接核对的日报事件、资产和记录                    │
  └─ 带出处 submit → 本地事实记录 ──────────────────┤
                                                    ▼
                                      统一证据检索（本地 SQLite，可选同机 ES）
                                                    └─ CLI / MCP → Agent

任务压缩摘要、进展、阻塞、下一步
  └─ 兼容适配器 → 本机热库 → 按父任务 / 子任务 ID 读取
                      └─ 不自动写入长期知识
```

Markdown 保存原材料，索引用于快速定位证据，热库负责短期交接。ES 只保存检索所需的片段和元数据，不保存完整对话。原始对话里一句「已经修好」先是**来源的说法**，不是修复完成的证明；只有证据能支持它时，才按能证明的范围使用。

## 事实和演变知识有什么区别？

| 类型 | 例子 | 怎么记录 |
| --- | --- | --- |
| **事实：当时发生了什么** | 「周一提交了变更 A」或「周二发布了需求文档第 2 版」。 | 记时间、对象和出处；可核对的日报和资产记录可以直接提交，不走知识认证。后来发现记录错了，可以纠正，但不能用今天的状态覆盖昨天发生的事。 |
| **演变知识：在什么条件下，规则是什么** | 「旧版缓存保留 24 小时，新版改为 7 天」。 | 保留各版本的结论、适用范围、来源及时间；有代码提交或正式文档证明变化时，连接前后版本。补录时间与实际变更时间分开。 |

同一条缓存规则，如果一份飞书对话说「准备改成 7 天」，它只证明有人提出过变化；如果代码提交显示配置已改，才说明该提交里的规则变了，也不等于已经部署。**能用可信转变节点解释前后差异，就记录演变；只有同一范围的多来源说法仍冲突，才用 `amem certify run` 核对。** 证据不足留待人工；认证只加分，不改变原文、来源可信分或存储位置。

## 各机制的职责

| 机制 | 怎么工作 |
| --- | --- |
| 采集 | 来源 Agent 调用 `amem ingest` 交原始材料，注明项目和来源 Agent。AMem 脱敏、登记来源并排队；接收回执只表示收到。AMem 不定时拉群聊或会话历史。 |
| 提炼 | `distill` 用 AMem 配置的模型，把材料切成可回指原文的片段，附摘要、关键词、项目和原文定位。首次提炼按来源版本记录可信基础分，分别记录来源日期、提炼时间；有可信版本证据时另记变更时间或版本。 |
| 检索 | 原文可核对的片段提炼完即可检索，不需要先认证。2.x 可把片段增量写到同一个 ES 索引；ES 不可用时回退本地检索。`search` 用于快速找证据，不调用模型；`ask` 可用模型综合回答。 |
| 演变与认证 | 「旧版本怎么做」和「新版本怎么做」可以同时成立。可信代码或正式文档能解释前后变化时，记录转变节点，不当作冲突。多来源在同一范围内仍有分歧时，`certify` 直接按可信证据核对，不跑模型考试；证据不足留待人工。认证只在同一匹配层内加分，不搬库，不改变来源分。 |
| 热上下文 | 启用兼容的任务适配器后，复用已有的上下文压缩和任务回执，按稳定的 `parent_task_id`、`task_id` 交接。子任务读取父任务共享的目标和约束，父任务读取子任务主动共享的进展、阻塞和下一步。不向兄弟任务广播完整对话，也不把热上下文自动转存长期知识。 |

例如，Codex 可以把一次排查交给 AMem 提炼，下次 Claude 用关键词找到那段证据。与此同时，另一个子 Agent 接手未完任务时，可以直接读交接快照，不必等这段对话提炼或认证。热层与长期提炼互不阻塞。

## 依赖

| 要用什么 | 需要什么 |
| --- | --- |
| 本地 CLI、Markdown 库、SQLite 检索与 stdio MCP | macOS／Linux 用 Python **3.9+**（含 SQLite）和 Bash。Windows 原生用 Python **3.11 或 3.13** 和下方 Windows 依赖。用 Git 获取源码。Obsidian 可选。 |
| 提炼或让 `ask` 综合回答 | 可访问的 OpenAI 兼容模型服务。只做已有证据的关键词查询，不必配置模型。 |
| ES 检索加速 | 同机 Elasticsearch，已验证 8.19 系列。可选；不安装 ES 仍能本地检索。普通远程 ES 地址不在本机配置入口范围内。 |
| 父子任务交接 | 兼容的热上下文适配器，同一台 macOS／Linux／Windows 电脑、同一白名单工作区、显式启用。Windows 适配器需支持本机握手，见 [Windows 使用说明](docs/windows.md)。它不是同系统账户下互不信任进程的隔离机制。 |
| 缺证时读指定飞书／Lark 文档 | 仅使用该功能时需要已登录且有权访问对应文档的 `lark-cli`；不会用来扫群。 |

## 快速上手

### 1. 运行 CLI

#### Windows 原生（PowerShell）

安装 Git 和 Python，确保终端能运行 `python`。无需 WSL 或 Git Bash 即可使用 CLI 和 MCP。首次安装建议使用独立虚拟环境。

```powershell
git clone https://github.com/StephenLGF/Amem.git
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

#### macOS / Linux

```sh
git clone https://github.com/StephenLGF/Amem.git
cd Amem
export PATH="$PWD/bin:$PATH"
amem --version
```

默认知识库是 `~/agent-memory`，与源码仓库分开。想先试用，可设置 `export AMEM_REPO="$HOME/amem-demo"`；临时库不会继承默认库的本机 ES 私有配置。

### 2. 交材料、提炼和检索

```sh
amem setup llm                       # 使用 AMem 模型提炼时配置一次
amem ingest ./notes.md --project demo --agent codex
amem distill list --pending --project demo
amem distill --project demo --limit 1
amem search "缓存" --scope memory --workspace demo --limit 5 --json
amem ask "缓存失效后怎么排查？" --project demo --llm
```

把 `notes.md` 换成有权提交的本地 Markdown；查询词换成材料里的词。Agent 日常先用 `search`，需要整理多条证据再用 `ask`。`submit` 用于带证据的结构化记录或补充人工确认，不用它上传整段原文。

### 3. 按需接 ES 或 MCP

- **ES**：使用默认知识库时执行 `amem setup es`（也可在 `amem setup` 选 2），输入同机 URL、用户名和密码。密码不回显，设置不联网；用 `amem index status` 查看状态，首次建立索引或补写用 `amem index sync`。不用 ES 可跳过。
- **MCP**：将客户端的 stdio 命令指定为本机 `amem` 的绝对路径，参数填 `["mcp"]`。Agent 优先调用 `memory_search`；需要综合回答才用 `memory_query`。CLI 和 MCP 应指向同一套安装，见[客户端配置与权限](docs/user-guide.md#mcp-客户端)。
- **热库**：接入兼容的任务适配器后可显式启用，复用已有压缩与回执，不额外跑模型。未结束的交接可跨天；结束记录默认保留 24 小时，服务重启可从本机快照恢复。没有父任务 ID 的流水线步骤不会被自动归到同一父任务。

## 进一步阅读

- 设计：[提炼与证据切片](docs/distill-logic.md) · [ES 检索](docs/search-v2.md) · [可信评分、演变与认证](docs/source-trust-evolution.md)
- 使用与运维：[完整使用手册](docs/user-guide.md) · [定时任务与检索回归](docs/scheduling.md) · [定点补证](docs/active-acquisition.md)
- 版本：[2.1.1](docs/release-2.1.1.md) · [2.1.0](docs/release-2.1.0.md) · [不依赖 ES 的 1.x](https://github.com/StephenLGF/Amem/tree/1.0)
