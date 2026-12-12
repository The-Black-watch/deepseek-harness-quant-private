# -*- coding: utf-8 -*-
"""data/backfill_baostock.py — 主库日线缺口补数（baostock 通道）

用途：Tushare token 不可用环境（token 为占位符）下，用 baostock 补 daily_bar 缺失交易日。
用法：
  python3 data/backfill_baostock.py --date 2026-12-11          # 补指定日（只补缺口，幂等）
  python3 data/backfill_baostock.py --latest                   # 自动探测最新交易日补缺
写入：data/demo/bars.db daily_bar（复用 DailyCache.put_daily 的 upsert 语义与列序）
价格：不复权原始价（与库内 sina_bulk/tushare 原始价一致），adjust 标记沿用 'qfq'（库内现行为原始价+qfq 标签）
"""
import argparse
import multiprocessing as mp
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))
DB = BASE / "data" / "demo" / "bars.db"
N_PROC = 4


def to_bs_code(code):
    n, suf = code.split(".")
    return {"SH": f"sh.{n}", "SZ": f"sz.{n}", "BJ": f"bj.{n}"}.get(suf)


def get_existing_codes(day):
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        return {r[0] for r in con.execute("select distinct code from daily_bar")}
    finally:
        con.close()


def missing_codes(day):
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        have = {r[0] for r in con.execute("select code from daily_bar where date=?", (day,))}
        allc = {r[0] for r in con.execute("select distinct code from daily_bar")}
        return sorted(allc - have)
    finally:
        con.close()


def worker(args):
    codes, day = args
    import baostock as bs
    lg = bs.login()
    if lg.error_code != "0":
        return (codes[0] if codes else "", 0, f"login failed: {lg.error_msg}")
    ok = 0
    err = ""
    rows = []
    try:
        for c in codes:
            bsc = to_bs_code(c)
            if not bsc:
                continue
            rs = bs.query_history_k_data_plus(
                bsc, "date,open,high,low,close,preclose,volume,amount,turn",
                start_date=day, end_date=day, frequency="d", adjustflag="3")
            got = []
            while rs.error_code == "0" and rs.next():
                got.append(rs.get_row_data())
            if not got:
                continue
            d, o, h, l, cl, pc, v, amt, turn = got[0]
            try:
                _cl, _pc = float(cl), float(pc)
                pct = (_cl / _pc - 1) * 100 if _pc else 0.0
            except Exception:
                pct = 0.0
            rows.append((
                c, d,
                float(o or 0), float(h or 0), float(l or 0), _cl,
                _pc, float(v or 0), float(amt or 0),
                float(turn) if turn else None,
                pct, 0, "qfq", "baostock_backfill",
            ))
            ok += 1
    except Exception as e:
        err = str(e)[:120]
    finally:
        bs.logout()
    # ★改为把行数据带回主进程统一写库：多进程并发写同一 SQLite 曾导致锁冲突静默死亡
    return (codes[0] if codes else "", rows, err)


def latest_trade_day():
    """往前找最近一个工作日（周一~周五），今天未收盘/数据未出也能正确落在上一交易日"""
    d = date.today()
    if datetime.now().hour < 16:
        d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.isoformat()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", dest="day")
    ap.add_argument("--latest", action="store_true")
    a = ap.parse_args()
    day = a.day or (latest_trade_day() if a.latest else None)
    if not day:
        print("需要 --date YYYY-MM-DD 或 --latest")
        return 2
    todo = missing_codes(day)
    print(f"[backfill] {day} 缺口 {len(todo)} 只，{N_PROC} 进程并行拉取…")
    if not todo:
        print("无缺口，完成")
        return 0
    chunks = [todo[i::N_PROC] for i in range(N_PROC)]
    t0 = time.time()
    with mp.Pool(N_PROC) as pool:
        results = pool.map(worker, [(ch, day) for ch in chunks])
    all_rows = []
    total = 0
    for _, rows, err in results:
        all_rows.extend(rows)
        total += len(rows)
        if err:
            print(f"  [worker ERR] {err}", flush=True)
    con = sqlite3.connect(DB, timeout=120)
    try:
        con.executemany(
            "INSERT OR REPLACE INTO daily_bar "
            "(code,date,open,high,low,close,preclose,volume,amount,turn,pct_chg,is_st,adjust,source) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", all_rows)
        con.commit()
        print(f"[backfill] 写库完成：{len(all_rows)} 行", flush=True)
    except Exception as e:
        print(f"[backfill] 写库失败：{str(e)[:150]}", flush=True)
        return 1
    finally:
        con.close()
    print(f"[backfill] {day} 完成：写入 {total} 只，耗时 {time.time()-t0:.0f}s", flush=True)
    # 校验
    n = sqlite3.connect(f"file:{DB}?mode=ro", uri=True).execute(
        "select count(*) from daily_bar where date=?", (day,)).fetchone()[0]
    print(f"[backfill] 校验：{day} 当日行数 {n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
