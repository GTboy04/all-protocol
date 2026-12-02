# S0 · 调度测量与本机性能基线

2026-11-24。S0 已交付调度埋点、服务日志计数、B1–B6 基准和[格式兼容样例](compatibility-baseline.md)。GUI 测量与标准时长验收待完成。

首轮执行证据见[2026-11-20 短测记录](performance-results/20261120-loopback-smoke.md)及其原始 JSON。
第二批见[服务端与存储故障短测](performance-results/20261120-server-smoke.md)。
第三批见[RTU 与 OPC UA 短测](performance-results/20261124-protocol-smoke.md)。

## 执行

从仓库根目录运行，不需要创建 MainWindow 或 QApplication：

```powershell
uv sync --locked --group dev
# 快速验证入口；短测结果不能作为发布性能结论
uv run --locked python -m benchmarks.run --warmup 0.2 --duration 5 --repeat 1 --output build/benchmarks/smoke.json
# 正式测量：每场景预热 120 秒，测量 600 秒，重复 3 次
uv run --locked python -m benchmarks.run --output build/benchmarks/full.json
# 只测指定场景，--case 可以重复
uv run --locked python -m benchmarks.run --case B1-5000 --case B3-slow-manual --output build/benchmarks/selected.json
```

输出必须使用新文件名，已有结果不会被覆盖。运行中逐次保存结果；中断或失败会记录状态，已完成的轮次保留。正式测量应关闭测试、构建等额外负载；不要同时运行 pytest 和基准。原始输出位于忽略提交的 `build/`，经审查的交付记录可另存 `docs/performance-results/`。

固定负载见 `benchmarks/workloads.json`：B1 为单设备 100/1000/5000 点，B2 为 4/16 台各 100 点，均为 1000 ms 周期。B3 在 4 台中仅对首台注入 1200 ms 延迟，同时每台插入手动写入；超时变体使用 200 ms 超时。手动任务完成后等待 300 ms 再提交，最多一项在途，不代表固定到达率压测。所有端点仅监听 `127.0.0.1`，原子申请临时端口。

## 时间边界

基准注入高精度单调时钟 `time.perf_counter`，时间戳单位为秒，差值摘要单位为毫秒。时间戳仅在本进程内有意义。

| 原始记录 | 定义 |
| --- | --- |
| `WorkTiming` | 手动任务入队或轮询轮次到期 → 选中 → 调度槽完成。选中等待包含此前批次耗时；多批次始终使用最初入队/到期时间，不把它解释成独立网络响应时间 |
| `ProtocolTiming` | 单次请求处理入口 → 适配器返回/异常；包含命令准备与响应校验，不包含之后的日志和采样事件投递，不等同于纯线缆往返时间。自动回读单独记录，不包含回读前等待 |
| `CycleTiming` | 每组的到期、首批选中、整轮完成、上轮完成与跳过周期数；整轮耗时包含批次间的公平调度等待 |

`skipped` 为该轮完成前已错过的后续周期槽数；不积压补跑。错误轮次照常计时，下一轮重新累计成功状态。取消、停止中未完成的整轮不生成完成记录。连接握手及 OPC UA 订阅不作为轮询请求计时。

## 数据完整性与资源

`ScheduleMetrics` 默认关闭，显式传给 Session 才保存记录；归属会话 I/O 循环，跨线程前须取不可变快照。基准每设备默认保留 100000 条原始记录，容量可用 `--capacity` 调整；`recorded` 和 `overwritten` 按记录类型报告写入及覆盖数量。有覆盖时，摘要仅代表保留窗口，不能视为全时段总量。

预热结束后重置缓冲；原始记录保留跨边界项，摘要排除测量开始前已入队/到期/开始的项，并报告排除数量。完成间隔只有前后完成均在窗口内时计入。截止时尚未完成的请求和停机引发的取消不纳入窗口摘要。

JSON 包含 OS、CPU、内存、Python/依赖版本、Git 基线与脏工作区、源码与锁文件 SHA-256、负载、测量起止和原始记录。记录进程 CPU 时间、Python 线程数，以及 Windows 工作集和句柄的前后快照；工作集峰值是进程累计峰值，快照不能证明窗口内无短时峰值。

每设备另记录窗口结束时的连接状态、活动轮询组和窗口内手动请求拒绝次数。连续超时可能触发既有断线策略；断线后的拒绝不计为已发送请求或网络超时。延迟释放、超时和清理期间出现的迟到应答由协议客户端按事务号处理，不能当作新的成功采样。

## 本批边界与后续任务

B1–B3 模拟端、客户端均在同一进程同一 asyncio 循环中运行，不含 Qt 信号投递、表格刷新及历史日志 writer；因此不能据此确认 GUI P95 ≤ 200 ms 或推荐设备上限。短测只用于验证读合并、慢设备隔离、手动插入和跳过计数。

S0 尚需真实 GUI 交互测量和标准时长重复测量，并据此确定推荐与过载负载边界。B6 目前记录既有服务日志的损失计数与错误提示，录制 Gap 属于 S3。

## B4 服务规模与 B6 存储故障

```powershell
# 不创建窗口；需要 Qt 事件循环，覆盖真实服务端 I/O 与日志线程
uv run --locked python -m benchmarks.server --warmup 0.2 --duration 5 --repeat 1 --output build/benchmarks/server-smoke.json
# 默认仍为预热 120 秒、测量 600 秒、重复 3 次
uv run --locked python -m benchmarks.server --case B4-16 --output build/benchmarks/server-full.json
uv run --locked python -m benchmarks.server --case B6-locked-database --fault-seconds 6 --output build/benchmarks/lock-timeout.json
```

固定输入在 `benchmarks/server_workloads.json`。B4 为 1/4/16 实例，每个实例一个 I/O 线程和一个日志线程，共享临时 SQLite 数据库；每次读取 100 个寄存器，收到应答后等待 20 ms。客户端与对应服务端位于同一 I/O 循环。B6 使用一个实例、64 条待写请求预算，客户端收到应答后立即继续；分别阻塞 writer、真实 `BEGIN IMMEDIATE` 锁库、注入 `ENOSPC`。磁盘故障只作用于临时数据库的写入代理，不消耗真实磁盘空间。

故障从测量开始持续 `min(--fault-seconds, duration / 2)`，默认 2 秒，随后解除以观察恢复。锁库超过现有 SQLite 的 5 秒等待预算可观察写入失败。锁库场景先等待已进入的写入批次退出，暂停新批次进入，获取 SQLite 写锁并启用故障探针，随后开始测量。停止前先解除故障、停客户端，再并行停止服务和排空 writer。记录关闭用时与线程状态；不涵盖 S2 的不可取消 writer 关闭截止时间。

`ServerIoBridge.journal_snapshot()` 返回线程安全的不可变快照。请求与场景日志满足：

```text
received = persisted + failed + dropped + pending + in_flight
```

计数归属桥接器整个生命周期，包含预热、测量与关闭；不因清空日志而重置，也不把后续轮换删除的已保存条目改记为丢失。生命周期日志不进入该等式。`pending_high_water` 是执行丢弃后待写请求数的精确最高值；正在写入的最多一个批次单独计数。`ready`/`ready_high_water` 包含待投递的生命周期事件，`visible_clipped` 仅计展示裁剪，不计为持久化失败。过载与保存错误同时发生时，两种提示均保留。

JSON 保存启动/关闭资源、每 100 ms 队列与资源快照、客户端逐请求时间、20 ms Qt 定时器间隔、基线/结束/排空后的计数、实际端口及故障起止。原始流按 `--capacity` 有界保存，并报告覆盖数量；延迟摘要仅统计保留且完整位于测量窗口的请求，不是覆盖前的全量统计。所有监听仅绑定本机；端口短暂预留后交给既有适配器，若被抢占则本次测量明确失败。

Qt 定时器间隔只能说明事件循环调度情况，不能代替真实按钮反馈或表格刷新 P95。资源采样可能错过瞬时峰值，进程峰值工作集仍为进程累计值。B6 恢复后也可能因零等待请求持续过载，不能把全程丢弃数量全部归因于故障窗口。

## B5 RTU 与 OPC UA

```powershell
uv run --locked python -m benchmarks.protocols --warmup 0.6 --duration 5 --repeat 1 --output build/benchmarks/protocol-smoke.json
uv run --locked python -m benchmarks.protocols --output build/benchmarks/protocol-full.json
```

固定输入见 `benchmarks/protocol_workloads.json`。正式测量默认每场景预热 120 秒、测量 600 秒、重复 3 次，`--case` 可重复选择。三种负载均通过真实客户端适配器与 Session，无需 Qt。

- **`B5-rtu-multistation`** 使用同一虚拟串口上的四个站号，每站 100 个连续 HR，周期 1000 ms。记录 RTU 帧、CRC、前一请求未收到应答时的新请求数、每站帧对耗时和两端是否关闭。内存线缆一次复制整帧，波特率只用于适配器计时，因此物理传输、驱动和 USB 转换器的耗时需现场测量。
- **`B5-ua-poll`** 每 1000 ms 轮询 100 个标量节点，记录请求、轮次、跳过及首节点采样。服务端仅在回环地址监听。
- **`B5-ua-subscribe`** 以 200 ms 请求发布与采样间隔，队列请求为 10。记录修订间隔和队列大小、通知、溢出标志、新发布和健康变化。无数据发布可能包含状态消息。发布间隔统计跨越静默期，可能包含保活间隔。

UA 两个场景均在测量前半段更新首节点，每次完成后等待 250 ms，其余节点保持稳定。后半段保持静默，用于观察保活。源到采样耗时从服务端发起写值开始，到客户端首次回调收到同一个序号为止，只有原始记录保留且能配对的值计入。轮询会漏掉两次采样之间被覆盖的值，订阅样本也可能跨过预热边界。报告区分完整窗口内的调度记录、窗口到达事件总量，以及有容量限制的原始流。
