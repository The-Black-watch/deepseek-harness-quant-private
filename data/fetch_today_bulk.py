# -*- coding: utf-8 -*-
"""data/fetch_today_bulk.py — 当日行情批量补拉（新浪快照，秒级全市场）

为什么需要它：
    `data/incremental_daily.py`（baostock 逐只）与 `fetch_all_2y.py`（新浪逐只）都是
    **一只股票一次请求**，5000+ 只需 30 分钟~3 小时，且易被限流/被写锁打断；
    baostock 在本环境还被拉黑。结果就是"今天的数据没更新"。

    新浪有个**批量行情接口**：一次 HTTP 可取数百只股票的当日 开/高/低/收/量/额
    （`https://hq.sinajs.cn/list=sh600519,sz000001,...`），7 次请求即可覆盖全市场。

口径说明（重要）：
    · 前复权 qfq 的**最新一根**价格 = 原始价（复权是对历史做等比缩放）；
      因此把当日原始开盘/最高/最低/收盘按 adjust='qfq' 写入是正确口径。
    · 新浪快照不含流通股本 → turn（换手率）留空；当日 turn 缺失会让 turn_20d 等
      滚动因子少一天样本，次日再次更新即恢复正常（不伪造）。
    · 成交量为 0 或价格为 0 的（停牌/未开盘）跳过。

用法：
    python data/fetch_today_bulk.py                # 补今日
    python data/fetch_today_bulk.py --date 2026-12-10
    python data/fetch_today_bulk.py --limit 200    # 抽样验证
    python data/fetch_today_bulk.py --dry-run      # 只统计不落库
"""
import argparse
import os
import re
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

# 新浪接口对代理不友好：清代理走直连
for _k in ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"]:
    os.environ.pop(_k, None)

BATCH = 400          # 单请求股票数（新浪实测 800 亦可，400 更稳）
SINA_URL = "https://hq.sinajs.cn/list={codes}"


def sina_symbol(code6: str) -> str:
    """600519 → sh600519；000001 → sz000001；8/4 开头 → bj"""
    c = str(code6).strip().split(".")[0]
    if c[:1] in ("6", "9"):
        return "sh" + c
    if c[:1] in ("4", "8"):
        return "bj" + c
    return "sz" + c


def norm_code(code6: str) -> str:
    c = str(code6).strip().split(".")[0]
    if c[:1] in ("6", "9"):
        return c + ".SH"
    if c[:1] in ("4", "8"):
        return c + ".BJ"
    return c + ".SZ"


def load_codes(limit=None):
    """股票列表：stock_basic（缺则退回 bars.db 现有代码）"""
    codes = []
    try:
        from data.cache import CACHE_DIR
        from data.db import ro_connect
        con = ro_connect(str(Path(CACHE_DIR) / "stock_basic.db"))
        codes = [r[0] for r in con.execute("SELECT code FROM stock_basic").fetchall() if r[0]]
        con.close()
    except Exception as e:
        print(f"  ⚠ stock_basic 读取失败（{str(e)[:60]}），改用 bars.db 代码表")
    if not codes:
        from data.cache import DEFAULT_DB
        from data.db import ro_connect
        con = ro_connect(str(DEFAULT_DB))
        codes = [r[0] for r in con.execute(
            "SELECT DISTINCT code FROM daily_bar WHERE adjust='qfq'").fetchall()]
        con.close()
    out = []
    for c in codes:
        c6 = str(c).split(".")[0]
        if len(c6) == 6 and c6.isdigit():
            out.append(c6)
    out = sorted(set(out))
    return out[:limit] if limit else out


def fetch_batch(codes):
    """返回 [(code6, quote_dict)]"""
    url = SINA_URL.format(codes=",".join(sina_symbol(c) for c in codes))
    req = urllib.request.Request(url, headers={
        "Referer": "https://finance.sina.com.cn",
        "User-Agent": "Mozilla/5.0 (compatible; DSHQuant/1.0)",
    })
    raw = urllib.request.urlopen(req, timeout=25).read().decode("gbk", "replace")
    rows = []
    for line in raw.splitlines():
        m = re.match(r'var hq_str_(?:sh|sz|bj)(\d{6})="(.*)";?', line.strip())
        if not m:
            continue
        code6, body = m.group(1), m.group(2)
        p = body.split(",")
        if len(p) < 32:
            continue                                   # 停牌/退市：返回空串
        try:
            name, open_, preclose, price = p[0], float(p[1]), float(p[2]), float(p[3])
            high, low = float(p[4]), float(p[5])
            volume, amount = float(p[8]), float(p[9])
            qdate = p[30]
        except Exception:
            continue
        if price <= 0 or volume <= 0 or high <= 0:
            continue                                   # 未交易/停牌
        rows.append((code6, {
            "name": name, "open": open_, "preclose": preclose, "close": price,
            "high": high, "low": low, "volume": volume, "amount": amount,
            "date": qdate,
            "pct_chg": (price / preclose - 1.0) * 100 if preclose else None,
        }))
    return rows


def load_is_st():
    """从 stock_basic.name 派生 ST/退市标记（新浪快照不含 ST 信息）。
    ★2026-12-16：put_daily_batch 曾把 is_st 写成 NULL → 读取端 is_st=0 过滤会整日漏行。"""
    m = {}
    try:
        from data.cache import CACHE_DIR
        from data.db import ro_connect
        con = ro_connect(str(Path(CACHE_DIR) / "stock_basic.db"))
        for c, name in con.execute("SELECT code,name FROM stock_basic"):
            _n = str(name or "").upper()
            m[str(c).strip().split(".")[0]] = 1 if ("ST" in _n or "退" in str(name or "")) else 0
        con.close()
    except Exception as e:
        print(f"  ⚠ stock_basic 读取失败（{str(e)[:60]}）→ is_st 回退 0")
    return m


def main():
    ap = argparse.ArgumentParser(description="当日行情批量补拉（新浪快照）")
    ap.add_argument("--date", default="", help="目标日期（默认取快照自带日期）")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--batch", type=int, default=BATCH)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    t0 = time.time()
    codes = load_codes(a.limit or None)
    print(f"[1/3] 股票列表 {len(codes)} 只（新浪批量快照，每批 {a.batch}）")

    quotes, failed_batches = {}, 0
    for i in range(0, len(codes), a.batch):
        chunk = codes[i:i + a.batch]
        for attempt in range(3):
            try:
                for c6, q in fetch_batch(chunk):
                    quotes[c6] = q
                break
            except Exception as e:
                if attempt == 2:
                    failed_batches += 1
                    print(f"  ⚠ 批次 {i//a.batch + 1} 失败: {type(e).__name__}: {str(e)[:70]}")
                else:
                    time.sleep(1.2 * (attempt + 1))
        if (i // a.batch + 1) % 3 == 0:
            print(f"  进度 {min(i + a.batch, len(codes))}/{len(codes)}，已取 {len(quotes)} 只", flush=True)

    if not quotes:
        print("❌ 一只都没取到（网络/限流）——稍后重试")
        return 1

    dates = {}
    for q in quotes.values():
        dates[q["date"]] = dates.get(q["date"], 0) + 1
    snap_date = a.date or max(dates, key=dates.get)
    print(f"[2/3] 快照日期 {snap_date}（{len(quotes)} 只；日期分布 {dict(sorted(dates.items(), key=lambda x: -x[1])[:3])}）")

    import pandas as pd
    _is_st = load_is_st()
    recs = []
    for c6, q in quotes.items():
        if q["date"] != snap_date:
            continue
        recs.append({
            "code": norm_code(c6), "date": snap_date,
            "open": q["open"], "high": q["high"], "low": q["low"], "close": q["close"],
            "preclose": q["preclose"], "volume": q["volume"], "amount": q["amount"],
            "pct_chg": q["pct_chg"], "turn": None, "is_st": _is_st.get(str(c6).strip().split(".")[0], 0),
        })
    df = pd.DataFrame(recs)
    print(f"      有效记录 {len(df)} 行（停牌/无成交已跳过）")

    if a.dry_run:
        print("[dry-run] 未落库")
        return 0

    print(f"[3/3] 写入 bars.db（adjust=qfq / source=sina_bulk）…")
    from data.cache import DailyCache
    cache = DailyCache()
    n = cache.put_daily_batch(df, adjust="qfq", source="sina_bulk")
    print(f"      写入 {n} 行，用时 {time.time() - t0:.1f}s")
    print(f"完成：{snap_date} 全市场 {len(df)} 只已入库")
    return 0


if __name__ == "__main__":
    sys.exit(main())
