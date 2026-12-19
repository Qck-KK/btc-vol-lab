"""Binance USDT-M futures recorder: 1s top-N book snapshots + aggTrades -> Parquet.

Config via env vars: SYMBOL, WS_URL, LEVELS, DATA_DIR, FLUSH_SEC, SNAP_SEC,
STREAM_TIMEOUT, STALL_EXIT_SEC, HEARTBEAT_SEC, MAX_BACKOFF_SEC,
CLOCK_URL, CLOCK_PROBE_SEC, CLOCK_FIRST_SEC, CLOCK_SAMPLES.
Layout: DATA_DIR/{book,trades,clock}/date=YYYY-MM-DD/{kind}-{first_ts_ms}.parquet

Timestamps (all int ms since epoch, UTC):
  book.ts         local sampling slot (floored to SNAP_SEC)
  book.event_ts   Binance E of the depth update the snapshot was taken from
  book.recv_ts    local wall time that depth update was received
  trades.ts       Binance T (trade time)
  trades.event_ts Binance E (event time)
  trades.recv_ts  local wall time the message was received
  trades.agg_id   Binance a (aggregate trade id, consecutive: a gap means lost messages)
  trades.first_id, trades.last_id   Binance f / l (first / last trade id in the aggregate)
  clock.ts        local wall time at the midpoint of the lowest-RTT request of a probe
  clock.server_ts Binance serverTime of that request
  clock.offset_ms clock.ts - clock.server_ts, positive = local clock fast. Exchange time of
                  a local timestamp (book.ts, recv_ts) = local - offset (interpolate between probes)
  clock.rtt_ms    round trip of that request; |error of offset_ms| <= rtt_ms / 2
  clock.n_ok      requests in the probe that returned a valid serverTime

Watchdogs:
  - per stream: no message for STREAM_TIMEOUT s -> close socket and reconnect
  - no message on ANY stream for STALL_EXIT_SEC s -> flush and exit(1) (runit restarts us)
  - event loop not ticking for STALL_EXIT_SEC s (checked from a separate thread)
    -> os._exit(2) without flushing, since the loop that owns the buffers is stuck
"""
import asyncio
import http.client
import json
import logging
import os
import signal
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import websockets

SYMBOL = os.getenv("SYMBOL", "btcusdt").lower()
# Binance splits futures streams by route (2026): book data on /public, trades on /market.
# An unrouted connection only delivers /public streams, so trades need their own socket.
WS_URL = os.getenv("WS_URL", "wss://fstream.binance.com").rstrip("/")
LEVELS = int(os.getenv("LEVELS", "10"))
DATA_DIR = Path(os.getenv("DATA_DIR", "data/raw"))
FLUSH_SEC = float(os.getenv("FLUSH_SEC", "600"))
SNAP_SEC = float(os.getenv("SNAP_SEC", "1"))
STREAM_TIMEOUT = float(os.getenv("STREAM_TIMEOUT", "30"))   # per-stream silence -> reconnect
STALL_EXIT_SEC = float(os.getenv("STALL_EXIT_SEC", "120"))  # global stall -> exit for supervisor
HEARTBEAT_SEC = float(os.getenv("HEARTBEAT_SEC", "60"))
MAX_BACKOFF_SEC = float(os.getenv("MAX_BACKOFF_SEC", "8"))  # cap for reconnect wait (1,2,4,8,8,...)
CLOCK_URL = os.getenv("CLOCK_URL", "https://fapi.binance.com/fapi/v1/time")
CLOCK_PROBE_SEC = float(os.getenv("CLOCK_PROBE_SEC", "3600"))  # local vs Binance clock, 0 = off
CLOCK_FIRST_SEC = float(os.getenv("CLOCK_FIRST_SEC", "10"))    # first probe this long after start
CLOCK_SAMPLES = int(os.getenv("CLOCK_SAMPLES", "5"))           # requests per probe, lowest RTT kept
STALE_SEC = 5.0      # skip snapshots if the book has not updated for this long

STREAMS = {"book": ("public", "depth20@100ms"), "trades": ("market", "aggTrade")}

BOOK_COLS = ["ts", "event_ts", "recv_ts"]
for side in ("bid", "ask"):
    for i in range(LEVELS):
        BOOK_COLS += [f"{side}_px_{i}", f"{side}_sz_{i}"]
TRADE_COLS = ["ts", "event_ts", "recv_ts", "price", "qty", "is_buyer_maker", "agg_id", "first_id", "last_id"]
CLOCK_COLS = ["ts", "server_ts", "offset_ms", "rtt_ms", "n_ok"]

log = logging.getLogger("recorder")


def fmt_age(t):
    if not t:
        return "never"
    return f"{time.strftime('%H:%M:%S', time.localtime(t))} ({time.time() - t:.1f}s ago)"


def probe_clock():
    """Compare the local clock with Binance serverTime. Blocking: run it in a thread.

    CLOCK_SAMPLES requests share one keep-alive connection, so the TCP/TLS handshake is not
    inside the timed part. Returns (local_mid_ms, server_ms, offset_ms, rtt_ms, n_ok) for the
    lowest-RTT request; the RTT comes from the monotonic clock, so a wall-clock step during a
    request cannot distort it.
    """
    u = urllib.parse.urlsplit(CLOCK_URL)
    cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    path = u.path + (f"?{u.query}" if u.query else "")
    conn = cls(u.netloc, timeout=10)
    best, n_ok, err = None, 0, None
    try:
        for i in range(CLOCK_SAMPLES):
            if i:
                time.sleep(0.2)
            try:
                if conn.sock is None:
                    conn.connect()
                t0 = time.time_ns()
                m0 = time.monotonic_ns()
                conn.request("GET", path)
                resp = conn.getresponse()
                body = resp.read()
                rtt_ms = (time.monotonic_ns() - m0) / 1e6
                if resp.status != 200:
                    err = RuntimeError(f"HTTP {resp.status}: {body[:100]!r}")
                    continue
                server_ms = int(json.loads(body)["serverTime"])
            except (OSError, http.client.HTTPException, ValueError, KeyError) as e:
                err = e
                conn.close()
                continue
            n_ok += 1
            if best is None or rtt_ms < best[3]:
                mid_ms = t0 / 1e6 + rtt_ms / 2
                best = (int(round(mid_ms)), server_ms, mid_ms - server_ms, rtt_ms)
    finally:
        conn.close()
    if best is None:
        raise err or RuntimeError("no clock sample")
    return (*best, n_ok)


class Recorder:
    def __init__(self):
        self.book = None          # (E, recv_ms, bids, asks)
        self.book_recv = 0.0
        self.snaps, self.trades, self.clock = [], [], []
        self.last_clock = "n/a"   # last measured clock offset, for the heartbeat line
        self.last_snap_ts = 0
        self.stop = asyncio.Event()
        self.exit_code = 0
        self.started = time.time()
        self.last_msg = {name: 0.0 for name in STREAMS}   # wall time of last message per stream
        self.msg_count = {name: 0 for name in STREAMS}
        self.loop_tick = time.monotonic()                 # touched by the event loop every ~1s

    def on_msg(self, raw, recv_ms):
        d = json.loads(raw)
        d = d.get("data", d)
        e = d.get("e")
        if e == "depthUpdate":
            self.book = (d["E"], recv_ms, d["b"], d["a"])
            self.book_recv = recv_ms / 1000
        elif e == "aggTrade":
            self.trades.append((d["T"], d.get("E"), recv_ms, float(d["p"]), float(d["q"]), bool(d["m"]),
                                d.get("a"), d.get("f"), d.get("l")))

    async def reader(self, name):
        route, stream = STREAMS[name]
        url = f"{WS_URL}/{route}/stream?streams={SYMBOL}@{stream}"
        backoff = 1
        while True:
            try:
                async with websockets.connect(url, max_queue=4096, close_timeout=2,
                                              open_timeout=15, ping_interval=20, ping_timeout=20) as ws:
                    log.info("connected %s", url)
                    backoff = 1
                    while True:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), STREAM_TIMEOUT)
                        except asyncio.TimeoutError:
                            log.warning("watchdog: %s silent for %.0fs, reconnecting", name, STREAM_TIMEOUT)
                            break
                        t = time.time()
                        self.last_msg[name] = t
                        self.msg_count[name] += 1
                        self.on_msg(raw, int(t * 1000))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - any failure -> reconnect
                log.warning("%s ws error: %r; reconnect in %ss", name, e, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF_SEC)

    async def sampler(self):
        while True:
            await asyncio.sleep(SNAP_SEC - time.time() % SNAP_SEC + 0.02)
            self.loop_tick = time.monotonic()
            now = time.time()
            if self.book is None or now - self.book_recv > STALE_SEC:
                continue
            ev, recv_ms, b, a = self.book
            b = sorted(((float(p), float(q)) for p, q in b), reverse=True)[:LEVELS]
            a = sorted((float(p), float(q)) for p, q in a)[:LEVELS]
            if len(b) < LEVELS or len(a) < LEVELS:
                continue
            ts = int(now // SNAP_SEC * SNAP_SEC * 1000)
            if ts <= self.last_snap_ts:  # coarse timers (Windows) can wake twice in one slot
                continue
            self.last_snap_ts = ts
            row = [ts, ev, recv_ms]
            for p, q in b + a:
                row += [p, q]
            self.snaps.append(row)

    async def monitor(self):
        """Heartbeat log line + exit when no stream has delivered anything for STALL_EXIT_SEC."""
        next_hb = time.time() + HEARTBEAT_SEC
        while True:
            await asyncio.sleep(5)
            now = time.time()
            newest = max(self.last_msg.values()) or self.started
            if now - newest > STALL_EXIT_SEC:
                log.error("watchdog: no message on any stream for %.0fs, exiting for restart", now - newest)
                self.exit_code = 1
                self.stop.set()
                return
            if now >= next_hb:
                next_hb = now + HEARTBEAT_SEC
                log.info("heartbeat book_last=%s trades_last=%s msgs book=%d trades=%d buffered book=%d trades=%d"
                         " clock=%s",
                         fmt_age(self.last_msg["book"]), fmt_age(self.last_msg["trades"]),
                         self.msg_count["book"], self.msg_count["trades"], len(self.snaps), len(self.trades),
                         self.last_clock)
                self.msg_count = {name: 0 for name in STREAMS}

    async def flusher(self):
        while True:
            await asyncio.sleep(FLUSH_SEC)
            self.flush()

    async def clock_prober(self):
        """Every CLOCK_PROBE_SEC, measure local clock minus Binance server time (one clock row)."""
        if CLOCK_PROBE_SEC <= 0:
            return
        await asyncio.sleep(CLOCK_FIRST_SEC)
        while True:
            try:
                ts, server_ts, offset, rtt, n_ok = await asyncio.to_thread(probe_clock)
                self.clock.append([ts, server_ts, round(offset, 1), round(rtt, 1), n_ok])
                self.last_clock = f"{offset:+.0f}ms"
                log.info("clock offset=%+.1fms rtt=%.1fms (best of %d)", offset, rtt, n_ok)
            except Exception as e:  # noqa: BLE001 - a failed probe must never stop recording
                log.warning("clock probe failed: %r", e)
            await asyncio.sleep(CLOCK_PROBE_SEC)

    def flush(self):
        for kind, rows, cols in (("book", self.snaps, BOOK_COLS), ("trades", self.trades, TRADE_COLS),
                                 ("clock", self.clock, CLOCK_COLS)):
            if not rows:
                if kind != "clock":  # clock rows come once per CLOCK_PROBE_SEC, so empty is normal
                    log.warning("no %s rows since last flush - check the %s stream", kind, kind)
                continue
            ts0 = rows[0][0]
            day = time.strftime("%Y-%m-%d", time.gmtime(ts0 / 1000))
            d = DATA_DIR / kind / f"date={day}"
            d.mkdir(parents=True, exist_ok=True)
            table = pa.table({c: [r[i] for r in rows] for i, c in enumerate(cols)})
            tmp = d / f".{kind}-{ts0}.tmp"
            pq.write_table(table, tmp, compression="zstd")
            tmp.rename(d / f"{kind}-{ts0}.parquet")
            log.info("flushed %d %s rows", len(rows), kind)
            rows.clear()


def loop_watchdog(rec):
    """Runs in its own thread: kills the process if the asyncio loop stops ticking."""
    while True:
        time.sleep(10)
        stalled = time.monotonic() - rec.loop_tick
        if stalled > STALL_EXIT_SEC:
            log.critical("watchdog: event loop stalled for %.0fs, hard exit", stalled)
            logging.shutdown()
            os._exit(2)


async def main():
    rec = Recorder()
    loop = asyncio.get_running_loop()
    for s in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(s, rec.stop.set)
        except NotImplementedError:  # Windows: Ctrl+C raises KeyboardInterrupt instead
            pass
    threading.Thread(target=loop_watchdog, args=(rec,), daemon=True, name="loop-watchdog").start()
    tasks = [asyncio.create_task(c) for c in (
        rec.reader("book"), rec.reader("trades"), rec.sampler(), rec.monitor(), rec.flusher(),
        rec.clock_prober())]
    try:
        await rec.stop.wait()
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        rec.flush()
    return rec.exit_code


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        pass
