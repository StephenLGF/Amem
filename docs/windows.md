# Windows 原生运行 AMem

按 [README](../README.md) 在本机 NTFS 用户目录安装。CLI 可用 `bin\amem.cmd`，指定解释器的环境变量为 `AMEM_PYTHON`，未指定时使用 PATH 中的 `python`。下列命令在源码根目录的 PowerShell 中执行，假设已经安装虚拟环境。

## 本地试用

```powershell
$env:AMEM_PYTHON = (Resolve-Path .\.venv\Scripts\python.exe).Path
$env:AMEM_REPO = "$HOME\amem-demo"
"测试中文材料" | Set-Content -Encoding utf8 .\sample.md
.\bin\amem.cmd ingest .\sample.md --agent codex --project demo --json
.\bin\amem.cmd distill list --pending --project demo
.\bin\amem.cmd search "测试" --workspace demo --json
```

收录成功后先进入提炼队列。要运行模型提炼，请先用 `amem.cmd setup llm` 配置模型，再运行 `amem.cmd distill --project demo --limit 1`。只有使用本机 ES 时才需要 `amem.cmd setup es`。默认知识库为用户目录下的 `agent-memory`。

## MCP

使用虚拟环境的 Python 直接启动脚本，避免客户端需要解析批处理文件。按实际安装目录替换全部路径。CLI 和 MCP 使用相同的 AMEM_REPO。

```json
{
  "mcpServers": {
    "amem": {
      "command": "C:\\Tools\\Amem\\.venv\\Scripts\\python.exe",
      "args": ["-I", "-X", "utf8", "C:\\Tools\\Amem\\bin\\amem_windows.py", "mcp"],
      "env": {"AMEM_REPO": "C:\\Users\\me\\amem-demo"}
    }
  }
}
```

## 文件权限与后台任务

- 用同一个普通用户运行安装、配置和后台任务。pywin32 用于设置和检查本机 Windows ACL。私有目录由程序首次创建，已有目录若授权给其他主体会被拒绝。不要预先创建凭据目录或授予 Everyone 权限。模型配置在 `%USERPROFILE%\.config\amem`，ES 配置在 `%USERPROFILE%\.local\share\amem-es`，私有查询记录在 `%USERPROFILE%\.amem-query-history`。
- 归档和提炼状态写入 `%LOCALAPPDATA%\amem`。如需定时执行，在 Windows 任务计划程序中使用当前用户，新建任务，程序填虚拟环境中 python.exe 的绝对路径，参数填 `-I -X utf8 "C:\Tools\Amem\bin\amem_windows.py" autosync`。归档会读取本机支持的对话记录，所需的 zstandard 已列入依赖。提炼任务将最后的参数换为 `maintenance`，会按配置调用模型。任务进程不会继承其他终端的临时变量，请确认目标知识库和工具 PATH。
- 需要 Git 写入守卫时安装 Git for Windows。Git 钩子使用 Git 附带的 shell。TB、模型、飞书客户端和 Elasticsearch 需各自安装或配置，基础本地试用无需启动它们。

## 热上下文

在 PowerShell 中使用单独的本机私有目录。让程序创建最后一级目录，以便设置访问控制列表。

```powershell
.\bin\amem.cmd hot --directory "$env:LOCALAPPDATA\amem\hot" serve --workspace "$PWD"
```

另一个终端在同一工作区使用相同解释器，运行以下命令读取已发布的任务。

```powershell
.\bin\amem.cmd hot --directory "$env:LOCALAPPDATA\amem\hot" read --workspace "$PWD" --task-id demo
```

Python 缺少 Unix socket 时，Windows 使用仅绑定 127.0.0.1 的临时端口。客户端先校验服务身份，再提交工作区和任务信息。端口与凭据保存在私有目录中，不能共享给其他账户。可通过 CLI 或 `amem.hot_context.request` 对接。仅支持 Unix socket 的外部 TB 适配器需要同步适配。
