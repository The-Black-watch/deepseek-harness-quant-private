# -*- coding: utf-8 -*-
"""data/build_daily_scores.py — 基于真实 bars.db 计算量价因子横截面 rank

私有因子池组件（data/factorpool/）未随开源包分发，本脚本用 bars.db 真实数据
按系统既有口径（好因子 rank 大，0-1 分位）计算核心量价因子 rank，生成等价的
daily_scores CSV，供 turnlow_top / factor_dash / factor_backtest 等消费。

因子（均为日频横截面分位，rank 越大越强）：
  turnover_rank  : 20日平均换手率反向（低换手=高分，turn_low 防守 alpha）
  lowvol_rank    : 20日波动率反向（低波=高分）
  reversal_rank  : 20日收益反向（反转）
  amihud_rank    : Amihud 非流动性
  max_ret20_rank : 20日最大单日收益（彩票/偏度，反向）
  mom60_rank     : 60日动量
  vol_ratio_rank : 量比

输出：data/factorpool/output/daily_scores/daily_{date}.csv
列：date, code, {factor}_rank ...
"""
import os
import sqlite3
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

for k in ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"]:
    os.environ.pop(k, None)

BASE = Path(__file__).resolve().parent.parent
CACHE = Path(os.environ.get("LWQUANT_CACHE_DIR", str(BASE / "data" / "cache")))
BARS = CACHE / "bars.db"
OUT_DIR = BASE / "data" / "factorpool" / "output" / "daily_scores"


def main():
    t0 = time.time()
    print("[1/4] 读取 bars.db 日线面板（qfq）...")
    con = sqlite3.connect(f"file:{BARS}?mode=ro&immutable=1", uri=True)
    rows = con.execute(
        "SELECT code, date, close, volume, turn FROM daily_bar "
        "WHERE adjust='qfq' AND code NOT LIKE 'sh.%' AND code NOT LIKE 'sz.%' "
        "AND date >= '2025-01-01'").fetchall()
    con.close()
    df = pd.DataFrame(rows, columns=["code", "date", "close", "volume", "turn"])
    print(f"      {len(df)} 行，{time.time()-t0:.1f}s")

    # 每只股票按日期排序
    df = df.sort_values(["code", "date"])
    g = df.groupby("code", sort=False)

    print("[2/4] 计算因子原始值...")
    out = pd.DataFrame(index=df.index)
    out["code"] = df["code"].values
    out["date"] = df["date"].values
    close = g["close"]
    out["ret1"] = close.pct_change().values
    out["vol20"] = close.transform(lambda s: s.pct_change().rolling(20).std()).values
    out["turn20"] = g["turn"].transform(lambda s: s.rolling(20).mean()).values
    out["ret20"] = close.transform(lambda s: s / s.shift(20) - 1).values
    out["ret60"] = close.transform(lambda s: s / s.shift(60) - 1).values
    out["maxret20"] = close.transform(lambda s: s.pct_change().rolling(20).max()).values
    _absret = pd.Series(out["ret1"].values).abs().groupby(out["code"].values).transform(
        lambda s: s.rolling(20).mean()).values
    _vol20 = g["volume"].transform(lambda s: s.rolling(20).mean()).values
    out["amihud"] = _absret / np.where(_vol20 > 0, _vol20, np.nan)

    print("[3/4] 横截面分位化（每日 rank，越大越好）...")
    # 方向：turnover_rank=低换手高分(反向)，lowvol_rank=低波高分(反向)，
    #        reversal_rank=低收益高分(反向)，max_ret20_rank=低彩票高分(反向)，其余正向
    spec = {
        "turnover_rank": (-out["turn20"], 0.60),
        "lowvol_rank": (-out["vol20"], 0.60),
        "reversal_rank": (-out["ret20"], 0.60),
        "amihud_rank": (out["amihud"], 0.60),
        "max_ret20_rank": (-out["maxret20"], 0.60),
        "mom60_rank": (out["ret60"], 0.60),
    }
    frame = out[["code", "date"]].copy()
    for name, (series, min_cov) in spec.items():
        frame[name] = series.groupby(out["date"]).rank(pct=True).values

    # 只保留最新交易日（系统按日消费最新文件；覆盖度需达标）
    # ★2026-12-12 迁移适配：最新日 turn 可能全空（新浪快照无流通股本），
    #   此时 turnover_rank 全 NaN → 该日 0 只。改为从最新日往前找首个覆盖达标的交易日。
    latest = frame["date"].max()
    day = frame[frame["date"] == latest].dropna(subset=["turnover_rank", "lowvol_rank"])
    if len(day) < 1000:
        for d in sorted(frame["date"].unique(), reverse=True):
            if d >= latest:
                continue
            _cand = frame[frame["date"] == d].dropna(subset=["turnover_rank", "lowvol_rank"])
            if len(_cand) >= 1000:
                print(f"      最新日 {latest} 覆盖不足（{len(day)} 只，turn 缺失），回退到 {d}")
                latest, day = d, _cand
                break
    print(f"      最新日 {latest}，{len(day)} 只，覆盖 {len(day)/frame['code'].nunique()*100:.1f}%")

    print("[4/4] 写入 daily_scores CSV...")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    day = day.sort_values("turnover_rank", ascending=False)
    out_file = OUT_DIR / f"daily_{latest.replace('-','')}.csv"
    day.to_csv(out_file, index=False, encoding="utf-8")
    print(f"      ✅ {out_file} ({len(day)} 行, {len(spec)} 因子)")
    print(f"      耗时 {time.time()-t0:.1f}s")


if __name__ == "__main__":
    main()
