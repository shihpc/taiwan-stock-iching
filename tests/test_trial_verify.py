"""試算卦準確度驗證（scripts/trial_verify.py；docs/P4-PREVIEW.md §39）。全部用合成資料與臨時 git repo，不比對 repo 內真實快照。"""
from __future__ import annotations

import datetime as dt
import gzip
import importlib.util
import json
import subprocess
from math import comb
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("trial_verify", ROOT / "scripts" / "trial_verify.py")
V = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(V)

SHA = "abc"
AFTER = dt.datetime(2027, 1, 23, 10, 30, tzinfo=V.TPE)
N_STOCKS = 520


def git(root, *a):
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True, text=True).stdout


def put(root: Path, rel: str, obj) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(obj).encode()
    p.write_bytes(gzip.compress(raw) if rel.endswith(".gz") else raw)


def scores(l5: float, l6: float, sha: str = SHA) -> dict:
    rows = [{"market": m, "stock_id": V.MARKET_ID, "horizon": h, "line_5": l5, "line_6": 40.0} for m in V.MARKETS for h in V.HORIZONS]
    rows += [{"market": "twse", "stock_id": f"{1000 + i}", "horizon": h, "line_6": l6} for i in range(N_STOCKS) for h in V.HORIZONS]
    return {"params_sha": sha, "rows": rows}


def snapshot(T: str, base: str, *, at: str, est: float, prev: float, l5: float, l6: float, night: str = "ok", sha: str = SHA) -> dict:
    return {"status": "ok", "target_date": T, "base_date": base, "generated_at": at, "params_sha": sha,
            "changed_market_lines": [5, 6] if night == "ok" else [6],
            "night": {"status": night, "oi_est": est if night == "ok" else None, "oi_official_T": prev},
            "market": {f"{m}|{h}": {"l": [50, 50, 50, 50, l5, 40.0]} for m in V.MARKETS for h in V.HORIZONS},
            "stock_cols": ["l6", "bs"], "stocks": {f"{1000 + i}": {h: [l6, 0] for h in V.HORIZONS} for i in range(N_STOCKS)}}


def weekdays(a: str, b: str) -> list[str]:
    x, y = dt.date.fromisoformat(a), dt.date.fromisoformat(b)
    return [d.isoformat() for i in range((y - x).days + 1) if (d := x + dt.timedelta(i)).weekday() < 5]


def make_repo(root: Path, days: list[str], good=lambda i: True) -> None:
    """正式值每天 +10（口數 +100）；good 的日子試算走對一半，否則走反方向一半。"""
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q")
    for i, d in enumerate(days):
        v = 10.0 + (i % 2) * 10
        put(root, f"data/scores/{d}.json", scores(v, v))
        put(root, f"runs/collect/{d}-daily.json.gz", {"foreign_net_oi": -1000.0 + (i % 2) * 100})
        if i == 0:
            continue
        p, step = 10.0 + ((i - 1) % 2) * 10, (1 if i % 2 else -1) * (1 if good(i) else -1)
        for hhmm in ("08:17", "08:47"):
            put(root, f"runs/trial/{d}-{hhmm.replace(':', '')}.json.gz",
                snapshot(d, days[i - 1], at=f"{d}T{hhmm}:00+08:00", est=-1000.0 + ((i - 1) % 2) * 100 + step * 50,
                         prev=-1000.0 + ((i - 1) % 2) * 100, l5=p + step * 5, l6=p + step * 5))
    git(root, "add", "-A")
    git(root, "commit", "-qm", "x")


DAYS = weekdays("2026-12-04", V.END)                     # 首日只當基底


# ---------------------------------------------------------------- 登錄書核對

def test_constants_match_registration():
    t = (ROOT / "docs/P4-PREVIEW.md").read_text(encoding="utf-8")
    sec = t[t.index("## 39. "):].split("\n## ")[0]
    for s in (f"`{V.RULE}`", f"{V.START}～{V.END}", "08:00–09:59", f"n ≥ {V.MIN_DAYS}", f"少於 {V.MIN_STOCKS} 檔", "機率不超過 5%",
              "n＝42 或 41 都是 27，n＝35 是 23，n＝30 是 20", "台北 01-26 仍缺"):
        assert s in sec, s
    assert (V.ALPHA, V.WINDOW_HOURS, V.FALLBACK, V.PRIMARY_HORIZON) == (0.05, (8, 10), "2027-01-26", "short")
    assert [V.need(n) for n in (42, 41, 35, 30)] == [27, 27, 23, 20]


@pytest.mark.parametrize("n", [1, 4, 5, 30, 33, 42])
def test_need_is_smallest_k(n):
    k, p = V.need(n), lambda k: sum(comb(n, i) for i in range(k, n + 1)) / 2 ** n
    assert p(k) <= 0.05 < p(k - 1)


def test_closer_and_rounding():
    assert (V.closer(5, 0, 10), V.closer(0, 5, 10), V.closer(5, 15, 10)) == (1, -1, 0)
    assert V.closer(0.3, 0.1, 0.2) == 0                   # 浮點尾差不算輸贏
    assert V.r1(None) is None and V.r1(float("nan")) is None and V.r1(True) is None and V.r1(1.26) == 1.3


# ---------------------------------------------------------------- 取哪一份

def test_pick_last_in_window():
    def s(at, **kw):
        return {**snapshot("2026-12-08", "2026-12-07", at=at, est=1, prev=1, l5=1, l6=1), **kw}
    docs = {"runs/trial/2026-12-08-0817.json.gz": s("2026-12-08T08:17:00+08:00"),
            "runs/trial/2026-12-08-0847.json.gz": s("2026-12-08T00:47:00+00:00"),            # UTC 寫法＝08:47
            "runs/trial/2026-12-08-1005.json.gz": s("2026-12-08T10:05:00+08:00"),            # 時窗外
            "runs/trial/2026-12-08-2046.json.gz": s("2026-12-07T20:46:00+08:00"),            # 前一晚手動
            "runs/trial/2026-12-09-0847.json.gz": s("2026-12-09T08:47:00+08:00")}
    assert V.pick_snapshot(list(docs), docs.__getitem__, "2026-12-08")[0].endswith("-0847.json.gz")
    del docs["runs/trial/2026-12-08-0847.json.gz"]
    assert V.pick_snapshot(list(docs), docs.__getitem__, "2026-12-08")[0].endswith("-0817.json.gz")
    del docs["runs/trial/2026-12-08-0817.json.gz"]
    assert V.pick_snapshot(list(docs), docs.__getitem__, "2026-12-08") is None


def test_weekend_two_mornings_takes_latest_day():
    docs = {f"runs/trial/2026-12-14-{hm}.json.gz": snapshot("2026-12-14", "2026-12-11", at=at, est=1, prev=1, l5=1, l6=1)
            for hm, at in (("0847", "2026-12-11T08:47:00+08:00"), ("0817", "2026-12-12T08:17:00+08:00"))}
    assert V.pick_snapshot(list(docs), docs.__getitem__, "2026-12-14")[0].endswith("-0817.json.gz")


def test_eligible_reasons():
    ds = ["2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"]
    docs = {f"data/scores/{d}.json": scores(1, 1, "zzz" if d == "2026-12-11" else SHA) for d in ds}
    mk = lambda T, b, **kw: snapshot(T, b, at=f"{T}T08:47:00+08:00", est=1, prev=1, l5=1, l6=1, **kw)
    docs["runs/trial/2026-12-08-0847.json.gz"] = mk("2026-12-08", "2026-12-07", night="network_error")
    docs["runs/trial/2026-12-09-0847.json.gz"] = mk("2026-12-09", "2026-12-07")
    docs["runs/trial/2026-12-11-0847.json.gz"] = mk("2026-12-11", "2026-12-10")
    days, sk = V.eligible(sorted(docs), docs.__getitem__)
    assert [(d["date"], d["a_skip"]) for d in days] == [("2026-12-08", "夜盤未取得")]
    assert {x["date"]: x["why"] for x in sk} == {"2026-12-07": "沒有時窗內的試算快照", "2026-12-09": "快照的基底不是前一個交易日",
                                               "2026-12-10": "沒有時窗內的試算快照", "2026-12-11": "參數指紋不同"}


def test_missing_formal_score_is_listed():
    docs = {f"data/scores/{d}.json": scores(1, 1) for d in ("2026-12-07", "2026-12-09")}
    for d in ("2026-12-08", "2026-12-10"):               # 12-10 還沒到晚上（晚於最新正式卦）→ 不列
        docs[f"runs/trial/{d}-0847.json.gz"] = snapshot(d, "2026-12-07", at=f"{d}T08:47:00+08:00", est=1, prev=1, l5=1, l6=1)
    why = lambda today: {x["date"] for x in V.eligible(sorted(docs), docs.__getitem__, today)[1] if x["why"] == "正式分數缺檔"}
    assert why("2026-12-10") == {"2026-12-08"} and why(V.FALLBACK) == {"2026-12-08", "2026-12-10", V.END}


# ---------------------------------------------------------------- 每日算法

def test_day_a_uses_contracts_not_scores():
    snap = snapshot("b", "a", at="", est=-900, prev=-1000, l5=99, l6=0)
    r = V.day_a(snap, V.score_index(scores(10, 0)), V.score_index(scores(10, 0)), -800.0)
    assert (r["win"], r["err_new"], r["err_old"], r["l5_err_new"], r["l5_err_old"]) == (1, 100, 200, 89, 0)
    assert "skip" in V.day_a(snap, {}, {}, None)


def test_day_b_counts_stocks_and_skips_small():
    snap = snapshot("b", "a", at="", est=0, prev=0, l5=0, l6=12.0)
    f0, f1 = V.score_index(scores(0, 10)), V.score_index(scores(0, 20))
    r = V.day_b(snap, f0, f1, "short")
    assert (r["n"], r["near"], r["far"], r["win"], r["err_new"], r["err_old"]) == (N_STOCKS, N_STOCKS, 0, 1, 8, 10)
    snap["stocks"] = dict(list(snap["stocks"].items())[:V.MIN_STOCKS - 1])
    assert "skip" in V.day_b(snap, f0, f1, "short")


def rows(w, l, t=0, new=1.0, old=2.0):
    return [{"win": x, "a": new, "b": old} for x in [1] * w + [-1] * l + [0] * t]


@pytest.mark.parametrize("r,want", [
    (rows(27, 15), "pass"), (rows(26, 16), "fail"), (rows(23, 12, 7), "pass"), (rows(22, 13, 7), "fail"),
    (rows(29, 0), "insufficient"), (rows(29, 0, 13), "insufficient"),
    (rows(42, 0, new=2.0, old=2.0), "fail"), (rows(42, 0, new=3.0), "fail")])
def test_judge(r, want):
    assert V.judge(r, (("a", "b"),))["verdict"] == want


def test_judge_needs_every_pair():
    r = [{**x, "c": 5.0, "d": 4.0} for x in rows(42, 0)]
    assert V.judge(r, (("a", "b"),))["verdict"] == "pass" and V.judge(r, (("a", "b"), ("c", "d")))["verdict"] == "fail"
    assert V.judge([{**x, "c": None, "d": None} for x in rows(42, 0)], (("a", "b"), ("c", "d")))["verdict"] == "fail"


# ---------------------------------------------------------------- 整條跑

def test_end_to_end_pass_once_and_first_version(tmp_path, capsys):
    make_repo(tmp_path, DAYS)
    last = DAYS[-1]                                      # 之後重算覆蓋成對試算不利的值 → 不影響判定
    put(tmp_path, f"data/scores/{last}.json", scores(-90, -90))
    put(tmp_path, f"runs/collect/{last}-daily.json.gz", {"foreign_net_oi": 9e9})
    git(tmp_path, "commit", "-qam", "rewrite")
    assert V.main(["--root", str(tmp_path)], now=AFTER) == 0
    res = json.loads((tmp_path / V.OUT_DIR / "result.json").read_text())
    n = len(DAYS) - 1
    for k in ("line5", "stock_line6"):
        assert (res[k]["verdict"], res[k]["wins"], res[k]["losses"]) == ("pass", n, 0)
    assert res["line5"]["daily"][-1]["oi_truth"] < 0 and res["market_line6_mismatch"] == []
    assert "過關" in (tmp_path / V.OUT_DIR / "report.txt").read_text()
    before = (tmp_path / V.OUT_DIR / "result.json").read_bytes()
    capsys.readouterr()
    assert V.main(["--root", str(tmp_path)], now=AFTER + dt.timedelta(days=1)) == 0
    assert "已判過" in capsys.readouterr().out and (tmp_path / V.OUT_DIR / "result.json").read_bytes() == before


def test_end_to_end_fail(tmp_path):
    make_repo(tmp_path, DAYS, good=lambda i: i % 2 == 0)
    assert V.main(["--root", str(tmp_path)], now=AFTER) == 0
    res = json.loads((tmp_path / V.OUT_DIR / "result.json").read_text())
    assert res["line5"]["verdict"] == res["stock_line6"]["verdict"] == "fail"


@pytest.mark.parametrize("args,days,now", [([], DAYS[:-1], AFTER), (["--check"], DAYS, AFTER), (["--check"], DAYS[:-1], AFTER)])
def test_blind_before_end(tmp_path, monkeypatch, capsys, args, days, now):
    make_repo(tmp_path, days)
    monkeypatch.setattr(V, "evaluate", lambda *a: pytest.fail("期末前不得計算輸贏"))
    monkeypatch.setattr(V, "closer", lambda *a: pytest.fail("期末前不得計算輸贏"))
    assert V.main(["--root", str(tmp_path), *args], now=now) == 0
    assert not (tmp_path / V.OUT_DIR).exists() and f"可用 {len(days) - 1} 日" in capsys.readouterr().out


def test_fallback_day_judges_without_end(tmp_path):
    make_repo(tmp_path, DAYS[:-1])
    assert V.main(["--root", str(tmp_path)], now=dt.datetime(2027, 1, 26, 10, 30, tzinfo=V.TPE)) == 0
    assert (tmp_path / V.OUT_DIR / "result.json").exists()


def test_bad_files_skip_only_that_day(tmp_path):
    days = DAYS
    make_repo(tmp_path, days)
    git(tmp_path, "checkout", "-q", "--orphan", "again")      # 重寫成單一 commit，壞檔就是「第一版」
    snap = lambda d, hm: tmp_path / f"runs/trial/{d}-{hm}.json.gz"
    snap(days[5], "0847").write_bytes(b"not gzip")             # 退回 0817 那份 → 仍計
    j = json.loads(gzip.decompress(snap(days[7], "0847").read_bytes())); del j["stock_cols"]
    snap(days[7], "0847").write_bytes(gzip.compress(json.dumps(j).encode()))
    oi = lambda d: tmp_path / f"runs/collect/{d}-daily.json.gz"
    oi(days[9]).write_bytes(oi(days[9]).read_bytes()[:-12])          # 截斷 → EOFError
    x = bytearray(oi(days[14]).read_bytes()); x[10] = 0xFF; oi(days[14]).write_bytes(bytes(x))     # 壓縮流損毀 → zlib.error
    (tmp_path / f"data/scores/{days[11]}.json").write_text("{")      # 當天與次日（基底）都不計
    git(tmp_path, "add", "-A"); git(tmp_path, "commit", "-qm", "x")
    assert V.main(["--root", str(tmp_path)], now=AFTER) == 0
    res = json.loads((tmp_path / V.OUT_DIR / "result.json").read_text())
    bad = [days[7], days[9], days[11], days[12], days[14]]
    assert [x["date"] for x in res["skipped"] if x["why"] == V.BAD_WHY] == bad
    n = len(days) - 1 - len(bad)
    assert res["days_eligible"] == n == res["line5"]["days"] == res["stock_line6"]["days"]


def test_shallow_clone_aborts(tmp_path):
    make_repo(tmp_path / "a", DAYS[:3])
    git(tmp_path / "a", "commit", "-q", "--allow-empty", "-m", "y")
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{tmp_path / 'a'}", str(tmp_path / "b")], check=True)
    assert V.main(["--root", str(tmp_path / "b")], now=AFTER) == 2 and not (tmp_path / "b" / V.OUT_DIR).exists()


def test_workflow():
    wf = yaml.safe_load((ROOT / ".github/workflows/trial-verify.yml").read_text(encoding="utf-8"))
    on = wf.get("on", wf.get(True))
    assert on["schedule"] == [{"cron": "30 2 23-26 1 *"}] and "workflow_dispatch" in on
    assert wf["concurrency"] == {"group": "iching-commit", "cancel-in-progress": False}
    st = wf["jobs"]["verify"]["steps"]
    assert st[0]["with"] == {"ref": "main", "fetch-depth": 0} and st[1]["with"]["python-version"] == "3.12"
    assert st[2]["run"] == "python scripts/trial_verify.py --root ."
    assert "git add runs/trial_verify\n" in st[3]["run"] and st[-1]["uses"] == "./.github/actions/notify-failure"
