---
name: data-contract-guard
description: 数据契约守护与运行时数据断链诊断。当系统出现"择时状态冻结/回测退化满仓/基准0行/ST过滤失效/选股混入ST/最新交易日数据异常"等运行时数据层故障，或需要核对指数代码格式契约（SH.000300 前缀 vs 000300.SH 后缀）、ST 覆盖率契约（最新日 is_st=1 ≥50）时使用。提供 data/data_contract_guard.py 的自检自愈方法 + 两类经典断链的根因/症状/修复/防复发完整剧本。
whenToUse: 用户提到数据契约、数据断链、择时不动、择时冻结、回测和满仓一样、基准0行、ST过滤失效、ST丢失、is_st、指数代码格式、SH.000300、数据自愈、迁移后数据异常、运行体检发现问题。
metadata:
  version: v1.0
  created: 2026-12-13
  scope: canslim-quant（主系统）
---

# 数据契约守护与运行时断链诊断（v1.0）

> 用途：①定义数据层两条**必须守护的契约**（指数代码格式 + ST 覆盖率）；②给出两条经典
> "运行时数据断链"的完整诊断剧本（根因 → 症状 → 修复 → 防复发），让 AI 一眼认出并修好，
> 而不是把症状误判为"策略失效"。

---

## 一、数据契约（唯一真源，违反即故障）

### 契约 1：指数代码格式
| 项 | 值 |
|---|---|
| 沪深300 指数代码 | **`SH.000300`**（前缀格式） |
| adjust | `none`（不复权） |
| 数据位置 | bars.db 的 daily_bar 表 |
| 写入契约方 | `data/build_index_bars.py`（akshare 补指数） |
| 消费端 | `data/traffic_light.py`、`strategy/pitch_v2.py`、`strategy/pitch.py`、`data/check_consistency.py` 等 **20+ 处** |

⚠️ **极易踩的坑**：个股代码契约是 `600519.SH`（**后缀**，`data/cache.py` 头部声明），
而指数代码契约是 `SH.000300`（**前缀**）。迁移/批量导入时若用 Tushare 标准格式
`000300.SH` 写指数，消费端查询 `SH.000300` 全部落空 —— **不报错，静默失效**。

### 契约 2：ST 覆盖率
| 项 | 值 |
|---|---|
| 检查点 | 最新交易日 daily_bar（adjust=qfq）`is_st=1` 数量 |
| 下限 | **≥ 50**（正常 A 股约 190~200 只） |
| 违反含义 | 最新日 ST 标记整批丢失 → 选股脚本按「最新日 is_st=1 剔除 ST」失效 |

---

## 二、经典断链 ①：择时状态冻结（指数代码漂移）

### 症状（看到这些 = 立刻怀疑本问题）
- `output/traffic_light.json` 的 `asof` 停留在很久以前（如 2018-12-31），而当前已是 2026
- `hs300` 点位与真实指数严重不符（如 3010 vs 真实 4016）
- 择时回测"与满仓完全相同"（年化/回撤/夏普三项完全一致，择时零作用）
- `data/check_consistency.py` 报「基准数据 SH.000300 0 行」

### 根因
bars.db 里指数被存成 `000300.SH`（后缀），消费代码查 `SH.000300`（前缀）→ 空结果。

### 修复（一条命令，幂等）
```bash
python3 data/data_contract_guard.py --fix
# 或只读诊断：
python3 data/data_contract_guard.py --json
```

### 修复后验证（效果应显著）
- `asof` 回到最新交易日、`hs300` 回到真实点位
- 择时回测恢复区分度：夏普应从"=满仓"变为明显高于满仓（如 0.73 vs 0.57），回撤收窄
- 一致性检查「基准数据」从 0 行变 6049 行

---

## 三、经典断链 ②：ST 过滤失效（最新日 ST 整批丢失）

### 症状
- `check_consistency.py` 报「is_st 覆盖率 最新日 is_st=1 0 只（正常 ~200；<50=丢列异常）」
- 前一日（-1 交易日）is_st=1 有 ~190 只，最新日突然变 0

### 根因
最新交易日数据批量导入时绕过了日更脚本（`incremental_daily_tushare.py` 已有 #136 治本：
daily_basic 优先、失败继承最近 ST），is_st 被写成全 0。

### 修复
```bash
python3 data/data_contract_guard.py --fix   # 用前一日 ST 状态前向回填
```
保护逻辑：仅当前一日 is_st ≥ 50 时才回填（避免在"本身无 ST"时盲目造假）。

---

## 四、守护脚本用法速查

```bash
# 只读诊断（默认）
python3 data/data_contract_guard.py
# 只读 + JSON 输出（机器可读，供监控消费）
python3 data/data_contract_guard.py --json
# 检查 + 自动修复（幂等）
python3 data/data_contract_guard.py --fix
```
- 已挂载到 `deploy/publish_entry.sh` 启动链，每次发布启动前秒级自检自愈
- 修复日志：`/tmp/dsh/contract_guard.log`
- 契约常量集中在脚本头部（`INDEX_CONTRACT` / `INDEX_MIGRATED` / `ST_MIN_COUNT`），改契约改这一处

---

## 五、诊断原则（写给 AI）

1. **先看数据层，再怀疑策略层**：择时/选股"异常"时，优先用 `--json` 跑守护脚本 +
   `data/check_consistency.py`，多数"策略失效"实为数据断链。
2. **症状特征识别**：
   - "回测=满仓/择时零作用/基准0行/状态冻结在旧日期" → 指数代码漂移（契约1）
   - "ST 混入候选/最新日 is_st=0" → ST 丢列（契约2）
3. **修复后必验证**：跑 `data/traffic_light.py` 看 asof/hs300 是否回正；跑
   `check_consistency.py` 看不一致项是否减少。
4. **防复发**：迁移/批量导入数据后，第一时间跑一次 `--fix`；新增读指数的代码，
   必须用 `SH.000300` 前缀格式（与 build_index_bars.py 同契约）。

---

## 参考
- 守护脚本：`canslim-quant/data/data_contract_guard.py`
- 指数写入契约：`canslim-quant/data/build_index_bars.py`
- 择时消费端：`canslim-quant/data/traffic_light.py`、`strategy/pitch_v2.py`、`strategy/pitch.py`
- ST 治本：`canslim-quant/data/incremental_daily_tushare.py`（#136 daily_basic 回退继承）
- 一致性检查：`canslim-quant/data/check_consistency.py`
