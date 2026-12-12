#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""缺口数据并行补齐：财务摘要 / 分红送转 / 龙虎榜 / 北向资金 / 指数日线
★多进程（非多线程）——akshare 新浪源底层 JS 引擎线程不安全，多线程必 segfault
★写独立新库 finance.db / misc.db，不与 bars.db 主库抢锁，可与日线下载并行
★断点续传：目标库内 fin/done 表记录已完成的代码，重启自动跳过
用法:
  python3 fetch_fund.py finance --workers 3   # 财务摘要 5224 只
  python3 fetch_fund.py misc                  # 指数+北向+龙虎榜+分红
"""
import os, sys, time, json, sqlite3
from pathlib import Path
# 清代理（直连更稳）
for _k in ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"]:
    os.environ.pop(_k, None)
os.environ.setdefault("NO_PROXY", "*")

# ★2026-12-12 体检修复：原硬编码旧环境绝对路径 /tmp/dsh/extracted/DSHQuant，
#   迁移后不存在导致脚本失效。改为基于脚本所在目录（仓库根）相对定位。
BASE = Path(__file__).resolve().parent
BARS_DB = str(BASE / "data" / "demo" / "bars.db")
FIN_DB = str(BASE / "data" / "demo" / "finance.db")
MISC_DB = str(BASE / "data" / "demo" / "misc.db")
OUT_DIR = str(BASE / "output")

def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)

def load_universe():
    con = sqlite3.connect(BARS_DB, timeout=60)
    codes = [r[0] for r in con.execute("SELECT DISTINCT code FROM daily_bar")]
    con.close()
    # '600000.SH' → '600000'（akshare 用 6 位码）；BJ 股票单独标注
    out = []
    for c in codes:
        num, suf = c.split(".")
        out.append((num, suf))
    return out

# ───────────────────────── 财务摘要 ─────────────────────────
def fin_worker(worker_id, items):
    import akshare as ak
    con = sqlite3.connect(FIN_DB, timeout=120)
    con.execute("""CREATE TABLE IF NOT EXISTS fin(
        code TEXT PRIMARY KEY, updated_at TEXT, data TEXT)""")
    con.execute("""CREATE TABLE IF NOT EXISTS fin_fail(
        code TEXT PRIMARY KEY, err TEXT, ts TEXT)""")
    con.commit()
    n_ok = n_fail = 0
    t0 = time.time()
    for num, suf in items:
        code = f"{num}.{suf}"
        if con.execute("SELECT 1 FROM fin WHERE code=?", (code,)).fetchone():
            continue  # 断点续传
        try:
            df = ak.stock_financial_abstract(symbol=num)
            # 压缩存储：{选项: {指标: {期: 值}}}，期 >= 2010（16 年 64 期，控制体积）
            data = {}
            cols = [c for c in df.columns if c not in ("选项", "指标") and c >= "20100101"]
            for opt, ind, *vals in df[["选项", "指标"] + cols].itertuples(index=False, name=None):
                g = data.setdefault(str(opt), {})
                d = g.setdefault(str(ind), {})
                for p, v in zip(cols, vals):
                    if v not in (None, "", "--", "-"):
                        d[p] = v
            js = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            con.execute("INSERT OR REPLACE INTO fin VALUES(?,?,?)",
                        (code, time.strftime("%Y-%m-%d %H:%M"), js))
            con.execute("DELETE FROM fin_fail WHERE code=?", (code,))
            con.commit()
            n_ok += 1
        except Exception as e:
            con.execute("INSERT OR REPLACE INTO fin_fail VALUES(?,?,?)",
                        (code, repr(e)[:200], time.strftime("%H:%M:%S")))
            con.commit()
            n_fail += 1
        done = n_ok + n_fail
        if done % 150 == 0:
            speed = done / max(time.time() - t0, 1)
            log(f"[w{worker_id}] {done}/{len(items)} 成功{n_ok} 失败{n_fail} {speed:.1f}只/s 剩余{(len(items)-done)/max(speed,0.1)/60:.0f}min")
    log(f"[w{worker_id}] 完成 成功{n_ok} 失败{n_fail}")
    con.close()

def run_finance(workers):
    from multiprocessing import Process
    uni = load_universe()
    con = sqlite3.connect(FIN_DB, timeout=120)
    con.execute("""CREATE TABLE IF NOT EXISTS fin(
        code TEXT PRIMARY KEY, updated_at TEXT, data TEXT)""")
    con.commit()
    done_set = {r[0] for r in con.execute("SELECT code FROM fin")}
    con.close()
    todo = [(n, s) for n, s in uni if f"{n}.{s}" not in done_set]
    log(f"财务摘要: 全市场 {len(uni)} · 已完成 {len(done_set)} · 待下载 {len(todo)}")
    chunks = [todo[i::workers] for i in range(workers)]
    ps = [Process(target=fin_worker, args=(i, c)) for i, c in enumerate(chunks)]
    t0 = time.time()
    [p.start() for p in ps]
    [p.join() for p in ps]
    # 失败补拉一轮（多为临时限流）
    con = sqlite3.connect(FIN_DB, timeout=120)
    fails = [(r[0][:6], "SH" if r[0].endswith(".SH") else "SZ") for r in con.execute("SELECT code FROM fin_fail")]
    con.close()
    if fails:
        log(f"失败 {len(fails)} 只 → 补拉一轮")
        fin_worker(99, fails)
    log(f"财务摘要全部完成 · 总耗时 {(time.time()-t0)/60:.1f}min")

# ───────────────────────── 杂项：指数/北向/龙虎榜/分红 ─────────────────────────
INDEXES = [("sh000001", "上证指数"), ("sz399001", "深证成指"), ("sz399006", "创业板指"),
           ("sh000300", "沪深300"), ("sh000905", "中证500"), ("sh000852", "中证1000"),
           ("sh000016", "上证50"), ("sh000688", "科创50")]

def run_misc():
    import akshare as ak
    con = sqlite3.connect(MISC_DB, timeout=120)
    con.execute("""CREATE TABLE IF NOT EXISTS index_daily(
        symbol TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL,
        PRIMARY KEY(symbol, date))""")
    con.execute("""CREATE TABLE IF NOT EXISTS northbound(
        channel TEXT, date TEXT, net_buy REAL, buy REAL, sell REAL, cum_net REAL,
        PRIMARY KEY(channel, date))""")
    con.execute("""CREATE TABLE IF NOT EXISTS lhb(
        code TEXT, name TEXT, day TEXT, reason TEXT, close REAL, chg REAL, net_buy REAL,
        PRIMARY KEY(code, day, reason))""")
    con.execute("""CREATE TABLE IF NOT EXISTS fhps(
        code TEXT PRIMARY KEY, data TEXT, updated_at TEXT)""")
    con.execute("""CREATE TABLE IF NOT EXISTS misc_fail(
        task TEXT, key TEXT, err TEXT, PRIMARY KEY(task, key))""")
    con.commit()
    t0 = time.time()

    # 1) 指数日线（全历史）
    for sym, name in INDEXES:
        try:
            df = ak.stock_zh_index_daily(symbol=sym)
            con.executemany("INSERT OR REPLACE INTO index_daily VALUES(?,?,?,?,?,?,?)",
                            [(sym, str(r["date"]), r["open"], r["high"], r["low"], r["close"], r["volume"])
                             for _, r in df.iterrows()])
            con.commit()
            log(f"指数 {name}: {len(df)} 行 ({df['date'].min()}~{df['date'].max()})")
        except Exception as e:
            log(f"指数 {name} EXC: {repr(e)[:100]}")

    # 2) 北向资金（沪股通/深股通全历史）
    for ch in ["沪股通", "深股通"]:
        try:
            df = ak.stock_hsgt_hist_em(symbol=ch)
            con.executemany("INSERT OR REPLACE INTO northbound VALUES(?,?,?,?,?,?)",
                            [(ch, str(r["日期"]), r["当日成交净买额"], r["买入成交额"],
                              r["卖出成交额"], r["历史累计净买额"]) for _, r in df.iterrows()])
            con.commit()
            log(f"北向 {ch}: {len(df)} 行")
        except Exception as e:
            log(f"北向 {ch} EXC: {repr(e)[:100]}")

    # 3) 龙虎榜 2020~2026（按月分片拉）
    import datetime as dt
    cur = dt.date(2020, 1, 1)
    end = dt.date(2026, 12, 10)
    n_lhb = 0
    while cur < end:
        nxt = min(cur + dt.timedelta(days=60), end)
        try:
            df = ak.stock_lhb_detail_em(start_date=cur.strftime("%Y%m%d"), end_date=nxt.strftime("%Y%m%d"))
            rows = []
            for _, r in df.iterrows():
                code = str(r.get("代码", "")).zfill(6)
                rows.append((code, str(r.get("名称", "")), str(r.get("上榜日", "")),
                             str(r.get("解读", "")), r.get("收盘价"), r.get("涨跌幅"),
                             r.get("龙虎榜净买额")))
            con.executemany("INSERT OR REPLACE INTO lhb VALUES(?,?,?,?,?,?,?)", rows)
            con.commit()
            n_lhb += len(rows)
        except Exception as e:
            log(f"龙虎榜 {cur}~{nxt} EXC: {repr(e)[:80]}")
        cur = nxt + dt.timedelta(days=1)
    log(f"龙虎榜累计 {n_lhb} 行 · {time.time()-t0:.0f}s")

    # 4) 分红送转（逐股，独立续传）
    uni = load_universe()
    done = {r[0] for r in con.execute("SELECT code FROM fhps")}
    todo = [n for n, s in uni if f"{n}.{s}" not in done]
    log(f"分红送转: 待下载 {len(todo)} 只")
    n_ok = n_fail = 0
    tf = time.time()
    for num, suf in uni:
        code = f"{num}.{suf}"
        if code in done:
            continue
        try:
            df = ak.stock_fhps_detail_em(symbol=num)
            data = json.loads(df.to_json(orient="records", force_ascii=False)) if len(df) else []
            con.execute("INSERT OR REPLACE INTO fhps VALUES(?,?,?)",
                        (code, json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                         time.strftime("%Y-%m-%d")))
            con.commit()
            n_ok += 1
        except Exception as e:
            con.execute("INSERT OR REPLACE INTO misc_fail VALUES(?,?,?)",
                        ("fhps", code, repr(e)[:150]))
            con.commit()
            n_fail += 1
        d = n_ok + n_fail
        if d % 300 == 0:
            sp = d / max(time.time() - tf, 1)
            log(f"分红 {d}/{len(todo)} 成功{n_ok} 失败{n_fail} {sp:.1f}只/s 剩余{(len(todo)-d)/max(sp,0.1)/60:.0f}min")
    log(f"分红完成 成功{n_ok} 失败{n_fail} · 总耗时 {(time.time()-t0)/60:.1f}min")
    con.close()

if __name__ == "__main__":
    task = sys.argv[1] if len(sys.argv) > 1 else "finance"
    if task == "finance":
        w = int(sys.argv[sys.argv.index("--workers") + 1]) if "--workers" in sys.argv else 3
        run_finance(w)
    elif task == "misc":
        run_misc()
    else:
        print("用法: fetch_fund.py finance|misc")
