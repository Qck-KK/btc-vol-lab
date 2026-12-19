# btc-vol-lab

> 这是项目早期的开发笔记（中文）。英文概览见 [README.md](README.md)。
> 第一节的 Oracle Cloud 部署已弃用：美国区域的实例被币安合约接口拒绝（HTTP 451），记录器现在运行在两部安卓手机上（见 `scripts/phone`、`scripts/phone2`、`scripts/sync_phone.ps1`）。

用订单簿微观结构特征预测 BTC 永续合约的短期已实现波动率，并用带成本的波动率目标策略检验预测是否有用。

```
recorder/record.py        云端记录器：1 秒一次前 10 档快照 + 逐笔成交 -> Parquet
deploy/                   Oracle Cloud 一键部署（systemd 常驻、断线重连、开机自启）
scripts/download_klines.py  下载币安历史 1 分钟 K 线（今天就能跑基线）
vollab/hist.py            币安历史归档 -> bar（逐笔成交、资金费率、未平仓量、多空比）
vollab/bars.py            原始数据 / K 线 -> 定频 bar（RV、价差、深度、不平衡、OFI、成交流）
vollab/models.py          随机游走、HAR-RV、LightGBM；带隔离带的滚动样本外评估
vollab/backtest.py        波动率目标仓位回测（含手续费和滑点）
run.py                    命令行入口
tests/                    5 个测试：全流程、无未来函数、K 线解析、记录器对接假交易所、历史归档与合并
```

## 一、部署记录器到 Oracle Cloud（约 10 分钟）

前提：实例所在区域不能是美国（币安合约接口不对美国 IP 开放，法兰克福等欧洲区域可以）。只需要出站网络，不用开任何入站端口。

```bash
# 本地：把项目传上去（Ubuntu 镜像用户名是 ubuntu，Oracle Linux 是 opc）
scp -r btc-vol-lab ubuntu@<实例IP>:~/

# 实例上：
cd ~/btc-vol-lab && bash deploy/setup.sh
journalctl -u btc-recorder -f        # 看到 connected 和每 10 分钟一次 flushed 即正常
```

数据写在 `data/raw/{book,trades}/date=YYYY-MM-DD/`，每天压缩后约几十 MB。取回本地：

```bash
rsync -avz ubuntu@<实例IP>:~/btc-vol-lab/data/raw/ data/raw/
```

可调环境变量（改 `/etc/systemd/system/btc-recorder.service` 后 `sudo systemctl restart btc-recorder`）：
`SYMBOL`、`LEVELS`（档数，默认 10）、`SNAP_SEC`（快照间隔）、`FLUSH_SEC`（落盘间隔）、`WS_URL`。

> 记录器在开发环境里连不上币安，只用模拟交易所测过消息解析、采样和落盘。首次启动后请确认日志里有
> `connected` 且没有反复 `ws error`。如果币安调整了行情地址，改 `WS_URL` 即可。

## 二、今天就能跑：用历史 K 线做基线

```bash
pip install -r requirements.txt
python scripts/download_klines.py --start 2023-01 --end 2026-10
python run.py bars-klines --bar 1h --out data/bars_1h.parquet
python run.py evaluate --bars data/bars_1h.parquet --windows 1,24,168            # 预测下一小时
python run.py evaluate --bars data/bars_1h.parquet --windows 1,24,168 --horizon 24  # 预测未来一天
python run.py backtest --bars data/bars_1h.parquet --pred results/pred_h1_dev.parquet --model har
```

## 三、长历史：逐笔成交 + 资金费率 + 未平仓量（找信号的主战场）

```bash
python run.py hist --start 2025-11 --end 2026-11 --out data/bars_hist_5min.parquet
python run.py evaluate --bars data/bars_hist_5min.parquet --windows 1,12,288
python run.py evaluate --bars data/bars_hist_5min.parquet --windows 1,12,288 --horizon 12
python run.py backtest --bars data/bars_hist_5min.parquet --pred results/pred_h1_dev.parquet --model gbm
```

- 当月没有月度归档时自动改用每日文件，所以 `--end` 可以写到本月。
- 新增特征：`tfi`（主动买卖不平衡）、`big_share`（单笔 10 万美元以上成交占比）、`funding`（最近一次结算费率）、
  `oi_chg`（未平仓量变化）、`ls_ratio` / `top_ls_ratio`（多空账户比）。
- **逐笔成交文件很大**：BTCUSDT 每月压缩包在 GB 量级。脚本边下边处理、处理完即删，只缓存几 MB 的 bar
  （`data/hist/`），重跑不会重新下载。建议先跑 1 到 2 个月确认没问题，再拉长，放在云实例上跑更合适。
- 回测会自动扣除资金费率（做多方在结算时刻按费率支付）。

## 四、自录订单簿 + 历史数据合并（攒够 2 到 4 周后）

```bash
python run.py bars-raw --data data/raw --bar 5min --out data/bars_5min.parquet
python run.py hist --start 2026-11 --end 2026-12 --out data/bars_hist_5min.parquet   # 覆盖录制区间即可
python run.py combine --raw-bars data/bars_5min.parquet --hist data/bars_hist_5min.parquet
python run.py evaluate --bars data/bars_combined_5min.parquet --windows 1,12,288
```

合并后的评估会多出一行 `gbm_nobook`：同一个模型去掉订单簿特征。
**`gbm` 相对 `gbm_nobook` 的差距，就是订单簿数据的增量价值**，这是自己录数据值不值得的直接答案。

分工：第三节用一年以上的数据判断哪些特征有效（样本大，不易过拟合）；第四节只回答"在此基础上订单簿还能加多少"。

## 怎么读结果

`evaluate` 输出：`rw`（用上一根 bar 的 RV 当预测）、`har`、`gbm`，合并数据上还有 `gbm_nobook`。

- `qlike`：波动率预测的标准损失，越小越好；`qlike_vs_har_%` 为负说明比 HAR 好。
- `r2_log`：对数 RV 的样本外 R²。
- **研究问题就是 gbm 那一行**：成交流、资金费率、持仓量和订单簿特征能不能在样本外稳定跑赢 HAR。跑不赢也是结论。

`backtest` 比较三种仓位：按预测调仓的 `vol_target`、同等平均仓位的 `constant`、满仓 `buy_hold`。
看 `vol_target` 相对 `constant` 的夏普和最大回撤有没有改善，以及 `turnover_per_year` 乘以成本后还剩多少。
这是做多策略，熊市里绝对收益为负是正常的，比较的是风险调整后的差异。

## 防自欺的设计

- **留出集**：最后 20% 的数据默认不参与任何评估。日常迭代只跑不带 `--final` 的命令；
  特征和参数全部定稿后，带 `--final` 跑一次，那个数字才是可以写进报告的结果。
- **隔离带**：每个测试块之前剔除 `horizon` 行训练样本，避免目标区间重叠造成泄漏。
- **无未来函数**：`tests/test_pipeline.py::test_no_lookahead` 会篡改未来数据并检查过去的特征不变。
- **未平仓量的时间对齐**：币安的 metrics 归档据 binance-public-data 的 issue #491 在 2026-06-25 改了时间标签
  （之前标的是观测时刻，之后标的是区间起点，实际观测晚 5 分钟）。`hist.py` 按文件日期分别处理，避免偷看 5 分钟未来。
  这个日期来自社区 issue，不是官方公告；如果 `oi_chg` 的特征重要性高得反常，先怀疑这里。
- **记录缺口**：跨越记录中断的收益率不计入 RV；覆盖率低于 80% 的 bar 丢弃。
- **录制设备的时钟**：`book.ts` 和 `recv_ts` 用的是录制设备自己的时钟，不准（手机每天快约 0.1 秒，系统不做亚秒级校准）。
  记录器每小时对币安服务器时间测一次偏差，写进 `clock/`；`scripts/clock_offset.py` 用成交延迟的下沿加这些测量，
  生成每 10 分钟一行的偏差曲线（`data/clock_offset_phone.csv`）。秒级以下的对齐用 `event_ts`，或按曲线把本地时间换成交易所时间。
  成交从 2026-11-25 起带 `agg_id`（币安聚合成交 ID，连续编号），断号即丢消息。

## 已知局限（下一步可以做的）

1. K 线 bar 和纯自录 bar 的回测不含资金费率；历史 bar 和合并 bar 含。
2. OFI 是基于 1 秒快照的近似，不是逐笔增量簿。
3. 自录数据的 RV 用中间价，历史数据的 RV 用成交价，两者口径略有差异；1 秒采样含微观结构噪声，可对比 5 秒采样做稳健性检查。
4. LightGBM 用的是固定超参，样本少于几千根 bar 时容易输给 HAR。
5. 合并阶段的模型只在录制区间内训练。可以改成先在长历史上训练、再把它的预测作为录制区间模型的输入。
6. 没有做市模拟。可以用预测波动率调节报价宽度，这是面向做市岗位最有说服力的扩展。

## 测试

```bash
python -m pytest -q tests
python scripts/make_synthetic.py --out data/synthetic --days 6   # 合成数据，只用于验证流程
```
