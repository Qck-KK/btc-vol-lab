# Read-only health check of the phone recorder + clock calibration (envelope vs probe) + agg_id continuity.
cd ~/btc-recorder || exit 1
SVC=$PREFIX/var/service/btc-recorder
echo "== $(date -u +%FT%T.%3NZ)"; sv status $SVC
tail -n 6 $PREFIX/var/log/btc-recorder/current
python -u - << 'PY'
import glob, http.client, json, time
import pyarrow.parquet as pq

def probe(n=10):
    conn = http.client.HTTPSConnection("fapi.binance.com", timeout=10); conn.connect()
    best = None
    for i in range(n):
        t0 = time.time_ns(); m0 = time.monotonic_ns()
        conn.request("GET", "/fapi/v1/time"); r = conn.getresponse(); b = r.read()
        rtt = (time.monotonic_ns() - m0) / 1e6
        off = t0 / 1e6 + rtt / 2 - json.loads(b)["serverTime"]
        if best is None or rtt < best[0]: best = (rtt, off)
        time.sleep(0.25)
    conn.close()
    return best

p1 = probe()
files = sorted(glob.glob("data/raw/trades/date=*/trades-*.parquet"), key=lambda f: int(f.rsplit("-", 1)[1][:-8]))
new = []
for f in reversed(files):
    t = pq.read_table(f)
    if "agg_id" not in t.column_names:
        break
    new.append(t.to_pydict())
new.reverse()
ev = [e for t in new for e in t["event_ts"]]; rv = [r for t in new for r in t["recv_ts"]]
ag = [a for t in new for a in t["agg_id"]]
print(f"new-format trades files: {len(new)}, rows {len(ag)}")
recent = sorted(r - e for r, e in zip(rv, ev) if r >= rv[-1] - 15 * 60 * 1000)
q = lambda p: recent[int(p * (len(recent) - 1))]
p2 = probe()
print(f"PROBE_BEFORE rtt={p1[0]:.1f} offset={p1[1]:.1f}")
print(f"ENV_LAST15MIN n={len(recent)} min={recent[0]} q01={q(.01)} q50={q(.5)}")
print(f"PROBE_AFTER rtt={p2[0]:.1f} offset={p2[1]:.1f}")
print(f"LATENCY_FLOOR ~ {q(.01) - (p1[1] + p2[1]) / 2:.1f} ms (q01 - mean probe offset)")
gaps = [(a, b) for a, b in zip(ag, ag[1:]) if b - a != 1]
print(f"AGG_ID first={ag[0]} last={ag[-1]} expected_rows={ag[-1] - ag[0] + 1} rows={len(ag)} gaps={len(gaps)} missing={sum(b - a - 1 for a, b in gaps)}")
for a, b in gaps[:10]:
    print("  gap", a, "->", b)
PY
