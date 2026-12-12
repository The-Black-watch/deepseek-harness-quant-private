#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""交割单自动分析 + 野人哥规则体检 + 避雷扫描
数据源: /root/uploads/*.xls(实为GBK-TSV) + bars.db 行情 + misc.db 龙虎榜
产出: output/trade_review_*.json + md 报告
"""
import sqlite3, json, glob, os
from collections import defaultdict
from datetime import datetime, date
from pathlib import Path

from analyze_picks import compute_profile

# ★2026-12-12 体检修复：原硬编码旧环境路径 /tmp/dsh/extracted/DSHQuant，
#   迁移后失效。改为基于脚本所在目录（仓库根）相对定位；上传目录可用环境变量覆盖。
BASE = Path(__file__).resolve().parent
UP = os.environ.get("TRADE_UPLOAD_DIR", "/root/uploads/")
OUT = str(BASE / "output")
BARS = str(BASE / "data" / "demo" / "bars.db")
MISC = str(BASE / "data" / "demo" / "misc.db")

def log(m): print(f"[{time.strftime('%H:%M:%S')}] {m}", flush=True)
import time

def read_tsv(path):
    rows = []
    raw = open(path, 'rb').read().decode('gbk', errors='replace')
    lines = [l for l in raw.splitlines() if l.strip()]
    hdr = lines[0].split('\t')
    for l in lines[1:]:
        vals = l.split('\t')
        rows.append({hdr[i]: (vals[i] if i < len(vals) else '') for i in range(len(hdr))})
    return rows

# ── 1. 解析交割单 ──
def parse_trades():
    f = sorted(glob.glob(UP + '*交割单*.xls') + glob.glob(UP + '*成交历史*.xls'))[0]
    rows = read_tsv(f)
    trades = []
    for r in rows:
        op = r.get('操作', '').strip()
        if op not in ('证券买入', '证券卖出'):
            continue
        d = str(r.get('成交日期', '')).strip()
        if len(d) != 8:
            continue
        qty = float(r.get('成交数量', 0) or 0)
        amt = float(r.get('发生金额', 0) or 0)  # 含费用的净现金流：买负卖正
        trades.append(dict(
            date=datetime.strptime(d, '%Y%m%d').date(),
            t=str(r.get('成交时间', '')), code=str(r.get('证券代码', '')).zfill(6),
            name=str(r.get('证券名称', '')).strip(), op=op, qty=qty,
            price=float(r.get('成交均价', 0) or 0), amt=amt))
    trades.sort(key=lambda x: (x['date'], x['t']))
    return trades

# ── 2. 净持仓配对成回合（买入量正/卖出量负，归零即平仓）──
def pair_rounds(trades):
    rounds = []
    cur, held = {}, {}  # code -> 回合 / code -> 净持仓
    for t in trades:
        c, d = t['code'], t['date']
        if t['op'] == '证券买入':
            if c not in cur:
                cur[c] = dict(code=c, name=t['name'], entry=d, buys=0, sells=0,
                              buy_amt=0.0, sell_amt=0.0)
                held[c] = 0.0
            held[c] += t['qty']
            cur[c]['buy_amt'] += -t['amt']   # 发生金额买入为负
            cur[c]['buys'] += 1
        else:
            if c not in cur:
                continue  # 无对应买入记录
            r = cur[c]
            r['sell_amt'] += t['amt']
            r['sells'] += 1
            held[c] += t['qty']              # 卖出为负
            if held[c] <= 0.01:
                r['exit'] = d
                r['pnl'] = r['sell_amt'] - r['buy_amt']
                r['days'] = (d - r['entry']).days
                rounds.append(r)
                del cur[c]; del held[c]
    return rounds

# ── 3. 行情上下文：20日线方向 / 前期涨幅 / 当日市场宽度 ──
def market_context():
    con = sqlite3.connect(BARS, timeout=120)
    # 市场宽度（pct_chg 字段缺失则由 close/preclose 算）
    try:
        rows = con.execute("SELECT date, SUM(CASE WHEN pct_chg>=9.7 THEN 1 ELSE 0 END), "
                           "SUM(CASE WHEN pct_chg<=-9.7 THEN 1 ELSE 0 END) FROM daily_bar "
                           "WHERE date>='2024-01-01' AND code LIKE '%.SZ' OR code LIKE '%.SH' GROUP BY date").fetchall()
    except Exception:
        rows = []
    breadth = {r[0]: (r[1] or 0, r[2] or 0) for r in rows}
    con.close()
    return breadth

def stock_ctx(con_cache, code, day):
    """入场日上下文: 20日线方向 / 近10日涨幅"""
    if code not in con_cache:
        con = sqlite3.connect(BARS, timeout=120)
        rows = con.execute("SELECT date, close FROM daily_bar WHERE code=? AND adjust='qfq' "
                           "ORDER BY date", (f"{code}.SH" if code.startswith(('6')) else f"{code}.SZ",)).fetchall()
        con.close()
        con_cache[code] = rows
    hist = con_cache[code]
    past = [(d, c) for d, c in hist if d < str(day)]
    if len(past) < 25:
        return dict(ma20='数据不足', run10=None)
    closes = [c for _, c in past[-60:]]
    ma20 = sum(closes[-20:]) / 20
    ma20_prev = sum(closes[-40:-20]) / 20
    ma20_dir = '向上' if ma20 > ma20_prev * 1.003 else ('向下' if ma20 < ma20_prev * 0.997 else '走平')
    c0 = closes[-1]
    c10 = closes[-11] if len(closes) >= 11 else closes[0]
    run10 = (c0 / c10 - 1) * 100 if c10 else None
    return dict(ma20=ma20_dir, run10=round(run10, 1), last_close=c0)

# ── 4. 野人哥规则体检 ──
def rule_check(rounds, trades, breadth):
    findings = []
    # R1 止损铁律: 亏损 > 7%
    big_loss = [r for r in rounds if r['pnl'] < 0 and r.get('days') is not None]
    # 用盈亏比例: 需要 round 收益率 = pnl / buy_amt
    v_stop = [r for r in rounds if r['buy_amt'] and (r['pnl'] / r['buy_amt']) < -0.07]
    findings.append(dict(rule='R1 单笔亏损>7%（止损铁律 -5%~-7%）', count=len(v_stop),
                         detail=[f"{r['name']}{r['code']} {r['pnl']/r['buy_amt']*100:.1f}% 持股{r['days']}天 亏{r['pnl']:,.0f}元" for r in sorted(v_stop, key=lambda x: x['pnl'])[:8]]))
    # R2 死扛: 亏 >10% 且持股 >5 天
    v_hold = [r for r in rounds if r['buy_amt'] and r['pnl']/r['buy_amt'] < -0.10 and r['days'] > 5]
    findings.append(dict(rule='R2 深亏死扛（亏>10%且持股>5天，破锚不止损）', count=len(v_hold),
                         detail=[f"{r['name']}{r['code']} {r['pnl']/r['buy_amt']*100:.1f}% {r['days']}天" for r in v_hold[:8]]))
    # R3 超市战法: 同日持仓 > 3 只
    inv = defaultdict(int)  # day -> 并发持仓
    events = []
    for r in rounds:
        events.append((r['entry'], 1)); events.append((r['exit'], -1) if r.get('exit') else None)
    events = [e for e in events if e]
    events.sort()
    bal = peak = 0
    day_peak = {}
    for d, dv in events:
        bal += dv; peak = max(peak, bal); day_peak[str(d)] = bal
    v_super = {d: n for d, n in day_peak.items() if n > 3}
    findings.append(dict(rule='R3 持仓集中（>3只同时持有 · 超市战法）', count=len(v_super),
                         detail=[f"{d}: 同时持有{n}只" for d, n in sorted(v_super.items())[-5:]] or ['无违规']))
    # R4 连亏未降仓: 连续 2 亏后下一回合投入不降
    chron = sorted(rounds, key=lambda r: r['entry'])
    v_seq, streak = [], 0
    for i, r in enumerate(chron):
        if i >= 2 and streak >= 2 and r['buy_amt'] >= chron[i-1]['buy_amt'] * 0.9:
            v_seq.append(f"{r['name']}{r['code']} 连亏后仍投入{r['buy_amt']:,.0f}元")
        streak = streak + 1 if r['pnl'] < 0 else 0
    findings.append(dict(rule='R4 连亏2笔后未降仓（动态降仓铁律）', count=len(v_seq), detail=v_seq[:6] or ['无违规']))
    return findings

def main():
    trades = parse_trades()
    rounds = pair_rounds(trades)
    log(f"成交 {len(trades)} 笔 → 平仓回合 {len(rounds)} 个")
    closed = [r for r in rounds if r.get('exit')]
    wins = [r for r in closed if r['pnl'] > 0]
    losses = [r for r in closed if r['pnl'] <= 0]
    tot_pnl = sum(r['pnl'] for r in closed)
    win_rate = len(wins) / len(closed) * 100 if closed else 0
    avg_win = sum(r['pnl'] for r in wins) / len(wins) if wins else 0
    avg_loss = abs(sum(r['pnl'] for r in losses) / len(losses)) if losses else 0
    plr = avg_win / avg_loss if avg_loss else None
    total_buy = sum(r['buy_amt'] for r in closed)
    # 资金曲线（按平仓日累计）
    curve, acc = [], 0.0
    for r in sorted(closed, key=lambda x: x['exit']):
        acc += r['pnl']
        curve.append([str(r['exit']), round(acc, 2)])
    peak, mdd = 0, 0.0
    for _, v in curve:
        peak = max(peak, v); mdd = min(mdd, v - peak)
    # 避雷: 交易过的股票的红旗
    codes = sorted({r['code'] for r in rounds})
    land = []
    misc_ok = os.path.exists(MISC)
    con = sqlite3.connect(BARS, timeout=120)
    con_cache = {}
    enriched = []
    for r in closed:
        ctx = stock_ctx(con_cache, r['code'], r['entry'])
        pct = r['pnl'] / r['buy_amt'] * 100 if r['buy_amt'] else 0
        enriched.append(dict(code=r['code'], name=r['name'], entry=str(r['entry']), exit=str(r['exit']),
                             days=r['days'], pnl=round(r['pnl'], 2), pct=round(pct, 2),
                             invest=round(r['buy_amt'], 0), buys=r['buys'], sells=r['sells'],
                             ma20=ctx['ma20'], run10=ctx['run10']))
    con.close()
    findings = rule_check(closed, trades, {})
    # 龙虎榜红旗（misc.db 可能还在写）
    lhb_hits = []
    if misc_ok:
        try:
            con = sqlite3.connect(MISC, timeout=60)
            for c in codes:
                n = con.execute("SELECT COUNT(*) FROM lhb WHERE code=?", (c,)).fetchone()[0]
                if n: lhb_hits.append((c, n))
            con.close()
        except Exception: pass
    # ★选股画像（可导入模块 analyze_picks.compute_profile，每次重跑自动更新）
    pick_profile = None
    try:
        pick_profile = compute_profile([r for r in enriched], {c for c, _ in lhb_hits})
    except Exception as _e:
        log(f"选股画像计算失败（不阻塞主报告）: {_e}")
    rep = dict(
        asof=time.strftime('%Y-%m-%d %H:%M'), n_trades=len(trades), n_rounds=len(closed),
        win_rate=round(win_rate, 1), n_win=len(wins), n_loss=len(losses),
        total_pnl=round(tot_pnl, 2), total_invest=round(total_buy, 0),
        avg_win=round(avg_win, 2), avg_loss=round(avg_loss, 2),
        plr=round(plr, 2) if plr else None,
        avg_days=round(sum(r['days'] for r in closed)/len(closed), 1) if closed else 0,
        max_dd=round(mdd, 2), equity_curve=curve,
        rounds=sorted(enriched, key=lambda x: x['pnl']),
        findings=findings, lhb_hits=lhb_hits, pick_profile=pick_profile)
    os.makedirs(OUT, exist_ok=True)
    json.dump(rep, open(f'{OUT}/trade_review_{time.strftime("%Y%m%d")}.json', 'w'), ensure_ascii=False, indent=1)
    log(f"胜率 {win_rate:.0f}% · 盈亏比 {plr} · 总盈亏 {tot_pnl:,.0f} · 最大回撤 {mdd:,.0f}")
    log(f"规则违规: " + ' | '.join(f"{f['rule'][:14]}×{f['count']}" for f in findings))
    log(f"JSON 已写入 {OUT}/trade_review_{time.strftime('%Y%m%d')}.json")

if __name__ == '__main__':
    main()
