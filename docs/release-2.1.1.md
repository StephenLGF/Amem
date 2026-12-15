# AMem 2.1.1

- 可核验的日常和历史提炼证据直接增量入 ES，不再依赖晋级。认证只加同层分，旧迁移入口默认关闭。
- `amem setup` 菜单或 `amem setup es` 可配置同机 ES URL、用户名和隐藏输入的密码，设置不联网。
- `amem certify` 是日常认证入口，`exam` 保留兼容；旧群聊采集 CLI 已移除，指定文档只读不变。
- 升级保留原有本机 ES 配置和数据库。ES 写入失败可用 `amem index sync` 重试。
