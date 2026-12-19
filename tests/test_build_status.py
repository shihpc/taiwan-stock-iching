"""P4-S `scripts/build_status.py`（docs/P4-PREVIEW.md §15）：合成摘要＋合成產物，逐情境斷言 status／degraded／note；決定性與「內容不變不重寫」。"""
from __future__ import annotations

import importlib.util
import json
import os
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("build_status", ROOT / "scripts" / "build_status.py")
BS = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(BS)

D = "2026-10-16"
NOW = "2026-10-16T23:40:00+08:00"
GEN_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+08:00$")
CLEAN_SG = {"n_bundles": 480, "us_span": ["2024-01-02", D], "us_n": 400, "us_gaps": [], "us_extra": 0, "us_empty": False,
            "fx_span": ["2024-01-02", D], "fx_n": 400, "fx_gaps": [], "fx_extra": 3, "fx_empty": False}
COUNTS = {"short_sale": 1300, "short_sale_covered": 1900, "stocks_in_pool": 1942, "pool": 1942}


def ok_summary(**kw):
    s = {"data_version": "fm-x", "last_date": "2026-10-15", "upto": D, "pending": [D], "remaining": [], "status": "ok",
         "done": [{"date": D, "rows": 5826, "counts": COUNTS, "official_errors": [], "warnings": []}],
         "series_gaps": dict(CLEAN_SG), "n_calls": 40}
    s.update(kw)
    return s


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.delenv("WEB_OK", raising=False)
    monkeypatch.delenv("IND_OK", raising=False)
    monkeypatch.delenv("PICK_OK", raising=False)
    r = tmp_path / "repo"
    (r / "data" / "web" / "ind").mkdir(parents=True)
    (r / "data" / "scores").mkdir(parents=True)
    (r / "data" / "web" / "latest.json").write_text(json.dumps({"schema": 1, "date": D, "stocks": {}}), encoding="utf-8")
    (r / "data" / "web" / "ind" / "market.json").write_text(json.dumps({"schema": 1, "date": D}), encoding="utf-8")
    write_pick(r)
    (r / "data" / "scores" / "2026-10-15.json").write_text(json.dumps({"tpe_date": "2026-10-15", "diag": {"index_missing": []}}), encoding="utf-8")
    (r / "data" / "scores" / f"{D}.json").write_text(json.dumps({"tpe_date": D, "diag": {"index_missing": []}}), encoding="utf-8")
    return r


def write_pick(r: Path, date: str = D, mode: str = "rank", **kw) -> None:
    doc = {"schema": 1, "date": date, "mode": mode, "t0": {"status": "absent", "version": None},
           "d2": {"status": "ok", "n_checked": 780}, "lim": {"date": date, "date_ok": True}, "blocks": {}}
    doc.update(kw)
    (r / "data" / "web" / "pick.json").write_text(json.dumps(doc), encoding="utf-8")


def run(root: Path, summary: dict | None, now: str = NOW, raw: str | None = None) -> dict:
    sp = root.parent / "summary.json"
    if summary is not None:
        sp.write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
    elif raw is not None:
        sp.write_text(raw, encoding="utf-8")
    elif sp.exists():
        sp.unlink()
    assert BS.main(["--root", str(root), "--summary", str(sp), "--now", now]) == 0
    out = root / "data" / "web" / "status.json"
    text = out.read_text(encoding="utf-8")
    assert len(text.encode("utf-8")) < 4096 and text.endswith("\n")
    j = json.loads(text)
    assert j["schema"] == 1 and GEN_RE.match(j["generated_at"]) and j["status"] in ("ok", "waiting", "degraded")   # S2
    assert text == BS.dumps(j)
    return j


def test_ok(root):
    j = run(root, ok_summary())
    assert j["status"] == "ok" and j["degraded"] == [] and j["date"] == D and j["scores_date"] == D
    assert j["run"] == {"result": "ok", "upto": D, "last_date": D, "remaining": [], "n_remaining": 0}
    assert j["checks"]["series_gaps"] == {"us": {"gaps": 0, "empty": False}, "fx": {"gaps": 0, "empty": False}, "error": None}
    assert j["checks"]["short_sale"] == {"covered": 1900, "stocks": 1942} and j["waiting"] is None
    assert j["products"] == {"web": True, "ind": True, "pick": True} and j["note"] == f"正常：資料日 {D}。"
    assert j["checks"]["pick"] == {"date": D, "mode": "rank", "t0": "absent", "d2": "ok", "lim_date_ok": True}


def test_waiting_short_sale_partial(root):
    s = {"data_version": "fm-x", "last_date": D, "upto": "2026-10-19", "pending": ["2026-10-19"], "remaining": [], "done": [],
         "status": "waiting", "waiting_date": "2026-10-19", "missing": ["short_sale", "vix"],
         "warnings": ["short_sale:partial(1000/1942)"], "counts": {"short_sale": 1301, "short_sale_covered": 1000, "stocks_in_pool": 1942}}
    j = run(root, s)
    assert j["status"] == "waiting" and j["waiting"] == {"date": "2026-10-19", "missing": ["short_sale", "vix"]}
    assert j["checks"]["short_sale"] == {"covered": 1000, "stocks": 1942} and j["checks"]["series_gaps"] is None
    assert j["degraded"] == [] and j["run"]["last_date"] == D
    assert "等待資料發布" in j["note"] and "2026-10-19" in j["note"] and "借券賣出餘額" in j["note"] and f"維持 {D}" in j["note"]


def test_noop_same_date_reuses_checks(root):
    run(root, ok_summary(series_gaps={**CLEAN_SG, "us_gaps": ["2026-10-01"]}))
    j = run(root, {"data_version": "fm-x", "last_date": D, "upto": "2026-10-17", "pending": [], "done": [], "status": "noop"})
    assert j["run"]["result"] == "noop" and j["checks"]["series_gaps"]["us"]["gaps"] == 1
    assert j["checks"]["short_sale"] == {"covered": 1900, "stocks": 1942}
    assert j["status"] == "degraded" and j["degraded"] == ["series_gap"]


def test_noop_different_date_does_not_reuse(root):
    run(root, ok_summary(series_gaps={**CLEAN_SG, "us_gaps": ["2026-10-01"]}))
    (root / "data" / "web" / "latest.json").write_text(json.dumps({"date": "2026-10-19"}), encoding="utf-8")
    (root / "data" / "scores" / "2026-10-19.json").write_text(json.dumps({"diag": {"index_missing": []}}), encoding="utf-8")
    (root / "data" / "web" / "ind" / "market.json").write_text(json.dumps({"date": "2026-10-19"}), encoding="utf-8")
    write_pick(root, date="2026-10-19")
    j = run(root, {"last_date": "2026-10-19", "upto": "2026-10-20", "done": [], "status": "noop"})
    assert j["checks"]["series_gaps"] is None and j["checks"]["short_sale"] is None
    assert j["status"] == "ok" and j["degraded"] == []


def test_remaining_catching_up(root):
    rem = [f"2026-10-{d:02d}" for d in range(1, 15)]
    j = run(root, ok_summary(remaining=rem))
    assert j["status"] == "degraded" and j["degraded"] == ["catching_up"]
    assert j["run"]["n_remaining"] == 14 and j["run"]["remaining"] == rem[:10]
    assert "尚有 14 個交易日待補" in j["note"]


def test_series_gap_and_empty(root):
    j = run(root, ok_summary(series_gaps={**CLEAN_SG, "fx_gaps": ["2026-10-02", "2026-10-03"]}))
    assert j["degraded"] == ["series_gap"] and j["checks"]["series_gaps"]["fx"] == {"gaps": 2, "empty": False}
    j = run(root, ok_summary(series_gaps={**CLEAN_SG, "us_empty": True}))
    assert j["degraded"] == ["series_gap"] and j["checks"]["series_gaps"]["us"]["empty"] is True
    assert "美股／匯率序列有缺日" in j["note"]


def test_series_gaps_error(root):
    j = run(root, ok_summary(series_gaps={"error": "OSError: boom"}))
    assert j["status"] == "degraded" and j["degraded"] == ["series_check_error"]
    assert j["checks"]["series_gaps"] == {"us": None, "fx": None, "error": "OSError: boom"}
    assert "檢查失敗" in j["note"]


def test_web_ok_0(root, monkeypatch):
    monkeypatch.setenv("WEB_OK", "0")
    j = run(root, ok_summary())
    assert j["products"]["web"] is False and j["status"] == "degraded" and j["degraded"] == ["web_stale"]
    assert "網頁資料未更新" in j["note"]
    # web 失敗被還原成前一版（date 落後分數檔）：同一代碼、note 帶兩個日期
    (root / "data" / "web" / "latest.json").write_text(json.dumps({"date": "2026-10-15"}), encoding="utf-8")
    (root / "data" / "web" / "ind" / "market.json").write_text(json.dumps({"date": "2026-10-15"}), encoding="utf-8")
    write_pick(root, date="2026-10-15")
    j = run(root, ok_summary())
    assert j["date"] == "2026-10-15" and j["degraded"] == ["web_stale"] and "停在 2026-10-15（分數檔已到 2026-10-16）" in j["note"]


def test_ind_ok_0(root, monkeypatch):
    monkeypatch.setenv("IND_OK", "0")
    j = run(root, ok_summary())
    assert j["products"]["ind"] is False and j["degraded"] == ["ind_stale"] and "本爻依據未更新" in j["note"]
    monkeypatch.setenv("IND_OK", "1")
    (root / "data" / "web" / "ind" / "market.json").write_text(json.dumps({"date": "2026-10-15"}), encoding="utf-8")
    assert run(root, ok_summary())["degraded"] == ["ind_stale"]


def test_summary_missing_and_bad(root):
    j = run(root, None)
    assert j["status"] == "degraded" and j["run"] is None and j["degraded"] == ["summary_missing"]
    assert "摘要讀不到" in j["note"]
    for raw in ("{not json", json.dumps({"status": "weird"}), json.dumps([1, 2])):
        j = run(root, None, raw=raw)
        assert j["run"] is None and j["degraded"] == ["summary_missing"]


def test_latest_unreadable(root):
    (root / "data" / "web" / "latest.json").unlink()
    j = run(root, ok_summary())
    assert j["date"] is None and j["status"] == "degraded" and "web_unreadable" in j["degraded"]
    (root / "data" / "web" / "latest.json").write_text("{broken", encoding="utf-8")
    assert run(root, ok_summary())["date"] is None


def test_index_missing(root):
    (root / "data" / "scores" / f"{D}.json").write_text(json.dumps({"diag": {"index_missing": ["tpex"]}}), encoding="utf-8")
    j = run(root, ok_summary())
    assert j["checks"]["index_missing"] == ["tpex"] and j["degraded"] == ["index_missing"] and j["status"] == "degraded"
    assert "大盤指數缺值" in j["note"]


def test_official_errors_kept_but_not_degraded(root):
    errs = [["twse", D, "parse error " + "x" * 300]] * 7
    j = run(root, ok_summary(done=[{"date": D, "counts": COUNTS, "official_errors": errs}]))
    assert len(j["checks"]["official_errors"]) == 5 and all(len(x) <= 120 for e in j["checks"]["official_errors"] for x in e)
    assert j["status"] == "ok"


def test_waiting_beats_degraded(root, monkeypatch):
    monkeypatch.setenv("WEB_OK", "0")
    j = run(root, {"last_date": D, "upto": "2026-10-19", "done": [], "status": "waiting", "waiting_date": "2026-10-19",
                   "missing": ["vix"], "remaining": []})
    assert j["status"] == "waiting" and j["degraded"] == ["web_stale"]


def test_deterministic_and_no_rewrite(root):
    """S4：固定 --now 兩次位元組相同；只改 now 時不重寫（bytes 與 mtime 不變）；內容變才重寫（generated_at 跟著變）。"""
    out = root / "data" / "web" / "status.json"
    run(root, ok_summary())
    b1 = out.read_bytes()
    out.unlink()
    run(root, ok_summary())
    assert out.read_bytes() == b1
    os.utime(out, ns=(1_000_000_000, 1_000_000_000))
    j = run(root, ok_summary(), now="2026-10-17T09:00:00+08:00")
    assert out.read_bytes() == b1 and out.stat().st_mtime_ns == 1_000_000_000 and j["generated_at"] == "2026-10-16T23:40:00+08:00"
    j = run(root, ok_summary(remaining=["2026-10-19"]), now="2026-10-17T09:00:00Z")
    assert j["generated_at"] == "2026-10-17T17:00:00+08:00" and out.read_bytes() != b1    # UTC 輸入一律轉 +08:00
    assert not (root / "data" / "web" / "status.json.tmp").exists()



# ---------------------------------------------------------------------------
# P4-L5（docs/P4-PREVIEW.md §29）：選多空狀態
def test_pick_stale_cases(root, monkeypatch):
    (root / "data" / "web" / "pick.json").unlink()
    j = run(root, ok_summary())
    assert j["status"] == "degraded" and j["degraded"] == ["pick_stale"] and j["checks"]["pick"] is None
    assert "選多空資料未更新" in j["note"]
    write_pick(root, date="2026-10-15")
    assert run(root, ok_summary())["degraded"] == ["pick_stale"]
    write_pick(root)
    monkeypatch.setenv("PICK_OK", "0")
    j = run(root, ok_summary())
    assert j["degraded"] == ["pick_stale"] and j["products"]["pick"] is False
    monkeypatch.setenv("PICK_OK", "1")
    assert run(root, ok_summary())["degraded"] == []
    (root / "data" / "web" / "pick.json").write_text("{bad", encoding="utf-8")
    assert run(root, ok_summary())["degraded"] == ["pick_stale"]
    write_pick(root, schema=True)
    assert run(root, ok_summary())["degraded"] == ["pick_stale"]


def test_pick_ungraded_when_t0_present(root):
    (root / "data" / "pick").mkdir(parents=True)
    (root / "data" / "pick" / "t0.json").write_text("{}", encoding="utf-8")
    j = run(root, ok_summary())
    assert j["degraded"] == ["pick_ungraded"] and "未啟用門檻分級" in j["note"]
    write_pick(root, mode="grade", t0={"status": "ok", "version": "q84.40-cb3f2d905846"})
    j = run(root, ok_summary())
    assert j["status"] == "ok" and j["checks"]["pick"]["t0"] == "q84.40-cb3f2d905846" and j["checks"]["pick"]["mode"] == "grade"


def test_noop_reuses_checks_but_refreshes_pick(root):
    run(root, ok_summary())
    write_pick(root, d2={"status": "empty"})
    j = run(root, ok_summary(status="noop", done=[]))
    assert j["checks"]["pick"]["d2"] == "empty" and j["checks"]["short_sale"] == {"covered": 1900, "stocks": 1942}


def test_codes_match_frontend():
    """degraded 代碼與 index.html 的 ST_CODE_TXT 逐一對應（新增代碼要兩邊一起改）。"""
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    blk = re.search(r"const ST_CODE_TXT = \{(.*?)\};", html, re.S).group(1)
    keys = set(re.findall(r"(\w+):\"", blk))
    assert keys == set(BS.CODES) == set(BS.CODE_TXT)


# ---------------------------------------------------------------------------
# 每日班中止狀態（docs/P4-PREVIEW.md §35）：--aborted
OUT = lambda r: r / "data" / "web" / "status.json"  # noqa: E731
HKEYS = {"since", "runs", "error_class", "last_ok_generated_at", "prev_status", "gate"}   # gate：§36（非 git 目錄 → null）


def run_aborted(root: Path, now: str, summary="default") -> dict:
    sp = root.parent / "abort.json"
    if summary == "default":
        summary = {"status": "aborted", "error_class": "DailyCoreError", "last_date": D, "upto": "2026-10-19"}
    if summary is None:
        sp.unlink(missing_ok=True)
    else:
        sp.write_text(summary if isinstance(summary, str) else json.dumps(summary), encoding="utf-8")
    assert BS.main(["--root", str(root), "--aborted", "--summary", str(sp), "--now", now]) == 0
    text = OUT(root).read_text(encoding="utf-8")
    j = json.loads(text)
    assert len(text.encode("utf-8")) < 4096 and text == BS.dumps(j)
    assert j["schema"] == 1 and j["status"] == "halted" and GEN_RE.match(j["generated_at"]) and set(j["halt"]) == HKEYS
    assert not (root / "data" / "web" / "status.json.tmp").exists()
    return j


def test_halted_first_then_increments_then_recovers(root):
    ok = run(root, ok_summary())
    h1 = run_aborted(root, "2026-10-19T22:31:05+08:00")
    # 首次：以舊檔為底，資料日與上次成功的內容原樣保留
    for k in ("date", "scores_date", "run", "waiting", "products", "checks", "degraded", "schema"):
        assert h1[k] == ok[k], k
    assert h1["halt"] == {"since": "2026-10-19T22:31:05+08:00", "runs": 1, "error_class": "DailyCoreError", "gate": None,
                          "last_ok_generated_at": NOW, "prev_status": "ok"}
    assert h1["generated_at"] == "2026-10-19T22:31:05+08:00"
    assert h1["note"] == f"每日班未完成（連續 1 班，自 10-19 22:31 起）；資料停在 {D}。"
    # 連續：runs 加一、since／last_ok 不動、generated_at 跟著每班更新；類別名跟本班摘要
    h2 = run_aborted(root, "2026-10-19T23:31:40+08:00", {"status": "aborted", "error_class": "OSError"})
    h3 = run_aborted(root, "2026-10-20T07:12:00Z", None)                   # 摘要不存在（daily_run 未捕捉的崩潰）→ 類別 null
    assert (h2["halt"]["runs"], h3["halt"]["runs"]) == (2, 3)
    assert h2["halt"]["error_class"] == "OSError" and h3["halt"]["error_class"] is None
    for h in (h2, h3):
        assert h["halt"]["since"] == h1["halt"]["since"] and h["halt"]["last_ok_generated_at"] == NOW and h["date"] == D
        assert h["halt"]["prev_status"] == "ok"
    assert h3["generated_at"] == "2026-10-20T15:12:00+08:00"
    assert h3["note"] == f"每日班未完成（連續 3 班，自 10-19 22:31 起）；資料停在 {D}。"
    # 恢復：成功的班照舊產出、不帶 halt
    j = run(root, ok_summary(), now="2026-10-20T22:40:00+08:00")
    assert "halt" not in j and j["status"] == "ok" and j["generated_at"] == "2026-10-20T22:40:00+08:00"
    assert {k: v for k, v in j.items() if k != "generated_at"} == {k: v for k, v in ok.items() if k != "generated_at"}
    # 恢復後再中止：從 1 重新起算
    h = run_aborted(root, "2026-10-21T22:31:00+08:00")
    assert h["halt"]["runs"] == 1 and h["halt"]["since"] == "2026-10-21T22:31:00+08:00"
    assert h["halt"]["last_ok_generated_at"] == "2026-10-20T22:40:00+08:00"


def test_halted_does_not_move_data_date(root):
    """資料日一律取既有 status.json：中止班的半成品（工作區的 latest.json／scores 已前進或倒退）不得影響 date／scores_date。"""
    run(root, ok_summary())
    (root / "data" / "web" / "latest.json").write_text(json.dumps({"schema": 1, "date": "2026-10-19"}), encoding="utf-8")
    (root / "data" / "scores" / "2026-10-19.json").write_text(json.dumps({"diag": {"index_missing": []}}), encoding="utf-8")
    h = run_aborted(root, "2026-10-19T22:31:05+08:00", {"status": "aborted", "error_class": "X", "last_date": "2026-10-19"})
    assert h["date"] == D and h["scores_date"] == D and D in h["note"] and "2026-10-19。" not in h["note"]
    (root / "data" / "web" / "latest.json").write_text(json.dumps({"schema": 1, "date": "2026-10-01"}), encoding="utf-8")
    assert run_aborted(root, "2026-10-19T23:31:05+08:00")["date"] == D


def test_halted_from_waiting_and_degraded_keeps_context(root):
    w = run(root, {"data_version": "fm-x", "last_date": D, "upto": "2026-10-19", "pending": ["2026-10-19"], "remaining": [],
                   "status": "waiting", "waiting_date": "2026-10-19", "missing": ["vix"], "counts": COUNTS, "done": []})
    assert w["status"] == "waiting"
    h = run_aborted(root, "2026-10-19T23:31:05+08:00")
    assert h["waiting"] == w["waiting"] and h["halt"]["prev_status"] == "waiting" and h["halt"]["last_ok_generated_at"] == NOW


@pytest.mark.parametrize("old", [None, "{broken", "[]", json.dumps({"schema": True, "date": D, "status": "ok"}),
                                 json.dumps({"schema": 2, "date": D}), json.dumps({"schema": 1, "date": "bad"})])
def test_halted_when_old_status_missing_or_bad(root, old):
    """既有檔不存在／壞檔／schema 不是整數 1／date 形狀不對 → 最小骨架：date 取 latest.json、其餘檢查欄 null；runs 從 1。"""
    if old is not None:
        OUT(root).write_text(old, encoding="utf-8")
    h = run_aborted(root, "2026-10-19T22:31:05+08:00")
    assert h["date"] == D and h["scores_date"] == D and h["run"] is None and h["checks"] is None and h["products"] is None
    assert h["degraded"] == [] and h["waiting"] is None
    assert h["halt"] == {"since": "2026-10-19T22:31:05+08:00", "runs": 1, "error_class": "DailyCoreError", "gate": None,
                         "last_ok_generated_at": None, "prev_status": None}
    assert run_aborted(root, "2026-10-19T23:31:05+08:00")["halt"]["runs"] == 2       # 骨架也能接著數
    (root / "data" / "web" / "latest.json").unlink()                                 # 連 latest.json 都讀不到
    OUT(root).unlink()
    h = run_aborted(root, "2026-10-20T07:12:00+08:00")
    assert h["date"] is None and h["note"] == "每日班未完成（連續 1 班，自 10-20 07:12 起）；資料停在 —。"


@pytest.mark.parametrize("bad_halt", [None, [], {"runs": "3", "since": NOW}, {"runs": True, "since": NOW}, {"runs": 0, "since": NOW},
                                      {"runs": 3, "since": "2026-10-19 22:31"}, {"runs": 3}])
def test_halted_with_corrupt_halt_restarts_count(root, bad_halt):
    j = run(root, ok_summary())
    j.update({"status": "halted", "halt": bad_halt})
    OUT(root).write_text(BS.dumps(j), encoding="utf-8")
    h = run_aborted(root, "2026-10-19T22:31:05+08:00")
    assert h["halt"]["runs"] == 1 and h["halt"]["since"] == "2026-10-19T22:31:05+08:00" and h["date"] == D
    assert h["halt"]["last_ok_generated_at"] is None                                 # 上一份自稱 halted → 其 generated_at 不是成功時刻


@pytest.mark.parametrize("summary", [
    {"status": "aborted", "error_class": "https://api.example.invalid/x?token=SECRET"},
    {"status": "aborted", "error_class": "OSError: [Errno 110] timed out"}, {"status": "aborted", "error_class": 7},
    {"status": "ok", "error_class": "OSError"}, "{broken", {"status": "aborted", "error_class": "A" * 65}])
def test_halted_error_class_only_accepts_identifier(root, summary):
    """摘要裡不像類別名的東西（網址、帶訊息、非字串、過長）一律不進 status.json。"""
    run(root, ok_summary())
    h = run_aborted(root, "2026-10-19T22:31:05+08:00", summary)
    text = OUT(root).read_text(encoding="utf-8")
    assert h["halt"]["error_class"] is None and "SECRET" not in text and "example" not in text and "timed out" not in text


def test_aborted_summary_without_flag_is_summary_missing(root):
    """沒帶 --aborted 卻讀到中止摘要（不該發生）：不當成成功、也不寫 halted——照舊標 summary_missing。"""
    j = run(root, {"status": "aborted", "error_class": "OSError"})
    assert j["status"] == "degraded" and "summary_missing" in j["degraded"] and "halt" not in j


def test_halted_worker_contract(root):
    """外部消費者（taiwan-flow-live-v2 Worker `ichingStatusFields`）讀的四欄形狀在 halted 下不變：schema 整數 1、date YYYY-MM-DD、
    generated_at 台北 +08:00 秒、status 為字串。"""
    run(root, ok_summary())
    h = run_aborted(root, "2026-10-19T14:31:05Z")
    assert type(h["schema"]) is int and h["schema"] == 1 and BS.DATE_RE.match(h["date"]) and isinstance(h["status"], str)
    assert h["generated_at"] == "2026-10-19T22:31:05+08:00" and isinstance(h["degraded"], list)
