# AllProtocol 架构现状拆解与后续方向

评估日期：2026-12-01。代码基线：`codex/performance-baseline` 工作区（`9b42f8c` + 69 项未提交改动）。
实测：`pytest tests/unit tests/integration -q` → **601 passed, 3 skipped, 166 s**。

本文是接手评估，回答三个问题：项目在做什么、结构上哪里不对、接下来往哪走。
与既有文档的关系：`architecture-review.md`（问题清单 A01–A11）和 `architecture-design.md`（目标契约）方向正确，本文不重复其设计，只补充**代码核对结果**、**它没有覆盖的弊端**，以及**对实施顺序的修正建议**。

---

## 1 结论先行

1. **项目是一个成熟度不低的垂直工具，不是原型。** 四协议双端、项目化持久化、故障注入、写入回读、报告导出都已落地，604 项自动化测试真实通过。代码质量问题不在"写得乱"，而在**职责放错了位置**。
2. **核心弊端只有一个根因：运行时状态的所有者是窗口，不是会话。** 采样、状态、日志、读写结果都挂在 `MainWindow` 上，用"是不是当前选中设备"分叉处理。趋势、录制、自动用例、异常取证四件规划中的功能，全部撞在这堵墙上。
3. **后续方向不是继续加协议，而是把"证据链"做成产品。** 现有差异化是"可交付的联调证据"（项目化配置 + 回读验证 + 报告），不是协议数量。先把运行内核搬出 UI，再做独立录制，最后才是用例与协议扩展。

---

## 2 项目在做什么

### 2.1 产品形态

Windows 桌面工业协议联调台，**双端同体**：

| 端 | 作用 | 关键能力 |
| --- | --- | --- |
| 客户端 | 连真实 PLC / 设备 | 多设备独立会话、点表轮询与订阅、写入回读验证、请求诊断、故障注入 |
| 服务端 | 模拟设备 / 从站 | 最多 64 个模拟服务、多 Unit ID 从站独立启停、场景联动（含 Python 扩展）、点位重置 |

协议：Modbus TCP、Siemens S7、Modbus RTU（预览）、Modbus RTU over TCP、OPC UA（预览）。
一个 `.allprotocol` 项目 = SQLite 文件，装设备、点表、模拟方案、工作区布局，可复制交接。

### 2.2 规模与健康度

| 指标 | 数值 | 判断 |
| --- | --- | --- |
| 源码 | 17 913 行（ui 8 209 / application 3 653 / adapters 3 432 / 根模块约 2 600） | UI 占比 46%，偏高 |
| 测试 | 11 159 行 / 604 项，601 通过 3 跳过 | 测试/源码比 0.62，**质量意识明显高于同规模个人项目** |
| 最大单文件 | `ui/main_window.py` 1 381 行 | 超标，且是状态中心 |
| 分层依赖 | `application` 不导入 `ui`（已核对） | 方向正确 |
| 分支 | 24 个 `codex/*` 分支 + 当前分支 69 项未提交改动 | **交接风险**，见 §4.5 |

测试通过这件事很重要：它意味着后面任何重构都有回归网兜底，**可以放心动结构**。

---

## 3 架构拆解

### 3.1 实际分层

```text
┌─ ui/ ────────────────────────────────────────────────┐
│ main_window(1381) project_window(586) role_window    │
│ point_table_pane(658) *_server_pane *_form io_bridge │
├─ 根模块（事实上的领域层，未命名）────────────────────┤
│ project.py storage.py point_tables.py reporting.py   │
│ database.py server_protocols.py bit_definitions.py   │
├─ application/ ───────────────────────────────────────┤
│ Session SessionManager scheduling sampling scenario  │
│ faults diagnostics server_session contracts          │
├─ adapters/ ──────────────────────────────────────────┤
│ modbus_tcp / modbus_rtu / s7 / opcua                 │
│ 每协议: client + server + model + server_model       │
└──────────────────────────────────────────────────────┘
```

三个结构性事实：

- **`application/` 是干净的**：`sampling.py` 明确标注 "Runtime samples independent of Qt"，`contracts.py` 全是 frozen dataclass。数据模型这一层做得好。
- **根模块是隐形的第四层**：`project/storage/point_tables` 承担领域职责，却和 `ui/` 平级躺在包根，且直接 import 四个协议的内部模型。没有边界，所以没有约束。
- **`storage.py` 依赖 Qt**（`QSaveFile` / `QLockFile`，第 13 行）。持久化用 Qt 的原子写不是错，错在它让"存储"无法脱离 GUI 测试与复用。

### 3.2 运行时数据流（关键）

```text
设备 ──► adapter ──► Session/Scheduler ──► emit(DeviceEvent)
                                              │
                                    Qt Signal（跨线程）
                                              ▼
                              MainWindow._handle_device_event
                                              │
                    ┌─────────────────────────┴──────────────────────────┐
              是当前设备                                           不是当前设备
                    │                                                   │
          self._handle_event(payload)                        store = self._samples_for(id)
          更新表格/详情/反馈                                    store.update(...) 仅存值
                    └─────────────────────────┬──────────────────────────┘
                                              ▼
                                    self._refresh()  重算全部界面
```

`main_window.py:1077–1145` 就是这段分叉。含义很重：**未选中设备的采样只是被"存起来"，选中设备的采样才走完整链路**。同一份数据有两条处理路径，任何新功能必须同时改两处，否则行为随"用户当前点开了哪个设备"而变。

### 3.3 状态所有权现状

`MainWindow.__init__`（`main_window.py:196–211`）一次性持有 8 个按 `device_id` 索引的平行字典：

| 字段 | 内容 | 应该属于 |
| --- | --- | --- |
| `_device_states` | SessionState 快照 | RuntimeProjection |
| `_sample_stores` | SampleStore 实例 | RuntimeProjection |
| `_sample_definitions` | 点位定义缓存 | RuntimeProjection |
| `_last_reads` / `_quick_values` | 最近读取结果 | RuntimeProjection |
| `_device_tokens` / `_retired_tokens` | 代次令牌 | RuntimeProjection |
| `_device_errors` / `_connection_configs` | 错误与连接配置 | RuntimeProjection |
| `_all_entries` | 日志环形缓冲 | 日志 writer |

`SampleStore` 本身写得很好（Qt 无关、有代次、有质量状态），**问题不在模型，在所有者**：它是被窗口 `new` 出来的，生命周期跟着界面走。

---

## 4 弊端

分级依据：**是否阻断后续规划功能**。P1 = 不修就无法做趋势/录制/用例；P2 = 抬高扩展成本；P3 = 工程卫生。

### 4.1 P1 阻断级

**B1 · 运行时状态被 UI 拥有（A01，实际影响大于原描述）**
证据：`main_window.py:196–211`、`1077–1145`、`347–355`。
后果：录制、趋势、用例、取证四个功能都必须依赖窗口存在；切换设备会改变数据处理路径；任何后台消费者只能反向驱动 UI 或复制这套字典。**这是所有后续工作的总闸门。**

**B2 · 操作结果被压成 `bool`（A04）**
证据：`session.py:453/458` 返回 `False`，`464` `await waiter`，`505–507` `waiter.set_result(successful)`，`533` `successful = entry.error is None`。
后果：三个不同事实被折叠——传输成功、设备应答、回读一致。写入应答了但回读不一致时，返回值仍是 `True`。自动联调无法建立在布尔值上，也无法区分"未发送/未知/已拒绝"。

**B3 · 提交边界不返回句柄（A03）**
证据：`io_bridge.py:46–51`，`submit()` 创建 Future 后只挂错误回调就返回 `None`；`_stopping` 时 `operation.close()` 静默丢弃。
后果：调用方无法区分"被拒绝"、"排队中"、"执行失败"。关闭流程中提交的请求会消失得无影无踪。

**B4 · 客户端日志在 GUI 线程同步写 SQLite（A02）**
证据：`main_window.py:1019–1032` → `LocalHistory.append_entry` → `database.connect`（busy timeout 5 s）。
后果：锁竞争时界面卡死最长 5 秒。**关键对照**：服务端已经做了 50 ms 批量 writer（`server_io_bridge.py`），说明修复模式在仓库里已有现成实现，只是没有回灌到客户端。这类"同一问题两套答案"是判断架构债的强信号。

### 4.2 P2 扩展成本级

**B5 · 持久化是四协议模型的并集**
证据：`storage.py:15–21` 直接 import Modbus/S7/RTU/UA 的 `model` 与 `server_model`；`point_tables.py:25–27` 硬编码 `MODBUS_TARGET_TYPES`，`45–55` 的 `target_protocol()` 是 if/elif 链，`72–98` 的 `decode_target()` 再分支一次，`279–306` CSV 按 OPC UA 分两套列。
后果：新增一个协议要动 `project.py`、`point_tables.py`、`storage.py`、`server_protocols.py`、`__main__.py`、表单、pane 至少 7 处，且没有任何机制保证不漏。这就是 A07，比文档描述更严重——不是"判别分散"，而是**没有判别，只有重复**。

**B6 · 项目版本号由"特性是否存在"推导**
证据：`project.py:175`
```python
"schema_version": 9 if extensions else 8 if project.simulators is not None else 7 if bits else 6 if recovery else 5 if ua else 4
```
后果：版本是写入时算出来的，不是声明出来的。两个特性组合时取最大值，语义丢失；"旧程序拒绝新语义"这条兼容性承诺无法从代码推理，只能靠人记。每加一个特性，这条表达式就再长一层。

**B7 · 两个外壳、一套会话**
证据：`MainWindow` 用 `_managed`（195）和 `_project_mode`（213）两个布尔在同一份代码里分叉出三种运行形态（本地单设备 / 项目内嵌 / 工作区）；`ProjectWindow` 另起一套导航、报告、关闭逻辑（`_capture_report:529`、`request_close:544`）。
后果：UI 层最贵的耦合。同一个"连接设备并采样"的意图有三种入口，改一处必须验证三处。

**B8 · 没有统一的关闭协议（A05）**
证据：`io_bridge.py:60–62` `join()` 无超时 `thread.join()`；`project_window.py:544` 自己一套；`server_io_bridge._cleanup` 又一套。
后果：第三方库不配合取消时，窗口关不掉，用户只能杀进程。对工业现场是硬伤（可能丢未落盘证据）。

**B9 · 系统里没有"证据"这个概念**
证据：日志是 500 条环形 + 5 MiB 轮换（`application/journal.py`）；报告从 UI 缓存抓取（`project_window.py:529`）。
后果：趋势、录制、用例、取证都需要"缺口（Gap）+ 序列水位 + 完整性边界"，当前模型里一个都没有。轮换即丢失，且丢失不留痕迹。这是 B1 之后的第二大缺口。

**B10 · UI 文件规模与协议差异复制**
证据：`main_window.py` 1 381、`point_table_pane.py` 658、`project_window.py` 586；每个协议一份表单（`modbus_tcp_form` 178 / `s7_form` 158 / `modbus_rtu_form` 94 / `opcua_form` 318）和一份 pane。
后果：协议差异被复制到 UI，而不是由数据驱动表单。第 5 个协议会带来第 5 份表单 + 第 5 份 pane。

### 4.3 P3 工程卫生

**B11 · 文档状态三套口径并存（A11）**
`development-state.md` 停在 11-15 的交接记录；README 已到项目 v10；`requirements/README.md` 又有一套状态表。三者互相矛盾，接手者极易误判基线。**本次评估就踩过这个坑。**

**B12 · 架构设计成果没有进 git**
`git status` 显示 `docs/architecture-review.md`、`docs/architecture-design.md`、`docs/development-roadmap.md`、`docs/compatibility-baseline.md`、`benchmarks/` 全部为**未跟踪（??）**，同时当前分支有 69 项改动、47 个文件、-913 行。设计文档只存在于磁盘上，一次误操作就没了。

**B13 · 分支债**
24 个 `codex/*` 分支，多为一次性验收检查点。合并后未清理，`git log` 与 `git branch` 已经无法反映当前真实状态。

---

## 5 后续方向

### 5.1 判断

原计划 S0→S7 共 46–71 人日、单人 10–15 周，方向对但**顺序可以更狠一点**：S0 的完整性能基线（GUI 交互测量、10 分钟×3 次重复）投入产出比低于直接做 S1。建议把 S0 缩到"够用即止"，把省下的时间全部压到运行内核。

**明确不做**（至少现在）：云同步、网关转发、多用户协作、脚本沙箱化。`scenario_sdk` 已经诚实声明"检查进程不是沙箱"，不要把它扩展成运行期任意 Python 回调。这些方向会摧毁单人维护的可行性。

### 5.2 三个阶段

**阶段 A · 运行内核搬家（重构，不加功能，2–3 周）**

目标：**不创建任何窗口也能完成 连接 → 采样 → 写入 → 回读 → 断线 → 关闭**。

| 动作 | 落点 | 验收 |
| --- | --- | --- |
| 抽 `application/runtime/projection.py` | 接收 B1 的 8 个字典 | 无 Qt 环境跑通全流程；切换设备不改变处理路径 |
| `OperationResult` 替 `bool` | `session.py`，保留旧入口 | 应答成功但回读不一致 → 步骤判失败 |
| `submit()` 返回句柄 | `io_bridge.py` | 拒绝/取消/异常三种终态可观察 |
| 客户端日志后台 writer | 复用 `server_io_bridge` 模式 | 锁库时界面仍可操作 |
| 统一关闭协调器 | 一个 deadline，分阶段 | 慢关闭有明确结论，不静默成功 |

完成后 `main_window.py` 应从 1 381 行降到 800 行左右，且只做"订阅快照 + 渲染"。

> **执行结果（2026-12-01，已落地）**：五项全部完成，测试 601 → 627 通过、3 跳过。
>
> - `application/projection.py`（296 行）接管了 9 个 `device_id` 字典，不只是 8 个；`_handle_device_event` 收敛成"先 apply 到投影，再按 `outcome.bound` 决定是否驱动控件"，双路径消失。11 个投影契约测试。
> - `OperationResult` 保留原 `successful` 位，另开 `answered / accepted / verified` 三层。**上面那条验收写错了**：本仓库目前没有"业务断言"这一层，所以没有凭空造，只把已有的写入应答与回读一致救回来。
> - `submit()` 返回 Future 或 None，新增 submitted/dropped 计数。
> - `ui/journal_writer.py` 用有界队列 + worker 线程替代 GUI 线程同步写库；清空日志前先 flush，避免排队中的追加把刚删的记录写回去。
> - 关闭收敛为 `MainWindow._begin_shutdown()` 单一幂等入口，`_io_stopped` 关闭 writer 并统计 `shutdown_losses`。
> - **行数预期不成立**：`main_window.py` 1 381 → 1 402。字典搬走了，但换成了访问器与关闭逻辑。真正的收益是所有权与单一路径，不是行数——把行数当验收指标会误导后续排期。
> - 顺带修掉一个既有缺陷：并发首建 SQLite 文件时 Windows 上会有一个连接拿到只读句柄，并发首写静默丢记录（详见 `9b38947`）。另修掉一个既有 flake（关闭测试只等单侧 bridge）。
> - 两处刻意保留的不对称（代码里已标 `TODO(kernel)`）：绑定设备的 `SampleStore` 代次仍由 `PointTablePane` 推进（它消费 dirty 集合）；`_last_read` 仍是窗口工作副本。


**阶段 B · 证据链（产品分水岭，4–6 周）**

独立录制文件（`.aprecord`，SQLite）→ 实时趋势 → 离线查询 → CSV 导出 → 报告接入区间与水位。
这是 R14 / R15 / R17 三份需求的共同地基，也是产品从"调试工具"变成"可交付证据工具"的那一步。
必须带的语义：Gap（缺口原因、范围、计数是否已知）、producer + epoch + sequence、配置修订分段、崩溃后 `interrupted` 标记。**没有 Gap 的录制是假证据。**

**阶段 C · 扩展与规模化（并行推进）**

1. `ProtocolDefinition` 纯数据注册（连接配置编解码、目标编解码、能力、地址身份、范围计算）——一次消掉 B5/B10，把四协议从 `storage/point_tables/project` 里抽出来。
2. 用例执行器（R15）与触发取证（R17）建立在阶段 A/B 之上。
3. 新协议（R19）放到最后：**每加一个协议都在放大 B5，先还债再加。**

### 5.3 与既有路线图的关系

| 原计划 | 建议 | 理由 |
| --- | --- | --- |
| S0 完整基线 | 缩到 B1–B6 已有原始数据，补 GUI 交互测量即可 | 已有 benchmarks 与 performance-results，够定初始边界 |
| S1 运行核心 | **提前且加大投入** | 唯一能同时解锁四个功能的工作 |
| S2 日志与关闭 | 并入阶段 A | 与 S1 同源，分开做会改两遍 |
| S3 趋势录制 | 阶段 B，不变 | 依赖 S1/S2，顺序正确 |
| S4 模板与协议注册 | 阶段 C 第 1 项 | 独立可插入，但应在 B5 真正开始痛之前做 |
| S5/S6 用例与取证 | 阶段 C 第 2 项 | 依赖 B |
| S7 发布与现场验收 | **提前，与 A/B 并行** | 预览标签是商业风险，不是技术债 |

---

## 6 接手第一周的具体动作

1. **先救文档**：把未跟踪的 `docs/architecture-*.md`、`development-roadmap.md`、`benchmarks/`、`performance-results/` 提交进 git（单独一个 `docs:` 提交）。设计成果不在版本库里，是当前最大的单点风险。
2. **理清 69 项未提交改动**：确认是 S0 基线（有 `schedule_metrics.py`、`compatibility-baseline.md`、benchmarks 佐证，判断为合理）还是混入了别的东西；该提交的提交，该丢的丢。**在干净工作区上做重构，否则回退无从下手。**
3. **收口文档口径**：`development-state.md` 重写为"当前状态"，历史交接记录移入 `docs/archive/`；`requirements/README.md` 只留一张状态表。
4. **加 import 方向检查**（pytest 里一条测试即可）：新增核心模块禁止导入 `PySide6`、`sqlite3`、具体 adapter。让架构约束从"文档承诺"变成"测试失败"。
5. **动手做 B1**：`RuntimeProjection` 落地，先只迁采样与状态，日志和写入结果后迁。一步一测，604 项回归是安全网。
6. **同步推进现场验收**：R11（RTU 实机）、R12（厂商 OPC UA 设备）、24 小时稳定性。这三项不阻塞代码，但阻塞"能不能对外说支持"。

---

## 7 怎么判断重构成功了

不看代码行数，看这四个可执行的判定：

1. 一个 pytest 用例，**不 import PySide6**，完成 连接本机模拟端 → 采样 → 写值 → 回读 → 断线 → 关闭，并断言每一步的类型化结果。
2. 删除/新增一个设备时，另一个设备的采样曲线**不出现断点**（证明状态不再跟着 UI 生命周期）。
3. 数据库加锁 5 秒的情况下，界面仍能响应点击与关闭。
4. 录制文件在进程被 kill 后重开，能明确回答"丢了哪段、丢了多少、计数是否已知"。

这四条过了，阶段 A 才算完成；在此之前，不要开始做趋势图。
