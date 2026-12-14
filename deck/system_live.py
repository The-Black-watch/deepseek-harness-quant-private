# -*- coding: utf-8 -*-
"""deck/system_live.py — 实时系统状态聚合（2026-08-10 用户需求 1）

供 /api/system_live 返回实时 JSON（dashboard_live.html 每 5 秒轮询）：
  1. databases: 各数据库心跳（可连接 + 最近交易日）
  2. dev_auto: 最近一次运行日志尾部（正在干什么）
  3. scheduled: 计划任务下次运行时间
  4. api_health: 各 API 端点存活
  5. deck: 自身状态
"""
import json
try:
    from data.db import ro_connect
except ModuleNotFoundError:      # 以脚本方式直接运行（python data/xxx.py / scripts/xxx.py）时补包根
    import os as _os, sys as _sys
    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from data.db import ro_connect
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent

DBS = {
    "bars": r"data/cache/bars.db",
    "finance": r"data/cache/finance.db",
    "finance_quality": r"data/cache/finance_quality.db",
    "minute": r"data/cache/minute.db",
    "hist_mv": r"data/cache/hist_mv.db",
}

SCHEDULED_TASKS = [
    ("LWQuant-DevDriver", "每 4h 巡检"),
    ("LWQuant-AfterCloseScan", "17:35 盘后机会扫描"),
    ("LWQuant-FactorDaily", "19:15 因子池"),
    ("LWQuant-DailyPipeline", "18:30 每日全链"),
    ("LWQuant-DeckGuard", "每 30min 守护"),
]


_db_cache = {"ts": 0, "data": None}


def _probe_one(name, path):
    """单个库探测：只读+immutable 连接（不等待写锁，立即返回）"""
    import sqlite3
    t0 = time.time()
    try:
        # ★2026-08-10：mode=ro&immutable=1 → 只读快照连接，不等写锁（库被占用也能即时探测）
        con = ro_connect(path, timeout=0.5)   # ★写入冲突容错（原 immutable=1 会读到半成品镜像）
        tabs = con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        tname = tabs[0][0] if tabs else "?"
        # ★2026-12-13 评审 P0：原用 MAX(rowid) 冒充"行数"——rowid 因删除/重写产生空洞，
        #   大盘库 MAX(rowid)=27,657,158 而真实 COUNT(*)=15,441,356，差 11 倍误导"数据规模"。
        #   改为 COUNT(*)（对首张表可能是全表扫描，大库约 0.5–1s，30s 缓存可吸收）。
        try:
            n = con.execute(f"SELECT COUNT(*) FROM {tname}").fetchone()[0]
        except Exception:
            n = None
        con.close()
        return {name: {"online": True, "rows": n, "tables": len(tabs),
                       "ms": round((time.time() - t0) * 1000)}}
    except Exception as e:
        return {name: {"online": False, "error": str(e)[:50],
                       "ms": round((time.time() - t0) * 1000)}}


def _db_health() -> dict:
    """数据库心跳（★2026-08-10：5 库并行探测 + 0.8s 超时 + 30s 缓存，API 毫秒级响应；
    库被占锁时标记"占用中"而非阻塞等待）"""
    from concurrent.futures import ThreadPoolExecutor
    now = time.time()
    if _db_cache["data"] is not None and now - _db_cache["ts"] < 30:
        return _db_cache["data"]
    out = {}
    with ThreadPoolExecutor(max_workers=5) as ex:
        futures = {ex.submit(_probe_one, name, path): name
                   for name, path in DBS.items()}
        for fut in futures:
            try:
                out.update(fut.result(timeout=1.5))
            except Exception as e:
                out[futures[fut]] = {"online": False, "error": "探测超时",
                                     "ms": 1500}
    _db_cache["ts"] = now
    _db_cache["data"] = out
    return out


def _dev_auto_tail(n=8) -> list:
    """dev_auto 最近运行日志尾部（显示系统在干什么）"""
    for p in (BASE / "logs" / "dev_auto.log", BASE / "logs" / "dev_auto_console.log"):
        if p.exists():
            try:
                lines = p.read_text(encoding="utf-8", errors="replace").strip().splitlines()
                return lines[-n:]
            except Exception:
                pass
    return []


_sched_cache = {"ts": 0, "data": None}


def _scheduled() -> dict:
    """计划任务下次运行时间（5 分钟缓存，schtasks 慢会阻塞 API）"""
    now = time.time()
    if _sched_cache["data"] is not None and now - _sched_cache["ts"] < 300:
        return _sched_cache["data"]
    out = {}
    for name, desc in SCHEDULED_TASKS:
        try:
            r = subprocess.run(["schtasks", "/Query", "/TN", name, "/FO", "LIST", "/V"],
                               capture_output=True, text=True, errors="replace",
                               encoding="gbk", timeout=8)
            m = re.search(r"下次运行时间:\s*(.+)", r.stdout)
            out[name] = {"desc": desc, "next": m.group(1).strip() if m else "—"}
        except Exception as e:
            out[name] = {"desc": desc, "next": f"ERR {str(e)[:30]}"}
    _sched_cache["ts"] = now
    _sched_cache["data"] = out
    return out


def _api_health() -> dict:
    """对 Deck 自身各 API 端点做存活探测（本进程直接读文件更快）
    ★#351 每数据源自定义滞后阈值 stale_h（低频源如 beneish/sim_tracks 用大阈值，
    高频源用 24-48h）——前端按 stale_h 判断"滞后"，不再一刀切 24h 误报低频源"""
    import glob
    checks = {
        # ★修复：pitch_v2 产出是**固定名** logs/pitch_v2.json（不是带时间戳），
        #   原 glob "pitch_v2_*.json" 永远匹配不到 → 面板长期误报"pitch_v2 滞后"
        "pitch_v2": ("logs/pitch_v2*.json", 48),
        "opp_pool": ("logs/opp_pool_*.json", 48),
        "beneish": ("logs/beneish_report*.json", 24 * 7),      # 月度报告，7 天内都新鲜
        "sim_tracks": ("logs/sim_tracks*.json", 24 * 7),        # 样本跟踪低频
        "pitch_track": ("logs/pitch_track_pool_*.json", 48),
        "regime": ("output/dynamic_regime.json", 72),
        "traffic_light": ("output/traffic_light.json", 72),   # ★2026-08-14 择时红绿灯
        "signal": ("output/daily_signal_*.json", 48),          # ★#351 时间戳文件（无戳旧版残留勿用）
        "audit": ("report/data_audit_report_*.json", 72),       # ★F2：时间戳文件名 glob
        "factor_pool": ("report/factor_pool_report.json", 72),
        "pool_layers": ("output/pool_layers_*.json", 48),       # ★#351 时间戳文件
    }
    # ★2026-12-10：区分「该跑没跑（滞后）」和「跑不了（缺数据源）」——原来一律显示"滞后"，
    #   用户无法判断是自己没更新还是环境缺数据（实测：缺 Tushare 财报时 4 项永久显示滞后）
    needs = {
        "beneish": "Tushare 历史财报包（income/balancesheet/cashflow parquet）",
        "sim_tracks": "finance.db:finance_report（Tushare 财报）",
        "pool_layers": "finance.db:finance_report（Tushare 财报）",
        "factor_pool": "report/factor_pool_backtest.py（回测归档产出）",
        "signal": "logs/pitch_v2*.json + logs/tech_pitch_*.json（先跑 scan/pitch）",
    }
    out = {}
    for name, (pat, stale_h) in checks.items():
        full = str(BASE / pat)
        if "*" in pat:
            files = sorted(glob.glob(full))
            ok = bool(files)
            age = time.time() - Path(files[-1]).stat().st_mtime if ok else None
        else:
            p = Path(full)
            ok = p.exists()
            age = time.time() - p.stat().st_mtime if ok else None
        item = {"online": ok,
                "age_h": round(age / 3600, 1) if age is not None else None,
                "stale_h": stale_h,
                "stale": (not ok) or (age is not None and age > stale_h * 3600)}
        if needs.get(name):
            item["needs"] = needs[name]
            # 未生成 + 依赖已知 → 标记 missing（前端显示"未生成·缺X"，不说"滞后"）
            if not ok:
                item["state"] = "missing"
        out[name] = item
    return out


def _deck_pid() -> int:
    try:
        r = subprocess.run(["netstat", "-ano"], capture_output=True, text=True, errors="replace", timeout=15)
        for line in r.stdout.splitlines():
            if ":8787" in line and "LISTENING" in line:
                return int(line.split()[-1])
    except Exception:
        pass
    return 0


def _activity_feed(minutes: int = 60) -> list:
    """★2026-08-10 实时活动流：logs/ 目录最近 N 分钟修改的产出文件（显示系统在干活）"""
    import glob
    now = time.time()
    items = []
    for pat in ("logs/*.json", "logs/*.md", "logs/*.csv", "output/*.json", "report/*.json"):
        for p_str in glob.glob(str(BASE / pat)):
            try:
                p = Path(p_str)
                mt = p.stat().st_mtime
                age = now - mt
                if age <= minutes * 60:
                    items.append({
                        "file": p.name, "age_min": round(age / 60, 1),
                        "ts": time.strftime("%H:%M:%S", time.localtime(mt)),
                    })
            except Exception:
                pass
    items.sort(key=lambda x: x["age_min"])
    return items[:15]


def _next_schedule() -> list:
    """距下次各计划任务倒计时（分钟）
    ★2026-08-14 修复：schtasks 输出"下次运行时间"为本地化格式，容错解析。
    ★2026-12-14 全站走查 #01：Linux 沙箱无 schtasks（返回 [] → 门户显示「暂无计划任务」，
    与页面声明「每日 18:30 更新」自相矛盾）。改为：Windows 走 schtasks；Linux 检测
    scheduler_daemon（data/scheduler_daemon.py 常驻，交易日 17:30 触发 daily_pipeline），
    在线则返回下次触发时间倒计时，离线则明确标注「调度器未运行」——不再沉默返回空。"""
    out = []
    try:
        import re as _re
        from datetime import datetime as _dt
        import shutil as _shutil
        if _shutil.which("schtasks"):
            for name, desc in SCHEDULED_TASKS:
                try:
                    r = subprocess.run(["schtasks", "/Query", "/TN", name, "/FO", "LIST", "/V"],
                                       capture_output=True, text=True, errors="replace",
                                       encoding="gbk", timeout=8)
                    m = _re.search(r"下次运行时间:\s*(.+)", r.stdout)
                    if not m:
                        continue
                    nxt = m.group(1).strip()
                    parts = _re.findall(r"\d+", nxt)
                    if len(parts) >= 5:
                        y, mo, d, h, mi = (int(parts[0]), int(parts[1]), int(parts[2]),
                                           int(parts[3]), int(parts[4]))
                        s = int(parts[5]) if len(parts) >= 6 else 0
                        try:
                            nxt_dt = _dt(y, mo, d, h, mi, s)
                            mins = round((nxt_dt - _dt.now()).total_seconds() / 60, 0)
                            out.append({"name": name, "desc": desc, "next": nxt,
                                        "mins_left": int(mins)})
                        except Exception:
                            out.append({"name": name, "desc": desc, "next": nxt,
                                        "mins_left": None})
                except Exception:
                    continue
            return out
        # ---- Linux 分支：scheduler_daemon 常驻调度器 ----
        alive = False
        try:
            r = subprocess.run(["pgrep", "-f", "scheduler_daemon.py --daemon"],
                               capture_output=True, timeout=5)
            alive = r.returncode == 0
        except Exception:
            pass
        # 上次触发日期（幂等状态文件）
        _last = ""
        try:
            _sf = BASE / "data" / "logs" / "scheduler_state.json"
            if _sf.exists():
                _last = (json.loads(_sf.read_text(encoding="utf-8")) or {}).get("last_run_date", "")
        except Exception:
            pass
        # 下次触发：今天 17:30（已过则明天的 17:30；周末顺延到周一，调度器自身也会按 weekday 判定）
        _now = _dt.now()
        _nxt = _now.replace(hour=17, minute=30, second=0, microsecond=0)
        if _now >= _nxt or _now.weekday() >= 5:
            _nxt += _dt.timedelta(days=1)
            while _nxt.weekday() >= 5:
                _nxt += _dt.timedelta(days=1)
        _mins = int(round((_nxt - _now).total_seconds() / 60))
        out.append({
            "name": "daily_pipeline",
            "desc": ("每日 17:30 收盘后自动更新（scheduler_daemon 常驻运行中）"
                     if alive else
                     "⚠ 调度器未运行——收盘后数据不会自动更新，需拉起 data/scheduler_daemon.py --daemon"),
            "next": _nxt.strftime("%Y-%m-%d %H:%M"),
            "mins_left": _mins,
            "alive": alive,
            "last_run_date": _last,
        })
    except Exception:
        pass
    return out


_cache = {"ts": 0.0, "data": None}


def collect() -> dict:
    """系统实时状态聚合（★2026-08-10 性能：10s 短缓存——页面 5s 轮询降频，避免每次 1.6s 全量探测）"""
    import time as _t
    now = _t.time()
    if _cache["data"] is not None and now - _cache["ts"] < 10:
        _cache["data"]["ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
        return _cache["data"]
    out = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "databases": _db_health(),
        "dev_auto_tail": _dev_auto_tail(),
        "scheduled": _scheduled(),
        "api_health": _api_health(),
        "deck_pid": _deck_pid(),
        "activity_feed": _activity_feed(),      # ★实时活动流
        "next_schedule": _next_schedule(),      # ★倒计时
    }
    _cache.update({"ts": now, "data": out})
    return out


if __name__ == "__main__":
    print(json.dumps(collect(), ensure_ascii=False, indent=1))
