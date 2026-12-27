"""選多空保留段驗證（docs/P4-PREVIEW.md §37）：scripts/holdout_once.py。全部離線，不含任何真實保留段報酬。

- 名單重建：以 repo 內真實原料包與分數檔，和 `build_pick.build()`（拿掉交易限制與融券）逐檔比對。
- 端到端：合成 DB＋合成日曆，種入正／負的分數效果，驗判讀、鎖、彩排守門與保留段前置守門。
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import build_pick as BP  # noqa: E402
import holdout_once as H  # noqa: E402
from iching import pick as P  # noqa: E402
from iching.daily_core import load_factors_file  # noqa: E402
from iching.run_common import build_params_payload  # noqa: E402
from iching.score.params import MARKETS, Rules, build_params  # noqa: E402
from iching.scores_io import ScoreStore  # noqa: E402
from iching.store import Store  # noqa: E402


# ---------------------------------------------------------------------------
# 名單重建＝每日班
@pytest.mark.parametrize("T", ["2026-11-20", "2026-12-18"])
def test_lists_match_build_pick_on_real_bundles(tmp_path, T):
    root = tmp_path / "root"
    (root / "data" / "pick").mkdir(parents=True)
    (root / "runs").mkdir()
    for rel in ("data/scores", "data/calendar_tpe.json", "data/factors.json", "data/pick/t0.json", "runs/collect"):
        (root / rel).symlink_to(ROOT / rel)
    want = BP.build(root, T, None)["snap"]                       # 沒有 lim.json、沒有融券：限制未檢查、D2 不扣
    assert want["mode"] == "grade" and want["d2"]["status"] == "no_fetch"

    sc = BP.load_scores(root, T)
    pool = {s for s, v in sc["stocks"].items() if v["pool"]}
    cal = BP.load_calendar(root, T)
    ser, _ = BP.load_series(root, cal, pool)
    pan = H.Panel(cal, 0, len(cal))
    for sid, w in ser.items():
        pan.data[sid] = np.vstack([w["open"], w["high"], w["low"], w["close"], w["amount"], w["volume"], w["margin_balance"],
                                   np.full(len(cal), np.nan)])
    _, fac, _ = load_factors_file(root / "data" / "factors.json")
    stocks = {s: {"mk": v["mk"], "h": {hz: (x["bs"], P.short_raw(x["lines"], hz)) for hz, x in v["h"].items() if x["pool"]}}
              for s, v in sc["stocks"].items() if v["pool"]}
    t0 = json.loads((root / "data" / "pick" / "t0.json").read_text(encoding="utf-8"))
    got = H.day_lists(len(cal) - 1, pan, fac, sc["market"], stocks, t0, Rules(), use_short=False)
    n = 0
    for (m, hz), g in got.items():
        w = want["blocks"][f"{m}|{hz}"]["lists"]
        assert g["long"] == w["long"], (m, hz)
        assert w["short_confirmed"] == [] and g["short"] == w["short_research"], (m, hz)
        n += len(g["long"]) + len(g["short"])
    assert n > 10

    # 同一天改由 DB 供給（欄位順序、line_k／unknown 對位、排名池過濾）：名單不得有任何一檔不同
    cache = tmp_path / "cache"
    cache.mkdir()
    seen = sorted({d for d in cal if (ROOT / "runs" / "collect" / f"{d}-daily.json.gz").exists()})
    with Store(cache / "prices.db") as p, Store(cache / "chips.db") as c:
        for d in seen:
            i = cal.index(d)
            get = lambda w, f: None if np.isnan(w[f][i]) else float(w[f][i])                     # noqa: E731
            p.record_success("price_daily", "raw_price_daily", d, [
                {"date": d, "stock_id": s, "open": get(w, "open"), "max": get(w, "high"), "min": get(w, "low"), "close": get(w, "close"),
                 "Trading_money": get(w, "amount"), "Trading_Volume": get(w, "volume")} for s, w in ser.items()], DV, "X")
            c.record_success("margin", "raw_margin", d, [
                {"date": d, "stock_id": s, "MarginPurchaseTodayBalance": get(w, "margin_balance"), "ShortSaleTodayBalance": None} for s, w in ser.items()], DV, "X")
    raw = json.loads((ROOT / "data" / "scores" / f"{T}.json").read_text(encoding="utf-8"))["rows"]
    st = _score_store(cache / "scores.db")
    mv = {m: build_params(m).model_version() for m in MARKETS}
    st.write_day(DV, T, [(mv[r["market"]], {**r, "date": T, "stock_id": H.MARKET_STOCK_ID if r["scope"] == "market_index" else r["stock_id"]})
                         for r in raw], {"text_version": "t"})
    flags, rows = H.load_scores(st, DV, T, T)
    st.close()
    pan2 = H.load_panel(cache, DV, cal, len(cal) - 1, len(cal), set(rows[T]))
    assert H.day_lists(len(cal) - 1, pan2, fac, flags[T], rows[T], t0, Rules()) == got
    assert pan2.has_short and pan2.d2_checked == 0                                              # 有欄位但全空＝沒有查到，不得當成有扣


def test_panel_put_and_window_rules():
    cal = [f"2020-01-{i:02d}" for i in range(1, 11)]
    p = H.Panel(cal, 2, 8)
    p.put("1", cal[3], "close", 0)                 # 價格 ≤0 視為缺
    p.put("1", cal[3], "volume", 0)                # 量 0 要留
    p.put("1", cal[9], "close", 5.0)               # 範圍外
    p.put("1", cal[7], "close", "12.5")
    w = p.window("1", 7)
    assert w["close"].size == 6 and np.isnan(w["close"][1]) and w["close"][-1] == 12.5 and w["volume"][1] == 0
    assert np.isnan(p.window("無此檔", 7)["close"]).all()


def test_load_scores_treats_unknown_line_as_missing(tmp_path):
    st = _score_store(tmp_path / "scores.db")
    mv = build_params("twse").model_version()
    val = {2: 20.0, 3: 35.0, 4: 60.0, 5: 80.0}
    base = {"market": "twse", "horizon": "short", "date": "2026-01-05", "scope": "stock", "base_score": 50.0, "in_rank_pool": 1, "coverage": "full",
            "king_wen": 1, "lines_formal": "111111", **{f"line_{k}": v for k, v in val.items()}, **{f"line_{k}_unknown": 0 for k in range(1, 7)}}
    st.write_day(DV, "2026-01-05", [(mv, {**base, "stock_id": "1000"}), (mv, {**base, "stock_id": "1001", "line_4_unknown": 1}),
                                    (mv, {**base, "stock_id": "1002", "in_rank_pool": 0})], {"text_version": "t"})
    _, rows = H.load_scores(st, DV, "2026-01-05", "2026-01-05")
    st.close()
    got = {s: v["h"]["short"][1] for s, v in rows["2026-01-05"].items()}
    assert got == {"1000": P.short_raw(val, "short"), "1001": P.short_raw({**val, 4: None}, "short")} and got["1000"] != got["1001"]


# ---------------------------------------------------------------------------
# 判讀門檻
@pytest.mark.parametrize("t,halves,days,blocks,want", [
    (2.0, [0.01, 0.001], 60, 12.4, "pass"),
    (1.99, [0.01, 0.01], 300, 12.4, "fail"),
    (3.0, [0.03, -0.001], 300, 12.4, "fail"),
    (-2.0, [-0.01, -0.01], 300, 12.4, "reverse"),
    (-3.0, [-0.03, 0.001], 300, 12.4, "fail"),
    (5.0, [0.01, 0.01], 59, 12.4, "fail"),
    (5.0, [0.01, 0.01], 300, 6.03, "insufficient"),
    (float("nan"), [0.01, 0.01], 300, 12.4, "fail"),
])
def test_read_thresholds(t, halves, days, blocks, want):
    assert H.read_list({"t": t, "halves": halves, "days": days, "n_blocks": blocks}) == want


def test_list_test_hand_calc():
    cal = [f"d{i:03d}" for i in range(200)]
    b = (0, 150)
    lists = {i: {(m, "short"): {"long": ["a", "x"], "short": ["b"]} if m == "twse" else {"long": ["c"], "short": []} for m in P.MARKETS} for i in range(150)}
    rets = {i: {"twse": {"a": 0.05, "b": -0.03, "z": 0.01}, "tpex": {"c": 0.02, "d": 0.00}} for i in range(150)}   # x 沒有報酬列
    rets[30]["twse"]["a"] = 0.08
    o = H.list_test(lists, rets, "short", "long", b, cal)
    assert o["days_eligible"] == 150 - 11 - 20 == o["days"] and o["names"] == 2 * o["days"] and o["names_dropped"] == o["days"]
    base, d30 = ((0.05 - 0.01) + (0.02 - 0.01)) / 2, ((0.08 - 0.02) + (0.02 - 0.01)) / 2
    assert o["excess"] == pytest.approx((base * (o["days"] - 1) + d30) / o["days"])
    assert o["first"] == "d020" and o["last"] == "d138"
    s = H.list_test(lists, rets, "short", "short", b, cal)
    assert s["halves"][1] == pytest.approx(0.04) and s["raw_return"] == pytest.approx(-0.03)      # 做空：輸給池平均為正


def test_constants_are_registered_values():
    assert H.HOLDOUT == ("2025-01-01", "2026-08-31") and H.T_MIN == 2.0 and H.EMBARGO_DAYS == 20
    assert H.H_BY_HORIZON == {"short": 10, "swing": 20, "mid": 40} and H.HIST_N == BP.HIST_N
    doc = (ROOT / "docs" / "P4-PREVIEW.md").read_text(encoding="utf-8")
    assert "## 37." in doc and H.RULE in doc


# ---------------------------------------------------------------------------
# 端到端（合成世界）
DV = "fm-synth"
N_W, N_V, N_H, N_T = 80, 170, 280, 15
N_ST = 36                               # 每市場檔數（≥30 才有 IC）


def _cal() -> list[str]:
    import datetime as dt
    out, d = [], dt.date(2023, 1, 2)
    while len(out) < N_W + N_V + N_H + N_T:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += dt.timedelta(days=1)
    return out


CAL = _cal()
SEG_V = (CAL[N_W], CAL[N_W + N_V - 1])
SEG_H = (CAL[N_W + N_V], CAL[N_W + N_V + N_H - 1])


def _score_store(path: Path) -> ScoreStore:
    cross = json.loads((ROOT / "data" / "state" / "cross.json").read_text(encoding="utf-8"))
    mv = {m: build_params(m).model_version() for m in MARKETS}
    st = ScoreStore(path)
    adv = SimpleNamespace(window=cross["adv"]["window"], threshold=cross["adv"]["threshold"])
    assert st.set_params(DV, build_params_payload(mv, int(cross["meta"]["window"]), adv, fundamentals=True)) == H.BS.EXPECTED_PARAMS_SHA
    return st


def _world(base: Path, sign: float) -> tuple[Path, Path, dict]:
    cache, root = base / "cache", base / "root"
    cache.mkdir(parents=True)
    rng = np.random.default_rng(3)
    sids = {m: [str(1000 * (k + 1) + i) for i in range(N_ST)] for k, m in enumerate(P.MARKETS)}
    drift = {s: (i / (N_ST - 1) - 0.5) for m in P.MARKETS for i, s in enumerate(sids[m])}      # −0.5～+0.5
    raw = {"o": np.zeros((len(CAL), len(drift))), "c": np.zeros((len(CAL), len(drift))), "f": np.ones((len(CAL), len(drift))),
           "lu": np.zeros((len(CAL), len(drift)), bool), "pool": np.ones((len(CAL), len(drift)), bool)}
    ev = []
    with Store(cache / "prices.db") as p, Store(cache / "chips.db") as c:
        px = {s: 50.0 for s in drift}
        for i, d in enumerate(CAL):
            rows, mg = [], []
            for j, s in enumerate(drift):
                if i and (i + 5 * j) % 90 == 0:                          # 除權息：參考價＝前收 × 0.9
                    ev.append({"date": d, "stock_id": s, "before_price": px[s], "after_price": px[s] * 0.9})
                    raw["f"][i:, j] /= 0.9
                    px[s] *= 0.9
                o = px[s] * (1 + rng.normal(0, 0.002))
                if i and (i + 11 * j) % 53 == 0 and (i + 5 * j) % 90:     # 開盤漲停
                    o, raw["lu"][i, j] = round(px[s] * 1.10, 2) + 0.01, True
                raw["pool"][i, j] = (i // 7 + j) % 9 != 0                 # 進出排名池
                cl = o * (1 + sign * 0.004 * drift[s] + rng.normal(0, 0.006))
                px[s] = cl
                raw["o"][i, j], raw["c"][i, j] = o, cl
                rows.append({"date": d, "stock_id": s, "open": o, "max": max(o, cl) * 1.004, "min": min(o, cl) * 0.996, "close": cl,
                             "Trading_Volume": 1e6, "Trading_money": 6e7, "spread": 0.0})
                mg.append({"date": d, "stock_id": s, "MarginPurchaseTodayBalance": 1000 + i, "ShortSaleTodayBalance": 10})
            p.record_success("price_daily", "raw_price_daily", d, rows, DV, "X")
            c.record_success("margin", "raw_margin", d, mg, DV, "X")
            for ix in ("TAIEX", "TPEx"):
                p.record_success("index_price", "raw_index_price", f"{ix}:{d}", [{"date": d, "stock_id": ix, "open": 100.0, "max": 101.0, "min": 99.0, "close": 100.0}], DV, "X")
        p.record_success("dividend_result", "raw_dividend_result", "0:0", ev, DV, "X")
    mv = {m: build_params(m).model_version() for m in MARKETS}
    st = _score_store(cache / "scores.db")
    col = {s: j for j, s in enumerate(drift)}
    fl = json.dumps({"basic_state": "S2", "by_direction": {d: {"threshold_shift_deciles": 0.0, "quota_multiplier": 1.0} for d in P.DIRECTIONS}})
    for i in range(N_W, N_W + N_V + N_H):
        rows = []
        for m in P.MARKETS:
            for hz in P.HORIZONS:
                rows.append((mv[m], {"market": m, "horizon": hz, "stock_id": H.MARKET_STOCK_ID, "date": CAL[i], "scope": "market_index", "flags": fl}))
                for s in sids[m]:
                    v = float(np.clip(50 + 60 * drift[s] + rng.normal(0, 5), 8, 92))
                    rows.append((mv[m], {"market": m, "horizon": hz, "stock_id": s, "date": CAL[i], "scope": "stock", "base_score": v,
                                         "in_rank_pool": int(raw["pool"][i, col[s]]),
                                         "coverage": "full", "king_wen": 1, "lines_formal": "111111",
                                         **{f"line_{k}": v for k in range(1, 7)}, **{f"line_{k}_unknown": 0 for k in range(1, 7)}}))
        st.write_day(DV, CAL[i], rows, {"text_version": "t"})
    st.close()
    (root / "data" / "pick").mkdir(parents=True)
    (root / "data" / "calendar_tpe.json").write_text(json.dumps({"dates": CAL}), encoding="utf-8")
    for rel in ("data/rank_table.json", "data/pick/t0.json"):
        shutil.copy(ROOT / rel, root / rel)
    raw["col"], raw["mk"] = col, {s: m for m in P.MARKETS for s in sids[m]}
    return cache, root, raw


def _patch(mp):
    mp.setattr(H, "HOLDOUT", SEG_H)
    mp.setitem(H.EXP.SEGMENTS, "valid", SEG_V)


def _write_refs(cache: Path, root: Path, shift: float = 0.0) -> None:
    out = H.export_segment(cache, cache / "ref", root / "data" / "calendar_tpe.json", DV, "valid", SEG_V)
    cells = H.registered_cells(out, "valid", CAL, H.windows.segment_bounds(CAL, *SEG_V), root / "data" / "rank_table.json")
    for c in cells:
        c["ic"]["ic_mean"] += shift
    for rel in {*H.PEER_REFS, H.REHEARSAL_REF}:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(json.dumps(H.BS._jsonable({"cells": cells})), encoding="utf-8")


@pytest.fixture(scope="module", params=[1.0, -1.0], ids=["edge", "reverse"])
def world(request, tmp_path_factory):
    base = tmp_path_factory.mktemp("holdout")
    cache, root, raw = _world(base, request.param)
    return SimpleNamespace(cache=cache, root=root, raw=raw, sign=request.param)


def _recompute(raw: dict, daily: dict, hz: str, direction: str) -> tuple[float, float, list[float], int]:
    """不經 export_dataset／iching.stats，直接由合成價格重算 §37.2：（超額、t、前後半、名單日）。"""
    h = {"short": 10, "swing": 20, "mid": 40}[hz]
    a0, a1 = N_W + N_V, N_W + N_V + N_H
    adj_o, adj_c = raw["o"] * raw["f"], raw["c"] * raw["f"]
    xs = []
    for i in range(a0 + 20, a1 - h - 1):
        day = []
        for m in P.MARKETS:
            ret = {s: adj_c[i + 1 + h, j] / adj_o[i + 1, j] - 1 for s, j in raw["col"].items()
                   if raw["mk"][s] == m and raw["pool"][i, j] and not raw["lu"][i + 1, j]}
            mu = np.mean(list(ret.values()))
            day += [(ret[s] - mu) * (1 if direction == "long" else -1) for s in daily[CAL[i]][f"{m}|{hz}"][direction] if s in ret]
        if day:
            xs.append(np.mean(day))
    x = np.asarray(xs)
    e, n = x - x.mean(), len(x)
    var = (e @ e) / n + sum(2 * (1 - q / (h + 1)) * (e[q:] @ e[:-q]) / (n - q) for q in range(1, h + 1))
    return x.mean(), x.mean() / np.sqrt(var / n), [x[:n // 2].mean(), x[n // 2:].mean()], n


def _run(w) -> int:
    return H.main(["--cache-dir", str(w.cache), "--root", str(w.root)])


def test_end_to_end_guards_then_result_then_lock(world, monkeypatch, capsys):
    _patch(monkeypatch)
    res_path = world.cache / "holdout" / "result.json"
    real_export = H.export_segment
    touched: list[str] = []

    def spy(cache, work, calendar, dv, name, seg):
        touched.append(name)
        return real_export(cache, work, calendar, dv, name, seg)
    monkeypatch.setattr(H, "export_segment", spy)

    # ① 彩排對不上 → rc 2，保留段報酬沒被算、沒有結果檔
    _write_refs(world.cache, world.root, shift=0.01)
    touched.clear()
    assert _run(world) == H.RC_ABORT and touched == ["valid"] and not res_path.exists()
    assert "保留段沒有動用" in capsys.readouterr().err

    # ② 保留段名單不足 → rc 2，同樣沒算保留段報酬
    _write_refs(world.cache, world.root)
    real_lists = H.segment_lists

    def thin(cache, store, dv, cal, seg, t0, label):
        H.need(label != "保留段", "模擬：保留段名單不足")
        return real_lists(cache, store, dv, cal, seg, t0, label)
    monkeypatch.setattr(H, "segment_lists", thin)
    touched.clear()
    assert _run(world) == H.RC_ABORT and touched == ["valid"] and not res_path.exists()
    monkeypatch.setattr(H, "segment_lists", real_lists)
    assert not (world.cache / "holdout" / "started.json").exists()

    # ③ 正式跑：種入的效果要被讀出來；段別常數有還原
    assert _run(world) == H.RC_DONE
    assert set(H.EXP.SEGMENTS) == {"train", "valid"} and "holdout" not in H.BS.YEAR_ROLE
    r = json.loads(res_path.read_text(encoding="utf-8"))
    want = "pass" if world.sign > 0 else "reverse"
    assert {r["lists"][f"short|{d}"]["read"] for d in P.DIRECTIONS} == {want}
    assert {r["lists"][f"{hz}|{d}"]["read"] for hz in ("swing", "mid") for d in P.DIRECTIONS} == {"insufficient"}
    assert r["holdout"] == list(SEG_H) and r["short_ratio"]["checked"] > 0 and r["attempt"] == 1 and len(r["daily_lists"]) == N_H
    assert len(r["registered"]) == 6 and all(np.sign(c["ic"]["ic_mean"]) == world.sign for c in r["registered"])
    out = capsys.readouterr().out
    assert out.count("HOLDOUT ") == 2 and ("過關" if world.sign > 0 else "顯著相反") in out

    # 逐格獨立重算（含開盤漲停、除權息、進出排名池）
    for hz in P.HORIZONS:
        for d in P.DIRECTIONS:
            o, (ex, t, hv, n) = r["lists"][f"{hz}|{d}"], _recompute(world.raw, r["daily_lists"], hz, d)
            assert o["days"] == n and o["excess"] == pytest.approx(ex, abs=1e-6), (hz, d)          # CSV 的 fwd_ret 只到小數 6 位
            assert o["t"] == pytest.approx(t, rel=1e-3) and o["halves"] == pytest.approx(hv, abs=1e-6), (hz, d)
    assert any(world.raw["lu"][i, world.raw["col"][s]] for i in range(N_W + N_V + 21, N_W + N_V + 200) for s in r["daily_lists"][CAL[i - 1]]["twse|short"]["long"])

    # ④ 鎖：第二次不重算、內容不變；報告不見了也能由結果檔補回
    rep = (world.cache / "holdout" / "report.txt")
    rep_txt = rep.read_text(encoding="utf-8")
    assert "K＝216" in rep_txt
    rep.unlink()
    before = res_path.read_bytes()
    touched.clear()
    assert _run(world) == H.RC_USED and touched == [] and res_path.read_bytes() == before
    assert rep.read_text(encoding="utf-8") == rep_txt


def test_segment_list_guards(world, monkeypatch, tmp_path):
    """名單太空、大盤旗標缺欄都要停（真的跑守門，不是模擬）。"""
    _patch(monkeypatch)
    t0 = json.loads((ROOT / "data" / "pick" / "t0.json").read_text(encoding="utf-8"))
    st = ScoreStore(world.cache / "scores.db", readonly=True)
    seg = (CAL[N_W], CAL[N_W + 59])
    monkeypatch.setattr(H, "day_lists", lambda *a, **k: {(m, hz): {"long": ["1000"], "short": []} for m in P.MARKETS for hz in P.HORIZONS})
    with pytest.raises(H.HoldoutError, match="短線short 名單只有 0%"):
        H.segment_lists(world.cache, st, DV, CAL, seg, t0, "x")
    real = H.load_scores

    def broken(*a):
        fl, rows = real(*a)
        fl[CAL[N_W + 3]][("twse", "mid")] = {"basic_state": "S2"}
        return fl, rows
    monkeypatch.setattr(H, "load_scores", broken)
    with pytest.raises(H.HoldoutError, match="大盤列不齊"):
        H.segment_lists(world.cache, st, DV, CAL, seg, t0, "x")
    st.close()


def test_result_lock_written_before_anything_visible(world, monkeypatch, tmp_path, capsys):
    """結果檔寫不出去時，不得留下看得到數字的報告（否則等於看過結果還能重跑）。"""
    _patch(monkeypatch)
    cache = tmp_path / "cache"
    shutil.copytree(world.cache, cache, ignore=shutil.ignore_patterns("holdout"))
    _write_refs(cache, world.root)
    real = Path.replace

    def boom(self, target):
        if Path(target).name == "result.json":
            raise OSError("模擬：磁碟滿")
        return real(self, target)
    monkeypatch.setattr(Path, "replace", boom)
    w = SimpleNamespace(cache=cache, root=world.root)
    assert _run(w) == H.RC_ABORT and not (cache / "holdout" / "report.txt").exists()
    got = capsys.readouterr()
    assert "HOLDOUT " not in got.out and "沒有寫出結果" in got.err and "模擬：磁碟滿" in got.err
    assert not list((cache / "holdout").glob("result.*"))
    assert len(json.loads((cache / "holdout" / "started.json").read_text(encoding="utf-8"))) == 1


def test_segments_same_sign_needs_all_three():
    c = {"market": "twse", "horizon": "short", "ic": {"ic_mean": 0.05, "nw_t_h": 3.0}, "window": {"n_blocks_t5": 12.4}, "secondary1": {"pos_share": 0.6},
         "secondary2": {"excess_mean": 0.01, "boot_ci": [0.001, 0.02]}, "robust": {"years_same_sign": True, "cost_flips": False}}
    peer = lambda v: {"cells": [{"market": "twse", "horizon": "short", "ic": {"ic_mean": v}}]}      # noqa: E731
    out = []
    for a, b in ((0.01, 0.02), (0.01, -0.02)):
        x = json.loads(json.dumps(c))
        H.finalize_registered([x], [peer(a), peer(b)])
        out.append((x["robust"]["segments_same_sign"], x["verdict"]))
    assert out[0][0] is True and out[1][0] is False and out[0][1] != out[1][1]


def test_missing_score_day_aborts(world, monkeypatch, tmp_path, capsys):
    _patch(monkeypatch)
    cache = tmp_path / "cache"
    shutil.copytree(world.cache, cache, ignore=shutil.ignore_patterns("holdout", "ref"))
    st = ScoreStore(cache / "scores.db")
    st.conn.execute("DELETE FROM scores WHERE date=?", (CAL[N_W + N_V + 40],))
    with pytest.raises(H.HoldoutError, match="沒有分數"):
        H.segment_lists(cache, st, DV, CAL, SEG_H, {}, "保留段")
    st.close()


# ---------------------------------------------------------------------------
def test_shell_script_static():
    p = ROOT / "scripts" / "hetzner_holdout.sh"
    assert subprocess.run(["bash", "-n", str(p)], capture_output=True).returncode == 0
    s = p.read_text(encoding="utf-8")
    assert "holdout_once.py" in s and "hetzner/holdout-" in s and "git push -q origin" in s and "--force" not in s
