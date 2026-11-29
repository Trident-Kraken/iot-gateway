# Linux Industrial IoT TCP Gateway

[![CI](https://github.com/Trident-Kraken/iot-gateway/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Trident-Kraken/iot-gateway/actions/workflows/ci.yml)

基于 **epoll ET + pthread 线程池** 的 Linux 工业物联网通信网关，支持自定义二进制协议解析与 MQTT 数据上报。

## 核心特性

- **高性能 I/O**：epoll 边缘触发（ET）模式 + while 循环 drain 至 EAGAIN
- **半解耦架构**：I/O 线程负责网络收发、拆包、CRC 校验；工作线程执行业务逻辑与 MQTT 上报
- **自定义二进制协议**：帧头 `0xAA55` | 长度(BE) | 命令字 | Payload | CRC16-CCITT-FALSE，状态机拆包处理粘包/拆包
- **函数指针分发表**：`g_cmd_handlers[256]` O(1) 命令分发，注册新命令无需修改分发骨架
- **MQTT 可靠上报**：管理线程驱动 `mosquitto_loop`（QoS 0/1/2 可配置）+ 断线退避重连 + 有界离线缓存（512 条，重连后冲刷）
- **优雅停机与可观测性**：`SIGTERM`/`SIGINT` → 关闭全部连接 → 逆序清理全部资源 → exit 0；支持 `SIGUSR1` 输出全链路运行时统计快照与 `tools/gateway_stats.sh` 运维诊断
- **压测验证**：Python asyncio 压测脚本，支持可配置并发连接数与发送频率

## 技术栈

C11 · epoll · pthread · RingBuffer · 自定义二进制协议 · CRC16 · MQTT(QoS 0/1/2) · libmosquitto · CMake

## 快速开始

```bash
# 1. 安装依赖
sudo apt install cmake gcc libmosquitto-dev mosquitto mosquitto-clients

# 2. 编译
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build

# 3. 启动 Mosquitto Broker
mosquitto -d

# 4. 启动网关
./build/src/iot-gateway

# 5. 启动设备模拟器（另开终端）
python3 tests/integration/device_simulator.py --devices 2 --freq 2

# 6. 订阅 MQTT 消息验证（另开终端）
mosquitto_sub -t 'sensor/data' -h localhost -p 1883

# 7. 压测（可选）
python3 tests/integration/stress_test.py -c 100 -f 10 -d 60
```

## 数据流

**上行（设备 → 云端）**：

```
设备 → 自定义二进制帧 over TCP → 网关 epoll recv
  → RingBuffer → 状态机拆包 + CRC 校验
  → 任务队列（线程安全 FIFO）→ 工作线程取任务
  → 命令分发表 → JSON 解析 / 心跳处理
  → MQTT publish (QoS 0/1/2，可配置) → Mosquitto Broker
```

**下行（配置响应，CMD_CONFIG 0x03）**：

```
设备发 0x03 请求帧 → 工作线程 handle_config 编码默认配置 JSON
  → self-pipe 委托（fd + generation 双重匹配）→ epoll 线程非阻塞 send → 设备
```

**MQTT 不可用（断线缓冲）**：

```
mqtt_publish 失败/未连接 → 有界离线缓存（512 条，满淘汰最旧）
  → MQTT 管理线程退避重连成功 → 锁外冲刷缓存 → Broker
```

## 验证结果

| Verification | Result |
|---|---|
| CTest + CI 三重门禁 | **17/17 PASS**（10 单测/自检 + 7 集成；GitHub Actions 并行跑通 **Release / ASan+UBSan+LSan / TSan**，零报告） |
| Valgrind | 0 leaks / 0 errors（unit_tests；全量另经 ASan+LeakSanitizer 覆盖） |
| 稳态基线 (1k fps) | 100 conn × 10 fps × 60s，发送速率 **990.7 帧/秒**，`0x03` 端到端 RTT P50 **1.93 ms** / P99 **5.73 ms**（100% 探针成功） |
| 高并发零丢帧 (~38k fps) | 500 conn × 80 fps × 15s（**37,652 帧/秒**），`SIGUSR1` 核验 `577,434/577,434` 帧 **0 丢弃 (`q_drop=0`)**，RTT P50 **5.82 ms**（较 `v1.0.1` 降低 **94.3%**） |
| 极限饱和压测 (fps=0) | 500 conn 不限频打入 **28.1 万帧/秒**（较 `v1.0.1` **+85.9%**），网关实测解析 **~25.4 万帧/秒**，单万帧 CPU 耗时降低 **41.4%**（`224.7 → 131.7 ms`） |
| Soak (30 min) | 20 设备 × 2Hz，~72k 帧，全程存活；RSS 增长 **+124 kB**（6192→6316 kB，阈值 8192 kB） |
| 故障注入 / 离线缓存 / 竞态回归 / fd 耗尽 | 全部通过（见测试报告） |

> 以上结果是在对应测试环境和负载条件下获得，不代表无限负载或生产环境 SLA。
> 完整数据与逐日用例结果见 [docs/test-report.md](docs/test-report.md)。

## 性能参考

压测环境：WSL2 Ubuntu 24.04（AMD Ryzen 7 4800H 8C/16T 分配 8 逻辑核），GCC 13.3.0 Release (`-O2`)，本机回环 `127.0.0.1`，Mosquitto `2.0.18` 本地 Broker。

```bash
# 1. 生产稳态基准压测（100 连接 × 10 fps = 1,000 帧/秒，每秒 1 次 0x03 RTT 探针）
python3 tests/integration/stress_test.py -c 100 -f 10 -d 60 --probe-interval 1.0 -r /tmp/stress_1k.txt

# 2. 高并发零丢帧压测（500 连接 × 80 fps ≈ 3.8 万帧/秒，4 进程发包 + 网关侧 SIGUSR1 闭环核验）
python3 tests/integration/stress_test.py -c 500 -f 80 -b 4 -w 4 -d 15 --probe-interval 0.25 --gateway-pid <PID> -r /tmp/stress_40k.txt

# 3. 极限饱和过载压测（500 连接，--fps 0 不限频打满链路，观测最大吞吐与队列背压）
python3 tests/integration/stress_test.py -c 500 -f 0 -b 8 -w 4 -d 15 --probe-interval 0.25 --gateway-pid <PID> -r /tmp/stress_sat.txt
```

### 1. 分级容量与端到端时延实测

| 指标 | 稳态基线 (`100 conn × 10 fps`) | 高并发零丢帧 (`500 conn × 80 fps`) | 极限饱和过载 (`500 conn, fps=0`) | 口径说明 |
|---|---|---|---|---|
| 客户端发送速率 | 990.7 帧/秒 | **37,648.2 帧/秒** | **281,279.0 帧/秒** | 定频达成率 99.2% / 96.2%；`fps=0` 为 4 进程不限频饱和打入 |
| 网关实测解析速率 (`frames_ok`) | — | **37,651.9 帧/秒** | **~254,312 帧/秒** | `SIGUSR1` / 停机汇总实测（含 `0x03` 探针帧，零 CRC/长度错误） |
| 队列背压丢弃 (`q_drop`) | 0 | **0 (0.00%)** | 225,041 (4.9%) | `task_queue` 固定 2048 对象池满时返回 `ENOMEM` 主动削峰，防内存失控 |
| `0x03` 端到端 RTT P50 | **1.93 ms** | **5.82 ms** | — | 穿透 epoll → 拆包 → 队列 → 工作线程 → self-pipe → 下行发送 |
| `0x03` 端到端 RTT P99 | **5.73 ms** | **46.91 ms** | — | 500 路并发高负载下的长尾往返时延（探针成功率 100%） |
| 网关单万帧 CPU 耗时 | — | 667.16 ms | **131.69 ms** | `/proc/<pid>/stat` (`utime+stime`) 实测进程全线程总 CPU 时间 |

### 2. 核心链路优化前后同机对比（`v1.0.1` vs 当前版本）

围绕 **1024 桶 O(1) 无锁哈希索引、直连 `parse_ctx*`、RingBuffer 双段 `memcpy`、解析器前导跳噪与批量读取、零 `snprintf` 分段组装及 `g_waiters` 按需唤醒**，在同一机器与相同配置下实测对比：

| 场景 | 对比项 | `v1.0.1`（O(N) 链表 + 每帧加锁） | 当前版本（O(1) 无锁索引 + 批量热路径） | 变化幅度 |
|---|---|---|---|---|
| **500 连接高并发** (`~38k fps`, 0 丢包) | `0x03` RTT 平均值 | 127.02 ms | **9.66 ms** | **-92.4%（快 13.1x）** |
| **500 连接高并发** (`~38k fps`, 0 丢包) | `0x03` RTT P50 | 101.94 ms | **5.82 ms** | **-94.3%（快 17.5x）** |
| **500 连接高并发** (`~38k fps`, 0 丢包) | `0x03` RTT P99 | 336.82 ms | **46.91 ms** | **-86.1%（快 7.2x）** |
| **500 连接极限饱和** (`fps=0, batch=8`) | 客户端饱和发包速率 | 151,302.8 帧/秒 | **281,279.0 帧/秒** | **+85.9%（1.86x）** |
| **500 连接极限饱和** (`fps=0, batch=8`) | 网关单万帧 CPU 耗时 | 224.66 ms / 万帧 | **131.69 ms / 万帧** | **-41.4%** |

### 3. `SIGUSR1` 运行时可观测性与逐帧闭环核验实录

500 连接 × 80 fps 压测（客户端发出 `577,376` 条传感器帧 + `58` 条 `0x03` 探针 = **`577,434` 帧**）结束后执行 `bash tools/gateway_stats.sh` 的真实输出：

```text
=== Process Status (PID=19992) ===
Name:	iot-gateway
State:	S (sleeping)
VmRSS:	    8944 kB
Threads:	7
OpenFDs:	13
=== Latest Gateway Stats (/tmp/bench_head/logs/gateway.log) ===
[2026-11-29 19:01:11] [INFO] [main.c:64] stats[sigusr1]: active=0 accepted=501 pool_rej=0 frames_ok=577434 crc_err=0 len_err=0 q_depth=0 q_push=577434 q_pop=577434 q_drop=0 dl_ok=58 dl_err=0 mqtt_pub=577376 mqtt_ack=577376 mqtt_cached=0 mqtt_evict=0
```

> **口径与架构边界说明**：
> 1. **逐帧对账闭环**：`frames_ok (577,434) == q_push == q_pop == mqtt_pub (577,376) + dl_ok (58)`，全链路零丢帧、零内存膨胀（`VmRSS = 8,944 kB`）。
> 2. **过载保护边界**：当打入速率超过 ~25 万帧/秒时，下游单 Broker 连接与 `libmosquitto` 内部发送队列成为吞吐瓶颈；网关侧 `task_queue(2048)` 触发 `q_drop` 有界丢弃保护 I/O 线程不崩，但极端持续洪峰下 `libmosquitto` 内部待发链表仍会暂存 inflight 报文推高瞬时 RSS（排空后回落）。生产部署可通过限制单实例连接配额或多 Broker 分片控制在零丢帧水位内。

## 测试

```bash
# 1. 单元测试 + 集成测试（共 17 项：10 单测/自检 + 7 集成；集成依赖 mosquitto，环境受限时自动跳过）
ctest --test-dir build --output-on-failure

# 2. 集成用例单独运行（等价于 ctest 中的 integration_* 用例）
bash tests/integration/run_e2e.sh                      # E2E 全链路
python3 tests/integration/test_connection_lifecycle.py # 心跳超时/断连清理/优雅停机
python3 tests/integration/test_mqtt_offline_cache.py   # MQTT 离线缓存恢复
python3 tests/integration/test_config_validation.py    # 非法配置 fail-fast
python3 tests/integration/test_fault_injection.py      # 异常帧/超大长度注入
python3 tests/integration/test_stale_event_race.py     # 心跳超时边界 churn 竞态回归
python3 tests/integration/test_fd_exhaustion.py        # fd 耗尽（低 ulimit 连接风暴）

# 3. 压测与长时间运行（可选）
python3 tests/integration/stress_test.py -c 100 -f 10 -d 60 -r /tmp/stress.txt
bash tests/scripts/run_soak.sh 30                      # 30 分钟 RSS 稳定性

# 4. 内存检查
valgrind --leak-check=full --error-exitcode=99 ./build/tests/unit/unit_tests

# 5. Sanitizer 全量回归（可选，较慢）
cmake -S . -B build -DCMAKE_BUILD_TYPE=Debug -DCMAKE_C_FLAGS="-fsanitize=address -g -O1" && cmake --build build && ctest --test-dir build
```

> 退出码约定：集成脚本 `0` 通过、`1` 失败、`77` 环境不满足（CTest 标记为 Skipped，不误报失败）。
> 完整结果见 [docs/test-report.md](docs/test-report.md)。

## 文档导航

- [架构设计](docs/architecture.md)：线程模型、锁粒度边界、陈旧事件防护、停机生命周期与可靠性矩阵
- [协议设计](docs/protocol-design.md)：二进制帧布局、CRC16-CCITT-FALSE、五态拆包状态机与 `CMD_CONFIG` 下行
- [设计决策与复盘](docs/design-decisions.md)：半解耦边界、self-pipe + generation、陈旧事件双重释放、多线程信号收敛与压测口径演进
- [部署与运维](docs/deployment.md)：环境依赖、构建配置、`SIGUSR1` 统计快照与优雅停机
- [测试报告](docs/test-report.md)：Release / ASan+UBSan+LSan / TSan 回归数据、30 分钟 soak 与 `0x03` RTT 基准
- [抓包验证指南](docs/wireshark_guide.md)：`tshark` / Wireshark 验证 TCP 握手、自定义二进制帧与 MQTT 报文

## 项目结构

```
iot-gateway/
├── CMakeLists.txt              # 根构建脚本（C11、-Wall -Wextra、add_subdirectory）
├── README.md                   # 本文件
├── AGENTS.md                   # 架构约定与编码规范（技术约束、模块边界、并发锁规范）
├── CHANGELOG.md                # 版本变更记录
├── LICENSE                     # MIT License
├── .github/workflows/          # CI：构建 + CTest + 端到端集成冒烟
├── config/gateway.ini          # 网关配置
├── include/                    # 公共头文件，按模块分组
│   ├── gateway/                #   server / epoll_worker / conn_manager / heartbeat
│   ├── protocol/               #   protocol / packet_parser
│   ├── business/               #   business_handler / mqtt_client
│   └── utils/                  #   ringbuffer / task_queue / threadpool / fd_util / logger / config_parser
├── src/                        # 实现文件，与 include/ 分组镜像
│   ├── gateway/  protocol/  business/  utils/
├── tests/
│   ├── unit/                   # C 单元测试（协议/环形缓冲/状态机/配置/队列/线程池/业务处理）
│   └── integration/            # Python 设备模拟器 + 压测脚本 + CTest 自检用例
├── tools/                      # 运维/调试辅助脚本（gateway_stats.sh 运行时指标快照）
├── docs/                       # 架构、协议设计、部署、压测报告、Wireshark 指南等
├── logs/                       # 运行时日志（已 gitignore）
└── build/                      # CMake 构建产物（已 gitignore）
```

> `build/`、`logs/` 为构建/运行产物，由 `.gitignore` 排除；测试自检用例通过
> `ctest --test-dir build` 运行（Python 语法检查 + CRC16 已知向量校验）。

## License

MIT License — 详见 [LICENSE](LICENSE)。
