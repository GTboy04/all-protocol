# 历史设计归档

归档日期：2026-11-20。来源基线：`9b42f8c`。

[早期设计与原型压缩包](legacy-designs-20261120.zip)保存五个原文件、原型引用的图标副本及 `manifest.json`。这些资料已被当前操作指南、实现和后续架构设计替代，保留用于追溯。压缩包中的文档可能描述已取消的限制，不能作为当前功能依据。

| 原文件 | 归档原因 | 当前阅读入口 |
| --- | --- | --- |
| `docs/v1-development.md` | 2026-11-04 单活动连接的 V1 设计，多个“后续能力”现已交付 | [架构设计](../architecture-design.md)、[需求索引](../requirements/README.md) |
| `docs/v1-client-draft.html` | V1 客户端浏览器原型，使用静态示例数据 | [使用指南](../user-guide.md)、项目 README 截图 |
| `docs/modbus-tcp-server-design.md` | 开发前首版设计，单监听等范围已被多实例实现替代 | [多设备模拟](../multi-device-simulation.md)、[场景指南](../modbus-scenario-extensions.md) |
| `docs/modbus-tcp-server-draft.html` | 早期角色选择与服务端 HTML 原型 | [使用指南](../user-guide.md) |
| `docs/multi-protocol-server-design.md` | 双协议阶段的工作台设计，未覆盖当前四协议和多实例项目 | [多设备模拟](../multi-device-simulation.md)、[架构评审](../architecture-review.md) |

压缩包按原仓库路径保存文件，原文内容未修改。`manifest.json` 的 `files` 记录五份归档文档的原路径、字节数和 SHA256，`reference_assets` 记录仅复制的 `src/all_protocol/assets/app-icon.svg`，源码中的图标保留不动。归档时校验 ZIP CRC、逐文件哈希及原文件一致性后，才从活动目录移除原文档。

如需阅读原型，在一个新建的临时目录解压整个压缩包，再打开其中 `docs` 下的 HTML；压缩包内原型之间的相对链接保持可用。不要直接覆盖当前仓库来恢复旧设计。SHA256 可与 manifest 对照，确认文件完整性。

S7 协议实现设计、Windows UI 设计、场景扩展详细设计和所有需求验收记录仍有参考价值，本次不归档。后续归档继续采用“明确替代入口、列出文件、内容校验、更新链接”的方式，不按文件日期批量处理。
