# 执行计划索引

本索引按主题记录负责人可审阅的执行计划。各主题路线图注明执行顺序、外部依赖和验收证据。

| 主题 | 状态（2026-12-26） | 依赖与入口 |
| --- | --- | --- |
| [Obsidian 同步部署](obsidian-sync-deploy/README.md) | 需求 v1.4 为验收基线。[设计 v1.5](../2026-12-04-obsidian-sync-deploy-design.md) 已记录同一台 Mac 上两个测试库的 Gate 0 四项通过。隔离环境按要求保留运行，清理须另行确认。 | [模型执行 v1.7](obsidian-sync-deploy/2026-12-05-01-agent-implementation.md) · [人工操作 v1.7](obsidian-sync-deploy/2026-12-05-02-human-operations.md)。五库隔离演练、云服务配置、生产部署及跨设备验收仍待完成。 |
| [同步部署增量 03 · 公网 IPv4 HTTPS 与证书运维](obsidian-sync-deploy/2026-12-26-03-ip-https.md) | v1.0 任务 1～6 已获批准并于 2026-12-26 完成离线开发、文档同步与离线测试；任务 7 实机交接未授权、未执行，自然续期未验证。 | 复用 [原路线图](obsidian-sync-deploy/README.md) A2、A4～A7 和 H2～H4。实机操作须另行授权目标主机与窗口后执行任务 7，自然续期单独验收。 |
