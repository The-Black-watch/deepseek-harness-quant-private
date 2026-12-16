#!/bin/bash
# DSHQuant 发布专用统一入口（单端口对外，内部四服务）—— 供 WorkBuddy 发布平台 autostart 调用
# 对外只暴露 $PORT（nginx）；内部：决策台 8788 / HARNESS 3080 / WAF绕过 8790
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PORT="${PORT:-8787}"          # 发布平台注入；本机默认 8787
DOMAIN="${WORKBUDDY_DOMAIN:-127.0.0.1}"

cd "$ROOT" || exit 1

# 0) 运行时目录 + cache 软链（sector_research 硬编码读 data/cache）
mkdir -p /tmp/dsh
if [ ! -e data/cache ] && [ -d data/demo ]; then
  ln -sfn demo data/cache
fi

# 0.5) 数据契约守护（幂等自愈：指数代码格式 SH.000300 + 最新日 ST 覆盖率）
#      背景 2026-12-12：迁移数据包曾把指数写成 000300.SH（消费端查 SH.000300 → 择时断链冻结2018）、
#      最新日 ST 整批丢失（选股 ST 过滤失效）。启动前秒级自检，异常自动回填/改写。
python3 "$ROOT/data/data_contract_guard.py" --fix > /tmp/dsh/contract_guard.log 2>&1 || \
    echo "[publish_entry] 数据契约守护报告异常（详见 /tmp/dsh/contract_guard.log）"

# 1) 决策台 8788（绑回环，由 nginx 反代）
if ! ss -tln 2>/dev/null | grep -q ':8788 '; then
  LWQUANT_CACHE_DIR="$ROOT/data/demo" nohup python3 serve_inner.py 8788 > /tmp/dsh/deck.log 2>&1 &
fi

# 2) HARNESS 3080（绑回环；nginx 已把 Host 伪装成 127.0.0.1，故 trusted-host 用回环即可）
if ! ss -tln 2>/dev/null | grep -q ':3080 '; then
  export DSH_HOME="$ROOT/harness/home"
  (cd "$ROOT/harness" && nohup node --expose-internals \
     node_modules/@deepseek-ai/dsh/lib/bin.js web \
     --host 127.0.0.1 --port 3080 \
     --trusted-host 127.0.0.1 --trusted-host "$DOMAIN" \
     > /tmp/dsh/harness.log 2>&1) &
fi

# 3) WAF 绕过层 8790
if ! ss -tln 2>/dev/null | grep -q ':8790 '; then
  nohup python3 "$ROOT/deploy/hist_fwd.py" > /tmp/dsh/hist_fwd.log 2>&1 &
fi

# 等后端就绪
sleep 3

# 3.5) 收盘调度器 + 服务看门狗（★2026-12-16：原 publish_entry 不拉起这两个后台进程，
#      环境休眠/重启后调度器静默消失、次日 17:30 数据管道不跑 —— 12-16 实锤）
if ! pgrep -f "scheduler_daemon.py --daemon" >/dev/null 2>&1; then
  (cd "$ROOT" && nohup python3 data/scheduler_daemon.py --daemon > /tmp/dsh/scheduler.log 2>&1 &)
  echo "[publish_entry] scheduler_daemon"
fi
if ! pgrep -f "service_watchdog.sh --loop" >/dev/null 2>&1; then
  nohup bash "$ROOT/deploy/service_watchdog.sh" --loop > /dev/null 2>&1 &
  echo "[publish_entry] service_watchdog --loop"
fi

# 4) nginx 前台运行（生成 runtime 配置：把写死的 8787 换成实际 $PORT）
#    pid/error_log/access_log 用 ${PORT} 后缀隔离，避免与本机手动 nginx 抢同一文件
sed -e "s/8787/${PORT}/g" \
    -e "s#/tmp/dsh/nginx.pid#/tmp/dsh/nginx_${PORT}.pid#g" \
    -e "s#/tmp/dsh/nginx_error.log#/tmp/dsh/nginx_error_${PORT}.log#g" \
    -e "s#/tmp/dsh/access_hdr.log#/tmp/dsh/access_hdr_${PORT}.log#g" \
    -e "s#/tmp/dsh/plugins_access.log#/tmp/dsh/plugins_access_${PORT}.log#g" \
    "$ROOT/nginx.conf" > "/tmp/dsh/nginx_runtime_${PORT}.conf"
echo "[publish_entry] nginx listening on 0.0.0.0:${PORT}, upstream deck/harness/hist_fwd"
# nginx.conf 第 2 行已含 "daemon off;"，不要再传 -g 'daemon off;'（会 duplicate）
exec nginx -c "/tmp/dsh/nginx_runtime_${PORT}.conf" -p /tmp/dsh/
