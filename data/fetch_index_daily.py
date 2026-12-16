# -*- coding: utf-8 -*-
"""data/fetch_index_daily.py — 基准指数日线增量更新（Regime 择时数据源）

Regime 择时基于沪深300 日线（bars.db SH.000300）。本脚本每日收盘后增量拉取
最近 N 个交易日数据入库，确保择时信号使用到最新收盘价。

用法：
  python data/fetch_index_daily.py              # 增量拉取（默认最近 15 个交易日）
  python data/fetch_index_daily.py --days 60    # 拉取 60 天（补缺口）
"""
import argparse
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

for k in ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"]:
    os.environ.pop(k, None)

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from data.cache import DailyCache
from data.fetcher_baostock import fetch_daily

INDEX_CODES = ["sh.000300"]          # 沪深300（Regime 基准）
CODE_ALIAS = {"sh.000300": "SH.000300"}


def _sina_index_daily(code: str, datalen: int = 25):
    """新浪指数日 K 兜底（★2026-12-16 baostock 黑名单 10001011 实锤后新增）。
    返回与 fetch_daily 对齐的 DataFrame（date/open/high/low/close/volume），adjust=none。"""
    import json as _json
    import urllib.request
    sym = code.replace("sh.", "sh").replace("sz.", "sz")
    url = (f"https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           f"CN_MarketData.getKLineData?symbol={sym}&scale=240&ma=no&datalen={datalen}")
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; DSHQuant/1.0)",
        "Referer": "https://finance.sina.com.cn",
    })
    raw = urllib.request.urlopen(req, timeout=25).read().decode("utf-8", "replace")
    arr = _json.loads(raw)
    import pandas as pd
    df = pd.DataFrame([{
        "date": r["day"], "open": float(r["open"]), "high": float(r["high"]),
        "low": float(r["low"]), "close": float(r["close"]), "volume": float(r.get("volume") or 0),
    } for r in arr if r.get("day")])
    return df if not df.empty else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=15, help="增量拉取最近 N 个交易日")
    args = ap.parse_args()

    cache = DailyCache()
    end = datetime.now().strftime("%Y-%m-%d")
    start = (datetime.now() - timedelta(days=int(args.days * 1.6) + 5)).strftime("%Y-%m-%d")

    for code in INDEX_CODES:
        df = None
        try:
            df = fetch_daily(code, start_date=start, end_date=end, adjust="none")
            _src = "baostock"
        except Exception as e:
            print(f"{code}: baostock 失败（{str(e)[:70]}）→ 新浪指数日 K 兜底")
        if df is None or df.empty:
            try:
                df = _sina_index_daily(code)
                _src = "sina_index"
            except Exception as e:
                print(f"{code}: 新浪兜底也失败（{str(e)[:70]}）")
        if df is None or df.empty:
            print(f"{code}: 无数据（{start}~{end}）")
            continue
        n = cache.put_daily(CODE_ALIAS[code], df, adjust="none", source=_src)
        rng = cache.get_meta(CODE_ALIAS[code], "none")
        print(f"{code}: 写入 {n} 行 → {rng.get('start_date')} ~ {rng.get('end_date')} 累计 {rng.get('rows')} 行")
    return 0


if __name__ == "__main__":
    sys.exit(main())
