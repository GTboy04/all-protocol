# AllProtocol 文档入口

更新日期：2026-12-02。

当前功能和操作以[项目 README](../README.md)与[使用指南](user-guide.md)为准。后续设计与当前已实现功能分开记录。

## 后续架构与开发

- [架构评审与整改决策](architecture-review.md)：代码依据、问题优先级和整改验收条件。
- [架构评估与阶段拆解](architecture-assessment-20261201.md)：接手时的现状判断、问题证据与阶段 A/B/C 顺序。
- [阶段 A 验收记录](stage-a-acceptance-20261201.md)：分层约束、回归、性能 A/B 与验收中修复的缺陷。
- [录制文件格式](recording-format.md)：独立录制文件的表结构、缺口语义与写入路径。
- [实时趋势](trends.md)：数据来源、容量、质量断线与降采样。
- [后续架构与详细设计](architecture-design.md)：线程、操作结果、采样、存储、证据和关闭协议。
- [后续开发与验收计划](development-roadmap.md)：实施依赖、任务、工作量、测试和发布门槛。
- [性能基线](performance-baseline.md)：S0 调度与日志指标、B1–B6 固定负载与原始测量方法。
- [格式兼容基线](compatibility-baseline.md)：v9/v10 项目及四协议方案、点表的往返矩阵。
- [需求与交付索引](requirements/README.md)：R1–R21 的功能范围和状态。
- [开发交接历史](development-state.md)：保留的阶段交接记录，当前入口见文件顶部。

## 使用与当前实现

- [使用指南](user-guide.md)。
- [多设备模拟](multi-device-simulation.md)。
- [场景扩展操作](modbus-scenario-extensions.md)、[场景扩展详细设计](modbus-scenario-extension-design.md)。
- [SQLite 存储](sqlite-storage.md)。
- [S7 客户端设计](s7-client-design.md)、[Windows UI 设计](windows-ui-design.md)：保留作为协议与界面实现参考。
- [RTU 交付](r11-modbus-rtu.md)、[OPC UA 交付](r12-opc-ua.md)、[运行恢复交付](r13-runtime-reliability.md)。

## 历史归档

[归档清单与恢复方法](archive/README.md)列出已由当前指南替代的早期设计与 HTML 原型。历史文档可能描述旧版限制，不用于判断当前功能。需求验收记录、当前实现参考、图片与正在使用的设计文件继续保留。
