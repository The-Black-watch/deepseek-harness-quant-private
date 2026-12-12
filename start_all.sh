#!/bin/bash
# ⚠️ 已弃用（2026-12-12 审查）：本文件是早期 PORT 驱动版，会覆盖 nginx 配置。
# ★实际启动一律用 deploy/start_all.sh（幂等四端口版，与 /tmp/dsh/start_all.sh 同源）。
# 保留本文件仅作历史参考，误跑会破坏 WAF 绕过配置。
# 统一启动：决策台(内部8788) + HARNESS(内部3080) + Nginx(监听$PORT对外)
cd "$(dirname "$0")"
PORT="${PORT:-8787}"

# 0) 运行时缓存目录：sector_research.py 硬编码读 data/cache/stock_basic.db，
#    但数据包只在 data/demo/。若 data/cache 缺失则软链到 demo（复现旧环境布局）。
#    data/cache 被 .gitignore 排除，故放在启动脚本里幂等重建。
if [ ! -e data/cache ] && [ -d data/demo ]; then
  ln -sfn demo data/cache
fi

# 1) 决策台（绑 127.0.0.1:8788，避开平台对外端口，由 nginx 代理）
LWQUANT_CACHE_DIR="$(pwd)/data/demo" python3 serve_inner.py 8788 &
DECK_PID=$!

# 2) HARNESS（绑 127.0.0.1:3080）—— 与官方 launcher.py 一致：cwd=harness，DSH_HOME=harness/home
export DSH_HOME="$(pwd)/harness/home"
# ★2026-12-11 --trusted-host：nginx 反代后 Host/Origin 为对外域名，须显式信任（否则 /api 全 403）
DOMAIN_HOST="${WORKBUDDY_DOMAIN:-a7effbf1c9017ffaa.app.workbuddy.host}"
(cd harness && node --expose-internals node_modules/@deepseek-ai/dsh/lib/bin.js web --host 127.0.0.1 --port 3080 --trusted-host 127.0.0.1 --trusted-host "$DOMAIN_HOST") &
HARNESS_PID=$!

# 2b) 等待 HARNESS 就绪后，把当前 release 项目根注册为 workspace（路径动态适配）
PROJ_DIR="$(pwd)"
(
  for i in $(seq 1 30); do
    curl -s --max-time 2 http://127.0.0.1:3080/quant/agents >/dev/null 2>&1 && break
    sleep 1
  done
  # 重置 workspace 存储为当前目录（发布环境路径与本地不同）
  python3 - "$PROJ_DIR" <<'PYEOF'
import json, sys, os
from pathlib import Path
proj = sys.argv[1]
p = Path(os.environ.get('DSH_HOME', 'harness/home')) / 'storages' / 'workspace.json'
if not p.exists():
    sys.exit(0)
d = json.loads(p.read_text(encoding='utf-8'))
ws = d.get('tables', {}).get('workspaces', {})
changed = False
for k, v in ws.items():
    if v.get('path') != proj:
        v['path'] = proj
        changed = True
if changed:
    p.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding='utf-8')
PYEOF
  # 通过 RPC 确保 workspace 与一个会话存在
  WID=$(python3 -c "
import json,os
from pathlib import Path
p=Path(os.environ.get('DSH_HOME','harness/home'))/'storages'/'workspace.json'
d=json.load(open(p)); print(next(iter(d['tables']['workspaces']),''))
" 2>/dev/null)
  curl -s --max-time 10 -X POST http://127.0.0.1:3080/api/workspace.create \
    -H 'Content-Type: application/json' \
    -d "{\"type\":\"client-request\",\"rpcId\":\"boot-ws\",\"method\":\"workspace.create\",\"payload\":{\"path\":\"$PROJ_DIR\"}}" >/dev/null 2>&1
  if [ -n "$WID" ]; then
    curl -s --max-time 10 -X POST http://127.0.0.1:3080/api/session.create \
      -H 'Content-Type: application/json' \
      -d "{\"type\":\"client-request\",\"rpcId\":\"boot-sess\",\"method\":\"session.create\",\"payload\":{\"workspaceId\":\"$WID\"}}" >/dev/null 2>&1
  fi
  # ★2026-12-11 牛散对话兜底：roots 为空时牛散子代理创建失败——headless 浏览器打开一次首页自动建根会话
  python3 "$PROJ_DIR/scripts/activate_harness.py" --timeout 40 >/dev/null 2>&1 || true
) &

# 3) Nginx 对外监听 $PORT，反代到 8788 / 3080
sed "s/__PORT__/$PORT/" nginx.conf > /tmp/dsh/nginx_runtime.conf
nginx -c /tmp/dsh/nginx_runtime.conf -p /tmp/dsh/ &
NGINX_PID=$!

echo "started: deck=$DECK_PID harness=$HARNESS_PID nginx=$NGINX_PID port=$PORT"

trap 'kill $DECK_PID $HARNESS_PID $NGINX_PID 2>/dev/null' EXIT
wait $NGINX_PID
