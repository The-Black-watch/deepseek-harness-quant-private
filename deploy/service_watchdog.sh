#!/bin/bash
# 服务守护看门狗（2026-12-13 新增）
# 背景：2026-12-13 19:03 deck(8788) 崩溃后 8 分钟裸奔（nginx 报 Connection refused），
#       直到 19:11 才被手动拉起；8790 也曾两次静默死亡。根因是四服务均为手动 nohup 启动、
#       无任何守护，任一进程死亡即「运维层裸奔」→ 外网页面空白 / 数据接口 500 / sess.hist 502。
# 本脚本：每 20s 幂等探测 5 个进程，缺失自动拉起，日志落 /tmp/dsh/watchdog.log。
# 路径统一取脚本所在项目根（deploy/ 的父目录），适配 /workspace 与发布环境。
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LOG=/tmp/dsh/watchdog.log
mkdir -p /tmp/dsh

# ★2026-12-16 --loop：自循环模式（每 20s 一轮；本环境无系统 cron，看门狗必须常驻自转）
if [ "${1:-}" = "--loop" ]; then
  while true; do
    bash "$0"
    sleep 20
  done
  exit 0
fi

log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }

# ---- 1) 决策台 8788（serve_inner.py，绑回环，nginx 反代）----
if ! ss -tln 2>/dev/null | grep -q ':8788 '; then
  log "8788(deck) 不在线，自动拉起"
  cd "$ROOT" && LWQUANT_CACHE_DIR="$ROOT/data/demo" nohup python3 serve_inner.py 8788 > /tmp/dsh/deck.log 2>&1 &
fi

# ---- 2) HARNESS 3080（dsh web，绑回环）----
if ! ss -tln 2>/dev/null | grep -q ':3080 '; then
  log "3080(harness) 不在线，自动拉起"
  export DSH_HOME="$ROOT/harness/home"
  DOMAIN="${WORKBUDDY_DOMAIN:-127.0.0.1}"
  (cd "$ROOT/harness" && nohup node --expose-internals \
     node_modules/@deepseek-ai/dsh/lib/bin.js web \
     --host 127.0.0.1 --port 3080 \
     --trusted-host 127.0.0.1 --trusted-host "$DOMAIN" \
     > /tmp/dsh/harness.log 2>&1) &
fi

# ---- 3) WAF 绕过层 8790（hist_fwd.py，单线程曾静默死亡）----
if ! ss -tln 2>/dev/null | grep -q ':8790 '; then
  log "8790(hist_fwd) 不在线，自动拉起"
  nohup python3 "$ROOT/deploy/hist_fwd.py" > /tmp/dsh/hist_fwd.log 2>&1 &
fi

# ---- 4) nginx 8787（对外统一入口）----
# 仅当 runtime 配置存在时才拉起（配置由 publish_entry/start_all 生成）
if ! ss -tln 2>/dev/null | grep -q ':8787 '; then
  if [ -f /tmp/dsh/nginx_runtime_8787.conf ]; then
    log "8787(nginx) 不在线，自动拉起"
    nginx -c /tmp/dsh/nginx_runtime_8787.conf -p /tmp/dsh/
  else
    log "8787(nginx) 不在线但无 runtime 配置，跳过（等待 publish_entry）"
  fi
fi

# ---- 5) Linux 自动调度器（交易日 17:30 后触发每日数据管道）----
if ! pgrep -f "scheduler_daemon.py --daemon" >/dev/null 2>&1; then
  log "scheduler_daemon 不在线，自动拉起"
  cd "$ROOT" && nohup python3 data/scheduler_daemon.py --daemon > /tmp/dsh/scheduler.log 2>&1 &
fi
