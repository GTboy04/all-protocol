# 录制文件格式

阶段 B 的第一块地基。趋势、离线查询、CSV、异常取证、自动用例都读这一个文件，所以格式先定，功能后做。

代码在 [`application/recording.py`](../src/all_protocol/application/recording.py)，纯 application 层，不导入 Qt。

## 目的与边界

录制文件回答一个问题：**这段时间里，每台设备的每个点位，按时间顺序到底采到了什么，没采到的部分为什么没采到。**

它不回答"为什么值不对"——那是日志和写入核对的事。录制文件只负责"有什么、缺什么、缺的原因"，并且必须能被单独交出去：一个文件、离线可读、不依赖原项目和原机器。

## 为什么是独立文件

不写进 `allprotocol.sqlite3`，三个理由：

1. **可交付**。取证和验收要发给别人，不能要求对方拿到整个项目库。录制文件自带设备、点表和连接参数的快照，脱离项目也能解释自己。
2. **可轮换**。项目库有 5 MB 日志上限和轮换逻辑，录制是几十万行量级，混在一起会把日志挤掉。
3. **可只读**。交付物应当能被只读打开。独立文件可以让读取器完全不写——连"标记已读"都不做。

文件是标准 SQLite，`PRAGMA application_id = 0x41505252`（`APRR`），`user_version = 1`。打开前先校验，避免把项目库或别的库当录制文件读。

## 三个语义决定

### 1. 缺口（gap）与坏质量是两件事

这是最容易做错的地方。

- **缺口**：这段时间**没有产生任何样本行**。设备断开、停止轮询、记录器跟不上丢事件、程序异常退出。
- **坏质量**：产生了样本行，行里写着这次采样失败了（`超时` / `协议失败` / `无效` / `不确定`）。

把超时记成缺口，会让"设备在应答但报错"和"根本没在采"混为一谈——前者是可诊断的协议问题，后者是记录不完整。反过来把断开记成坏质量，会让趋势图出现一个假的零值。

所以：`SampleStore` 产出的每个 `Sample` 都进 `samples` 表，包括 `quality=超时` 的那些；只有"没有样本"才进 `gaps` 表。

缺口原因固定四种：

| 原因 | 触发 | 时长是否已知 |
| --- | --- | --- |
| `设备断开` | 会话从在线变为非在线 | 是，闭合时确定 |
| `停止轮询` | 轮询停止但连接仍在 | 是 |
| `记录器丢弃` | 写入队列溢出，事件被丢弃 | 是，丢弃条数精确 |
| `程序退出` | 文件没有正常收尾 | **否**，结束时间未知 |

`程序退出` 的缺口永远保持开放（`to_us` 为空），这是崩溃的唯一诚实表达。读取器看到开放缺口就应提示"这段录制不完整"。

### 2. 时间用两个字段

`at_us`（Unix 微秒整数）用于排序和范围查询，`at`（ISO 8601 带偏移）用于显示和交付。

只用 ISO 字符串会在时区或夏令时变化时排错序；只用整数会让交付物失去可读性。两个都存，代价是每行几十字节。

原始 `entry.time` 可能是 naive 的。naive 按本机时区解释后转 UTC 存 `at_us`，`at` 保留原样字符串——**不做静默改写**，否则证据被动过手脚。

### 3. 配置修订（revision）

录制期间点表可能被改：加了一个点位、改了地址、换了连接参数。如果不记录，同一个 `point_id` 在文件里会对应两个不同的物理地址，事后无法解释。

所以每次设备声明或点表变化都写一条 `revisions`，带完整快照（点表定义 + 连接参数 + 名称协议端点），样本行带 `revision` 号。

规则：**同一 `(device_id, revision)` 的样本行必须能用同一份快照解释**。修订只在内容真的变了时增加，不是每次录制都加。

## 表结构

```sql
CREATE TABLE recording (
    id TEXT PRIMARY KEY, schema_version INTEGER NOT NULL, producer TEXT NOT NULL,
    started_at TEXT NOT NULL, started_at_us INTEGER NOT NULL,
    ended_at TEXT, ended_at_us INTEGER, end_reason TEXT,
    note TEXT NOT NULL DEFAULT '');

CREATE TABLE devices (
    device_id TEXT PRIMARY KEY, name TEXT NOT NULL, protocol TEXT NOT NULL,
    endpoint TEXT NOT NULL, revision INTEGER NOT NULL);

CREATE TABLE revisions (
    device_id TEXT NOT NULL, revision INTEGER NOT NULL,
    at TEXT NOT NULL, at_us INTEGER NOT NULL, reason TEXT NOT NULL, snapshot TEXT NOT NULL,
    PRIMARY KEY (device_id, revision));

CREATE TABLE samples (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id TEXT NOT NULL, table_id TEXT NOT NULL, point_id TEXT NOT NULL,
    revision INTEGER NOT NULL, at TEXT NOT NULL, at_us INTEGER NOT NULL,
    value TEXT, value_num REAL, quality TEXT NOT NULL,
    request_id INTEGER, generation INTEGER NOT NULL DEFAULT 0,
    detail TEXT NOT NULL DEFAULT '', metadata TEXT);

CREATE TABLE gaps (
    id INTEGER PRIMARY KEY AUTOINCREMENT, device_id TEXT NOT NULL,
    table_id TEXT NOT NULL DEFAULT '', from_us INTEGER NOT NULL, to_us INTEGER,
    reason TEXT NOT NULL, samples_lost INTEGER, known INTEGER NOT NULL DEFAULT 1);

CREATE TABLE marks (
    id INTEGER PRIMARY KEY AUTOINCREMENT, device_id TEXT NOT NULL,
    at TEXT NOT NULL, at_us INTEGER NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '');
```

`seq` 是文件内自增，给出稳定顺序，也方便读取器判断"这段区间没有任何行"。

`value` 存 JSON（保留 int/bool/float/str 的类型），`value_num` 存数值投影供绘图与 CSV 使用（bool → 1/0，字符串为 NULL）。只存数值会丢类型，只存 JSON 会让绘图端每次解析。

`marks` 记录人在现场关心的事件：连接、断开、写入、回读核对结论、手工备注。趋势图上画竖线用，也是"我什么时候按了写入"的凭证。

## 写入路径

录制是高频路径：16 台设备 × 100 点 × 1 Hz ≈ 1600 行/秒。**绝不能在 GUI 线程同步写**——这正是阶段 A 修掉的那个缺陷，不能在新代码里重犯。

- 有界队列（默认 20000 行），写线程批量提交（默认 500 行或 100 ms，先到者触发），单批一个事务。
- 队列满时**不阻塞**：丢弃并记一条 `记录器丢弃` 缺口，`samples_lost` 精确计数。宁可留下可解释的缺口，也不要卡住采集。
- 写失败通过回调上报，不静默。线程遇到单条坏行必须存活——阶段 A 验收记录里那条教训。

`flush(timeout)` 用于停止录制和测试建立顺序保证；`stop(reason)` 写 `ended_at` 后关闭。

## 读取与导出

读取器只读打开（`mode=ro`），提供：元信息、设备、修订、样本（按设备/点表/点位/时间范围/质量过滤）、缺口、标记、行数统计、`interrupted` 判定（`ended_at` 为空）。

`export_csv()` 输出 `utf-8-sig`（Excel 直接可读），列为：时间、设备、点表、点位、值、质量、请求号、说明。

## 不做的事

- 不做压缩归档、不做增量合并、不做跨文件索引。需要时另做工具，不污染格式。
- 不在录制文件里存原始报文。报文在日志里，两者用 `request_id` 关联。
- 不实现"录制时自动判读合格/不合格"。判定属于用例层，格式只提供事实。
- **不为每次轮询失败写标记。** 失败读取已经是带质量的样本；16 台设备 × 100 点 × 1 Hz 全超时会产生每秒 1600 条标记，把文件埋掉。标记只记录人关心的事件：连接、断开、写入、回读核对、移除设备、手工备注。连接失败这类没有样本可落的错误才进标记。
- 不记录单次手动读取（查询区的"读取"）。录制覆盖点表采样，手动读取的证据在请求日志里。
