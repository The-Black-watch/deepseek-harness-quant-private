# -*- coding: utf-8 -*-
"""开源因子库蒸馏（第二轮）：Qlib Alpha158 + 国泰君安 GTJA 191 Alphas。

蒸馏源（均为公开成果，本地 pandas 复刻）：
  1. 微软 Qlib《Alpha158》因子族 —— qlib/contrib/data/loader.py 公式表（Kbar 9 + price 25
     + volume 5 + rolling 代表性 24 = 63 个），数据字段：OHLCV + VWAP(=amount/volume) 全齐
  2. 国泰君安研报《基于短周期价量特征的多因子选股体系》（GTJA 191）—— 开源实现
     github.com/popbo/alphas (alphas191.py) 的 pandas 公式本地复刻（benchmark 用全市场
     等权收盘/开盘指数真实合成，不编造）

口径与 build_factor_panel_full.py 完全一致：
  逐日截面 Spearman IC vs 次日收益(fwd1) → ICIR120 → 分级（A 稳定/可用/弱/反向）
产出（与上一轮 66 因子合并成总表）：
  data/factorpool/output/health/health_<ts>.csv  （含 66 + 本轮全部）
  data/factorpool/output/factor_manifest_<ts>.json
  output/因子档案_<date>.json
"""
import os, sys, json, re, glob
import datetime
import numpy as np
import pandas as pd
from scipy import stats

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
DB = os.path.join(BASE, "data", "cache", "bars.db")
SD = os.path.join(BASE, "data", "factorpool", "output")
GTJA_SRC = os.path.join(BASE, "data", "factorpool", "vendor", "alphas191.py")
if not os.path.exists(GTJA_SRC):
    GTJA_SRC = "/tmp/gtja/alphas191.py"

TODAY = datetime.date.today().strftime("%Y-%m-%d")
TS = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
os.makedirs(os.path.join(SD, "health"), exist_ok=True)

# ── 上轮 66 因子合并基座 ──
prev_files = sorted(glob.glob(os.path.join(SD, "factor_manifest_*.json")))
prev_rows = []
if prev_files:
    with open(prev_files[-1], encoding="utf-8") as f:
        prev_rows = json.load(f).get("factors", [])
print(f"[0/5] 合并基座：上一轮 {len(prev_rows)} 因子（{os.path.basename(prev_files[-1]) if prev_files else '无'}）")

print("[1/5] 加载 bars.db（qfq · 非ST · 近 290 交易日）...")
import sqlite3 as _sq
import glob as _gl
_sql = ("SELECT code, date, open, high, low, close, preclose, volume, amount, turn, pct_chg "
        "FROM daily_bar WHERE adjust='qfq' AND code NOT LIKE 'sh.%' AND code NOT LIKE 'sz.%' "
        "AND (is_st=0 OR is_st IS NULL) AND amount>0")
con = _sq.connect(f"file:{DB}?mode=ro&immutable=1", uri=True)
_frames = [pd.read_sql(_sql, con)]
con.close()
# ★2026-12-16 增量库合并（主库写保护时增量落 bars_incr*.db，单读主库漏最新交易日）
for _p in sorted(_gl.glob(os.path.join(os.path.dirname(DB), "bars_incr*.db"))):
    try:
        _c2 = _sq.connect(f"file:{_p}?mode=ro&immutable=1", uri=True)
        _frames.append(pd.read_sql(_sql, _c2))
        _c2.close()
    except Exception as _e:
        print(f"  ⚠ 增量库 {os.path.basename(_p)} 读取失败: {str(_e)[:60]}")
df = pd.concat(_frames, ignore_index=True).drop_duplicates(["code", "date"], keep="last") if len(_frames) > 1 else _frames[0]
df = df.sort_values(["code", "date"]).reset_index(drop=True)
dates = sorted(df["date"].unique())[-290:]
df = df[df["date"].isin(dates)].reset_index(drop=True)
g = df.groupby("code", group_keys=False, sort=False)
df["ret1"] = g["close"].pct_change()
df["fwd1"] = g["close"].shift(-1).div(df["close"]).sub(1)
print(f"    面板: {df['code'].nunique()} 只 × {len(dates)} 日")

F, CAT, DESCR = {}, {}, {}
def add(name, s, cat, desc):
    F[name] = s; CAT[name] = cat; DESCR[name] = desc
r1 = df["ret1"]; pre = df["preclose"]

# ════════ 蒸馏一：Qlib Alpha158（pandas 复刻 qlib/contrib/data/loader.py 公式）════════
print("[2/5] 蒸馏 Qlib Alpha158...")
W = {}
def wdf(col):
    return df.pivot_table(index="date", columns="code", values=col, aggfunc="last")
o_w, h_w, l_w, c_w, v_w, amt_w = wdf("open"), wdf("high"), wdf("low"), wdf("close"), wdf("volume"), wdf("amount")
vw_w = (amt_w / v_w.replace(0, np.nan))
ret_w = c_w.pct_change()

def _back(w):
    s = w.replace([np.inf, -np.inf], np.nan).stack()
    midx = pd.MultiIndex.from_arrays([s.index.get_level_values(1), s.index.get_level_values(0)])
    return pd.Series(s.values, index=midx).reindex(
        pd.MultiIndex.from_arrays([df["code"], df["date"]])).values

def a158(name, wexpr, desc):
    add("A158_" + name, _back(wexpr), "Alpha158", desc)

kbar = {
    "KMID":  "(c_w-o_w)/o_w",  "KLEN": "(h_w-l_w)/o_w", "KMID2": "(c_w-o_w)/(h_w-l_w)",
    "KUP":   "(h_w-np.maximum(o_w,c_w))/o_w", "KUP2": "(h_w-np.maximum(o_w,c_w))/(h_w-l_w)",
    "KLOW":  "(np.minimum(o_w,c_w)-l_w)/o_w", "KLOW2": "(np.minimum(o_w,c_w)-l_w)/(h_w-l_w)",
    "KSFT":  "(2*c_w-h_w-l_w)/o_w", "KSFT2": "(2*c_w-h_w-l_w)/(h_w-l_w)",
}
for n, f in kbar.items():
    a158(n, eval(f, {"c_w": c_w, "o_w": o_w, "h_w": h_w, "l_w": l_w, "np": np}), f"Qlib Kbar: {n}")
for d in range(5):
    a158(f"OPEN{d}", (o_w.shift(d) / c_w), f"Qlib: Ref(open,{d})/close")
    a158(f"CLOSE{d}", (c_w.shift(d) / c_w), f"Qlib: Ref(close,{d})/close")
    a158(f"HIGH{d}", (h_w.shift(d) / c_w), f"Qlib: Ref(high,{d})/close")
    a158(f"LOW{d}", (l_w.shift(d) / c_w), f"Qlib: Ref(low,{d})/close")
    a158(f"VWAP{d}", (vw_w.shift(d) / c_w), f"Qlib: Ref(vwap,{d})/close")
    a158(f"VOLUME{d}", (v_w.shift(d) / (v_w + 1e-12)), f"Qlib: Ref(volume,{d})/volume")
# rolling 代表性（窗口 5 / 20，qlib 默认 windows 之一）
for d in (5, 20):
    a158(f"ROC{d}", c_w.shift(d) / c_w, f"Qlib ROC{d}: close 动量")
    a158(f"MA{d}", c_w.rolling(d).mean() / c_w, f"Qlib MA{d}/close")
    a158(f"STD{d}", c_w.rolling(d).std() / c_w, f"Qlib STD{d}/close（波动）")
    a158(f"MAX{d}", h_w.rolling(d).max() / c_w, f"Qlib MAX{d}: 区间高点/close")
    a158(f"MIN{d}", l_w.rolling(d).min() / c_w, f"Qlib MIN{d}: 区间低点/close")
    a158(f"RSV{d}", (c_w - l_w.rolling(d).min()) / (h_w.rolling(d).max() - l_w.rolling(d).min() + 1e-12), f"Qlib RSV{d}: 价位分位")
    a158(f"IMAX{d}", h_w.rolling(d).apply(np.argmax, raw=True) / d, f"Qlib IMAX{d}: 距最高点天数/Aroon")
    a158(f"IMIN{d}", l_w.rolling(d).apply(np.argmin, raw=True) / d, f"Qlib IMIN{d}: 距最低点天数")
    a158(f"CORR{d}", np.log(v_w.replace(0, np.nan) + 1).rolling(d).corr(c_w), f"Qlib CORR{d}: 价量相关")
    a158(f"CORD{d}", ret_w.rolling(d).corr(np.log(v_w.replace(0, np.nan) / v_w.shift(1) + 1)), f"Qlib CORD{d}: 价变量比相关")
    a158(f"CNTP{d}", (ret_w > 0).rolling(d).mean(), f"Qlib CNTP{d}: 上涨天数占比")
    a158(f"SUMP{d}", ret_w.clip(lower=0).rolling(d).sum() / (ret_w.abs().rolling(d).sum() + 1e-12), f"Qlib SUMP{d}: 上行收益占比")
print(f"    Alpha158 子集蒸馏完成 {sum(1 for k in F if k.startswith('A158_'))} 个")

# ════════ 蒸馏二：GTJA 191（开源实现本地复刻）════════
print("[3/5] 蒸馏 GTJA 191 Alphas（国泰君安《短周期价量特征》）...")
try:
    src = open(GTJA_SRC, encoding="utf-8").read().splitlines()
    src = src[:1232]                                   # 剥掉 __main__ 执行段
    src = [ln for ln in src if not re.match(r"^(from (alphas|datas)|import )", ln)]
    code = "\n".join(src)
    ns = {}
    exec("import numpy as np\nfrom numpy import log\nfrom scipy.stats import rankdata\n"
         "class Alphas(object):\n    def __init__(self, df_data):\n        pass\n" + code, ns)
    # ★向量化覆盖：原实现用 Python 级 rolling.apply（5031 列 × 290 行，单因子数分钟级）
    #   且 Sumif 原实现 `sr[~cond]=0` 会原地污染底层数据（跨 alpha 串扰），一并修复
    from scipy.stats import rankdata as _rd
    def _fast_tsrank(sr, window):
        return sr.rolling(window).rank()                      # rolling.rank() ≡ rankdata(x)[-1]
    def _fast_regbeta(sr, x):
        n = len(x); t = np.arange(n, dtype=float); t -= t.mean()
        den = float((t ** 2).sum())
        return sr.rolling(n).apply(lambda y: float(((y - y.mean()) * t).sum() / den), raw=True)
    def _fast_decaylinear(sr, window):
        w = np.arange(1, window + 1, dtype=float); w /= w.sum()
        return sr.rolling(window).apply(lambda x: float(np.dot(x, w)), raw=True)
    def _fast_wma(sr, window):
        w = 0.9 ** np.arange(window - 1, -1, -1, dtype=float); w /= w.sum()
        return sr.rolling(window).apply(lambda x: float(np.dot(x, w)), raw=True)
    def _fast_highday(sr, window):
        return sr.rolling(window).apply(lambda x: float(len(x) - int(np.argmax(x))), raw=True)
    def _fast_lowday(sr, window):
        return sr.rolling(window).apply(lambda x: float(len(x) - int(np.argmin(x))), raw=True)
    def _fast_count(cond, window):
        return cond.rolling(window).sum()
    def _fast_sumif(sr, window, cond):
        return sr.where(cond, 0.0).rolling(window).sum()      # ★不原地修改，避免污染
    def _fast_returns(dfx):
        return dfx / dfx.shift(1) - 1.0
    ns.update({"Tsrank": _fast_tsrank, "Regbeta": _fast_regbeta,
               "Decaylinear": _fast_decaylinear, "Wma": _fast_wma,
               "Highday": _fast_highday, "Lowday": _fast_lowday,
               "Count": _fast_count, "Sumif": _fast_sumif, "Returns": _fast_returns})
    A191 = ns["Alphas191"]
    # 宽表 + 全市场等权 benchmark（真实数据合成）
    bm_close = c_w.mean(axis=1).to_frame().reindex(c_w.index).reindex(c_w.columns, axis=1)
    bm_open = o_w.mean(axis=1).to_frame().reindex(o_w.index).reindex(o_w.columns, axis=1)
    data = {"open": o_w, "high": h_w, "low": l_w, "close": c_w, "volume": v_w,
            "vwap": vw_w, "amount": amt_w,
            "benchmark_open": bm_open, "benchmark_close": bm_close}
    obj = A191(data)
    meths = [m for m in dir(obj) if re.match(r"^alpha\d{3}$", m)]
    print(f"    可用方法 {len(meths)} 个，逐个计算...")
    ok191, skip191 = 0, 0
    for m in meths:
        try:
            w = getattr(obj, m)()
            if not isinstance(w, pd.DataFrame):
                skip191 += 1; continue
            arr = w.replace([np.inf, -np.inf], np.nan)
            valid = float(arr.notna().values.mean())
            if valid < 0.30:                            # 有效覆盖率过低 → 跳过
                skip191 += 1; continue
            add("GTJA_" + m, _back(arr), "GTJA191", f"国泰君安191 {m}（覆盖率{valid:.0%}）")
            ok191 += 1
        except Exception:
            skip191 += 1
    print(f"    GTJA191 蒸馏完成 {ok191} 个（跳过 {skip191}：依赖缺失/公式残缺/覆盖不足）")
except Exception as e:
    print("    GTJA191 蒸馏异常（跳过）:", str(e)[:150])

# ════════ IC 体检（与上轮同口径：逐日截面 Spearman）════════
print("[4/5] 逐日截面 Spearman IC 体检...")
panel = pd.DataFrame({"code": df["code"], "date": df["date"], "fwd1": df["fwd1"]})
for k, s in F.items():
    panel[k] = np.asarray(s)
dates_u = sorted(panel["date"].unique()); n_d = len(dates_u)
# 向量化：rank(axis=1) 后逐日 pearson ≡ spearman
fwd_w = panel.pivot(index="date", columns="code", values="fwd1")
fwd_r = fwd_w.rank(axis=1)
ic_series = {}
for k in F:
    w = panel.pivot(index="date", columns="code", values=k)
    if w.notna().values.mean() < 0.10:
        ic_series[k] = pd.Series(np.nan, index=dates_u); continue
    wr = w.rank(axis=1)
    ic = np.full(n_d, np.nan)
    fv = fwd_r.values
    for i in range(n_d):
        x = wr.values[i]; y = fv[i]
        m = np.isfinite(x) & np.isfinite(y)
        if m.sum() >= 30:
            sx, sy = x[m], y[m]
            if sx.std() > 1e-9 and sy.std() > 1e-9:
                ic[i] = np.corrcoef(sx, sy)[0, 1]
    ic_series[k] = pd.Series(ic, index=dates_u)

# ════════ 审计原料落盘（--audit：高级审计方六问评审所需原始材料）════════
# ★2026-12-14 因子池专项评审：health CSV 只有汇总（icir120/ic_mean/n_days），
#   六问中的逐年稳定性/分层单调性/期限结构/自相关检验都无法从汇总反推——
#   此处把管线内存中的原始材料一次性落盘，供 validation/factor_six_audit.py 消费。
#   产出（output/audit/）：
#     ic_series.npz          全 276 因子逐日截面 IC（非重叠窗口）→ 逐年 IC / 自相关 / t 值
#     coverage.csv           每因子有效标的数 / 有效日数 / 日均覆盖占比 → 六问5 覆盖度
#     strong_quantile.npz    强因子(|ICIR|≥0.2) 10 分位逐日 T+1 组合收益 → 六问3 单调性
#     strong_horizon.npz     强因子 T+1/5/20/60 IC → 六问6 期限结构
if "--audit" in sys.argv:
    import numpy as _np
    _AUD = os.path.join(BASE, "output", "audit")
    os.makedirs(_AUD, exist_ok=True)
    # 1) 全因子逐日 IC 矩阵
    _dates = [str(d) for d in ic_series[next(iter(F))].index]
    _icm = _np.full((len(F), len(_dates)), _np.nan, dtype=_np.float32)
    for _i, _k in enumerate(F):
        _icm[_i] = ic_series[_k].values.astype(_np.float32)
    _np.savez_compressed(os.path.join(_AUD, "ic_series.npz"),
                         factors=_np.array(list(F.keys())), dates=_np.array(_dates), ic=_icm)
    # 2) 覆盖度：每因子有效标的数（最新截面）/ 有效日数（m.sum()>=30 的日数）
    _cov_rows = []
    for _k in F:
        _w = panel.pivot(index="date", columns="code", values=_k)
        _nd = int(((_w.count(axis=1) >= 30)).sum())
        _cov_rows.append({"factor": _k, "n_days_valid": _nd,
                          "n_days_total": len(_w),
                          "day_cover_ratio": round(_nd / max(1, len(_w)), 3),
                          "n_stocks_latest": int(_w.iloc[-1].notna().sum()),
                          "stock_cover_ratio": round(float(_w.iloc[-1].notna().mean()), 3)})
    import csv as _csv2
    with open(os.path.join(_AUD, "coverage.csv"), "w", newline="", encoding="utf-8") as _f:
        _w2 = _csv2.DictWriter(_f, fieldnames=list(_cov_rows[0].keys())); _w2.writeheader()
        for _r in _cov_rows: _w2.writerow(_r)
    # 3) 强因子分层（10 分位逐日 T+1 组合收益）+ 4) 期限结构——只算 |ICIR|≥0.2
    _strong = [k for k in F if ic_series[k].notna().sum() >= 60
               and (lambda s: (abs(s.mean() / s.std()) if s.std() > 1e-4 else 0) >= 0.2)(ic_series[k].dropna().tail(120))]
    print(f"[audit] 强因子(|ICIR120|≥0.2) {len(_strong)} 个 → 分层 + 期限结构…")
    _qd, _q = {}, {}
    for _k in _strong:
        _w = panel.pivot(index="date", columns="code", values=_k)
        _rk = _w.rank(axis=1)
        _cnt = _w.count(axis=1).values.reshape(-1, 1)
        _b = _np.clip(_np.ceil(_rk.values / _cnt * 10), 1, 10)         # 1..10 分位组
        _fy = fwd_w.values                                              # T+1 收益宽表
        _qmat = _np.full((10, len(_w)), _np.nan, dtype=_np.float32)
        for _d in range(len(_w)):
            _m = _np.isfinite(_b[_d]) & _np.isfinite(_fy[_d])
            if _m.sum() < 50:
                continue
            _bb = _b[_d][_m].astype(int); _yy = _fy[_d][_m]
            for _g in range(1, 11):
                _sel = _yy[_bb == _g]
                if len(_sel) >= 5:
                    _qmat[_g - 1, _d] = _sel.mean()
        _q[_k] = _qmat
        # 期限结构：fwd5/20/60 宽表 rank IC
        _h_ic = {}
        for _hz in (5, 20, 60):
            _fw = c_w.shift(-_hz).div(c_w).sub(1)
            _fr = _fw.rank(axis=1)
            _ic = _np.full(len(_w), _np.nan, dtype=_np.float32)
            _xv = _rk.values; _yv = _fr.values
            for _d in range(len(_w)):
                _m = _np.isfinite(_xv[_d]) & _np.isfinite(_yv[_d])
                if _m.sum() >= 30:
                    _sx, _sy = _xv[_d][_m], _yv[_d][_m]
                    if _sx.std() > 1e-9 and _sy.std() > 1e-9:
                        _ic[_d] = _np.corrcoef(_sx, _sy)[0, 1]
            _h_ic[_hz] = _ic
        _h_ic[1] = ic_series[_k].values.astype(_np.float32)
        _qd[_k] = _h_ic
    _np.savez_compressed(os.path.join(_AUD, "strong_quantile.npz"),
                         factors=_np.array(list(_q.keys())),
                         dates=_np.array([str(d) for d in _w.index]),
                         quantile_ret=_np.stack([_q[k] for k in _q]))
    _hd = [str(d) for d in _w.index]
    _np.savez_compressed(os.path.join(_AUD, "strong_horizon.npz"),
                         factors=_np.array(list(_qd.keys())), dates=_np.array(_hd),
                         ic_h1=_np.stack([_qd[k][1] for k in _qd]),
                         ic_h5=_np.stack([_qd[k][5] for k in _qd]),
                         ic_h20=_np.stack([_qd[k][20] for k in _qd]),
                         ic_h60=_np.stack([_qd[k][60] for k in _qd]))
    print(f"[audit] 已落盘 → {_AUD}（ic_series {len(F)} 因子 · 强因子 {len(_q)} 个）")

# ════════ 分级（A 稳定 / 可用 / 弱 / 反向）════════
def grade(k, ic):
    n = ic.notna().sum()
    if n < 60: return ("数据不足", None, None, int(n))
    tail = ic.dropna()
    def _icir(seg):
        if len(seg) < 30: return np.nan
        sd = seg.std()
        if not np.isfinite(sd) or sd < 1e-4: return np.nan
        return float(np.clip(seg.mean() / sd, -5, 5))
    icir = _icir(tail.iloc[-120:]) if len(tail) >= 120 else _icir(tail)
    icir_prev = _icir(tail.iloc[-240:-120]) if len(tail) >= 240 else np.nan
    if icir is None or np.isnan(icir):
        return ("数据不足（IC 序列退化）", None, None, int(n))
    a = abs(icir)
    if icir < 0:
        st = "反向有效" if a >= 0.2 else ("弱/失效" if a < 0.1 else "弱（反向）")
    else:
        st = "稳定有效" if a >= 0.5 else ("可用" if a >= 0.2 else ("弱" if a >= 0.1 else "弱/失效"))
    chg = (icir - icir_prev) if not np.isnan(icir_prev) else None
    return (st, round(float(icir), 3), (round(float(chg), 3) if chg is not None else None), int(n))

rows = []
for k in F:
    st, icir, chg, n = grade(k, ic_series[k])
    rows.append({"factor": k, "status": st, "icir120": icir, "icir120_chg": chg,
                 "ic_mean": round(float(ic_series[k].dropna().tail(120).mean()), 4) if ic_series[k].notna().sum() else None,
                 "n_days": n, "test_date": dates_u[-1], "category": CAT[k], "desc": DESCR[k]})

all_rows = rows + [r for r in prev_rows if r["factor"] not in {x["factor"] for x in rows}]
import csv as _csv
hp = os.path.join(SD, "health", f"health_{TS}.csv")
cols = ["factor", "status", "icir120", "icir120_chg", "ic_mean", "n_days", "test_date", "category", "desc"]
with open(hp, "w", newline="", encoding="utf-8") as f:
    w = _csv.DictWriter(f, fieldnames=cols); w.writeheader()
    for r in all_rows: w.writerow({c: r.get(c) for c in cols})

cats = {}
for r in all_rows: cats[r["category"]] = cats.get(r["category"], 0) + 1
n_stable = sum(1 for r in all_rows if r["status"] == "稳定有效")
n_ok = sum(1 for r in all_rows if r["status"] == "可用")
manifest = {"date": TODAY, "health_date": TODAY, "n_total": len(all_rows),
            "n_stable": n_stable, "n_ok": n_ok,
            "note": ("全量蒸馏+真实体检：66 因子(本地量价/情绪/事件) + Alpha101(9, WorldQuant 论文) "
                     "+ Alpha158(Qlib 公式表) + GTJA191(国泰君安研报，benchmark 全市场等权合成)；"
                     "逐日截面 Spearman IC → ICIR120 分级"),
            "distill_sources": ["WorldQuant 101 Formulaic Alphas", "Microsoft Qlib Alpha158",
                                "国泰君安《基于短周期价量特征的多因子选股体系》GTJA191 (popbo/alphas)"],
            "category_counts": cats,
            "factors": sorted(all_rows, key=lambda x: -(abs(x["icir120"]) if x["icir120"] is not None else 0))}
with open(os.path.join(SD, f"factor_manifest_{TS}.json"), "w", encoding="utf-8") as f:
    json.dump(manifest, f, ensure_ascii=False, indent=1)
with open(os.path.join(BASE, "output", f"因子档案_{TODAY}.json"), "w", encoding="utf-8") as f:
    json.dump(manifest, f, ensure_ascii=False, indent=1)
print(f"[5/5] 完成：总 {len(all_rows)} 因子（本轮新增 {len(rows)}）· 稳定 {n_stable} · 可用 {n_ok}")
print("  分类:", cats)
print("  health:", hp)
print("  manifest:", SD + f"/factor_manifest_{TS}.json")
print("\n== 本轮蒸馏 TOP20（|ICIR|）==")
for r in sorted(rows, key=lambda x: -(abs(x["icir120"]) if x["icir120"] is not None else -1))[:20]:
    print(f"   {r['factor']:16s} {r['status']:6s} ICIR={r['icir120']}  [{r['category']}]")
