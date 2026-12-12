#!/bin/bash
# 串行跑回测任务，避免两个大内存任务并行触发 OOM（8.2GB 内存下每个任务峰值 2.6GB）
cd /tmp/dsh/extracted/DSHQuant
python3 -u factors/opportunities/backtest_winrate.py --start 2019-01 > logs/backtest_winrate_run.log 2>&1
echo "[$(date '+%F %T')] backtest_winrate 退出码 $?，开始 sim_tracks" >> logs/serial_run.log
python3 -u strategy/sim_tracks.py > logs/sim_tracks_run.log 2>&1
echo "[$(date '+%F %T')] sim_tracks 退出码 $?，串行链结束" >> logs/serial_run.log
