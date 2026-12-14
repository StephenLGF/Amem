# amem 写入锁

受管记忆文件（`MEMORY.md`、`learnings.md`、`docs/INDEX.md`、`docs/refs/*.md`、`daily/*.md`、`projects/**/*.md`）
只允许通过 amem CLI 写入。目的是避免 Agent 或人工直接改 Markdown 造成：
证据缺失、稳定 key 失效、`[key:...]` 元数据漂移、日报结构被破坏。

## 三层保证

| 层 | 实现 | 作用 |
|---|---|---|
| 基线 | `.amem/lock.json` 记录每个受管文件写完后的 sha256 / size / 时间 / 写入通道 | 判断当前内容是否等于 amem 写出的版本 |
| 提交 | `.git/hooks/pre-commit` 调用 `amem lock verify-staged`，比对暂存内容与基线 | 绕过 CLI 的改动无法进入 Git 历史 |
| 权限 | 受管文件常态 `0444`，amem 写入后由 `atomic_write_text` 统一回设 | 直接编辑被文件系统拦下 |

写入侧统一挂在 `amem.store.atomic_write_text`：所有落盘路径都会经过它，
写完自动 `record_write_for_path` 登记基线并回设只读；未上锁仓库（无 `.amem/lock.json`）保持原有行为。

## 只锁知识库，不锁程序代码

锁只作用于个人记忆库（默认 `~/agent-memory`），amem 自己的源码仓库（`~/.agents/memory-cli`）不受任何影响：

- 受管判定要求 `.md` 且落在知识路径（`daily/`、`projects/`、`docs/refs/`、`docs/INDEX.md`、`MEMORY.md`、`learnings.md`），
  `.py` / `.sh` / `.json` 等代码与配置永远不会进入基线，权限也保持 `0644`；
- `amem lock install/adopt` 检测到 amem 源码结构（`amem/__init__.py`、`amem/cli.py`、`bin/amem`）时直接报错拒绝，
  防止误把代码仓库当知识库锁上；
- 源码改动照常 `git` 提交，不需要、也不应该经过 `amem submit`。

## 命令

```sh
amem lock status       # 是否上锁、受管数、漂移/缺失/未登记/权限异常
amem lock check        # 校验磁盘与基线，失败退出码 1
amem lock install      # 以当前内容建基线 + 装 hook + 设只读（首次上锁）
amem lock adopt        # 重建基线（CLI 升级、迁移、git checkout 后修复权限）
amem lock allow PATH   # 显式放行一个手改过的受管文件
amem lock unlock       # 移除 hook 并恢复可写（--keep 保留基线）
amem lock verify-staged # 供 pre-commit 调用，默认取当前工作目录
```

## 绕过与边界

- `git commit --no-verify` 能跳过 hook，但基线仍不一致，`amem lock check` 会报漂移，需要 `adopt` 或 `allow` 收尾。
- `git checkout` / `git reset` 恢复文件会重置权限位（`0644`），`check` 报"权限可写"，`adopt` 可修复。
- 受管范围之外（`AGENTS.md`、`history/`、`tasks/`、`inbox/`、`knowledge/`）不受锁约束，可继续由脚本或人工维护。
- Hook 找不到 `amem` 时会直接失败而不是放行：优先用 `$HOME/.agents/memory-cli/bin/amem`，
  也可用 `AMEM_BIN=/path/to/amem` 指定。

## 测试

`tests/test_lock.py` 覆盖：受管路径判定、基线建立与只读、CLI 写入后校验通过、
手改检测与提交拦截、`allow` 放行、未上锁仓库透传、`unlock` 清理、CLI 子命令。

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_lock -v
```
