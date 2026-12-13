# -*- coding: utf-8 -*-
"""data/build_delisted_list.py — 生成 data/cache/delisted_list.csv（退市/终止上市清单）

背景（2026-12-13 二轮复核，幸存者偏差根因）：backfill_delisted.py 依赖 delisted_list.csv，
     但该文件在 git 全历史里是 0 行空文件 → 补数脚本从未真正跑过 → 退市股永不入样，
     所有胜率/ICIR/年化收益系统性高估（等权组合年化约高估 0.5~1pp）。

方案：baostock query_stock_basic() 返回全市场含退市股（outDate 非空 / status=0），
     过滤 type=1 股票 + outDate 非空 → 写 csv，列名对齐 backfill_delisted.load_targets：
       code / 证券简称 / 公司简称 / 上市日期 / 终止上市日期 / 暂停上市日期 / status

用法：python data/build_delisted_list.py
"""
import csv
import os
from pathlib import Path

for k in ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"]:
    os.environ.pop(k, None)

BASE = Path(__file__).resolve().parent.parent
OUT = BASE / "data" / "cache" / "delisted_list.csv"


def main():
    import baostock as bs
    lg = bs.login()
    if lg.error_code != "0":
        raise RuntimeError(f"baostock login failed: {lg.error_msg}")
    rows = []
    rs = bs.query_stock_basic()
    while rs.next():
        r = rs.get_row_data()
        code, name, ipo, out, typ, status = r[0], r[1], r[2], r[3], r[4], r[5]
        if typ != "1":          # 只要股票（type=1，排除指数/基金）
            continue
        if not out:             # 只要已终止上市的（outDate 非空）
            continue
        code6 = code.split(".")[-1]
        if not (code6.isdigit() and len(code6) == 6):
            continue
        if code6.startswith("900") or code6.startswith("200"):
            continue           # 排除 B 股（沪 900xxx / 深 200xxx），避免污染 A 股回测池
        rows.append({
            "code": code6,
            "证券简称": name,
            "公司简称": name,
            "上市日期": ipo or "",
            "终止上市日期": out,
            "暂停上市日期": "",
            "status": status,
        })
    bs.logout()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    fields = ["code", "证券简称", "公司简称", "上市日期", "终止上市日期", "暂停上市日期", "status"]
    with open(OUT, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for row in sorted(rows, key=lambda x: x["终止上市日期"]):
            w.writerow(row)
    n19 = sum(1 for x in rows if x["终止上市日期"] >= "2019-01-01")
    print(f"已生成 {OUT}")
    print(f"  退市/终止上市股总数: {len(rows)}")
    print(f"  其中 2019-01-01 后终止上市（backfill 将处理）: {n19}")


if __name__ == "__main__":
    main()
