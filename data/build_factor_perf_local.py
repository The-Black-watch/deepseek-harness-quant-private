# -*- coding: utf-8 -*-
"""data/build_factor_perf_local.py — 推荐质量（触发因子 × 实际远期业绩）本地自建

因子页「推荐质量」原本 join 的是 `pitch_v2 因子归因 × 远期池业绩`：
pitch 候选带 `factors` 归因才能入库，而当前 scan 三重过滤后 0 只 → 永久 0 行。
本脚本换一个**本地始终有数据**的口径：

    机会池触发因子（opp_pool 每条 opportunity 的 `factors` 字典）
      × 该标的入池后的 T+1 / T+5 实际收益
      → 每个因子：被触发过几次、平均 T+1/T+5、T+5 胜率、相对全市场超额

意义：回答「哪个触发因子带来的机会真的赚钱」——比"pitch 归因"更贴近实际推荐质量，
      且样本随每日扫描自动累积（无 pitch 也能跑）。

输出：data/cache/factor_pitch_perf.db（factor_pitch / factor_agg 两表，schema 与
      data/build_factor_pitch_db.py 一致）→ 再由 data/build_unified_db.py 迁移进 unified.db
      → /api/live/factor_perf 直接可读。

用法：
    python data/build_factor_perf_local.py
    python data/build_factor_perf_local.py --min-samples 3
"""
import argparse
import glob
import json
import os
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import numpy as np
import pandas as pd

from data.cache import DEFAULT_DB, CACHE_DIR
from data.db import ro_connect

DB = CACHE_DIR / "factor_pitch_perf.db"
LOGS = BASE / "logs"


# ------------------------------------------------------------------ 行情
def price_frame(codes, start):
    """{code: Series(close, index=date str)}，双库合并"""
    out = {}
    dbs = [DEFAULT_DB] + sorted(CACHE_DIR.glob("bars_incr*.db"))[-3:]
    ph_codes = ",".join("?" * len(codes))
    for db in dbs:
        if not Path(db).exists() or not codes:
            continue
        try:
            con = ro_connect(str(db))
            df = pd.read_sql_query(
                f"SELECT code, date, close FROM daily_bar WHERE adjust='qfq' AND date>=? "
                f"AND code IN ({ph_codes})", con, params=[start, *codes])
            con.close()
        except Exception:
            continue
        for c, g in df.groupby("code"):
            out[c] = g.set_index("date")["close"].sort_index()
    return out


def _fwd_ret(close, date, n):
    """date 当日收盘 → 之后第 n 个交易日收盘的收益（缺则 None）"""
    if close is None or date not in close.index:
        return None
    idx = list(close.index)
    i = idx.index(date)
    if i + n >= len(idx):
        return None
    try:
        return float(close.iloc[i + n] / close.iloc[i] - 1.0)
    except Exception:
        return None


# ------------------------------------------------------------------ 主流程
def build(min_samples=3, lookback_days=400):
    files = sorted(glob.glob(str(LOGS / "opp_pool_*.json")), key=os.path.getmtime)
    if not files:
        raise SystemExit("没有 logs/opp_pool_*.json（先跑 scan.py --pitch）")

    samples = []           # {factor, code, entry_date, otype, score, factors}
    for f in files:
        try:
            d = json.loads(Path(f).read_text(encoding="utf-8"))
        except Exception:
            continue
        date = str(d.get("date") or "")[:10]
        if not date:
            continue
        for o in (d.get("opportunities") or []):
            facs = o.get("factors") or {}
            if not isinstance(facs, dict) or not facs:
                continue
            # ★2026-12-14 归因区分度修复：一个 opportunity 的多个因子是「多因子共识」（同一批股票同时命中），
            #   若为每个因子各建一条样本，共识因子组的 t1/t5 会完全相同（同批股票复制）→ 归因失去区分度。
            #   改为「主因子归因」：只归因到 |value| 最大的主因子，其余视为共线不重复计数。
            def _absf(v):
                try:
                    return abs(float(v))
                except (TypeError, ValueError):
                    return 0.0
            primary = max(facs, key=lambda k: _absf(facs[k]))
            samples.append({
                "factor": str(primary), "code": str(o.get("code") or ""),
                "entry_date": date, "otype": o.get("otype") or "",
                "score": o.get("score"), "n_types_hit": o.get("n_types_hit"),
            })
    if not samples:
        raise SystemExit("机会池里没有 factors 归因（scan 未输出因子值）")
    codes = sorted({s["code"] for s in samples})
    print(f"机会池批次 {len(files)} 个 · 样本 {len(samples)} 条 · 标的 {len(codes)} 只")

    start = min(s["entry_date"] for s in samples)
    px = price_frame(codes, start)
    # 全市场基准（等权日均收益）用于算超额
    mkt = None
    try:
        con = ro_connect(str(DEFAULT_DB))
        m = pd.read_sql_query(
            "SELECT date, AVG(pct_chg) AS m FROM daily_bar WHERE adjust='qfq' AND date>=? "
            "AND pct_chg IS NOT NULL GROUP BY date", con, params=[start])
        con.close()
        mkt = m.set_index("date")["m"] / 100.0
    except Exception:
        mkt = None

    rows = []
    for s in samples:
        c = px.get(s["code"])
        if c is None:
            continue
        t1 = _fwd_ret(c, s["entry_date"], 1)
        t5 = _fwd_ret(c, s["entry_date"], 5)
        t20 = _fwd_ret(c, s["entry_date"], 20)
        m1 = None
        if mkt is not None and s["entry_date"] in mkt.index:
            m1 = float(mkt.loc[s["entry_date"]])
        excess = (t1 - m1) if (t1 is not None and m1 is not None) else None
        rows.append({
            "factor": s["factor"], "code": s["code"], "entry_date": s["entry_date"],
            "otype": s["otype"], "pool_type": "opp_pool", "signal_family": "",
            "score": s["score"], "stop_loss_pct": None,
            "t1": t1, "t5": t5, "t20": t20, "t60": None,
            "t5_done": 1 if t5 is not None else 0,
            "mkt_t1": m1, "excess_t1": excess, "src": "opp_pool",
        })
    if not rows:
        raise SystemExit("没有可计算远期收益的样本（行情缺该日期）")
    print(f"可算收益样本 {len(rows)} 条（T+1 有值 {sum(1 for r in rows if r['t1'] is not None)}、"
          f"T+5 有值 {sum(1 for r in rows if r['t5'] is not None)}）")

    # ---- 聚合 ----
    per = defaultdict(list)
    for r in rows:
        per[r["factor"]].append(r)
    aggs = []
    for fac, lst in per.items():
        if len(lst) < min_samples:
            continue
        t1s = [x["t1"] for x in lst if x["t1"] is not None]
        t5s = [x["t5"] for x in lst if x["t5"] is not None]
        exs = [x["excess_t1"] for x in lst if x["excess_t1"] is not None]
        aggs.append({
            "factor": fac, "n_pitch": len(lst), "n_done_t5": len(t5s),
            "t1_avg": round(float(np.mean(t1s)), 5) if t1s else None,
            "t5_avg": round(float(np.mean(t5s)), 5) if t5s else None,
            "t5_win": round(float(np.mean([1.0 if v > 0 else 0.0 for v in t5s])), 3) if t5s else None,
            "excess_avg": round(float(np.mean(exs)), 5) if exs else None,
            "srcs": "opp_pool",
        })
    aggs.sort(key=lambda x: (-(x["n_pitch"] or 0), -(x["t5_avg"] or -9)))

    # ---- 写库 ----
    con = sqlite3.connect(str(DB), timeout=30)
    con.execute("""CREATE TABLE IF NOT EXISTS factor_pitch (
        factor TEXT, code TEXT, entry_date TEXT, otype TEXT, pool_type TEXT,
        signal_family TEXT, score REAL, stop_loss_pct REAL,
        t1 REAL, t5 REAL, t20 REAL, t60 REAL, t5_done INTEGER,
        mkt_t1 REAL, excess_t1 REAL, src TEXT,
        PRIMARY KEY(factor, code, entry_date))""")
    con.execute("CREATE INDEX IF NOT EXISTS idx_fp_factor ON factor_pitch(factor)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_fp_date ON factor_pitch(entry_date)")
    con.execute("""CREATE TABLE IF NOT EXISTS factor_agg (
        factor TEXT PRIMARY KEY, n_pitch INTEGER, n_done_t5 INTEGER,
        t1_avg REAL, t5_avg REAL, t5_win REAL, excess_avg REAL, srcs TEXT)""")
    con.execute("DELETE FROM factor_pitch")
    con.execute("DELETE FROM factor_agg")
    con.executemany(
        "INSERT OR REPLACE INTO factor_pitch VALUES (:factor,:code,:entry_date,:otype,:pool_type,"
        ":signal_family,:score,:stop_loss_pct,:t1,:t5,:t20,:t60,:t5_done,:mkt_t1,:excess_t1,:src)", rows)
    con.executemany(
        "INSERT OR REPLACE INTO factor_agg VALUES (:factor,:n_pitch,:n_done_t5,:t1_avg,:t5_avg,"
        ":t5_win,:excess_avg,:srcs)", aggs)
    con.commit()
    con.close()

    print(f"✅ 建库完成：{len(rows)} 行明细 / {len(aggs)} 个因子（样本 ≥{min_samples}）")
    for a in aggs[:8]:
        t1 = f"{a['t1_avg']:+.2%}" if a["t1_avg"] is not None else "—"
        t5 = f"{a['t5_avg']:+.2%}" if a["t5_avg"] is not None else "—"
        print(f"   {a['factor']:20s} n={a['n_pitch']:>3} T+1 {t1:>8s} T+5 {t5:>8s} "
              f"胜率 {a['t5_win'] if a['t5_win'] is not None else '—'}")
    print(f"   数据库: {DB}")
    return rows, aggs


def main():
    ap = argparse.ArgumentParser(description="推荐质量（触发因子 × 远期业绩）本地自建")
    ap.add_argument("--min-samples", type=int, default=3)
    a = ap.parse_args()
    build(a.min_samples)
    return 0


if __name__ == "__main__":
    sys.exit(main())
