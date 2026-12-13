# Amem

Amem 是面向多个 AI Agent 的本地记忆工具。它把项目知识、文档索引和工作记录保存在独立的 Obsidian Markdown 仓库，并提供 CLI 和 stdio MCP 接口。

## 快速开始

CLI 使用 Bash 和 Python 3.9 或更新版本。核心命令只依赖 Python 标准库。

```sh
git clone https://github.com/StephenLGF/Amem.git
cd Amem
./bin/amem version
./bin/amem --help
```

记忆目录默认为 `~/agent-memory`。可以用 `AMEM_REPO` 或命令的 `--memory-repo` 指向独立目录。

```sh
./bin/amem daily log --project example --key release --title '完成发布检查'
./bin/amem docs search '发布'
./bin/amem search '发布' --scope daily
```

## 集成

- 运行 `./bin/amem mcp` 启动 stdio MCP 服务。各 Agent 可用同一个 `AMEM_REPO` 访问共享记忆。
- `./bin/amem history sync --help` 列出历史归档参数。可按来源选择 Antigravity、Codex、Claude、Cursor、DSH、OpenClaw 和 TB。私聊保存脱敏后的完整可见对话；不保存工具调用、工具输出或内部运行提示。OpenClaw 只读本机 SQLite 的临时一致性快照，不修改 Gateway 配置或状态。
- 飞书同步需要已配置的 `lark-cli`。先用 `./bin/amem feishu sync --help` 选择会话和时间范围。群聊保存文档/PR、需求/代码讨论、决策与必要上下文，过滤琐碎闲聊；全文写入 `inbox/feishu/`，日报只保留摘要。群聊到项目的映射可在本机配置的 `chat_projects` 中指定。
- 模型提炼和问答使用显式配置的 `AMEM_LLM_BASE_URL`、`AMEM_LLM_MODEL` 和可选的 `AMEM_LLM_API_KEY`。归档和本地检索可以独立运行。

## 测试

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests
```
