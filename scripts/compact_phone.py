"""Merge the recorder's 1-minute Parquet files into one file per UTC day.

  raw:  RAW/{book,trades,clock}/date=YYYY-MM-DD/{kind}-{ts}.parquet   (mirror of the phone)
  out:  OUT/{book,trades,clock}/date=YYYY-MM-DD/{kind}-YYYY-MM-DD.parquet

Only days before today (UTC) are compacted. A day is rebuilt when its raw file set changed
since the last build (file count / row count stored in the output's metadata).
Raw files of a day are deleted only when the daily file verifiably contains all their rows
AND the day no longer exists on the phone (otherwise the next sync would download it again).
Files with the pre-2026-11-19 schema (no event_ts/recv_ts) are merged with nulls in those columns,
and so are trades files from before 2026-11-25 (no agg_id/first_id/last_id).
clock = the recorder's hourly clock-offset probes (local clock minus Binance server time).
"""
import argparse
import datetime as dt
import shutil
import sys
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

KINDS = ("book", "trades", "clock")


def raw_stats(files):
    return len(files), sum(pq.ParquetFile(f).metadata.num_rows for f in files)


def built_stats(out):
    if not out.exists():
        return None
    md = pq.ParquetFile(out).schema_arrow.metadata or {}
    try:
        return int(md[b"src_files"]), int(md[b"src_rows"]), pq.ParquetFile(out).metadata.num_rows
    except KeyError:
        return None


def build(files, out, n_files, n_rows):
    tables = [pq.read_table(f) for f in files]
    table = pa.concat_tables(tables, promote_options="default").sort_by("ts")
    table = table.replace_schema_metadata({"src_files": str(n_files), "src_rows": str(n_rows)})
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name("." + out.name + ".tmp")
    pq.write_table(table, tmp, compression="zstd", row_group_size=256_000)
    got = pq.ParquetFile(tmp).metadata.num_rows
    if got != n_rows:
        tmp.unlink()
        raise RuntimeError(f"{out}: wrote {got} rows, expected {n_rows}")
    tmp.replace(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--on-phone", type=Path, help="file listing kind/date=YYYY-MM-DD still on the phone")
    ap.add_argument("--no-delete", action="store_true")
    a = ap.parse_args()

    on_phone = None
    if a.on_phone:
        on_phone = {l.strip() for l in a.on_phone.read_text(encoding="utf-8").splitlines() if l.strip()}
    today = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    built = removed = 0

    for kind in KINDS:
        for day_dir in sorted((a.raw / kind).glob("date=*")):
            day = day_dir.name[5:]
            if day >= today:
                continue
            files = sorted(day_dir.glob("*.parquet"))
            if not files:
                continue
            out = a.out / kind / day_dir.name / f"{kind}-{day}.parquet"
            n_files, n_rows = raw_stats(files)
            st = built_stats(out)
            if st is None or st[0] != n_files or st[1] != n_rows:
                build(files, out, n_files, n_rows)
                built += 1
                print(f"built {kind} {day}: {n_files} files, {n_rows} rows, "
                      f"{out.stat().st_size / 1e6:.1f} MB")
                st = built_stats(out)
            verified = st == (n_files, n_rows, n_rows)
            key = f"{kind}/{day_dir.name}"
            if not a.no_delete and verified and on_phone is not None and key not in on_phone:
                shutil.rmtree(day_dir)
                removed += 1
                print(f"removed raw {kind} {day} ({n_files} files; day no longer on phone)")
    print(f"compact done: built={built} raw_days_removed={removed}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        print(f"compact FAIL: {e!r}")
        sys.exit(1)
