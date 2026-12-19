"""每日班端到端（D-2b：`daily_fetch`＋`daily_pipeline`＋`scripts/daily_run.py`＋`daily.yml`）——假 FinMind／假官方端點由合成 SQLite 供給。

驗收（`docs/P2-DAILY-PLAN.md` §7.4.2）：①原料包位元組＝`ReplaySource.read_day`、分數與參考 `scores.db` 0 差異、狀態鏈自接；
②waiting 路徑；③補跑與 `--max-days`；④pool 不變不改寫／除權息追加／基本面合併與參考相等；⑤日曆追加；⑥workflow 欄位。
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import daily_run as DR  # noqa: E402
import diff_scores as DS  # noqa: E402
import export_seed as ES  # noqa: E402
import replay_scores as RP  # noqa: E402
import scan_features as SF  # noqa: E402
from iching import bundle_io as B  # noqa: E402
from iching import calendar as CAL  # noqa: E402
from iching import daily_core as DC  # noqa: E402
from iching import daily_fetch as DF  # noqa: E402
from iching import daily_pipeline as DP  # noqa: E402
from iching import replay_io as RIO  # noqa: E402
from iching.fm import TransientError  # noqa: E402
from iching.scores_io import ScoreStore  # noqa: E402
from iching.store import Store  # noqa: E402
from synth_db import CAPRED_SID, DAYS, DV, PAR_SID, SPLIT_SID, add_adjust_source_rows, build_full  # noqa: E402

WINDOW, K = 30, 60
META_COLS = {"row_hash", "cov_key", "data_version", "extra"}
TABLES = {
    "TaiwanStockPrice": [("prices", "raw_index_price"), ("prices", "raw_price_daily")],
    "TaiwanStockInfo": [("universe", "raw_stock_info")],
    "TaiwanStockDividendResult": [("prices", "raw_dividend_result")],
    "TaiwanStockCapitalReductionReferencePrice": [("prices", "raw_cap_reduction")],
    "TaiwanStockSplitPrice": [("prices", "raw_split_price")],
    "TaiwanStockParValueChange": [("prices", "raw_par_value_change")],
    "TaiwanStockInstitutionalInvestorsBuySell": [("chips", "raw_inst_buysell")],
    "TaiwanStockMarginPurchaseShortSale": [("chips", "raw_margin")],
    "TaiwanStockShareholding": [("chips", "raw_shareholding")],
    "TaiwanDailyShortSaleBalances": [("chips", "raw_short_sale_balance")],
    "TaiwanStockTotalMarginPurchaseShortSale": [("market", "raw_total_margin")],
    "TaiwanFuturesInstitutionalInvestors": [("market", "raw_futures_inst")],
    "TaiwanFuturesDaily": [("market", "raw_futures_daily")],
    "TaiwanOptionVix": [("market", "raw_vix")],
    "USStockPrice": [("market", "raw_us_index")],
    "TaiwanExchangeRate": [("market", "raw_fx_usd")],
    "TaiwanStockMonthRevenue": [("fundamentals", "raw_month_revenue")],
    "TaiwanStockFinancialStatements": [("fundamentals", "raw_financial_statements")],
}
OFFICIAL_TABLES = {"BFI82U": ("raw_twse_bfi82u", "day"), "FMTQIK": ("raw_twse_fmtqik", "month"),
                   "insti/summary": ("raw_tpex_inst_summary", "day"), "tradingIndex": ("raw_tpex_trading_index", "month")}
# 合成 DB 刻意沒有借券／集保／TPEx 官方兩表 → 這些不列核心
REQUIRED = tuple(x for x in DF.CORE_REQUIRED if x not in ("shareholding", "short_sale", "official_inst:tpex", "official_amount:tpex"))


class FakeFM:
    """`get(dataset, **params)`：從合成 raw_* 表依 data_id／日期區間取列，回 FinMind 原欄名 dict。`blackout` 模擬未落地。"""

    def __init__(self, cache: Path) -> None:
        self.cache = cache
        self.blackout: set[tuple[str, str]] = set()
        self.extra_info: list[dict] = []
        self.hide_info: set[str] = set()                 # TaiwanStockInfo 快照暫時**不含**這些代號（模擬尚未入池／已出池）
        self.fail_data_ids: set[str] = set()             # 帶 data_id 的 per-stock 查詢對這些代號丟例外（模擬抓取失敗）
        self.calls: list[tuple[str, dict]] = []

    def _rows(self, db: str, table: str) -> list[dict]:
        con = sqlite3.connect(f"file:{self.cache / (db + '.db')}?mode=ro", uri=True)
        try:
            if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                return []
            con.row_factory = sqlite3.Row
            return [{k: v for k, v in dict(r).items() if k not in META_COLS} for r in con.execute(f'SELECT * FROM "{table}"')]
        finally:
            con.close()

    def get(self, dataset: str, **params):
        self.calls.append((dataset, dict(params)))
        did, s, e = params.get("data_id"), params.get("start_date"), params.get("end_date")
        if did is not None and did in self.fail_data_ids:
            raise TransientError(f"{dataset} {did}: simulated failure")
        if dataset == "TaiwanStockDividendResult" and did is None and s is not None:
            e = s                                    # 模擬 FinMind 實況（2026-09-15 RCA）：全市場區間查詢**只回 start_date 當天**的列
        out = []
        for db, table in TABLES[dataset]:
            for r in self._rows(db, table):
                if did is not None and did not in (r.get("stock_id"), r.get("futures_id"), r.get("currency")):
                    continue
                d = r.get("date")
                if s is not None and (d is None or str(d) < s):
                    continue
                if e is not None and (d is None or str(d) > e):
                    continue
                if (dataset, str(d)) in self.blackout:
                    continue
                out.append(r)
        if dataset == "TaiwanStockInfo":
            out += list(self.extra_info)
            out = [r for r in out if r.get("stock_id") not in self.hide_info]
        return out


class FakeOC:
    def __init__(self, cache: Path) -> None:
        self.cache = cache

    def get(self, url: str, params: dict):
        for frag, (table, kind) in OFFICIAL_TABLES.items():
            if frag in url:
                break
        else:
            raise AssertionError(url)
        if kind == "day":
            raw = params.get("dayDate") or params.get("date")
            key = f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}" if "-" not in raw and "/" not in raw else raw.replace("/", "-")
            where, val = "date=?", key
        else:
            raw = params["date"].replace("/", "")
            where, val = "month=?", raw[:6]
        con = sqlite3.connect(f"file:{self.cache / 'market.db'}?mode=ro", uri=True)
        try:
            if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                return 404, None, ""
            row = con.execute(f'SELECT body FROM "{table}" WHERE {where}', (val,)).fetchone()
        finally:
            con.close()
        if row is None:
            return 404, None, ""
        return 200, json.loads(row[0]), row[0]


def fetcher_for(cache: Path, fm: FakeFM | None = None, **kw) -> DF.Fetcher:
    kw.setdefault("price_min_rows", 1)                                   # 合成 DB 每日只有 7 列，真實門檻 1500 只在生產用
    kw.setdefault("required", REQUIRED)                                  # 借券守門測試自己把 short_sale 加回必要集
    return DF.Fetcher(fm or FakeFM(cache), FakeOC(cache), **kw)


@pytest.fixture(scope="module")
def world(tmp_path_factory) -> dict:
    base = tmp_path_factory.mktemp("dailyrun")
    cache, repo = base / "cache", base / "repo"
    build_full(cache)
    # 參考層「事先知道」的除權息事件：2330 在 DAYS[K+2] 除息（每日班要在當天才抓到並追加）
    with Store(cache / "prices.db") as p:
        p.record_success("dividend_result", "raw_dividend_result", "2330:2020",
                         [{"date": DAYS[K + 2], "stock_id": "2330", "before_price": 400.0, "after_price": 396.0}], DV, "TaiwanStockDividendResult")
    # 裁定 #51 三源（同樣「事先知道」）：1101 減資 K+3、2330 分割（＋面額變更表同鍵副本）K+4、6488 面額變更 K+5
    adj_ev = add_adjust_source_rows(cache, capred_i=K + 3, split_i=K + 4, par_i=K + 5)
    assert SF.main(["--cache-dir", str(cache), "--quiet", "--allow-short-warmup", "--warmup-days", "0"]) == 0
    assert RP.main(["--cache-dir", str(cache), "--window", str(WINDOW), "--to", DAYS[K], "--quiet"]) == 0
    state_k = base / "state_k.json"
    shutil.copy(cache / "scores.db.state.json", state_k)
    assert RP.main(["--cache-dir", str(cache), "--window", str(WINDOW), "--resume", "--quiet"]) == 0
    src = RIO.ReplaySource(cache, DV, window=WINDOW)
    dates = src.trading_dates()
    CAL.write_calendar_json(repo / DC.CALENDAR_TPE_FILE, CAL.calendar_payload("tpe", dates, DV))
    us_dates = sorted({d for d, *_ in src.read_day(DAYS[K]).us})     # 種子前的美股日
    CAL.write_calendar_json(repo / DP.CALENDAR_US_FILE, CAL.calendar_payload("us", us_dates, DV))
    src.close()
    assert ES.main(["--cache-dir", str(cache), "--out", str(repo), "--window", str(WINDOW), "--state", str(state_k)]) == 0
    # 模擬「種子匯出時還不知道」：把 K+2 的除息列與 2330 的 2020-03 月營收列從種子拿掉
    fpath = repo / DC.FACTORS_FILE
    fd = json.loads(fpath.read_text(encoding="utf-8"))
    known_later = {("2330", DAYS[K + 2]), *adj_ev.values()}                      # 除息＋三源事件都要由每日班當班抓到
    fd["rows"] = [r for r in fd["rows"] if (r[0], r[1]) not in known_later]
    assert fd["sources"] == "div+capred+split+par-1" and len(fd["rows"]) == 1     # 只剩 1101 第 40 日除息
    DC.write_json(fpath, fd)
    upath = repo / DC.FUND_FILE
    ud = json.loads(upath.read_text(encoding="utf-8"))
    ud["monthly"]["2330"] = [r for r in ud["monthly"]["2330"] if r[:2] != [2020, 3]]
    DC.write_json(upath, ud)
    shutil.copytree(repo, base / "repo_seed")                          # 其他測試用的乾淨種子
    return {"cache": cache, "repo": repo, "seed": base / "repo_seed", "state_k": state_k, "adj_ev": adj_ev}


def _run(repo: Path, cache: Path, T: str, fm: FakeFM | None = None, extra: list[str] = (), **kw) -> int:
    return DR.main(["--root", str(repo), "--date", T, "--window", str(WINDOW), *extra], fetcher=fetcher_for(cache, fm, **kw))


def test_chain_end_to_end_bitwise(world):
    repo, cache = world["repo"], world["cache"]
    ref = ScoreStore(cache / "scores.db", readonly=True)
    got = ScoreStore(cache.parent / "daily.db")
    src = RIO.ReplaySource(cache, DV, window=WINDOW)
    for d in DAYS[: K + 1]:
        src.read_day(d)                                                # 讓參考 ReplaySource 的美股／匯率游標走到 K
    pool_bytes = (repo / DC.POOL_FILE).read_bytes()
    try:
        got.set_params(DV, ref.params_of(DV))
        # 第一次跑 --date K+2：狀態在 K → 一次補 K+1、K+2（順序）；之後逐日
        fm0 = FakeFM(cache)
        assert _run(repo, cache, DAYS[K + 2], fm0) == 0
        assert sorted(p.name for p in (repo / DC.SCORES_DIR).iterdir()) == [f"{DAYS[K + 1]}.json", f"{DAYS[K + 2]}.json"]
        # 月營收查詢：每個補跑日 d 的本月窗＝`[月首, d]`（部分窗、end_date 不在未來），上月為整月窗；起點一律月首
        mr_calls = [p for d_, p in fm0.calls if d_ == "TaiwanStockMonthRevenue"]
        assert mr_calls == [q for d_ in (DAYS[K + 1], DAYS[K + 2])
                            for q in ({"start_date": "2020-03-01", "end_date": "2020-03-31"}, {"start_date": "2020-04-01", "end_date": d_})]
        # 種子刻意拿掉的 2330 2020-03 月營收（date=2020-04-01＝本月 1 日公布）：T 當班就併進 fundamentals.json
        fj = json.loads((repo / DC.FUND_FILE).read_text(encoding="utf-8"))
        assert [2020, 3, 5e9] in fj["monthly"]["2330"]
        # 除權息（2026-09-15 RCA）：FakeFM 只回 start_date 當天 → 逐日單日切片才抓得到 ex_date=T 的事件，且**當班**就進 factors.json
        # （突變：改回單次區間查詢 `[T−7, T]` → 這一條先紅——事件要到 T+7 才進檔，分數逐位比對隨後也紅）
        fd0 = json.loads((repo / DC.FACTORS_FILE).read_text(encoding="utf-8"))
        assert ["2330", DAYS[K + 2], 400.0, 396.0] in fd0["rows"]
        dv_calls = [p for d_, p in fm0.calls if d_ == "TaiwanStockDividendResult"]
        assert dv_calls == [{"start_date": d_, "end_date": d_} for T_ in (DAYS[K + 1], DAYS[K + 2])
                            for d_ in DF.dividend_days(T_, DF.DIVIDEND_LOOKBACK_DAYS)]     # 每日 lookback+1 次、start=end
        assert len(dv_calls) == 2 * (DF.DIVIDEND_LOOKBACK_DAYS + 1)
        fm1 = FakeFM(cache)
        for i in range(K + 3, len(DAYS)):
            assert _run(repo, cache, DAYS[i], fm1) == 0
        # 裁定 #51：三源各一次區間查詢 `[T−7, T]`、不帶 data_id；事件在恢復買賣日**當班**進 factors.json（K+3／K+4／K+5），
        # 分割×面額變更同鍵只留一列（split），parvalue 獨有的 6488 保留；檔仍 4 欄＋`sources`
        for ds_ in ("TaiwanStockCapitalReductionReferencePrice", "TaiwanStockSplitPrice", "TaiwanStockParValueChange"):
            calls = [p for d_, p in fm1.calls if d_ == ds_]
            assert calls == [{"start_date": DF.days_before(DAYS[i], DF.FACTOR_LOOKBACK_DAYS), "end_date": DAYS[i]} for i in range(K + 3, len(DAYS))]
        fd1 = json.loads((repo / DC.FACTORS_FILE).read_text(encoding="utf-8"))
        ev = world["adj_ev"]
        assert [r for r in fd1["rows"] if (r[0], r[1]) == ev["capred"]] == [[CAPRED_SID, DAYS[K + 3], 100.0, 200.0]]
        assert [r for r in fd1["rows"] if (r[0], r[1]) == ev["split"]] == [[SPLIT_SID, DAYS[K + 4], 400.0, 100.0]]
        assert [r for r in fd1["rows"] if (r[0], r[1]) == ev["parvalue"]] == [[PAR_SID, DAYS[K + 5], 60.0, 6.0]]
        assert fd1["sources"] == "div+capred+split+par-1" and all(len(r) == 4 for r in fd1["rows"])
        for i in range(K + 1, len(DAYS)):
            T = DAYS[i]
            refb = src.read_day(T)
            assert B.bundle_path(repo, T).read_bytes() == B.write_bundle(cache.parent / "refb", refb).read_bytes(), T
            js = json.loads((repo / DC.SCORES_DIR / f"{T}.json").read_text(encoding="utf-8"))
            rows = [(r["model_version"], {k: v for k, v in r.items() if k != "model_version"}) for r in js["rows"]]
            got.write_day(DV, T, rows, js["diag"])
            n_common, n_diff, msgs = DS.diff_day(ref, got, DV, T)
            assert n_diff == 0 and n_common == len(rows) > 0, (T, msgs[:5])
        # 狀態鏈終點＝參考
        st_ref = json.loads((cache / "scores.db.state.json").read_text(encoding="utf-8"))
        st_got = json.loads((repo / DC.STATE_FILE).read_text(encoding="utf-8"))
        st_ref.pop("meta"), st_got.pop("meta")
        assert st_got == st_ref
    finally:
        ref.close()
        got.close()
        src.close()
    # ④ pool 不變 → 位元組不變；除權息追加後＝參考 load_factors；基本面合併後＝參考
    assert (repo / DC.POOL_FILE).read_bytes() == pool_bytes
    src = RIO.ReplaySource(cache, DV, window=WINDOW)
    _, factors, fstat = DC.load_factors_file(repo / DC.FACTORS_FILE)
    assert factors == src.factors and fstat == src.factor_stats and "2330" in factors
    assert fstat["stocks"] == 3 and factors[CAPRED_SID][0] == [DAYS[40], DAYS[K + 3]]   # 1101 除息＋減資；2330 除息＋分割；6488 面額
    cal = DC.load_calendar_dates(repo / DC.CALENDAR_TPE_FILE)
    assert cal == src.trading_dates() == DAYS                          # ⑤ 台北日曆逐日追加到終點
    _, pool = DC.load_pool_file(repo / DC.POOL_FILE)
    _, bridge = DC.load_fundamentals_file(repo / DC.FUND_FILE, pool, cal)
    refbr = src.load_fundamentals(cal)
    for sid in refbr.stocks:
        assert bridge.inputs_for(sid, DAYS[-1]) == refbr.inputs_for(sid, DAYS[-1]), sid
    assert [2020, 3] in [r[:2] for r in json.loads((repo / DC.FUND_FILE).read_text(encoding="utf-8"))["monthly"]["2330"]]
    # 法定期限 2020-04-10 起的班次用得到它（as-of 可用日＝期限日起首個交易日），與參考同
    assert ("2020-03", 5e9) in bridge.inputs_for("2330", DAYS[-1])["monthly_revenue"]
    assert ("2020-03", 5e9) not in (bridge.inputs_for("2330", "2020-04-09")["monthly_revenue"] or [])
    us_cal = DC.load_calendar_dates(repo / DP.CALENDAR_US_FILE)
    assert us_cal[-1] == DAYS[-1] and us_cal == sorted(set(us_cal))
    src.close()
    assert not list((repo / B.BUNDLE_DIR).glob("*-waiting.json"))
    # 再跑一次同日＝no-op、rc 0、不改任何檔
    before = {p: p.read_bytes() for p in (repo / "data").rglob("*.json")}
    assert _run(repo, cache, DAYS[-1]) == 0
    assert {p: p.read_bytes() for p in (repo / "data").rglob("*.json")} == before


def test_waiting_when_core_dataset_missing(world, tmp_path):
    repo = tmp_path / "repo"
    shutil.copytree(world["seed"], repo)
    cache = world["cache"]
    fm = FakeFM(cache)
    T = DAYS[K + 1]
    fm.blackout.add(("TaiwanOptionVix", T))
    before = {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()}
    assert _run(repo, cache, T, fm) == 0
    w = DP.waiting_path(repo, T)
    assert w.exists()
    wj = json.loads(w.read_text(encoding="utf-8"))
    assert wj["date"] == T and wj["missing"] == ["vix"]
    assert not B.bundle_path(repo, T).exists() and not (repo / DC.SCORES_DIR).exists()
    after = {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()}
    assert {p for p in after if p != w} == set(before) and all(after[p] == before[p] for p in before if p.name != "pool.json")
    # 補齊後再叫一次：正常、waiting 刪除
    fm.blackout.clear()
    assert _run(repo, cache, T, fm) == 0
    assert not w.exists() and B.bundle_path(repo, T).exists() and (repo / DC.SCORES_DIR / f"{T}.json").exists()


def test_catch_up_limit_and_pool_change(world, tmp_path):
    repo = tmp_path / "repo"
    shutil.copytree(world["seed"], repo)
    cache = world["cache"]
    # 狀態在 K、要跑到 K+3＝3 個待補日 > --max-days 1 → 只跑 K+1、其餘留下次（rc 0）；pool 變動同批驗
    fm = FakeFM(cache)
    fm.extra_info = [{"stock_id": "2412", "type": "twse", "industry_category": "通信網路業", "stock_name": "新", "date": "2026-09-11"}]
    summary = DP.run_pipeline(repo, fetcher_for(cache, fm), upto=DAYS[K + 3], window=WINDOW, max_days=1, log=lambda *_: None)
    assert summary["status"] == "ok" and [x["date"] for x in summary["done"]] == [DAYS[K + 1]]
    assert summary["remaining"] == [DAYS[K + 2], DAYS[K + 3]]
    assert sorted(p.name for p in (repo / DC.SCORES_DIR).iterdir()) == [f"{DAYS[K + 1]}.json"]
    assert json.loads((repo / DC.STATE_FILE).read_text(encoding="utf-8"))["last_date"] == DAYS[K + 1]
    # pool 變動（TaiwanStockInfo 多一檔）→ 改寫 pool.json 且新檔入池
    _, pool = DC.load_pool_file(repo / DC.POOL_FILE)
    assert "2412" in pool
    # 下一次再叫：把剩下兩日補完
    assert _run(repo, cache, DAYS[K + 3], fm, extra=["--max-days", "5"]) == 0
    assert sorted(p.name for p in (repo / DC.SCORES_DIR).iterdir()) == [f"{DAYS[K + i]}.json" for i in (1, 2, 3)]
    # 已處理到 K+1 再叫同日：trading_days_since 為空 → no-op rc 0（週末／假日同一條路）
    assert DR.main(["--root", str(repo), "--date", DAYS[K + 1], "--window", str(WINDOW)], fetcher=fetcher_for(cache, fm)) == 0


def test_daily_workflow_yaml():
    d = yaml.safe_load((ROOT / ".github/workflows/daily.yml").read_text(encoding="utf-8"))
    on = d.get("on") or d.get(True)
    assert list(on) == ["workflow_dispatch"] and "schedule" not in on
    assert d["concurrency"] == {"group": "iching-commit", "cancel-in-progress": False}
    assert d["permissions"] == {"contents": "write", "issues": "write"}
    steps = d["jobs"]["daily"]["steps"]
    run_step = next(s for s in steps if "daily_run.py" in (s.get("run") or ""))
    assert "FINMIND_TOKEN" in run_step["env"] and "secrets.FINMIND_TOKEN" in run_step["env"]["FINMIND_TOKEN"]
    assert run_step["run"].count("--tpex-no-verify") == 2                  # run #2：runner CA 缺 TPEx 中繼憑證
    notify = steps[-1]
    assert notify["uses"] == "./.github/actions/notify-failure" and notify["with"]["pipeline"] == "iching-daily"
    assert notify["if"] == "failure() || cancelled()"
    commit = next(s for s in steps if "git add data runs/collect" in (s.get("run") or ""))
    assert "pull --rebase" in commit["run"]


def test_truncation_guard_writes_waiting(world, tmp_path):
    """上游截斷（200 但只回幾列；回補層 2026-09-10 事故）：列數低於門檻或池覆蓋不足 → `stocks` 列缺 → waiting、不寫包不推進狀態。"""
    repo = tmp_path / "repo"
    shutil.copytree(world["seed"], repo)
    cache = world["cache"]
    T = DAYS[K + 1]
    assert _run(repo, cache, T, price_min_rows=1500) == 0                 # 生產門檻：合成切片 7 列 → 截斷
    w = DP.waiting_path(repo, T)
    assert w.exists() and json.loads(w.read_text(encoding="utf-8"))["missing"] == ["stocks"]
    assert not B.bundle_path(repo, T).exists()
    assert json.loads((repo / DC.STATE_FILE).read_text(encoding="utf-8"))["last_date"] == DAYS[K]
    # 池覆蓋率：只回 1 檔（1/5 < 0.5）也算截斷
    fm = FakeFM(cache)
    orig = fm.get

    def one_stock(dataset, **params):
        rows = orig(dataset, **params)
        return [r for r in rows if r.get("stock_id") == "1101"] if dataset == "TaiwanStockPrice" and "data_id" not in params else rows
    fm.get = one_stock
    assert _run(repo, cache, T, fm, price_min_rows=1) == 0
    assert json.loads(w.read_text(encoding="utf-8"))["missing"] == ["stocks"]
    # 正常門檻下通過、waiting 刪除
    assert _run(repo, cache, T, price_min_rows=1) == 0
    assert not w.exists() and B.bundle_path(repo, T).exists()


def test_price_at_period_end_filled_per_stock_period(world, tmp_path):
    """同一期別 A 先申報、B 隔日申報：B 的期末收盤也要補到（以 (檔, 期別) 計缺，不是以期別計；2026-09-14 驗收抓到）。"""
    repo = tmp_path / "repo"
    shutil.copytree(world["seed"], repo)
    P = "2020-03-31"                                                      # 合法期別（月為 3/6/9/12），種子原料包涵蓋 ≤P
    row = lambda sid: {"stock_id": sid, "date": P, "type": "EPS", "value": 1.0}  # noqa: E731
    DP.update_fundamentals(repo, [], [row("1101")], DV)
    d1 = json.loads((repo / DC.FUND_FILE).read_text(encoding="utf-8"))
    assert P in d1["price_at_period_end"]["1101"] and P not in d1["price_at_period_end"].get("2330", {})
    DP.update_fundamentals(repo, [], [row("2330")], DV)
    d2 = json.loads((repo / DC.FUND_FILE).read_text(encoding="utf-8"))
    assert P in d2["price_at_period_end"]["2330"]                        # 隔日申報者補到
    # 值＝全市場 ≤P 最近原料包日、該檔原始 close（與 replay_io.load_fundamentals 規則同）
    files = [(d, p) for d, p in B.list_bundles(repo) if d <= P]
    ref = B.read_bundle(files[-1][1]).stocks["2330"]["close"]
    assert d2["price_at_period_end"]["2330"][P] == ref


def test_pool_rewritten_only_when_derived_pool_changes(world, tmp_path):
    """TaiwanStockInfo 的 `date` 每天＝抓取日（run #3：3,313 列全改寫、池零變動）→ 不算變動；產業／成員變才改寫。"""
    repo = tmp_path / "repo"
    shutil.copytree(world["seed"], repo)
    cache = world["cache"]
    fm = FakeFM(cache)
    base_rows = fm.get("TaiwanStockInfo")
    before = (repo / DC.POOL_FILE).read_bytes()
    dated = [dict(r, date="2030-01-01") for r in base_rows]
    changed, pool = DP.update_pool(repo, dated, DV)
    assert changed is False and (repo / DC.POOL_FILE).read_bytes() == before and set(pool) == set(DC.load_pool_file(repo / DC.POOL_FILE)[1])
    reclass = [dict(r, industry_category="半導體業") if r["stock_id"] == "1101" else r for r in base_rows]
    changed, pool = DP.update_pool(repo, reclass, DV)
    assert changed is True and pool["1101"]["industry_category"] == "半導體業" and (repo / DC.POOL_FILE).read_bytes() != before
    gone = [r for r in base_rows if r["stock_id"] != "2330"]
    changed, pool = DP.update_pool(repo, gone, DV)
    assert changed is True and "2330" not in pool


def test_prune_bundles_keeps_window_rings_identical(world, tmp_path):
    """修剪到最近 keep 份後，WindowCache 的個股 ring／市場輸入（含美股／匯率序列）與未修剪逐位相同；第一份包承載整段美股／匯率。"""
    import numpy as np
    from iching import replay_state as RS
    full = world["seed"]
    pruned = tmp_path / "pruned"
    shutil.copytree(full, pruned)
    all_files = B.list_bundles(full)
    cut = all_files[-40][0]
    us_dates = {x[0] for _, p in all_files for x in B.read_bundle(p).us if x[0] <= cut}
    r = DP.prune_bundles(pruned, keep=40, window=WINDOW)
    files = B.list_bundles(pruned)
    assert r["deleted"] == len(all_files) - 40 and len(files) == 40 and files[0][0] == cut
    assert r["first_us"] == min(WINDOW, len(us_dates)) and r["first_fx"] == r["first_us"]      # 合成 DB 美股日＝台北日，≤cut 只有 22 個
    assert DP.prune_bundles(pruned, keep=40, window=WINDOW)["deleted"] == 0             # 冪等
    _, pool = DC.load_pool_file(full / DC.POOL_FILE)
    _, factors, _ = DC.load_factors_file(full / DC.FACTORS_FILE)
    wa, _, _ = DC.rebuild_from_bundles(B.list_bundles(full), pool, factors, data_version=DV, window=WINDOW)
    wb, _, _ = DC.rebuild_from_bundles(files, pool, factors, data_version=DV, window=WINDOW)
    T = files[-1][0]
    cross = RS.CrossDayState()
    for sid in wa.stock_ids_today():
        assert np.array_equal(wa.stock_window(sid), wb.stock_window(sid), equal_nan=True), sid
    for m in ("twse", "tpex"):
        a, b = wa.market_inputs(m, T, cross), wb.market_inputs(m, T, cross)
        assert a.us_dates == b.us_dates and a.fx_dates == b.fx_dates and len(a.us_dates) == WINDOW   # T 的 ring 仍滿（後段包補足）
        for k in ("index_close", "amount", "spx_close", "sox_close", "fx_usdtwd", "vix", "foreign_net_oi", "margin_balance", "n_stocks"):
            x, y = getattr(a, k), getattr(b, k)
            assert (x is None) == (y is None), (m, k)
            if x is not None:
                assert np.array_equal(np.asarray(x), np.asarray(y), equal_nan=True), (m, k)
    # 美股／匯率游標仍找得到（新最舊包帶整段）
    assert DP.last_dated(pruned, DAYS[K + 1]) == DP.last_dated(full, DAYS[K + 1]) == (DAYS[K], DAYS[K])   # 下一班 T＝K+1 的游標
    # keep 小於剩餘美股日：真的走到 [-window:] 截斷，且兩條 ring（美股／匯率）仍與未修剪逐位相同（stock ring 因 keep<WINDOW 本就不同、不比）
    pruned2 = tmp_path / "pruned2"
    shutil.copytree(full, pruned2)
    r2 = DP.prune_bundles(pruned2, keep=20, window=WINDOW)
    assert r2["first_us"] == WINDOW and r2["first_fx"] == WINDOW
    wc2, _, _ = DC.rebuild_from_bundles(B.list_bundles(pruned2), pool, factors, data_version=DV, window=WINDOW)
    for m in ("twse", "tpex"):
        a, b = wa.market_inputs(m, T, cross), wc2.market_inputs(m, T, cross)
        assert a.us_dates == b.us_dates and a.fx_dates == b.fx_dates
        for k in ("spx_close", "sox_close", "fx_usdtwd"):
            assert np.array_equal(np.asarray(getattr(a, k)), np.asarray(getattr(b, k)), equal_nan=True), (m, k)
    # 舊檔 schema 對但缺 rows → update_pool 改寫而非 crash
    bad = tmp_path / "badpool"
    shutil.copytree(full, bad)
    (bad / DC.POOL_FILE).write_text('{"schema": 1, "data_version": "x"}', encoding="utf-8")
    fm = FakeFM(world["cache"])
    changed, pool2 = DP.update_pool(bad, fm.get("TaiwanStockInfo"), DV)
    assert changed is True and pool2 == pool


def test_fundamentals_query_windows_are_period_aligned():
    """2026-09-14 Hetzner 實測：全市場查詢視窗起點必須對齊期別（月首／單一期末日），跨月跨季回 0；
    2026-09-15 Hetzner 實測：起點為月首的部分窗 `2026-09-01～2026-09-14` 回列 → 本月窗改 `[月首, T]`（與回補層本月部分塊同形）。"""
    assert DF.month_windows("2026-09-14", 2) == [("2026-08-01", "2026-08-31"), ("2026-09-01", "2026-09-14")]
    assert DF.month_windows("2026-01-05", 2) == [("2025-12-01", "2025-12-31"), ("2026-01-01", "2026-01-05")]
    assert DF.month_windows("2024-03-10", 1) == [("2024-03-01", "2024-03-10")]
    assert DF.month_windows("2026-09-01", 2) == [("2026-08-01", "2026-08-31"), ("2026-09-01", "2026-09-01")]   # 月首當天＝單日窗
    assert DF.month_windows("2026-09-30", 2) == [("2026-08-01", "2026-08-31"), ("2026-09-01", "2026-09-30")]   # 月末當天＝整月窗
    assert DF.month_windows("2026-09-14", 3) == [("2026-07-01", "2026-07-31"), ("2026-08-01", "2026-08-31"), ("2026-09-01", "2026-09-14")]
    assert DF.month_windows("2026-09-14", 0) == []
    for T_ in ("2026-09-14", "2026-01-05", "2024-02-29", "2025-12-31"):
        ws = DF.month_windows(T_, 3)
        assert all(s_.endswith("-01") for s_, _ in ws) and ws[-1][1] == T_ and all(e_ <= T_ for _, e_ in ws) and ws == sorted(ws)
    assert DF.quarter_ends("2026-09-14", 2) == ["2026-03-31", "2026-06-30"]
    assert DF.quarter_ends("2026-01-05", 2) == ["2025-09-30", "2025-12-31"]
    assert DF.quarter_ends("2026-10-01", 2) == ["2026-06-30", "2026-09-30"]
    assert DF.quarter_ends("2024-02-29", 1) == ["2023-12-31"]
    # fetch_day 實際送出的查詢形狀：月營收＝上月整月窗＋本月 [月首, T]、季報兩個 start=end=期末日
    cache_calls = []

    class Spy:
        def get(self, dataset, **params):
            cache_calls.append((dataset, params))
            return []
    f = DF.Fetcher(Spy(), None, required=())
    f._official_body = lambda key, pk: None                                  # 不打官方端點
    f.fetch_day("2026-09-14", {"2330": {}}, last_us="2026-09-11", last_fx="2026-09-11")
    mr = [p for d, p in cache_calls if d == "TaiwanStockMonthRevenue"]
    fs_ = [p for d, p in cache_calls if d == "TaiwanStockFinancialStatements"]
    assert mr == [{"start_date": "2026-08-01", "end_date": "2026-08-31"}, {"start_date": "2026-09-01", "end_date": "2026-09-14"}]
    assert fs_ == [{"start_date": "2026-03-31", "end_date": "2026-03-31"}, {"start_date": "2026-06-30", "end_date": "2026-06-30"}]
    assert all("data_id" not in p for p in mr + fs_)


def test_dividend_fetch_is_per_day_slices_and_flags_shape_drift():
    """2026-09-15 RCA：FinMind `TaiwanStockDividendResult` 全市場區間查詢只回 `start_date` 當天 → 除權息改逐日
    `start=end=d`（lookback+1 次）、同 (stock_id, date) 後者覆蓋、`counts.dividend`＝各次原始列合計；
    回列 `date` ≠ 該 d 時記 `dividend:shape`（列仍照自己的 date 收進 extras，不丟）。"""
    assert DF.dividend_days("2026-09-08", 7) == ["2026-09-01", "2026-09-02", "2026-09-03", "2026-09-04", "2026-09-05",
                                                  "2026-09-06", "2026-09-07", "2026-09-08"]
    assert DF.dividend_days("2026-03-01", 2) == ["2026-02-27", "2026-02-28", "2026-03-01"]
    assert DF.dividend_days("2026-09-08", 0) == ["2026-09-08"]
    assert len(DF.dividend_days("2026-09-08", DF.DIVIDEND_LOOKBACK_DAYS)) == DF.DIVIDEND_LOOKBACK_DAYS + 1

    class Spy:
        def __init__(self, table: dict[str, list[dict]]) -> None:
            self.table, self.calls = table, []

        def get(self, dataset, **params):
            self.calls.append((dataset, params))
            if dataset != "TaiwanStockDividendResult":
                return []
            assert params["start_date"] == params["end_date"] and "data_id" not in params
            return list(self.table.get(params["start_date"], []))

    def fetch(table):
        spy = Spy(table)
        f = DF.Fetcher(spy, None, required=())
        f._official_body = lambda key, pk: None
        n0 = f.n_calls
        df = f.fetch_day("2026-09-08", {"2330": {}}, last_us="2026-09-07", last_fx="2026-09-07")
        return spy, f.n_calls - n0, df
    # ① 正常：8 次單日呼叫；同鍵後者覆蓋；缺 stock_id／date 的列不收；extras 依 (sid, date) 排序
    spy, n_calls, df = fetch({
        "2026-09-01": [{"stock_id": "2330", "date": "2026-09-01", "before_price": 400.0, "after_price": 396.0},
                       {"stock_id": "2330", "date": "2026-09-01", "before_price": 401.0, "after_price": 397.0}],
        "2026-09-08": [{"stock_id": "1101", "date": "2026-09-08", "before_price": 50.0, "after_price": 48.0},
                       {"stock_id": None, "date": "2026-09-08", "before_price": 1.0, "after_price": 1.0}],
    })
    dv = [p for d, p in spy.calls if d == "TaiwanStockDividendResult"]
    assert dv == [{"start_date": d_, "end_date": d_} for d_ in DF.dividend_days("2026-09-08", DF.DIVIDEND_LOOKBACK_DAYS)]
    assert df.n_calls == n_calls and df.n_calls >= DF.DIVIDEND_LOOKBACK_DAYS + 1
    assert df.extras["dividend"] == [("1101", "2026-09-08", 50.0, 48.0), ("2330", "2026-09-01", 401.0, 397.0)]
    assert df.counts["dividend"] == 4 and not [w for w in df.warnings if w.startswith("dividend:")]
    # ② 形狀漂移：09-02 那次回了 09-03 的列 → 記 warning，列仍以自己的 date 收進 extras
    spy, _, df = fetch({"2026-09-02": [{"stock_id": "2330", "date": "2026-09-03", "before_price": 1.0, "after_price": 1.0}]})
    assert [w for w in df.warnings if w.startswith("dividend:shape")] == ["dividend:shape(start=2026-09-02,got_dates=2026-09-03)"]
    assert df.extras["dividend"] == [("2330", "2026-09-03", 1.0, 1.0)] and df.counts["dividend"] == 1
    # ③ 全空：8 次呼叫、0 列、無 warning
    spy, _, df = fetch({})
    assert df.extras["dividend"] == [] and df.counts["dividend"] == 0 and not [w for w in df.warnings if w.startswith("dividend:")]
    assert len([1 for d, _ in spy.calls if d == "TaiwanStockDividendResult"]) == DF.DIVIDEND_LOOKBACK_DAYS + 1


def test_update_fundamentals_merges_current_month_revenue_and_prunes_oldest(world, tmp_path):
    """本月公布的上月營收（date=本月 1 日）併入 `data/fundamentals.json`：(sid, y, m) 新鍵追加、既有鍵覆蓋、`revenue` 為 None 的列不計；
    `prune_fundamentals` 以每檔最新月往前 `FUND_MONTHS_KEEP` 保留 → 已滿 24 個月的檔再加一個月就掉最舊一個月、**列數不變**
    （main `b8e4f69` 實況：種子 47,698 列 → run #5 併入 1,964 檔 2026-08 後 47,825 列，淨 +127＝未滿 24 月的檔）。
    月營收不需期末收盤（`px_pairs` 只對季報期別）。"""
    repo = tmp_path / "repo"
    shutil.copytree(world["seed"], repo)
    path = repo / DC.FUND_FILE
    before = json.loads(path.read_text(encoding="utf-8"))
    rows = before["monthly"]["1101"]
    assert 0 < len(rows) < DC.FUND_MONTHS_KEEP                                         # 合成世界 1101 為 2019-01 起 16 月

    def ym_after(y: int, m: int, k: int) -> tuple[int, int]:
        idx = y * 12 + (m - 1) + k
        return idx // 12, idx % 12 + 1

    def row(sid: str, y: int, m: int, v) -> dict:
        return {"stock_id": sid, "revenue_year": y, "revenue_month": m, "revenue": v, "date": f"{ym_after(y, m, 1)[0]:04d}-{ym_after(y, m, 1)[1]:02d}-01"}
    ly, lm = rows[-1][0], rows[-1][1]
    ny, nm = ym_after(ly, lm, 1)
    base = DP.update_fundamentals(repo, [], [], DV)                                   # 空輸入＝不寫檔；px_pairs 為種子裡本就無價的
    assert base["changed"] == 0                                                        # (檔, 期別)（§7.4.4「每日白讀」那批），當基準
    # ① 未滿 24 月：新月追加＝+1 列；revenue None 不計不寫；季報／期末收盤不動；月營收不新增任何缺價 (檔, 期別)
    st = DP.update_fundamentals(repo, [row("1101", ny, nm, 123.0), row("9999", ny, nm, None)], [], DV)
    assert st["monthly_rows"] == 1 and st["changed"] == 1
    assert (st["px_pairs"], st["new_periods"]) == (base["px_pairs"], base["new_periods"])
    after = json.loads(path.read_text(encoding="utf-8"))
    assert after["monthly"]["1101"] == rows + [[ny, nm, 123.0]] and "9999" not in after["monthly"]
    assert after["quarters"] == before["quarters"] and after["price_at_period_end"] == before["price_at_period_end"]
    # ② 同鍵再來（值改）＝覆蓋；內容不變的第三次＝不寫檔
    assert DP.update_fundamentals(repo, [row("1101", ny, nm, 456.0)], [], DV)["changed"] == 1
    assert json.loads(path.read_text(encoding="utf-8"))["monthly"]["1101"][-1] == [ny, nm, 456.0]
    assert DP.update_fundamentals(repo, [row("1101", ny, nm, 456.0)], [], DV)["changed"] == 0
    # ③ 補到恰 24 月後再加一個月：掉最舊、列數仍 24（這就是生產上「加 1,964 檔卻只淨 +127 列」的機制）
    fill = [row("1101", *ym_after(ny, nm, k), 1.0) for k in range(1, DC.FUND_MONTHS_KEEP - len(rows))]
    DP.update_fundamentals(repo, fill, [], DV)
    full = json.loads(path.read_text(encoding="utf-8"))["monthly"]["1101"]
    assert len(full) == DC.FUND_MONTHS_KEEP
    fy, fm_ = ym_after(full[-1][0], full[-1][1], 1)
    DP.update_fundamentals(repo, [row("1101", fy, fm_, 2.0)], [], DV)
    got = json.loads(path.read_text(encoding="utf-8"))["monthly"]["1101"]
    assert len(got) == DC.FUND_MONTHS_KEEP and got == full[1:] + [[fy, fm_, 2.0]]


def test_factor_sources_fetch_is_one_range_query_each_and_flags_shape_drift():
    """裁定 #51：減資／分割／面額變更各**一次**全市場區間查詢 `start=T−7, end=T`（探測 P2：區間與逐日一致）、不帶 `data_id`
    （`TaiwanStockParValueChange` 不接受）；回列走 `factor_sources.normalize_rows` 進 extras（鍵＝來源短名）；
    回列 `date` 落在窗外記 `<source>:shape(...)`（列仍收）；空回應＝0 列、無 warning。"""
    DS = {"capred": "TaiwanStockCapitalReductionReferencePrice", "split": "TaiwanStockSplitPrice", "parvalue": "TaiwanStockParValueChange"}

    class Spy:
        def __init__(self, table: dict[str, list[dict]]) -> None:
            self.table, self.calls = table, []

        def get(self, dataset, **params):
            self.calls.append((dataset, params))
            return list(self.table.get(dataset, []))

    def fetch(table):
        spy = Spy(table)
        f = DF.Fetcher(spy, None, required=())
        f._official_body = lambda key, pk: None
        df = f.fetch_day("2026-09-08", {"3095": {}}, last_us="2026-09-07", last_fx="2026-09-07")
        return spy, df
    spy, df = fetch({
        DS["capred"]: [{"stock_id": "3095", "date": "2026-09-08", "ClosingPriceonTheLastTradingDay": 2.77, "PostReductionReferencePrice": 30.27},
                       {"stock_id": None, "date": "2026-09-08", "ClosingPriceonTheLastTradingDay": 1, "PostReductionReferencePrice": 1}],
        DS["split"]: [{"stock_id": "6415", "date": "2026-09-03", "before_price": 2485.0, "after_price": 621.25, "type": "面額變更"}],
        DS["parvalue"]: [{"stock_id": "6415", "date": "2026-09-03", "before_close": 2485.0, "after_ref_close": 621.25},
                         {"stock_id": "6763", "date": "2026-09-01", "before_close": 491.0, "after_ref_close": 49.1}],
    })
    for src_, ds_ in DS.items():
        assert [p for d_, p in spy.calls if d_ == ds_] == [{"start_date": "2026-09-01", "end_date": "2026-09-08"}]
    assert DF.FACTOR_LOOKBACK_DAYS == DF.DIVIDEND_LOOKBACK_DAYS == 7 and DF.FACTOR_RANGE_SOURCES == ("capred", "split", "parvalue")
    assert df.extras["capred"] == [("3095", "2026-09-08", 2.77, 30.27)]
    assert df.extras["split"] == [("6415", "2026-09-03", 2485.0, 621.25)]
    assert df.extras["parvalue"] == [("6415", "2026-09-03", 2485.0, 621.25), ("6763", "2026-09-01", 491.0, 49.1)]   # 去重在 update_factors
    assert (df.counts["capred"], df.counts["split"], df.counts["parvalue"]) == (2, 1, 2)
    assert not [w for w in df.warnings if ":shape" in w and not w.startswith("dividend")]
    assert not any(k in DF.CORE_REQUIRED for k in DS) and df.missing == []
    # 窗外 date → warning、列仍收
    spy, df = fetch({DS["capred"]: [{"stock_id": "3095", "date": "2026-08-20", "ClosingPriceonTheLastTradingDay": 1.0, "PostReductionReferencePrice": 2.0}]})
    assert [w for w in df.warnings if w.startswith("capred:shape")] == ["capred:shape(start=2026-09-01,end=2026-09-08,got_dates=2026-08-20)"]
    assert df.extras["capred"] == [("3095", "2026-08-20", 1.0, 2.0)]
    # 全空
    spy, df = fetch({})
    assert df.extras["capred"] == df.extras["split"] == df.extras["parvalue"] == [] and df.counts["capred"] == 0
    assert not [w for w in df.warnings if ":shape" in w]
    assert len([1 for d_, _ in spy.calls if d_ in DS.values()]) == 3


def test_update_factors_merges_sources_keep_first_and_rejects_old_file(world, tmp_path):
    """`update_factors` 收四源列 → `merge_factor_rows` → 與檔內 (stock_id, date) keep-first 追加：同一批 dividend×capred 同日**都追加**
    （不同事件）、split×parvalue 同鍵只追加 split、已在檔內的不動、再跑同批 0 追加；檔缺 `sources` → 拒（要求重匯種子）。"""
    repo = tmp_path / "repo"
    shutil.copytree(world["seed"], repo)
    path = repo / DC.FACTORS_FILE
    before = json.loads(path.read_text(encoding="utf-8"))
    n0 = len(before["rows"])
    added, st = DP.update_factors(repo, {"dividend": [("9001", "2020-03-20", 100.0, 80.0), ("1101", DAYS[40], 100.0, 80.0)],
                                         "capred": [("9001", "2020-03-20", 100.0, 200.0)],
                                         "split": [("9002", "2020-03-21", 400.0, 100.0)],
                                         "parvalue": [("9002", "2020-03-21", 400.0, 100.0), ("9003", "2020-03-22", 60.0, 6.0)]}, DV)
    assert added == 4 and st["cross_source_dup"] == 1 and st["anomalies"] == 0
    after = json.loads(path.read_text(encoding="utf-8"))
    assert after["sources"] == before["sources"] and after["rows"][:n0] == before["rows"]
    assert after["rows"][n0:] == [["9001", "2020-03-20", 100.0, 80.0], ["9001", "2020-03-20", 100.0, 200.0],
                                  ["9002", "2020-03-21", 400.0, 100.0], ["9003", "2020-03-22", 60.0, 6.0]]
    _, fac, _ = DC.load_factors_file(path)
    assert fac["9001"] == (["2020-03-20"], [pytest.approx(0.625)]) and fac["9002"][1] == [pytest.approx(4.0)]
    raw = path.read_bytes()
    assert DP.update_factors(repo, {"capred": [("9001", "2020-03-20", 1.0, 2.0)]}, DV)[0] == 0 and path.read_bytes() == raw   # keep-first
    assert DP.update_factors(repo, {}, DV)[0] == 0
    DC.write_json(path, {k: v for k, v in after.items() if k != "sources"})
    with pytest.raises(DC.DailyCoreError, match="重匯種子"):
        DP.update_factors(repo, {"dividend": [("9001", "2020-04-01", 1.0, 1.0)]}, DV)


# ---------------------------------------------------------------------------
# §7.8：美股／匯率游標以目標日 T 為界（2026-09-27 補跑覆寫 us／fx 事故的回歸）
def _us_fx_calls(fm: FakeFM) -> tuple[list[dict], list[dict]]:
    us = [p for d_, p in fm.calls if d_ == "USStockPrice"]
    fx = [p for d_, p in fm.calls if d_ == "TaiwanExchangeRate"]
    return us, fx


def _cursor_of(repo: Path, d: str) -> tuple[str, str]:
    b = B.read_bundle(B.bundle_path(repo, d))
    return str(b.us[-1][0]), str(b.fx[-1][0])


def test_backfill_before_existing_bundles_uses_cursor_before_T(world, tmp_path):
    """事故形狀（§7.8）：目錄裡已有 T 之後的包（含 us／fx 列），狀態退回 T 之前（拿舊種子補跑）→ 對 T 跑 pipeline：
    ①`fetch_day` 收到的游標＝T 之前最近一份含列的包的最後日期（不是 T 之後那份）②寫出的 T 包 us／fx 非空、列日期 ≤ T、
    與各夜每日班原本寫的那份逐位相同 ③T 之後的包一個位元組不動。
    突變：`last_dated` 拿掉 `before` 過濾（回到「從目錄最新一份往回掃」）→ 游標落在 K+3 > T → us／fx 空 → 本測試紅。"""
    repo = tmp_path / "repo"
    shutil.copytree(world["seed"], repo)
    cache = world["cache"]
    seed_state = (world["seed"] / DC.STATE_FILE).read_bytes()
    # 各夜每日班：K+1～K+3 逐日寫包（每份都帶 (前一包, T] 的 us／fx 增量）
    s0 = DP.run_pipeline(repo, fetcher_for(cache, FakeFM(cache)), upto=DAYS[K + 3], window=WINDOW, max_days=5, log=lambda *_: None)
    assert s0["status"] == "ok" and [x["date"] for x in s0["done"]] == DAYS[K + 1:K + 4]
    orig = {d: B.bundle_path(repo, d).read_bytes() for d in DAYS[K + 1:K + 4]}
    for d in DAYS[K + 1:K + 4]:
        assert _cursor_of(repo, d) == (d, d)                                   # 合成 DB 美股日＝台北日：每包恰帶 T 當日一列
    T = DAYS[K + 1]
    # 事故：狀態退回 K（09-27 用 #79 種子 last_date 09-14 補跑 09-15～），但 runs/collect 裡 K+1～K+3 的包都還在
    (repo / DC.STATE_FILE).write_bytes(seed_state)
    cur_us, cur_fx = _cursor_of(repo, DAYS[K])
    assert cur_us < T and DP.last_dated(repo, T) == (cur_us, cur_fx)          # 游標來自 T 之前那份，不是 K+3
    fm = FakeFM(cache)
    s1 = DP.run_pipeline(repo, fetcher_for(cache, fm), upto=T, window=WINDOW, max_days=1, log=lambda *_: None)
    assert s1["status"] == "ok" and [x["date"] for x in s1["done"]] == [T]
    us_calls, fx_calls = _us_fx_calls(fm)
    assert us_calls == [{"data_id": sid, "start_date": DF.next_day(cur_us), "end_date": T} for sid in (DF.C.US_SPX, DF.C.US_SOX)]
    assert fx_calls == [{"data_id": "USD", "start_date": DF.next_day(cur_fx), "end_date": T}]
    b = B.read_bundle(B.bundle_path(repo, T))
    assert b.us and b.fx
    assert all(cur_us < str(x[0]) <= T for x in b.us) and all(cur_fx < str(x[0]) <= T for x in b.fx)
    assert B.bundle_path(repo, T).read_bytes() == orig[T]                     # 補跑寫出的 T 包＝每日班原本那份（冪等）
    for d in DAYS[K + 2:K + 4]:
        assert B.bundle_path(repo, d).read_bytes() == orig[d], d               # T 之後的包一個位元組不動


def test_rerun_same_day_excludes_own_bundle_from_cursor(world, tmp_path):
    """同日重跑（§7.8）：T 的包已在目錄裡、狀態退回 T−1 → 再對 T 跑，游標仍取 T−1 那份（同日舊版包不算），
    重抓 `(T−1, T]` 後寫出的 T 包與第一次逐位相同。突變：`last_dated` 的 `<` 改 `<=` → 游標＝T 自己 → us／fx 空 → 紅。"""
    repo = tmp_path / "repo"
    shutil.copytree(world["seed"], repo)
    cache = world["cache"]
    seed_state = (repo / DC.STATE_FILE).read_bytes()
    T = DAYS[K + 1]
    assert DP.run_pipeline(repo, fetcher_for(cache, FakeFM(cache)), upto=T, window=WINDOW, log=lambda *_: None)["status"] == "ok"
    first = B.bundle_path(repo, T).read_bytes()
    cur_us, cur_fx = _cursor_of(repo, DAYS[K])
    assert DP.last_dated(repo, T) == (cur_us, cur_fx) != (T, T)               # 同日包（最後列＝T）不算
    assert DP.last_dated(repo, DF.next_day(T)) == (T, T)                       # 隔日的班才輪到它
    (repo / DC.STATE_FILE).write_bytes(seed_state)                             # 狀態退回 K，T 的包留在原位
    fm = FakeFM(cache)
    s1 = DP.run_pipeline(repo, fetcher_for(cache, fm), upto=T, window=WINDOW, max_days=1, log=lambda *_: None)
    assert s1["status"] == "ok" and [x["date"] for x in s1["done"]] == [T]
    us_calls, fx_calls = _us_fx_calls(fm)
    assert [c["start_date"] for c in us_calls] == [DF.next_day(cur_us)] * 2 and fx_calls[0]["start_date"] == DF.next_day(cur_fx)
    b = B.read_bundle(B.bundle_path(repo, T))
    assert b.us and b.fx and B.bundle_path(repo, T).read_bytes() == first


def test_incremental_cursor_windows_unchanged(world, tmp_path):
    """正常增量（T＝最新包＋1）：每日 us／匯率查詢窗仍是 `(前一包最後日, T]`、寫出的列恰為該窗——與改前逐字相同
    （`test_chain_end_to_end_bitwise` 另以參考 `read_day` 逐位比整份包）。"""
    repo = tmp_path / "repo"
    shutil.copytree(world["seed"], repo)
    cache = world["cache"]
    fm = FakeFM(cache)
    s0 = DP.run_pipeline(repo, fetcher_for(cache, fm), upto=DAYS[K + 2], window=WINDOW, max_days=5, log=lambda *_: None)
    assert [x["date"] for x in s0["done"]] == [DAYS[K + 1], DAYS[K + 2]]
    us_calls, fx_calls = _us_fx_calls(fm)
    exp_us, exp_fx = [], []
    for i in (K + 1, K + 2):
        cur_us, cur_fx = _cursor_of(repo, DAYS[i - 1])
        exp_us += [{"data_id": sid, "start_date": DF.next_day(cur_us), "end_date": DAYS[i]} for sid in (DF.C.US_SPX, DF.C.US_SOX)]
        exp_fx.append({"data_id": "USD", "start_date": DF.next_day(cur_fx), "end_date": DAYS[i]})
        b = B.read_bundle(B.bundle_path(repo, DAYS[i]))
        assert [str(x[0]) for x in b.us] == [DAYS[i]] and [str(x[0]) for x in b.fx] == [DAYS[i]]
    assert us_calls == exp_us and fx_calls == exp_fx
    assert DP.last_dated(repo, DAYS[K + 3]) == (DAYS[K + 2], DAYS[K + 2])
    assert DP.last_dated(repo, DAYS[0]) == (None, None)                        # T 之前沒有任何包 → None（fetch_day 走 500 日全量）


# ---------------------------------------------------------------------------
# §7.8.6 us／fx 序列洞守門（§7.8.5 結構性缺口①）：只警示不擋班
def _summary_line(stdout: str) -> str:
    """`scripts/daily_run.py` 的 stdout：`run_pipeline` 的 `[daily] …` log 在前，summary JSON 是第一個以 `{` 開頭的行。"""
    return next(ln for ln in stdout.splitlines() if ln.startswith("{"))


def _blank_us_fx(repo: Path, d: str) -> None:
    """直接改寫 gz：把某份持有包的 us／fx 清成空列（＝§7.8.1 三輪補跑事故留下的形狀）。"""
    b = B.read_bundle(B.bundle_path(repo, d))
    b.us, b.fx = [], []
    B.write_bundle(repo, b)


def test_series_gaps_guard_reproduces_incident_shape(world, tmp_path, capsys):
    """①重現事故形狀：K+1～K+4 正常寫包後，把中間 K+2、K+3 兩份包的 us／fx 改寫成空（直接改 gz），對 K+5 跑 pipeline →
    `summary["series_gaps"]["us_gaps"]` 恰為那兩日的 us 日曆日、`fx_gaps` 恰為那兩日的台北日曆日、log 出現 `::warning::`、
    rc 0、分數照樣落地；`scripts/daily_run.py` 對下一日（K+6）的 stdout 也印同一句、rc 仍 0。
    突變：拿掉 `run_pipeline` 內的守門呼叫 → 本測試紅（summary 無 `series_gaps`）；把 `_series_side` 的逐日比對改成
    `calendar.calendar_gaps` 月密度 → 本測試紅（2 日洞佔不到該月一半、被放過）。"""
    repo = tmp_path / "repo"
    shutil.copytree(world["seed"], repo)
    cache = world["cache"]
    s0 = DP.run_pipeline(repo, fetcher_for(cache, FakeFM(cache)), upto=DAYS[K + 4], window=WINDOW, max_days=5, log=lambda *_: None)
    assert s0["status"] == "ok" and [x["date"] for x in s0["done"]] == DAYS[K + 1:K + 5]
    assert s0["series_gaps"]["us_gaps"] == [] and s0["series_gaps"]["fx_gaps"] == []          # 事故前乾淨
    hole = DAYS[K + 2:K + 4]
    for d in hole:
        _blank_us_fx(repo, d)
    us_cal = DC.load_calendar_dates(repo / DP.CALENDAR_US_FILE)
    tpe_cal = DC.load_calendar_dates(repo / DC.CALENDAR_TPE_FILE)
    assert all(d in us_cal and d in tpe_cal for d in hole)                                    # 合成 DB 美股日＝台北日
    logs: list[str] = []
    T = DAYS[K + 5]
    s1 = DP.run_pipeline(repo, fetcher_for(cache, FakeFM(cache)), upto=T, window=WINDOW, max_days=1, log=logs.append)
    assert s1["status"] == "ok" and [x["date"] for x in s1["done"]] == [T] and s1["done"][0]["rows"] > 0
    assert (repo / DC.SCORES_DIR / f"{T}.json").exists()                                     # 分數照樣落地
    sg = s1["series_gaps"]
    assert sg["us_gaps"] == hole and sg["fx_gaps"] == hole
    assert sg["us_empty"] is False and sg["fx_empty"] is False and "error" not in sg
    assert sg["us_span"][1] == T and sg["fx_span"][1] == T and sg["n_bundles"] == len(B.list_bundles(repo))
    warn = [x for x in logs if x.startswith("::warning::")]
    assert len(warn) == 1 and "us 缺 2 日" in warn[0] and "fx 缺 2 日" in warn[0] and hole[0] in warn[0] and hole[1] in warn[0]
    assert warn[0] == DP.format_series_gaps(sg)
    # 入口腳本（G3）：下一日 K+6 再跑，洞仍在 → stdout 印同一句、rc 仍 0
    capsys.readouterr()
    assert _run(repo, cache, DAYS[K + 6]) == 0
    out = capsys.readouterr().out
    line = json.loads(_summary_line(out))
    assert line["status"] == "ok" and line["series_gaps"]["us_gaps"] == hole and line["series_gaps"]["fx_gaps"] == hole
    lines = out.splitlines()
    ann = [ln for ln in lines if ln.startswith("::warning::[daily] us／fx 序列洞")]              # annotation 只來自 run_pipeline 的 log（＝stdout）一次
    assert len(ann) == 1 and ann[0] == DP.format_series_gaps(line["series_gaps"]) and DAYS[K + 6] in ann[0]
    assert [ln for ln in lines if ln.startswith("[daily 摘要] us／fx 序列洞")] == [ann[0].replace(DP.SERIES_GAPS_PREFIX, "[daily 摘要] ", 1)]   # 入口腳本在 JSON 之後再印一行同內容摘要（換前綴、不重複 annotation）
    assert lines.index(next(ln for ln in lines if ln.startswith("[daily 摘要]"))) > lines.index(_summary_line(out))
    assert (repo / DC.SCORES_DIR / f"{DAYS[K + 6]}.json").exists()


def test_series_gaps_guard_clean_on_normal_increment(world, tmp_path, capsys):
    """②正常增量：兩側 gaps 皆空、兩側非空、無 `::warning::`；`summary` 除新增鍵 `series_gaps` 外鍵集合與改前相同，
    既有斷言（`test_catch_up_limit_and_pool_change`／`test_incremental_cursor_windows_unchanged` 那些）照樣成立；入口腳本 stdout 無 warning 行。"""
    repo = tmp_path / "repo"
    shutil.copytree(world["seed"], repo)
    cache = world["cache"]
    logs: list[str] = []
    fm = FakeFM(cache)
    s0 = DP.run_pipeline(repo, fetcher_for(cache, fm), upto=DAYS[K + 2], window=WINDOW, max_days=5, log=logs.append)
    assert s0["status"] == "ok" and [x["date"] for x in s0["done"]] == [DAYS[K + 1], DAYS[K + 2]] and s0["remaining"] == []
    assert s0["n_calls"] > 0
    assert set(s0) == {"data_version", "last_date", "upto", "pending", "done", "status", "remaining", "prune", "n_calls", "series_gaps"}
    assert s0["prune"]["deleted"] == 0 and DP.last_dated(repo, DAYS[K + 3]) == (DAYS[K + 2], DAYS[K + 2])
    sg = s0["series_gaps"]
    assert sg["us_gaps"] == [] and sg["fx_gaps"] == [] and sg["us_empty"] is False and sg["fx_empty"] is False and "error" not in sg
    assert sg["us_span"][1] == DAYS[K + 2] and sg["fx_span"][1] == DAYS[K + 2] and sg["n_bundles"] == len(B.list_bundles(repo))
    assert DP.format_series_gaps(sg) is None and not [x for x in logs if "::warning::" in x]
    capsys.readouterr()
    assert _run(repo, cache, DAYS[K + 3]) == 0
    out = capsys.readouterr().out
    assert "::warning::" not in out and json.loads(_summary_line(out))["series_gaps"]["us_gaps"] == []
    # no-op（無新交易日）與 waiting 路徑都不判、summary 不帶鍵
    s_noop = DP.run_pipeline(repo, fetcher_for(cache, FakeFM(cache)), upto=DAYS[K + 3], window=WINDOW, log=lambda *_: None)
    assert s_noop["status"] == "noop" and "series_gaps" not in s_noop
    fm2 = FakeFM(cache)
    fm2.blackout.add(("TaiwanOptionVix", DAYS[K + 4]))
    s_wait = DP.run_pipeline(repo, fetcher_for(cache, fm2), upto=DAYS[K + 4], window=WINDOW, log=lambda *_: None)
    assert s_wait["status"] == "waiting" and "series_gaps" not in s_wait


def test_series_gaps_pure_function(tmp_path):
    """③純函式：合成 3 份包——一份 us 空、fx 多一個非台北日曆日 → us 缺日正確、多出的 fx 日不算洞（只計 `fx_extra`）；
    整側為空 → `gaps` 空但 `*_empty` True、`span` None；傳 repo 根與傳已載入列表結果相同；守門失效時 `format_series_gaps` 也出 warning。"""
    from iching import replay_state as RS
    us_cal = ["2020-01-02", "2020-01-03", "2020-01-06", "2020-01-07"]
    tpe_cal = ["2020-01-02", "2020-01-03", "2020-01-06", "2020-01-07"]
    mk = lambda d, us, fx: (d, RS.DayBundle(tpe_date=d, us=[[x, 1.0, 1.0, 1.0, 1.0] for x in us], fx=[[x, 30.0] for x in fx]))  # noqa: E731
    bundles = [mk("2020-01-02", ["2020-01-02"], ["2020-01-02"]),
               mk("2020-01-03", [], ["2020-01-03", "2020-01-04"]),                # us 空；fx 多 01-04（不在台北日曆）
               mk("2020-01-06", ["2020-01-06"], ["2020-01-06"])]
    sg = DP.series_gaps(bundles, us_cal, tpe_cal)
    assert sg == {"n_bundles": 3,
                  "us_span": ["2020-01-02", "2020-01-06"], "us_n": 2, "us_gaps": ["2020-01-03"], "us_extra": 0, "us_empty": False,
                  "fx_span": ["2020-01-02", "2020-01-06"], "fx_n": 4, "fx_gaps": [], "fx_extra": 1, "fx_empty": False}
    msg = DP.format_series_gaps(sg)
    assert msg.startswith("::warning::[daily] us／fx 序列洞 us 缺 1 日") and "2020-01-03" in msg and "fx" not in msg.split("；")[0][30:]
    # 01-07 在日曆內但在區間外 → 不算洞（區間只到 max）
    assert "2020-01-07" not in sg["us_gaps"]
    # 從 repo 根讀（gz）＝傳列表
    for d, b in bundles:
        B.write_bundle(tmp_path, b)
    assert DP.series_gaps(tmp_path, us_cal, tpe_cal) == sg
    # 整側為空：不得靜默算成 0 缺
    empty = [mk("2020-01-02", [], ["2020-01-02"]), mk("2020-01-03", [], ["2020-01-03"])]
    sg2 = DP.series_gaps(empty, us_cal, tpe_cal)
    assert sg2["us_empty"] is True and sg2["us_gaps"] == [] and sg2["us_span"] is None and sg2["us_n"] == 0
    assert sg2["fx_empty"] is False and sg2["fx_gaps"] == []
    assert "us 序列為空" in DP.format_series_gaps(sg2)
    assert DP.series_gaps([], us_cal, tpe_cal)["fx_empty"] is True
    # 乾淨 → None；守門失效 → 也出 warning（不擋班）
    assert DP.format_series_gaps({"n_bundles": 1, "us_gaps": [], "fx_gaps": [], "us_empty": False, "fx_empty": False}) is None
    assert DP.format_series_gaps(None) is None
    assert "守門失效" in DP.format_series_gaps({"error": "BundleError: x"})
    # 超過 SERIES_GAPS_SHOW 個缺日只列前 N 個＋總數
    many_cal = [f"2020-02-{i:02d}" for i in range(1, 29)]
    sg3 = DP.series_gaps([mk("2020-02-01", ["2020-02-01", "2020-02-28"], ["2020-02-01"])], many_cal, many_cal)
    assert len(sg3["us_gaps"]) == 26
    m3 = DP.format_series_gaps(sg3)
    assert "us 缺 26 日" in m3 and "2020-02-11" in m3 and "2020-02-12" not in m3 and "…" in m3


def test_series_gaps_guard_after_prune_matches_disk(world, tmp_path, monkeypatch):
    """守門沿用迴圈內已載入的 `bundles`＋prune 結果（只重讀被改寫的新最舊包）；真的修剪時結果須與「修剪後從磁碟整批重讀」逐位相同。"""
    repo = tmp_path / "repo"
    shutil.copytree(world["seed"], repo)
    cache = world["cache"]
    orig = DP.prune_bundles
    monkeypatch.setattr(DP, "prune_bundles", lambda root, *, window: orig(root, keep=40, window=window))
    s0 = DP.run_pipeline(repo, fetcher_for(cache, FakeFM(cache)), upto=DAYS[K + 2], window=WINDOW, max_days=5, log=lambda *_: None)
    assert s0["status"] == "ok" and s0["prune"]["deleted"] > 0 and s0["prune"]["kept"] == 40
    disk = DP.series_gaps(repo, DC.load_calendar_dates(repo / DP.CALENDAR_US_FILE), DC.load_calendar_dates(repo / DC.CALENDAR_TPE_FILE))
    assert s0["series_gaps"] == disk and disk["n_bundles"] == 40
    assert disk["us_gaps"] == [] and disk["fx_gaps"] == [] and disk["us_span"][1] == DAYS[K + 2]
    files = B.list_bundles(repo)
    assert files[0][0] == s0["prune"]["first"] and disk["us_n"] == s0["prune"]["first_us"] + len(files) - 1   # 新最舊包帶併入的整段（≤first 末 window 日）、其餘 39 份各 1 列
    # 守門自己壞掉（另起乾淨世界，40 份包不夠再算下一日）：只記 error、log 一行 warning、不 raise、status 仍 ok、分數照落地
    monkeypatch.undo()
    repo2 = tmp_path / "repo2"
    shutil.copytree(world["seed"], repo2)
    logs: list[str] = []
    monkeypatch.setattr(DP, "series_gaps", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    s1 = DP.run_pipeline(repo2, fetcher_for(cache, FakeFM(cache)), upto=DAYS[K + 1], window=WINDOW, max_days=5, log=logs.append)
    assert s1["status"] == "ok" and s1["series_gaps"] == {"error": "RuntimeError: boom"} and (repo2 / DC.SCORES_DIR / f"{DAYS[K + 1]}.json").exists()
    assert [x for x in logs if x.startswith("::warning::")] == [DP.format_series_gaps(s1["series_gaps"])] and "守門失效" in logs[-1]


# ---- 借券餘額完整度守門（§7.8.7，2026-09-30）：合成 DB 刻意沒有借券表，這裡由 FakeFM 包一層合成池內若干檔的借券列 ----
SS_POOL = ("1101", "1102", "1103", "2330", "6488")                       # DAYS[K+1] 當日池內有價量列的 5 檔（0050／9101 不進池）
SS_REQUIRED = REQUIRED + ("short_sale",)


def _short_sale_fm(cache: Path, cover: tuple[str, ...]) -> FakeFM:
    """`TaiwanDailyShortSaleBalances` 全市場切片只回 `cover` 這幾檔的列（其餘檔無列 → `short_sale_balance` None）。"""
    fm = FakeFM(cache)
    orig = fm.get

    def get(dataset, **params):
        if dataset == "TaiwanDailyShortSaleBalances" and "data_id" not in params:
            return [{"date": params["start_date"], "stock_id": sid, "SBLShortSalesCurrentDayBalance": 1000.0 + i}
                    for i, sid in enumerate(cover)]
        return orig(dataset, **params)
    fm.get = get
    return fm


def test_short_sale_partial_cover_writes_waiting(world, tmp_path, capsys):
    """重現 09-29 形狀：借券切片**非空**但只覆蓋池內約一半 → `short_sale` 列缺 → waiting、不寫包、`cross.json` 不動、rc 0；
    補齊後再叫一次 → 包落地、waiting 刪除（比照 `test_waiting_when_core_dataset_missing`）。"""
    repo = tmp_path / "repo"
    shutil.copytree(world["seed"], repo)
    cache = world["cache"]
    T = DAYS[K + 1]
    half = SS_POOL[:3]                                                   # 3/5＝0.6 < 0.8
    fm = _short_sale_fm(cache, half)
    df = fetcher_for(cache, fm, required=SS_REQUIRED).fetch_day(T, {s: {} for s in SS_POOL}, last_us=None, last_fx=None, extras=False)
    assert sorted(df.bundle.stocks) == list(SS_POOL)
    assert df.counts["short_sale"] == 3 and df.counts["short_sale_covered"] == 3 and df.counts["stocks_in_pool"] == 5
    assert df.missing == ["short_sale"] and "short_sale:partial(3/5)" in df.warnings
    before = {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()}
    assert _run(repo, cache, T, fm, required=SS_REQUIRED) == 0
    summ = json.loads(_summary_line(capsys.readouterr().out))
    assert summ["status"] == "waiting" and summ["missing"] == ["short_sale"] and summ["counts"]["short_sale_covered"] == 3
    assert any(w.startswith("short_sale:partial(") for w in summ["warnings"])
    w = DP.waiting_path(repo, T)
    assert w.exists() and json.loads(w.read_text(encoding="utf-8"))["missing"] == ["short_sale"]
    assert not B.bundle_path(repo, T).exists() and not (repo / DC.SCORES_DIR).exists()
    assert json.loads((repo / DC.STATE_FILE).read_text(encoding="utf-8"))["last_date"] == DAYS[K]
    after = {p: p.read_bytes() for p in repo.rglob("*") if p.is_file()}
    assert {p for p in after if p != w} == set(before) and all(after[p] == before[p] for p in before if p.name != "pool.json")
    # 補齊（5/5）後再叫一次：包落地、waiting 刪除、包內借券餘額全數非 None
    fm2 = _short_sale_fm(cache, SS_POOL)
    assert _run(repo, cache, T, fm2, required=SS_REQUIRED) == 0
    assert not w.exists() and B.bundle_path(repo, T).exists() and (repo / DC.SCORES_DIR / f"{T}.json").exists()
    assert json.loads((repo / DC.STATE_FILE).read_text(encoding="utf-8"))["last_date"] == T
    st = B.read_bundle(B.bundle_path(repo, T)).stocks
    assert DF.short_sale_covered(st) == len(st) == 5


def test_short_sale_cover_threshold_is_strict_less_than(world):
    """門檻邊界：恰好等於門檻**不算** partial（`<` 不是 `<=`）——5 檔覆蓋 4 檔＝5×0.8 恰等於 4.0（生產常數）放行，3 檔擋。"""
    cache = world["cache"]
    T = DAYS[K + 1]
    pool = {s: {} for s in SS_POOL}
    df = fetcher_for(cache, _short_sale_fm(cache, SS_POOL[:4]), required=SS_REQUIRED).fetch_day(T, pool, last_us=None, last_fx=None, extras=False)
    assert df.counts["short_sale_covered"] == 4 and len(df.bundle.stocks) == 5
    assert "short_sale" not in df.missing and not [w for w in df.warnings if w.startswith("short_sale:")]
    df = fetcher_for(cache, _short_sale_fm(cache, SS_POOL[:3]), required=SS_REQUIRED).fetch_day(T, pool, last_us=None, last_fx=None, extras=False)
    assert df.missing == ["short_sale"] and "short_sale:partial(3/5)" in df.warnings
    # 純函式同一判準（可對真實包離線套用；09-29 真實包 1056/1973＝0.535 → partial、09-22～24 ≈0.946 → 放行）
    assert DF.short_sale_partial(4, 5, 0.8) is False and DF.short_sale_partial(3, 5, 0.8) is True
    assert DF.short_sale_partial(8, 10, 0.8) is False and DF.short_sale_partial(7, 10, 0.8) is True
    assert DF.short_sale_partial(1056, 1973, 0.8) is True and DF.short_sale_partial(1865, 1971, 0.8) is False
    assert DF.short_sale_partial(0, 0, 0.8) is False                   # 池空不判（stocks 守門負責）
    # 切片整個為空：走既有 bool(short) 那條＝missing，不記 partial 警示（合成 DB 本來就沒有借券表）
    df = fetcher_for(cache, required=SS_REQUIRED).fetch_day(T, pool, last_us=None, last_fx=None, extras=False)
    assert df.counts["short_sale"] == 0 and df.counts["short_sale_covered"] == 0 and df.missing == ["short_sale"]
    assert not [w for w in df.warnings if w.startswith("short_sale:")]


def test_short_sale_min_cover_production_guard():
    """守門的守門：生產值在 conftest 打補丁之前存下（`ORIG_SHORT_SALE_MIN_COVER`），改壞 config.py 必紅；`Fetcher` 預設取它。"""
    from conftest import ORIG_SHORT_SALE_MIN_COVER
    assert ORIG_SHORT_SALE_MIN_COVER == 0.8                              # 歷史最低 0.885、事故 0.535，兩側留餘裕（config 註解／§7.8.7）
    assert 0.0 < ORIG_SHORT_SALE_MIN_COVER < 1.0
    assert DF.Fetcher(None, None).short_sale_min_cover == ORIG_SHORT_SALE_MIN_COVER



# ---- P4-S（docs/P4-PREVIEW.md §15）：--summary-out 與 daily.yml 的 status 步驟 ----
_VOLATILE = {"elapsed_ms", "generated_at", "generated", "fetched_at", "at", "built_at", "created_at"}


def _norm(x):
    if isinstance(x, dict):
        return {k: _norm(v) for k, v in x.items() if k not in _VOLATILE}
    if isinstance(x, list):
        return [_norm(v) for v in x]
    return x


def _tree(repo: Path) -> dict:
    """產出檔快照；.json 去掉時刻／耗時欄（每次執行本來就不同，與 --summary-out 無關）後比內容，其餘比位元組。"""
    out = {}
    for p in repo.rglob("*"):
        if p.is_file():
            k = p.relative_to(repo).as_posix()
            out[k] = _norm(json.loads(p.read_text(encoding="utf-8"))) if p.suffix == ".json" else p.read_bytes()
    return out


def test_summary_out_matches_stdout_and_changes_nothing_else(world, tmp_path, capsys):
    """S6：--summary-out 檔＝stdout 摘要行＋`done`；不帶時 rc 與產出檔逐位相同（ok／waiting／noop 三條路徑）。"""
    cache = world["cache"]
    T = DAYS[K + 1]
    for name, fm_mod in (("ok", None), ("waiting", ("TaiwanOptionVix", T))):
        outs = {}
        for with_out in (False, True):
            repo = tmp_path / f"{name}-{int(with_out)}"
            shutil.copytree(world["seed"], repo)
            fm = FakeFM(cache)
            if fm_mod:
                fm.blackout.add(fm_mod)
            sp = tmp_path / f"{name}-summary.json"
            rc = _run(repo, cache, T, fm, extra=["--summary-out", str(sp)] if with_out else [])
            line = _summary_line(capsys.readouterr().out)
            outs[with_out] = (rc, _tree(repo), json.loads(line))
            if with_out:
                full = json.loads(sp.read_text(encoding="utf-8"))
                assert "done" in full and {k: v for k, v in full.items() if k != "done"} == json.loads(line)
                assert full["status"] == name and (full["done"] if name == "ok" else not full["done"])
                if name == "ok":
                    assert [d["date"] for d in full["done"]] == [T] and "series_gaps" in full
        (rc0, t0, s0), (rc1, t1, s1) = outs[False], outs[True]
        assert rc0 == rc1 == 0
        assert t0 == t1
        assert {k: v for k, v in s0.items() if k != "n_calls"} == {k: v for k, v in s1.items() if k != "n_calls"}
    # noop：已處理到 T 再叫同日
    repo = tmp_path / "ok-1"
    sp = tmp_path / "noop-summary.json"
    assert DR.main(["--root", str(repo), "--date", T, "--window", str(WINDOW), "--summary-out", str(sp)],
                   fetcher=fetcher_for(cache, FakeFM(cache))) == 0
    full = json.loads(sp.read_text(encoding="utf-8"))
    assert full["status"] == "noop" and full["done"] == []
    # 寫不出去（目的地是目錄）：rc 不變（仍 0）
    bad = tmp_path / "isdir"
    bad.mkdir()
    assert DR.main(["--root", str(repo), "--date", T, "--window", str(WINDOW), "--summary-out", str(bad)],
                   fetcher=fetcher_for(cache, FakeFM(cache))) == 0
    assert "寫不出" in capsys.readouterr().err


def test_daily_workflow_status_step():
    """S5：步驟序 daily→ind→web→status→commit；status 有 id、ok=1/0 分支、只還原 status.json、無 continue-on-error；
    status 紅燈在 commit 之後且含 !cancelled()；兩條 daily_run 都帶 --summary-out。"""
    text = (ROOT / ".github/workflows/daily.yml").read_text(encoding="utf-8")
    d = yaml.safe_load(text)
    steps = d["jobs"]["daily"]["steps"]
    assert all("continue-on-error" not in s for s in steps) and "continue-on-error" not in d["jobs"]["daily"]
    idx = lambda pred: next(i for i, s in enumerate(steps) if pred(s))  # noqa: E731
    i_daily = idx(lambda s: "daily_run.py" in (s.get("run") or ""))
    i_ind, i_web, i_status = idx(lambda s: s.get("id") == "ind"), idx(lambda s: s.get("id") == "web"), idx(lambda s: s.get("id") == "status")
    i_commit = idx(lambda s: s.get("id") == "commit")
    assert i_daily < i_ind < i_web < i_status < i_commit
    run_daily = steps[i_daily]["run"]
    assert run_daily.count("daily_run.py") == 2 and run_daily.count('--summary-out "$RUNNER_TEMP/daily_summary.json"') == 2
    st = steps[i_status]
    assert "build_status.py" in st["run"] and '--summary "$RUNNER_TEMP/daily_summary.json"' in st["run"]
    assert 'echo "ok=1" >> "$GITHUB_OUTPUT"' in st["run"] and 'echo "ok=0" >> "$GITHUB_OUTPUT"' in st["run"]
    assert st["env"] == {"WEB_OK": "${{ steps.web.outputs.ok }}", "IND_OK": "${{ steps.ind.outputs.ok }}",
                                 "PICK_OK": "${{ steps.pick.outputs.ok }}"}
    restore = [ln.strip() for ln in st["run"].splitlines() if "git checkout" in ln or "rm -f" in ln or "git clean" in ln]
    assert restore and all("data/web/status.json" in ln for ln in restore), restore
    assert "git ls-files --error-unmatch data/web/status.json" in st["run"]
    assert st["if"] == "${{ steps.gate.outputs.skip != '1' }}"                 # 無狀態函式＝隱含 success()：daily_run rc=2 時跳過、不寫狀態（§36 只多閘門條件）
    i_red = idx(lambda s: "steps.status.outputs.ok" in str(s.get("if") or ""))
    red = steps[i_red]
    assert i_red > i_commit and red["if"] == "${{ !cancelled() && steps.status.outcome == 'success' && steps.status.outputs.ok == '0' }}"
    assert red["env"] == {"COMMIT_OUTCOME": "${{ steps.commit.outcome }}"} and "exit 1" in red["run"]
    assert red["run"].count("::error::") == 2 and 'if [ "$COMMIT_OUTCOME" = "success" ]' in red["run"]
    assert steps[-1]["uses"] == "./.github/actions/notify-failure"


def _gh_eq(a, b) -> bool:
    """GitHub Actions 表達式 `==` 的鬆散比較（官方文件 Operators 節）：型別相同直接比（字串不分大小寫）；型別不同兩邊轉數字
    （null→0、bool→1/0、字串→數字，'' →0、非數字→NaN）。PR-B 的紅燈 if bug 就出在 `null == '0'` 這條為真。"""
    if type(a) is type(b):
        return a.lower() == b.lower() if isinstance(a, str) else a == b

    def num(x):
        if x is None:
            return 0.0
        if isinstance(x, bool):
            return 1.0 if x else 0.0
        if isinstance(x, str):
            try:
                return float(x.strip() or 0)
            except ValueError:
                return float("nan")
        return float(x)
    return num(a) == num(b)


def _gh_if(expr: str, steps: dict, cancelled: bool = False) -> bool:
    """只支援本 workflow 紅燈用到的形狀：`${{ !cancelled() && <steps.X.Y == 'v'> && ... }}`。"""
    import re
    e = expr.strip()
    if e.startswith("${{"):
        e = e[3:-2].strip()
    val = True
    for term in (t.strip() for t in e.split("&&")):
        if term == "!cancelled()":
            val = val and not cancelled
            continue
        m = re.fullmatch(r"steps\.(\w+)\.(outcome|outputs\.ok)\s*==\s*'([^']*)'", term)
        assert m, term
        sid, field, lit = m.groups()
        st = steps.get(sid, {})
        got = st.get("outcome") if field == "outcome" else (st.get("outputs") or {}).get("ok")
        val = val and _gh_eq(got, lit)
    if "cancelled()" not in e:                 # 無狀態函式＝隱含 success()：取消時不跑（§36 起 web 紅燈也帶 outcome 條件、會進到這裡）
        val = val and not cancelled
    return val


def test_daily_workflow_red_light_ifs_require_success_outcome():
    """PR-B（docs/P2-DAILY-PLAN.md §7.8.10）：凡帶狀態函式（!cancelled()／always()／failure()／cancelled()）、又引用
    `steps.<id>.outputs.ok` 的 if，同一 if 必含 `steps.<id>.outcome == 'success'`——前置失敗時 build 步驟被跳過、outputs.ok 為 null，
    `null == '0'` 會轉數字成立而誤亮紅燈。web 紅燈無狀態函式（隱含 success()）不受此限。並以表達式求值證明三支紅燈的真值表。"""
    import re
    steps = yaml.safe_load((ROOT / ".github/workflows/daily.yml").read_text(encoding="utf-8"))["jobs"]["daily"]["steps"]
    checked = []
    for s in steps:
        cond = str(s.get("if") or "")
        ids = set(re.findall(r"steps\.(\w+)\.outputs\.ok", cond))
        if not ids or not any(f in cond for f in ("cancelled()", "always()", "failure()")):
            continue
        for sid in ids:
            assert f"steps.{sid}.outcome == 'success'" in cond, (s["name"], cond)
            checked.append(sid)
    assert sorted(checked) == ["ev", "ind", "kline", "limits", "pick", "status", "trial"]
    web_red = next(s for s in steps if "steps.web.outputs.ok" in str(s.get("if") or ""))
    assert web_red["if"] == "steps.web.outcome == 'success' && steps.web.outputs.ok == '0'"   # §36：閘門略過時 web 被跳過而 success() 成立，須同樣守 outcome
    old = "${{ !cancelled() && steps.ind.outputs.ok == '0' }}"
    assert _gh_if(old, {"ind": {"outcome": "skipped", "outputs": {}}})                     # 舊寫法：被跳過也亮紅燈（bug 重現）
    for s in steps:
        cond = str(s.get("if") or "")
        sid = next(iter(re.findall(r"steps\.(\w+)\.outcome == 'success'", cond)), None)
        if sid is None:
            continue
        assert not _gh_if(cond, {sid: {"outcome": "skipped", "outputs": {}}}), cond        # 前步 rc≠0 → build 被跳過 → 不觸發
        assert _gh_if(cond, {sid: {"outcome": "success", "outputs": {"ok": "0"}}}), cond   # build 以 ok=0 正常收尾 → 觸發
        assert not _gh_if(cond, {sid: {"outcome": "success", "outputs": {"ok": "1"}}}), cond
        assert not _gh_if(cond, {sid: {"outcome": "success", "outputs": {"ok": "0"}}}, cancelled=True), cond


# ---- 每日班中止（docs/P4-PREVIEW.md §35）：中止摘要、只印類別、daily.yml 的中止狀態步驟 ----
_SECRET = "https://api.example.invalid/v4/data?token=SECRET123 Read timed out. (read timeout=30)"


def test_abort_message_prints_class_only_for_foreign_errors():
    """非本專案自訂例外（網路／系統／FinMind／官方端點）只印類別；自訂例外無上游才印訊息；`from e` 或含網址樣式者不印。"""
    from iching import twse as TW
    from iching.fm import FinMindError
    for e in (OSError(_SECRET), ValueError(_SECRET), FinMindError(_SECRET), TW.TwseError(_SECRET), ConnectionError(_SECRET)):
        m = DR.abort_message(e)
        assert m.startswith(type(e).__name__ + "（") and "SECRET" not in m and "example" not in m and "timeout" not in m, m
    own = DC.DailyCoreError("2026-11-26 的排名池不一致：['7710']")
    assert DR.abort_message(own) == "DailyCoreError: 2026-11-26 的排名池不一致：['7710']"
    try:
        try:
            raise OSError(_SECRET)
        except OSError as e:
            raise DC.DailyCoreError(f"pool 讀取失敗 x：{e}") from e
    except DC.DailyCoreError as e:
        m = DR.abort_message(e)
    assert m == "DailyCoreError（上游 OSError；例外內容不印）"
    try:
        try:
            raise OSError(_SECRET)
        except OSError:
            raise DP.DailyPipelineError("隱含串接")              # 無 from：__context__ 仍在 → 同樣不印
    except DP.DailyPipelineError as e:
        assert "隱含" not in DR.abort_message(e) and "OSError" in DR.abort_message(e)
    assert "SECRET" not in DR.abort_message(DF.DailyFetchError(_SECRET))  # 自訂例外但訊息含網址樣式
    assert len(DR.abort_message(DC.DailyCoreError("x" * 9000))) < 2100


def test_abort_writes_summary_without_exception_text(world, tmp_path, capsys, monkeypatch):
    """rc=2 時 --summary-out 寫中止摘要：status／error_class／last_date／upto，不含例外內容；stderr 只印類別。
    不帶 --summary-out 時 rc 與 stderr 相同、不寫檔。"""
    repo = tmp_path / "repo"
    shutil.copytree(world["seed"], repo)
    last = json.loads((repo / DC.STATE_FILE).read_text(encoding="utf-8"))["last_date"]

    def boom(*a, **k):
        raise OSError(_SECRET)
    monkeypatch.setattr(DP, "run_pipeline", boom)
    sp = tmp_path / "abort.json"
    assert DR.main(["--root", str(repo), "--date", "2026-12-16", "--summary-out", str(sp)], fetcher=object()) == 2
    err = capsys.readouterr().err
    assert err.strip() == "[daily 中止] OSError（例外內容不印；只印類別）"
    text = sp.read_text(encoding="utf-8")
    assert json.loads(text) == {"status": "aborted", "error_class": "OSError", "last_date": last, "upto": "2026-12-16"}
    assert "SECRET" not in text and "example" not in text and "://" not in text
    assert DR.main(["--root", str(repo), "--date", "2026-12-16"], fetcher=object()) == 2
    assert capsys.readouterr().err.strip() == "[daily 中止] OSError（例外內容不印；只印類別）"

    def boom2(*a, **k):
        raise DC.DailyCoreError("2026-11-26 的排名池不一致：['7710']")
    monkeypatch.setattr(DP, "run_pipeline", boom2)
    assert DR.main(["--root", str(tmp_path / "nowhere"), "--date", "2026-12-16", "--summary-out", str(sp)], fetcher=object()) == 2
    assert "排名池不一致：['7710']" in capsys.readouterr().err         # 自訂例外仍印訊息（診斷需要）
    j = json.loads(sp.read_text(encoding="utf-8"))
    assert j == {"status": "aborted", "error_class": "DailyCoreError", "last_date": None, "upto": "2026-12-16"}   # 狀態讀不到 → null
    assert "7710" not in sp.read_text(encoding="utf-8")                 # 摘要檔不含例外內容


def test_daily_workflow_halt_step():
    """中止狀態步驟：每日班步驟有 id；if 只在該步驟 outcome 為 failure 時成立（skipped／success／null 都不成立，且不比 outputs）；
    只 commit data/web/status.json；任何失敗都 exit 0（不新增失敗點、不蓋掉原結論）；排在 Commit & push 正後面；成功路徑步驟序不變。"""
    text = (ROOT / ".github/workflows/daily.yml").read_text(encoding="utf-8")
    steps = yaml.safe_load(text)["jobs"]["daily"]["steps"]
    names = [s.get("name") or s.get("uses") for s in steps]
    daily = next(s for s in steps if "daily_run.py" in (s.get("run") or ""))
    assert daily["id"] == "daily" and daily["if"] == "${{ steps.gate.outputs.skip != '1' }}"
    i_halt = next(i for i, s in enumerate(steps) if s.get("id") == "halt")
    halt = steps[i_halt]
    assert steps[i_halt - 1].get("id") == "commit"                          # 排在 Commit & push 正後面、各紅燈之前
    assert steps[-1]["uses"] == "./.github/actions/notify-failure" and steps[-1]["if"] == "failure() || cancelled()"
    assert halt["if"] == "${{ failure() && steps.daily.outcome == 'failure' }}"
    assert "outputs" not in halt["if"] and "continue-on-error" not in halt
    for outcome in ("skipped", "success", "cancelled", None):                # null == 'failure'：0 vs NaN → 不成立
        assert not _gh_eq(outcome, "failure"), outcome
    assert _gh_eq("failure", "failure")
    run = halt["run"]
    assert 'build_status.py --root . --aborted --summary "$RUNNER_TEMP/daily_summary.json" $gate_arg' in run
    assert halt["env"] == {"RUN_DATE": "${{ inputs.date }}", "GATE_SHIFT_DAY": "${{ steps.gate.outputs.shift_day }}",
                           "GATE_STARTED": "${{ steps.gate.outputs.started_at }}"}
    assert '--gate-shift-day "$GATE_SHIFT_DAY" --gate-started "$GATE_STARTED"' in run and 'if [ -n "$RUN_DATE" ]; then gate_arg="--no-gate"; fi' in run
    adds = [ln.strip() for ln in run.splitlines() if ln.strip().startswith("git add")]
    assert adds == ["git add -- data/web/status.json"]
    assert 'git commit -q -m "daily: halted' in run and run.count("-- data/web/status.json") >= 2
    assert '!= "data/web/status.json"' in run                              # staged 不是只有這一檔就不 commit
    assert "pull --rebase --autostash" in run and "git push origin" in run and "for i in 1 2 3" in run
    assert "exit 1" not in run and run.rstrip().endswith("exit 0") and "::error::" not in run
    assert "FINMIND_TOKEN" not in str(halt) and "secrets." not in str(halt)
    # 成功路徑：其餘步驟序與 if 不變（halt 是唯一新增步驟、唯一引用 steps.daily 的地方）
    assert names.count(halt["name"]) == 1 and len(steps) == 24                # §36 多一個閘門步驟
    assert [s.get("id") for s in steps if s.get("id")] == ["gate", "daily", "ind", "web", "ev", "kline", "limits", "pick", "trial", "status",
                                                            "commit", "halt"]
    assert sum("steps.daily." in str(s.get("if") or "") for s in steps) == 1
    commit = next(s for s in steps if s.get("id") == "commit")
    assert commit["if"] == "${{ steps.gate.outputs.skip != '1' }}" and "git add data runs/collect" in commit["run"]
