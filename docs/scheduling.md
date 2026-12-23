# 定时增量提炼与检索回归

定时入口优先处理已登记的 `sessions/inputs/` 新资料。TB 空闲时继续处理已登记的历史积压。不会扫描未登记的旧档案或主动拉取其他 Agent 的历史。

在你的调度器中设置绝对路径 `AMEM_REPO`，然后运行源码中的 `automation/run-amem-maintenance.sh`。该入口使用已配置的 TB 和模型，新结果只进预备库。使用自己的调度配置和日志路径；先在测试库用一份合成输入验证，不要将真实资料、调度配置或日志提交到产品仓。

定时任务默认不限制每天或每次启动处理的总量。新资料一次读取全部待处理来源，最多并发 3 个。长文逐块保存断点，默认不限块数。历史队列每批按 TB 空闲槽位领取，默认批量 4（`AMEM_BACKLOG_MAX_PER_RUN`）、并发 2（`AMEM_BACKLOG_MAX_CONCURRENCY`）。每批后重新检查新资料和 TB 容量，直到没有可领取的记录或 TB 不再空闲。可显式设置 `AMEM_BACKLOG_MAX_PER_DAY` 限制历史每日领取量，未设置或 -1 表示不限。

历史失败队列 1、2 优先于普通历史。失败后同一轮不再次领取，历史重试还要等退避期。连续三次失败后进入 24 小时冷却，下一次到期调度自动再试，保留断点。升级前已失败且没有冷却时间的记录在首次调度时重新排队。

检索回归是独立任务，从源码根目录运行：

```sh
python3 -m amem.self_exam check --memory-repo "$AMEM_REPO" \
  --queries /absolute/path/to/synthetic-queries.json \
  --baseline /absolute/path/to/synthetic-baseline.json
```

评测资料和基线须放在 Vault 之外。可先用 `run` 查看当前行为；只有主动选择基线并说明理由时才使用 `update-baseline --reason ...`。仓库不附个人 LaunchAgent、真实题库、回执和报告。本回归不调用模型，不是逐条候选考试，不触发正式晋级。
