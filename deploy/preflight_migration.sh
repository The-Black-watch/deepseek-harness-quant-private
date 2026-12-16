#!/bin/bash
# 换环境前自检脚本（2026-12-16 新增）
# 把复盘文档第六章 C1~C12 检查项落地为一条命令：bash deploy/preflight_migration.sh
# 只读检查，不改任何文件；退出码 0=全部通过，1=有告警需人工处理。
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT" || exit 1
WARN=0

ok()   { echo "  ✅ $*"; }
warn() { echo "  ⚠️  $*"; WARN=1; }

echo "=== 换环境前自检 $(date '+%F %T') ==="

echo "[1] git 状态与版本基线"
BR=$(git rev-parse --abbrev-ref HEAD 2>/dev/null)
HEAD_C=$(git rev-parse --short HEAD 2>/dev/null)
echo "  分支=$BR  HEAD=$HEAD_C"
DIRTY=$(git status --short | grep -v '^ M harness/home/storages/' | grep -v '^?? harness/home/sessions/' | head -5)
if [ -n "$DIRTY" ]; then
  warn "工作区未清零（先提交再迁移）："; echo "$DIRTY" | sed 's/^/     /'
else
  ok "工作区干净（harness 运行时噪音除外）"
fi
AHEAD=$(git rev-list --count origin/workbuddy-dev..HEAD 2>/dev/null || echo "?")
[ "$AHEAD" = "0" ] && ok "已全部推送远端 origin/workbuddy-dev" || warn "本地有 $AHEAD 个提交未推送"

echo "[2] 密钥与配置"
if [ -f harness/home/.credentials.yaml ]; then
  PERM=$(stat -c '%a' harness/home/.credentials.yaml 2>/dev/null || echo "?")
  ok "credentials.yaml 存在（权限 $PERM，手工带走）"
else
  warn "harness/home/.credentials.yaml 缺失（必须手工携带）"
fi
if grep -q '<your-config>' config/params.yaml 2>/dev/null; then
  ok "config/params.yaml 仍是占位符 token（可安全入 git）"
else
  warn "config/params.yaml 疑似填了真实 token → 先移出 git 再提交（P20）"
fi

echo "[3] 常驻进程与端口"
for p in 8787 8788 3080 8790; do
  ss -tln 2>/dev/null | grep -q ":$p " && ok "端口 $p 在线" || warn "端口 $p 不在线"
done
pgrep -f "scheduler_daemon.py --daemon" >/dev/null 2>&1 && ok "scheduler_daemon 在跑" || warn "scheduler_daemon 不在跑（休眠后需 publish_entry 或手动拉起）"
pgrep -f "service_watchdog.sh --loop" >/dev/null 2>&1 && ok "service_watchdog --loop 在跑" || warn "service_watchdog 未常驻"

echo "[4] 数据新鲜度（主库 + 增量库合并）"
python3 - <<'PY'
import sqlite3, glob, os, datetime
mx = ""
for p in ["data/demo/bars.db"] + sorted(glob.glob("data/demo/bars_incr*.db")):
    try:
        c = sqlite3.connect(f"file:{p}?mode=ro&immutable=1", uri=True)
        d = c.execute("SELECT MAX(date) FROM daily_bar WHERE adjust='qfq'").fetchone()[0] or ""
        c.close()
        if d > mx: mx = d
    except Exception as e:
        print(f"  ⚠️  读 {p} 失败: {str(e)[:60]}")
print(f"  bars 最新交易日: {mx or '无'}")
print(f"  增量库: {len(glob.glob('data/demo/bars_incr*.db'))} 个")
PY

echo "[5] 关键产物与待办提醒"
[ -d output/audit ] && ok "output/audit 已产出" || warn "output/audit 不存在（六问审计未跑：build_distill_factors.py --audit）"
[ -f output/timing_system.json ] && ok "output/timing_system.json 存在" || warn "择时产物缺失"
ls data/factorpool/output/market_emotion_temp_*.json >/dev/null 2>&1 && ok "情绪温度计快照存在" || warn "情绪温度计快照缺失"
LONG=$(pgrep -af "python3 .*(audit|incremental|backfill|build_distill)" | grep -v preflight | head -3)
[ -n "$LONG" ] && warn "有后台长跑任务在跑，迁移前应停掉：$LONG" || ok "无后台长跑任务"

echo "[6] 仓库体积"
du -sh . 2>/dev/null | awk '{print "  仓库合计: "$1}'

echo "=== 自检完成：$( [ $WARN -eq 0 ] && echo '全绿，可迁移' || echo '有告警，逐项处理后迁移' ) ==="
exit $WARN
