@echo off
rem Q1: HAR-RV baseline on 1m klines: main run = 3 years (2023-11..2026-10), robustness run = full history (2020-01..2026-10). Output: F:\btc-vol-lab\results\q1.out
cd /d F:\btc-vol-lab
if not exist results mkdir results
set "PY=F:\btc-vol-lab\.venv\Scripts\python.exe"
set "OUT=F:\btc-vol-lab\results\q1.out"
set PYTHONIOENCODING=utf-8
echo Q1 started %date% %time%> "%OUT%"
echo [0/10] installing scikit-learn (needed by lightgbm)...
echo ===== pip>> "%OUT%"
"%PY%" -m pip install --no-cache-dir --retries 10 --timeout 60 -r requirements.txt>> "%OUT%" 2>&1
echo [1/10] tests...
echo ===== tests>> "%OUT%"
"%PY%" -m pytest -q tests>> "%OUT%" 2>&1
echo [2/10] downloading klines 2023-11 .. 2026-10 (a few minutes)...
echo ===== download>> "%OUT%"
"%PY%" scripts\download_klines.py --start 2023-11 --end 2026-10 --out data\klines>> "%OUT%" 2>&1
echo [3/10] building 1h bars...
echo ===== bars>> "%OUT%"
"%PY%" run.py bars-klines --dir data\klines --bar 1h --out data\bars_1h.parquet>> "%OUT%" 2>&1
echo [4/10] evaluate horizon 1h...
echo ===== evaluate h1>> "%OUT%"
"%PY%" run.py evaluate --bars data\bars_1h.parquet --windows 1,24,168>> "%OUT%" 2>&1
echo [5/10] evaluate horizon 24h...
echo ===== evaluate h24>> "%OUT%"
"%PY%" run.py evaluate --bars data\bars_1h.parquet --windows 1,24,168 --horizon 24>> "%OUT%" 2>&1
echo [6/10] backtest...
echo ===== backtest har h1>> "%OUT%"
"%PY%" run.py backtest --bars data\bars_1h.parquet --pred results\pred_h1_dev.parquet --model har>> "%OUT%" 2>&1
echo [7/10] FULL HISTORY: downloading klines 2020-01 .. 2026-10...
echo ===== FULL download>> "%OUT%"
"%PY%" scripts\download_klines.py --start 2020-01 --end 2026-10 --out data\klines_full>> "%OUT%" 2>&1
echo [8/10] FULL HISTORY: building 1h bars...
echo ===== FULL bars>> "%OUT%"
"%PY%" run.py bars-klines --dir data\klines_full --bar 1h --out data\bars_1h_full.parquet>> "%OUT%" 2>&1
echo [9/10] FULL HISTORY: evaluate horizon 1h...
echo ===== FULL evaluate h1>> "%OUT%"
"%PY%" run.py evaluate --bars data\bars_1h_full.parquet --windows 1,24,168 --out results\full>> "%OUT%" 2>&1
echo [10/10] FULL HISTORY: evaluate horizon 24h...
echo ===== FULL evaluate h24>> "%OUT%"
"%PY%" run.py evaluate --bars data\bars_1h_full.parquet --windows 1,24,168 --horizon 24 --out results\full>> "%OUT%" 2>&1
echo Q1 finished %date% %time%>> "%OUT%"
echo.
echo Done. Results in %OUT%
pause
