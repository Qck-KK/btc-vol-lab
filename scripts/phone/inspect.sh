# Read-only look at the phone recorder setup + a clock probe + the current latency envelope.
echo "== who/when"; whoami; uname -a; date -u +%FT%T.%3NZ
echo "== props"
for p in ro.build.version.release ro.build.version.sdk hw_sc.build.platform.version ro.build.display.id net.ntp.time ro.sys.time_detector_update_diff persist.sys.timezone; do echo "$p=$(getprop $p 2>/dev/null)"; done
settings get global auto_time 2>/dev/null | sed 's/^/auto_time=/'
echo "== home"; ls -la ~ ; echo; ls -la ~/btc-recorder 2>&1
echo "== services"; ls -la $PREFIX/var/service/ 2>&1
for f in $PREFIX/var/service/*/run $PREFIX/var/service/*/log/run; do [ -f "$f" ] && { echo "--- $f"; cat "$f"; }; done
echo "== sv status"; for s in $PREFIX/var/service/*; do sv status "$s" 2>&1; done
echo "== sha256"; sha256sum ~/btc-recorder/*.py ~/btc-recorder/*.sh 2>&1
echo "== sync_helper.sh"; cat ~/btc-recorder/sync_helper.sh 2>&1
echo "== other scripts"; ls ~/btc-recorder/*.sh ~/.termux/boot 2>&1; for f in ~/.termux/boot/*; do [ -f "$f" ] && { echo "--- $f"; cat "$f"; }; done
echo "== crontab"; crontab -l 2>&1
echo "== python"; python -V 2>&1; python -c "import websockets, pyarrow; print('websockets', websockets.__version__, 'pyarrow', pyarrow.__version__)" 2>&1
echo "== processes"; ps -ef 2>/dev/null | grep -v grep | grep -Ei "record|runsv|sshd|crond|watch|wake" 
echo "== logs"; ls -la $PREFIX/var/log/sv/ 2>&1; for d in $PREFIX/var/log/sv/*; do echo "--- $d"; ls -la "$d"; tail -n 8 "$d/current" 2>&1; done
echo "== data"; du -sh ~/btc-recorder/data 2>&1; ls ~/btc-recorder/data 2>&1
echo "== probe + envelope"
python -u - << 'PY'
import glob, http.client, json, os, time
import pyarrow.parquet as pq
H = "fapi.binance.com"
conn = http.client.HTTPSConnection(H, timeout=10)
conn.connect()
best = None
for i in range(10):
    t0 = time.time_ns(); m0 = time.monotonic_ns()
    conn.request("GET", "/fapi/v1/time"); r = conn.getresponse(); b = r.read()
    rtt = (time.monotonic_ns() - m0) / 1e6
    st = json.loads(b)["serverTime"]; off = t0 / 1e6 + rtt / 2 - st
    print(f"PROBE,{i},{rtt:.1f},{off:.1f}")
    if best is None or rtt < best[0]: best = (rtt, off, t0 / 1e6 + rtt / 2)
    time.sleep(0.3)
print(f"PROBE_BEST,rtt={best[0]:.1f},offset={best[1]:.1f},local_mid={best[2]:.0f}")
files = sorted(glob.glob(os.path.expanduser("~/**/trades/date=*/trades-*.parquet"), recursive=True),
               key=lambda f: int(f.rsplit("-", 1)[1].split(".")[0]))
print("trades files on phone:", len(files), files[-1] if files else None)
ds = []
for f in files[-6:]:
    t = pq.read_table(f, columns=["event_ts", "recv_ts"]).to_pydict()
    ds += [r - e for r, e in zip(t["recv_ts"], t["event_ts"]) if r is not None and e is not None]
    last_e = t["event_ts"][-1]
ds.sort()
q = lambda p: ds[int(p * (len(ds) - 1))]
print(f"ENV,n={len(ds)},min={ds[0]},q01={q(.01)},q50={q(.5)},last_event={last_e}")
PY
