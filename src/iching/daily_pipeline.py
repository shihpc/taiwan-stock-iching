"""每日班**流程層**（D-2b）：`Fetcher` → 原料包／waiting → pool／factors／fundamentals／日曆增量 → `daily_core.run_offline`。
只讀寫 repo 內檔案；網路全在 `daily_fetch`，計分全在 `daily_core`。設計正本 `docs/P2-DAILY-PLAN.md` §7.4.1。

一次執行可補跑多日（狀態 `last_date` 之後的每個交易日；超過 `max_days` 只跑前 N 日、其餘留下次，summary 的 `remaining` 列出）；任一日核心資料未齊 → 寫
`runs/collect/<d>-waiting.json` 並停止（之後的日子不處理，rc 由呼叫端決定＝0）。全部產出由 workflow 一個 commit 收（原子性）。
**未齊時 `data/pool.json` 仍可能已改寫**（`update_pool` 在 `fetch_day` 之前，讓新入池檔當日即進原料包；pool 是全域檔、
下次一樣算得出，故不回滾）——waiting 那次 commit 可能含 pool.json＋waiting 檔兩者。

**新入池檔側檔（§7.7 甲）**：原料包寫完後 `daily_core.load_bundles` 一次載入全部持有包（偵測與重建共用），`fetch_entrants`
對候選（現行池內、首次出現晚於最舊包、無側檔）逐檔 5 次 API 抓 `[d − entrants_window, d − 1]` 寫 `data/entrants/<sid>.json.gz`；
失敗只記 warnings。`prune_bundles` 末尾刪 `to` 早於最舊持有包的側檔。

**us／fx 序列洞守門（§7.8.6）**：`prune_bundles` 之後、`status="ok"` 之前 `series_gaps` 逐日比對持有包 us／fx 聯集與日曆，
結果進 `summary["series_gaps"]`，有洞或整側為空只 `::warning::`——**不 raise、不改 rc、不改任何產出檔**。
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from . import bundle_io as B
from . import calendar as CAL
from . import daily_core as DC
from . import factor_sources as FS
from . import replay_state as RS
from .daily_fetch import DayFetch, Fetcher, pool_rows_from_info
from .fundamentals import NEEDED_TYPES
from .run_common import load_state

CALENDAR_US_FILE = "data/calendar_us.json"


class DailyPipelineError(RuntimeError):
    pass


def waiting_path(root: Path, d: str) -> Path:
    return Path(root) / B.BUNDLE_DIR / f"{d}-waiting.json"


def write_waiting(root: Path, d: str, missing: Sequence[str], *, now: dt.datetime | None = None) -> Path:
    now = now or dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))
    return DC.write_json(waiting_path(root, d), {"schema": DC.FILE_SCHEMA, "date": d, "missing": list(missing),
                                                 "at": now.isoformat(timespec="seconds")})


def clear_waiting(root: Path, d: str) -> None:
    p = waiting_path(root, d)
    if p.exists():
        p.unlink()


def last_dated(root: Path, before: str) -> tuple[str | None, str | None]:
    """美股／匯率增量抓取的游標：從**日期早於 `before`（＝本次目標日 T）**的最近一份原料包起往回找，兩條序列各自的最後日期。

    **只走訪 `tpe_date < before` 的包**——同日舊版包與 T 之後的包一律不算（§7.8）。原本不看 T、直接從目錄裡最新一份往回掃：
    補跑早於既有包的日子時游標會落在 T 之後，`fetch_day` 取 `(last_us, T]` 為空，把該日原有的 `us`／`fx` 列覆寫成空
    （2026-09-27 由 #79 種子補跑 09-15～09-24 的實際事故）。同日重跑要重抓 `(cursor, T]` 才冪等，所以是 `<` 不是 `<=`。
    T 之前沒有任何含列的包 → `(None, None)`（`fetch_day` 對 None 走 500 日全量，語意不變）。"""
    last_us = last_fx = None
    for d, p in reversed(B.list_bundles(Path(root))):
        if d >= before:
            continue
        b = B.read_bundle(p)
        if last_us is None and b.us:
            last_us = str(b.us[-1][0])
        if last_fx is None and b.fx:
            last_fx = str(b.fx[-1][0])
        if last_us is not None and last_fx is not None:
            break
    return last_us, last_fx


# ---------------------------------------------------------------------------
# 增量更新（內容不變不寫檔）
def _write_if_changed(path: Path, payload: dict) -> bool:
    new = DC.dumps(payload)
    if path.exists() and path.read_text(encoding="utf-8") == new:
        return False
    DC.write_json(path, payload)
    return True


POOL_VOLATILE_KEYS = ("date", "n_rows", "same_date_multi")   # TaiwanStockInfo 的 date 每天＝抓取日，不是池的變動


def _pool_signature(pool: DC.PitPool) -> dict:
    """池的「導出內容」：靜態 meta（去揮發欄）＋**市場轉換表**（2026-09-16 隨 PIT 池加入）——新殘留列出現（轉板／興櫃轉上櫃）
    會讓某檔的 `transitions` 多一段，即使成員與產業都沒變，也算池變（重建視窗時該檔的市場桶會不同）。最新一列的 `date`
    每天推進**不影響**轉換表（生效日只取較舊那列的 `date`），所以 run #3 那種「只有 date 變」仍判不變。"""
    return {"static": {sid: {k: v for k, v in info.items() if k not in POOL_VOLATILE_KEYS} for sid, info in pool.items()},
            "transitions": {sid: [list(x) for x in seq] for sid, seq in pool.transitions.items() if len(seq) > 1}}


def update_pool(root: Path, info_rows: Iterable[Mapping[str, Any]], data_version: str) -> tuple[bool, DC.PitPool]:
    """只在**導出的池**（成員／industry_category／stock_name／市場轉換表）變動時改寫 `data/pool.json`；`date` 這種每天都變的欄不算
    （run #3 實測：3,313 列只因 `date` 09-11→09-14 全部改寫，池成員零變動）。未變時沿用既有檔與其池。"""
    path = Path(root) / DC.POOL_FILE
    payload = DC.pool_payload(pool_rows_from_info(info_rows), data_version)
    pool = DC.pool_from_payload(payload)                       # 先驗能解出池，再落檔
    if path.exists():
        try:
            _, old_pool = DC.load_pool_file(path)
        except (DC.DailyCoreError, KeyError, TypeError):           # 舊檔壞掉（含 schema 對但缺 rows）→ 改寫新檔
            old_pool = None
        if old_pool is not None and _pool_signature(old_pool) == _pool_signature(pool):
            return False, old_pool
    DC.write_json(path, payload)
    return True, pool


def update_factors(root: Path, new_by_source: Mapping[str, Iterable[Sequence[Any]]], data_version: str) -> tuple[int, dict]:
    """當日抓到的四源列（`{source: [(stock_id, date, before, after), …]}`，鍵＝`factor_sources` 來源短名）→
    `factor_sources.merge_factor_rows`（每源 keep-first、split∪parvalue 去重、按源 band 異常）→ 與既有 `data/factors.json`
    以 `(stock_id, date)` **keep-first 追加**（既有列不動）。回 (追加筆數, 合併統計)。

    - 檔內列是 4 欄、不帶來源；同一批合併輸出裡同 `(stock_id, date)` 的多列是不同事件（dividend×capred 同日），**都追加**。
    - **已知限制**：某 `(stock_id, date)` 已在檔內時，之後才落地的**另一源**同日事件會被 keep-first 擋掉（檔內不帶來源、無從分辨
      「同事件改值」與「另一事件」；前者才是 keep-first 要擋的）。四源同窗（`[T−7, T]`）抓取，同日雙事件本身極罕見（減資／分割
      恢復買賣日前停牌、除權息日不會落在同一天），且下次 Hetzner 重匯種子即由 DB 全量重建。
    - 檔頂層 `sources` 缺或 ≠ `adjust.ADJUST_SOURCES` → `DailyCoreError`（`load_factors_file` 守門）：舊檔作廢、要求重匯種子。
    """
    path = Path(root) / DC.FACTORS_FILE
    d, _, _ = DC.load_factors_file(path)
    merged, mstat = FS.merge_factor_rows({k: list(v) for k, v in new_by_source.items()})
    rows = list(d["rows"])
    existing = {(str(r[0]), str(r[1])) for r in rows}
    added = 0
    for sid, dt_, b, a, _src in merged:
        if (sid, dt_) in existing:
            continue
        rows.append([sid, dt_, b, a])
        added += 1
    if added:
        DC.write_json(path, {"schema": DC.FILE_SCHEMA, "data_version": data_version, "sources": DC.ADJUST_SOURCES, "rows": rows})
    return added, mstat


def price_at_period_end_from_bundles(root: Path, periods: Iterable[str]) -> dict[str, dict[str, float]]:
    """＝`replay_io.load_fundamentals` 的期末收盤規則：全市場 ≤P 最近原料包日、該檔 close>0 的**原始**收盤。"""
    files = B.list_bundles(Path(root))
    out: dict[str, dict[str, float]] = {}
    for p in sorted(set(periods)):
        cand = [(d, path) for d, path in files if d <= p]
        if not cand:
            continue
        b = B.read_bundle(cand[-1][1])
        for sid, r in b.stocks.items():
            c = r.get("close")
            if c is not None and float(c) > 0:
                out.setdefault(sid, {})[p] = float(c)
    return out


def update_fundamentals(root: Path, monthly_rows: Iterable[Mapping[str, Any]], quarter_rows: Iterable[Mapping[str, Any]],
                        data_version: str) -> dict[str, int]:
    """月營收 (sid,y,m)／季報 (sid,period,type) 後者覆蓋；新期別的期末收盤由原料包算；再 `prune_fundamentals`。"""
    path = Path(root) / DC.FUND_FILE
    cur = DC._require_schema(DC.read_json(path, what="fundamentals"), path, "fundamentals") if path.exists() else {}
    mo: dict[str, dict[tuple[int, int], float]] = {}
    for sid, rows in (cur.get("monthly") or {}).items():
        mo[sid] = {(int(y), int(m)): v for y, m, v in rows}
    n_mo = 0
    for r in monthly_rows:
        sid, y, m, v = str(r.get("stock_id")), r.get("revenue_year"), r.get("revenue_month"), r.get("revenue")
        if not sid or y is None or m is None or v is None:
            continue
        mo.setdefault(sid, {})[(int(y), int(m))] = DC.num_or_none(v)
        n_mo += 1
    qu: dict[str, dict[tuple[str, str], float]] = {}
    for sid, rows in (cur.get("quarters") or {}).items():
        qu[sid] = {(str(p), str(t)): v for p, t, v in rows}
    n_qu = 0
    for r in quarter_rows:
        sid, p, t, v = str(r.get("stock_id")), r.get("date"), r.get("type"), r.get("value")
        if not sid or not p or t not in NEEDED_TYPES or v is None:
            continue
        qu.setdefault(sid, {})[(str(p), str(t))] = DC.num_or_none(v)
        n_qu += 1
    px: dict[str, dict[str, float]] = {sid: dict(m) for sid, m in (cur.get("price_at_period_end") or {}).items()}
    # 缺期末收盤以 **(檔, 期別)** 計，不是以期別計——同一期別 A 先申報、B 隔日申報，B 也要補到（2026-09-14 驗收抓到）
    need_pairs = {(sid, p) for sid, m in qu.items() for (p, _) in m if p not in px.get(sid, {})}
    new_periods = {p for _, p in need_pairs}
    if need_pairs:
        got = price_at_period_end_from_bundles(root, new_periods)
        for sid, p in need_pairs:
            c = got.get(sid, {}).get(p)
            if c is not None:
                px.setdefault(sid, {})[p] = c
    payload = DC.fundamentals_payload({sid: [[y, m, v] for (y, m), v in sorted(d.items())] for sid, d in mo.items()},
                                      {sid: [[p, t, v] for (p, t), v in sorted(d.items())] for sid, d in qu.items()},
                                      px, data_version)
    changed = _write_if_changed(path, payload)
    return {"monthly_rows": n_mo, "quarter_rows": n_qu, "new_periods": len(new_periods), "px_pairs": len(need_pairs), "changed": int(changed)}


def append_calendar(root: Path, name: str, new_dates: Iterable[str], data_version: str) -> int:
    path = Path(root) / (DC.CALENDAR_TPE_FILE if name == "tpe" else CALENDAR_US_FILE)
    dates = DC.load_calendar_dates(path) if path.exists() else []
    add = sorted({str(d) for d in new_dates} - set(dates))
    if not add:
        return 0
    merged = sorted(set(dates) | set(add))
    CAL.write_calendar_json(path, CAL.calendar_payload(name, merged, data_version))
    return len(add)


# ---------------------------------------------------------------------------
BUNDLE_KEEP = 480          # 保留最近 480 個交易日（≈2 年）：ring 需 320 個有成交列，留 160 日停牌／缺口餘裕；重建 ≈ 480×81 ms ≈ 40 s


def prune_bundles(root: Path, *, keep: int = BUNDLE_KEEP, window: int = RS.WINDOW_N) -> dict[str, Any]:
    """只留最近 `keep` 份原料包。**被刪的那些包裡的美股／匯率列不能跟著消失**（§7.3 約束①：第一份包承載整段序列，之後只帶增量）
    ——把「≤ 新最舊包日期」的美股／匯率序列最後 `window` 個日期併進新最舊的那一份再改寫它，`WindowCache` 的兩條 ring 才與未修剪時相同。
    改寫後那一份與回補層 `read_day` 的位元組不同（D-3 原料包比對對它只比美股／匯率以外的欄）。
    末尾順帶刪掉 `to` 早於最舊持有包日期的 entrants 側檔（§7.7 第 3 點；之後任何持有包都不缺它），回 `entrants_deleted`。"""
    files = B.list_bundles(Path(root))
    if len(files) <= keep:
        return {"deleted": 0, "kept": len(files), "first": files[0][0] if files else None,
                "entrants_deleted": DC.prune_entrants(Path(root), files[0][0] if files else None)}
    drop, first_d, first_p = files[:-keep], files[-keep][0], files[-keep][1]
    us: dict[str, tuple] = {}
    fx: dict[str, tuple] = {}
    for _, p in drop:
        b = B.read_bundle(p)
        for row in b.us:
            us[str(row[0])] = tuple(row)
        for row in b.fx:
            fx[str(row[0])] = tuple(row)
    nb = B.read_bundle(first_p)
    for row in nb.us:
        us[str(row[0])] = tuple(row)
    for row in nb.fx:
        fx[str(row[0])] = tuple(row)
    nb.us = [us[d] for d in sorted(us) if d <= first_d][-window:]
    nb.fx = [fx[d] for d in sorted(fx) if d <= first_d][-window:]
    B.write_bundle(Path(root), nb)
    for _, p in drop:
        p.unlink()
    return {"deleted": len(drop), "kept": keep, "first": first_d, "first_us": len(nb.us), "first_fx": len(nb.fx),
            "entrants_deleted": DC.prune_entrants(Path(root), first_d)}


# ---------------------------------------------------------------------------
# us／fx 序列洞守門（§7.8.6；§7.8.5 結構性缺口①）：只警示不擋班
SERIES_GAPS_SHOW = 10      # warning 只列前 N 個缺日（GitHub annotation 單行，全量在 summary["series_gaps"]）


def _series_side(have: set[str], calendar: Sequence[str]) -> dict[str, Any]:
    """一側的判定：`span`＝首末日、`gaps`＝日曆在 `[min, max]` 內不在序列裡的日（**逐日**比對，不是 `calendar.calendar_gaps` 的月密度）、
    `extra`＝序列有、日曆沒有的日數（匯率有台股休市日的報價，**不是洞**、只計數）、`empty`＝序列一個日期都沒有（空本身就是洞）。"""
    if not have:
        return {"span": None, "n": 0, "gaps": [], "extra": 0, "empty": True}
    lo, hi = min(have), max(have)
    cal = {str(x) for x in calendar}
    gaps = sorted(d for d in cal if lo <= d <= hi and d not in have)
    return {"span": [lo, hi], "n": len(have), "gaps": gaps, "extra": sum(1 for d in have if d not in cal), "empty": False}


def series_gaps(bundles: Path | str | Sequence[tuple[str, RS.DayBundle]], us_calendar: Sequence[str],
                tpe_calendar: Sequence[str]) -> dict[str, Any]:
    """持有包串起來的美股／匯率序列在區間內有沒有洞（純函式、可離線測）。`bundles`＝`daily_core.load_bundles` 的
    `[(tpe_date, DayBundle), …]`，或 repo 根（自己讀全部持有包）。取各包 `us`／`fx` 首欄日期的聯集 U／F：
    `us_gaps`＝us 日曆中 `[min U, max U]` 內不在 U 的日；`fx_gaps`＝台北日曆中 `[min F, max F]` 內不在 F 的日（fx 多出的日不算，
    記在 `fx_extra`）；U 或 F 為空 → 該側 `gaps` 空但 `*_empty` 為 True（**空序列本身就是洞，不得靜默算成 0 缺**）。
    2026-09-21～27 三輪補跑把 09-15～24 八份包的 us／fx 清空（§7.8.1），連續 7 個交易日的洞在 `calendar_gaps` 月密度判準下
    看不見（9 月只缺三分之一），所以逐日比。
    **必要非充分**：只看持有包（被 prune 掉的歷史不看）；日曆本身缺的日看不出（us 日曆由每日班以抓到的 us 列追加，抓空時兩邊一起缺）。"""
    if isinstance(bundles, (str, Path)):
        bundles = [(d, B.read_bundle(p)) for d, p in B.list_bundles(Path(bundles))]
    U: set[str] = set()
    F: set[str] = set()
    for _, b in bundles:
        U.update(str(r[0]) for r in b.us)
        F.update(str(r[0]) for r in b.fx)
    out: dict[str, Any] = {"n_bundles": len(bundles)}
    for side, have, cal in (("us", U, us_calendar), ("fx", F, tpe_calendar)):
        for k, v in _series_side(have, cal).items():
            out[f"{side}_{k}"] = v
    return out


SERIES_GAPS_PREFIX = "::warning::[daily] "


def format_series_gaps(sg: Mapping[str, Any] | None, *, prefix: str = SERIES_GAPS_PREFIX) -> str | None:
    """`summary["series_gaps"]` → 一行 GitHub annotation（預設前綴 `::warning::[daily] `）；乾淨（兩側無缺、皆非空、無 error）回 None。
    `run_pipeline` 的 log 與 `scripts/daily_run.py` 的 stdout 印的是同一句內容，後者換前綴以免同一件事出兩個 annotation。"""
    if not sg:
        return None
    if sg.get("error"):
        return f"{prefix}us／fx 序列洞守門失效（本班未判定，不擋班）：{sg['error']}"
    parts = []
    for side in ("us", "fx"):
        if sg.get(f"{side}_empty"):
            parts.append(f"{side} 序列為空（持有包 {sg.get('n_bundles')} 份、沒有任何 {side} 列）")
        elif sg.get(f"{side}_gaps"):
            g = list(sg[f"{side}_gaps"])
            shown = "、".join(g[:SERIES_GAPS_SHOW]) + ("…" if len(g) > SERIES_GAPS_SHOW else "")
            parts.append(f"{side} 缺 {len(g)} 日（區間 {sg[f'{side}_span'][0]}～{sg[f'{side}_span'][1]}）：{shown}")
    if not parts:
        return None
    return f"{prefix}us／fx 序列洞 " + "；".join(parts) + "（只警示不擋班；全量見 summary.series_gaps）"


def _held_after_prune(root: Path, bundles: Sequence[tuple[str, RS.DayBundle]], prune: Mapping[str, Any]) -> list[tuple[str, RS.DayBundle]]:
    """`prune_bundles` 之後磁碟上的持有包，**沿用迴圈內已載入的 `bundles`**、不再讀全部：沒刪就是原列表；有刪＝尾端 `kept` 份，
    其中新最舊的那一份被改寫（併入被刪包的 us／fx 末 `window` 日）→ 只重讀它一份。列表與磁碟數量對不上時退回整批重讀。"""
    if not prune.get("deleted"):
        return list(bundles)
    kept, first = int(prune["kept"]), prune["first"]
    if len(bundles) != int(prune["deleted"]) + kept or bundles[-kept][0] != first:
        return DC.load_bundles(root)
    held = list(bundles[-kept:])
    held[0] = (first, B.read_bundle(B.bundle_path(root, first)))
    return held


def fetch_entrants(root: Path, fetcher: Fetcher, *, d: str, pool: Mapping[str, Mapping[str, Any]],
                   bundles: Sequence[tuple[str, RS.DayBundle]], data_version: str, window: int) -> dict[str, Any]:
    """§7.7 第 2 點：對 `entrant_candidates`（現行池內、首次出現晚於最舊持有包、無側檔）逐檔 5 次 API 抓
    `[d − window 交易日, d − 1]`（repo 日曆）的歷史列，寫 `data/entrants/<sid>.json.gz`（空 `days` 也落檔）。
    抓取失敗只記 `warnings`、不寫側檔、不擋當日計分（下一班自然重試）。**壞側檔的 sid 視為無側檔**（記 warning、重抓後
    `write_entrant` tmp+replace 覆蓋＝自癒；抓不到時壞檔留在原位不刪）。回 `{candidates, written, warnings, calls, bad}`。"""
    good, bad = DC.read_entrants(root)
    cands = DC.entrant_candidates(pool, bundles, list(good))
    out: dict[str, Any] = {"candidates": cands, "written": [], "warnings": [bad[sid] for sid in sorted(bad)], "calls": 0,
                           "bad": sorted(bad)}
    if not cands:
        return out
    cal = DC.load_calendar_dates(Path(root) / DC.CALENDAR_TPE_FILE)
    rng = DC.entrant_range(cal, d, window)
    for sid in cands:
        n0 = fetcher.n_calls
        days: dict[str, dict[str, Any]] = {}
        try:
            if rng is not None:
                days = fetcher.fetch_entrant(sid, pool[sid], rng[0], rng[1])
        except Exception as e:                                          # noqa: BLE001 — 側檔是附帶工作，任何失敗都不得擋當日計分
            out["warnings"].append(f"entrant:{sid}:{type(e).__name__}:{str(e)[:120]}")
            out["calls"] += fetcher.n_calls - n0
            continue
        out["calls"] += fetcher.n_calls - n0
        frm, to = rng if rng is not None else (d, d)
        DC.write_entrant(root, DC.Entrant(stock_id=sid, data_version=data_version, frm=frm, to=to, days=days))
        out["written"].append(sid)
    return out


def run_pipeline(root: Path, fetcher: Fetcher, *, upto: str, window: int, max_days: int = 5, fundamentals: bool = True,
                 entrants_window: int | None = None, log=print) -> dict[str, Any]:
    """`entrants_window`：新入池檔側檔的回看交易日數，預設＝`window`（§7.7：`[T − window, T − 1]`）。"""
    root = Path(root)
    ew = int(entrants_window) if entrants_window is not None else int(window)
    cross = load_state(root / DC.STATE_FILE)
    dv = str(cross.meta.get("data_version") or "")
    if not cross.last_date or not dv:
        raise DailyPipelineError(f"狀態快照 {root / DC.STATE_FILE} 缺 last_date 或 meta.data_version")
    days = fetcher.trading_days_since(cross.last_date, upto)
    summary: dict[str, Any] = {"data_version": dv, "last_date": cross.last_date, "upto": upto, "pending": days, "done": [], "status": "noop"}
    if not days:
        weekday = dt.date.fromisoformat(upto).weekday() < 5
        log(f"[daily] 快照 last_date={cross.last_date}，{upto} 之前沒有新的交易日（TAIEX 無列）→ no-op"
            + ("；注意 upto 是平日：可能是國定假日，也可能是 TAIEX 尚未落地（23:30 補叫／隔日 catch-up 會自癒）" if weekday else ""))
        summary["weekday_no_taiex"] = weekday
        return summary
    remaining: list[str] = []
    if len(days) > max_days:                                     # 只跑前 N 日、其餘留給下一次（2026-09-14 首次 dispatch 教訓：拒跑會卡住補跑）
        days, remaining = days[:max_days], days[max_days:]
        log(f"[daily] 待補 {len(days) + len(remaining)} 個交易日，本次只跑前 {max_days} 日（{days[0]}～{days[-1]}），"
            f"其餘 {len(remaining)} 日（{remaining[0]} 起）留下次")
    summary["pending"] = days
    summary["remaining"] = remaining
    for d in days:
        changed, pool = update_pool(root, fetcher.stock_info(), dv)
        last_us, last_fx = last_dated(root, d)                  # 游標以 T 為界（§7.8）：補跑早於既有包的日子不得取到 T 之後的包
        df: DayFetch = fetcher.fetch_day(d, pool, last_us=last_us, last_fx=last_fx)
        log(f"[daily] {d} 原始列數 {df.counts} 警示 {df.warnings or '無'}")
        if df.missing:
            write_waiting(root, d, df.missing)
            log(f"[daily] {d} 核心資料未齊：{df.missing} → 寫 {waiting_path(root, d).name}，本次停止"
                f"（pool.json{'已依今日 TaiwanStockInfo 改寫' if changed else '未變'}）")
            summary.update(status="waiting", waiting_date=d, missing=df.missing, warnings=df.warnings, counts=df.counts,
                           pool_changed=changed, n_calls=fetcher.n_calls)
            return summary
        bp = B.write_bundle(root, df.bundle)
        clear_waiting(root, d)
        n_fac, fsrc = update_factors(root, {s: df.extras.get(s, []) for s in FS.SOURCE_BY_NAME}, dv)
        if fsrc["anomaly_rows"]:                                          # 按源 band 外的事件：只報不擋（同 adjust.anomalies 立場）
            log(f"[daily] {d} 還原係數 {FS.format_source_stat(fsrc)}")
        fstat = update_fundamentals(root, df.extras.get("month_revenue", []), df.extras.get("financial_statements", []), dv)
        n_cal = append_calendar(root, "tpe", [d], dv)
        n_us = append_calendar(root, "us", [x[0] for x in df.bundle.us], dv)
        # 原料包全部載入一次（含剛寫的 d）：entrants 偵測與重建共用，不多讀任何一份包（§7.7 第 2 點）
        bundles = DC.load_bundles(root)
        ent = fetch_entrants(root, fetcher, d=d, pool=pool, bundles=bundles, data_version=dv, window=ew)
        log(f"[daily] {d} entrants={len(ent['candidates'])} calls={ent['calls']}"
            + (f" 寫側檔 {ent['written']}" if ent["written"] else "")
            + (f" 失敗 {ent['warnings']}" if ent["warnings"] else ""))
        res = DC.run_offline(root, d, window=window, fundamentals=fundamentals, bundles=bundles)
        day = res["days"][0]
        resets = list(day.get("pool_transition_reset") or [])
        detail = dict(day.get("pool_transition_detail") or {})
        if resets:                                                        # 上市轉換守門（§7.8.10／§7.8.11）：不擋班、只警示＋記 summary
            replayed = [s for s in resets if detail.get(s, {}).get("mode") == "replay"]
            reset_only = [s for s in resets if s not in replayed]
            parts = []
            if replayed:
                parts.append(f"重播 {replayed}（依新池自起算日重算 adv／二爻／遲滯，§7.8.11）")
            if reset_only:
                parts.append(f"重設 {reset_only}（清掉 adv／二爻／遲滯並依新池重新 adopt；"
                             f"原因 { {s: detail.get(s, {}).get('reason', 'empty_history') for s in reset_only} }）")
            log(f"::warning::[daily] {d} 上市轉換守門：{resets} 的排名池不一致可歸因於池轉換表變動 → " + "；".join(parts))
            summary["pool_transition_reset"] = sorted(set(summary.get("pool_transition_reset", [])) | set(resets))   # 頂層鍵只在觸發時出現
            summary.setdefault("pool_transition_detail", {})[d] = detail
        ent_warn = list(ent["warnings"]) + [w for w in res.get("entrant_warnings", []) if w not in ent["warnings"]]   # 重抓成功者已不在
        log(f"[daily] {d} 原料包 {bp.stat().st_size / 1024:.1f} KB（{len(df.bundle.stocks)} 檔、{df.n_calls} 次呼叫）"
            f" pool{'改寫' if changed else '不變'} 還原係數+{n_fac}"
            f"（{'／'.join(f'{s} {fsrc['by_source'][s]['kept']}' for s in FS.SOURCE_BY_NAME)}）基本面 {fstat} 日曆+{n_cal}/us+{n_us}"
            f" → 分數 {day['rows']} 列 step {day['elapsed_ms']} ms")
        summary["done"].append({"date": d, "rows": day["rows"], "n_calls": df.n_calls + ent["calls"], "pool_changed": changed,
                                "factors_added": n_fac, "fundamentals": fstat, "official_errors": df.official_errors,
                                "warnings": df.warnings + ent_warn, "counts": df.counts, "pool_transition_reset": resets,
                                "pool_transition_detail": detail,
                                "entrants": {"candidates": ent["candidates"], "written": ent["written"], "calls": ent["calls"],
                                             "merged": list(day["rebuild"].get("entrants", [])), "bad": ent["bad"]}})
    summary["prune"] = prune_bundles(root, window=window)
    if summary["prune"]["deleted"] or summary["prune"].get("entrants_deleted"):
        log(f"[daily] 原料包修剪：刪 {summary['prune']['deleted']} 份，留 {summary['prune']['kept']}（最舊 {summary['prune']['first']}）"
            f"；entrants 側檔刪 {summary['prune'].get('entrants_deleted', 0)}")
    # us／fx 序列洞守門（§7.8.6）：只在有 done 的路徑；**絕不 raise、不改 rc、不改任何產出檔**——守門自己壞了也只能記進 summary
    try:
        held = _held_after_prune(root, bundles, summary["prune"])
        summary["series_gaps"] = series_gaps(held, DC.load_calendar_dates(root / CALENDAR_US_FILE),
                                             DC.load_calendar_dates(root / DC.CALENDAR_TPE_FILE))
    except Exception as e:                                                # noqa: BLE001 — 守門失效模式：只能 log，不得擋每日班
        summary["series_gaps"] = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
    msg = format_series_gaps(summary["series_gaps"])
    if msg:
        log(msg)
    summary.update(status="ok", n_calls=fetcher.n_calls)
    return summary
