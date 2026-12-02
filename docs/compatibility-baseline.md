# S0 格式兼容基线

2026-11-24。样例由 `9b42f8c` 的格式编解码路径生成，配置为全新构造的示例。它们使用本机回环地址、虚构标识和高位 COM 号，含中文、换行、Bit 定义和 UInt64 最大值。项目中没有真实设备信息、历史报文、证书材料或可执行扩展源码。

| 固定样例 | 读取与保存结果 |
| --- | --- |
| `project-v9.json`、`project-v9.allprotocol` | 两种容器均能读取并另存为 v9 SQLite。保留四协议设备与点表、稳定 ID、布局和顶层 Modbus TCP 固定值条件联动。 |
| `project-v10.json`、`project-v10.allprotocol` | 两种容器均能读取并另存为 v10 SQLite。保留四个显式模拟实例及其 ID、无条件规则和源点取值引用。两种项目的扩展校验摘要均保持一致。 |
| `*-plan.json` | 四协议方案解码后可借各自存储类写入 SQLite，重载后编码与样例一致。Modbus TCP 使用 v6 扩展，RTU 包含两个站号，UA 包含只读 UInt64 节点。 |
| `*-table.json`、`*-points.csv` | 四协议 JSON 导入绑定新设备并分配新点表和点位 ID，保留周期和过期配置。CSV 含 UTF-8 BOM、逗号、引号和多行说明。普通解析保留点位 ID，作为新点位导入时分配新 ID。 |

样例位于 `tests/fixtures/compatibility/`。项目另存后比较配置记录及解码语义，SQLite 页面排列不作为兼容契约。测试同时确认源文件未被改写。

```powershell
uv run --locked pytest tests/integration/test_compatibility_baseline.py -q
```

这些固定样例用于回归现有读取、校验和保存行为。UI 操作、损坏文件和早期格式的迁移场景继续由已有项目与点表测试覆盖。发布包打开样例的验证在 S7 执行。
