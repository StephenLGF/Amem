# AMem 1.1.0

- `distill` 首次记录来源版本可信分、来源日期与 UTC 提炼时间；Git 证据独立记录提交版本及时间。
- 可信变更按演变处理；待解分歧按明确证据无模型认证，认证仅加分，不自动晋级。
- 原生 TB 父子任务可以显式启用共用内存热上下文；复用压缩摘要和原生回执，使用稳定的父任务 ID。

本版不依赖 Elasticsearch。

参见 [来源决策](source-trust-evolution.md) 与 [热上下文](hot-context.md)。
