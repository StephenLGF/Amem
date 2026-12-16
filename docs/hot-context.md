# AMem 热上下文（本机、显式启用）

热上下文独立于 `ingest/distill/exam` 和长期检索。在一个本机用户账户下
启动一个共享服务，无需 Elasticsearch。Windows 原生步骤见 [Windows 热上下文](windows.md#热上下文)。下文说明 Linux/macOS 的 Unix socket，
目录必须归当前用户、权限为 0700。服务启动时固定唯一允许的工作区，并生成仅属主可读的凭证；直接 CLI 读写是这个用户的管理接口，不应直接交给互不信任的 Agent。目录用短路径避免 Unix socket 路径长度限制：

```sh
bin/amem hot --directory ~/.amem/hot serve --workspace "$PWD"
bin/amem hot --directory ~/.amem/hot read --workspace "$PWD" --task-id TB任务ID
```

从 AMem 的源码根运行以上命令；安装后可改用 `amem hot`。TB 需同时设置
`TB_AMEM_HOT_SOCKET`（目录中的 hot.sock）及
`TB_AMEM_HOT_WORKSPACE`（唯一允许的真实工作区绝对路径）。
复用 TB 现有父级上下文压缩结果，并沿用 TB 持久状态作为回执来源，不额外请求模型。
记录通过受限 Unix socket 在多进程间共享，同一系统用户是信任边界，
不能用于隔离同 UID 下不可信进程。TB 只接受经原生登记的同工作区父子关系，
父任务可见子任务状态/回执和主动共享的交接，不向兄弟节点广播子任务摘要。任务可以在已有 JSON 结果中附上 `"hot_handoff":{"done":"…","blocked":"…","next":"…"}`；桥只取这些字段，不传任意回复或原始日志。TB Worker 以原生任务记录校对缓存状态，不注入明显陈旧的回执。
活跃记录和仍被活跃子任务引用的父记录不按日期清空；
结束记录默认保留 24 小时。服务重启从私有本地恢复文件恢复。

独立的压缩提供方可通过 `publish` 从 stdin 交有界结构化摘要，需提供
workspace、task_id、可按字典序比较的 revision、status、context；子任务
必须对应已登记的 parent_task_id。这个入口面向拥有 socket 权限的可信提供方。
目前 TB 桥只挂已登记的原生父子任务；未配置父任务 ID 的 pipeline step
仍是独立任务，不会根据同名或同一 pipeline 猜父子关系。
