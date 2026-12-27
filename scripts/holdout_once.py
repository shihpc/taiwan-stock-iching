#!/usr/bin/env python3
"""選多空名單的保留段驗證（**只能用一次**；方法、門檻與後果先登錄於 `docs/P4-PREVIEW.md` §37，本檔照抄不另訂）。

    python3 scripts/holdout_once.py --cache-dir cache --root .        # 在 Hetzner 由 scripts/hetzner_holdout.sh 呼叫

只讀 `cache/{scores,prices,chips}.db`，不連網、不需 token、不寫庫。結果寫 `<cache>/holdout/result.json`＋`report.txt`。

## 順序（前一步不過就停，保留段的報酬不會被算出來）

1. 結果檔已存在 → rc 4，不重算（保留段只用一次）。
2. **彩排**：同一套程式先跑驗證段（2023-07～2024-12，早已用過）。短線兩格的 IC 要和 `runs/backtest/refresh-2026-10-09/valid_2026-10-09.json`
   相差 ≤ `REHEARSAL_TOL`，且兩方向短線名單在 ≥ `MIN_LIST_DAY_SHARE` 的合格日非空；不符 rc 2。
3. **保留段只看名單、不看報酬**：計分日數＝日曆日數、每日 6 個大盤列齊、短線名單非空比例同上；不符 rc 2。
4. 算報酬、寫結果檔。

## 名單怎麼重建

與每日班 `scripts/build_pick.py` 呼叫**同一批** `iching.pick` 純函式、同一份 `data/pick/t0.json`；輸入改由回補 DB 供給。
做不到的只有交易限制（處置、停牌、停券等沒有歷史資料）：一律視為無旗標，做空兩級（資格已確認／研究）合併計算。
`tests/test_holdout_once.py` 以 repo 內真實原料包核對：同一天、同樣拿掉交易限制與融券時，與 `build_pick.build()` 的名單逐檔相同。

## 報酬與統計

列與報酬由 `export_dataset`（T+1 開盤進、T+1+h 收盤出、後復權）產生；purge／embargo／NW t／bootstrap 用 `iching.stats`；
登錄書 v2 對總分的六格由 `backtest_stats.run_cell` 原樣計算。本檔不重寫任何統計式。

rc：0 完成／2 中止／4 已經用過。
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import math
import sys
import time
from pathlib import Path
from typing import Any, Mapping

import numpy as np

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "scripts"))

import backtest_stats as BS  # noqa: E402
import export_dataset as EXP  # noqa: E402
from export_scores import resolve_data_version  # noqa: E402
from iching import config as C  # noqa: E402
from iching import feed as F  # noqa: E402
from iching import pick as P  # noqa: E402
from iching.adjust import factor_at  # noqa: E402
from iching.score.assemble import MARKET_STOCK_ID  # noqa: E402
from iching.score.params import Rules  # noqa: E402
from iching.scores_io import ScoreStore  # noqa: E402
from iching.stats import boot, verdict, windows  # noqa: E402
from iching.stats.constants import EMBARGO_DAYS, H_BY_HORIZON, T_MIN  # noqa: E402

SCHEMA = 1
RULE = "holdout-v1"
HOLDOUT = C.SEGMENTS["holdout"]
REHEARSAL = "valid"
REHEARSAL_REF = "runs/backtest/refresh-2026-10-09/valid_2026-10-09.json"
PEER_REFS = ("runs/backtest/refresh-2026-10-09/train_2026-10-09.json", REHEARSAL_REF)
REHEARSAL_TOL = 0.002
MIN_LIST_DAY_SHARE = 0.60
MIN_LIST_DAYS = 60                     # §24.7：至少 60 個名單日才下判讀
PRIMARY_HORIZON = "short"              # 主要檢定＝短線 10 日；波段／中期區塊不足 8，只列數字
HIST_N = 250                           # ＝build_pick.HIST_N（融資 P_hist 視窗）
FIELDS = ("open", "high", "low", "close", "amount", "volume", "margin", "short")
PRICE_SQL = ("open", "max", "min", "close", "Trading_money", "Trading_Volume")
MARGIN_TABLE, F_MARGIN, F_SHORT = "raw_margin", "MarginPurchaseTodayBalance", "ShortSaleTodayBalance"
K_MULTI = 216                          # 登錄書 §1.5
RC_DONE, RC_ABORT, RC_USED = 0, 2, 4


class HoldoutError(RuntimeError):
    pass


def need(cond: bool, what: str) -> None:
    if not cond:
        raise HoldoutError(what)


def num(x: Any) -> float | None:
    if x is None or isinstance(x, bool):
        return None
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


# ---------------------------------------------------------------------------
# 輸入
class Panel:
    """個股逐日原始值：{代號: array(8, n)}，欄序 `FIELDS`，n＝日曆位置 [lo, hi)。缺列 NaN；開高低收 ≤0 視為缺（同 build_pick.load_series）。"""

    def __init__(self, cal: list[str], lo: int, hi: int) -> None:
        self.cal, self.lo, self.hi = cal, lo, hi
        self.data: dict[str, np.ndarray] = {}
        self.pos = {cal[i]: i - lo for i in range(lo, hi)}
        self.has_short = False
        self.d2_checked = self.no_margin = 0       # 個股日數：有融券值（D2 查得到）／當日沒有融資值

    def put(self, sid: str, date: str, field: str, v: Any) -> None:
        p, f = self.pos.get(date), num(v)
        if p is None or f is None or (field in FIELDS[:4] and f <= 0):
            return
        a = self.data.get(sid)
        if a is None:
            a = self.data[sid] = np.full((len(FIELDS), self.hi - self.lo), np.nan)
        a[FIELDS.index(field), p] = f

    def window(self, sid: str, t: int) -> dict[str, np.ndarray]:
        """最近 HIST_N 個交易日（含 T；日曆不足時較短）。"""
        a = self.data.get(sid)
        s0, s1 = max(0, t - self.lo - HIST_N + 1), t - self.lo + 1
        if a is None:
            a = np.full((len(FIELDS), self.hi - self.lo), np.nan)
        return {f: a[i, s0:s1] for i, f in enumerate(FIELDS)}


def load_panel(cache: Path, dv: str, cal: list[str], p0: int, p1: int, sids: set[str]) -> Panel:
    pan = Panel(cal, max(0, p0 - HIST_N), p1)
    d0, d1 = cal[pan.lo], cal[p1 - 1]
    px = F.open_ro(cache / "prices.db")
    try:
        F.require(px, F.PRICE_TABLE, {"stock_id", "date", *PRICE_SQL})
        cols = ", ".join(f'"{c}"' for c in PRICE_SQL)
        for r in px.execute(f'SELECT stock_id, date, {cols} FROM "{F.PRICE_TABLE}" WHERE data_version=? AND date>=? AND date<=?', (dv, d0, d1)):
            if str(r[0]) in sids:
                for f, v in zip(FIELDS[:6], r[2:]):
                    pan.put(str(r[0]), str(r[1]), f, v)
    finally:
        px.close()
    ch = F.open_ro(cache / "chips.db")
    try:
        have = F.require(ch, MARGIN_TABLE, {"stock_id", "date", F_MARGIN})
        pan.has_short = F_SHORT in have
        q = f'SELECT stock_id, date, "{F_MARGIN}"{f", {F_SHORT}" if pan.has_short else ""} FROM "{MARGIN_TABLE}" WHERE data_version=? AND date>=? AND date<=?'
        for r in ch.execute(q, (dv, d0, d1)):
            if str(r[0]) in sids:
                for f, v in zip(FIELDS[6:], r[2:]):
                    pan.put(str(r[0]), str(r[1]), f, v)
    finally:
        ch.close()
    return pan


def load_scores(store: ScoreStore, dv: str, f0: str, f1: str) -> tuple[dict, dict]:
    """({日期: {(市場, 期間): flags}}, {日期: {代號: {"mk", "h": {期間: (base_score, short_raw)}}}})；只收排名池內個股。"""
    flags: dict[str, dict] = {}
    rows: dict[str, dict] = {}
    base = ("FROM scores s JOIN versions v ON v.version_id = s.version_id WHERE v.data_version=? AND s.date>=? AND s.date<=? ")
    for d, m, hz, fl in store.conn.execute(f"SELECT s.date, s.market, s.horizon, s.flags {base} AND s.stock_id=?", (dv, f0, f1, MARKET_STOCK_ID)):
        flags.setdefault(str(d), {})[(m, hz)] = json.loads(fl) if isinstance(fl, str) else {}
    ln = ", ".join(f"s.line_{k}, s.line_{k}_unknown" for k in (2, 3, 4, 5))
    for r in store.conn.execute(f"SELECT s.date, s.market, s.horizon, s.stock_id, s.base_score, {ln} {base} AND s.stock_id<>? AND s.in_rank_pool=1",
                                (dv, f0, f1, MARKET_STOCK_ID)):
        d, m, hz, sid = str(r[0]), r[1], r[2], str(r[3])
        lines = {k: (None if r[6 + 2 * i] == 1 else r[5 + 2 * i]) for i, k in enumerate((2, 3, 4, 5))}
        s = rows.setdefault(d, {}).setdefault(sid, {"mk": m, "h": {}})
        need(s["mk"] == m, f"{d} {sid} 市場不一致")
        s["h"][hz] = (num(r[4]), P.short_raw(lines, hz))
    return flags, rows


# ---------------------------------------------------------------------------
# 名單（與 build_pick.build 同一批純函式、同一順序）
def day_lists(t: int, pan: Panel, factors: Mapping[str, tuple], flags: Mapping[tuple, dict], stocks: Mapping[str, dict],
              t0: Mapping[str, Any], rules: Rules, use_short: bool = True) -> dict[tuple[str, str], dict[str, list[str]]]:
    T = pan.cal[t]
    dates = pan.cal[max(pan.lo, t - HIST_N + 1):t + 1]
    eff = P.limit_effect(None, T)
    per: dict[str, dict[str, Any]] = {}
    for sid, s in stocks.items():
        w = pan.window(sid, t)
        fac = factors.get(sid)
        k = np.ones(len(dates)) if fac is None else np.asarray([factor_at(d, fac[0], fac[1]) for d in dates], dtype=float)
        o, h, lo, c = (w[f] * k for f in ("open", "high", "low", "close"))
        exs = set(fac[0]) if fac else set()
        rm = P.risk_metrics(o, h, lo, c, np.asarray([d in exs for d in dates]), rules.atr_method)
        m, sh = num(w["margin"][-1]), num(w["short"][-1])
        checked = use_short and pan.has_short and sh is not None
        ratio = 100.0 * sh / m if checked and sh is not None and m is not None and m > 0 else None
        pan.d2_checked += checked
        pan.no_margin += m is None
        ded = P.deductions(P.ret_n(c), ratio, checked, num(c[-1]), P.ma_last(c), P.margin_phist(w["margin"], rules))
        per[sid] = {"mk": s["mk"], "rm": rm, "ded": ded, "liq": P.liquidity(w["amount"], w["volume"])["ok"], "h": s["h"]}
    vthr = {m: P.v_threshold(p["rm"]["v"] for p in per.values() if p["mk"] == m) for m in P.MARKETS}
    grade = {sid: {d: P.risk_grade(p["rm"], vthr[p["mk"]], d)[0] for d in P.DIRECTIONS} for sid, p in per.items()}
    out = {}
    for m in P.MARKETS:
        for hz in P.HORIZONS:
            fl = flags[(m, hz)]
            st, bd = fl.get("basic_state"), fl.get("by_direction") or {}
            n = {d: P.cut_n(P.n0(st, d), num((bd.get(d) or {}).get("quota_multiplier"))) for d in P.DIRECTIONS}
            thr = {d: P.threshold_from_t0(t0, m, hz, st, d, num((bd.get(d) or {}).get("threshold_shift_deciles"))) for d in P.DIRECTIONS}
            g = {sid: {"bs": p["h"][hz][0], "sraw": p["h"][hz][1], "sfin": P.short_final(p["h"][hz][1], p["ded"]["pts"]),
                       "liq_ok": p["liq"], "grade": grade[sid], "lim": eff, "confirmed": False, "lim_unchecked": True}
                 for sid, p in per.items() if p["mk"] == m and hz in p["h"]}
            b = P.grade_block(state=st, n_long=n["long"], n_short=n["short"], t_long=thr["long"], t_short=thr["short"], stocks=g)
            out[(m, hz)] = {"long": b["long"], "short": b["short_confirmed"] + b["short_research"]}
    return out


def segment_lists(cache: Path, store: ScoreStore, dv: str, cal: list[str], seg: tuple[str, str], t0: dict, label: str) -> dict:
    p0, p1 = windows.segment_bounds(cal, *seg)
    flags, rows = load_scores(store, dv, *seg)
    days = cal[p0:p1]
    miss = [d for d in days if d not in flags or d not in rows]
    need(not miss, f"{label}：{len(miss)} 個交易日沒有分數（{miss[:3]}…）")
    bad = [d for d in days if len(flags[d]) != 6 or any(not (f.get("by_direction") or {}).get(x) for f in flags[d].values() for x in P.DIRECTIONS)]
    need(not bad, f"{label}：{len(bad)} 日的大盤列不齊或沒有門檻位移／名額乘數（{bad[:3]}…）")
    pan = load_panel(cache, dv, cal, p0, p1, {s for r in rows.values() for s in r})
    px = F.open_ro(cache / "prices.db")
    try:
        factors, _ = F.load_factors(px, dv)
    finally:
        px.close()
    rules, out = Rules(), {}
    for i in range(p0, p1):
        out[i] = day_lists(i, pan, factors, flags[cal[i]], rows[cal[i]], t0, rules)
        if (i - p0) % 100 == 0:
            print(f"  {label} 名單 {cal[i]}（{i - p0 + 1}/{p1 - p0}）", flush=True)
    share = {}
    elig = [i for i in range(p0, p1) if windows.eval_mask(i, p0, p1, H_BY_HORIZON[PRIMARY_HORIZON], EMBARGO_DAYS)]
    for d in P.DIRECTIONS:
        share[d] = sum(any(out[i][(m, PRIMARY_HORIZON)][d] for m in P.MARKETS) for i in elig) / len(elig)
        need(share[d] >= MIN_LIST_DAY_SHARE, f"{label}：短線{d} 名單只有 {share[d]:.0%} 的合格日非空（需 ≥{MIN_LIST_DAY_SHARE:.0%}）")
    return {"lists": out, "bounds": (p0, p1), "nonempty_share": share, "short_ratio": {"column": pan.has_short, "checked": pan.d2_checked, "no_margin": pan.no_margin}}


# ---------------------------------------------------------------------------
# 報酬與檢定
def export_segment(cache: Path, work: Path, calendar: Path, dv: str, name: str, seg: tuple[str, str]) -> Path:
    """呼叫 export_dataset 產出該段三檔（放 cache，不進 git）；只在本函式期間把段別常數換成這一段。"""
    out = work / name
    saved = dict(EXP.SEGMENTS)
    EXP.SEGMENTS.clear()
    EXP.SEGMENTS[name] = seg
    try:
        rc = EXP.run(argparse.Namespace(cache_dir=str(cache), out=str(out), calendar=str(calendar), segment=name, data_version=dv, force=True))
    finally:
        EXP.SEGMENTS.clear()
        EXP.SEGMENTS.update(saved)
    need(rc == 0, f"export_dataset {name} rc={rc}")
    return out / EXP.OUT_DIR


def registered_cells(data_dir: Path, name: str, cal: list[str], bounds: tuple[int, int], rank_table: Path) -> list[dict]:
    """登錄書 v2 對總分的六格（backtest_stats 原樣）。"""
    man = json.loads((data_dir / EXP.MANIFEST).read_text(encoding="utf-8"))
    files = BS.check_manifest(man, data_dir, name)
    rt = BS.check_rank_table(rank_table)
    pos = {d: i for i, d in enumerate(cal)}
    role = dict(BS.YEAR_ROLE)
    BS.YEAR_ROLE.setdefault(name, "保留段")
    try:
        cells = []
        for hz in P.HORIZONS:
            fn = EXP.file_name(name, hz)
            arrs = BS.load_file(data_dir / fn, files[fn]["n_rows"], files[fn]["sha256"], pos, None)
            BS.check_file_counts(arrs, files[fn]["manifest"], fn)
            cells += [BS.run_cell(arrs, m, hz, name, cal, bounds, rt["rows"]) for m in P.MARKETS]
        return cells
    finally:
        BS.YEAR_ROLE.clear()
        BS.YEAR_ROLE.update(role)


def finalize_registered(cells: list[dict], peers: list[dict]) -> None:
    """登錄書 §1.4：主要 AND 次要 AND 穩健；三段同號＝訓練、驗證、保留的 IC 同號。區塊 <8 一律證據不足。"""
    ref = [{(c["market"], c["horizon"]): c["ic"]["ic_mean"] for c in p["cells"]} for p in peers]
    for c in cells:
        sg = {np.sign(c["ic"]["ic_mean"])} | {np.sign(r[(c["market"], c["horizon"])]) for r in ref}
        same = len(sg) == 1 and 0 not in sg
        rb, s2 = c["robust"], c["secondary2"]
        rb["segments_same_sign"] = bool(same)
        c["verdict"] = verdict.verdict(c["window"]["n_blocks_t5"], c["ic"]["ic_mean"], c["ic"]["nw_t_h"], c["secondary1"]["pos_share"],
                                       s2["excess_mean"], *s2["boot_ci"], same, rb["years_same_sign"], rb["cost_flips"])


def read_returns(path: Path, pos: Mapping[str, int]) -> dict[int, dict[str, dict[str, float]]]:
    """{日曆位置: {市場: {代號: fwd_ret}}}：排名池內、非開盤漲停、有前向報酬的列（＝全池等權的母體）。"""
    out: dict[int, dict[str, dict[str, float]]] = {}
    with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
        for r in csv.DictReader(fh):
            if r["in_rank_pool"] == "1" and r["entry_limit_up"] != "1" and r["fwd_ret"]:
                out.setdefault(pos[r["date"]], {}).setdefault(r["market"], {})[r["stock_id"]] = float(r["fwd_ret"])
    return out


def list_test(lists: Mapping[int, dict], rets: Mapping[int, dict], hz: str, direction: str, bounds: tuple[int, int], cal: list[str]) -> dict[str, Any]:
    """一個（期間、方向）：每檔報酬 − 同市場全池等權 → 兩市場名單合併取當日平均 → 日序列檢定。做空以「輸給全池」為正。"""
    h, (p0, p1) = H_BY_HORIZON[hz], bounds
    side = 1.0 if direction == "long" else -1.0
    days, val, raw, n_names, dropped = [], [], [], 0, 0
    by_mk: dict[str, list[float]] = {m: [] for m in P.MARKETS}
    elig = [i for i in range(p0, p1) if windows.eval_mask(i, p0, p1, h, EMBARGO_DAYS)]
    for i in elig:
        ex, rw = [], []
        for m in P.MARKETS:
            pool = rets.get(i, {}).get(m, {})
            ids = lists[i][(m, hz)][direction]
            got = [pool[s] for s in ids if s in pool]
            dropped += len(ids) - len(got)
            if got:
                mu = sum(pool.values()) / len(pool)
                e = [side * (x - mu) for x in got]
                by_mk[m].append(sum(e) / len(e))
                ex += e
                rw += got
        if ex:
            days.append(i)
            val.append(sum(ex) / len(ex))
            raw.append(sum(rw) / len(rw))
            n_names += len(ex)
    n = len(val)
    out: dict[str, Any] = {"h": h, "days_eligible": len(elig), "days": n, "names": n_names, "names_dropped": dropped,
                           "n_blocks": boot.block_count(p1 - p0, h, EMBARGO_DAYS), "excess": None, "t": None, "t_2h": None, "boot_ci": None,
                           "halves": [None, None], "raw_return": None, "win_days": None, "by_market": {}, "first": None, "last": None}
    if n > 2 * h:
        k = n // 2
        out.update({"excess": float(np.mean(val)), "t": boot.nw_t(val, h), "t_2h": boot.nw_t(val, 2 * h), "boot_ci": list(boot.boot_ci(val, h)),
                    "halves": [float(np.mean(val[:k])), float(np.mean(val[k:]))], "raw_return": float(np.mean(raw)),
                    "win_days": float(np.mean([v > 0 for v in val])),
                    "by_market": {m: float(np.mean(v)) if v else None for m, v in by_mk.items()}, "first": cal[days[0]], "last": cal[days[-1]]})
    out["read"] = read_list(out)
    return out


def read_list(o: Mapping[str, Any]) -> str:
    """§37.3 門檻：pass／reverse／fail／insufficient。"""
    if boot.insufficient(o["n_blocks"]):
        return "insufficient"
    t, hv = o["t"], o["halves"]
    if o["days"] < MIN_LIST_DAYS or t is None or not math.isfinite(t) or None in hv:
        return "fail"
    if t >= T_MIN and min(hv) > 0:
        return "pass"
    if t <= -T_MIN and max(hv) < 0:
        return "reverse"
    return "fail"


def run_tests(seg: dict, data_dir: Path, name: str, cal: list[str]) -> dict[str, dict]:
    pos = {d: i for i, d in enumerate(cal)}
    out: dict[str, dict] = {}
    for hz in P.HORIZONS:
        rets = read_returns(data_dir / EXP.file_name(name, hz), pos)
        for d in P.DIRECTIONS:
            out[f"{hz}|{d}"] = list_test(seg["lists"], rets, hz, d, seg["bounds"], cal)
    return out


# ---------------------------------------------------------------------------
READ_TXT = {"pass": "過關", "fail": "沒過", "reverse": "顯著相反", "insufficient": "樣本不足（事先就知道）"}
HZ_TXT, DIR_TXT = {"short": "短線", "swing": "波段", "mid": "中期"}, {"long": "做多", "short": "做空"}


def pct(x: float | None) -> str:
    return "—" if x is None else f"{100 * x:+.2f}%"


def fnum(x: float | None) -> str:
    return "—" if x is None or not math.isfinite(x) else f"{x:.2f}"


def report(res: dict) -> str:
    L = [f"選多空保留段驗證 {RULE}  {res['holdout'][0]}～{res['holdout'][1]}  程式 {str(res['head'])[:7]}",
         "超額＝名單平均報酬減同市場排名池平均；做空以輸給池平均為正。未扣成本，沒有套用處置、停牌、停券等交易限制。", ""]
    for sec, title in (("lists", "保留段（正式結果）"), ("rehearsal_lists", "驗證段（彩排，早已看過的期間，只供對照）")):
        L.append(title)
        for k, o in res[sec].items():
            hz, d = k.split("|")
            tail = f"  → {READ_TXT[o['read']]}" if sec == "lists" else ""
            L.append(f"  {HZ_TXT[hz]}{DIR_TXT[d]} {o['h']:>2} 日  超額 {pct(o['excess'])}  t {fnum(o['t'])}（lag 2h：{fnum(o['t_2h'])}）  前半 {pct(o['halves'][0])}  後半 {pct(o['halves'][1])}"
                     f"  名單日 {o['days']}  檔次 {o['names']}{tail}")
        L.append("")
    L.append("登錄書 v2 對總分的判定（IC≥0.03 且 t≥2 等三類全過才採用）")
    for c in res["registered"]:
        L.append(f"  {c['market']} {HZ_TXT[c['horizon']]}  IC {c['ic']['ic_mean']:+.4f}  t {fnum(c['ic']['nw_t_h'])}  → {c['verdict']}")
    sr = res["short_ratio"]
    L += ["", f"揭露：登錄書 K＝{K_MULTI}，門檻是未經多重比較校正的名目值；權重候選②③與逐爻假說未評估，這段資料用過後也不再算。流動性門檻只用日均成交 0.3 億一個值。",
          f"融券扣分（D2）有資料可查的個股日 {sr['checked']}；沒有融資值的個股日 {sr['no_margin']}。第 {res['attempt']} 次走到算報酬這一步。",
          "", "=== 請把下面兩行貼回 ==="]
    for d in P.DIRECTIONS:
        o = res["lists"][f"{PRIMARY_HORIZON}|{d}"]
        L.append(f"HOLDOUT {DIR_TXT[d]}：{READ_TXT[o['read']]}｜超額 {pct(o['excess'])}｜t {fnum(o['t'])}｜前後半 {pct(o['halves'][0])}／{pct(o['halves'][1])}｜{o['days']} 日")
    return "\n".join(L) + "\n"


def mark_started(work: Path, root: Path) -> int:
    """算保留段報酬之前留下紀錄（第幾次走到這一步、用哪個程式）。中途當掉可以重跑，但次數會寫進結果檔。"""
    f = work / "started.json"
    log = json.loads(f.read_text(encoding="utf-8")) if f.exists() else []
    log.append({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "head": EXP.git_head(root),
                "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()})
    f.write_text(json.dumps(log, indent=1) + "\n", encoding="utf-8")
    return len(log)


def run(a: argparse.Namespace) -> int:
    root, cache = Path(a.root).resolve(), Path(a.cache_dir).resolve()
    work = cache / "holdout"
    result = work / "result.json"
    if result.exists():
        print(f"保留段已經用過，結果在 {result}；不重算。\n")
        txt = report(json.loads(result.read_text(encoding="utf-8")))
        (work / "report.txt").write_text(txt, encoding="utf-8")      # 由結果檔重寫：上次若停在寫報告之前也補得回來
        print(txt)
        return RC_USED
    t_start = time.monotonic()
    calendar = root / "data" / "calendar_tpe.json"
    cal = BS.load_calendar(calendar)
    rank_table = root / "data" / "rank_table.json"
    t0 = json.loads((root / "data" / "pick" / "t0.json").read_text(encoding="utf-8"))
    ref = json.loads((root / REHEARSAL_REF).read_text(encoding="utf-8"))
    peers = [json.loads((root / p).read_text(encoding="utf-8")) for p in PEER_REFS]
    store = ScoreStore(cache / "scores.db", readonly=True)
    try:
        dv = resolve_data_version(store, cache, a.data_version)
        sha, _ = EXP.check_params(store, dv)
        need(t0.get("params_sha") == sha, f"t0.json 的 params_sha {t0.get('params_sha')} ≠ scores.db {sha}")

        print("== 1 彩排（驗證段）", flush=True)
        vseg = EXP.SEGMENTS[REHEARSAL]
        vl = segment_lists(cache, store, dv, cal, vseg, t0, "驗證段")
        vdir = export_segment(cache, work, calendar, dv, REHEARSAL, vseg)
        vcells = registered_cells(vdir, REHEARSAL, cal, vl["bounds"], rank_table)
        want = {(c["market"], c["horizon"]): c["ic"]["ic_mean"] for c in ref["cells"]}
        diff = {f"{c['market']}|{c['horizon']}": c["ic"]["ic_mean"] - want[(c["market"], c["horizon"])] for c in vcells}
        print("  IC 與已登錄結果的差：" + "、".join(f"{k} {v:+.5f}" for k, v in diff.items()), flush=True)
        off = {k: v for k, v in diff.items() if k.endswith(f"|{PRIMARY_HORIZON}") and not abs(v) <= REHEARSAL_TOL}
        need(not off, f"彩排對不上已登錄的驗證段結果：{off}；保留段沒有動用")
        vtests = run_tests(vl, vdir, REHEARSAL, cal)

        print("== 2 保留段名單（還沒看報酬）", flush=True)
        hl = segment_lists(cache, store, dv, cal, HOLDOUT, t0, "保留段")
        print("== 3 保留段報酬與檢定", flush=True)
        attempt = mark_started(work, root)
        hdir = export_segment(cache, work, calendar, dv, "holdout", HOLDOUT)
        cells = registered_cells(hdir, "holdout", cal, hl["bounds"], rank_table)
        finalize_registered(cells, peers)
        tests = run_tests(hl, hdir, "holdout", cal)
    finally:
        store.close()
    p0, p1 = hl["bounds"]
    res = BS._jsonable({
        "schema": SCHEMA, "rule": RULE, "holdout": [cal[p0], cal[p1 - 1]], "head": EXP.git_head(root), "params_sha": sha, "data_version": dv,
        "t0_version": t0.get("version"), "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "short_ratio": hl["short_ratio"], "attempt": attempt, "nonempty_share": hl["nonempty_share"], "elapsed_sec": round(time.monotonic() - t_start, 1),
        "rehearsal_ic_diff": diff, "rehearsal_lists": vtests, "lists": tests, "registered": cells,
        "daily_lists": {cal[i]: {f"{m}|{hz}": v for (m, hz), v in d.items()} for i, d in hl["lists"].items()}})
    txt = report(res)
    tmp = result.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(res, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n", encoding="utf-8")
        tmp.replace(result)
    except OSError:
        tmp.unlink(missing_ok=True)                       # 不留半套結果
        raise
    # 鎖（結果檔）已落地，才有任何看得到數字的東西（報告、螢幕）
    (work / "report.txt").write_text(txt, encoding="utf-8")
    print("\n" + txt)
    return RC_DONE


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="選多空名單的保留段驗證（只能用一次；docs/P4-PREVIEW.md §37）")
    ap.add_argument("--cache-dir", default="cache")
    ap.add_argument("--root", default=".")
    ap.add_argument("--data-version")
    a = ap.parse_args(argv)
    try:
        return run(a)
    except Exception as e:  # noqa: BLE001 — 任何例外都中止、不留結果檔
        used = (Path(a.cache_dir) / "holdout" / "result.json").exists()
        print(f"!! 中止（{'結果檔已寫出，重跑同一行即可補印' if used else '沒有寫出結果'}）：{type(e).__name__}: {e}", file=sys.stderr)
        return RC_ABORT


if __name__ == "__main__":
    sys.exit(main())
