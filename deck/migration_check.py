# -*- coding: utf-8 -*-
"""新环境验收诊断页（服务端实时采集，不依赖 JS）。

用途：给旧环境 AI 一个可访问链接，打开即见新环境每项功能的真实状态、
刚从旧环境补回的数据、以及仍然缺失的内容。便于跨环境协作核对"哪些没弄对"。

路由：GET /migration_check   （在 deck_server.py 的 do_GET 中注册）
"""
import json
import sqlite3
import urllib.request
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
DEMO = BASE / "data" / "demo"

# 本地 8788（决策台自身），ThreadingHTTPServer 可并发自请求，不会死锁
LOCAL = "http://127.0.0.1:8788"

# ── 数据库层：库文件 → [(表, 期望最小行数, 说明)] ──
DB_CHECKS = [
    ("finance_ts.db", "financials_ts", 1, "PIT 三表财报（Tushare 口径）"),
    ("finance_quality.db", "quality", 1, "质量表 F-Score / Beneish / 风控"),
    ("hist_mv.db", "hist_mv", 1, "历史流通市值（消除 look-ahead）"),
    ("macro.db", "social_finance", 1, "社融增量（宏观择时政策维）"),
    ("macro.db", "bond_yield", 1, "国债利率（宏观择时政策维）"),
    ("policy/epu.db", "epu_monthly", 1, "经济政策不确定性 EPU"),
    ("unified.db", "macro_series", 1, "统一宏观序列（17779 行）"),
    ("unified.db", "data_lineage", 1, "数据血缘登记"),
    ("unified.db", "factor_pitch", 1, "因子 Pitch 记录"),
    ("unified.db", "evidence_weights", 1, "证据权重"),
    ("bars.db", "daily_bar", 1, "原始日线行情"),
    ("finance.db", "finance_report", 1, "财务摘要（baostock）"),
    ("stock_basic.db", "stock_basic", 1, "股票基础信息/行业"),
]

# ── 功能接口层：(分组, 路径, 说明) ──
API_CHECKS = [
    ("门户/聚合", "/api/live/portal_dash", "门户大屏聚合"),
    ("门户/聚合", "/api/live/chain", "决策链状态"),
    ("门户/聚合", "/api/live/brief", "每日简报"),
    ("门户/聚合", "/api/live/enums", "枚举字典"),
    ("择时", "/api/live/timing_dash", "择时面板"),
    ("择时", "/api/regime", "月度择时档"),
    ("择时", "/api/timing", "新择时系统"),
    ("择时", "/api/live/rotation_calendar", "轮动日历"),
    ("因子", "/api/live/factor_dash", "因子全景（清单/体检/拥挤度）"),
    ("因子", "/api/live/factors", "因子档案 276 因子"),
    ("因子", "/api/live/factor_ranking", "因子排名/综合加权"),
    ("因子", "/api/live/factor_perf", "因子推荐质量"),
    ("因子", "/api/live/factor_ui_pack", "因子页 7 类 UI 数据"),
    ("因子", "/api/live/factor_ui_status", "因子 UI 状态"),
    ("因子", "/api/live/strong_hits", "强势股命中（已知空）"),
    ("机会/Pitch", "/api/live/opp", "机会池"),
    ("机会/Pitch", "/api/live/pool", "机会池明细"),
    ("机会/Pitch", "/api/live/pools", "机会池列表"),
    ("机会/Pitch", "/api/pitch_v2", "Pitch v2"),
    ("机会/Pitch", "/api/tech_pitch", "科技突破 Pitch"),
    ("机会/Pitch", "/api/live/watch", "观察池"),
    ("机会/Pitch", "/api/live/forward", "远期收益池 49 条"),
    ("机会/Pitch", "/api/live/funnel", "漏斗"),
    ("持仓/决策", "/api/live/holdings", "持仓 10 只 + 止盈止损"),
    ("持仓/决策", "/api/portfolio", "组合"),
    ("持仓/决策", "/api/decisions", "审批记录 10 条"),
    ("持仓/决策", "/api/live/actions", "操作建议"),
    ("持仓/决策", "/api/live/review", "复盘"),
    ("持仓/决策", "/api/live/validation", "验证"),
    ("持仓/决策", "/api/live/alerts", "预警"),
    ("数据/审计", "/api/live/data_assets", "数据资产清单"),
    ("数据/审计", "/api/live/db_view", "统一库浏览"),
    ("数据/审计", "/api/system_live", "系统实时状态"),
    ("数据/审计", "/api/live/audit", "数据审计"),
    ("数据/审计", "/api/risk", "全市场风控地图"),
    ("数据/审计", "/api/beneish", "Beneish 舞弊模型"),
    ("数据/审计", "/api/winrates", "机会胜率"),
    ("数据/审计", "/api/etf_map", "ETF 映射"),
    ("数据/审计", "/api/daily_report", "每日日报"),
    ("其他", "/api/live/tech", "科技赛道"),
    ("其他", "/api/live/calendar", "日历"),
    ("其他", "/api/signal", "每日信号"),
    ("其他", "/api/pitch_track", "Pitch 跟踪池"),
]

PAGES = [
    ("/", "门户首页"), ("/pitch", "决策台"), ("/holdings", "持仓"),
    ("/factors", "因子池"), ("/report", "日报"), ("/data", "数据资产"),
    ("/control", "控制台"), ("/pitchtrack", "远期收益池"), ("/backtest", "回测档案"),
    ("/etf", "ETF 映射"), ("/help", "说明"), ("/trade_review", "交割单复盘"),
    ("/timing_dash", "择时面板"),
]

# 已知仍缺失（跨环境核对结论）
MISSING_SCRIPTS = [
    ("report/gen_factor_archive.py", "F3 因子档案生成器"),
    ("report/factor_crowding.py", "C3 因子拥挤度"),
    ("report/ep_factor_icir.py", "C4 EP 因子 ICIR"),
    ("report/fundamental_factors.py", "C4 基本面因子报告"),
    ("report/apply_factor_verdict.py", "C2 技术因子反向裁决"),
    ("report/factor_pool_backtest.py", "因子池全历史回测归档"),
]
MISSING_DATA = [
    ("因子裁决 / 反向决策报告", "logs/技术因子反向决策报告.md", "依赖 apply_factor_verdict.py"),
    ("EP 因子 ICIR 报告", "report/ep_icir_full.json", "依赖 ep_factor_icir.py"),
    ("基本面因子报告", "report/fundamental_factor_report.json", "依赖 fundamental_factors.py"),
    ("强势股命中缓存", "strong_hits（接口仅 133B）", "旧环境接口本身也为空"),
    ("分钟级行情库 minute.db", "data/cache/minute.db", "system_live 显示 offline，本次包未含"),
]


def _fetch(path, timeout=8):
    try:
        req = urllib.request.Request(LOCAL + path, headers={"User-Agent": "migration-check/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            return r.status, len(body), body
    except Exception as e:
        return "ERR", 0, str(e).encode("utf-8", "replace")


def _db_rows(rel_db, table):
    p = DEMO / rel_db
    if not p.exists():
        return None, "文件不存在"
    try:
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=3)
        n = con.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
        con.close()
        return n, ""
    except Exception as e:
        return None, str(e)[:60]


def _esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def build_html():
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # 数据库
    db_rows = []
    db_ok = db_bad = 0
    for rel, table, minn, desc in DB_CHECKS:
        n, err = _db_rows(rel, table)
        good = (n is not None and n >= minn)
        if good:
            db_ok += 1
            badge, cls = "正常", "ok"
            val = f"{n:,} 行"
        else:
            db_bad += 1
            badge, cls = "缺失", "bad"
            val = _esc(err) if err else "0 行"
        db_rows.append(
            f'<tr class="{cls}"><td class="name">{_esc(rel)}</td>'
            f'<td>{_esc(table)}</td><td class="num">{val}</td>'
            f'<td>{_esc(desc)}</td><td><span class="tag {cls}">{badge}</span></td></tr>'
        )

    # 接口
    api_rows = []
    api_ok = api_empty = api_err = 0
    last_grp = None
    for grp, ep, desc in API_CHECKS:
        st, size, body = _fetch(ep)
        empty = False
        if st == 200 and size < 120:
            empty = True
        elif st == 200:
            try:
                d = json.loads(body.decode("utf-8"))
                if isinstance(d, dict) and d and all(v in (None, [], {}, "", 0) for v in d.values()):
                    empty = True
            except Exception:
                pass
        if st == 200 and not empty:
            api_ok += 1
            cls, badge = "ok", "有数据"
        elif st == 200 and empty:
            api_empty += 1
            cls, badge = "warn", "空/占位"
        else:
            api_err += 1
            cls, badge = "bad", f"ERR {st}"
        grp_td = f"<td class='grp'>{_esc(grp)}</td>" if grp != last_grp else "<td class='grp'></td>"
        last_grp = grp
        api_rows.append(
            f'<tr class="{cls}">{grp_td}<td class="name">{_esc(ep)}</td>'
            f'<td class="num">{size:,} B</td><td>{_esc(desc)}</td>'
            f'<td><span class="tag {cls}">{badge}</span></td></tr>'
        )

    # 页面
    page_rows = []
    for ep, desc in PAGES:
        st, size, _ = _fetch(ep)
        cls = "ok" if st == 200 and size > 1000 else "bad"
        badge = "可渲染" if cls == "ok" else f"异常 {st}"
        page_rows.append(
            f'<tr class="{cls}"><td class="name">{_esc(ep)}</td><td>{_esc(desc)}</td>'
            f'<td class="num">{size:,} B</td><td><span class="tag {cls}">{badge}</span></td></tr>'
        )

    miss_script_rows = "".join(
        f'<tr class="bad"><td class="name">{_esc(p)}</td><td>{_esc(d)}</td>'
        f'<td><span class="tag bad">源码缺失</span></td></tr>'
        for p, d in MISSING_SCRIPTS
        if not (BASE / p).exists()
    ) or '<tr class="ok"><td colspan="3">6 个脚本均存在</td></tr>'

    miss_data_rows = "".join(
        f'<tr class="warn"><td class="name">{_esc(n)}</td><td>{_esc(p)}</td>'
        f'<td>{_esc(r)}</td></tr>'
        for n, p, r in MISSING_DATA
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>新环境验收诊断 · DSHQuant</title>
<style>
:root{{--bg:#0d1117;--panel:#161b22;--line:#30363d;--fg:#e6edf3;--dim:#8b949e;
--ok:#3fb950;--bad:#f85149;--warn:#d29922;--blue:#58a6ff;}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--fg);font:14px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif}}
.wrap{{max-width:1180px;margin:0 auto;padding:24px 18px 60px}}
h1{{font-size:24px;margin:0 0 4px}}
h2{{font-size:17px;margin:30px 0 10px;padding-left:10px;border-left:3px solid var(--blue)}}
.sub{{color:var(--dim);margin-bottom:18px}}
.cards{{display:flex;gap:12px;flex-wrap:wrap;margin:16px 0}}
.card{{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 18px;min-width:150px}}
.card .v{{font-size:26px;font-weight:700}}
.card .l{{color:var(--dim);font-size:12px}}
.c-ok .v{{color:var(--ok)}} .c-bad .v{{color:var(--bad)}} .c-warn .v{{color:var(--warn)}}
table{{width:100%;border-collapse:collapse;background:var(--panel);border:1px solid var(--line);border-radius:8px;overflow:hidden}}
th,td{{padding:7px 10px;text-align:left;border-bottom:1px solid var(--line);font-size:13px}}
th{{background:#1c2128;color:var(--dim);font-weight:600;position:sticky;top:0}}
tr:last-child td{{border-bottom:none}}
td.name{{font-family:ui-monospace,Menlo,Consolas,monospace;color:var(--blue)}}
td.num{{text-align:right;font-variant-numeric:tabular-nums;color:var(--dim)}}
td.grp{{color:var(--dim);font-size:12px}}
tr.ok{{background:rgba(63,185,80,.04)}} tr.bad{{background:rgba(248,81,73,.05)}}
tr.warn{{background:rgba(210,153,34,.05)}}
.tag{{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;font-weight:600}}
.tag.ok{{color:var(--ok);background:rgba(63,185,80,.12)}}
.tag.bad{{color:var(--bad);background:rgba(248,81,73,.12)}}
.tag.warn{{color:var(--warn);background:rgba(210,153,34,.12)}}
.note{{background:var(--panel);border:1px solid var(--line);border-left:3px solid var(--warn);
border-radius:6px;padding:12px 16px;color:var(--dim);margin:12px 0}}
.note b{{color:var(--fg)}}
code{{background:#21262d;padding:1px 5px;border-radius:4px;color:#79c0ff;font-size:12px}}
</style></head><body><div class="wrap">
<h1>新环境验收诊断 · DSHQuant</h1>
<div class="sub">采集时间 {now} · 本页由新环境服务端实时生成，旧环境可直接抓取阅读 · 数据目录 <code>data/demo</code>（<code>data/cache → demo</code>）</div>

<div class="cards">
<div class="card c-ok"><div class="v">{db_ok}</div><div class="l">数据库表正常</div></div>
<div class="card c-bad"><div class="v">{db_bad}</div><div class="l">数据库表缺失</div></div>
<div class="card c-ok"><div class="v">{api_ok}</div><div class="l">接口有数据</div></div>
<div class="card c-warn"><div class="v">{api_empty}</div><div class="l">接口空/占位</div></div>
<div class="card c-bad"><div class="v">{api_err}</div><div class="l">接口报错</div></div>
</div>

<h2>① 数据库层（含本次从旧环境补回的 6 个库）</h2>
<table><thead><tr><th>库文件</th><th>表</th><th>行数</th><th>用途</th><th>状态</th></tr></thead>
<tbody>{''.join(db_rows)}</tbody></table>
<div class="note">✅ 本次已补回：<code>finance_ts.db</code>（264,011 行）、<code>finance_quality.db</code>（41,792 行）、
<code>hist_mv.db</code>（366,236 行）、<code>macro.db</code>（社融 136 + 国债 6,229）、
<code>policy/epu.db</code>（36 行）、<code>unified.macro_series</code>（17,779 行）。三个坏软链已替换为真实文件。</div>

<h2>② 功能接口层</h2>
<table><thead><tr><th>分组</th><th>接口</th><th>响应</th><th>说明</th><th>状态</th></tr></thead>
<tbody>{''.join(api_rows)}</tbody></table>

<h2>③ 页面渲染层</h2>
<table><thead><tr><th>路径</th><th>页面</th><th>大小</th><th>状态</th></tr></thead>
<tbody>{''.join(page_rows)}</tbody></table>

<h2>④ 仍然缺失 —— 需要旧环境继续协助的部分</h2>
<div class="note">以下 6 个脚本<b>源码</b>本地与旧环境均未找到（旧环境 12-10 测试报告即记录缺失）。
<b>注意：它们的产出数据已补回、页面有显示，但自动重算链调用会失败</b>——数据更新后不会自动刷新。
若旧环境还留有这些源码，请打包；若确实没有，可在当前环境按产出格式重写。</div>
<table><thead><tr><th>脚本路径</th><th>用途</th><th>状态</th></tr></thead>
<tbody>{miss_script_rows}</tbody></table>
<div class="note" style="border-left-color:var(--bad)">以下数据/功能在旧环境接口里<b>本身就是空</b>，属于项目长期缺失，非本次迁移漏带：</div>
<table><thead><tr><th>功能</th><th>预期位置</th><th>说明</th></tr></thead>
<tbody>{miss_data_rows}</tbody></table>

<div class="note" style="border-left-color:var(--ok)">
<b>给旧环境 AI 的核对要点：</b>上方 ①②③ 若全绿即新环境功能已恢复；④ 是唯一未解项。
若你（旧环境）能拿到 6 个 <code>report/*.py</code> 源码，请推到 GitHub Release 或给出下载链接；
其余数据均已从 <code>cache-assets-2026-12-12</code> 包落地完毕，无需重复搬运。
</div>
</div></body></html>"""
