#!/bin/bash
# DSHQuant 一键启动（幂等：已在监听的端口跳过）
# 2026-12-10 第三轮手机端修复版：新增 8790 session.history WAF 绕过转发层
set -u
ROOT=/tmp/dsh
APP=$ROOT/extracted/DSHQuant

# 1) 决策台 8788
if ! ss -tln | grep -q ':8788 '; then
  cd $APP && nohup python3 serve_inner.py 8788 > $ROOT/deck.log 2>&1 &
  echo "[start] deck 8788"
fi

# 2) HARNESS web 3080
if ! ss -tln | grep -q ':3080 '; then
  cd $APP/harness && nohup node --expose-internals node_modules/@deepseek-ai/dsh/lib/bin.js web --host 127.0.0.1 --port 3080 > $ROOT/harness.log 2>&1 &
  echo "[start] harness 3080"
fi

# 3) session.history WAF 绕过转发层 8790
if ! ss -tln | grep -q ':8790 '; then
  nohup python3 $ROOT/hist_fwd.py > $ROOT/hist_fwd.log 2>&1 &
  echo "[start] hist_fwd 8790"
fi

# 4) nginx 8787（对外统一入口）
if ! ss -tln | grep -q ':8787 '; then
  nginx -c $ROOT/nginx_runtime.conf -p $ROOT/
  echo "[start] nginx 8787"
fi

# 5) Linux 自动调度器（替代 Windows 计划任务：交易日 17:30 后自动触发每日数据管道）
if ! pgrep -f "scheduler_daemon.py --daemon" >/dev/null 2>&1; then
  cd $APP && nohup python3 data/scheduler_daemon.py --daemon > $ROOT/scheduler.log 2>&1 &
  echo "[start] scheduler_daemon"
else
  echo "[skip] scheduler_daemon 已在运行"
fi

sleep 2
echo "---- 端口状态 ----"
ss -tln | grep -E ':8787|:8788|:3080|:8790' || echo "(部分端口未就绪)"
