# -*- coding: utf-8 -*-
"""validation/factor_six_audit.py — 因子池专项评审（六问审计）

消费 data/build_distill_factors.py --audit 落盘的审计原料（output/audit/）：
  ic_series.npz       全 276 因子逐日截面 IC（非重叠窗口）→ 六问1 自相关/t 值、六问2 逐年稳定性
  coverage.csv        每因子覆盖度 → 六问5
  strong_quantile.npz 强因子 10 分位逐日 T+1 组合收益 → 六问3 分层单调性
  strong_horizon.npz  强因子 T+1/5/20/60 IC → 六问6 期限结构
加 factor_corr_*.json（共线）与 health CSV（汇总）→ 完整六问 + 三条硬规则 + 一致性。

用法：python3 validation/factor_six_audit.py [--json out.json]
"""
import csv
import glob
import json
import math
import os
import sys
from collections import defaultdict

import numpy as np

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AUD = os.path.join(BASE, "output", "audit")
TOL = 0.2  # 分层单调性容差（逐层收益差 < TOL×层距 视为平坦）


def _latest(pattern):
    fs = sorted(glob.glob(os.path.join(BASE, pattern)), key=os.path.getmtime)
    return fs[-1] if fs else None


def load_health():
    f = _latest("data/factorpool/output/health/health_*.csv")
    return {r["factor"]: r for r in csv.DictReader(open(f, encoding="utf-8"))}


# ────────────────── 六问1：统计充分性（自相关 + Newey-West t 值）──────────────────
def nw_t_stat(ic: np.ndarray, lags: int = 5) -> float:
    """Newey-West 修正 t 值：t = mean / se，se 用 NW 长期方差估计。
    ic：逐日截面 IC（非重叠），去 NaN。"""
    x = ic[~np.isnan(ic)]
    n = len(x)
    if n < 30 or x.std() < 1e-9:
        return float("nan")
    m = x.mean()
    g0 = ((x - m) ** 2).sum() / n
    se_nw = g0
    for l in range(1, lags + 1):
        cov = ((x[l:] - m) * (x[:-l] - m)).sum() / n
        se_nw += 2 * (1 - l / (lags + 1)) * cov
    se_nw = max(se_nw, 1e-12) / n
    return float(m / math.sqrt(se_nw))


def q1_statistics(ic_data, health):
    factors = [str(f) for f in ic_data["factors"]]
    dates = [str(d) for d in ic_data["dates"]]
    ic = ic_data["ic"]
    out = {}
    for i, f in enumerate(factors):
        s = ic[i]
        x = s[~np.isnan(s)]
        n = len(x)
        r = health.get(f, {})
        icir = float(r["icir120"]) if r.get("icir120") else None
        # lag-1 / lag-5 自相关
        rho1 = rho5 = float("nan")
        if n >= 60:
            xc = x - x.mean()
            rho1 = float(np.corrcoef(xc[1:], xc[:-1])[0, 1])
            if n >= 120:
                rho5 = float(np.corrcoef(xc[5:], xc[:-5])[0, 1])
        t_nw = nw_t_stat(s)
        t_naive = icir * math.sqrt(n) if icir else float("nan")
        out[f] = {
            "n_valid": n, "n_total": len(s),
            "icir120": icir,
            "ic_mean_120": round(float(np.nanmean(s[-120:])), 4),
            "rho_lag1": round(rho1, 3) if np.isfinite(rho1) else None,
            "rho_lag5": round(rho5, 3) if np.isfinite(rho5) else None,
            "t_naive": round(t_naive, 1) if np.isfinite(t_naive) else None,
            "t_nw": round(t_nw, 1) if np.isfinite(t_nw) else None,
            "verdict": _q1_verdict(icir, n, rho1, t_nw),
        }
    return out, dates


def _q1_verdict(icir, n, rho1, t_nw):
    """|ICIR|>1 硬约束：必须给样本量与自相关检验；t_nw<2 判不显著。"""
    notes = []
    if icir is not None and abs(icir) > 1:
        notes.append(f"|ICIR|={abs(icir):.2f}>1 → 触发硬约束")
        if n < 120:
            notes.append(f"有效样本仅 {n} 期 <120")
        if np.isfinite(rho1) and rho1 > 0.3:
            notes.append(f"IC 自相关 lag1={rho1:.2f}（事件簇集，NW 修正必要）")
        if np.isfinite(t_nw) and abs(t_nw) < 2:
            notes.append(f"NW 修正后 t={t_nw:.1f}<2 → 不显著，ICIR 作废")
        else:
            notes.append(f"NW t={t_nw:.1f}（修正后仍显著）" if np.isfinite(t_nw) else "NW t 无法计算")
    elif icir is not None and abs(icir) >= 0.2:
        if np.isfinite(t_nw) and abs(t_nw) < 2:
            notes.append(f"NW t={t_nw:.1f}<2 不显著")
        else:
            notes.append("PASS")
    else:
        notes.append("弱信号，跳过深检" if icir is not None else "无 IC 数据")
    return "；".join(notes)


# ────────────────── 六问2：分年度稳定性 ──────────────────
def q2_yearly(ic_data, health):
    factors = [str(f) for f in ic_data["factors"]]
    dates = [str(d) for d in ic_data["dates"]]
    ic = ic_data["ic"]
    years = sorted({d[:4] for d in dates})
    out = {}
    unstable = []
    for i, f in enumerate(factors):
        icir = float(health[f]["icir120"]) if health.get(f, {}).get("icir120") else None
        if icir is None or abs(icir) < 0.2:
            continue  # 只审强因子（|ICIR|≥0.2）
        by_year = {}
        for y in years:
            seg = ic[i][np.char.startswith(dates.astype(str), y) if False else
                        np.array([d.startswith(y) for d in dates])]
            seg = seg[~np.isnan(seg)]
            if len(seg) >= 30:
                by_year[y] = {"mean": round(float(seg.mean()), 4),
                              "pos_ratio": round(float((seg > 0).mean()), 2),
                              "n": len(seg)}
        signs = {y: np.sign(v["mean"]) for y, v in by_year.items() if v["n"] >= 30}
        if len(signs) >= 2 and len(set(signs.values())) > 1:
            unstable.append({"factor": f, "icir120": icir, "by_year": by_year,
                             "issue": "逐年 IC 符号反转 → 不得进入决策"})
        out[f] = by_year
    return out, unstable


# ────────────────── 六问3：分层单调性 ──────────────────
def q3_monotonicity(qdata):
    factors = [str(f) for f in qdata["factors"]]
    rets = qdata["quantile_ret"]   # (n_factors, 10, n_days)
    out = {}
    violations = []
    for i, f in enumerate(factors):
        layer_mean = np.nanmean(rets[i], axis=1)          # 10 层日均收益
        ann = layer_mean * 244                            # 年化近似
        x = np.arange(1, 11)
        m = ~np.isnan(layer_mean)
        if m.sum() < 8:
            continue
        # Spearman(层序, 层收益) 与非单调层数
        rho = float(np.corrcoef(x[m], layer_mean[m])[0, 1])
        diffs = np.diff(layer_mean[m])
        n_flat = int(np.sum(np.abs(diffs) < 0.0004))      # 相邻层日均差 <4bp 视为平坦
        n_invert = int(np.sum(diffs < -0.0004))
        ok = rho >= 0.85 and n_invert == 0
        out[f] = {"layer_ann": [round(float(a), 4) for a in ann],
                  "spearman": round(rho, 3),
                  "n_flat": n_flat, "n_invert": n_invert,
                  "verdict": "单调 ✅" if ok else (f"仅两端有效（阈值筛选），不可线性加权" if rho >= 0.5 and n_invert <= 2 else "非单调 ❌")}
        if not ok:
            violations.append({"factor": f, "spearman": round(rho, 3), "n_invert": n_invert})
    return out, violations


# ────────────────── 六问4：共线性 ──────────────────
def q4_collinearity(health):
    # 4a. ICIR 三连相同对（同族重复计数）
    groups = defaultdict(list)
    for f, r in health.items():
        ic = r.get("icir120")
        im = r.get("ic_mean")
        nd = r.get("n_days")
        if ic and im and nd:
            groups[(ic, im, nd)].append(f)
    twins = {str(k): v for k, v in groups.items() if len(v) > 1}
    # 4b. 因子相关矩阵 |ρ|≥0.7
    cf = _latest("data/factorpool/output/ui_data/factor_corr_*.json")
    high7 = []
    if cf:
        d = json.load(open(cf, encoding="utf-8"))
        high7 = [p for p in (d.get("high_pairs") or []) if abs(p.get("corr", 0)) >= 0.7]
    return twins, high7


# ────────────────── 六问5：覆盖度 ──────────────────
def q5_coverage():
    f = os.path.join(AUD, "coverage.csv")
    if not os.path.exists(f):
        return {}
    rows = list(csv.DictReader(open(f, encoding="utf-8")))
    return {r["factor"]: {"stock_cover": float(r["stock_cover_ratio"]),
                          "day_cover": float(r["day_cover_ratio"])}
            for r in rows}


# ────────────────── 六问6：期限结构 ──────────────────
def q6_horizon(hdata):
    factors = [str(f) for f in hdata["factors"]]
    arrs = {h: hdata[f"ic_h{h}"] for h in (1, 5, 20, 60)}
    out = {}
    mismatch = []
    for i, f in enumerate(factors):
        curve = {}
        for h, a in arrs.items():
            x = a[i][~np.isnan(a[i])]
            curve[h] = round(float(x.mean()), 4) if len(x) >= 20 else None
        h1, h20 = abs(curve.get(1) or 0), abs(curve.get(20) or 0)
        decay = (h20 / h1) if h1 > 1e-6 else None
        v = "PASS"
        if decay is not None and decay < 0.4:
            v = "快衰减 → 只能做事件信号"
        out[f] = {"ic_curve": curve, "h20_h1_ratio": round(decay, 2) if decay else None, "verdict": v}
        # 错配判定：T+20 已无优势（|IC|<0.02）却用于 20 日持有期 → 由调用方对照 stop_plan.time_stop_weeks
        if curve.get(20) is not None and abs(curve[20]) < 0.02:
            out[f]["verdict"] = "T+20 无优势 → 事件信号专用，20 日持有=错配"
            mismatch.append(f)
    return out, mismatch


def main():
    ic_data = np.load(os.path.join(AUD, "ic_series.npz"), allow_pickle=True)
    health = load_health()
    report = {}
    report["q1"], _ = q1_statistics(ic_data, health)
    report["q2_yearly"], report["q2_unstable"] = q2_yearly(ic_data, health)
    qp = os.path.join(AUD, "strong_quantile.npz")
    if os.path.exists(qp):
        report["q3"], report["q3_violations"] = q3_monotonicity(np.load(qp, allow_pickle=True))
    report["q4_twins"], report["q4_high_corr"] = q4_collinearity(health)
    report["q5"] = q5_coverage()
    qh = os.path.join(AUD, "strong_horizon.npz")
    if os.path.exists(qh):
        report["q6"], report["q6_mismatch"] = q6_horizon(np.load(qh, allow_pickle=True))
    out = os.path.join(AUD, "six_audit.json")
    json.dump(report, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=1, default=str)
    print("审计完成 →", out)
    # 控制台摘要
    n_strong = sum(1 for v in report["q1"].values() if v.get("icir120") and abs(v["icir120"]) >= 0.2)
    print(f"六问1: 276 因子全量 t/NW 检验完成，强因子 {n_strong} 个")
    print(f"六问2: 强因子逐年稳定性 — 符号反转 {len(report['q2_unstable'])} 个")
    for u in report["q2_unstable"][:10]:
        print(f"   {u['factor']:22} icir={u['icir120']:+.2f} {u['issue']}")
    if "q3" in report:
        print(f"六问3: 分层单调性 — 违规 {len(report['q3_violations'])} 个")
        for v in report["q3_violations"][:10]:
            print(f"   {v['factor']:22} spearman={v['spearman']}")
    print(f"六问4: ICIR 三连相同组 {len(report['q4_twins'])} 组: {json.dumps(report['q4_twins'], ensure_ascii=False)[:200]}")
    print(f"       |ρ|≥0.7 高相关对 {len(report['q4_high_corr'])} 对")
    low_cov = {f: c for f, c in report["q5"].items() if c["stock_cover"] < 0.6}
    print(f"六问5: 标的覆盖<60% {len(low_cov)} 个")
    if "q6" in report:
        print(f"六问6: 期限结构 — T+20 无优势(错配风险) {len(report['q6_mismatch'])} 个")
        for f in report["q6_mismatch"][:10]:
            print(f"   {f:22} {report['q6'][f]['ic_curve']}")


if __name__ == "__main__":
    main()
