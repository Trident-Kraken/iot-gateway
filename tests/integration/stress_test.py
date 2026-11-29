#!/usr/bin/env python3
"""
TCP stress test for iot-gateway — asyncio high-concurrency device simulator.

Generates realistic sensor traffic to measure gateway throughput, latency,
and stability under load.

Protocol frame layout (big-endian, must match protocol.h exactly):
    Offset  Size  Field
    ------  ----  -----
       0     2    Header: 0xAA 0x55
       2     2    Payload length (big-endian, max 1024)
       4     1    Command (0x01 = sensor data)
       5     N    Payload (JSON string)
     5+N     2    CRC16-CCITT-FALSE over [length + command + payload]

Usage:
    python3 tests/integration/stress_test.py                          # defaults: 100 conn, 10 fps, 60s
    python3 tests/integration/stress_test.py --connections 500 --fps 20 --duration 30
    python3 tests/integration/stress_test.py -c 500 -f 0 --batch-size 8 --workers 4 -d 15 --gateway-pid <PID>
"""

import argparse
import asyncio
import json
import multiprocessing as mp
import os
import random
import re
import signal
import struct
import sys
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# CRC16-CCITT-FALSE (polynomial 0x1021, initial 0xFFFF)
# Must match protocol.c exactly.
# ---------------------------------------------------------------------------


def _build_crc_table() -> list:
    table = []
    for i in range(256):
        crc = i << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = (crc << 1) ^ 0x1021
            else:
                crc = crc << 1
        table.append(crc & 0xFFFF)
    return table


_CRC_TABLE = _build_crc_table()


def crc16(data: bytes) -> int:
    """Compute CRC16-CCITT-FALSE over *data*."""
    crc = 0xFFFF
    for byte in data:
        crc = ((crc << 8) ^ _CRC_TABLE[((crc >> 8) ^ byte) & 0xFF]) & 0xFFFF
    return crc


# ---------------------------------------------------------------------------
# Frame builder
# ---------------------------------------------------------------------------

HEADER = b'\xAA\x55'
CMD_SENSOR_DATA = 0x01
CMD_CONFIG = 0x03


def build_frame(device_id: str) -> bytes:
    """Build a valid protocol frame with random sensor data."""
    payload = json.dumps({
        "device_id": device_id,
        "temp": round(random.uniform(20.0, 35.0), 1),
        "hum": round(random.uniform(30.0, 80.0), 1),
        "timestamp": int(time.time()),
    }).encode('utf-8')

    length_field = struct.pack('>H', len(payload))
    cmd_field = bytes([CMD_SENSOR_DATA])
    crc = crc16(length_field + cmd_field + payload)
    crc_field = struct.pack('>H', crc)

    return HEADER + length_field + cmd_field + payload + crc_field


def build_frame_ring(device_id: str, ring_size: int = 16) -> List[bytes]:
    """Pre-build a ring of valid sensor frames to avoid client JSON/CRC bottlenecks in saturation mode."""
    return [build_frame(device_id) for _ in range(max(1, ring_size))]


def build_config_probe_frame() -> bytes:
    """Build a CMD_CONFIG (0x03) request frame with empty payload."""
    length_field = struct.pack('>H', 0)
    cmd_field = bytes([CMD_CONFIG])
    crc = crc16(length_field + cmd_field)
    return HEADER + length_field + cmd_field + struct.pack('>H', crc)


async def read_config_response(reader: asyncio.StreamReader) -> tuple:
    """Read and validate one complete CMD_CONFIG response frame from reader.

    Returns (cmd, payload_bytes).
    """
    hdr = await reader.readexactly(2)
    if hdr != HEADER:
        raise ValueError(f"Invalid frame header: {hdr.hex()}")
    len_bytes = await reader.readexactly(2)
    (plen,) = struct.unpack('>H', len_bytes)
    cmd_bytes = await reader.readexactly(1)
    cmd = cmd_bytes[0]
    payload = await reader.readexactly(plen)
    crc_bytes = await reader.readexactly(2)
    (got_crc,) = struct.unpack('>H', crc_bytes)
    exp_crc = crc16(len_bytes + cmd_bytes + payload)
    if exp_crc != got_crc:
        raise ValueError(f"CRC mismatch: exp={exp_crc:#x} got={got_crc:#x}")
    return cmd, payload


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


@dataclass
class ConnMetrics:
    """Per-connection counters."""

    sent: int = 0
    connect_errors: int = 0
    send_errors: int = 0
    latencies: list = field(default_factory=list)  # list[float] in seconds


@dataclass
class GlobalMetrics:
    """Aggregated test metrics."""

    start_time: float = 0.0
    end_time: float = 0.0
    total_sent: int = 0
    total_connect_errors: int = 0
    total_send_errors: int = 0
    all_latencies: list = field(default_factory=list)
    _sorted_cache: Optional[list] = field(default=None, init=False, repr=False)

    @property
    def duration(self) -> float:
        return self.end_time - self.start_time

    @property
    def qps(self) -> float:
        return self.total_sent / self.duration if self.duration > 0 else 0.0

    @property
    def avg_latency(self) -> Optional[float]:
        if not self.all_latencies:
            return None
        return sum(self.all_latencies) / len(self.all_latencies)

    @property
    def p50_latency(self) -> Optional[float]:
        return self._percentile(50)

    @property
    def p99_latency(self) -> Optional[float]:
        return self._percentile(99)

    @property
    def error_rate(self) -> float:
        total = self.total_sent + self.total_send_errors
        if total == 0:
            return 0.0
        return self.total_send_errors / total * 100.0

    def _percentile(self, pct: float) -> Optional[float]:
        if not self.all_latencies:
            return None
        if self._sorted_cache is None or len(self._sorted_cache) != len(self.all_latencies):
            self._sorted_cache = sorted(self.all_latencies)
        latencies = self._sorted_cache
        idx = int(len(latencies) * pct / 100.0)
        if idx >= len(latencies):
            idx = len(latencies) - 1
        return latencies[idx]


@dataclass
class ProbeMetrics:
    """Aggregated metrics for CMD_CONFIG (0x03) request/response RTT probe."""

    total_probes: int = 0
    successful_probes: int = 0
    timeouts: int = 0
    errors: int = 0
    rtt_latencies: list = field(default_factory=list)  # list[float] in seconds

    @property
    def avg_rtt(self) -> Optional[float]:
        if not self.rtt_latencies:
            return None
        return sum(self.rtt_latencies) / len(self.rtt_latencies)

    @property
    def p50_rtt(self) -> Optional[float]:
        return self._percentile(50)

    @property
    def p99_rtt(self) -> Optional[float]:
        return self._percentile(99)

    @property
    def min_rtt(self) -> Optional[float]:
        return min(self.rtt_latencies) if self.rtt_latencies else None

    @property
    def max_rtt(self) -> Optional[float]:
        return max(self.rtt_latencies) if self.rtt_latencies else None

    def _percentile(self, pct: float) -> Optional[float]:
        if not self.rtt_latencies:
            return None
        lat = sorted(self.rtt_latencies)
        idx = int(len(lat) * pct / 100.0)
        if idx >= len(lat):
            idx = len(lat) - 1
        return lat[idx]


async def run_config_probe(
    host: str,
    port: int,
    interval: float,
    timeout: float,
    stop_event: asyncio.Event,
    probe_metrics: ProbeMetrics,
):
    """Periodically send CMD_CONFIG (0x03) to measure true gateway RTT under load."""
    req_frame = build_config_probe_frame()

    # Small warmup delay to let background load establish
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=min(0.2, interval))
        return
    except asyncio.TimeoutError:
        pass

    reader: Optional[asyncio.StreamReader] = None
    writer: Optional[asyncio.StreamWriter] = None

    async def cleanup_conn():
        nonlocal reader, writer
        if writer is not None:
            try:
                writer.close()
                await writer.wait_closed()
            except OSError:
                pass
        reader = None
        writer = None

    while not stop_event.is_set():
        if writer is None:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(host, port),
                    timeout=timeout,
                )
            except asyncio.TimeoutError:
                probe_metrics.total_probes += 1
                probe_metrics.timeouts += 1
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=interval)
                    break
                except asyncio.TimeoutError:
                    continue
            except Exception:
                probe_metrics.total_probes += 1
                probe_metrics.errors += 1
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=interval)
                    break
                except asyncio.TimeoutError:
                    continue

        probe_metrics.total_probes += 1
        t0 = time.perf_counter()
        try:
            writer.write(req_frame)
            await writer.drain()

            cmd, payload = await asyncio.wait_for(
                read_config_response(reader),
                timeout=timeout,
            )
            if cmd != CMD_CONFIG:
                probe_metrics.errors += 1
                await cleanup_conn()
            else:
                elapsed = time.perf_counter() - t0
                probe_metrics.successful_probes += 1
                probe_metrics.rtt_latencies.append(elapsed)
        except asyncio.TimeoutError:
            probe_metrics.timeouts += 1
            await cleanup_conn()
        except Exception:
            probe_metrics.errors += 1
            await cleanup_conn()

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
            break
        except asyncio.TimeoutError:
            pass

    await cleanup_conn()


@dataclass
class GatewayProcSnapshot:
    """Gateway process CPU/RSS + optional SIGUSR1 telemetry snapshot."""

    wall_time: float = 0.0
    cpu_sec: Optional[float] = None
    rss_kb: Optional[int] = None
    threads: Optional[int] = None
    stats: Optional[Dict[str, int]] = None


def _proc_catches_sigusr1(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/status", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("SigCgt:"):
                    mask = int(line.split(":", 1)[1].strip(), 16)
                    return bool(mask & (1 << (int(signal.SIGUSR1) - 1)))
    except OSError:
        return False
    return False


def _read_proc_cpu_rss(pid: int) -> Tuple[Optional[float], Optional[int], Optional[int]]:
    cpu_sec = None
    rss_kb = None
    threads = None
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8") as f:
            raw = f.read()
        rparen = raw.rfind(")")
        if rparen != -1:
            fields = raw[rparen + 2:].split()
            utime = int(fields[11])
            stime = int(fields[12])
            clk = os.sysconf("SC_CLK_TCK")
            cpu_sec = (utime + stime) / float(clk)
    except (OSError, ValueError, IndexError):
        pass

    try:
        with open(f"/proc/{pid}/status", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    rss_kb = int(line.split()[1])
                elif line.startswith("Threads:"):
                    threads = int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass

    return cpu_sec, rss_kb, threads


_STATS_KV_RE = re.compile(r"([a-z_]+)=(\d+)")


def _count_sigusr1_lines(log_path: str) -> Tuple[int, Optional[str]]:
    if not log_path or not os.path.isfile(log_path):
        return 0, None
    cnt = 0
    last = None
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if "stats[sigusr1]:" in line:
                    cnt += 1
                    last = line.strip()
    except OSError:
        return 0, None
    return cnt, last


def take_gateway_snapshot(pid: int, log_path: str) -> Optional[GatewayProcSnapshot]:
    """Capture /proc CPU+RSS and (if supported by binary) SIGUSR1 internal counters."""
    if pid <= 0 or not os.path.exists(f"/proc/{pid}/stat"):
        return None

    snap = GatewayProcSnapshot(wall_time=time.monotonic())
    snap.cpu_sec, snap.rss_kb, snap.threads = _read_proc_cpu_rss(pid)

    if _proc_catches_sigusr1(pid):
        prev_cnt, _ = _count_sigusr1_lines(log_path)
        try:
            os.kill(pid, signal.SIGUSR1)
        except OSError:
            return snap

        last_line = None
        for _ in range(25):
            cur_cnt, cur_last = _count_sigusr1_lines(log_path)
            if cur_cnt > prev_cnt and cur_last is not None:
                last_line = cur_last
                break
            time.sleep(0.04)

        if last_line is not None:
            idx = last_line.find("stats[sigusr1]:")
            tail = last_line[idx:] if idx >= 0 else last_line
            snap.stats = {k: int(v) for k, v in _STATS_KV_RE.findall(tail)}

    return snap

# ---------------------------------------------------------------------------
# Single connection coroutine
# ---------------------------------------------------------------------------

PROGRESS_INTERVAL = 5.0  # seconds between live status lines
MAX_LATENCY_SAMPLES_PER_CONN = 2000


async def run_connection(
    conn_id: int,
    host: str,
    port: int,
    fps: float,
    duration: float,
    batch_size: int,
    prebuild: bool,
    metrics: list,  # out param: list of ConnMetrics
    stop_event: asyncio.Event,
):
    """One async TCP connection sending frames at *fps* Hz (or unthrottled when fps <= 0)."""
    cm = ConnMetrics()
    metrics.append(cm)
    device_id = f"stress_{conn_id:05d}"
    unlimited = fps <= 0
    interval = 0.0 if unlimited else (1.0 / fps)
    batch_n = max(1, batch_size)
    use_prebuilt = prebuild or unlimited or batch_n > 1
    frame_ring = build_frame_ring(device_id, 16) if use_prebuilt else []
    ring_len = len(frame_ring)
    ring_idx = 0

    # Connect with retry
    for attempt in range(3):
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port),
                timeout=5.0,
            )
            break
        except (OSError, asyncio.TimeoutError):
            if attempt == 2:
                cm.connect_errors += 1
                return
            await asyncio.sleep(0.5 * (attempt + 1))
    else:
        return

    deadline = time.monotonic() + duration
    batches_done = 0
    try:
        while not stop_event.is_set():
            now = time.monotonic()
            if now >= deadline:
                break

            t0 = time.perf_counter()
            if batch_n == 1:
                if use_prebuilt:
                    payload_bytes = frame_ring[ring_idx]
                    ring_idx = (ring_idx + 1) % ring_len
                else:
                    payload_bytes = build_frame(device_id)
            else:
                chunks = []
                for _ in range(batch_n):
                    chunks.append(frame_ring[ring_idx])
                    ring_idx = (ring_idx + 1) % ring_len
                payload_bytes = b"".join(chunks)

            try:
                writer.write(payload_bytes)
                await writer.drain()
                elapsed = time.perf_counter() - t0
                cm.sent += batch_n
                if len(cm.latencies) < MAX_LATENCY_SAMPLES_PER_CONN or (batches_done & 15) == 0:
                    cm.latencies.append(elapsed / batch_n)
            except OSError:
                cm.send_errors += batch_n
                break

            batches_done += 1
            if unlimited:
                # Yield periodically so RTT probe and sibling coroutines stay fair
                if (batches_done & 3) == 0:
                    await asyncio.sleep(0)
            else:
                next_tick = t0 + interval * batch_n
                sleep_for = next_tick - time.perf_counter()
                if sleep_for > 0:
                    await asyncio.sleep(sleep_for)
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Live status printer
# ---------------------------------------------------------------------------


async def progress_reporter(
    metrics: list,
    global_metrics: GlobalMetrics,
    probe_metrics: Optional[ProbeMetrics],
    stop_event: asyncio.Event,
    lock: asyncio.Lock,
):
    """Periodically print live stats."""
    last_total = 0
    last_time = time.monotonic()

    while not stop_event.is_set():
        await asyncio.sleep(PROGRESS_INTERVAL)
        async with lock:
            if metrics:
                total_sent = sum(m.sent for m in metrics)
                total_errs = sum(m.send_errors for m in metrics)
            else:
                total_sent = 0
                total_errs = 0

        now = time.monotonic()
        elapsed = now - last_time
        instant_rate = (total_sent - last_total) / elapsed if elapsed > 0 else 0

        probe_info = ""
        if probe_metrics and probe_metrics.total_probes > 0:
            last_rtt = (
                f"{probe_metrics.rtt_latencies[-1] * 1000:.2f}ms"
                if probe_metrics.rtt_latencies
                else "N/A"
            )
            probe_info = (
                f"  probe={probe_metrics.successful_probes}/{probe_metrics.total_probes} "
                f"(last_rtt={last_rtt})"
            )

        print(
            f"  [live] sent={total_sent}  send_errors={total_errs}  "
            f"send_rate={instant_rate:.1f}fps  elapsed={now - global_metrics.start_time:.0f}s{probe_info}",
            flush=True,
        )
        last_total = total_sent
        last_time = now


# ---------------------------------------------------------------------------
# Report generator
# ---------------------------------------------------------------------------


def generate_report(
    global_metrics: GlobalMetrics,
    conn_metrics: list,
    probe_metrics: Optional[ProbeMetrics],
    gw_before: Optional[GatewayProcSnapshot],
    gw_after: Optional[GatewayProcSnapshot],
    args: argparse.Namespace,
    report_path: str,
):
    """Generate a plain-text stress report with explicit terminology and caliber."""
    lines = []
    sep = "=" * 60
    unlimited = args.fps <= 0
    fps_desc = "unlimited (saturation)" if unlimited else f"{args.fps} per connection"

    lines.append(sep)
    lines.append("  IoT Gateway Stress Test Report")
    lines.append(sep)
    lines.append("")
    lines.append(f"  Target:         {args.host}:{args.port}")
    lines.append(f"  Connections:    {args.connections} (workers={args.workers}, batch_size={args.batch_size})")
    lines.append(f"  Target FPS:     {fps_desc}")
    lines.append(f"  Target Duration:{args.duration}s")
    lines.append(f"  Actual Duration:{global_metrics.duration:.2f}s")
    lines.append("")

    lines.append("--- 客户端发送速率 (Client Send Rate) ---")
    lines.append(f"  Total frames sent:     {global_metrics.total_sent}")
    lines.append(f"  Send errors:           {global_metrics.total_send_errors}")
    lines.append(f"  Connect failures:      {global_metrics.total_connect_errors}")
    if not unlimited:
        lines.append(f"  Target send rate:      {args.connections * args.fps:,.1f} frames/s")
    lines.append(f"  Client send rate:      {global_metrics.qps:,.1f} frames/s")
    if not unlimited:
        target_total = args.connections * args.fps * args.duration
        if target_total > 0:
            achievement = (global_metrics.total_sent / target_total) * 100.0
            lines.append(f"  Rate achievement:      {achievement:.1f}% (理论目标 {target_total:,.0f} 帧)")
    lines.append(f"  发送错误率 (Send error rate): {global_metrics.error_rate:.2f}% (仅统计客户端 socket 异常)")
    lines.append("")

    lines.append("--- 客户端构帧及发送耗时 (Client Frame Build & Drain Time) ---")
    lines.append("  [口径说明: 测定区间为 Python 组包至写入本地内核发送缓冲区（批量时折算至单帧），非网关端到端处理延迟]")
    if global_metrics.avg_latency is not None:
        lines.append(f"  Avg latency:           {global_metrics.avg_latency * 1000:.3f} ms")
    if global_metrics.p50_latency is not None:
        lines.append(f"  P50 latency:           {global_metrics.p50_latency * 1000:.3f} ms")
    if global_metrics.p99_latency is not None:
        lines.append(f"  P99 latency:           {global_metrics.p99_latency * 1000:.3f} ms")
    if global_metrics.all_latencies:
        lines.append(f"  Min latency:           {min(global_metrics.all_latencies) * 1000:.3f} ms")
        lines.append(f"  Max latency:           {max(global_metrics.all_latencies) * 1000:.3f} ms")
    lines.append("")

    if probe_metrics is not None and probe_metrics.total_probes > 0:
        lines.append("--- 配置请求往返时延探针 (0x03 RTT Probe under Load) ---")
        lines.append("  [口径说明: 在背景 0x01 负载下定时向网关发起 CMD_CONFIG 请求，经 epoll->parser->queue->worker->self-pipe->send 全链路返回]")
        lines.append(f"  Total probes:          {probe_metrics.total_probes}")
        lines.append(f"  Successful probes:     {probe_metrics.successful_probes}")
        lines.append(f"  Timeouts:              {probe_metrics.timeouts}")
        lines.append(f"  Errors:                {probe_metrics.errors}")
        succ_rate = (
            (probe_metrics.successful_probes / probe_metrics.total_probes * 100.0)
            if probe_metrics.total_probes > 0
            else 0.0
        )
        lines.append(f"  Probe success rate:    {succ_rate:.1f}%")
        if probe_metrics.avg_rtt is not None:
            lines.append(f"  Avg RTT:               {probe_metrics.avg_rtt * 1000:.3f} ms")
        if probe_metrics.p50_rtt is not None:
            lines.append(f"  P50 RTT:               {probe_metrics.p50_rtt * 1000:.3f} ms")
        if probe_metrics.p99_rtt is not None:
            lines.append(f"  P99 RTT:               {probe_metrics.p99_rtt * 1000:.3f} ms")
        if probe_metrics.min_rtt is not None:
            lines.append(f"  Min RTT:               {probe_metrics.min_rtt * 1000:.3f} ms")
        if probe_metrics.max_rtt is not None:
            lines.append(f"  Max RTT:               {probe_metrics.max_rtt * 1000:.3f} ms")
        lines.append("")

    if gw_before is not None and gw_after is not None:
        lines.append("--- 网关进程资源与闭环统计 (Gateway Process & SIGUSR1 Closed-Loop) ---")
        wall_dt = max(0.001, gw_after.wall_time - gw_before.wall_time)
        if gw_before.cpu_sec is not None and gw_after.cpu_sec is not None:
            cpu_dt = max(0.0, gw_after.cpu_sec - gw_before.cpu_sec)
            cpu_pct = (cpu_dt / wall_dt) * 100.0
            lines.append(f"  Gateway CPU time:      {cpu_dt:.3f} s ({cpu_pct:.1f}% of 1 core, threads={gw_after.threads})")
            if global_metrics.total_sent > 0:
                cpu_per_10k = (cpu_dt * 1000.0) / (global_metrics.total_sent / 10000.0)
                lines.append(f"  CPU cost / 10k frames: {cpu_per_10k:.2f} ms")
        if gw_before.rss_kb is not None and gw_after.rss_kb is not None:
            rss_delta = gw_after.rss_kb - gw_before.rss_kb
            lines.append(f"  Gateway VmRSS:         {gw_before.rss_kb} -> {gw_after.rss_kb} kB (delta {rss_delta:+d} kB)")

        if gw_before.stats is not None and gw_after.stats is not None:
            b = gw_before.stats
            a = gw_after.stats
            d_frames = a.get("frames_ok", 0) - b.get("frames_ok", 0)
            d_qpush = a.get("q_push", 0) - b.get("q_push", 0)
            d_qpop = a.get("q_pop", 0) - b.get("q_pop", 0)
            d_qdrop = a.get("q_drop", 0) - b.get("q_drop", 0)
            d_dl_ok = a.get("dl_ok", 0) - b.get("dl_ok", 0)
            d_dl_err = a.get("dl_err", 0) - b.get("dl_err", 0)
            d_mqtt_pub = a.get("mqtt_pub", 0) - b.get("mqtt_pub", 0)
            d_mqtt_cached = a.get("mqtt_cached", 0) - b.get("mqtt_cached", 0)
            d_mqtt_evict = a.get("mqtt_evict", 0) - b.get("mqtt_evict", 0)
            d_crc_err = a.get("crc_err", 0) - b.get("crc_err", 0)
            expected_frames = global_metrics.total_sent + (
                probe_metrics.successful_probes if probe_metrics else 0
            )
            server_rate = d_frames / global_metrics.duration if global_metrics.duration > 0 else 0.0
            lines.append(f"  Gateway Δframes_ok:    {d_frames} (client total={expected_frames}, rate={server_rate:,.1f} frames/s)")
            lines.append(f"  Gateway queue:         Δq_push={d_qpush}  Δq_pop={d_qpop}  Δq_drop={d_qdrop}  q_depth_end={a.get('q_depth', 0)}")
            lines.append(f"  Gateway downlink:      Δdl_ok={d_dl_ok}  Δdl_err={d_dl_err}  Δcrc_err={d_crc_err}")
            lines.append(f"  Gateway MQTT:          Δmqtt_pub={d_mqtt_pub}  Δmqtt_cached={d_mqtt_cached}  Δmqtt_evict={d_mqtt_evict}")
        lines.append("")

    lines.append("--- Connections ---")
    successful_conns = sum(1 for m in conn_metrics if m.connect_errors == 0)
    failed_conns = sum(1 for m in conn_metrics if m.connect_errors > 0)
    lines.append(f"  Successful connections:{successful_conns}")
    lines.append(f"  Failed connections:    {failed_conns}")

    if successful_conns > 0:
        avg_frames_per_conn = global_metrics.total_sent / successful_conns
        lines.append(f"  Avg frames/conn:       {avg_frames_per_conn:.1f}")
    lines.append("")

    lines.append("--- Test Parameters ---")
    lines.append(f"  Host:           {args.host}")
    lines.append(f"  Port:           {args.port}")
    lines.append(f"  Connections:    {args.connections}")
    lines.append(f"  Workers:        {args.workers}")
    lines.append(f"  Batch Size:     {args.batch_size}")
    lines.append(f"  FPS per conn:   {fps_desc}")
    lines.append(f"  Duration:       {args.duration}s")
    if getattr(args, "probe_interval", 0) > 0:
        lines.append(f"  Probe Interval: {args.probe_interval}s (timeout {args.probe_timeout}s)")
    lines.append("")
    lines.append(sep)

    report = "\n".join(lines)
    print(report)

    report_dir = os.path.dirname(os.path.abspath(report_path))
    os.makedirs(report_dir, exist_ok=True)
    with open(report_path, "w") as f:
        f.write(report + "\n")

    print(f"\nReport saved to: {os.path.abspath(report_path)}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def parse_args():
    parser = argparse.ArgumentParser(
        description="IoT Gateway TCP Stress Test (asyncio)"
    )

    parser.add_argument("--host", default="127.0.0.1", help="Gateway host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8080, help="Gateway TCP port (default: 8080)")
    parser.add_argument(
        "--connections", "-c", type=int, default=100,
        help="Number of concurrent connections (default: 100)",
    )
    parser.add_argument(
        "--fps", "-f", type=float, default=10,
        help="Frames per second per connection; 0 for unlimited saturation mode (default: 10)",
    )
    parser.add_argument(
        "--duration", "-d", type=float, default=60,
        help="Test duration in seconds (default: 60)",
    )
    parser.add_argument(
        "--batch-size", "-b", type=int, default=1,
        help="Frames written per socket drain (default: 1; e.g. 8~16 for saturation mode)",
    )
    parser.add_argument(
        "--workers", "-w", type=int, default=1,
        help="Number of client worker processes to bypass Python GIL (default: 1)",
    )
    parser.add_argument(
        "--prebuild", action="store_true",
        help="Pre-build a 16-frame sample ring per connection (auto-enabled when --fps 0 or --batch-size > 1)",
    )
    parser.add_argument(
        "--gateway-pid", type=int, default=0,
        help="Optional gateway PID to sample /proc CPU+RSS and SIGUSR1 closed-loop stats",
    )
    parser.add_argument(
        "--gateway-log", default="logs/gateway.log",
        help="Gateway log path for SIGUSR1 snapshot parsing (default: logs/gateway.log)",
    )
    parser.add_argument(
        "--report", "-r", default="tests/stress_report.txt",
        help="Report output path (default: tests/stress_report.txt)",
    )
    parser.add_argument(
        "--probe-interval", type=float, default=1.0,
        help="Interval between CMD_CONFIG (0x03) RTT probes in seconds (0 to disable, default: 1.0)",
    )
    parser.add_argument(
        "--probe-timeout", type=float, default=2.0,
        help="Timeout for each CMD_CONFIG RTT probe in seconds (default: 2.0)",
    )

    return parser.parse_args()


async def _worker_connections_async(
    conn_id_base: int,
    num_conns: int,
    host: str,
    port: int,
    fps: float,
    duration: float,
    batch_size: int,
    prebuild: bool,
) -> Tuple[int, int, int, int, int, List[float]]:
    stop_event = asyncio.Event()
    metrics: List[ConnMetrics] = []
    tasks = []
    for i in range(num_conns):
        tasks.append(
            asyncio.create_task(
                run_connection(
                    conn_id=conn_id_base + i + 1,
                    host=host,
                    port=port,
                    fps=fps,
                    duration=duration,
                    batch_size=batch_size,
                    prebuild=prebuild,
                    metrics=metrics,
                    stop_event=stop_event,
                )
            )
        )
        if (i + 1) % 100 == 0:
            await asyncio.sleep(0.01)

    try:
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=duration + 2.0)
    except asyncio.TimeoutError:
        pass

    stop_event.set()
    for t in tasks:
        if not t.done():
            t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)

    sent = sum(m.sent for m in metrics)
    conn_errs = sum(m.connect_errors for m in metrics)
    send_errs = sum(m.send_errors for m in metrics)
    succ_conns = sum(1 for m in metrics if m.connect_errors == 0)
    fail_conns = sum(1 for m in metrics if m.connect_errors > 0)
    lats: List[float] = []
    for m in metrics:
        lats.extend(m.latencies)
    if len(lats) > 50000:
        step = max(1, len(lats) // 50000)
        lats = lats[::step]
    return sent, conn_errs, send_errs, succ_conns, fail_conns, lats


def _worker_entry(
    conn_id_base: int,
    num_conns: int,
    host: str,
    port: int,
    fps: float,
    duration: float,
    batch_size: int,
    prebuild: bool,
    out_q: mp.Queue,
):
    res = asyncio.run(
        _worker_connections_async(
            conn_id_base, num_conns, host, port, fps, duration, batch_size, prebuild
        )
    )
    out_q.put(res)


async def main_async(args):
    stop_event = asyncio.Event()
    progress_lock = asyncio.Lock()
    metrics: list = []
    global_metrics = GlobalMetrics()
    probe_metrics = ProbeMetrics()
    unlimited = args.fps <= 0
    workers = max(1, args.workers)

    print("=" * 60)
    print("  IoT Gateway Stress Test")
    print("=" * 60)
    print(f"  Target:          {args.host}:{args.port}")
    print(f"  Connections:     {args.connections} (workers={workers}, batch_size={args.batch_size})")
    print(f"  FPS/conn:        {'unlimited (saturation)' if unlimited else args.fps}")
    print(f"  Duration:        {args.duration}s")
    if not unlimited:
        print(f"  Target send rate:{args.connections * args.fps:,.1f} frames/s")
    if args.probe_interval > 0:
        print(f"  RTT Probe (0x03): every {args.probe_interval}s (timeout {args.probe_timeout}s)")
    if args.gateway_pid > 0:
        print(f"  Gateway PID:     {args.gateway_pid} (log: {args.gateway_log})")
    print("=" * 60)
    print()

    gw_before = take_gateway_snapshot(args.gateway_pid, args.gateway_log) if args.gateway_pid > 0 else None
    global_metrics.start_time = time.monotonic()

    probe_task = None
    if args.probe_interval > 0:
        probe_task = asyncio.create_task(
            run_config_probe(
                host=args.host,
                port=args.port,
                interval=args.probe_interval,
                timeout=args.probe_timeout,
                stop_event=stop_event,
                probe_metrics=probe_metrics,
            )
        )

    if workers == 1:
        reporter_task = asyncio.create_task(
            progress_reporter(metrics, global_metrics, probe_metrics, stop_event, progress_lock)
        )

        tasks = []
        for i in range(args.connections):
            task = asyncio.create_task(
                run_connection(
                    conn_id=i + 1,
                    host=args.host,
                    port=args.port,
                    fps=args.fps,
                    duration=args.duration,
                    batch_size=args.batch_size,
                    prebuild=args.prebuild,
                    metrics=metrics,
                    stop_event=stop_event,
                )
            )
            tasks.append(task)

            if (i + 1) % 100 == 0:
                print(f"  Launched {i + 1}/{args.connections} connections...", flush=True)
                await asyncio.sleep(0.02)

        print(f"  All {args.connections} connections launched.")
        print(f"  Running for {args.duration}s... (Ctrl+C to stop early)")
        print()

        try:
            await asyncio.wait_for(
                asyncio.gather(*tasks),
                timeout=args.duration + 2.0,
            )
        except asyncio.TimeoutError:
            pass

        stop_event.set()
        reporter_task.cancel()
        try:
            await reporter_task
        except asyncio.CancelledError:
            pass

        for t in tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

        global_metrics.end_time = time.monotonic()
        global_metrics.total_sent = sum(m.sent for m in metrics)
        global_metrics.total_connect_errors = sum(m.connect_errors for m in metrics)
        global_metrics.total_send_errors = sum(m.send_errors for m in metrics)
        for m in metrics:
            global_metrics.all_latencies.extend(m.latencies)
    else:
        out_q: mp.Queue = mp.Queue()
        procs: List[mp.Process] = []
        base_c = args.connections // workers
        rem_c = args.connections % workers
        offset = 0
        for w in range(workers):
            cnt = base_c + (1 if w < rem_c else 0)
            if cnt <= 0:
                continue
            p = mp.Process(
                target=_worker_entry,
                args=(
                    offset, cnt, args.host, args.port, args.fps,
                    args.duration, args.batch_size, args.prebuild, out_q,
                ),
            )
            p.start()
            procs.append(p)
            offset += cnt

        print(f"  Spawned {len(procs)} worker processes for {args.connections} connections.")
        print(f"  Running for {args.duration}s...")
        print()

        results = []
        loop = asyncio.get_running_loop()
        for _ in procs:
            res = await loop.run_in_executor(None, out_q.get)
            results.append(res)
        for p in procs:
            p.join(timeout=5.0)

        global_metrics.end_time = time.monotonic()
        stop_event.set()

        for sent, conn_errs, send_errs, succ_conns, fail_conns, lats in results:
            global_metrics.total_sent += sent
            global_metrics.total_connect_errors += conn_errs
            global_metrics.total_send_errors += send_errs
            global_metrics.all_latencies.extend(lats)
            for _ in range(succ_conns):
                metrics.append(ConnMetrics(connect_errors=0))
            for _ in range(fail_conns):
                metrics.append(ConnMetrics(connect_errors=1))

    if probe_task is not None:
        try:
            await probe_task
        except asyncio.CancelledError:
            pass

    gw_after = None
    if args.gateway_pid > 0:
        await asyncio.sleep(0.25)  # allow in-flight frames in task_queue to drain
        gw_after = take_gateway_snapshot(args.gateway_pid, args.gateway_log)

    probe_summary = ""
    if probe_metrics and probe_metrics.total_probes > 0:
        rtt_p99 = f"{probe_metrics.p99_rtt * 1000:.2f}ms" if probe_metrics.p99_rtt else "N/A"
        probe_summary = f"  probe_success={probe_metrics.successful_probes}/{probe_metrics.total_probes}  rtt_p99={rtt_p99}"
    print(
        f"  [final] sent={global_metrics.total_sent}  "
        f"send_errors={global_metrics.total_send_errors}  "
        f"send_rate={global_metrics.qps:,.1f}fps"
        f"{probe_summary}",
        flush=True,
    )

    generate_report(global_metrics, metrics, probe_metrics, gw_before, gw_after, args, args.report)


def main():
    args = parse_args()
    try:
        asyncio.run(main_async(args))
    except KeyboardInterrupt:
        print("\nInterrupted.", flush=True)


if __name__ == "__main__":
    main()

