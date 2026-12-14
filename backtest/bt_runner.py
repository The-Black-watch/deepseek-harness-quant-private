# -*- coding: utf-8 -*-
"""动态回测运行器（2026-08-14 用户：回测做成动态，按参数即时跑 + 前端 SVG 渲染）

提供 run_backtest(strategy, topn, stocks, start, end) → 指标 + 净值序列，
供 /api/live/backtest_run 调用（因子页「回测」Tab 动态跑）。

策略注册表（STRATEGIES，前端 /api/live/backtest_strategies 动态读取）：
  tech3      技术三因子（rps_120 反转 + lowvol_60 反转 + near_high_250 正向）· 月频
  script1    大市值三因子（营收增长率 + 市值 + Beta，高增长大市值高Beta）· 月频
  turn_low   低换手防御（20 日均换手截面最低 TopN，40 交易日调仓）· 防守主方案
  factor_all 因子全量回测（外包因子池技术面因子逐个 top10% → 归档）· 批处理

性能：价格面板 + 财务/市值数据按 key 缓存，重复跑不重载（首次 ~5-15s → 后续 ~1-2s）。
"""
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from data.cache import DailyCache

# ★修复：原为 Windows 硬编码 r"data\cache"（Linux/macOS 下指向不存在的目录）
#   → 统一走 data.cache 的唯一解析（LWQUANT_CACHE_DIR > params.yaml > 默认）
from data.cache import CACHE_DIR as _CACHE_DIR
CACHE = str(_CACHE_DIR)
# 缓存（动态回测重复跑用）
_PANEL = {"key": None, "closes": None}
_FIN = None
_MV = None

# ★2026-08-16 策略注册表（前端菜单 = 本表动态生成；新增策略在此登记 + 在 run_backtest 分发）
STRATEGIES = {
    "tech3": {
        "name": "技术三因子", "category": "策略", "instant": True,
        "desc": "rps_120 反转 + lowvol_60 反转 + near_high_250 正向，月频 TopN 等权，T+1 开盘执行",
        "factors": ["rps_120", "lowvol_60", "near_high_250"],
        "defaults": {"topn": 5, "stocks": 300},
        "rebalance": "M",
    },
    "script1": {
        "name": "大市值三因子", "category": "复刻", "instant": True,
        "desc": "营收增长率 + 市值 + Beta（高增长大市值高Beta），月频 TopN 等权，T+1 开盘执行",
        "factors": ["营收增长率", "市值", "Beta"],
        "defaults": {"topn": 5, "stocks": 300},
        "rebalance": "M",
    },
    "turn_low": {
        "name": "低换手防御", "category": "策略", "instant": True,
        "desc": "20 日均换手截面最低 TopN 等权，40 交易日调仓，T+1 执行，无止损无择时（防守主方案）",
        "factors": ["turn_20d"],
        "defaults": {"topn": 20, "stocks": 300},
        "rebalance": 40,
    },
    "factor_all": {
        "name": "因子全量回测", "category": "因子", "instant": False,
        "desc": "外包因子池技术面因子逐个 top10% 季度调仓全量回测（批处理 ~1-3 分钟，结果入归档）",
        "factors": ["tech 因子族"],
        "defaults": {"topn": 10, "stocks": 300},
        "rebalance": "Q",
    },
}


def list_strategies() -> dict:
    """策略目录（前端菜单/筛选/选择用）——先合并外部注册（config/strategies.yaml）"""
    _load_external_strategies()
    return {k: {**v, "id": k} for k, v in STRATEGIES.items()}


# ★2026-08-16 动态化铁律：策略外部注册（config/strategies.yaml extra 合并进注册表，同名覆盖）
_EXT_LOADED = False


def _load_external_strategies():
    """读 config/strategies.yaml 的 extra 段 → 合并进 STRATEGIES（新增策略 = 改配置，不改代码）。
    策略类型：
      factor_list: [{name, sign}] 声明式因子组合（FACTOR_FUNCS 动态合成评分）
      scorer: 内置评分函数名（tech3/script1/turn_low）
    """
    global _EXT_LOADED
    if _EXT_LOADED:
        return
    _EXT_LOADED = True
    try:
        import yaml as _yaml
        cfg_path = BASE / "config" / "strategies.yaml"
        if not cfg_path.exists():
            return
        cfg = _yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        for k, v in (cfg.get("extra") or {}).items():
            if isinstance(v, dict):
                STRATEGIES[str(k)] = {**v, "external": True}
    except Exception as _e:
        print(f"[bt_runner] strategies.yaml 加载失败（用内置注册表）: {_e}")


def _compose_score(closes, factor_list):
    """声明式因子组合评分：factor_list=[{name, sign}] → 各因子方向化 rank 均值（score 越大越好）"""
    from factors.factor_engine import FACTOR_FUNCS
    s = pd.DataFrame(0.0, index=closes.index, columns=closes.columns)
    for f in factor_list or []:
        name = f.get("name")
        sign = float(f.get("sign", 1) or 1)
        fn = FACTOR_FUNCS.get(name)
        if not fn:
            continue
        s = s + (fn(closes.astype(float)) * sign).rank(axis=1, pct=True)
    return s / max(len(factor_list or []), 1)


def _q(sql, db, params=()):
    # ★修复：缺库时 sqlite 只报 "unable to open database file"（看不出缺哪个文件）
    #   → 前置成带文件名 + 补数据指引的中文错误，CLI / 前端可直接照做
    import os as _os
    if not _os.path.exists(str(db)):
        raise FileNotFoundError(
            f"缺少数据文件 {db} —— 回测需要 bars.db（行情）+ hist_mv.db（流通市值）。"
            "先跑 data/build_hist_mv.py / data/build_unified_db.py，或使用演示数据模式")
    # ★2026-12-10：原来用 immutable=1，在数据更新正在写库时会读到半成品镜像
    #   （database disk image is malformed）→ 回测股票池空。改用全站统一的 ro_connect。
    from data.db import ro_connect
    con = ro_connect(str(db), timeout=20)
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


_UNIVERSE_NOTE = {"src": "", "note": ""}


def _load_pool(stocks):
    """股票池。**市值库缺失时自动退回「流动性宇宙」**（近 60 日成交额 TopN）

    说明：市值为市值加权/分域权重的依据；没有 hist_mv.db 时用成交额近似「可交易性」，
    能跑通 T+1 开盘执行的完整回测链路，但宇宙口径要在报告里披露（见 _UNIVERSE_NOTE）。
    """
    import os as _os
    mv_db = f"{CACHE}/hist_mv.db"
    codes = []
    if _os.path.exists(mv_db):
        try:
            # ★修复：市值库月份硬编码 '2020-12'（该月缺失时直接空池）→ 退回库内最新可用月份
            rows = _q("SELECT code, circ_mv FROM hist_mv WHERE month='2020-12'", mv_db)
            if not rows:
                rows = _q("SELECT code, circ_mv FROM hist_mv "
                          "WHERE month=(SELECT MAX(month) FROM hist_mv)", mv_db)
        except Exception:
            rows = []
        if rows:
            top = sorted(rows, key=lambda r: -(r[1] or 0))[:stocks * 3]
            codes = [r[0] for r in top]
            _UNIVERSE_NOTE.update({"src": "hist_mv(流通市值)", "note": "按流通市值取最大 TopN"})
    if not codes:
        # ---- 回退：流动性宇宙（成交额近似规模/可交易性）----
        try:
            last_day = _q("SELECT MAX(date) FROM daily_bar WHERE adjust='qfq'", f"{CACHE}/bars.db")[0][0]
            rows = _q("SELECT code, SUM(amount) AS amt FROM daily_bar WHERE adjust='qfq' "
                      "AND date>=date(?,'-90 day') AND date<=? AND amount IS NOT NULL "
                      "GROUP BY code ORDER BY amt DESC LIMIT ?", f"{CACHE}/bars.db",
                      (last_day, last_day, stocks * 3))
        except Exception:
            rows = []
        codes = [r[0] for r in rows]
        _UNIVERSE_NOTE.update({
            "src": "amount(近90日成交额)",
            "note": "缺 hist_mv.db → 用近 90 日累计成交额近似「大市值/可交易」TopN（口径已披露）",
        })
    if not codes:
        raise ValueError(f"股票池为空：既无 {mv_db}，bars.db 也取不到成交额（先跑数据更新）")
    if not codes:
        return []
    ph = ",".join("?" * len(codes))
    # ★修复：有效交易日门槛原来硬写 1000 天（≈5 年）——数据窗口更短时（如演示数据约 2 年）
    #   每一只都被判"数据不足"→ 空池 → 下游 compute_metrics 抛 KeyError: 'annual_return'。
    #   改为按窗口内「有行情的交易日数」自适应（60%，下限 60 天，上限 1000 天）：
    #   全量数据（≈1700 天）仍取满 1000 天门槛，行为不变；短窗口则按比例放宽。
    dense = _q("SELECT COUNT(*) FROM (SELECT date FROM daily_bar "
               "WHERE adjust='qfq' AND date>='2020-06-01' AND date<='2025-12-31' "
               "GROUP BY date HAVING COUNT(*)>=100)", f"{CACHE}/bars.db")[0][0] or 0
    need = min(1000, max(60, int(dense * 0.6)))
    ok = set(r[0] for r in _q(
        f"SELECT code FROM daily_bar WHERE code IN ({ph}) AND date>='2020-06-01' AND date<='2025-12-31' "
        f"GROUP BY code HAVING COUNT(*)>={need}", f"{CACHE}/bars.db", codes))
    return [c for c in codes if c in ok][:stocks]


def _load_prices(codes, start, end):
    """加载 close/open/high 面板（T+1 open 执行 + 涨停过滤用）"""
    cache = DailyCache()
    batch = cache.get_daily_batch(codes, start="2020-06-01", end=end, adjust="qfq",
                                  fields=["close", "open", "high"])
    close_s, open_s, high_s = {}, {}, {}
    for c, df in batch.items():
        if len(df) < 250:
            continue
        df = df.set_index("date").sort_index()
        close_s[c] = df["close"]
        open_s[c] = df["open"]
        high_s[c] = df["high"]
    calendar = [r[0] for r in _q(
        "SELECT DISTINCT date FROM daily_bar WHERE date>='2020-06-01' AND date<=? ORDER BY date",
        f"{CACHE}/bars.db", (end,))]
    return {
        "close": pd.DataFrame({c: close_s[c].reindex(calendar) for c in close_s}).ffill(),
        "open": pd.DataFrame({c: open_s[c].reindex(calendar) for c in open_s}).ffill(),
        "high": pd.DataFrame({c: high_s[c].reindex(calendar) for c in high_s}).ffill(),
    }


def _get_panel(stocks, start, end):
    key = (stocks, start, end)
    if _PANEL["key"] != key:
        codes = _load_pool(stocks)
        _PANEL["key"] = key
        _PANEL["data"] = _load_prices(codes, start, end)
    return _PANEL["data"]


def _load_fin():
    global _FIN
    if _FIN is None:
        rows = _q("SELECT code, end_date, ann_date, total_revenue, n_income FROM financials_ts",
                  f"{CACHE}/finance_ts.db")
        fin = pd.DataFrame(rows, columns=["code", "end_date", "ann_date", "total_revenue", "n_income"])
        fin["code6"] = fin["code"].str[:6]
        fin["end"] = pd.to_datetime(fin["end_date"])
        fin["ann"] = pd.to_datetime(fin["ann_date"])
        fin = fin.sort_values(["code6", "end"])
        fin["rev_yoy"] = fin.groupby("code6")["total_revenue"].transform(lambda s: s / s.shift(4) - 1)
        _FIN = fin
    return _FIN


def _load_mv():
    global _MV
    if _MV is None:
        rows = _q("SELECT month, code, circ_mv FROM hist_mv WHERE month>='2020-06'", f"{CACHE}/hist_mv.db")
        _MV = pd.DataFrame(rows, columns=["month", "code", "circ_mv"]).pivot_table(
            index="month", columns="code", values="circ_mv")
    return _MV


def _compute_beta(closes, window=60):
    ret = closes.pct_change()
    mkt = ret.mean(axis=1)
    rm = ret.rolling(window).mean()
    mm = mkt.rolling(window).mean()
    cov = (ret.sub(rm, axis=0).mul((mkt - mm), axis=0)).rolling(window).mean()
    var = (mkt - mm).pow(2).rolling(window).mean()
    return cov.div(var.replace(0, np.nan), axis=0)


def _tech3_score(closes):
    """技术三因子：rank 越大越好"""
    from factors.factor_engine import FACTOR_FUNCS
    s = pd.DataFrame(0.0, index=closes.index, columns=closes.columns)
    for name, sign in [("rps_120", -1), ("lowvol_60", -1), ("near_high_250", 1)]:
        s = s + (FACTOR_FUNCS[name](closes.astype(float)) * sign).rank(axis=1, pct=True)
    return s / 3


def _script1_score(closes):
    """脚本1 三因子（营收增长率 + 市值 + Beta）：只算月末，返回 rank 越大越好"""
    beta = _compute_beta(closes)
    fin = _load_fin()
    mdf = _load_mv()
    codes6 = [c.split(".")[0] for c in closes.columns]
    score = pd.DataFrame(np.nan, index=closes.index, columns=closes.columns)
    ym = closes.index.astype(str).str[:7]
    month_ends = pd.Series(closes.index).groupby(ym).max().tolist()
    for me in month_ends:
        pos = closes.index.get_loc(me)
        if pos < 60:
            continue
        me_dt = pd.to_datetime(me)
        b = beta.iloc[pos].dropna()
        latest = fin[fin["ann"] <= me_dt].sort_values("end").groupby("code6").tail(1)
        rmap = dict(zip(latest["code6"], latest["rev_yoy"]))
        mrow = mdf.reindex([me_dt.strftime("%Y-%m")])
        mcap = mrow.iloc[0].dropna() if len(mrow) else pd.Series(dtype=float)
        common = [c for c in closes.columns if c in b.index]
        rev_s = pd.Series({c: rmap.get(c6, np.nan) for c, c6 in zip(closes.columns, codes6)})
        rr = rev_s[common].rank(ascending=False, method="min")
        cr = pd.Series({c: mcap.get(c, np.nan) for c in common}).rank(ascending=False, method="min")
        br = b[common].rank(ascending=False, method="min")
        score.loc[me, common] = -((rr + cr + br) / 3)   # 负号 → rank 越大越好
    return score


def _turn_low_score(closes):
    """低换手防御：20 日均换手截面 rank 取反（低换手=高分），score 越大越好。
    数据：bars.db turn 列（2019 起覆盖 90%+；2019 前缺失，回测窗口从 2019-04 起）。"""
    codes = closes.columns.tolist()
    ph = ",".join("?" * len(codes))
    rows = _q(
        "SELECT date, code, turn FROM daily_bar WHERE code IN ({}) AND turn IS NOT NULL AND date>=?".format(ph),
        f"{CACHE}/bars.db", codes + [str(closes.index[0])])
    if not rows:
        return pd.DataFrame(0.5, index=closes.index, columns=codes)
    t = pd.DataFrame(rows, columns=["date", "code", "turn"]).pivot_table(
        index="date", columns="code", values="turn", aggfunc="last")
    t20 = t.rolling(20, min_periods=20).mean()
    r = t20.rank(axis=1, pct=True)                 # 小 = 低换手
    r = r.reindex(index=closes.index, columns=codes).ffill().fillna(0.5)
    return -r                                      # 取反 → 低换手高分（score 越大越好）


def _monthly_backtest(closes, opens, highs, score, topn):
    """月度调仓 Top N 等权（score 越大越好），★T+1 open 买入 + 一字板涨停过滤，返回日收益序列"""
    return _period_backtest(closes, opens, highs, score, topn, rebalance="M")


def _period_backtest(closes, opens, highs, score, topn, rebalance="M"):
    """泛化调仓回测：rebalance='M' 月频 / 40 等交易日数 / 'Q' 季度。
    ★T+1 open 买入 + 一字板涨停过滤（open≈high 买不进），返回日收益序列。"""
    if isinstance(rebalance, int):
        # 固定交易日调仓：每 rebalance 个交易日选一次（跳过前 60 日热身）
        positions = list(range(60, len(closes.index), rebalance))
        if positions and positions[-1] < len(closes.index) - 1:
            positions.append(len(closes.index) - 1)
        ret = pd.Series(0.0, index=closes.index)
        for i, pos in enumerate(positions[:-1]):
            nxt_pos = positions[i + 1]
            sc = score.iloc[pos].dropna()
            if len(sc) < topn:
                continue
            picks = sc.nlargest(topn).index.tolist()
            buy_pos = pos + 1
            if buy_pos > nxt_pos:
                continue
            bo = opens.iloc[buy_pos].reindex(picks)
            bh = highs.iloc[buy_pos].reindex(picks)
            buyable = bo[(bo < bh - 1e-9)].index
            if len(buyable) < 1:
                continue
            seg = closes[buyable].iloc[buy_pos: nxt_pos + 1].pct_change().fillna(0)
            seg.iloc[0] = (closes.iloc[buy_pos][buyable] / opens.iloc[buy_pos][buyable] - 1).values
            if len(seg):
                ret.loc[seg.index] = seg.mean(axis=1)
        return ret
    ym = closes.index.astype(str).str[:7]
    if rebalance == "Q":
        qm = pd.Series(closes.index).dt.to_period("Q").astype(str)
        period_ends = pd.Series(closes.index).groupby(qm.values).max().tolist()
    else:
        period_ends = pd.Series(closes.index).groupby(ym).max().tolist()
    ret = pd.Series(0.0, index=closes.index)
    for i, me in enumerate(period_ends):
        pos = closes.index.get_loc(me)
        if pos < 60:
            continue
        sc = score.iloc[pos].dropna()
        if len(sc) < topn:
            continue
        picks = sc.nlargest(topn).index.tolist()
        nxt = period_ends[i + 1] if i + 1 < len(period_ends) else closes.index[-1]
        nxt_pos = closes.index.get_loc(nxt) if nxt in closes.index else len(closes) - 1
        buy_pos = pos + 1
        if buy_pos > nxt_pos:
            continue
        # T+1 open 买入 + 一字板涨停过滤（open≈high 买不进）
        bo = opens.iloc[buy_pos].reindex(picks)
        bh = highs.iloc[buy_pos].reindex(picks)
        buyable = bo[(bo < bh - 1e-9)].index
        if len(buyable) < 1:
            continue
        seg = closes[buyable].iloc[buy_pos: nxt_pos + 1].pct_change().fillna(0)
        # 首日收益 = close[buy_pos]/open[buy_pos] - 1（open 买入）
        seg.iloc[0] = (closes.iloc[buy_pos][buyable] / opens.iloc[buy_pos][buyable] - 1).values
        if len(seg):
            ret.loc[seg.index] = seg.mean(axis=1)
    return ret


def _backtest_fingerprint(closes) -> dict:
    """★2026-12-14 全站走查 #03：回测指纹——data_hash/code_version/random_seed。
    同指纹两次运行必须给出同一结果；结果不同时能定位是「数据变了」还是「代码变了」。
    （回测无随机，random_seed 恒 0；data_hash 用收盘价矩阵稳定采样 hash，O(1) 快）"""
    import hashlib
    import subprocess
    data_hash = "n/a"
    try:
        arr = closes.astype(float).values
        h = hashlib.md5()
        h.update(str(arr.shape).encode())
        h.update(b"|")
        step = max(1, arr.shape[1] // 20)
        for i in range(0, arr.shape[1], step):
            col = arr[:, i]
            h.update(f"{float(col[0]):.4f},{float(col[-1]):.4f},".encode())
        h.update(f"sum={float(arr.sum()):.2f}".encode())
        data_hash = h.hexdigest()[:16]
    except Exception:
        pass
    code_version = "n/a"
    try:
        r = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=str(BASE),
                           capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            code_version = r.stdout.strip()
    except Exception:
        pass
    return {"data_hash": data_hash, "code_version": code_version, "random_seed": 0}


def run_backtest(strategy="tech3", topn=5, stocks=300, start="2021-01-01", end="2025-12-31"):
    """运行回测 → {metrics, dates, nav, bench_nav, params, elapsed_s}。
    ★每次运行自动存档：历史 JSON（时间戳）+ 当前最新（latest_{key}，同参数覆盖）。
    ★2026-08-16：按 STRATEGIES 注册表分发（tech3/script1/turn_low 即时；factor_all 批处理）。"""
    from backtest.bt_report import archive, compute_metrics, save_latest
    _load_external_strategies()   # ★动态化：合并外部策略注册（config/strategies.yaml）
    meta = STRATEGIES.get(strategy) or STRATEGIES["tech3"]

    # ── factor_all：批处理（调用 backtest_all_factors.main，结果已归档到 output/backtest_archive/）──
    if strategy == "factor_all":
        t0 = time.time()
        py = sys.executable
        try:
            subprocess.run([py, str(BASE / "backtest" / "backtest_all_factors.py")],
                           cwd=str(BASE), timeout=600)
            return {
                "metrics": {"annual_return": None, "sharpe": None, "max_drawdown": None, "n_days": 0},
                "params": {"strategy": strategy, "topn": topn, "stocks": stocks, "start": start, "end": end},
                "elapsed_s": round(time.time() - t0, 2),
                "archived": True, "batch": True,
                "note": "因子全量回测已完成，结果见下方「历史归档」（category=因子）",
            }
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "因子全量回测超时（>10 分钟）", "params": {"strategy": strategy}}

    t0 = time.time()
    panel = _get_panel(stocks, start, end)
    closes, opens, highs = panel["close"], panel["open"], panel["high"]
    # ★修复：股票池为空时（数据窗口不足/市值库缺失）原来一路走到 compute_metrics
    #   才抛 KeyError: 'annual_return'，看不出原因 → 前置为可执行的中文错误
    if closes.empty or closes.shape[1] == 0:
        raise ValueError(
            f"回测股票池为空：{start}~{end} 窗口内没有满足条件（有效交易日 ≥ 门槛）的股票。"
            f"检查：① hist_mv.db 市值库月份覆盖 ② bars.db 该窗口的完整交易日数"
            f"（演示数据仅覆盖 2024-12 之后的全市场行情）")
    # ★动态化：外部策略评分分发（factor_list 声明式组合 / scorer 内置函数 / 内置策略）
    if meta.get("factor_list"):
        score = _compose_score(closes, meta["factor_list"])
    elif meta.get("scorer") == "script1":
        score = _script1_score(closes)
    elif meta.get("scorer") == "turn_low" or (meta.get("external") and meta.get("factors") == ["turn_20d"]):
        score = _turn_low_score(closes)
    elif strategy == "script1":
        score = _script1_score(closes)
    elif strategy == "turn_low":
        score = _turn_low_score(closes)
    else:
        score = _tech3_score(closes)
    ret = _period_backtest(closes, opens, highs, score, topn, rebalance=meta.get("rebalance", "M"))
    ret = ret.loc[ret.index.astype(str) >= start]
    cost = 0.00026 + 0.0005 + 0.001   # 佣金+印花税+滑点，每月全换仓摊到日
    ret = ret - cost * 2 * 60 / max(len(ret), 1)
    bench = closes.pct_change().fillna(0).mean(axis=1).loc[ret.index]
    nav = (1 + ret).cumprod()
    bench_nav = (1 + bench).cumprod()
    metrics = compute_metrics(ret)
    bench_metrics = compute_metrics(bench)
    excess_nav = (nav / bench_nav)   # 超额净值（策略相对基准）
    excess_annual = metrics["annual_return"] - bench_metrics["annual_return"]

    # 归档（每次运行都存档；latest 覆盖旧值，历史时间戳保留）
    n_stocks = int(closes.shape[1])
    key = f"{strategy}_t{topn}_s{n_stocks}_{start}_{end}".replace("-", "")
    title = f"{meta['name']}Top{topn}"
    category = meta["category"]
    # ★2026-12-10：结论分级按 .dsh/skills/backtest-acceptance 口径
    #   有效 = 年化>0 且 夏普>0.5；观察 = 年化>0 但夏普≤0.5；无效 = 年化≤0
    _ann = metrics.get("annual_return") or 0.0
    _shp = metrics.get("sharpe")
    if _ann <= 0:
        verdict = "无效"
    elif _shp is not None and _shp > 0.5:
        verdict = "有效"
    else:
        verdict = "观察"
    pfull = {"name": title, "strategy": strategy, "topn": topn, "stocks": n_stocks,
             "start": start, "end": end, **_backtest_fingerprint(closes)}
    slug = f"{strategy}_t{topn}_s{n_stocks}"
    archive(ret, params=pfull, benchmark=bench, name=slug, category=category,
            factors=meta.get("factors", []), verdict=verdict, save_html=False)   # 历史（JSON，轻量）
    save_latest(key, ret, params=pfull, benchmark=bench, category=category,
                factors=meta.get("factors", []), verdict=verdict)                 # 当前最新（覆盖）

    return {
        "metrics": metrics,
        "bench_metrics": {"annual_return": bench_metrics["annual_return"],
                          "sharpe": bench_metrics["sharpe"],
                          "max_drawdown": bench_metrics["max_drawdown"]},
        "excess_annual": excess_annual,
        "dates": [str(d)[:10] for d in nav.index],
        "nav": [round(float(v), 4) for v in nav.values],
        "bench_nav": [round(float(v), 4) for v in bench_nav.values],
        "excess_nav": [round(float(v), 4) for v in excess_nav.values],
        "params": {"strategy": strategy, "topn": topn, "stocks": n_stocks,
                   "start": start, "end": end,
                   "universe": _UNIVERSE_NOTE.get("src"), "universe_note": _UNIVERSE_NOTE.get("note")},
        "elapsed_s": round(time.time() - t0, 2),
        "archived": True, "key": key,
    }


if __name__ == "__main__":
    r = run_backtest("tech3", 5, 300)
    m = r["metrics"]
    print(f"tech3: 年化 {m['annual_return']:.1%} 回撤 {m['max_drawdown']:.1%} 夏普 {m['sharpe']:.2f} "
          f"耗时 {r['elapsed_s']}s 样本 {m['n_days']} 天")
    r2 = run_backtest("script1", 5, 300)
    m2 = r2["metrics"]
    print(f"script1: 年化 {m2['annual_return']:.1%} 回撤 {m2['max_drawdown']:.1%} 夏普 {m2['sharpe']:.2f} "
          f"耗时 {r2['elapsed_s']}s")
