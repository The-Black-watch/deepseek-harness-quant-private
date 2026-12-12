# -*- coding: utf-8 -*-
"""data/data_contract_guard.py — 数据契约守护（幂等 · 自愈 · 可审计）

背景（2026-12-12 全流程实跑体检发现的两类运行时数据断链）：
  1) 指数代码格式漂移：消费端（traffic_light / pitch_v2 / pitch / check_consistency
     等 20+ 处）按项目历史契约查询 `SH.000300`（前缀格式，build_index_bars.py 同款），
     但迁移数据包落地时指数被写成了 `000300.SH`（Tushare 后缀格式）。
     → 查询全空 → 择时状态冻结在 2018、回测退化为满仓、基准 0 行。静默失效，无报错。
  2) ST 标记整批丢失：最新交易日 is_st 全 0（正常 ~200），选股脚本按
     「最新日 is_st=1 剔除 ST」失效。日更脚本已有治本（#136 daily_basic 回退继承），
     但批量导入/迁移绕过日更时会复发。

本脚本提供幂等的「检查 + 修复」，供：
  - 手动运行：python data/data_contract_guard.py [--fix] [--check]
  - 启动链挂载：publish_entry.sh 每次启动前跑一遍（秒级，幂等）

契约定义（唯一真源，勿与 data/cache.py 的个股格式混淆）：
  - 个股代码：'600519.SH' / '000001.SZ'（后缀，data/cache.py 契约）
  - 沪深300指数：'SH.000300'，adjust='none'（择时/基准消费端契约，build_index_bars.py 同款）
  - ST 覆盖率：最新交易日 is_st=1 数量 ≥ 50（正常 ~200；<50 视为丢列，用前一日前向回填）

用法：
  python data/data_contract_guard.py            # 只读诊断（等价 --check）
  python data/data_contract_guard.py --fix      # 检查 + 自动修复
  python data/data_contract_guard.py --json     # 只读，输出机器可读 JSON 到 stdout
"""
import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

# 复用 data.cache 的缓存目录解析（环境变量 > params.yaml > data/cache），保证与主链同源
try:
    from data.cache import CACHE_DIR, DEFAULT_DB
except Exception:
    DEFAULT_DB = BASE / "data" / "cache" / "bars.db"
    CACHE_DIR = DEFAULT_DB.parent

# 契约常量
INDEX_CONTRACT = "SH.000300"          # 消费端契约（前缀）
INDEX_MIGRATED = "000300.SH"          # 迁移漂移格式（后缀）
ST_MIN_COUNT = 50                     # 最新交易日 is_st=1 下限（正常 ~200）


def _connect(db=None, readonly=True):
    db = Path(db or DEFAULT_DB)
    if not db.exists():
        return None, None
    if readonly:
        con = sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True, timeout=15)
    else:
        con = sqlite3.connect(str(db), timeout=60)
    return con, db


def check_index_code(con) -> dict:
    """检查指数代码格式契约。返回 {ok, detail, migrated, contract}"""
    migrated = con.execute(
        "SELECT COUNT(*), MAX(date) FROM daily_bar WHERE code=? AND adjust='none'",
        (INDEX_MIGRATED,)).fetchone()
    contract = con.execute(
        "SELECT COUNT(*), MAX(date) FROM daily_bar WHERE code=? AND adjust='none'",
        (INDEX_CONTRACT,)).fetchone()
    ok = (migrated[0] == 0) and (contract[0] > 0)
    return {
        "ok": ok,
        "detail": f"契约={INDEX_CONTRACT}:{contract[0]}行({contract[1]}) | 漂移={INDEX_MIGRATED}:{migrated[0]}行({migrated[1]})",
        "migrated_count": migrated[0],
        "contract_count": contract[0],
    }


def fix_index_code(con) -> dict:
    """把漂移格式 000300.SH/adjust=none 改写回契约 SH.000300。幂等。"""
    n = con.execute(
        "SELECT COUNT(*) FROM daily_bar WHERE code=? AND adjust='none'",
        (INDEX_MIGRATED,)).fetchone()[0]
    if n == 0:
        return {"changed": 0, "note": "无漂移，跳过"}
    # 若契约格式已存在且与漂移同日期重叠，先删漂移（避免主键冲突）
    con.execute(
        "DELETE FROM daily_bar WHERE code=? AND adjust='none' AND date IN "
        "(SELECT date FROM daily_bar WHERE code=? AND adjust='none')",
        (INDEX_MIGRATED, INDEX_CONTRACT))
    con.execute(
        "UPDATE daily_bar SET code=? WHERE code=? AND adjust='none'",
        (INDEX_CONTRACT, INDEX_MIGRATED))
    con.commit()
    return {"changed": n, "note": f"已把 {n} 行 {INDEX_MIGRATED} 改写为 {INDEX_CONTRACT}"}


def _latest_qfq_date(con):
    r = con.execute("SELECT MAX(date) FROM daily_bar WHERE adjust='qfq'").fetchone()[0]
    return r


def check_st_coverage(con) -> dict:
    """检查最新交易日 ST 覆盖率。返回 {ok, detail, latest, st_count, prev_st_count}"""
    latest = _latest_qfq_date(con)
    if not latest:
        return {"ok": True, "detail": "bars.db 无 qfq 数据", "latest": None,
                "st_count": 0, "prev_st_count": 0}
    st_count = con.execute(
        "SELECT COUNT(*) FROM daily_bar WHERE date=? AND adjust='qfq' AND is_st=1",
        (latest,)).fetchone()[0]
    # 前一日（用于回填来源）
    prev = con.execute(
        "SELECT MAX(date) FROM daily_bar WHERE adjust='qfq' AND date<?",
        (latest,)).fetchone()[0]
    prev_st = con.execute(
        "SELECT COUNT(*) FROM daily_bar WHERE date=? AND adjust='qfq' AND is_st=1",
        (prev,)).fetchone()[0] if prev else 0
    ok = st_count >= ST_MIN_COUNT
    return {"ok": ok, "detail": f"最新日 {latest} is_st=1 {st_count} 只（前一日 {prev} {prev_st} 只；下限 {ST_MIN_COUNT}）",
            "latest": latest, "st_count": st_count, "prev_st_count": prev_st}


def fix_st_coverage(con) -> dict:
    """最新交易日 ST 全丢（<下限且前一日有 ST）时，用前一日状态前向回填。幂等。"""
    c = check_st_coverage(con)
    if c["ok"]:
        return {"changed": 0, "note": "ST 覆盖正常，跳过", **c}
    if c["prev_st_count"] < ST_MIN_COUNT:
        return {"changed": 0, "note": "前一日也无 ST（可能本身无 ST 或更早丢列），不盲目回填", **c}
    latest = c["latest"]
    prev = con.execute(
        "SELECT MAX(date) FROM daily_bar WHERE adjust='qfq' AND date<?",
        (latest,)).fetchone()[0]
    # 仅对「前一日为 ST」的 code 在 latest 日回填 is_st=1
    con.execute(
        """UPDATE daily_bar SET is_st=1
           WHERE date=? AND adjust='qfq' AND code IN (
               SELECT code FROM daily_bar WHERE date=? AND adjust='qfq' AND is_st=1)""",
        (latest, prev))
    con.commit()
    n = con.execute(
        "SELECT COUNT(*) FROM daily_bar WHERE date=? AND adjust='qfq' AND is_st=1",
        (latest,)).fetchone()[0]
    return {"changed": n, "note": f"用前一日({prev}) ST 状态回填 {latest}，恢复 {n} 只", **c}


def run(check_only=True) -> dict:
    con, db = _connect(readonly=check_only)
    report = {
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "db": str(db) if db else str(DEFAULT_DB),
        "mode": "check" if check_only else "fix",
        "db_exists": db is not None and db.exists(),
        "index": {}, "st": {},
    }
    if not report["db_exists"]:
        report["summary"] = "bars.db 不存在，跳过"
        report["all_ok"] = False
        return report

    report["index"] = check_index_code(con)
    report["st"] = check_st_coverage(con)

    if not check_only:
        fi = fix_index_code(con) if not report["index"]["ok"] else {"changed": 0, "note": "指数契约正常"}
        fs = fix_st_coverage(con) if not report["st"]["ok"] else {"changed": 0, "note": "ST 覆盖正常"}
        report["fixes"] = {"index": fi, "st": fs}
        # 修复后复查
        report["index_after"] = check_index_code(con)
        report["st_after"] = check_st_coverage(con)
        report["all_ok"] = report["index_after"]["ok"] and report["st_after"]["ok"]
    else:
        report["all_ok"] = report["index"]["ok"] and report["st"]["ok"]

    con.close()
    return report


def _print_report(r: dict):
    print(f"[数据契约守护] {r['ts']} mode={r['mode']} db={r['db']}")
    if not r["db_exists"]:
        print("  ⚠️ bars.db 不存在，跳过")
        return
    ix = r["index"]
    st = r["st"]
    print(f"  {'✅' if ix['ok'] else '🔴'} 指数代码契约: {ix['detail']}")
    print(f"  {'✅' if st['ok'] else '🔴'} ST 覆盖率: {st['detail']}")
    if r.get("fixes"):
        for k, v in r["fixes"].items():
            print(f"  🔧 修复[{k}]: {v.get('note')} (changed={v.get('changed')})")
    print(f"  => {'全部通过' if r['all_ok'] else '存在异常'}")


def main():
    ap = argparse.ArgumentParser(description="数据契约守护（指数代码格式 + ST 覆盖率）")
    ap.add_argument("--fix", action="store_true", help="执行修复（默认只读诊断）")
    ap.add_argument("--check", action="store_true", help="只读诊断（默认）")
    ap.add_argument("--json", action="store_true", help="只读，输出 JSON 到 stdout")
    args = ap.parse_args()

    if args.json:
        print(json.dumps(run(check_only=True), ensure_ascii=False, indent=1))
        return
    r = run(check_only=not args.fix)
    _print_report(r)
    sys.exit(0 if r["all_ok"] else 1)


if __name__ == "__main__":
    main()
