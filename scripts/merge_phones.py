"""Merge the two phone recorders' daily files into one deduplicated file per UTC day.

  in:   DATA/phone_daily/{kind}/date=D/{kind}-D.parquet    (phone 1)
        DATA/phone2_daily/{kind}/date=D/{kind}-D.parquet   (phone 2)
  out:  DATA/merged_daily/{kind}/date=D/{kind}-D.parquet

trades: union on agg_id (Binance aggregate-trade id); rows seen by both phones are identical,
        phone 1's copy is kept. Phone-1 rows recorded before 2026-11-25 have no agg_id; phone 2
        did not exist yet, so they are kept without deduplication. Sorted by ts, then agg_id.
book:   union on event_ts (exchange event time); snapshots seen by both phones are identical,
        phone 1's copy is kept. Sorted by event_ts. Both phones sample once per second on their
        own clock, so the union holds ~1.5 snapshots per second at irregular times: resample on
        event_ts downstream.
clock:  both phones' hourly probes stacked.
Added columns:
  src          1 = phone 1, 2 = phone 2
  recv_ts_corr recv_ts minus that phone's clock offset (interpolated from its clock probes),
               i.e. receive time on Binance's clock. Equal to recv_ts when no probes exist.
A day is rebuilt only when one of its input files changed (sizes/mtimes stored in metadata).
Only days that exist for at least one phone are built; days with one phone only are flagged.
"""
import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

KINDS = ("trades", "book", "clock")
SOURCES = ((1, "phone_daily"), (2, "phone2_daily"))
KEY = {"trades": "agg_id", "book": "event_ts"}
GAP_MS = {"trades": 10_000, "book": 3_000}


def src_path(data, d, kind, day):
    return data / d / kind / f"date={day}" / f"{kind}-{day}.parquet"


def fingerprint(paths):
    return {str(p): [p.stat().st_size, int(p.stat().st_mtime)] for p in paths if p.exists()}


def offset_fn(clock):
    if clock is None or clock.num_rows == 0:
        return lambda ts: np.zeros(len(ts))
    t = clock.column("ts").to_numpy()
    o = clock.column("offset_ms").to_numpy()
    order = np.argsort(t)
    return lambda ts: np.interp(ts, t[order], o[order])


def gaps(ts, thr):
    s = np.sort(ts)
    d = np.diff(s)
    i = np.where(d > thr)[0]
    return [(int(s[k]), round(d[k] / 1000, 1)) for k in i]


def fmt(ms):
    import datetime as dt
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%H:%M:%S")


def merge_day(data, out_root, day, force=False):
    ins = {(n, k): src_path(data, d, k, day) for n, d in SOURCES for k in KINDS}
    fp = fingerprint(ins.values())
    outs = {k: out_root / k / f"date={day}" / f"{k}-{day}.parquet" for k in KINDS}
    # kinds with at least one input file (phone 1 has no clock files before 2026-11-25)
    kinds_here = [k for k in KINDS if any(ins[(n, k)].exists() for n, _ in SOURCES)]
    if not force and kinds_here and all(outs[k].exists() for k in kinds_here):
        md = pq.ParquetFile(outs["trades"]).schema_arrow.metadata or {}
        if md.get(b"inputs") == json.dumps(fp, sort_keys=True).encode():
            return None
    present = sorted({n for (n, k), p in ins.items() if p.exists()})
    if not present:
        return None

    clocks = {n: (pq.read_table(ins[(n, "clock")]) if ins[(n, "clock")].exists() else None) for n, _ in SOURCES}
    report = [f"{day}: sources={present}" + ("" if len(present) == 2 else "  (ONLY ONE PHONE)")]
    meta = {"inputs": json.dumps(fp, sort_keys=True)}

    for kind in kinds_here:
        tabs = []
        for n, _ in SOURCES:
            p = ins[(n, kind)]
            if not p.exists():
                continue
            t = pq.read_table(p)
            t = t.append_column("src", pa.array(np.full(t.num_rows, n, dtype=np.uint8)))
            if kind != "clock":
                recv = t.column("recv_ts").to_numpy(zero_copy_only=False).astype(np.float64)
                ts = t.column("ts").to_numpy(zero_copy_only=False).astype(np.float64)
                corr = recv - offset_fn(clocks[n])(ts)
                corr = np.where(np.isfinite(corr), corr, recv)  # no usable offset -> raw recv_ts
                bad = ~np.isfinite(corr)
                t = t.append_column("recv_ts_corr",
                                    pa.array(np.rint(np.nan_to_num(corr)).astype(np.int64), mask=bad))
            tabs.append(t)
        table = pa.concat_tables(tabs, promote_options="default")
        n_in = {n: sum(t.num_rows for t in tabs if t.column("src")[0].as_py() == n) for n, _ in SOURCES}

        if kind == "clock":
            table = table.sort_by([("src", "ascending"), ("ts", "ascending")])
            report.append(f"  clock: rows p1={n_in[1]} p2={n_in[2]}")
        else:
            key = KEY[kind]
            if key not in table.column_names:  # old phone-1 files (before 2026-11-25) have no agg_id
                table = table.append_column(key, pa.nulls(table.num_rows, pa.int64()))
            has_key = pc.is_valid(table.column(key))
            keyed = table.filter(has_key)
            unkeyed = table.filter(pc.invert(has_key))  # kept as is: only phone 1 recorded then
            # phone 1 first, then keep the first occurrence of each key
            keyed = keyed.sort_by([(key, "ascending"), ("src", "ascending")])
            k = keyed.column(key).to_numpy()
            keep = np.ones(len(k), dtype=bool)
            keep[1:] = k[1:] != k[:-1]
            keyed = keyed.filter(pa.array(keep))
            time_col = "ts" if kind == "trades" else "event_ts"
            table = pa.concat_tables([keyed, unkeyed]).sort_by([(time_col, "ascending"), (key, "ascending")])
            srcs = table.column("src").to_numpy()
            line = (f"  {kind}: in p1={n_in[1]} p2={n_in[2]} -> merged={table.num_rows} "
                    f"(kept from p1={int((srcs == 1).sum())}, filled from p2={int((srcs == 2).sum())})")
            if kind == "trades":
                ids = keyed.column("agg_id").to_numpy()
                missing = int(ids[-1] - ids[0] + 1 - len(ids)) if len(ids) else 0
                line += f", missing agg_ids={missing}"
                meta["missing_agg_ids"] = str(missing)
                if unkeyed.num_rows:
                    line += f", rows without agg_id={unkeyed.num_rows} (not deduplicated)"
                    meta["rows_without_agg_id"] = str(unkeyed.num_rows)
            g = gaps(pc.drop_null(table.column("event_ts")).to_numpy(), GAP_MS[kind])
            line += f", gaps>{GAP_MS[kind] // 1000}s: " + (", ".join(f"{fmt(a)}UTC {b}s" for a, b in g[:5]) or "none")
            report.append(line)

        out = outs[kind]
        out.parent.mkdir(parents=True, exist_ok=True)
        md = dict(table.schema.metadata or {})
        md.update({k.encode(): v.encode() for k, v in meta.items()})
        table = table.replace_schema_metadata(md)
        tmp = out.with_name("." + out.name + ".tmp")
        pq.write_table(table, tmp, compression="zstd", row_group_size=256_000)
        if pq.ParquetFile(tmp).metadata.num_rows != table.num_rows:
            tmp.unlink()
            raise RuntimeError(f"{out}: row count mismatch after write")
        tmp.replace(out)
    return report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", type=Path, default=Path(r"F:\btc-vol-lab\data"))
    ap.add_argument("--force", action="store_true", help="rebuild all days")
    ap.add_argument("--day", help="only this UTC day (YYYY-MM-DD)")
    a = ap.parse_args()
    out_root = a.data / "merged_daily"
    days = set()
    for _, d in SOURCES:
        for p in (a.data / d / "trades").glob("date=*"):
            days.add(p.name[5:])
    if a.day:
        days &= {a.day}
    built = 0
    for day in sorted(days):
        r = merge_day(a.data, out_root, day, a.force)
        if r:
            built += 1
            print("\n".join(r))
    print(f"merge done: built={built} days_total={len(days)}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        print(f"merge FAIL: {e!r}")
        sys.exit(1)
