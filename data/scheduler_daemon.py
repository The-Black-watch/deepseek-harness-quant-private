# -*- coding: utf-8 -*-
"""Linux 常驻调度器（替代 Windows 计划任务）——交易日收盘后自动触发每日数据管道。

背景：
  dev_auto.py 依赖 Windows 计划任务（每天 22:00 起每 4 小时）触发数据更新，
  但当前运行环境是 Linux 沙箱，无 Windows 计划任务机制 → 收盘后管道无人触发。
  2026-12-11 日线数据全线缺失（bars 停在 12-10）即为该断链的直接后果。

本调度器职责（只做「按交易日触发 daily_pipeline」，不做其他业务）：
  - 交易日判断：周一~周五（weekday<5）；节假日未做精确日历，但 daily_pipeline 幂等 + 有锁，
    误触发无害（周末 daily_pipeline 自己会跳过）。
  - 触发窗口：默认每日 17:30（收盘后）~ 次日 02:00 内，当天只触发一次。
  - 幂等：data/logs/scheduler_state.json 记录 last_run_date，同一天不重复触发。
  - 与 daily_pipeline 的互斥锁（data/logs/daily_pipeline.lock）天然兼容。

用法：
  python data/scheduler_daemon.py --daemon        # 常驻（每 5 分钟醒来检查），挂到 start_all.sh
  python data/scheduler_daemon.py --once          # 只检查一次（该触发就触发），适合 cron 单发
  python data/scheduler_daemon.py --dry-run       # 只看不触发（打印判定过程）
"""
import argparse
import json
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

STATE_FILE = BASE / "data" / "logs" / "scheduler_state.json"
LOG_FILE = BASE / "data" / "logs" / "scheduler.log"
TRIGGER_HOUR = 17      # 收盘后触发时点（17:30）
TRIGGER_MIN = 30
POLL_SECONDS = 300     # 常驻轮询间隔（5 分钟）


def log(msg: str):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _read_state() -> dict:
    try:
        if STATE_FILE.exists():
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


def _write_state(d: dict):
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        log(f"状态写入失败: {e}")


def _is_trade_day(dt: datetime) -> bool:
    """周一~周五视为交易日（节假日误触发无害：daily_pipeline 幂等且有锁）。"""
    return dt.weekday() < 5


def _in_window(dt: datetime) -> bool:
    """触发窗口：当天 TRIGGER_HOUR:TRIGGER_MIN 之后（到下一天 02:00）。"""
    minutes = dt.hour * 60 + dt.minute
    trigger = TRIGGER_HOUR * 60 + TRIGGER_MIN
    return minutes >= trigger or dt.hour < 2


def _should_trigger(now: datetime, dry: bool = False) -> bool:
    if not _is_trade_day(now):
        if dry:
            log(f"[dry] 非交易日（weekday={now.weekday()}）→ 不触发")
        return False
    if not _in_window(now):
        if dry:
            log(f"[dry] 不在触发窗口（当前 {now:%H:%M}，窗口 {TRIGGER_HOUR:02d}:{TRIGGER_MIN:02d} 后）→ 不触发")
        return False
    state = _read_state()
    last = state.get("last_run_date")
    today = now.strftime("%Y-%m-%d")
    if last == today:
        if dry:
            log(f"[dry] 今日已触发过（{today}）→ 不重复触发")
        return False
    if dry:
        log(f"[dry] 交易日且已过窗口、今日未触发 → 会触发 daily_pipeline")
    return True


def trigger(dry: bool = False):
    now = datetime.now()
    if not _should_trigger(now, dry=dry):
        return
    if dry:
        return
    log(f"▶ 触发每日数据管道 daily_pipeline（{now:%Y-%m-%d %H:%M:%S}）")
    try:
        r = subprocess.run(
            [sys.executable, "-X", "utf8", str(BASE / "data" / "daily_pipeline.py")],
            capture_output=True, text=True, timeout=4 * 3600, encoding="utf-8", errors="replace")
        tail = (r.stdout or "").strip().splitlines()[-3:]
        log(f"daily_pipeline exit={r.returncode} | {' | '.join(tail) if tail else '无输出'}")
        # 无论管道成败都记录触发日，避免当日反复重试（失败由 daily_pipeline 日志/告警暴露）
        st = _read_state()
        st["last_run_date"] = now.strftime("%Y-%m-%d")
        st["last_run_ts"] = now.strftime("%Y-%m-%d %H:%M:%S")
        st["last_exit"] = r.returncode
        _write_state(st)
    except subprocess.TimeoutExpired:
        log("✗ daily_pipeline 超时（4h）")
    except Exception as e:
        log(f"✗ daily_pipeline 触发异常: {str(e)[:120]}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--daemon", action="store_true", help="常驻模式（每 5 分钟醒来检查）")
    ap.add_argument("--once", action="store_true", help="只检查一次（该触发就触发）")
    ap.add_argument("--dry-run", action="store_true", help="只看不触发")
    args = ap.parse_args()

    if args.dry_run:
        trigger(dry=True)
        return

    if args.daemon:
        log("== Linux 调度器启动（常驻，每 5 分钟醒来）==")
        while True:
            try:
                trigger()
            except Exception as e:
                log(f"轮询异常: {str(e)[:120]}")
            time.sleep(POLL_SECONDS)
    else:
        trigger()


if __name__ == "__main__":
    main()
