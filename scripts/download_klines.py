"""Download monthly 1m klines for a USDT-M perpetual from data.binance.vision.

Example: python scripts/download_klines.py --start 2023-01 --end 2026-10
"""
import argparse
import io
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

URL = "https://data.binance.vision/data/futures/um/monthly/klines/{s}/1m/{s}-1m-{y}-{m:02d}.zip"


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--symbol", default="BTCUSDT")
    p.add_argument("--start", required=True, help="YYYY-MM")
    p.add_argument("--end", required=True, help="YYYY-MM (inclusive)")
    p.add_argument("--out", default="data/klines")
    a = p.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (y, m), (ye, me) = (map(int, x.split("-")) for x in (a.start, a.end))
    while (y, m) <= (ye, me):
        name = f"{a.symbol}-1m-{y}-{m:02d}.csv"
        if not (out / name).exists():
            url = URL.format(s=a.symbol, y=y, m=m)
            try:
                with urllib.request.urlopen(url, timeout=60) as r:
                    zipfile.ZipFile(io.BytesIO(r.read())).extractall(out)
                print("ok  ", name)
            except urllib.error.HTTPError as e:
                print("skip", name, e.code)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


if __name__ == "__main__":
    main()
