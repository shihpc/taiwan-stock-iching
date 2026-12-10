"""每日班**離線核心**（D-2a）：只讀 repo 內檔案（原料包＋pool／factors／fundamentals／狀態快照）→ 重建視窗 → `step(T)`
→ 寫 `data/scores/<T>.json`＋`data/state/cross.json`。**零網路、零 Hetzner**；抓資料在 `daily_fetch`（D-2b）。

設計正本 `docs/P2-DAILY-PLAN.md` §7。parity 由構造保證的三個支點：
1. 原料列→`DayBundle` 只在 `collect`（D-1）；本檔只讀原料包。
2. pool／factors／fundamentals 三檔讀回時走 `feed.load_pool`／`load_factors`／`replay_io.load_fundamentals` **同一組下游函式**
   （`universe.PitPool.from_snapshot_rows`／`factor_sources.build_factors`／`fundamentals.build_stock`），檔案只是把 SQL 的列搬進 JSON。
   `factors.json` 的列＝`factor_sources.merge_factor_rows` **合併後**的四源事件列（裁定 #51，2026-09-18）：去重／跨源合併在寫檔前
   做完，讀回 `factors_from_rows`＝`build_factors` **不再 keep-first**（同 (stock_id, date) 多列＝多個事件相乘）。
3. 廣度／產業／P_cs 逐日用 `DailyScanner` 算、寫進 `FeatureStore(":memory:")`、再用 `day_breadth／day_industry／day_p_cs` 讀回
   塞進當日 bundle（§7.0 第 2 點）——與 `scan_features.py`＋`replay_io.read_day` 同一條路徑。

T 當日的排名池由「從第一份原料包起算的新 `AdvTracker`」與 `CrossDayState.adv` 各算一次，**不相等即拒算**（`DailyCoreError`）
——這是每日班對「種子夠不夠長、狀態鏈有沒有斷」的內建斷言。

**新入池檔歷史對齊（§7.7 甲，2026-09-15）**：`data/entrants/<sid>.json.gz` 側檔（`Entrant`／`write_entrant`／`load_entrants`）＝
新入池檔入池前的歷史列，重建時 `merge_entrants` 只補該日缺這檔的 `stocks`（原料包不改）；側檔補進來但狀態鏈 `cross.adv` 尚無
滿窗 ADV 的檔，排名池斷言豁免、重建後把重算的 deque `adopt` 進狀態鏈（`run_offline`）。偵測與抓取在 `daily_pipeline`。

**上市轉換守門（§7.8.10／§7.8.11）**：排名池斷言的不一致若可歸因於池轉換表變動（`transition_suspects`），不拒算——新池下 T 前
不在池的檔重設（`reset_stock_state`）；T 前已有在池日的檔依新池重播其 per-stock 狀態（`replay_stock_state`），做不到才重設並
adopt 重算的 ADV。不可歸因的不一致照舊 `DailyCoreError`。
"""
from __future__ import annotations

import bisect
import dataclasses
import json
import math
import os
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from . import bundle_io as B
from . import feed as F
from . import replay_state as RS
from . import replay_step as ST
from . import factor_sources as FS
from .adjust import ADJUST_SOURCES
from .features_io import FeatureStore, params_fingerprint
from .fundamentals import NEEDED_TYPES, FundamentalsBridge, build_stock, extend_calendar, period_index
from .liquidity import AdvTracker
from .run_common import TEXT_VERSION, build_params_payload, check_snapshot_meta, load_state, save_state
from .scan import DailyScanner
from .score.params import MARKETS, build_params
from .universe import PitPool

FILE_SCHEMA = 1
POOL_FILE = "data/pool.json"
FACTORS_FILE = "data/factors.json"
FUND_FILE = "data/fundamentals.json"
STATE_FILE = "data/state/cross.json"
SCORES_DIR = "data/scores"
CALENDAR_TPE_FILE = "data/calendar_tpe.json"
ENTRANTS_DIR = "data/entrants"                                          # 新入池檔歷史側檔 `<sid>.json.gz`（§7.7 甲）
ENTRANT_SCHEMA = 1
POOL_COLS = ("stock_id", "type", "industry_category", "stock_name", "date")
FUND_MONTHS_KEEP = 24          # 月營收保留：每檔自己最新月往前 24 個曆月（引擎最長回看 18 個月：revenue_accel 3+3+12）
FUND_QUARTERS_KEEP = 8         # 季報保留：每檔自己最新期往前 8 期（引擎用 P／P−1／P−4 共跨 5 期＋可得日落後 1～2 期）


class DailyCoreError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# JSON（決定性；NaN 一律寫 null）
def _clean(v: Any) -> Any:
    if isinstance(v, float):
        return None if math.isnan(v) or math.isinf(v) else v
    if isinstance(v, dict):
        return {str(k): _clean(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_clean(x) for x in v]
    if isinstance(v, (set, frozenset)):
        return sorted(_clean(x) for x in v)
    return v


def num_or_none(v: Any) -> float | None:
    """非數字／NaN → None（增量寫檔用；與匯出端 `F_num`→NaN→`dumps` 寫 null 同義）。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else f


def dumps(obj: Any) -> str:
    return json.dumps(_clean(obj), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"


def write_json(path: Path, obj: Any) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(dumps(obj))
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)
    return path


def read_json(path: Path, *, what: str) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise DailyCoreError(f"{what} 讀取失敗 {path}：{e}") from e


def _require_schema(d: Any, path: Path, what: str) -> dict:
    if not isinstance(d, dict) or d.get("schema") != FILE_SCHEMA:
        raise DailyCoreError(f"{what} {path} 的 schema 不是 {FILE_SCHEMA}：{None if not isinstance(d, dict) else d.get('schema')!r}")
    return d


# ---------------------------------------------------------------------------
# pool：raw_stock_info 的 5 欄列原樣（含殘留列）→ universe.PitPool（＝feed.load_pool 的同一步；point-in-time，見 `feed` docstring）
def pool_payload(rows: Iterable[Mapping[str, Any]], data_version: str) -> dict:
    out = [{c: r.get(c) for c in POOL_COLS} for r in rows]
    out.sort(key=lambda r: tuple("" if r.get(c) is None else str(r.get(c)) for c in POOL_COLS))
    return {"schema": FILE_SCHEMA, "data_version": data_version, "rows": out}


def pool_from_payload(d: dict) -> PitPool:
    pool = PitPool.from_snapshot_rows(d["rows"])
    if not len(pool):
        raise DailyCoreError(f"pool 檔解不出任何池成員（{len(d['rows'])} 列）")
    return pool


def load_pool_file(path: Path) -> tuple[dict, PitPool]:
    d = _require_schema(read_json(path, what="pool"), path, "pool")
    return d, pool_from_payload(d)


# ---------------------------------------------------------------------------
# factors：四個事件源（`factor_sources.SOURCES`）經 `merge_factor_rows` 合併後的 (stock_id, date, before, after) 列，
# **依合併輸出序**（stock_id, date, 來源序）；每列 4 欄、頂層 `sources`＝`adjust.ADJUST_SOURCES`（事件源版本，不同即拒讀）
def factors_payload(rows: Iterable[Sequence[Any]], data_version: str) -> dict:
    """`rows` 可為 4 或 5 欄（`merge_factor_rows` 的輸出帶第 5 欄來源），寫檔只留前 4 欄（`FILE_SCHEMA` 不 bump）。"""
    return {"schema": FILE_SCHEMA, "data_version": data_version, "sources": ADJUST_SOURCES,
            "rows": [[str(r[0]), str(r[1]), r[2], r[3]] for r in rows if r[1] is not None]}


def factors_from_rows(rows: Iterable[Sequence[Any]]) -> tuple[dict[str, tuple[list[str], list[float]]], dict]:
    """＝`factor_sources.build_factors`（與 `feed.load_factors` 的最後一步是**同一支函式**，不是逐字副本）。

    **語意變化（2026-09-18，裁定 #51）**：舊版在這裡做「同 (stock_id, date) 只取第一列」；現在 `factors.json` 的列是合併後的
    事件列，同 (stock_id, date) 的多列是**不同事件**（dividend×capred 同日），必須相乘、**不得再去重**——去重與 split∪parvalue
    的優先序都在 `merge_factor_rows`（寫檔前）做完。非數或 ≤0 仍跳過。"""
    return FS.build_factors(rows)


def load_factors_file(path: Path) -> tuple[dict, dict[str, tuple[list[str], list[float]]], dict]:
    d = _require_schema(read_json(path, what="factors"), path, "factors")
    src = d.get("sources")
    if src != ADJUST_SOURCES:
        raise DailyCoreError(f"factors 檔 {path} 的 sources={src!r} 不是 {ADJUST_SOURCES!r}（事件源版本不符，舊檔作廢；"
                             f"請在 Hetzner 以 export_seed 重匯種子）")
    rows = d["rows"]
    if any(len(r) != 4 for r in rows):
        raise DailyCoreError(f"factors 檔 {path} 有非 4 欄的列")
    f, st = factors_from_rows(rows)
    return d, f, st


# ---------------------------------------------------------------------------
# fundamentals：月營收／季報／期末原始收盤，讀回走 fundamentals.build_stock（＝replay_io.load_fundamentals 的同一步）
def _ym_index(y: int, m: int) -> int:
    return int(y) * 12 + int(m) - 1


def prune_fundamentals(monthly: Mapping[str, list], quarters: Mapping[str, list], px: Mapping[str, Mapping[str, float]],
                       *, months_keep: int = FUND_MONTHS_KEEP, quarters_keep: int = FUND_QUARTERS_KEEP) -> dict:
    """保留期以**每檔自己的最新月／最新期**為基準（曆月／期別序），不看牆鐘；期末收盤只留仍在保留期內的期別。"""
    mo: dict[str, list] = {}
    for sid, rows in monthly.items():
        rs = sorted(((int(y), int(m), float(v)) for y, m, v in rows if v is not None), key=lambda r: (r[0], r[1]))
        if not rs:
            continue
        lo = _ym_index(rs[-1][0], rs[-1][1]) - (months_keep - 1)
        mo[sid] = [[y, m, v] for y, m, v in rs if _ym_index(y, m) >= lo]
    qu: dict[str, list] = {}
    pe: dict[str, dict[str, float]] = {}
    for sid, rows in quarters.items():
        rs = [(str(p), str(t), float(v)) for p, t, v in rows if v is not None and t in NEEDED_TYPES]
        if not rs:
            continue
        latest = max(period_index(p) for p, _, _ in rs)
        keep = [[p, t, v] for p, t, v in rs if period_index(p) > latest - quarters_keep]
        keep.sort(key=lambda r: (period_index(r[0]), r[1]))
        qu[sid] = keep
        periods = {p for p, _, _ in keep}
        got = {p: float(c) for p, c in (px.get(sid) or {}).items() if p in periods}
        if got:
            pe[sid] = got
    return {"schema": FILE_SCHEMA, "monthly": mo, "quarters": qu, "price_at_period_end": pe}


def fundamentals_payload(monthly, quarters, px, data_version: str, **kw) -> dict:
    d = prune_fundamentals(monthly, quarters, px, **kw)
    d["data_version"] = data_version
    return d


def bridge_from_payload(d: dict, pool: Mapping[str, Mapping[str, Any]], tpe_dates: Sequence[str]) -> FundamentalsBridge:
    """與 `replay_io.load_fundamentals` 尾段逐字同：只收池內、`build_stock`、`extend_calendar`；`null` 值＝SQL 端的
    `v is not None` 過濾（匯出端 NaN 經 `dumps` 已寫成 null）。"""
    cal = extend_calendar(list(tpe_dates))
    industry_of = {sid: info.get("industry_category") for sid, info in pool.items()}
    monthly, quarters, px = d.get("monthly") or {}, d.get("quarters") or {}, d.get("price_at_period_end") or {}
    stocks: dict = {}
    for sid in sorted(set(monthly) | set(quarters)):
        if sid not in pool:
            continue
        stocks[sid] = build_stock(sid, industry_of.get(sid),
                                  [(int(y), int(m), float(v)) for y, m, v in monthly.get(sid, []) if v is not None],
                                  [(str(p), str(t), float(v)) for p, t, v in quarters.get(sid, []) if v is not None],
                                  {str(p): float(c) for p, c in (px.get(sid) or {}).items() if c is not None}, cal)
    return FundamentalsBridge(stocks, industry_of)


def load_fundamentals_file(path: Path, pool: Mapping[str, Mapping[str, Any]], tpe_dates: Sequence[str]) -> tuple[dict, FundamentalsBridge]:
    d = _require_schema(read_json(path, what="fundamentals"), path, "fundamentals")
    return d, bridge_from_payload(d, pool, tpe_dates)


def load_calendar_dates(path: Path) -> list[str]:
    d = read_json(path, what="calendar")
    dates = d.get("dates") if isinstance(d, dict) else None
    if not dates:
        raise DailyCoreError(f"日曆 {path} 沒有 dates")
    return [str(x) for x in dates]


# ---------------------------------------------------------------------------
# entrants 側檔（§7.7 甲）：`data/entrants/<sid>.json.gz`＝新入池檔在入池前的歷史列，形狀與 `bundle.stocks[sid]` 同
# （同一支 `collect.stocks_from_rows` 產出、`bundle_io` 同款決定性 gzip）。重建時只補該日**缺**這檔的 `stocks`，原料包不改。
@dataclasses.dataclass
class Entrant:
    stock_id: str
    data_version: str
    frm: str                                     # 查詢區間 `[frm, to]`（repo 日曆的交易日；`to`＝入池日前一交易日）
    to: str
    days: dict[str, dict[str, Any]]              # {date: 與 `DayBundle.stocks[sid]` 同形的列}；FinMind 沒列的日子就沒有


def entrant_path(root: Path, stock_id: str) -> Path:
    return Path(root) / ENTRANTS_DIR / f"{stock_id}.json.gz"


def entrant_payload(e: Entrant) -> dict:
    return {"schema": ENTRANT_SCHEMA, "stock_id": e.stock_id, "data_version": e.data_version, "from": e.frm, "to": e.to,
            "days": {str(d): dict(r) for d, r in sorted(e.days.items())}}


def write_entrant(root: Path, e: Entrant) -> Path:
    """空 `days` 也落檔＝「查過了、沒有」的標記（真新上市），避免每日重抓。"""
    return B.write_json_gz(entrant_path(root, e.stock_id), entrant_payload(e))


def entrant_from_payload(d: Any, path: Path) -> Entrant:
    if not isinstance(d, dict) or d.get("schema") != ENTRANT_SCHEMA:
        raise DailyCoreError(f"entrants 側檔 {path} 的 schema 不是 {ENTRANT_SCHEMA}：{None if not isinstance(d, dict) else d.get('schema')!r}")
    for k in ("stock_id", "from", "to", "days"):
        if k not in d:
            raise DailyCoreError(f"entrants 側檔 {path} 缺 {k}")
    if not isinstance(d["days"], dict):
        raise DailyCoreError(f"entrants 側檔 {path} 的 days 不是物件")
    return Entrant(stock_id=str(d["stock_id"]), data_version=str(d.get("data_version") or ""), frm=str(d["from"]), to=str(d["to"]),
                   days={str(k): dict(v) for k, v in d["days"].items()})


def list_entrants(root: Path) -> list[tuple[str, Path]]:
    """`(stock_id, path)` 依代號升冪。"""
    d = Path(root) / ENTRANTS_DIR
    if not d.exists():
        return []
    return [(p.name[: -len(".json.gz")], p) for p in sorted(d.iterdir()) if p.name.endswith(".json.gz")]


ENTRANT_READ_ERRORS = (B.BundleError, DailyCoreError, TypeError, ValueError, KeyError)   # 壞側檔的全部形狀（gzip／JSON／schema／缺鍵／列非物件）


def read_entrant(sid: str, path: Path) -> Entrant:
    e = entrant_from_payload(B.read_json_gz(path), path)
    if e.stock_id != sid:
        raise DailyCoreError(f"entrants 側檔 {path} 內容 stock_id={e.stock_id} ≠ 檔名 {sid}")
    return e


def read_entrants(root: Path) -> tuple[dict[str, Entrant], dict[str, str]]:
    """全部側檔 → `(讀得到的 {sid: Entrant}, 壞檔 {sid: warning})`。**壞檔跳過、不擋當日計分**（側檔是附帶工作），warning 含
    檔名與例外類別；壞檔**不刪、不覆蓋**（留給人看），但偵測端把有壞側檔的 sid 視為「無側檔」→ 重抓後 `write_entrant`
    以 tmp+`replace` 覆蓋＝自癒路徑（2026-09-15 驗收後補）。"""
    good: dict[str, Entrant] = {}
    bad: dict[str, str] = {}
    for sid, p in list_entrants(root):
        try:
            good[sid] = read_entrant(sid, p)
        except ENTRANT_READ_ERRORS as e:
            bad[sid] = f"entrant:{sid}:bad-sidefile:{type(e).__name__}:{p.name}:{str(e)[:120]}"
    return good, bad


def load_entrants(root: Path) -> dict[str, Entrant]:
    """讀得到的側檔（壞檔靜默跳過；要 warning 用 `read_entrants`）。"""
    return read_entrants(root)[0]


def prune_entrants(root: Path, oldest_bundle_date: str | None) -> int:
    """刪掉 `to` 早於最舊持有原料包日期的側檔（之後任何持有包都不缺它）。回刪除數。壞檔讀不出 `to`，一律留著不刪。"""
    if oldest_bundle_date is None:
        return 0
    n = 0
    good, _bad = read_entrants(root)
    for sid, p in list_entrants(root):
        e = good.get(sid)
        if e is not None and e.to < oldest_bundle_date:
            p.unlink()
            n += 1
    return n


def entrant_range(calendar: Sequence[str], T: str, window: int) -> tuple[str, str] | None:
    """側檔查詢區間＝repo 日曆上 `[T − window 交易日, T − 1]`；T 是日曆首日（沒有更早交易日）回 None。"""
    i = bisect.bisect_left(calendar, T)
    if i >= len(calendar) or calendar[i] != T:
        raise DailyCoreError(f"{T} 不在日曆內，無法定 entrants 側檔的查詢區間")
    if i == 0:
        return None
    return calendar[max(0, i - int(window))], calendar[i - 1]


def load_bundles(root: Path) -> list[tuple[str, RS.DayBundle]]:
    """把持有的全部原料包**一次**讀進記憶體（升冪）；每日班內 entrants 偵測與重建共用這一份，不各自再讀一遍。
    量級：生產一份包約 1.6 MB（1,967 檔，2026-09-14 實測），480 份約 0.8 GB。"""
    out = []
    for d, p in B.list_bundles(Path(root)):
        b = B.read_bundle(p)
        if b.tpe_date != d:
            raise DailyCoreError(f"原料包 {p} 內容日期 {b.tpe_date} ≠ 檔名日期 {d}")
        out.append((d, b))
    return out


def first_seen(bundles: Iterable[tuple[str, RS.DayBundle]]) -> dict[str, str]:
    """每檔在持有原料包中首次出現（`stocks` 有列）的日期。"""
    out: dict[str, str] = {}
    for d, b in bundles:
        for sid in b.stocks:
            out.setdefault(sid, d)
    return out


def entrant_candidates(pool: Mapping[str, Any], bundles: Sequence[tuple[str, RS.DayBundle]], have: Iterable[str]) -> list[str]:
    """§7.7 第 2 點：現行池內、且在持有原料包中首次出現的日期**晚於最舊那份包的日期**、且無側檔（`have`）的 sid。
    種子期就在池內的檔在最舊包就出現 → 不是候選；從未出現的檔（入池但沒有任何價量列）也不是（沒有「首次出現日」）。"""
    if not bundles:
        return []
    oldest = bundles[0][0]
    fs = first_seen(bundles)
    skip = set(have)
    return sorted(sid for sid in pool if sid not in skip and fs.get(sid) is not None and fs[sid] > oldest)


def merge_entrants(b: RS.DayBundle, entrants: Mapping[str, Entrant]) -> RS.DayBundle:
    """回一份**淺複製**（features 三個 dict 換新）；該日缺 sid 的 `stocks` 補上側檔列（只補缺、不覆蓋），代號升冪與
    `collect.stocks_from_rows` 一致。不動傳入的 bundle（記憶體內那份要能被多次重建重用）。"""
    add = {sid: e.days[b.tpe_date] for sid, e in entrants.items() if sid not in b.stocks and b.tpe_date in e.days}
    stocks = b.stocks
    if add:
        merged = dict(b.stocks)
        merged.update({sid: dict(r) for sid, r in add.items()})
        stocks = {sid: merged[sid] for sid in sorted(merged)}
    return dataclasses.replace(b, stocks=stocks, breadth={}, industry={}, p_cs={})


# ---------------------------------------------------------------------------
# 重建：原料包 → features（記憶體 FeatureStore）→ WindowCache
def _index_close(b: RS.DayBundle) -> dict[str, float]:
    """＝`feed.load_index` 的當日切片：close 為 None 的市場不出現。"""
    return {m: float(v["close"]) for m, v in b.index.items() if v and v.get("close") is not None}


def _price_rows(b: RS.DayBundle) -> list[tuple]:
    """＝`feed.iter_days` 的列形狀 `(date, stock_id, close, Trading_Volume, Trading_money)`（原料包只含池內檔）。"""
    return [(b.tpe_date, sid, r.get("close"), r.get("Trading_Volume"), r.get("amount")) for sid, r in b.stocks.items()]


def rebuild_from_bundles(bundles: Sequence[tuple[str, Path | RS.DayBundle]], pool: PitPool,
                         factors: Mapping[str, tuple[list[str], list[float]]], *, data_version: str, window: int,
                         expect_pool_at: str | None = None, expect_pool: frozenset[str] | None = None,
                         features: FeatureStore | None = None, entrants: Mapping[str, Entrant] | None = None,
                         pool_exempt: frozenset[str] = frozenset(),
                         pool_reset_ok: frozenset[str] = frozenset(),
                         on_day: Callable[[str, RS.WindowCache], None] | None = None,
                         ) -> tuple[RS.WindowCache, AdvTracker, dict[str, Any]]:
    """依日序 ingest 全部 `bundles`（升冪、不可重複；每項是 `(日期, 檔案路徑)` 或 `(日期, 已讀入的 DayBundle)`）。

    `entrants`（§7.7 甲）：ingest 每一日前以 `merge_entrants` 把該日缺 sid 的 `stocks` 補上側檔列（只補缺、不覆蓋、
    磁碟原料包不動）。`pool_exempt`：T 當日排名池斷言**不比**這些檔（entrants 側檔補進來的檔在狀態鏈裡沒有滿窗的
    ADV 歷史，呼叫端在重建後以 `AdvTracker.adopt` 把重算結果寫回狀態鏈，見 `run_offline`）。
    `pool_reset_ok`（上市轉換守門，§7.8.10／§7.8.11）：T 日斷言不一致的檔若在此集合內，不拒算、記進
    `diag["pool_transition_reset"]`，並把新池重算的（只吃到 T−1）成交值 deque 放進 `diag["reset_history"]`，由 `run_offline`
    處理狀態鏈（歷史為空→重設；非空→依新池重播、做不到才重設並 adopt，2026-12-08 裁定）；不在此集合的不一致照舊拒算。
    `on_day`（§7.8.11 重播用）：每日 `wc.ingest` 之後以 `(日期, wc)` 呼叫一次；省略＝不呼叫、行為與原本逐字相同。
    **斷言只比 T 日在池的檔**（兩側 `eligible()` 各取 ∩ `pool.listed_ids(T)` 再比，2026-09-15 出池側修法、2026-09-16 隨 PIT 池改
    帶 T）：出池／下市的檔在狀態鏈 `cross.adv` 裡仍有 deque（每日補 0 自然衰減，最長 59 個交易日仍合格），重建依現行 pool
    過濾從未追蹤它，不取交集會把每一次下市都判成「狀態鏈已斷」而拒算（合成世界實測 rc 2 連續到底）。鏈上那條 deque 刻意不動。

    兩個 `AdvTracker`，各餵各的、**不可混**（參考路徑本來就是兩個獨立 tracker）：
    - `adv_feat`：餵 `feed.day_records` 的成交值（有成交即收）＝`scan_features.py` 的 tracker，供 features 的 `P_cs` 池；
    - `adv_score`：餵 `WindowCache.ingest` 的 `today_amounts`（所屬市場有指數列且 amount 非 None）＝`replay_step.step` 內
      `cross.adv.push_day(T, wc.today_amounts)` 的口徑。**`expect_pool` 只與 `adv_score` 比**——`expect_pool_at`＝T 時，
      T 的 `adv_score.eligible()`（只吃到 T−1）必須等於 `expect_pool`（`CrossDayState.adv.eligible()`），否則 `DailyCoreError`。
      拿 `adv_feat` 比會在「某市場缺指數列」或 `amount` 為 None 的日子誤報（2026-09-14 驗收指出）。
    `features` 給定時逐日 features 寫進它（呼叫端持有、可讀回比對）；省略則用記憶體 FeatureStore、結束即丟。"""
    wc = RS.WindowCache(pool, factors, window=window)
    scanner, adv_feat, adv_score = DailyScanner(), AdvTracker(), AdvTracker()
    fs = features if features is not None else FeatureStore(Path(":memory:"))
    diag: dict[str, Any] = {"n_bundles": len(bundles), "first": bundles[0][0] if bundles else None,
                            "last": bundles[-1][0] if bundles else None, "index_missing_days": 0}
    last = None
    ents = {sid: e for sid, e in (entrants or {}).items() if sid in pool and e.days}
    diag["entrants_merged"] = 0
    try:
        for d, path in bundles:
            if last is not None and d <= last:
                raise DailyCoreError(f"原料包日期未嚴格升冪：{d} ≤ {last}")
            last = d
            b = path if isinstance(path, RS.DayBundle) else B.read_bundle(path)
            if b.tpe_date != d:
                raise DailyCoreError(f"原料包 {path} 內容日期 {b.tpe_date} ≠ 檔名日期 {d}")
            n_before = len(b.stocks)
            b = merge_entrants(b, ents)                                  # 側檔只補缺；features 三 dict 一律換新
            diag["entrants_merged"] += len(b.stocks) - n_before
            rank_pool = adv_feat.eligible()                             # PIT：先取（只吃到 d−1）
            if expect_pool_at is not None and d == expect_pool_at:
                in_pool = pool.listed_ids(d)                                 # PIT：T 日在池（靜態合格 ∧ T 日市場∈{twse,tpex}）
                got = adv_score.eligible() & in_pool
                exp = (expect_pool or frozenset()) & in_pool               # 已出池的檔不比（鏈上 deque 衰減中，重建從未追蹤）
                # 豁免檔在 T 之前（只吃到 T−1）的成交值 deque 快照：呼叫端 `adopt` 進狀態鏈用。**必須取在 ingest T 之前**——
                # 狀態鏈的 `cross.adv` 在 `step(T)` 內才 push T，拿迴圈結束後（已含 T）的 deque 會多一格
                diag["exempt_history"] = {sid: adv_score.history_of(sid) for sid in sorted(pool_exempt) if adv_score.history_of(sid)}
                # 上市轉換守門（§7.8.10／§7.8.11）：不一致的檔若落在 `pool_reset_ok`（呼叫端以 `transition_suspects` 判定「可歸因於池轉換表
                # 變動」）就不拒算、交回呼叫端處理；其餘不一致照舊 DailyCoreError。`pool_reset_ok` 空＝與守門前逐字相同的行為。
                diff = (got ^ exp) - pool_exempt
                reset = diff & pool_reset_ok
                skip = pool_exempt | reset
                if got - skip != exp - skip:
                    raise DailyCoreError(f"{d} 的排名池不一致：原料包重算 {len(got)} 檔 vs 狀態快照 {len(exp)} 檔（只比現行池內）"
                                         f"（只在重算 {sorted(got - exp - skip)[:5]}／只在快照 {sorted(exp - got - skip)[:5]}）"
                                         f"——種子原料包不足 {adv_score.window}+1 日，或狀態鏈已斷")
                # 新池重算的成交值 deque（只吃到 T−1，取在 ingest T 之前，理由同 `exempt_history`）：空＝新池下 T 前不在池（例 6467）；
                # 非空（例 7710：轉換生效日落在 (T−60, T) 內）原本拒算交人工，2026-12-08 使用者裁定改為自動處理（§7.8.11）
                if reset:
                    diag["pool_transition_reset"] = sorted(reset)
                    diag["reset_history"] = {sid: adv_score.history_of(sid) for sid in sorted(reset)}
            recs, amounts = F.day_records(d, _price_rows(b), pool, factors, rank_pool=rank_pool)
            out = scanner.push_day(d, recs, _index_close(b))
            if out.index_missing:
                diag["index_missing_days"] += 1
            fs.write_day(out, data_version, rank_pool_size=len(rank_pool), adv_tracked=adv_feat.n_tracked, adv_ready=adv_feat.n_ready)
            for m in MARKETS:
                b.breadth[m] = fs.day_breadth(data_version, m, d)
                b.industry[m] = fs.day_industry(data_version, m, d)
                b.p_cs[m] = fs.day_p_cs(data_version, m, d)
            wc.ingest(b)
            if on_day is not None:
                on_day(d, wc)
            adv_feat.push_day(d, amounts)                               # PIT：後推
            adv_score.push_day(d, wc.today_amounts)
    finally:
        if features is None:
            fs.close()
    if wc.last_date is None:
        raise DailyCoreError("沒有任何原料包可重建")
    return wc, adv_score, diag


# ---------------------------------------------------------------------------
# 計分＋落地
def scores_payload(res: ST.StepResult, *, data_version: str, params_sha: str) -> dict:
    rows = [{"model_version": mv, **flat} for mv, flat in res.all_rows()]
    rows.sort(key=lambda r: (str(r.get("market")), str(r.get("stock_id")), str(r.get("horizon")), str(r["model_version"])))
    return {"schema": FILE_SCHEMA, "tpe_date": res.tpe_date, "data_version": data_version, "text_version": TEXT_VERSION,
            "params_sha": params_sha, "rows": rows, "diag": dict(res.diag)}


def scores_path(root: Path, T: str) -> Path:
    return Path(root) / SCORES_DIR / f"{T}.json"


def pending_dates(root: Path, cross: RS.CrossDayState) -> list[tuple[str, Path]]:
    """狀態快照之後、已有原料包但尚未計分的日子（升冪）。"""
    last = cross.last_date or ""
    return [(d, p) for d, p in B.list_bundles(Path(root)) if d > last]


def transition_suspects(pool_rows: Iterable[Mapping[str, Any]], pool: PitPool, held_dates: Sequence[str], T: str) -> frozenset[str]:
    """上市轉換守門（`docs/P2-DAILY-PLAN.md` §7.8.10）：哪些靜態池內代號的「排名池不一致」**可歸因於池轉換表變動**。

    `cross.json` 不記錄它是在哪一份池快照下累積的（只有 adv／二爻／遲滯狀態），所以無法直接比「舊池 vs 新池」的轉換表；
    改以本次池（`data/pool.json`）本身判斷「這檔的轉換表在本次重建涵蓋的日子裡有沒有作用」，兩個條件任一成立即算：
    ①**轉換落在持有原料包的區間內**：`pool.transitions[sid]` 有生效日 `e` 滿足 `held_dates[0] < e ≤ T`——重建時這檔的市場桶
      （含興櫃期一律不在池，Q12）在區間內改變，換一份快照（轉換日不同、或原本判成沒有轉換）就會讓重建的 ADV 與狀態鏈分岔；
    ②**快照有同日跨市場平手**：同一代號同一 `date` 有 ≥2 個不同 `type` 的列（6467 的 10-20 快照：`emerging`＋`twse` 同日）——
      轉換表取決於 `_pick` 第 ③ 層 tie-break（「優先 twse」，無語意依據），下一份快照很可能改判。
    兩者都不成立的代號（轉換表在整段重建區間內恆定、快照也無平手）出現不一致，就不是池轉換造成的，`rebuild_from_bundles` 照舊拒算。
    **只在不一致時才查**：本集合非空不會觸發任何動作，沒有不一致的日子輸出與守門前逐位相同。"""
    first = held_dates[0] if held_dates else T
    out: set[str] = set()
    for sid, seq in pool.transitions.items():
        if any(e is not None and first < e <= T for e, _ in seq[1:]):
            out.add(sid)
    types: dict[tuple[str, str], set[str]] = {}
    for r in pool_rows:
        sid = str(r.get("stock_id") or "")
        if sid in pool:
            types.setdefault((sid, str(r.get("date") or "")), set()).add(str(r.get("type") or ""))
    out.update(sid for (sid, _), ts in types.items() if len(ts) > 1)
    return frozenset(out)


def reset_stock_state(cross: RS.CrossDayState, sid: str, history: Sequence[float]) -> None:
    """上市轉換守門的重設（§7.8.10，＝#138 手工清法的程式版）：該檔的 per-stock 狀態全部清掉——`stock_line2`／`stock_lines` 的
    `<sid>|<horizon>` 鍵、`cross.adv` 的 deque——再依新池重算的 60 日成交值（只吃到 T−1）重新 `adopt`；重算為空（新池下 T 前不在池，
    例 6467 興櫃轉上市）就不留 deque，T 起從零累積。大盤列（`market_*`）不動。非空 `history`＝§7.8.11 的退路（做不到重播時）：
    ADV 與新池重算一致，但二爻歷史與遲滯從 T 重新起算（與參考路徑會有數日差，使用者 2026-12-08 裁定接受）。"""
    pre = f"{sid}|"
    for d in (cross.stock_line2, cross.stock_lines):
        for k in [k for k in d if k.startswith(pre)]:
            del d[k]
    if history:
        cross.adv.adopt(sid, history)
    else:
        cross.adv.drop(sid)


# ---------------------------------------------------------------------------
# 上市轉換守門的重播（§7.8.11，2026-12-08 使用者裁定）：嫌疑檔新池重算歷史非空時，以新池把該檔的 per-stock 狀態重算一遍
REPLAY_NOT_WARM = "replay_start_not_warm"        # 起算日之前的持有包不足 `window` 份：那幾天的視窗與參考路徑不保證相同
REPLAY_PREDATES = "listed_at_oldest_bundle"      # 新池下最舊持有包當天就在池：狀態早於持有包，無從自起點重播


class _StepView:
    """`WindowCache` 的唯讀視圖：`stock_ids_today()` 只回指定代號，其餘屬性原樣轉給底層。給 `replay_step.step` 用——
    計分仍走**唯一的計分入口**（不另寫一份個股計分流程），只是個股迴圈縮到要重播的那幾檔。"""

    def __init__(self, wc: RS.WindowCache, sids: frozenset[str]) -> None:
        self._wc, self._sids = wc, sids

    def stock_ids_today(self) -> list[str]:
        return [s for s in self._wc.stock_ids_today() if s in self._sids]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._wc, name)


def replay_plan(pool: PitPool, held_dates: Sequence[str], sids: Iterable[str], window: int) -> tuple[dict[str, str], dict[str, str]]:
    """哪些檔可以重播 → `(可重播 {sid: 起算日}, 不可重播 {sid: 原因})`。`held_dates`＝T 之前（不含 T）的持有包日期，升冪。

    可重播的條件（兩條都要）：①新池下**最舊持有包當天不在池**——該檔的 per-stock 狀態（二爻歷史、遲滯、ADV）在參考路徑同池下
    是從「持有區間內第一個在池日」由空狀態起算的，重播有確定的起點；②該起算日之前至少有 `window` 份持有包——每日班的 parity
    前提是視窗已由足量原料包填滿（`BUNDLE_KEEP`＝`window`+160 的後 160 是停牌／缺口餘裕），起算日太靠近最舊包時那幾天的視窗
    不保證與參考路徑相同。不合條件者由呼叫端退回 `reset_stock_state`（重設並 adopt 重算的 ADV）。"""
    ok: dict[str, str] = {}
    no: dict[str, str] = {}
    for sid in sorted(sids):
        if not held_dates or pool.listed(sid, held_dates[0]) is not None:
            no[sid] = REPLAY_PREDATES
            continue
        i = next((i for i, d in enumerate(held_dates) if pool.listed(sid, d) is not None), None)
        if i is None or i < int(window):
            no[sid] = REPLAY_NOT_WARM
        else:
            ok[sid] = held_dates[i]
    return ok, no


def replay_stock_state(bundles: Sequence[tuple[str, Path | RS.DayBundle]], pool: PitPool,
                       factors: Mapping[str, tuple[list[str], list[float]]], starts: Mapping[str, str],
                       ps: Mapping[str, Any], model_version: Mapping[str, str], *, data_version: str, window: int,
                       fundamentals: ST.FundamentalsProvider | None = None,
                       entrants: Mapping[str, Entrant] | None = None) -> tuple[RS.CrossDayState, int]:
    """以新池把 `starts` 各檔的 per-stock 狀態重算一遍：再重建一次 `bundles`（＝T 之前的持有包），自最早起算日起每日在一份
    **空的** `CrossDayState` 上跑 `replay_step.step`（個股迴圈經 `_StepView` 縮到這幾檔）。回 `(那份狀態, 重播日數)`——其中
    `stock_line2`／`stock_lines` 的 `<sid>|<h>` 鍵即參考路徑同池、同一批原料包會算出的值（合成世界逐位相同，
    `tests/test_daily_core.py::test_guard_replays_nonempty_history_equals_reference`）。

    為什麼空狀態就夠：個股計分只讀自己的 `stock_line2` 歷史與遲滯（起算日之前該檔不在池＝參考路徑也是空的）、以及當日大盤
    `direction_score`；後者只由視窗算出，不讀跨日狀態（大盤二爻 T−5 只進旗標 `market_flags`，不進分數）。大盤列與其他個股
    的狀態一律不取用、不寫回。"""
    scratch = RS.CrossDayState()
    first = min(starts.values())
    sids = frozenset(starts)
    n = 0

    def on_day(d: str, wc: RS.WindowCache) -> None:
        nonlocal n
        if d >= first:
            ST.step(d, _StepView(wc, sids), scratch, ps, data_version=data_version, text_version=TEXT_VERSION,  # type: ignore[arg-type]
                    model_version=model_version, fundamentals=fundamentals)
            n += 1

    rebuild_from_bundles(bundles, pool, factors, data_version=data_version, window=window, entrants=entrants, on_day=on_day)
    return scratch, n


def adopt_replayed_state(cross: RS.CrossDayState, scratch: RS.CrossDayState, sid: str, history: Sequence[float]) -> None:
    """把 `replay_stock_state` 算出的該檔狀態換進狀態鏈：先 `reset_stock_state`（清舊鍵、adopt 新池重算的 ADV），再抄入重播的
    二爻歷史與遲滯。只動這一檔的鍵。"""
    reset_stock_state(cross, sid, history)
    pre = f"{sid}|"
    for src, dst in ((scratch.stock_line2, cross.stock_line2), (scratch.stock_lines, cross.stock_lines)):
        for k, v in src.items():
            if k.startswith(pre):
                dst[k] = list(v)


def run_offline(root: Path, T: str | None = None, *, window: int = RS.WINDOW_N, fundamentals: bool = True,
                bundles: Sequence[tuple[str, RS.DayBundle]] | None = None) -> dict[str, Any]:
    """對 `root` 內狀態快照之後的原料包逐日計分到 `T`（省略＝全部待計分日）。每日：重建（ingest ≤ 該日全部原料包）→
    `step` → 寫 `data/scores/<日>.json` → 覆寫 `data/state/cross.json`。回傳摘要（各日列數、視窗診斷）。

    `bundles`：呼叫端已用 `load_bundles` 讀進記憶體的全部原料包（每日班內與 entrants 偵測共用同一次載入）；省略則逐檔
    串流讀取（行為與原本相同）。**entrants 側檔一律由本函式自 `data/entrants/` 讀入**並在重建時併入（只補缺）；側檔
    補進來、但狀態鏈 `cross.adv` 尚無滿窗歷史的檔，重建後以重算的 60 日成交值 `adopt` 進狀態鏈（否則 T 當日排名池
    斷言會把「側檔已知、狀態鏈未知」的檔誤判成狀態鏈已斷，且該檔的 `in_rank_pool` 會與參考路徑不同 60 日）。"""
    root = Path(root)
    pool_doc, pool = load_pool_file(root / POOL_FILE)
    _, factors, fstat = load_factors_file(root / FACTORS_FILE)
    cross = load_state(root / STATE_FILE)
    dv = str(cross.meta.get("data_version") or "")
    if not dv:
        raise DailyCoreError(f"狀態快照 {root / STATE_FILE} 的 meta 沒有 data_version（種子須由 export_seed 產出）")
    ps = {m: build_params(m) for m in MARKETS}
    mv = {m: ps[m].model_version() for m in MARKETS}
    params = build_params_payload(mv, window, cross.adv, fundamentals=fundamentals)
    sha = params_fingerprint(params)
    check_snapshot_meta(cross, window=window, params_sha=sha, path=root / STATE_FILE)
    pend = pending_dates(root, cross)
    if T is not None:
        if T not in {d for d, _ in pend}:
            raise DailyCoreError(f"{T} 不是待計分日（快照 last_date={cross.last_date}，待計分={[d for d, _ in pend]}）")
        pend = [(d, p) for d, p in pend if d <= T]
    if not pend:
        return {"data_version": dv, "days": [], "note": f"快照 last_date={cross.last_date}，沒有待計分的原料包"}
    provider = None
    if fundamentals:
        cal = load_calendar_dates(root / CALENDAR_TPE_FILE)
        _, bridge = load_fundamentals_file(root / FUND_FILE, pool, cal)
        provider = bridge.provider()
    all_bundles: Sequence[tuple[str, Any]] = bundles if bundles is not None else B.list_bundles(root)
    good, bad = read_entrants(root)
    entrants = {sid: e for sid, e in good.items() if sid in pool}
    bad_in_pool = frozenset(sid for sid in bad if sid in pool)
    days: list[dict[str, Any]] = []
    for d, _ in pend:
        held = [(x, p) for x, p in all_bundles if x <= d]
        exempt = frozenset(sid for sid in entrants if len(cross.adv.history_of(sid)) < cross.adv.window)
        # 壞側檔的檔也不比：狀態鏈可能早已 adopt 過它的 ADV 歷史（合格），這班重建沒有側檔→不合格，比了就是假的「狀態鏈已斷」。
        # 鏈上 deque 不動（只有好側檔的 `exempt` 才 adopt），下一班側檔重抓好了兩側自然一致
        suspects = transition_suspects(pool_doc["rows"], pool, [x for x, _ in held], d)
        wc, adv, rdiag = rebuild_from_bundles(held, pool, factors, data_version=dv, window=window,
                                              expect_pool_at=d, expect_pool=cross.adv.eligible(),
                                              entrants=entrants, pool_exempt=exempt | bad_in_pool,
                                              pool_reset_ok=suspects)
        # 上市轉換守門（§7.8.10／§7.8.11）：可歸因於池轉換表變動的不一致 → 不拒算，改寫該檔 per-stock 狀態；必須在 entrants adopt 之前。
        # 新池重算歷史為空（T 前不在池）→ 重設；非空 → 依新池重播（做不到、或重播本身失敗 → 重設並 adopt 重算的 ADV）
        reset_hist = rdiag.pop("reset_history", {})
        resets = list(rdiag.pop("pool_transition_reset", []))
        detail: dict[str, dict[str, Any]] = {sid: {"mode": "reset", "adv_days": len(reset_hist.get(sid, []))} for sid in resets}
        plan, no = replay_plan(pool, [x for x, _ in held[:-1]], [sid for sid in resets if reset_hist.get(sid)], window)
        scratch = None
        if plan:
            try:
                scratch, n_rep = replay_stock_state(held[:-1], pool, factors, plan, ps, mv, data_version=dv, window=window,
                                                    fundamentals=provider, entrants=entrants)
            except Exception as e:                                        # noqa: BLE001 — 重播是盡力而為：失敗就退回重設，不得讓整班中止（§7.8.11）
                no.update({sid: f"replay_failed:{type(e).__name__}" for sid in plan})
        for sid in resets:
            if scratch is not None and sid in plan:
                adopt_replayed_state(cross, scratch, sid, reset_hist[sid])
                detail[sid].update(mode="replay", replay_from=plan[sid], replay_days=n_rep)
            else:
                reset_stock_state(cross, sid, reset_hist.get(sid, []))
                if sid in no:
                    detail[sid]["reason"] = no[sid]
        rdiag["pool_transition_reset"] = resets
        rdiag["pool_transition_detail"] = detail
        adopted = []
        for sid, hist in sorted(rdiag.pop("exempt_history", {}).items()):
            if sid in exempt and sid not in resets and hist != cross.adv.history_of(sid):
                cross.adv.adopt(sid, hist)                                # 狀態鏈採用「側檔＋原料包」重算的 60 日成交值（＝參考路徑）
                adopted.append(sid)
        rdiag["entrants"] = sorted(entrants)
        rdiag["entrants_adopted"] = adopted
        res = ST.step(d, wc, cross, ps, data_version=dv, text_version=TEXT_VERSION, model_version=mv, fundamentals=provider)
        out = write_json(scores_path(root, d), scores_payload(res, data_version=dv, params_sha=sha))
        cross.meta = {**cross.meta, "window": int(window), "params_sha": sha, "data_version": dv}
        save_state(root / STATE_FILE, cross)
        days.append({"date": d, "rows": len(res.all_rows()), "scores_file": str(out), "rebuild": rdiag,
                     "elapsed_ms": res.diag.get("elapsed_ms"), "pool_transition_reset": resets,
                     "pool_transition_detail": detail})
    return {"data_version": dv, "days": days, "factors": fstat, "params_sha": sha,
            "entrant_warnings": [bad[sid] for sid in sorted(bad)]}
