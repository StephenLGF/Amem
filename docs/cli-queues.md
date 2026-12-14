# 查看 AMem 队列

```sh
amem distill list --pending --project my-project --date 2026-12-14 --limit 20 --offset 0 --json
amem distill SOURCE_ID --json
amem exam list --project my-project --limit 20 --offset 0 --json
```

- `distill list` 默认列全部已登记原文，提炼结束不删除原文行；`--pending` 只列待提炼。按项目和登记日期过滤，JSON 分别返回 `source_total` 和 `pending`。每行的 `distill_count` 只计有本地完成回执的版本；部分处理、失败、重复回执不加次数。启用记账前的历史不倒推，当前这批用旧执行器的 TB 工作也不自动补入本账。
- `amem distill SOURCE_ID` 精确选择一个待处理来源；不用粘原文。同一原生会话即使跨日期归档也不换号；若队列有同 ID 的两个归档，先处理冲突，不调用模型。这个命令当前按原有流程产出预备库候选，不直接写 ES。
- `exam list` 默认列 `awaiting_exam`，可以用 `--status`、`--all` 或 `--include-promoted` 扩展范围。每页只核对数据库记录，不打开原文、不运行考试。列表能区分未考试、明确未通过、模型暂时失败待复核、回执失效及人工复核；`pass_recorded_unverified` 表示回执与当前登记一致，未在列表阶段核验原文，不能当作晋级许可。
- JSON 包含 `total`（匹配总数）、`count`（本页数量）、`has_more` 与 `offset`。下一页用当前 `offset + count`。`exam list --limit 0` 只取总数；有匹配项时 `has_more` 为真。两个命令均只读。
