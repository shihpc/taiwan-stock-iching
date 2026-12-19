"""每日班重試閘門（docs/P4-PREVIEW.md §36）：`scripts/daily_gate.py` 的純函式、`build_status.py --aborted` 的 `halt.gate`、
daily.yml 各步驟 `if` 的推演，以及以本機 bare repo 實跑 workflow shell 區塊的離線端到端模擬（每日班本體以 stub 取代）。免 token、免網路。"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import build_status as BS  # noqa: E402
import daily_gate as G  # noqa: E402

WF = ROOT / ".github" / "workflows" / "daily.yml"
FP = "a" * 64
DFP = "d" * 64
TPE = dt.timezone(dt.timedelta(hours=8))


def T(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s).replace(tzinfo=TPE)


def halted(error_class="DailyCoreError", gate="default", **halt_kw) -> dict:
    if gate == "default":
        gate = {"shift_day": "2026-12-08", "code_fp": FP, "data_fp": DFP, "last_date": "2026-11-25"}
    h = {"since": "2026-12-08T22:31:05+08:00", "runs": 1, "error_class": error_class, "gate": gate,
         "last_ok_generated_at": "2026-12-07T23:40:00+08:00", "prev_status": "ok"}
    h.update(halt_kw)
    return {"schema": 1, "status": "halted", "date": "2026-11-25", "generated_at": "2026-12-08T22:31:05+08:00", "halt": h}


def dec(status, now="2026-12-08T23:30:00", fp=FP, ld="2026-11-25", dfp=DFP, **kw):
    return G.decide(status, now=T(now), code_fp=fp, data_fp=dfp, last_date=ld, **kw)


def gate_of(shift_day, **kw):
    return {"shift_day": shift_day, "code_fp": FP, "data_fp": DFP, "last_date": "2026-11-25", **kw}


# ---------------------------------------------------------------------------
# 班次日
@pytest.mark.parametrize("now,want", [
    ("2026-12-08T22:30:00", "2026-12-08"), ("2026-12-08T23:30:00", "2026-12-08"), ("2026-12-09T00:05:00", "2026-12-08"),
    ("2026-12-09T07:10:00", "2026-12-08"), ("2026-12-09T08:15:00", "2026-12-08"), ("2026-12-09T08:45:00", "2026-12-08"),
    ("2026-12-09T11:59:59", "2026-12-08"), ("2026-12-09T12:00:00", "2026-12-09"), ("2026-12-09T22:30:00", "2026-12-09"),
    # 週五晚 → 週六早同一班次日；週一晚是新的一天
    ("2026-12-11T22:30:00", "2026-12-11"), ("2026-12-12T07:10:00", "2026-12-11"), ("2026-12-12T08:45:00", "2026-12-11"),
    ("2026-12-14T22:30:00", "2026-12-14"),
])
def test_shift_day(now, want):
    assert G.shift_day(T(now)) == want


def test_shift_day_uses_taipei_clock_regardless_of_input_tz():
    assert G.shift_day(dt.datetime(2026, 12, 8, 14, 30, tzinfo=dt.timezone.utc)) == "2026-12-08"       # 台北 22:30
    assert G.shift_day(dt.datetime(2026, 12, 8, 23, 10, tzinfo=dt.timezone.utc)) == "2026-12-08"       # 台北隔日 07:10
    assert G.shift_day(dt.datetime(2026, 12, 9, 4, 0, tzinfo=dt.timezone.utc)) == "2026-12-09"         # 台北 12:00


# ---------------------------------------------------------------------------
# 閘門判斷（純函式）
def test_all_conditions_met_skips_for_all_same_day_runs():
    for now in ("2026-12-08T23:30:00", "2026-12-09T07:10:00", "2026-12-09T08:15:00", "2026-12-09T08:45:00"):
        skip, why, failopen = dec(halted(), now=now)
        assert skip and not failopen, (now, why)
        assert "DailyCoreError" in why and "2026-12-08 22:31" in why and "force" in why and "2026-11-25" in why


def test_next_shift_day_first_run_runs():
    skip, why, failopen = dec(halted(), now="2026-12-09T22:30:00")
    assert not skip and not failopen and "班次日已換" in why
    # 週五晚首班失敗 → 週六早三班略過 → 週一晚實跑
    fri = halted(gate=gate_of("2026-12-11"))
    assert all(dec(fri, now=n)[0] for n in ("2026-12-11T23:30:00", "2026-12-12T07:10:00", "2026-12-12T08:45:00"))
    assert not dec(fri, now="2026-12-14T22:30:00")[0]


@pytest.mark.parametrize("status,frag,failopen", [
    ({"schema": 1, "status": "ok", "date": "2026-11-25"}, "不是中止", False),                      # 條件 1：不是 halted
    ({"schema": 1, "status": "waiting", "date": "2026-11-25"}, "不是中止", False),
    (halted(error_class="ConnectionError", gate=None), "不在不可重試名單", False),                 # 條件 1：可重試
    (halted(error_class="ConnectionError"), "不在不可重試名單", False),                           # 名單外，即使帶 gate 也不略過
    (halted(error_class="OSError"), "不在不可重試名單", False),
    (halted(error_class="DailyPipelineError"), "不在不可重試名單", False),                        # 其餘自訂例外也照常重試
    (halted(error_class=None), "不在不可重試名單", False),
    (halted(gate=None), "沒有略過資格", False),                                                   # 手動 date 補跑失敗／指紋當時算不出
])
def test_condition_not_met_runs(status, frag, failopen):
    skip, why, fo = dec(status)
    assert not skip and frag in why and fo is failopen, why


def test_fingerprint_or_data_date_changed_runs():
    skip, why, fo = dec(halted(), fp="b" * 64)
    assert not skip and "指紋已變" in why and not fo
    skip, why, fo = dec(halted(), ld="2026-11-26")
    assert not skip and "資料日已前進" in why and not fo
    skip, why, fo = dec(halted(), dfp="e" * 64)
    assert not skip and "資料指紋已變" in why and not fo


def test_force_and_manual_date_always_run():
    assert dec(halted())[0]
    assert dec(halted(), force=True) == (False, "force=true，照常實跑", False)
    skip, why, fo = dec(halted(), run_date="2026-12-08")
    assert not skip and "date" in why and not fo


@pytest.mark.parametrize("status", [
    None, [], "x", 3, {}, {"schema": "1", "status": "halted"}, {"schema": True, "status": "halted"}, {"schema": 2, "status": "halted"},
    {"schema": 1, "status": "halted"}, {"schema": 1, "status": "halted", "halt": None}, {"schema": 1, "status": "halted", "halt": [1]},
    halted(gate=[]), halted(gate="x"), halted(gate={}), halted(gate={"shift_day": "2026-12-08", "code_fp": FP, "data_fp": DFP}),
    halted(gate=gate_of(20261208)), halted(gate=gate_of("2026-12-08", code_fp="abc")),
    halted(gate=gate_of("2026-12-08", code_fp=FP.upper())), halted(gate=gate_of("2026-12-08", last_date=None)),
    halted(gate=gate_of("2026/12/08")), halted(gate=True),
    halted(gate={"shift_day": "2026-12-08", "code_fp": FP, "last_date": "2026-11-25"}),          # 舊格式（沒有 data_fp）＝不合格
    halted(gate=gate_of("2026-12-08", data_fp=None)), halted(gate=gate_of("2026-12-08", data_fp="abc")),
    # 結尾換行不得通過（\Z）
    halted(gate=gate_of("2026-12-08\n")), halted(gate=gate_of("2026-12-08", code_fp=FP + "\n")),
    halted(gate=gate_of("2026-12-08", data_fp=DFP + "\n")), halted(gate=gate_of("2026-12-08", last_date="2026-11-25\n")),
])
def test_fail_open_on_bad_status(status):
    skip, why, fo = dec(status)
    assert not skip and fo, why


@pytest.mark.parametrize("now", ["2026-12-09T10:00:00", "2026-12-09T11:50:00", "2026-12-08T22:29:59"])
def test_outside_schedule_window_always_runs(now):
    """排程時段外起跑的班不略過（即使班次日、指紋、資料日全都相符）。"""
    g = gate_of(G.shift_day(T(now)))
    skip, why, fo = dec(halted(gate=g), now=now)
    assert not skip and "不在排程時段" in why and not fo
    assert dec(halted(gate=gate_of("2026-12-08")), now="2026-12-09T09:59:59")[0]


def test_fail_open_when_fingerprint_or_state_unreadable():
    assert dec(halted(), fp=None) == (False, "程式指紋算不出", True)
    assert dec(halted(), ld=None) == (False, "狀態快照的資料日讀不到", True)
    assert dec(halted(), dfp=None) == (False, "資料指紋算不出", True)


def test_regexes_reject_trailing_newline():
    for rx, ok in ((G.DATE_RE, "2026-12-08"), (G.FP_RE, FP), (G.GEN_RE, "2026-12-08T22:31:05+08:00"), (G.OBJ_RE, "a" * 40),
                   (BS.ERR_CLASS_RE, "DailyCoreError")):
        assert rx.match(ok) and not rx.match(ok + "\n") and not rx.match("x" + ok + "!"), rx.pattern
    assert G.BUNDLE_RE.match("2026-12-08-daily.json.gz") and not G.BUNDLE_RE.match("2026-12-08-daily.json.gz\n")
    assert not G.BUNDLE_RE.match("2026-12-08-am.json") and not G.BUNDLE_RE.match("2026-12-08-verify.json")


def test_error_class_with_trailing_newline_dropped(tmp_path):
    sp = tmp_path / "abort.json"
    sp.write_text(json.dumps({"status": "aborted", "error_class": "DailyCoreError\n"}), encoding="utf-8")
    assert BS.abort_error_class(sp) is None
    sp.write_text(json.dumps({"status": "aborted", "error_class": "DailyCoreError"}), encoding="utf-8")
    assert BS.abort_error_class(sp) == "DailyCoreError"


@pytest.mark.parametrize("started,ok", [
    ("2026-12-08T22:30:00+08:00", True), ("2026-12-08T22:29:59+08:00", False), ("2026-12-08T23:30:00+08:00", True),
    ("2026-12-09T00:00:00+08:00", True), ("2026-12-09T07:10:00+08:00", True), ("2026-12-09T08:45:00+08:00", True),
    ("2026-12-09T09:59:59+08:00", True), ("2026-12-09T10:00:00+08:00", False), ("2026-12-09T11:50:00+08:00", False),
    ("2026-12-09T12:05:00+08:00", False), ("2026-12-09T15:00:00+08:00", False), ("2026-12-09T21:59:00+08:00", False),
    ("2026-12-09T22:00:00+08:00", False), (None, False), ("", False), ("2026-12-08 22:30", False), ("2026-12-08T22:30:00Z", False),
    ("2026-12-08T22:30:00+08:00\n", False), (20261208, False),
])
def test_start_eligible_window(started, ok):
    assert G.start_eligible(started) is ok


def test_skip_message_tolerates_bad_cosmetic_fields():
    s = halted(since="oops", runs="3")
    s["generated_at"] = None
    skip, why, _ = dec(s)
    assert skip and "時刻不明" in why and "oops" not in why


def test_non_retryable_list_is_single_strict_entry():
    assert G.NON_RETRYABLE == frozenset({"DailyCoreError"})
    from iching import daily_core as DC  # noqa: PLC0415
    assert DC.DailyCoreError.__name__ in G.NON_RETRYABLE
    assert G.SHIFT_BACK_HOURS == 12
    assert G.FP_PATHS == ("src", "scripts", "spec", ".github/workflows/daily.yml", "requirements-dev.txt")
    assert all((ROOT / p).exists() for p in G.FP_PATHS)


def test_make_gate_only_for_non_retryable_with_complete_inputs():
    sd, st = "2026-12-08", "2026-12-09T07:10:00+08:00"
    mk = lambda ec="DailyCoreError", sd=sd, st=st, fp=FP, dfp=DFP, ld="2026-11-25": G.make_gate(ec, sd, st, fp, dfp, ld)  # noqa: E731
    assert mk() == {"shift_day": "2026-12-08", "code_fp": FP, "data_fp": DFP, "last_date": "2026-11-25"} and G.valid_gate(mk())
    for ec in ("ConnectionError", "OSError", "ValueError", "FinMindError", "TwseError", "DailyFetchError", None, 3, "dailycoreerror"):
        assert mk(ec=ec) is None, ec
    assert mk(fp=None) is None and mk(ld=None) is None and mk(fp="zz") is None and mk(dfp=None) is None and mk(dfp="zz") is None
    # 班次日與起跑時刻由閘門步驟傳入：缺、不合、彼此不一致、或起跑不在排程時段 → 不給資格
    assert mk(sd=None) is None and mk(st=None) is None and mk(sd="") is None and mk(st="") is None
    assert mk(sd="2026-12-09") is None                                    # 與起跑時刻推得的班次日不一致
    assert mk(sd="2026-12-09", st="2026-12-09T11:50:00+08:00") is None    # 路徑 a：近午起跑
    assert mk(sd="2026-12-09", st="2026-12-09T12:05:00+08:00") is None    # 路徑 b：延遲到午後
    assert mk(sd="2026-12-09", st="2026-12-09T15:00:00+08:00") is None    # 路徑 c：下午手動
    assert mk(sd="2026-12-09", st="2026-12-09T22:30:00+08:00") is not None


# ---------------------------------------------------------------------------
# git：指紋與 HEAD 資料日；CLI
def git(cwd: Path, *a: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    return subprocess.run(["git", "-c", "commit.gpgsign=false", *a], cwd=cwd, check=True, capture_output=True, text=True, env=env).stdout


def make_repo(tmp: Path, last_date="2026-11-25") -> Path:
    r = tmp / "work"
    for d in ("src/iching", "scripts", "spec", ".github/workflows", "data/web", "data/state", "data/scores", "docs", "runs/collect"):
        (r / d).mkdir(parents=True)
    (r / "src/iching/core.py").write_text("X = 1\n", encoding="utf-8")
    (r / "spec/a.json").write_text("{}\n", encoding="utf-8")
    (r / "docs/a.md").write_text("doc\n", encoding="utf-8")
    (r / "index.html").write_text("<html></html>\n", encoding="utf-8")
    (r / "runs/x.txt").write_text("x\n", encoding="utf-8")
    (r / "runs/collect/.gitkeep").write_text("", encoding="utf-8")
    (r / "runs/collect" / f"{last_date}-daily.json.gz").write_bytes(b"bundle-1")
    (r / "runs/collect" / f"{last_date}-am.json").write_text("{}\n", encoding="utf-8")
    (r / "data/events").mkdir()
    (r / "data/events/a.json").write_text("{}\n", encoding="utf-8")
    (r / "data/entrants").mkdir()
    (r / "data/entrants/1234.json.gz").write_bytes(b"e")
    for f in ("pool.json", "factors.json", "fundamentals.json", "calendar_tpe.json", "calendar_us.json"):
        (r / "data" / f).write_text("{}\n", encoding="utf-8")
    (r / "requirements-dev.txt").write_text("numpy\n", encoding="utf-8")
    shutil.copy(WF, r / ".github/workflows/daily.yml")
    for f in ("daily_gate.py", "build_status.py"):
        shutil.copy(ROOT / "scripts" / f, r / "scripts" / f)
    (r / "data/state/cross.json").write_text(json.dumps({"last_date": last_date, "x": [1, 2]}), encoding="utf-8")
    (r / "data/web/latest.json").write_text(json.dumps({"schema": 1, "date": last_date}), encoding="utf-8")
    (r / "data/scores" / f"{last_date}.json").write_text(json.dumps({"diag": {"index_missing": []}}), encoding="utf-8")
    (r / "data/web/status.json").write_text(BS.dumps({"schema": 1, "status": "ok", "date": last_date, "generated_at": "2026-12-07T23:40:00+08:00",
                                                     "run": None, "waiting": None, "scores_date": last_date, "products": None,
                                                     "checks": None, "degraded": [], "note": "正常"}), encoding="utf-8")
    git(r, "init", "-q", "-b", "main")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "init")
    return r


needs_git = pytest.mark.skipif(shutil.which("git") is None or shutil.which("bash") is None, reason="需要 git 與 bash")


@needs_git
def test_fingerprint_scope_and_determinism(tmp_path):
    r = make_repo(tmp_path)
    fp0 = G.code_fingerprint(r)
    assert G.FP_RE.match(fp0) and G.code_fingerprint(r) == fp0 and G.head_last_date(r) == "2026-11-25"
    dfp0 = G.data_fingerprint(r)
    assert G.FP_RE.match(dfp0) and G.data_fingerprint(r) == dfp0 and dfp0 != fp0
    # 兩個指紋都不管的：docs／index.html／runs 其他檔／data/web（中止 commit）／data/events 與 runs/collect 的非原料包（collect-events）
    for f, txt in (("docs/a.md", "doc2\n"), ("index.html", "<html>2</html>\n"), ("runs/x.txt", "y\n"), ("data/web/latest.json", "{}\n"),
                   ("data/web/status.json", "{}\n"), ("data/events/a.json", "[1]\n"), ("data/events/new.json", "[]\n"),
                   ("runs/collect/2026-11-25-am.json", "[2]\n"), ("runs/collect/2026-11-26-verify.json", "{}\n"),
                   ("runs/collect/2026-11-26-1830.json", "{}\n"), ("data/limits/x.json", "{}\n"), ("data/pick/x.json", "{}\n"),
                   ("runs/trial/x.json.gz", "t\n")):
        (r / f).parent.mkdir(parents=True, exist_ok=True)
        (r / f).write_text(txt, encoding="utf-8")
        git(r, "add", "-A")
        git(r, "commit", "-q", "-m", "out of scope")
        assert G.code_fingerprint(r) == fp0 and G.data_fingerprint(r) == dfp0, f
    # 資料指紋範圍內：每日班的資料輸入逐一改都會變；程式指紋不變
    seen_d = {dfp0}
    for f in ("data/pool.json", "data/factors.json", "data/fundamentals.json", "data/calendar_tpe.json", "data/calendar_us.json",
              "data/state/cross.json", "data/entrants/9999.json.gz", "data/scores/2026-11-26.json", "runs/collect/2026-11-26-daily.json.gz",
              "runs/collect/2026-11-25-daily.json.gz"):
        with (r / f).open("a", encoding="utf-8") as fh:
            fh.write(" ")
        git(r, "add", "-A")
        git(r, "commit", "-q", "-m", f)
        seen_d.add(G.data_fingerprint(r))
        assert G.code_fingerprint(r) == fp0, f
    assert len(seen_d) == 11 and None not in seen_d
    git(r, "rm", "-rq", "data/entrants")                                  # 選用路徑不存在：記 absent、仍算得出
    git(r, "commit", "-q", "-m", "rm entrants")
    assert G.FP_RE.match(G.data_fingerprint(r)) and G.data_fingerprint(r) not in seen_d
    # 未 commit 的工作區變更不影響（只看 HEAD）；HEAD 資料日同
    (r / "src/iching/core.py").write_text("X = 2\n", encoding="utf-8")
    (r / "data/state/cross.json").write_text(json.dumps({"last_date": "2026-11-26"}), encoding="utf-8")
    assert G.code_fingerprint(r) == fp0 and G.head_last_date(r) == "2026-11-25"
    git(r, "checkout", "-q", "--", "data/state/cross.json")
    # 範圍內：逐一 commit 都改指紋
    seen = {fp0}
    git(r, "commit", "-q", "-am", "src")
    for f in ("scripts/new.py", "spec/a.json", ".github/workflows/daily.yml", "requirements-dev.txt"):
        with (r / f).open("a", encoding="utf-8") as fh:
            fh.write("# x\n")
        git(r, "add", "-A")
        git(r, "commit", "-q", "-m", f)
        seen.add(G.code_fingerprint(r))
    assert len(seen) == 5 and None not in seen
    # 淺層 clone 算得出、且與完整 clone 相同
    sh = tmp_path / "shallow"
    git(tmp_path, "clone", "-q", "--depth", "1", f"file://{r}", str(sh))
    assert git(sh, "rev-parse", "--is-shallow-repository").strip() == "true"
    assert G.code_fingerprint(sh) == G.code_fingerprint(r) and G.head_last_date(sh) == "2026-11-25"
    assert G.data_fingerprint(sh) == G.data_fingerprint(r)
    # 路徑缺一條 / 非 git 目錄 → None
    git(r, "rm", "-q", "requirements-dev.txt")
    git(r, "commit", "-q", "-m", "rm")
    assert G.code_fingerprint(r) is None
    assert G.code_fingerprint(tmp_path / "nowhere") is None and G.head_last_date(tmp_path / "nowhere") is None
    assert G.data_fingerprint(tmp_path / "nowhere") is None


@needs_git
@pytest.mark.parametrize("content", ["not json", "[1]", '{"last_date": 20261125}', '{"last_date": "2026/11/25"}', "{}"])
def test_head_last_date_bad_state(tmp_path, content):
    r = make_repo(tmp_path)
    (r / "data/state/cross.json").write_text(content, encoding="utf-8")
    git(r, "commit", "-q", "-am", "bad")
    assert G.head_last_date(r) is None


def run_cli(r: Path, now: str, *extra: str) -> tuple[str, str]:
    out = r.parent / "gh_output.txt"
    out.unlink(missing_ok=True)
    p = subprocess.run([sys.executable, str(r / "scripts/daily_gate.py"), "--root", str(r), "--now", now, "--github-output", str(out), *extra],
                       capture_output=True, text=True)
    assert p.returncode == 0 and p.stderr == "", p.stderr
    lines = out.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3 and lines[1].startswith("shift_day=") and lines[2].startswith("started_at="), lines
    assert G.DATE_RE.match(lines[1][10:]) and G.GEN_RE.match(lines[2][11:])
    return lines[0] + "\n", p.stdout


def write_abort(r: Path, ec: str) -> Path:
    sp = r.parent / "abort.json"
    sp.write_text(json.dumps({"status": "aborted", "error_class": ec, "last_date": "2026-11-25", "upto": "2026-12-08"}), encoding="utf-8")
    return sp


@needs_git
def test_cli_end_to_end_with_build_status(tmp_path):
    r = make_repo(tmp_path)
    assert run_cli(r, "2026-12-08T22:30:00")[0] == "skip=0\n"                                      # 正常狀態：實跑、非 warning
    assert "::warning::" not in run_cli(r, "2026-12-08T22:30:00")[1]
    sp = write_abort(r, "DailyCoreError")
    assert BS.main(["--root", str(r), "--aborted", "--summary", str(sp), "--now", "2026-12-08T22:31:05+08:00",
                    "--gate-shift-day", "2026-12-08", "--gate-started", "2026-12-08T22:30:10+08:00"]) == 0
    S = json.loads((r / "data/web/status.json").read_text(encoding="utf-8"))
    assert S["halt"]["gate"] == {"shift_day": "2026-12-08", "code_fp": G.code_fingerprint(r), "data_fp": G.data_fingerprint(r),
                                 "last_date": "2026-11-25"}
    assert S["note"] == "每日班未完成（需人工處理，今日已暫停重試；連續 1 班，自 12-08 22:31 起）；資料停在 2026-11-25。"
    assert set(S["halt"]) == {"since", "runs", "error_class", "last_ok_generated_at", "prev_status", "gate"} and S["schema"] == 1
    git(r, "commit", "-q", "-am", "daily: halted")                                                # status.json 在 data/，不改指紋
    o, log = run_cli(r, "2026-12-08T23:30:00")
    assert o == "skip=1\n" and log.startswith("::notice::[gate] 略過本班：同一問題（DailyCoreError）已於 2026-12-08 22:31")
    assert run_cli(r, "2026-12-09T08:45:00")[0] == "skip=1\n"
    assert run_cli(r, "2026-12-09T08:45:00", "--force", "true")[0] == "skip=0\n"
    assert run_cli(r, "2026-12-09T08:45:00", "--force", "false", "--date", "2026-12-08")[0] == "skip=0\n"
    assert run_cli(r, "2026-12-09T08:45:00", "--force", "", "--date", "")[0] == "skip=1\n"         # workflow 帶空字串
    assert run_cli(r, "2026-12-09T22:30:00")[0] == "skip=0\n"                                      # 隔日第一班
    # 合併修正（改 src/）→ 解除
    (r / "src/iching/core.py").write_text("X = 3\n", encoding="utf-8")
    git(r, "commit", "-q", "-am", "fix")
    o, log = run_cli(r, "2026-12-08T23:30:00")
    assert o == "skip=0\n" and "程式指紋已變" in log
    # 壞狀態檔 / 不存在 → fail-open（warning、skip=0、rc 0）
    for bad in ("{", "[]", ""):
        (r / "data/web/status.json").write_text(bad, encoding="utf-8")
        o, log = run_cli(r, "2026-12-08T23:30:00")
        assert o == "skip=0\n" and log.startswith("::warning::[gate]"), bad
    (r / "data/web/status.json").unlink()
    assert run_cli(r, "2026-12-08T23:30:00")[0] == "skip=0\n"


@needs_git
def test_build_status_gate_variants(tmp_path):
    r = make_repo(tmp_path)

    def aborted(ec, now, *extra, started="same"):
        st = now if started == "same" else started
        g = [] if st is None else ["--gate-shift-day", G.shift_day(dt.datetime.fromisoformat(st)), "--gate-started", st]
        assert BS.main(["--root", str(r), "--aborted", "--summary", str(write_abort(r, ec)), "--now", now, *g, *extra]) == 0
        return json.loads((r / "data/web/status.json").read_text(encoding="utf-8"))
    a = aborted("ConnectionError", "2026-12-08T22:31:05+08:00")
    assert a["halt"]["gate"] is None and a["note"] == "每日班未完成（連續 1 班，自 12-08 22:31 起）；資料停在 2026-11-25。"
    b = aborted("DailyCoreError", "2026-12-08T23:31:05+08:00", "--no-gate")                       # 手動帶 date 的補跑
    assert b["halt"]["gate"] is None and b["halt"]["runs"] == 2 and "暫停重試" not in b["note"]
    c = aborted("DailyCoreError", "2026-12-09T07:11:00+08:00")
    assert c["halt"]["gate"]["shift_day"] == "2026-12-08" and c["halt"]["runs"] == 3 and "今日已暫停重試；連續 3 班" in c["note"]
    d = aborted("DailyCoreError", "2026-12-09T22:31:00+08:00")                                     # 隔日首班：班次日更新、起點不動
    assert d["halt"]["gate"]["shift_day"] == "2026-12-09" and d["halt"]["runs"] == 4 and d["halt"]["since"] == a["halt"]["since"]
    e = aborted("OSError", "2026-12-09T23:31:00+08:00")                                            # 之後換成可重試錯誤 → 資格消失
    assert e["halt"]["gate"] is None and e["halt"]["runs"] == 5
    # 閘門步驟沒傳值（output 缺）／傳空字串 → 無資格
    assert aborted("DailyCoreError", "2026-12-10T22:31:00+08:00", started=None)["halt"]["gate"] is None
    assert BS.main(["--root", str(r), "--aborted", "--summary", str(write_abort(r, "DailyCoreError")), "--now", "2026-12-10T23:31:00+08:00",
                    "--gate-shift-day", "", "--gate-started", ""]) == 0
    assert json.loads((r / "data/web/status.json").read_text(encoding="utf-8"))["halt"]["gate"] is None
    # 路徑 a：11:50 起跑、12:05 才寫 halted → 無資格（不會寫成當天的班次日）；路徑 b／c：午後起跑 → 無資格
    for st, now in (("2026-12-11T11:50:00+08:00", "2026-12-11T12:05:00+08:00"), ("2026-12-11T12:05:00+08:00", "2026-12-11T12:10:00+08:00"),
                    ("2026-12-11T15:00:00+08:00", "2026-12-11T15:05:00+08:00")):
        assert aborted("DailyCoreError", now, started=st)["halt"]["gate"] is None, st
    # 09:55 起跑、10:20 才寫：資格照給，但班次日是起跑當下的（前一晚），不是寫檔當下的
    g = aborted("DailyCoreError", "2026-12-12T10:20:00+08:00", started="2026-12-12T09:55:00+08:00")["halt"]["gate"]
    assert g["shift_day"] == "2026-12-11"
    g = aborted("DailyCoreError", "2026-12-13T00:10:00+08:00", started="2026-12-12T23:58:00+08:00")["halt"]["gate"]
    assert g["shift_day"] == "2026-12-12"
    # HEAD 狀態快照讀不到 → 無資格（fail-open）
    (r / "data/state/cross.json").write_text("{}", encoding="utf-8")
    git(r, "commit", "-q", "-am", "bad state")
    assert aborted("DailyCoreError", "2026-12-13T22:31:00+08:00")["halt"]["gate"] is None
    # Worker `ichingStatusFields` 讀的欄位形狀不變
    assert type(e["schema"]) is int and BS.DATE_RE.match(e["date"]) and BS.GEN_RE.match(e["generated_at"]) and isinstance(e["degraded"], list)


def test_build_status_gate_survives_git_failure(tmp_path, monkeypatch):
    """指紋計算拋例外也不得讓中止狀態寫不出去。"""
    r = tmp_path / "repo"
    (r / "data" / "web").mkdir(parents=True)

    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(G, "code_fingerprint", boom)
    sp = tmp_path / "abort.json"
    sp.write_text(json.dumps({"status": "aborted", "error_class": "DailyCoreError"}), encoding="utf-8")
    assert BS.main(["--root", str(r), "--aborted", "--summary", str(sp), "--now", "2026-12-08T22:31:05+08:00",
                    "--gate-shift-day", "2026-12-08", "--gate-started", "2026-12-08T22:30:10+08:00"]) == 0
    assert json.loads((r / "data/web/status.json").read_text(encoding="utf-8"))["halt"]["gate"] is None


def test_main_catch_all_fails_open(tmp_path, monkeypatch, capsys):
    """閘門自身拋未預期例外：warning（只印類別）、skip=0、rc 0。"""
    out = tmp_path / "o.txt"

    def boom(*a, **k):
        raise RuntimeError("secret detail https://example.invalid")
    monkeypatch.setattr(G, "evaluate", boom)
    assert G.main(["--root", str(tmp_path), "--now", "2026-12-08T23:30:00+08:00", "--github-output", str(out)]) == 0
    lines = out.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "skip=0" and lines[1:] == ["shift_day=2026-12-08", "started_at=2026-12-08T23:30:00+08:00"]
    o = capsys.readouterr()
    assert o.out.startswith("::warning::[gate] 閘門自身出錯（RuntimeError）") and "secret" not in o.out + o.err and "example" not in o.out + o.err
    # 連時鐘都壞：一樣 skip=0、rc 0（不輸出班次日 → 中止步驟不給資格）
    monkeypatch.setattr(G, "parse_now", boom)
    out.write_text("", encoding="utf-8")
    assert G.main(["--root", str(tmp_path), "--github-output", str(out)]) == 0 and out.read_text(encoding="utf-8") == "skip=0\n"
    # 對照：evaluate 正常回傳略過時才會是 skip=1（確認上面不是恆為 0）
    monkeypatch.undo()
    monkeypatch.setattr(G, "evaluate", lambda *a, **k: (True, "x", False))
    out.write_text("", encoding="utf-8")
    assert G.main(["--root", str(tmp_path), "--github-output", str(out)]) == 0 and out.read_text(encoding="utf-8").startswith("skip=1\n")


# ---------------------------------------------------------------------------
# GitHub Actions 表達式求值（本 workflow 用到的子集）與步驟推演
def gh_eq(a, b) -> bool:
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


TOK = re.compile(r"\s*(\|\||&&|==|!=|!|\(\)|\(|\)|'[^']*'|[A-Za-z_][\w.\-]*)")


def gh_eval(expr: str, ctx: dict) -> bool:
    """`ctx`：steps{id:{outcome,outputs}}、inputs{}、failed(bool)、cancelled(bool)。無狀態函式時隱含 success() &&。"""
    e = expr.strip()
    if e.startswith("${{"):
        e = e[3:-2].strip()
    toks, pos = [], 0
    while pos < len(e):
        m = TOK.match(e, pos)
        assert m, (e, pos)
        toks.append(m.group(1))
        pos = m.end()
    i = 0
    used_fn = False

    def peek():
        return toks[i] if i < len(toks) else None

    def take():
        nonlocal i
        i += 1
        return toks[i - 1]

    def atom():
        nonlocal used_fn
        t = take()
        if t == "(":
            v = p_or()
            assert take() == ")"
            return v
        if t.startswith("'"):
            return t[1:-1]
        if peek() == "()":
            take()
            used_fn = True
            return {"success": not ctx["failed"] and not ctx["cancelled"], "failure": ctx["failed"] and not ctx["cancelled"],
                    "cancelled": ctx["cancelled"], "always": True}[t]
        parts = t.split(".")
        if parts[0] == "inputs":
            return ctx["inputs"].get(parts[1], "")
        assert parts[0] == "steps", t
        st = ctx["steps"].get(parts[1]) or {}
        return st.get("outcome") if parts[2] == "outcome" else (st.get("outputs") or {}).get(parts[3])

    def unary():
        if peek() == "!":
            take()
            return not truthy(unary())
        return atom()

    def cmp_():
        a = unary()
        if peek() in ("==", "!="):
            op = take()
            b = unary()
            return gh_eq(a, b) if op == "==" else not gh_eq(a, b)
        return a

    def p_and():
        v = cmp_()
        while peek() == "&&":
            take()
            r = cmp_()
            v = truthy(v) and truthy(r)
        return v

    def p_or():
        v = p_and()
        while peek() == "||":
            take()
            r = p_and()
            v = truthy(v) or truthy(r)
        return v

    def truthy(x):
        return bool(x) and x != ""
    val = truthy(p_or())
    assert i == len(toks), (e, toks[i:])
    if not used_fn:
        val = val and not ctx["failed"] and not ctx["cancelled"]
    return val


def wf_steps() -> list[dict]:
    return yaml.safe_load(WF.read_text(encoding="utf-8"))["jobs"]["daily"]["steps"]


def label(s: dict) -> str:
    return s.get("id") or {"actions/checkout@v4": "checkout", "actions/setup-python@v5": "setup-python",
                           "./.github/actions/notify-failure": "notify"}.get(s.get("uses"), None) or \
        ("pip" if "pip install" in (s.get("run") or "") else "red:" + re.search(r"steps\.(\w+)\.outputs", s["if"]).group(1))


def simulate(*, skip="0", fail=(), cancel_at=None, ok0=(), inputs=None, steps=None) -> tuple[dict, str]:
    """靜態推演：`skip`＝閘門輸出（None＝沒寫 output）；`fail`＝會失敗的步驟；`cancel_at`＝執行到該步驟時 run 被取消；
    `ok0`＝以 ok=0 正常收尾的 build 步驟。回傳 ({步驟: ran/skipped/failure/cancelled}, job 結論)。"""
    ctx = {"steps": {}, "inputs": {"date": "", **(inputs or {})}, "failed": False, "cancelled": False}
    res = {}
    for s in (steps if steps is not None else wf_steps()):
        lb = label(s)
        if not gh_eval(s.get("if") or "success()", ctx):
            res[lb] = "skipped"
            if s.get("id"):
                ctx["steps"][s["id"]] = {"outcome": "skipped", "outputs": {}}
            continue
        if lb == cancel_at:
            ctx["cancelled"] = True
            res[lb], outcome, outputs = "cancelled", "cancelled", {}
        elif lb in fail or lb.startswith("red:"):
            ctx["failed"] = True
            res[lb], outcome, outputs = "failure", "failure", {}
        else:
            res[lb], outcome = "ran", "success"
            outputs = {"skip": skip} if lb == "gate" and skip is not None else {"ok": "0" if lb in ok0 else "1"} if lb != "gate" else {}
        if s.get("id"):
            ctx["steps"][s["id"]] = {"outcome": outcome, "outputs": outputs}
    return res, "cancelled" if ctx["cancelled"] else "failure" if ctx["failed"] else "success"


BUILD = ["ind", "web", "ev", "kline", "limits", "pick", "trial", "status"]
PRODUCE = ["daily", *BUILD, "commit"]
REDS = ["red:web", "red:status", "red:ev", "red:limits", "red:pick", "red:trial", "red:kline", "red:ind"]


def test_expression_evaluator_semantics():
    ctx = {"steps": {"a": {"outcome": "skipped", "outputs": {}}}, "inputs": {"date": ""}, "failed": False, "cancelled": False}
    assert gh_eval("steps.a.outputs.ok == '0'", ctx)                        # null == '0' 成立（§7.8.10 B 段陷阱）
    assert gh_eval("steps.a.outputs.skip != '1'", ctx)                      # null != '1' 成立 → output 缺時照常實跑
    assert not gh_eval("steps.a.outcome == 'success' && steps.a.outputs.ok == '0'", ctx)
    assert not gh_eval("steps.zz.outcome == 'failure'", ctx)
    ctx["failed"] = True
    assert not gh_eval("steps.a.outputs.skip != '1'", ctx)                  # 無狀態函式 → 隱含 success()
    assert gh_eval("failure() || cancelled()", ctx) and gh_eval("${{ !cancelled() && steps.a.outputs.skip != '1' }}", ctx)


def test_workflow_gate_step_and_ifs_literal():
    text = WF.read_text(encoding="utf-8")
    d = yaml.safe_load(text)
    on = d.get("on") or d.get(True)
    assert on["workflow_dispatch"]["inputs"]["force"]["type"] == "boolean" and on["workflow_dispatch"]["inputs"]["force"]["default"] is False
    steps = d["jobs"]["daily"]["steps"]
    labels = [label(s) for s in steps]
    assert labels == ["checkout", "setup-python", "pip", "gate", *PRODUCE, "halt", *REDS, "notify"]
    by = {label(s): s for s in steps}
    gate = by["gate"]
    assert "if" not in gate and "continue-on-error" not in gate and gate["env"] == {"FORCE": "${{ inputs.force }}", "RUN_DATE": "${{ inputs.date }}"}
    assert 'python scripts/daily_gate.py --root . --force "$FORCE" --date "$RUN_DATE" --github-output "$GITHUB_OUTPUT" || {' in gate["run"]
    assert 'echo "skip=0" >> "$GITHUB_OUTPUT"' in gate["run"] and "exit 1" not in gate["run"] and "skip=1" not in gate["run"]
    assert "FINMIND_TOKEN" not in str(gate) and "secrets." not in str(gate) and "git " not in gate["run"]
    ns = "${{ steps.gate.outputs.skip != '1' }}"
    for lb in PRODUCE:
        want = "${{ success() && inputs.date == '' && steps.gate.outputs.skip != '1' }}" if lb == "trial" else ns
        assert by[lb]["if"] == want, lb
    assert by["halt"]["if"] == "${{ failure() && steps.daily.outcome == 'failure' }}"
    assert by["red:web"]["if"] == "steps.web.outcome == 'success' && steps.web.outputs.ok == '0'"
    assert by["notify"]["if"] == "failure() || cancelled()"
    # 全檔不得出現 `skip == '0'` 之類會被 null 鬆散相等騙過的寫法
    assert "outputs.skip ==" not in text and text.count("steps.gate.outputs.skip != '1'") >= len(PRODUCE)


def test_step_walkthrough_table():
    """docs/P4-PREVIEW.md §36.6 的步驟推演表（每個情境：哪些步驟執行、job 結論）。"""
    pre = ["checkout", "setup-python", "pip", "gate"]

    def ran(res):
        return [k for k, v in res.items() if v != "skipped"]
    # A 正常成功（含 no-op／waiting）
    res, concl = simulate()
    assert ran(res) == [*pre, *PRODUCE] and concl == "success"
    # A' 閘門沒寫 output（null）→ 與 A 完全相同（fail-open）
    assert simulate(skip=None) == simulate()
    # A'' 手動帶 date：只少 trial
    res, concl = simulate(inputs={"date": "2026-12-08"})
    assert ran(res) == [*pre, *[x for x in PRODUCE if x != "trial"]] and concl == "success"
    # B 每日班失敗（可重試與不可重試首班在步驟層完全相同；差別只在 build_status 寫不寫 halt.gate）
    res, concl = simulate(fail=("daily",))
    assert ran(res) == [*pre, "daily", "halt", "notify"] and res["daily"] == "failure" and concl == "failure"
    # C 略過：閘門之後什麼都不跑、綠燈、不通知
    res, concl = simulate(skip="1")
    assert ran(res) == pre and concl == "success"
    assert all(res[x] == "skipped" for x in [*PRODUCE, "halt", *REDS, "notify"])
    res, concl = simulate(skip="1", inputs={"date": "2026-12-08"})           # （閘門對帶 date 不會輸出 1；即使輸出也一致）
    assert ran(res) == pre and concl == "success"
    # D 前置步驟失敗：不寫 halted、通知
    for bad, before in (("checkout", []), ("pip", ["checkout", "setup-python"])):
        res, concl = simulate(fail=(bad,))
        assert ran(res) == [*before, bad, "notify"] and concl == "failure"
    # D' 閘門步驟自己失敗（設計上不會；推演保險）：每日班不跑、不寫 halted、通知
    res, concl = simulate(fail=("gate",))
    assert ran(res) == ["checkout", "setup-python", "pip", "gate", "notify"] and concl == "failure"
    # E 取消（含逾時）：每日班執行中被取消 → 不寫 halted、通知
    res, concl = simulate(cancel_at="daily")
    assert ran(res) == [*pre, "daily", "notify"] and concl == "cancelled"
    res, concl = simulate(cancel_at="gate")
    assert ran(res) == [*pre, "notify"] and concl == "cancelled"
    # F build 步驟以 ok=0 收尾：commit 照做、之後才紅（既有行為不變）
    for b in BUILD:
        res, concl = simulate(ok0=(b,))
        assert ran(res) == [*pre, *PRODUCE, f"red:{b}", "notify"] and concl == "failure", b
    res, concl = simulate(ok0=("web", "ind"))
    assert ran(res) == [*pre, *PRODUCE, "red:web", "red:ind", "notify"] and concl == "failure"
    # G Commit & push 失敗
    res, concl = simulate(fail=("commit",))
    assert ran(res) == [*pre, *PRODUCE, "notify"] and concl == "failure"


def test_non_skip_paths_equal_pre_gate_workflow():
    """可重試／成功路徑行為不變：把閘門步驟拿掉、各 if 還原成改動前的寫法後，所有非略過情境的推演結果逐步相同。"""
    new_steps = wf_steps()
    old_steps = []
    for s in new_steps:
        if s.get("id") == "gate":
            continue
        s = dict(s)
        cond = s.get("if")
        if cond == "${{ steps.gate.outputs.skip != '1' }}":
            del s["if"]
        elif cond == "${{ success() && inputs.date == '' && steps.gate.outputs.skip != '1' }}":
            s["if"] = "${{ success() && inputs.date == '' }}"
        elif cond == "steps.web.outcome == 'success' && steps.web.outputs.ok == '0'":
            s["if"] = "steps.web.outputs.ok == '0'"
        old_steps.append(s)
    assert sum("gate" in str(s.get("if") or "") for s in old_steps) == 0 and len(old_steps) == len(new_steps) - 1
    # 步驟內容（run／env／uses／with）除 halt 步驟的 --no-gate 外一字未動，由 git diff 人工核對；此處比對執行集合
    scenarios = [dict(), dict(inputs={"date": "2026-12-08"}), dict(fail=("daily",)), dict(fail=("checkout",)), dict(fail=("pip",)),
                 dict(cancel_at="daily"), dict(cancel_at="commit"), dict(fail=("commit",)), dict(ok0=("web",)), dict(ok0=("web", "ind", "trial")),
                 *[dict(ok0=(b,)) for b in BUILD], dict(ok0=("status",), fail=("commit",))]
    for sc in scenarios:
        a, b = simulate(steps=new_steps, **sc), simulate(steps=old_steps, **sc)
        a[0].pop("gate")
        assert a == b, sc
    # 對照：舊寫法若只加閘門條件而不補 web 紅燈的 outcome 條件，略過的班會被 `null == '0'` 誤亮紅燈（本批修掉的陷阱）
    naive = [dict(s, **{"if": "steps.web.outputs.ok == '0'"}) if label(s) == "red:web" else s for s in new_steps]
    assert simulate(steps=naive, skip="1")[1] == "failure" and simulate(steps=new_steps, skip="1")[1] == "success"


# ---------------------------------------------------------------------------
# 離線端到端：本機 bare repo＋實跑 daily.yml 的 shell 區塊（每日班本體與各 build 腳本以 stub 取代）
STUB_DAILY = r'''#!/usr/bin/env python3
"""stub：依 $STUB_MODE 檔內容成功或拋指定例外（比照 daily_run.py 的契約：rc 2＋中止摘要只含類別名）。"""
import json, os, sys
mode = open(os.environ["STUB_MODE"], encoding="utf-8").read().strip()
out = sys.argv[sys.argv.index("--summary-out") + 1]
with open(os.environ["STUB_LOG"], "a", encoding="utf-8") as f:
    f.write(mode + "\n")
open("data/pool.json", "w").write("half-written\n")            # 中止班留在工作區的半成品
if mode == "ok":
    json.dump({"status": "noop", "upto": "2026-12-09", "last_date": "2026-11-25", "remaining": [], "done": []}, open(out, "w"))
    sys.exit(0)
print(f"[daily 中止] {mode}", file=sys.stderr)
json.dump({"status": "aborted", "error_class": mode, "last_date": "2026-11-25", "upto": "2026-12-09"}, open(out, "w"))
sys.exit(2)
'''
STUB_NOOP = "import sys\nsys.exit(0)\n"


class Sim:
    """把 daily.yml 的步驟依序執行：`if` 用 gh_eval 求值、`run` 區塊原文交給 `bash -e`（GitHub 的預設 shell 是 `bash -e {0}`；
    `uses:` 步驟與 pip 安裝不執行、只記錄是否會跑）。為了注入時鐘，區塊內 `daily_gate.py --root .`／`build_status.py --root . --aborted`
    兩處各補 `--now`（起跑時刻與中止時刻可分開給）；commit 訊息的 `date` 不影響判斷。"""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.work = make_repo(tmp)
        r = self.work
        (r / "scripts/daily_run.py").write_text(STUB_DAILY, encoding="utf-8")
        for f in ("build_indicators.py", "build_web.py", "build_events_web.py", "build_kline.py", "build_limits.py", "build_pick.py", "build_trial.py"):
            (r / "scripts" / f).write_text(STUB_NOOP, encoding="utf-8")
        (r / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
        git(r, "add", "-A")
        git(r, "commit", "-q", "-m", "stubs")
        self.origin = tmp / "origin.git"
        git(tmp, "clone", "-q", "--bare", str(r), str(self.origin))
        git(r, "remote", "add", "origin", str(self.origin))
        git(r, "fetch", "-q", "origin")
        self.mode, self.log = tmp / "mode.txt", tmp / "stub.log"
        self.log.write_text("", encoding="utf-8")
        self.bindir = tmp / "bin"
        self.bindir.mkdir()
        py = self.bindir / "python"
        py.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
        py.chmod(0o755)

    def head(self) -> str:
        return git(self.origin, "rev-parse", "main").strip()

    def n_commits(self) -> int:
        return int(git(self.origin, "rev-list", "--count", "main").strip())

    def status(self) -> dict:
        return json.loads(git(self.origin, "show", "main:data/web/status.json"))

    def merge(self, path: str, text: str, msg: str):
        """模擬「別人合併了一個 PR」：另一個 clone 改檔後 push 到 origin。"""
        c = self.tmp / f"peer{self.n_commits()}"
        git(self.tmp, "clone", "-q", str(self.origin), str(c))
        (c / path).parent.mkdir(parents=True, exist_ok=True)
        (c / path).write_text(text, encoding="utf-8")
        git(c, "add", "-A")
        git(c, "commit", "-q", "-m", msg)
        git(c, "push", "-q", "origin", "HEAD:main")

    def run(self, now: str, mode: str, inputs: dict | None = None, abort_now: str | None = None) -> dict:
        """一次 workflow run：全新 checkout（比照 actions/checkout）→ 逐步執行。"""
        self.mode.write_text(mode, encoding="utf-8")
        co = self.tmp / f"run{len(list(self.tmp.glob('run*')))}"
        git(self.tmp, "clone", "-q", str(self.origin), str(co))
        rt = co.parent / (co.name + "_tmp")
        rt.mkdir()
        inputs = {"date": "", "max_days": "5", "trial_force": "false", "force": "false", **(inputs or {})}
        ctx = {"steps": {}, "inputs": inputs, "failed": False, "cancelled": False}
        before, calls0 = self.n_commits(), len(self.log.read_text().splitlines())
        ran, logs = [], []
        for s in yaml.safe_load((co / ".github/workflows/daily.yml").read_text(encoding="utf-8"))["jobs"]["daily"]["steps"]:
            lb = label(s)
            if not gh_eval(s.get("if") or "success()", ctx):
                if s.get("id"):
                    ctx["steps"][s["id"]] = {"outcome": "skipped", "outputs": {}}
                continue
            ran.append(lb)
            if "run" not in s or lb == "pip":
                continue
            script = s["run"].replace("scripts/daily_gate.py --root .", 'scripts/daily_gate.py --now "$SIM_NOW" --root .') \
                             .replace("scripts/build_status.py --root . --aborted", 'scripts/build_status.py --now "$SIM_ABORT_NOW" --root . --aborted')
            gout = rt / f"out_{lb.replace(':', '_')}.txt"
            gout.write_text("", encoding="utf-8")
            env = {"PATH": f"{self.bindir}:{os.environ['PATH']}", "HOME": str(self.tmp), "GITHUB_OUTPUT": str(gout), "RUNNER_TEMP": str(rt),
                   "GITHUB_REF_NAME": "main", "SIM_NOW": now, "SIM_ABORT_NOW": abort_now or now, "STUB_MODE": str(self.mode), "STUB_LOG": str(self.log),
                   "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "PYTHONDONTWRITEBYTECODE": "1"}
            for k, v in (s.get("env") or {}).items():
                m = re.fullmatch(r"\$\{\{ inputs\.(\w+) \}\}", v)
                m2 = re.fullmatch(r"\$\{\{ steps\.(\w+)\.(outcome|outputs\.(\w+)) \}\}", v)
                if m:
                    env[k] = inputs[m.group(1)]
                elif m2:
                    st = ctx["steps"].get(m2.group(1)) or {}
                    env[k] = (st.get("outcome") if m2.group(2) == "outcome" else (st.get("outputs") or {}).get(m2.group(3))) or ""
                else:
                    env[k] = "dummy"                                  # secrets：stub 不用
            p = subprocess.run(["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", script], cwd=co, env=env, capture_output=True, text=True)
            logs.append((lb, p.returncode, p.stdout + p.stderr))
            outputs = dict(ln.split("=", 1) for ln in gout.read_text(encoding="utf-8").splitlines() if "=" in ln)
            if p.returncode != 0:
                ctx["failed"] = True
            if s.get("id"):
                ctx["steps"][s["id"]] = {"outcome": "success" if p.returncode == 0 else "failure", "outputs": outputs}
        return {"ran": ran, "conclusion": "failure" if ctx["failed"] else "success", "commits": self.n_commits() - before,
                "real": len(self.log.read_text().splitlines()) - calls0, "notify": "notify" in ran, "logs": logs,
                "skip": (ctx["steps"].get("gate") or {}).get("outputs", {}).get("skip"),
                "dirty": git(co, "status", "--porcelain").strip()}

    @staticmethod
    def log_of(r: dict, lb: str) -> str:
        return next(t for n, _, t in r["logs"] if n == lb)


FIVE = ["2026-12-08T22:30:00+08:00", "2026-12-08T23:30:00+08:00", "2026-12-09T07:10:00+08:00", "2026-12-09T08:15:00+08:00",
        "2026-12-09T08:45:00+08:00"]
NEXT = [t.replace("12-09", "12-10").replace("12-08", "12-09") for t in FIVE]


@needs_git
def test_e2e_non_retryable_runs_once_per_shift_day(tmp_path):
    sim = Sim(tmp_path)
    rs = [sim.run(t, "DailyCoreError") for t in FIVE]
    # 第 1 班：實跑、紅燈、通知、寫 halted（只 commit status.json）
    r0 = rs[0]
    assert (r0["conclusion"], r0["real"], r0["commits"], r0["notify"], r0["skip"]) == ("failure", 1, 1, True, "0")
    assert r0["ran"] == ["checkout", "setup-python", "pip", "gate", "daily", "halt", "notify"]
    assert git(sim.origin, "show", "--name-only", "--format=", "main").split() == ["data/web/status.json"]
    S = sim.status()
    assert S["status"] == "halted" and S["halt"]["runs"] == 1 and S["halt"]["error_class"] == "DailyCoreError"
    assert S["halt"]["gate"]["shift_day"] == "2026-12-08" and S["halt"]["gate"]["last_date"] == "2026-11-25"
    assert G.valid_gate(S["halt"]["gate"]) and "需人工處理，今日已暫停重試；連續 1 班" in S["note"]
    head1 = sim.head()
    # 後 4 班：綠燈、每日班零次、零 commit、不通知、工作區乾淨
    for r in rs[1:]:
        assert (r["conclusion"], r["real"], r["commits"], r["notify"], r["skip"], r["dirty"]) == ("success", 0, 0, False, "1", ""), r["logs"]
        assert r["ran"] == ["checkout", "setup-python", "pip", "gate"]
        assert "略過本班：同一問題（DailyCoreError）已於 2026-12-08 22:30" in Sim.log_of(r, "gate")
    assert sim.head() == head1 and sim.status() == S
    # 隔日：第 1 班再實跑再紅、runs 2、起點不動；其餘 4 班略過
    rs2 = [sim.run(t, "DailyCoreError") for t in NEXT]
    assert [(r["conclusion"], r["real"], r["commits"], r["notify"]) for r in rs2] == [("failure", 1, 1, True)] + [("success", 0, 0, False)] * 4
    S2 = sim.status()
    assert S2["halt"]["runs"] == 2 and S2["halt"]["since"] == S["halt"]["since"] and S2["halt"]["gate"]["shift_day"] == "2026-12-09"
    # 10 班合計：實跑 2、通知 2、commit 2
    assert sum(r["real"] for r in rs + rs2) == 2 and sum(r["notify"] for r in rs + rs2) == 2 and sum(r["commits"] for r in rs + rs2) == 2


@needs_git
def test_e2e_release_by_merge_force_date_and_recovery(tmp_path):
    sim = Sim(tmp_path)
    assert sim.run(FIVE[0], "DailyCoreError")["conclusion"] == "failure"
    assert sim.run(FIVE[1], "DailyCoreError")["real"] == 0
    # 範圍外的合併不解除：docs；collect-events 類 commit（data/events、runs/collect 的留痕檔）
    sim.merge("docs/a.md", "changed\n", "docs")
    sim.merge("data/events/2026-12-08.json", "[]\n", "collect: events")
    sim.merge("runs/collect/2026-12-09-am.json", "{}\n", "collect: am")
    sim.merge("runs/collect/2026-12-08-verify.json", "{}\n", "collect: verify")
    r = sim.run(FIVE[2], "DailyCoreError")
    assert r["real"] == 0 and "合併程式或資料修正、資料日前進、換班次日或手動 force 會解除" in Sim.log_of(r, "gate")
    # force：實跑；還是失敗 → 紅、runs 2、仍具略過資格
    r = sim.run(FIVE[2], "DailyCoreError", {"force": "true"})
    assert (r["conclusion"], r["real"], r["skip"]) == ("failure", 1, "0") and sim.status()["halt"]["runs"] == 2
    assert sim.run(FIVE[3], "DailyCoreError")["real"] == 0
    # 手動帶 date：實跑；失敗時不給略過資格 → 下一個排程班照常實跑
    r = sim.run(FIVE[3], "DailyCoreError", {"date": "2026-12-08"})
    assert (r["conclusion"], r["real"]) == ("failure", 1) and sim.status()["halt"]["gate"] is None and sim.status()["halt"]["runs"] == 3
    r = sim.run(FIVE[4], "DailyCoreError")
    assert (r["conclusion"], r["real"]) == ("failure", 1) and sim.status()["halt"]["gate"] is not None
    # 同一班次日內再來一班（假想）：略過
    assert sim.run("2026-12-09T09:30:00+08:00", "DailyCoreError")["real"] == 0
    # 合併修正（改 src/）→ 下一班實跑；這次成功 → 綠、halt 解除
    sim.merge("src/iching/core.py", "X = 99\n", "fix")
    r = sim.run("2026-12-09T09:40:00+08:00", "ok")
    assert (r["conclusion"], r["real"], r["skip"], r["notify"]) == ("success", 1, "0", False)
    assert "程式指紋已變" in Sim.log_of(r, "gate")
    S = sim.status()
    assert S["status"] != "halted" and "halt" not in S
    assert r["ran"][:5] == ["checkout", "setup-python", "pip", "gate", "daily"] and "commit" in r["ran"] and "halt" not in r["ran"]


@needs_git
def test_e2e_merge_fix_that_still_fails_runs_once_more(tmp_path):
    sim = Sim(tmp_path)
    sim.run(FIVE[0], "DailyCoreError")
    sim.merge("scripts/helper.py", "Y = 1\n", "attempted fix")
    r = sim.run(FIVE[1], "DailyCoreError")                                   # 指紋變了 → 實跑一次 → 仍失敗 → 以新指紋重新取得資格
    assert (r["conclusion"], r["real"]) == ("failure", 1) and sim.status()["halt"]["runs"] == 2
    assert [sim.run(t, "DailyCoreError")["real"] for t in FIVE[2:]] == [0, 0, 0]


@needs_git
def test_e2e_retryable_error_runs_every_time(tmp_path):
    sim = Sim(tmp_path)
    rs = [sim.run(t, "ConnectionError") for t in FIVE[:3]]
    assert [(r["conclusion"], r["real"], r["commits"], r["notify"], r["skip"]) for r in rs] == [("failure", 1, 1, True, "0")] * 3
    S = sim.status()
    assert S["halt"]["runs"] == 3 and S["halt"]["gate"] is None and S["halt"]["error_class"] == "ConnectionError"
    assert "暫停重試" not in S["note"]
    # 不可重試之後換成可重試錯誤：資格消失，之後每班照常實跑
    sim2 = Sim(tmp_path / "b")
    assert sim2.run(FIVE[0], "DailyCoreError")["real"] == 1 and sim2.run(FIVE[1], "DailyCoreError")["real"] == 0
    assert sim2.run(FIVE[1], "ConnectionError", {"force": "true"})["real"] == 1
    assert [sim2.run(t, "ConnectionError")["real"] for t in FIVE[2:]] == [1, 1, 1]
    # 其餘例外（名單外的自訂例外、未知類別）同樣每班實跑
    sim3 = Sim(tmp_path / "c")
    assert [sim3.run(t, ec)["real"] for t, ec in zip(FIVE, ("DailyPipelineError", "DailyFetchError", "ValueError", "OSError", "SomethingNew"))] == [1] * 5


@needs_git
def test_e2e_success_path_untouched_and_gate_fail_open(tmp_path):
    sim = Sim(tmp_path)
    r = sim.run(FIVE[0], "ok")
    assert (r["conclusion"], r["real"], r["skip"], r["notify"]) == ("success", 1, "0", False)
    assert r["ran"] == ["checkout", "setup-python", "pip", "gate", "daily", "ind", "web", "ev", "kline", "limits", "pick", "trial", "status", "commit"]
    assert "::warning::" not in Sim.log_of(r, "gate")
    # 狀態檔壞掉：warning、照常實跑、不失敗
    sim.merge("data/web/status.json", "{not json", "corrupt")
    r = sim.run(FIVE[1], "ok")
    assert (r["conclusion"], r["real"], r["skip"]) == ("success", 1, "0") and "::warning::[gate]" in Sim.log_of(r, "gate")
    # 閘門腳本本身起不來（語法錯）：`||` 分支 → warning＋skip=0 → 照常實跑
    sim.merge("scripts/daily_gate.py", "def broken(:\n", "break gate")
    r = sim.run(FIVE[2], "DailyCoreError")
    assert (r["real"], r["skip"], r["conclusion"]) == (1, "0", "failure") and "daily_gate.py 無法執行" in Sim.log_of(r, "gate")
    assert sim.status()["status"] == "halted"                               # build_status import 失敗時的行為見下


@needs_git
def test_e2e_data_fix_releases_skip(tmp_path):
    """只改資料的修正（例：6467 換 data/pool.json）也解除當日略過；修好了就成功、沒修好就只多實跑那一次。"""
    sim = Sim(tmp_path)
    assert sim.run(FIVE[0], "DailyCoreError")["real"] == 1 and sim.run(FIVE[1], "DailyCoreError")["real"] == 0
    sim.merge("data/pool.json", '{"fixed": 1}\n', "data fix: pool")
    r = sim.run(FIVE[2], "DailyCoreError")                                   # 沒修好：實跑一次、紅、以新資料指紋重新取得資格
    assert (r["conclusion"], r["real"]) == ("failure", 1) and "資料指紋已變" in Sim.log_of(r, "gate") and sim.status()["halt"]["runs"] == 2
    assert sim.run(FIVE[3], "DailyCoreError")["real"] == 0
    for f in ("data/factors.json", "data/state/extra.json", "data/entrants/7710.json.gz", "data/scores/2026-11-25.json",
              "runs/collect/2026-11-25-daily.json.gz", "data/calendar_tpe.json"):
        sim.merge(f, "changed\n", f"data fix: {f}")
        assert sim.run(FIVE[3], "DailyCoreError")["real"] == 1, f             # 每一種資料輸入的修正都解除
        assert sim.run(FIVE[3], "DailyCoreError")["real"] == 0, f
    sim.merge("data/pool.json", '{"fixed": 2}\n', "data fix: pool again")
    r = sim.run(FIVE[4], "ok")
    assert (r["conclusion"], r["real"], r["notify"]) == ("success", 1, False) and "halt" not in sim.status()


@needs_git
@pytest.mark.parametrize("start,abort,inputs,label_", [
    ("2026-12-09T11:50:00+08:00", "2026-12-09T12:05:00+08:00", None, "a：11:50 起跑、12:05 才寫 halted"),
    ("2026-12-09T12:05:00+08:00", None, None, "b：08:45 班延遲到 12:05"),
    ("2026-12-09T15:00:00+08:00", None, None, "c：下午手動不帶 date"),
    ("2026-12-09T15:00:00+08:00", None, {"force": "true"}, "c′：下午手動 force"),
    ("2026-12-09T21:50:00+08:00", "2026-12-09T22:05:00+08:00", None, "22:30 前的手動實跑"),
    ("2026-12-09T10:00:00+08:00", None, None, "10:00 整起跑"),
])
def test_e2e_daytime_real_run_never_makes_tonight_skip(tmp_path, start, abort, inputs, label_):
    """驗收重現的三條路徑（及其變形）：白天／午後的實跑失敗不給資格，當晚 22:30 首班一定實跑；之後仍是一晚一次。"""
    sim = Sim(tmp_path)
    assert sim.run(FIVE[0], "DailyCoreError")["real"] == 1                    # 12-08 晚首班失敗
    assert [sim.run(t, "DailyCoreError")["real"] for t in FIVE[1:]] == [0, 0, 0, 0]
    r = sim.run(start, "DailyCoreError", inputs, abort_now=abort)             # 白天那一次：班次日已換或 force → 實跑
    assert (r["conclusion"], r["real"], r["notify"]) == ("failure", 1, True), label_
    assert sim.status()["halt"]["gate"] is None, label_                       # 不給資格
    rs = [sim.run(t, "DailyCoreError") for t in NEXT]                         # 12-09 晚起五班
    assert [x["real"] for x in rs] == [1, 0, 0, 0, 0], label_
    assert rs[0]["conclusion"] == "failure" and sim.status()["halt"]["gate"]["shift_day"] == "2026-12-09"
    assert sim.status()["halt"]["runs"] == 3


@needs_git
def test_e2e_late_morning_run_keeps_last_nights_shift_day(tmp_path):
    """09:55 起跑、10:20 才中止：資格照給，但班次日＝起跑當下（前一晚）——同一晚其餘班略過，當晚 22:30 照常實跑。"""
    sim = Sim(tmp_path)
    r = sim.run("2026-12-09T09:55:00+08:00", "DailyCoreError", abort_now="2026-12-09T10:20:00+08:00")
    assert r["real"] == 1 and sim.status()["halt"]["gate"]["shift_day"] == "2026-12-08"
    assert sim.run("2026-12-09T09:58:00+08:00", "DailyCoreError")["real"] == 0
    assert sim.run("2026-12-09T22:30:00+08:00", "DailyCoreError")["real"] == 1


@needs_git
def test_e2e_gate_script_broken_gives_no_eligibility(tmp_path):
    """閘門腳本起不來 → 沒有 shift_day／started_at output → 中止狀態照寫但不給資格 → 每班實跑（fail-open）。"""
    sim = Sim(tmp_path)
    sim.merge("scripts/daily_gate.py", "def broken(:\n", "break gate")
    rs = [sim.run(t, "DailyCoreError") for t in FIVE[:3]]
    assert [(r["real"], r["skip"], r["conclusion"]) for r in rs] == [(1, "0", "failure")] * 3
    assert sim.status()["halt"]["gate"] is None and sim.status()["halt"]["runs"] == 3
