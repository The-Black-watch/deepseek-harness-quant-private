#!/bin/bash
# hist_fwd 看门狗：8790 是单线程 python http server，曾两次静默死亡（无日志无 OOM）。
# 每 30s 探测，挂了自动拉起。部署为独立会话后台进程。
while true; do
  if ! ss -tln | grep -q ':8790 '; then
    echo "[$(date '+%F %T')] 8790 不在线，自动拉起" >> /tmp/dsh/watchdog.log
    nohup python3 /tmp/dsh/hist_fwd.py >> /tmp/dsh/hist_fwd.log 2>&1 &
  fi
  sleep 30
done
