# 定时增量提炼与检索回归

由来源 Agent 使用 `amem ingest FILE --project PROJECT --agent AGENT` 主动提交。定时入口只处理已登记且仍待处理的 `sessions/inputs/`，跨天继续，完成后不重复；不会主动拉取其他 Agent 的历史，也不会处理旧归档。

在你的调度器中设置绝对路径 `AMEM_REPO`，然后运行源码中的 `automation/run-amem-maintenance.sh`。该入口使用已配置的 TB 和模型，新结果只进预备库。使用自己的调度配置和日志路径；先在测试库用一份合成输入验证，不要将真实资料、调度配置或日志提交到产品仓。

对已登记历史积压的容量感知维护，不再默认设置每日 12 份上限。每轮最多 4 份（`AMEM_BACKLOG_MAX_PER_RUN`），且受 TB 空闲槽位约束；默认并发最多 2（`AMEM_BACKLOG_MAX_CONCURRENCY`）。当天累计领取量只用于统计；如需主动限额，可显式设置 `AMEM_BACKLOG_MAX_PER_DAY`（非负整数），未设置或 `-1` 表示不设每日上限。失败退避、最大尝试次数和防重复领取不变。

检索回归是独立任务，从源码根目录运行：

```sh
python3 -m amem.self_exam check --memory-repo "$AMEM_REPO" \
  --queries /absolute/path/to/synthetic-queries.json \
  --baseline /absolute/path/to/synthetic-baseline.json
```

评测资料和基线须放在 Vault 之外。可先用 `run` 查看当前行为；只有主动选择基线并说明理由时才使用 `update-baseline --reason ...`。仓库不附个人 LaunchAgent、真实题库、回执和报告。本回归不调用模型，不是逐条候选考试，不触发正式晋级。
