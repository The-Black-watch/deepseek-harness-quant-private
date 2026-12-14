# -*- coding: utf-8 -*-
"""report/daily_signal.py — 每日信号（策略决策池 + 仓位闸门 + 现金比例）

产出：output/daily_signal_<ts>.json（时间戳，写保护免疫）+ output/daily_signal.json（固定名，兼容旧读取方）

消费方（字段契约来自它们，改动需同步）：
    strategy/paper_tracker.py       date / regime_cash_ratio / codes（★带后缀，用于 daily_bar 等权收益）
    strategy/pool_layers.py         capital / regime_cash_ratio（防守档判断）
    deck/live_api.py (live_opp)     hold_plan（系统建议补位）、advice、n_passed
    deck/live_api.py (live_holdings) gate.ok / gate.reason（仓位闸门）
    validation/stress_same_source   _pitch_candidates / _latest_decisions（同源对拍）

同源原则（AGENTS.md）：
    候选 = 长线 Pitch(logs/pitch_v2*.json) + 短线科技(logs/tech_pitch*.json)，
    审批状态 = logs/deck_decisions_*.json 最近一条 action，
    与 Web 端 L2 决策卡片完全同源，不产生第二套推荐逻辑。

用法：
    python report/daily_signal.py            # 生成今日信号
    python report/daily_signal.py --dry-run  # 只打印不落盘
"""
import argparse
import glob
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

OUTPUT = BASE / "output"
LOGS = BASE / "logs"

DEFAULT_CAPITAL = 200000


# ------------------------------------------------------------------ 工具
def _latest(pattern_roots):
    """[(glob 模式, 目录)] → mtime 最新的文件路径（排除测试/归档残留）"""
    cands = []
    for pat, d in pattern_roots:
        cands += glob.glob(str(d / pat))
    cands = [c for c in cands
             if not any(t in os.path.basename(c) for t in ("stress", "_test", "done", "calib", "_old"))]
    if not cands:
        return None
    return Path(sorted(cands, key=lambda p: os.path.getmtime(p))[-1])


def _load(path):
    if not path:
        return None
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return None


def _cfg(path, default=None):
    try:
        from data.app_config import get
        return get(path, default)
    except Exception:
        return default


def _trade_date():
    """最新交易日：DailyCache（双库合并、含完整性门槛）优先，回退 bars.db 直查"""
    try:
        from data.cache import DailyCache
        d = DailyCache().latest_trade_date()
        if d:
            return str(d)[:10]
    except Exception:
        pass
    try:
        from data.cache import DEFAULT_DB
        from data.db import ro_connect
        con = ro_connect(str(DEFAULT_DB))
        row = con.execute("SELECT MAX(date) FROM daily_bar WHERE adjust='qfq'").fetchone()
        con.close()
        if row and row[0]:
            return str(row[0])[:10]
    except Exception:
        pass
    return datetime.now().strftime("%Y-%m-%d")


def _norm_code(c):
    """统一成 600519.SH 形态（paper_tracker 的 daily_bar 查询依赖后缀）"""
    c = str(c or "").strip().upper()
    if not c:
        return ""
    if "." in c:
        head, tail = c.split(".", 1)
        if head.isdigit():           # 600519.SH
            return f"{head}.{tail}"
        return f"{tail}.{head}"      # SH.600519 → 600519.SH
    if len(c) == 6 and c.isdigit():
        return c + (".SH" if c[0] in "69" else (".BJ" if c[0] in "48" else ".SZ"))
    return c


# ------------------------------------------------------------------ 数据装配
def _latest_decisions():
    """审批历史（最近一条 action 为最终状态）"""
    f = _latest([("deck_decisions_*.json", LOGS), ("deck_decisions.json", LOGS)])
    d = _load(f) or []
    return d if isinstance(d, list) else []


def _decision_state(decisions):
    """code → 最近一次 action"""
    st = {}
    for r in decisions:
        c = _norm_code(r.get("code"))
        if c:
            st[c] = {"action": r.get("action"), "ts": r.get("ts") or r.get("date")}
    return st


def _pitch_candidates(long_pool=None, tech_pool=None, decisions=None):
    """长线 Pitch + 短线科技 → 去重合并候选（长线优先）

    返回 [{code, name, otype, otype_name, score, track, state, source}]
    state = decisions 最近 action（buy/drop/undo/None）
    """
    if long_pool is None:
        long_pool = _load(_latest([("pitch_v2*.json", LOGS)])) or {}
    if tech_pool is None:
        tech_pool = _load(_latest([("tech_pitch_*.json", LOGS)])) or {}
    if decisions is None:
        decisions = _latest_decisions()
    state = _decision_state(decisions)

    seen, out = set(), []
    for o in (long_pool.get("pitch") or []):
        c = _norm_code(o.get("code"))
        if not c or c in seen:
            continue
        seen.add(c)
        out.append({
            "code": c, "name": o.get("name") or c,
            "otype": o.get("otype"), "otype_name": o.get("otype_name") or o.get("otype"),
            "score": o.get("score"), "track": "价值", "source": "pitch_v2",
            "risk_level": o.get("risk_level"), "stop_plan": o.get("stop_plan"),
            "state": (state.get(c) or {}).get("action"),
        })
    for e in (tech_pool.get("entries") or []):
        c = _norm_code(e.get("code"))
        if not c or c in seen:
            continue
        seen.add(c)
        out.append({
            "code": c, "name": e.get("name") or c,
            "otype": e.get("otype") or "tech_sentiment",
            "otype_name": e.get("otype_name") or "短线情绪",
            "score": e.get("score"), "track": "科技", "source": "tech_pitch",
            "risk_level": e.get("risk_level"), "stop_plan": e.get("stop_plan"),
            "state": (state.get(c) or {}).get("action"),
        })
    return out


def _sell_breached(c) -> bool:
    """★P0（2026-12-14 全站走查 #05/#07）：买入条件 ≠ 卖出条件互斥校验。
    个股若已满足其类型的任一卖出条件（如质量折价「质量破位 ROE<10%」），
    不得进入买入清单——否则"买入即触发卖出"（宝地矿业 ROE 5% 却给 95 分）。
    命中时在候选上写 sell_breached 供前端标红。返回 True = 排除。"""
    if (c.get("otype") or "") != "quality_gap":
        return False
    code = c.get("code", "")
    if not code:
        return False
    try:
        import sqlite3 as _sq
        _con = _sq.connect(f"file:{BASE}/data/cache/finance_ts.db?mode=ro&immutable=1",
                           uri=True, timeout=3)
        _r = _con.execute(
            "SELECT n_income, total_hldr_eqy_exc_min_int FROM financials_ts "
            "WHERE code=? AND ann_date IS NOT NULL AND ann_date != '' "
            "ORDER BY ann_date DESC LIMIT 1", (code,)).fetchone()
        _con.close()
        if _r and _r[0] is not None and _r[1] and float(_r[1]) > 0:
            _roe = float(_r[0]) / float(_r[1])
            if _roe < 0.10:
                c["sell_breached"] = {
                    "rule": "质量破位（ROE<10%）", "roe": round(_roe, 4),
                    "detail": f"ROE {_roe:.1%} < 10%，买入即触发卖出条件（质量折价卖出规则）",
                }
                return True
    except Exception:
        pass
    return False


def _regime_avoided(c, fit_map) -> bool:
    """★P1（2026-12-14 全站走查 #02/#04）：regime_fit 与实际推荐对齐。
    适配表标「- / --」的类型（防守环境 revalue/tech_sentiment 回避）不得进入买入清单，
    否则适配表说回避、买入清单照推，两套并存。命中时写 regime_avoid 供前端标红。"""
    otype = c.get("otype") or ""
    if not otype or not isinstance(fit_map, dict):
        return False
    fit = fit_map.get(otype)
    if fit in ("-", "--"):
        c["regime_avoid"] = {
            "otype": otype, "fit": fit,
            "detail": f"regime_fit 将 {otype} 标为「{fit}」回避，已从买入清单剔除",
        }
        return True
    return False


def _regime_cash(regime_doc, timing):
    """现金比例：月度档位 pos → 现金 1-pos；缺失时按择时分数映射（保守）"""
    pos = None
    if isinstance(regime_doc, dict) and regime_doc:
        try:
            ym = sorted(regime_doc)[-1]
            pos = float((regime_doc[ym] or {}).get("pos"))
        except Exception:
            pos = None
    if pos is not None:
        return max(0.0, min(1.0, 1.0 - pos)), f"月度档位 pos={pos:.0%}"
    score = (timing or {}).get("score")
    if isinstance(score, (int, float)):
        if score >= 70:
            cash = 0.2
        elif score >= 60:
            cash = 0.4
        elif score >= _cfg("risk.defensive_score_min", 40):
            cash = 0.6
        elif score >= 20:
            cash = 0.8
        else:
            cash = 1.0
        return cash, f"择时分 {score:.1f} 映射（无月度档位）"
    return 0.5, "无择时/档位数据，默认半仓"


# ------------------------------------------------------------------ 主流程
def generate(dry_run=False):
    t0 = time.time()
    date = _trade_date()

    f_pitch = _latest([("pitch_v2*.json", LOGS)])
    f_tech = _latest([("tech_pitch_*.json", LOGS)])
    f_pool = _latest([("opp_pool_*.json", LOGS), ("opportunity_pool.json", LOGS)])
    f_timing = _latest([("timing_system_*.json", OUTPUT), ("timing_system.json", OUTPUT)])
    f_regime = _latest([("dynamic_regime*.json", OUTPUT)])

    long_pool = _load(f_pitch) or {}
    tech_pool = _load(f_tech) or {}
    pool = _load(f_pool) or {}
    timing = _load(f_timing) or {}
    regime = _load(f_regime) or {}
    decisions = _latest_decisions()

    cands = _pitch_candidates(long_pool, tech_pool, decisions)
    # 已被 drop / undo 的代码不进决策池（与审批同源）
    active = [c for c in cands if c.get("state") not in ("drop", "undo")]
    # ★P0（2026-12-14 全站走查）：买入条件≠卖出条件互斥——已满足卖出条件的标的不进买入清单
    active = [c for c in active if not _sell_breached(c)]
    # ★P1（2026-12-14 全站走查）：regime_fit 与实际推荐对齐——适配表标 -/-- 的类型不进买入清单
    _fit_map = ((timing or {}).get("regime_fit") or {}).get("map") or {}
    if _fit_map:
        active = [c for c in active if not _regime_avoided(c, _fit_map)]

    cash, cash_note = _regime_cash(regime, timing)
    score = timing.get("score")
    thr = float(_cfg("risk.defensive_score_min", 40) or 40)
    # ★P0-1（2026-12-13）：仓位闸门与现金比例收敛——regime.pos≤0(exit) 时 gate 必须关，
    #   不能一边"现金 100%"一边放行候选（原只认择时分，exit 信号对闸门零作用）。
    _regime_pos_val = None
    _regime_level_val = None
    if isinstance(regime, dict) and regime:
        try:
            _rl = sorted(regime)[-1]
            _regime_pos_val = float((regime.get(_rl) or {}).get("pos"))
            _regime_level_val = (regime.get(_rl) or {}).get("level")
        except Exception:
            pass
    regime_blocked = _regime_pos_val is not None and _regime_pos_val <= 0
    gate_ok = not (isinstance(score, (int, float)) and score < thr) and not regime_blocked
    if regime_blocked:
        gate_reason = (f"市场状态 {_regime_level_val or 'exit'}（月度档位 pos={_regime_pos_val:.0%}，现金 100%）——"
                       f"暂停新开仓（与「不适合买入」同权）")
    else:
        gate_reason = (
            f"择时 {timing.get('level', '—')}（{score if score is not None else '—'} 分）"
            + ("" if gate_ok else f" —— 低于防御阈值 {thr:.0f}，暂停新开仓（revalue/tech_sentiment 硬拒绝）")
        )

    n_passed = pool.get("n")
    if n_passed is None:
        n_passed = len(pool.get("opportunities") or [])

    # ★P0（2026-12-14 全站走查 #02）：gate 是闸门不是告警——gate 关闭时必须阻断下游，
    #   不能一边「暂停新开仓」一边给出买入计划（此前 hold_plan 无条件用 active 全量生成）。
    #   同时按用户纪律「持股 ≤5」截断（契约 MAX_POSITIONS），gate 关闭时买入清单为空。
    try:
        from strategy.portfolio import MAX_POSITIONS as _MAX_POS
    except Exception:
        _MAX_POS = 5
    _active_plan = active[:_MAX_POS] if gate_ok else []

    hold_plan = [{
        "code": c["code"], "name": c["name"], "otype": c["otype"],
        "otype_name": c["otype_name"], "score": c["score"], "track": c["track"],
        "risk_level": c.get("risk_level"),
        "note": f"{c['track']}·{c.get('otype_name') or c.get('otype') or '候选'}",
    } for c in _active_plan]

    _vt = sum(1 for c in _active_plan if c["track"] == "价值")
    _tc = sum(1 for c in _active_plan if c["track"] == "科技")

    payload = {
        "ok": True,
        "date": date,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "capital": int(_cfg("pools.capital", DEFAULT_CAPITAL) or DEFAULT_CAPITAL),
        # ---- 仓位闸门 ----
        "timing": {"level": timing.get("level"), "score": score},
        "gate": {"ok": gate_ok, "score_min": thr, "reason": gate_reason},
        "regime": {"pos": None if not regime else (regime.get(sorted(regime)[-1]) or {}).get("pos"),
                   "level": None if not regime else (regime.get(sorted(regime)[-1]) or {}).get("level")},
        "regime_cash_ratio": round(cash, 3),
        "regime_cash_note": cash_note,
        # ---- 决策池（与 Web L2 决策卡片同源）----
        "n_passed": n_passed,
        "n_signals": len(_active_plan),
        "n_candidates": len(active),   # ★候选全量（仅供溯源），不用于下单
        "max_positions": _MAX_POS,
        "hold_blocked": not gate_ok,   # ★gate 关闭时买入计划已阻断
        "codes": [c["code"] for c in _active_plan],
        "hold_plan": hold_plan,
        "candidates": cands,
        "by_track": {"价值": _vt, "科技": _tc},
        "advice": ((f"{gate_reason}；现金 {cash:.0%}；已暂停，买入清单为空（gate 关闭）")
                   if not gate_ok else
                   (f"{gate_reason}；现金 {cash:.0%}；候选 {len(active)} 只，按持股上限 ≤{_MAX_POS} 取前 "
                    f"{len(_active_plan)} 只（价值 {_vt} / 科技 {_tc}）")),
        # ---- 溯源（同源对拍用）----
        "sources": {
            "pitch_v2": f_pitch.name if f_pitch else None,
            "tech_pitch": f_tech.name if f_tech else None,
            "opp_pool": f_pool.name if f_pool else None,
            "timing": f_timing.name if f_timing else None,
            "regime": f_regime.name if f_regime else None,
            "decisions": f"{len(decisions)} 条",
        },
        "elapsed_s": round(time.time() - t0, 2),
    }

    print(f"=== 每日信号 {date} ===")
    print(f"  闸门: {'放行' if gate_ok else '暂停'} · {gate_reason}")
    print(f"  现金比例: {cash:.0%}（{cash_note}）")
    print(f"  硬过滤通过 {n_passed} 只 → 候选 {len(active)} 只 → 买入清单 {len(_active_plan)} 只"
          f"（价值 {payload['by_track']['价值']} / 科技 {payload['by_track']['科技']}）")
    for c in _active_plan[:10]:
        print(f"    {c['code']} {c['name']:8s} [{c['track']}·{c.get('otype_name') or ''}] score={c.get('score')}")
    if not f_pitch and not f_tech:
        print("  ⚠ 无 pitch/tech 候选文件——先跑 scan.py --pitch 与 pitch_v2")

    if dry_run:
        print("  [dry-run] 未落盘")
        return payload

    OUTPUT.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    dst = OUTPUT / f"daily_signal_{ts}.json"
    dst.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    # 固定名副本（兼容 strategy/pool_layers.py 等固定名读取方）
    try:
        (OUTPUT / "daily_signal.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception as e:
        print(f"  ⚠ 固定名副本写入失败（不影响时间戳版）: {str(e)[:60]}")
    print(f"  → {dst.relative_to(BASE)}")
    return payload


def main():
    ap = argparse.ArgumentParser(description="每日信号（决策池 + 仓位闸门）")
    ap.add_argument("--dry-run", action="store_true", help="只打印不落盘")
    a = ap.parse_args()
    r = generate(dry_run=a.dry_run)
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
