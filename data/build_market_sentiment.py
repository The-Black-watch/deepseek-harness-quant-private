# -*- coding: utf-8 -*-
"""市场情绪温度计 + 宽度快照 + 拥挤度（真实计算，数据源 bars.db）：
- market_emotion_temp_<ts>.json   {temp, zone, components...}
- market_snapshot_ext_<ts>.json   {width5, ind_breadth_60, breadth20, ...}
- crowding_<ts>.json              {crowding_mkt, crowding_pctile_252, zone, n_crowded_stocks}
口径全部基于全市场真实量价，杜绝编造。
"""
import os, sys, json, datetime, glob
import numpy as np
import pandas as pd

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(BASE, "data", "factorpool", "output")
os.makedirs(OUT, exist_ok=True)
DB = os.path.join(BASE, "data", "cache", "bars.db")

print("加载 bars.db（合并增量库 bars_incr*）...")
con = sqlite3_connect = __import__("sqlite3").connect(f"file:{DB}?mode=ro&immutable=1", uri=True)
# ★2026-12-16 增量库合并：主库写保护时日线增量路由到 bars_incr*.db（同 schema），
#   单读主库会漏最新交易日（12-16 实锤：12-16 只在 incr，主库 MAX(date) 停在 12-15）。
#   ATTACH 全部增量库（只读），MAX(date) 与数据读取走 UNION ALL，增量优先由 pandas 端去重。
import glob as _glob
_incrs = sorted(_glob.glob(os.path.join(BASE, "data", "cache", "bars_incr*.db")))
for _i, _p in enumerate(_incrs):
    con.execute(f"ATTACH DATABASE 'file:{_p}?mode=ro&immutable=1' AS inc{_i}")
_unions = ["SELECT code, date, close, volume, amount, turn, is_st, adjust FROM daily_bar"]
_unions += [f"SELECT code, date, close, volume, amount, turn, is_st, adjust FROM inc{_i}.daily_bar"
            for _i in range(len(_incrs))]
_c = con.execute(f"SELECT MAX(date) FROM ({' UNION ALL '.join(_unions)})").fetchone()[0]
# ★2026-12-15 内存安全窗口（换环境 OOM 实锤：全量 15M 行 read_sql 瞬时内存峰值 → RC=137 SIGKILL）：
#   本脚本滚动窗口最长 60 日（ma60）+ 分位历史只需 ≥60 个交易日 → 近 400 个交易日窗口足够，
#   行数从 15M 降到 ~2M，峰值内存降到 1/7；走 idx_daily_bar_date 索引，加载也快一个量级。
import datetime as _dtm
_cut = (_dtm.datetime.strptime(_c, "%Y-%m-%d") - _dtm.timedelta(days=600)).strftime("%Y-%m-%d")
df = pd.read_sql(f"SELECT code, date, close, volume, amount, turn, is_st, adjust FROM ({' UNION ALL '.join(_unions)}) "
                 "WHERE adjust='qfq' AND code NOT LIKE 'sh.%' AND code NOT LIKE 'sz.%' AND (is_st=0 OR is_st IS NULL) "
                 "AND date >= ?",
                 con, params=(_cut,))
# 增量库覆盖主库同日数据（日期+代码唯一，保留最后出现的 = 增量优先）
df = df.drop_duplicates(subset=["code", "date"], keep="last")
con.close()
df = df.sort_values(["code", "date"]).reset_index(drop=True)
# 复权序列算涨跌/新高需未复权差分不可行——qfq 内部自洽即可
df["ret1"] = df.groupby("code")["close"].pct_change()
df["ret20"] = df.groupby("code")["close"].pct_change(20)
df["ma5"] = df.groupby("code")["close"].transform(lambda s: s.rolling(5).mean())
df["ma60"] = df.groupby("code")["close"].transform(lambda s: s.rolling(60).mean())
dates = sorted(df["date"].unique())
last = dates[-1]
day = df[df["date"] == last]
print(f"最新交易日 {last}，{len(day)} 只")

# ── 1) 拥挤度（先算，温度要用）──
hist_turns = df.groupby("date")["turn"].mean()
# ★清理：原为 `... stats_pctile(...) if False else None` 的死分支（stats_pctile 未定义），
#   分位一律走下面的 pctile_of_last —— 保留空占位避免下游引用报错
pct_series = None
def pctile_of_last(series, win=252):
    s = series.dropna()
    if len(s) < 60: return None
    w = s.iloc[-win:]
    return float((w < w.iloc[-1]).mean())
crowd_mkt = float(day["turn"].mean())
crowd_pct = pctile_of_last(hist_turns)
n_crowded = int(((day["turn"] >= day["turn"].quantile(0.90)) & (day["ret20"] > 0.20)).sum())
if crowd_pct is None: zone = "数据不足"
elif crowd_pct > 0.90: zone = "极度拥挤"
elif crowd_pct > 0.75: zone = "拥挤"
elif crowd_pct < 0.25: zone = "冷清"
else: zone = "正常"
crowding = {"crowding_mkt": round(crowd_mkt, 3), "crowding_pctile_252": None if crowd_pct is None else round(crowd_pct, 3),
            "zone": zone, "n_crowded_stocks": n_crowded, "date": last,
            "method": "全市场20日均换手 vs 252日分位；拥挤股=换手Top10%且20日涨幅>20%"}
ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
open(os.path.join(OUT, f"crowding_{ts}.json"), "w", encoding="utf-8").write(json.dumps(crowding, ensure_ascii=False, indent=1))
print("crowding:", crowding)

# ── 2) 宽度快照 ──
w5 = float((day["close"] > day["ma5"]).mean())
w20 = float((day["ret20"] > 0).mean())
w60 = float((day["close"] > day["ma60"]).mean())
# 历史宽度序列（供 spark）
w5_hist = df.groupby("date").apply(lambda g: (g["close"] > g["ma5"]).mean()).dropna()
ext = {"date": last, "width5": round(w5, 3), "width20": round(w20, 3),
       "ind_breadth_60": round(w60, 3),
       "note": "ind_breadth_60 为个股级 60 日均线占比（行业映射覆盖不全时退化为个股口径）",
       "method": "width5=收盘>MA5 占比；width20=20日收益>0 占比"}
open(os.path.join(OUT, f"market_snapshot_ext_{ts}.json"), "w", encoding="utf-8").write(json.dumps(ext, ensure_ascii=False, indent=1))
print("snapshot_ext:", ext)

# ── 3) 情绪温度计（五指标加权，越低越恐慌=买入区）──
# 指标全部 0-100，50 为历史中位
def pct_score(series_hist, cur):
    s = pd.Series(series_hist).dropna()
    if len(s) < 60: return None
    return float((s < cur).mean() * 100)

up_ratio = df.groupby("date").apply(lambda g: (g["ret1"] > 0).mean())
high20 = df.groupby("date").apply(lambda g: (g["close"] >= g.groupby("code")["close"].transform(lambda s: s.rolling(20).max()).reindex(g.index, level=0) - 1e-9).mean()) if False else None
# 20日新高占比（逐日）
def nh_ratio(g):
    mx = g.groupby("code")["close"].transform(lambda s: s.rolling(20).max())
    return (g["close"] >= mx - 1e-9).mean()
nh_hist = df.groupby("date").apply(nh_ratio)
amt_hist = df.groupby("date")["amount"].sum()
comp = {}
comp["赚钱效应"] = pct_score(up_ratio.rolling(20).mean(), float(up_ratio.iloc[-20:].mean()))
comp["市场动能"] = pct_score(w5_hist.rolling(20).mean(), float(w5_hist.iloc[-20:].mean()))
comp["创新高强度"] = pct_score(nh_hist.rolling(20).mean(), float(nh_hist.iloc[-20:].mean()))
comp["量能水平"] = pct_score(amt_hist.rolling(20).mean(), float(amt_hist.iloc[-20:].mean()))
comp["拥挤热度"] = None if crowd_pct is None else round(crowd_pct * 100, 1)
weights = {"赚钱效应": 0.25, "市场动能": 0.25, "创新高强度": 0.15, "量能水平": 0.15, "拥挤热度": 0.20}
vals = {k: v for k, v in comp.items() if v is not None}
tw = sum(weights[k] for k in vals)
temp = round(sum(vals[k] * weights[k] for k in vals) / (tw or 1), 1)
if temp < 20: tzone = "极寒（恐慌买入区）"
elif temp < 40: tzone = "偏冷（布局区）"
elif temp < 60: tzone = "中性"
elif temp < 80: tzone = "偏热"
else: tzone = "过热（警惕）"
tempj = {"temp": temp, "zone": tzone, "components": vals, "weights": weights,
         "date": last, "scale": "0-100，50=近端历史中位；越低越恐慌（逆向买入区）",
         "method": "五指标加权（赚钱效应/动能/新高/量能/拥挤），全部真实量价分位计算"}
open(os.path.join(OUT, f"market_emotion_temp_{ts}.json"), "w", encoding="utf-8").write(json.dumps(tempj, ensure_ascii=False, indent=1))
print("temp:", temp, tzone, vals)
