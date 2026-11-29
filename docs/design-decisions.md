# 工程设计决策与演进复盘 — iot-gateway

> 本文记录 `iot-gateway` 从原型到 `v1.1.0` 演进过程中做过的关键架构取舍、踩过的并发/边界坑、实测验证过程，以及刻意保留的已知边界。

---

## ADR-01：拆包与 CRC 校验留在 epoll I/O 线程，而不是下沉给工作线程池

### 背景与取舍

常规服务端骨架常把网络 I/O 线程和协议解析完全拆开，但工业 TCP 网关面对的是面向连接的流式二进制帧（`0xAA55 | len | cmd | payload | crc16`）。如果把拆包状态机下沉到多线程工作池，会立刻引入两个麻烦：

1. 每个连接的 `RingBuffer` 与状态机上下文必须加锁保护；
2. 同一连接连续到达的两个 TCP 分片可能被不同工作线程并发取走，必须额外做 per-connection 串行化调度才能保证字节序不乱。

因此这里采用了“半解耦”边界：**把每连接独立的 4KB `RingBuffer` 和 `packet_parser` 五态状态机保留在单一 epoll 线程内**，工作线程只消费已经通过帧长与 CRC16 校验的完整帧。这样既让 `RingBuffer` 满足单线程 SPSC 无锁前提，也能把坏帧（非法帧头、长度超限、CRC 错误）拦截在任务队列之前，不浪费 2048 槽位的有界任务池。

### 代价与实测复盘

这种做法把帧解析放进了单核 I/O 热路径，解析与索引效率会直接决定并发延迟。在 `v1.0.1` 的 500 并发压测（`~3.8 万帧/秒`）中，旧实现暴露出明显瓶颈：

- `epoll_worker`、`packet_parser`、`conn_manager` 均采用链表线性查找；
- `on_frame_complete()` 每收到一帧就要跨模块加 `conn_manager` 互斥锁查 `generation`；
- 状态机按单字节循环消费，业务层用 `snprintf` 重组 JSON。

这一连串开销把 500 连接下的 `0x03` 端到端 RTT 拖到了 **P50 `101.94 ms` / P99 `336.82 ms`**。后续将三处索引统一改为 1024 桶 O(1) 哈希表、在连接上下文中直连缓存 `parse_ctx*` 消除查表与每帧跨模块锁、并改为 RingBuffer 双段 `memcpy` + 解析器前导跳噪与按状态批量读取后，相同 500 并发负载下 `0x03` RTT 降至 **P50 `5.82 ms`（-94.3%）/ P99 `46.91 ms`（-86.1%）**，极限饱和解析速率达到 **~25.4 万帧/秒**，验证了单 I/O 线程拆包远未成为瓶颈。

---

## ADR-02：跨线程关闭与下行发送收敛到 self-pipe + `fd + generation`

### 背景与痛点

除了 epoll 线程外，心跳检测线程（超时踢人）和工作线程（回发 `CMD_CONFIG 0x03` 响应）都需要作用于客户端连接。早期考虑过在心跳线程直接 `close(fd)`，但这存在两类严重并发隐患：

1. 直接关闭正被 epoll 线程 `recv()` 或 `epoll_ctl()` 操作的 fd，会与连接上下文清理产生竞态；
2. Linux 内核会优先复用刚释放的最小 fd 号。假设心跳线程在锁内记下超时连接 `fd=12`，出锁后旧连接刚好主动断开、新设备连入再次分到 `fd=12`，若只按 `fd` 关闭或发送下行配置，就会误关或误发给新连接。

### 决策与当前实现

所有对客户端 socket 的读写与资源释放统一收敛到 epoll 线程：

- 每个连接在 `accept()` 时分配单调递增的 64 位 `generation`；
- 心跳线程持锁仅收集超时 `(fd, generation)`，出锁后经非阻塞 self-pipe 投递 `PIPE_MSG_CLOSE`；工作线程编码 `0x03` 响应后投递 `PIPE_MSG_SEND`；
- `struct pipe_msg` 通过 `_Static_assert(sizeof(struct pipe_msg) <= PIPE_BUF)` 保证单次 `write()` 的原子性，不会在多写者并发下出现消息字节交错；
- epoll 线程读出消息后按 `fd + generation` 双重匹配，不匹配则直接丢弃。

### 刻意接受的代价

为了保持 self-pipe 协议简单（定长读取、零变长拆包），当前把 `PIPE_MSG_CLOSE` 和内嵌 `data[PROTOCOL_MAX_FRAME_SIZE]` 的 `PIPE_MSG_SEND` 放在了同一个定长结构体里（约 1056 字节）。这带来一个很实际的约束：Linux 默认管道缓冲区为 64KB，最多同时容纳约 60 条消息，即便是纯关闭请求也要占掉 ~1KB。为此心跳线程将单批关闭上限收敛到 `HEARTBEAT_BATCH_SIZE = 48`（并支持多轮 20ms 排空），给并发下行留出余量。如果未来下行并发量继续增大，应把控制关闭通道与下行数据通道拆开，或改为无锁队列 + `eventfd` 通知。

---

## ADR-03：同批 `epoll_wait` 陈旧事件导致的连接池双重释放防护

### 问题现象与根因

接入 1024 槽位的固定连接对象池（数组 + LIFO 空闲链）后，排查出一个只在事件批并发时触发的致命问题：`epoll_wait()` 返回的 `events[]` 是调用时刻内核就绪列表的快照。在同一批事件遍历过程中，如果排在前面的 self-pipe 读事件先处理了心跳超时关闭并把 `conn_A` 归还空闲链，而排在后面的 `events[k]` 仍残留着 `conn_A` 的 `EPOLLIN/EPOLLHUP`：

- 不防重入：再次调用 `connection_close(conn_A)` 会把同一节点放回 `g_conn_free` 两次，空闲链形成自环，后续所有新连接共享同一个槽位；
- 只加 `conn->closed = 1` 仍不够：如果同一批里中间刚好触发了 `listen_fd` 的 `accept()`，刚归还空闲链的槽位会被新连接复用并 `memset` 清零 `closed`，排在后面的旧事件就会拿着旧指针误伤新连接。

### 两层防护与回归守护

最终在 [epoll_worker.c](../src/gateway/epoll_worker.c) 落地两层防护：

1. `conn->closed` 标志首次进入 `connection_close()` 即置位，阻断重入清理；
2. 关闭后的客户端槽位不立即归还 `g_conn_free`，而是先挂入批内垃圾链 `g_conn_trash`，等到**整批 `events[]` 循环处理完毕**再由 `conn_pool_flush_trash()` 统一归还对象池——确保本批内绝不可能有 `accept()` 复用刚关闭的槽位。

此外，在全仓代码审查时还修掉了一个关联边界坑：`conn_pool_acquire()` 早期误用 `g_conn_free == NULL` 判断对象池是否未初始化，当 1024 个活跃连接同时在线导致池耗尽时，`g_conn_free` 也会为 `NULL`，会误触发二次初始化覆写所有活跃槽位；现已改为独立 `g_conn_pool_initialized` 标志。对应场景由 [test_stale_event_race.py](../tests/integration/test_stale_event_race.py)（超时边界高强度 churn + 双金丝雀 `0x03` 回显校验）固化回归。

---

## ADR-04：ET 模式下的两个静默陷阱——`EMFILE` 失活与 `EPOLLIN | EPOLLHUP` 同批丢帧

选择 `EPOLLET` 配合非阻塞循环排空（直至 `EAGAIN`）可以减少重复唤醒，但在工程落地中踩到了两个比“忘记循环 recv”更隐蔽的边沿触发陷阱：

1. **进程 fd 耗尽（`EMFILE` / `ENFILE`）导致监听失活**：ET 模式下若 `accept()` 因 fd 耗尽失败，待接入连接会滞留在内核全连接队列中；由于队列始终非空、不再发生“空 → 非空”的状态跳变，后续即使释放了旧 fd，监听 socket 也可能不再收到新的 `EPOLLIN` 事件。解法是在 `server_init()` 预留一个指向 `/dev/null` 的 `g_reserve_fd`；遇到 `EMFILE` 时释放该占位 fd、`accept()` 取出并立即 `close()` 排空积压连接，再重新打开占位 fd（对应回归：[test_fd_exhaustion.py](../tests/integration/test_fd_exhaustion.py)，在 `RLIMIT_NOFILE=96` 下发起 120 连接风暴验证耗尽拒绝与恢复）。
2. **短连接末帧丢失**：客户端发完最后一帧随即 `close()`，内核可能将 `EPOLLIN` 与 `EPOLLHUP` 合并在同一次事件返回。如果事件循环先判断 `EPOLLERR | EPOLLHUP` 并立刻关闭连接，内核接收缓冲里尚未读出的最后一帧就会被静默丢弃。因此事件分发严格遵循“先处理 `EPOLLIN` 排空缓冲，再在 `!conn->closed` 条件下处理 `EPOLLERR | EPOLLHUP`”。

---

## ADR-05：多线程异步信号收敛（`pthread_sigmask`）与无锁运行时观测

### 问题暴露

引入 `SIGUSR1` 运行时统计快照与 [gateway_stats.sh](../tools/gateway_stats.sh) 运维脚本后，复盘信号路径时发现了一个典型的 Linux 多线程信号竞态：`main.c` 启动了 4 个工作线程、1 个心跳线程和 1 个 MQTT 管理线程，此前并未对后台线程屏蔽 `SIGTERM`/`SIGINT`/`SIGUSR1`。

在 POSIX 语义下，进程级异步信号会投递给任意一个未屏蔽该信号的线程。如果 `kill -USR1 <pid>` 落到后台线程，空闲时阻塞在 `epoll_wait(..., 500)` 的主线程根本收不到 `EINTR`，只能等待最多 500ms 超时——导致 `gateway_stats.sh` 原先的固定 `sleep 0.15` 有概率抓不到新日志；如果 `SIGUSR1` 后紧跟 `SIGTERM`，原主循环先判断 `g_stop_requested` 还会直接跳过 `stats[sigusr1]` 输出。

### 决策权衡

曾考虑改用 Linux 专有的 `signalfd` 接入 `epoll` 彻底去掉 500ms 超时，但权衡后选择了更克制的 POSIX 方案：

- 在 `main()` 创建任何后台线程前调用 `pthread_sigmask(SIG_BLOCK, ...)` 屏蔽 `SIGTERM`/`SIGINT`/`SIGUSR1` 并安装处理器（仅置 `volatile sig_atomic_t` 标志，严格保持 async-signal-safe）；
- 全部后台线程自然继承屏蔽掩码，仅主线程在进入 `epoll_worker_run()` 前解除屏蔽，使进程级异步信号 100% 路由至 epoll 主线程并立即以 `EINTR` 唤醒 `epoll_wait()`（保留 500ms 超时兜底极窄的进循环窗口）；
- 事件循环顶部先处理 `g_stats_requested` 再检查 `g_stop_requested`，并将 `gateway_stats.sh` 改为基于日志 `stats[sigusr1]:` 行数增量的轮询等待，同时纳入 [test_connection_lifecycle.py](../tests/integration/test_connection_lifecycle.py) 端到端断言。

---

## ADR-06：用定长对象池与受限 JSON 解析换确定性延迟，不做过度抽象

### 对象池而非通用内存池

热路径中高频申请/释放的只有连接上下文（上限 1024）和任务节点（上限 2048）。用两个固定大小静态数组 + LIFO 空闲链即可在 `recv → 入队 → 出队` 关键路径上消除动态分配，不需要引入复杂的 slab/buddy 通用内存池。更重要的是，2048 槽位本身就是明确的有界水位线：当瞬时洪峰超过消费能力时，`task_queue_push()` 返回 `ENOMEM` 计入 `q_drop`，把过载显式暴露给运维统计，而不是任由堆内存无界膨胀。

### 轻量 JSON 提取的清晰边界

传感器上报字段固定且扁平（`device_id`、`temp`、`hum`、`timestamp`）。在 [business_handler.c](../src/business/business_handler.c) 中基于 `memchr` 向量化定位、严格 `json_len` 限界扫描、RFC 8259 数字格式校验与栈上分段 `memcpy` 拼装，实现了单帧业务处理的零堆分配和零 `snprintf` 解析。

**明确边界**：这套解析器服务于已知扁平设备 Schema，并非完整 RFC 8259 通用解析器——不处理任意深度嵌套对象，也不解析字符串字面量内部人为构造的 `"key":` 片段。若后续协议扩展为复杂动态嵌套 JSON，应直接替换为 `cJSON` 或 `yyjson`，而不是继续在手工扫描器上打补丁。

---

## ADR-07：MQTT 异步管理线程与离线缓存的保序冲刷

### 线程隔离

`mosquitto_connect()`、`mosquitto_loop()` 和断线重连都涉及阻塞网络 I/O，绝不能在工作线程或持互斥锁期间执行。因此 `mqtt_client` 维护单一后台管理线程驱动连接与 `mosquitto_loop()`（使用线程私有 `rand_r` 退避抖动）；工作线程的 `mqtt_publish()` 仅在极短临界区内检查状态，断线时写入有界环形缓存（512 条，单块连续内存存放 `[topic\0][payload\0]`，满时淘汰最旧——遥测场景最新采样更有价值）。

### 重连冲刷的时序细节

重连成功后若先置 `connected=1` 再冲刷缓存，新到达的数据会抢先发往 Broker，打乱设备上报的时间顺序；而如果冲刷中途 Broker 再次断连，直接释放已摘出的批次又会丢消息。当前实现保持 `connected=0`，在循环中持锁摘下缓存并在**锁外**逐条发布，直到缓存彻底清空才在锁内切换为 `connected=1`；若中途发送失败，则将未发出部分与期间新入队消息按时间顺序重新合并回缓存（超限统一从最旧端淘汰），避免乱序和静默丢消息。

---

## ADR-08：压测口径校准——从“伪延迟”到三级闭环验证

### 早期压测暴露的口径偏差

初版 `stress_test.py` 测出的“100 连接 × 10 fps、P99 0.3 ms”存在两处明显失真：

1. 该延迟区间只包住了 Python 组包到写入本机内核 Socket 发送缓冲区的时间，并未等待网关处理完成；
2. 1,000 帧/秒是客户端定频上限，远未打满网关处理能力，导致后续落地 O(1) 哈希与批量拆包优化后，旧脚本输出依然停留在 ~990 帧/秒，无法量化优化收益。

### 校准与三级实测体系

围绕真实可验证性做了两轮改造：

1. **端到端 RTT 探针**：在背景 `0x01` 流量下定时注入 `CMD_CONFIG (0x03)` 请求并校验下行回包，测量穿透 `epoll → parser → queue → worker → self-pipe → send` 的真实全链路时延；
2. **多进程饱和压测 + 服务端闭环对账**：为 [stress_test.py](../tests/integration/stress_test.py) 补齐 `--workers` 多进程发包、`--batch-size`、`--fps 0` 不限频模式以及 `--gateway-pid`（自动采样 `/proc/<pid>/stat` CPU 时间与 `SIGUSR1` 统计增量）。

同机 A/B 实测（详见 [test-report.md](test-report.md)）清晰划出了三档负载表现：

- **稳态基线（100 conn × 10 fps）**：`0x03` RTT P50 `1.93 ms` / P99 `5.73 ms`；
- **高并发零丢帧（500 conn × 80 fps ≈ 3.77 万帧/秒）**：对比 `v1.0.1`，RTT P50 从 `101.94 ms` 降至 `5.82 ms`（-94.3%），且 `SIGUSR1` 核验 `577,434 / 577,434` 帧 100% 逐帧一致、`q_drop=0`、`VmRSS = 8,944 kB`；
- **极限过载（500 conn，`fps=0`）**：客户端打入从 `15.1 万` 提至 `28.1 万帧/秒`（+85.9%），网关实测解析 `~25.4 万帧/秒`，单万帧 CPU 耗时从 `224.66 ms` 降至 `131.69 ms`（-41.4%），并真实观测到 `task_queue(2048)` 触发 `q_drop` 削峰与下游单 Broker 发送队列成为瓶颈。

---

## 已知边界与后续演进方向

明确记录当前版本的工程边界，不做超出实现的承诺：

1. **下行发送背压**：`CMD_CONFIG` 下行经 self-pipe 委托 epoll 线程执行非阻塞 `send()`，遇到内核发送缓冲满（`EAGAIN`）或部分写时采用 best-effort 丢弃并计入 `dl_err`（依赖设备重试），未实现每连接下行发送队列 + `EPOLLOUT` 续写；
2. **self-pipe 定长载荷**：当前关闭与下行复用同一 ~1056B 定长结构体，极端大规模超时断连依赖心跳侧分批限流（48/批），高下行占比场景下宜拆分为独立控制/数据通道；
3. **极端洪峰下的下游积压**：超过 ~25 万帧/秒持续洪峰时，网关内部 `task_queue` 已做有界削峰，但 `libmosquitto` 内部待发链表仍会因单 Broker TCP 消费不及而暂存 inflight 报文推高瞬时 RSS；生产级部署应配合发布侧 inflight 上限或横向分片多 Broker；
4. **安全传输与鉴权**：当前为内网明文 TCP 与无鉴权演示配置，面向跨网段/公网接入时需补充 TLS（mTLS）与设备级认证。
