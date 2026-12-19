# Read-only health check of phone 2: service, recent log, data coverage per hour today/yesterday, agg_id gaps.
cd ~/btc-recorder || exit 1
P=/data/data/com.termux/files
SVD=$P/usr/var/service/btc-recorder
echo "== $(date -u +%FT%T.%3NZ)  uptime(phone): $(cut -d. -f1 /proc/uptime)s"
sv status $SVD; sv status $P/usr/var/service/sshd
echo "== boot.log"; tail -n 5 ~/boot.log 2>&1
echo "== log (restarts / errors)"
grep -E "connected wss|ERROR|CRITICAL|watchdog|ws error" $P/usr/var/log/btc-recorder/current | tail -n 15
tail -n 3 $P/usr/var/log/btc-recorder/current
python - << 'PY'
import glob, collections, datetime as dt
import pyarrow.parquet as pq
c = collections.Counter()
for f in glob.glob("data/raw/book/date=*/book-*.parquet"):
    ts = int(f.rsplit("-", 1)[1][:-8]) / 1000
    c[dt.datetime.utcfromtimestamp(ts).strftime("%m-%d %H")] += 1
print("== book files per UTC hour (60 = full)")
for k in sorted(c): print(" ", k, c[k])
ag = []
for f in sorted(glob.glob("data/raw/trades/date=*/trades-*.parquet"), key=lambda f: int(f.rsplit("-", 1)[1][:-8])):
    ag += pq.read_table(f, columns=["agg_id"]).column(0).to_pylist()
gaps = [(a, b) for a, b in zip(ag, ag[1:]) if b - a != 1]
print(f"== agg_id rows={len(ag)} gaps={len(gaps)} missing={sum(b-a-1 for a,b in gaps)}")
for a, b in gaps[:10]: print("  gap", a, "->", b, "missing", b - a - 1)
PY
