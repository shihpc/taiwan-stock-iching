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


def _world(base: Path, sign: float) -> tuple[Path, Path]:
    cache, root = base / "cache", base / "root"
    cache.mkdir(parents=True)
    rng = np.random.default_rng(3)
    sids = {m: [str(1000 * (k + 1) + i) for i in range(N_ST)] for k, m in enumerate(P.MARKETS)}
    drift = {s: (i / (N_ST - 1) - 0.5) for m in P.MARKETS for i, s in enumerate(sids[m])}      # −0.5～+0.5
    with Store(cache / "prices.db") as p, Store(cache / "chips.db") as c:
        px = {s: 50.0 for s in drift}
        for i, d in enumerate(CAL):
            rows, mg = [], []
            for s in drift:
                o = px[s] * (1 + rng.normal(0, 0.002))
                cl = o * (1 + sign * 0.004 * drift[s] + rng.normal(0, 0.006))
                px[s] = cl
                rows.append({"date": d, "stock_id": s, "open": o, "max": max(o, cl) * 1.004, "min": min(o, cl) * 0.996, "close": cl,
                             "Trading_Volume": 1e6, "Trading_money": 6e7, "spread": 0.0})
                mg.append({"date": d, "stock_id": s, "MarginPurchaseTodayBalance": 1000 + i, "ShortSaleTodayBalance": 10})
            p.record_success("price_daily", "raw_price_daily", d, rows, DV, "X")
            c.record_success("margin", "raw_margin", d, mg, DV, "X")
            for ix in ("TAIEX", "TPEx"):
                p.record_success("index_price", "raw_index_price", f"{ix}:{d}", [{"date": d, "stock_id": ix, "open": 100.0, "max": 101.0, "min": 99.0, "close": 100.0}], DV, "X")
        p.record_success("dividend_result", "raw_dividend_result", "0:0", [{"date": CAL[0], "stock_id": "0", "before_price": 1.0, "after_price": 1.0}], DV, "X")
    cross = json.loads((ROOT / "data" / "state" / "cross.json").read_text(encoding="utf-8"))
    mv = {m: build_params(m).model_version() for m in MARKETS}
    adv = SimpleNamespace(window=cross["adv"]["window"], threshold=cross["adv"]["threshold"])
    st = ScoreStore(cache / "scores.db")
    sha = st.set_params(DV, build_params_payload(mv, int(cross["meta"]["window"]), adv, fundamentals=True))
    assert sha == H.BS.EXPECTED_PARAMS_SHA
    fl = json.dumps({"basic_state": "S2", "by_direction": {d: {"threshold_shift_deciles": 0.0, "quota_multiplier": 1.0} for d in P.DIRECTIONS}})
    for i in range(N_W, N_W + N_V + N_H):
        rows = []
        for m in P.MARKETS:
            for hz in P.HORIZONS:
                rows.append((mv[m], {"market": m, "horizon": hz, "stock_id": H.MARKET_STOCK_ID, "date": CAL[i], "scope": "market_index", "flags": fl}))
                for s in sids[m]:
                    v = float(np.clip(50 + 60 * drift[s] + rng.normal(0, 5), 8, 92))
                    rows.append((mv[m], {"market": m, "horizon": hz, "stock_id": s, "date": CAL[i], "scope": "stock", "base_score": v, "in_rank_pool": 1,
                                         "coverage": "full", "king_wen": 1, "lines_formal": "111111",
                                         **{f"line_{k}": v for k in range(1, 7)}, **{f"line_{k}_unknown": 0 for k in range(1, 7)}}))
        st.write_day(DV, CAL[i], rows, {"text_version": "t"})
    st.close()
    (root / "data" / "pick").mkdir(parents=True)
    (root / "data" / "calendar_tpe.json").write_text(json.dumps({"dates": CAL}), encoding="utf-8")
    for rel in ("data/rank_table.json", "data/pick/t0.json"):
        shutil.copy(ROOT / rel, root / rel)
    return cache, root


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
    cache, root = _world(base, request.param)
    return SimpleNamespace(cache=cache, root=root, sign=request.param)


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

    # ③ 正式跑：種入的效果要被讀出來；段別常數有還原
    assert _run(world) == H.RC_DONE
    assert set(H.EXP.SEGMENTS) == {"train", "valid"} and "holdout" not in H.BS.YEAR_ROLE
    r = json.loads(res_path.read_text(encoding="utf-8"))
    want = "pass" if world.sign > 0 else "reverse"
    assert {r["lists"][f"short|{d}"]["read"] for d in P.DIRECTIONS} == {want}
    assert {r["lists"][f"{hz}|{d}"]["read"] for hz in ("swing", "mid") for d in P.DIRECTIONS} == {"insufficient"}
    assert r["holdout"] == list(SEG_H) and r["short_ratio_used"] is True and len(r["daily_lists"]) == N_H
    assert len(r["registered"]) == 6 and all(np.sign(c["ic"]["ic_mean"]) == world.sign for c in r["registered"])
    out = capsys.readouterr().out
    assert out.count("HOLDOUT ") == 2 and ("過關" if world.sign > 0 else "顯著相反") in out

    # ④ 鎖：第二次不重算、內容不變
    before = res_path.read_bytes()
    touched.clear()
    assert _run(world) == H.RC_USED and touched == [] and res_path.read_bytes() == before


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
