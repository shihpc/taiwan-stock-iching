#!/usr/bin/env python3
"""P4-S 狀態／降級檔：由每日班摘要＋現有產物產 `data/web/status.json`（裁定 #76 §14.2 Q8／§14.5 第 2 點；契約＝`docs/P4-PREVIEW.md` §15）。

    python3 scripts/build_status.py --root . --summary "$RUNNER_TEMP/daily_summary.json" [--now 2026-10-16T23:40:00+08:00]

純標準庫。輸入：
- `--summary`：`scripts/daily_run.py --summary-out` 寫的完整摘要（＝`daily_pipeline.run_pipeline` 回傳值，含 `done`）；缺／壞 →
  `run`＝null、`status`＝degraded、`degraded` 含 `summary_missing`。
- `data/web/latest.json` 的 `date`（讀不到 → `date`＝null、`web_unreadable`）。
- `data/scores/` 檔名最大日（`scores_date`）與該檔 `diag.index_missing`。
- `data/web/ind/market.json` 的 `date`（本爻依據分片；與 `date` 不同 → `ind_stale`）。
- 環境變數 `WEB_OK`／`IND_OK`／`PICK_OK`（daily.yml 的 `steps.web/ind/pick.outputs.ok`）：值為 `"0"` 才算失敗；未設（本機手跑）＝視為成功。
- P4-L5（docs/P4-PREVIEW.md §29）：`data/web/pick.json`（選多空）的 `date`／`mode`／`t0`／`d2`／`lim` 摘要進 `checks.pick`；
  讀不到、`date` 與本站資料日不同或 `PICK_OK=0` → `pick_stale`；`data/pick/t0.json` 存在但 pick 不是 `mode=grade` → `pick_ungraded`
  （門檻檔指紋與分數檔不符時每日班會靜默退回排名版，這裡讓它看得見）。

輸出序列化同 `build_web.dumps`（sort_keys、`(",",":")`、ensure_ascii=False、末尾換行），先寫 `.tmp` 再 `os.replace`。
**只在「去掉 `generated_at` 後內容有變」才重寫**（D4）：內容沒變就不動檔（位元組與 mtime 皆不變），所以 `generated_at`
＝狀態內容最後一次改變的時刻（台北 +08:00）。回傳碼：0＝已寫或內容未變；2＝輸出寫不出去。

**中止狀態（`--aborted`；docs/P4-PREVIEW.md §35）**：每日班步驟失敗時由 daily.yml 的中止步驟呼叫。以既有 `status.json` 為底
（`date`／`scores_date`／`run`／`products`／`checks`／`degraded`／`waiting` 原樣保留＝上次成功的內容，**資料日不動**），只改
`status`＝`halted`、`note`，並加 `halt:{since, runs, error_class, last_ok_generated_at, prev_status}`。`runs` 每班加一 → 內容有變 →
每個中止班都重寫、`generated_at`＝最近一次中止班的時刻（上次成功的時刻另存 `halt.last_ok_generated_at`）。既有檔讀不到／壞檔 →
以 `latest.json`／`data/scores/` 現況組最小骨架。成功的班照舊走 `build()`、不帶 `halt`（自動解除）。

**重試閘門（docs/P4-PREVIEW.md §36）**：`halt.gate`＝這次中止的「略過資格」。例外類別在 `daily_gate.NON_RETRYABLE` 內、且 HEAD 的
程式指紋、資料指紋與狀態快照資料日都取得到，且閘門步驟傳來的起跑時刻（`--gate-started`）在排程時段內時＝
`{shift_day, code_fp, data_fp, last_date}`（`shift_day` 取 `--gate-shift-day`，不另取時鐘），否則 null（可重試錯誤、`--no-gate`、白天起跑、非 git 目錄）。
同一班次日其餘班次由 daily.yml 的閘門步驟（`scripts/daily_gate.py`）據此略過；略過的班不寫檔，所以 `halt.runs` 只計實跑的班。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:                                    # 同目錄、純標準庫；載不進來（不該發生）時只是不給略過資格，狀態檔照寫
    import daily_gate as GATE  # noqa: E402
except Exception:  # noqa: BLE001
    GATE = None

SCHEMA = 1
TPE = dt.timezone(dt.timedelta(hours=8))
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
REMAINING_SHOW = 10        # run.remaining 只列前 N 個日期（全量個數在 n_remaining），保 <4KB
OFFICIAL_ERRORS_SHOW = 5   # checks.official_errors 只列前 N 筆，每欄截 120 字
STR_MAX = 120
# degraded 代碼（前端 index.html 的 ST_CODE_TXT 有逐一中文對照；新增代碼要兩邊一起改）
CODES = ("summary_missing", "web_unreadable", "web_stale", "scores_unreadable", "ind_stale",
         "series_gap", "series_check_error", "catching_up", "index_missing", "pick_stale", "pick_ungraded")


def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"


def _read_json(p: Path) -> Any:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _s(x: Any) -> str:
    return str(x)[:STR_MAX]


def latest_date(root: Path) -> str | None:
    j = _read_json(root / "data" / "web" / "latest.json")
    d = j.get("date") if isinstance(j, dict) else None
    return d if isinstance(d, str) and DATE_RE.match(d) else None


def scores_info(root: Path) -> tuple[str | None, list[str] | None]:
    """(scores_date, index_missing)；目錄空／讀不到 → (None, None)；最大日檔讀不到 → (date, None)。"""
    sd = root / "data" / "scores"
    try:
        dates = sorted(p.stem for p in sd.glob("*.json") if DATE_RE.match(p.stem))
    except OSError:
        dates = []
    if not dates:
        return None, None
    j = _read_json(sd / f"{dates[-1]}.json")
    diag = j.get("diag") if isinstance(j, dict) else None
    im = diag.get("index_missing") if isinstance(diag, dict) else None
    if not isinstance(im, list):
        return dates[-1], None
    return dates[-1], sorted(_s(x) for x in im)


def ind_date(root: Path) -> str | None:
    j = _read_json(root / "data" / "web" / "ind" / "market.json")
    d = j.get("date") if isinstance(j, dict) else None
    return d if isinstance(d, str) else None


def load_summary(p: Path | None) -> dict | None:
    if p is None:
        return None
    j = _read_json(p)
    if not isinstance(j, dict) or j.get("status") not in ("ok", "waiting", "noop"):
        return None
    return j


def pick_info(root: Path) -> dict | None:
    """`data/web/pick.json` 摘要；讀不到或形狀不對 → None。字串欄截長。"""
    j = _read_json(Path(root) / "data" / "web" / "pick.json")
    if not isinstance(j, dict) or type(j.get("schema")) is not int or j.get("schema") != 1:   # True == 1，須排除布林
        return None
    t0 = j.get("t0") if isinstance(j.get("t0"), dict) else {}
    d2 = j.get("d2") if isinstance(j.get("d2"), dict) else {}
    lim = j.get("lim") if isinstance(j.get("lim"), dict) else {}
    d = j.get("date")
    return {"date": d if isinstance(d, str) and DATE_RE.match(d) else None,
            "mode": j.get("mode") if j.get("mode") in ("rank", "grade") else None,
            "t0": _s(t0.get("version") or t0.get("status") or ""), "d2": _s(d2.get("status") or ""),
            "lim_date_ok": lim.get("date_ok") is True}


def _env_ok(name: str) -> bool:
    return os.environ.get(name, "1").strip() != "0"


def _series_check(sg: Any) -> dict | None:
    if not isinstance(sg, dict):
        return None
    if sg.get("error"):
        return {"us": None, "fx": None, "error": _s(sg["error"])}
    out: dict[str, Any] = {"error": None}
    for side in ("us", "fx"):
        gaps = sg.get(f"{side}_gaps")
        out[side] = {"gaps": len(gaps) if isinstance(gaps, list) else 0, "empty": bool(sg.get(f"{side}_empty"))}
    return out


def _short_sale(counts: Any) -> dict | None:
    if not isinstance(counts, dict) or "short_sale_covered" not in counts or "stocks_in_pool" not in counts:
        return None
    return {"covered": counts["short_sale_covered"], "stocks": counts["stocks_in_pool"]}


def build(root: Path, summary_path: Path | None, now: dt.datetime, old: dict | None = None) -> dict:
    root = Path(root)
    S = load_summary(summary_path)
    date = latest_date(root)
    scores_date, index_missing = scores_info(root)
    web_ok, ind_ok, pick_ok = _env_ok("WEB_OK"), _env_ok("IND_OK"), _env_ok("PICK_OK")
    degraded: list[str] = []
    run = waiting = None
    pk = pick_info(root)
    checks: dict[str, Any] = {"series_gaps": None, "short_sale": None, "index_missing": index_missing or [],
                              "official_errors": [], "pick": pk}
    if S is None:
        degraded.append("summary_missing")
    else:
        done = [d for d in (S.get("done") or []) if isinstance(d, dict)]
        rem = [str(x) for x in (S.get("remaining") or [])]
        last = done[-1].get("date") if done else S.get("last_date")
        run = {"result": S["status"], "upto": S.get("upto"), "last_date": last,
               "remaining": rem[:REMAINING_SHOW], "n_remaining": len(rem)}
        if S["status"] == "waiting":
            waiting = {"date": S.get("waiting_date"), "missing": [_s(x) for x in (S.get("missing") or [])]}
            checks["short_sale"] = _short_sale(S.get("counts"))
        elif done:
            checks["short_sale"] = _short_sale(done[-1].get("counts"))
        checks["series_gaps"] = _series_check(S.get("series_gaps"))
        errs = []
        for d in done:
            for e in d.get("official_errors") or []:
                errs.append([_s(x) for x in (e if isinstance(e, (list, tuple)) else [e])])
        checks["official_errors"] = errs[:OFFICIAL_ERRORS_SHOW]
        # noop 且舊檔 date 與本次相同 → 沿用舊檔 checks（noop 沒跑抓取，摘要裡沒有這些檢查；不得把「沒檢查」寫成「乾淨」）
        if (S["status"] == "noop" and isinstance(old, dict) and old.get("schema") == SCHEMA and date is not None
                and old.get("date") == date and isinstance(old.get("checks"), dict)):
            checks = dict(old["checks"])
            checks["index_missing"] = index_missing or []
            checks["pick"] = pk                       # pick 每班都重跑、讀的是當下產物，不沿用舊值
    if date is None:
        degraded.append("web_unreadable")
    elif not web_ok or (scores_date is not None and date != scores_date):
        degraded.append("web_stale")
    if scores_date is None or index_missing is None:
        degraded.append("scores_unreadable")
    if not ind_ok or (date is not None and ind_date(root) != date):
        degraded.append("ind_stale")
    sg = checks.get("series_gaps")
    if isinstance(sg, dict):
        if sg.get("error"):
            degraded.append("series_check_error")
        elif any(isinstance(sg.get(k), dict) and (sg[k].get("gaps") or sg[k].get("empty")) for k in ("us", "fx")):
            degraded.append("series_gap")
    if run and run["n_remaining"]:
        degraded.append("catching_up")
    if index_missing:
        degraded.append("index_missing")
    if not pick_ok or pk is None or (date is not None and pk.get("date") != date):
        degraded.append("pick_stale")
    elif (Path(root) / "data" / "pick" / "t0.json").exists() and pk.get("mode") != "grade":
        degraded.append("pick_ungraded")
    status = "waiting" if waiting is not None else ("degraded" if degraded else "ok")
    return {"schema": SCHEMA, "generated_at": now.astimezone(TPE).isoformat(timespec="seconds"), "date": date,
            "status": status, "run": run, "waiting": waiting, "scores_date": scores_date,
            "products": {"web": web_ok, "ind": ind_ok, "pick": pick_ok}, "checks": checks, "degraded": degraded,
            "note": make_note(status, date, waiting, degraded, run, scores_date)}


MISSING_TXT = {"index:twse": "上市加權指數", "index:tpex": "櫃買指數", "stocks": "個股價量", "inst": "個股法人買賣超",
               "margin": "個股融資融券", "shareholding": "外資持股", "short_sale": "借券賣出餘額", "total_margin": "大盤融資餘額",
               "futures_daily": "台指期行情", "futures_inst": "台指期法人未平倉", "vix": "臺指選擇權波動率指數",
               "official_inst:twse": "證交所三大法人", "official_inst:tpex": "櫃買三大法人",
               "official_amount:twse": "證交所成交金額", "official_amount:tpex": "櫃買成交金額"}
CODE_TXT = {"summary_missing": "每日班摘要讀不到、本次執行結果未知", "web_unreadable": "網頁資料檔讀不到",
            "web_stale": "網頁資料未更新", "scores_unreadable": "分數檔讀不到", "ind_stale": "本爻依據未更新",
            "series_gap": "美股／匯率序列有缺日", "series_check_error": "美股／匯率序列檢查失敗",
            "catching_up": "尚有交易日待補", "index_missing": "大盤指數缺值",
            "pick_stale": "選多空資料未更新", "pick_ungraded": "選多空每日快照未套門檻分級（畫面的方向排名不受影響）"}


def make_note(status: str, date: str | None, waiting: dict | None, degraded: list[str], run: dict | None,
              scores_date: str | None) -> str:
    """一句繁中（前端另依代碼自組說明；本句供 Worker／log 等不讀代碼的消費端）。"""
    if status == "waiting":
        miss = "、".join(MISSING_TXT.get(m, m) for m in waiting.get("missing") or []) or "核心資料"
        return f"等待資料發布：{waiting.get('date')} 尚缺{miss}，維持 {date or '—'} 的最後有效卦。"
    if status == "degraded":
        parts = []
        for c in degraded:
            t = CODE_TXT.get(c, c)
            if c == "catching_up" and run:
                t = f"尚有 {run['n_remaining']} 個交易日待補"
            elif c == "web_stale" and scores_date and date and scores_date != date:
                t = f"網頁資料停在 {date}（分數檔已到 {scores_date}）"
            parts.append(t)
        return "部分降級：" + "；".join(parts) + "。"
    return f"正常：資料日 {date}。"


ERR_CLASS_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}\Z")      # \Z：結尾換行不得通過
GEN_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+08:00$")
OK_STATUSES = ("ok", "waiting", "degraded")


def abort_error_class(summary_path: Path | None) -> str | None:
    """中止摘要（daily_run.py 寫的 `{status:"aborted", error_class,…}`）的類別名；摘要缺／壞／不是 aborted／不像類別名 → None。
    只收識別字樣式（字母數字底線、≤64 字），其餘一律丟掉——例外內容與網址不得經此進 status.json。"""
    j = _read_json(summary_path) if summary_path is not None else None
    ec = j.get("error_class") if isinstance(j, dict) and j.get("status") == "aborted" else None
    return ec if isinstance(ec, str) and ERR_CLASS_RE.match(ec) else None


def _gen(x: Any) -> str | None:
    return x if isinstance(x, str) and GEN_RE.match(x) else None


def halt_note(runs: int, since: str, date: str | None, paused: bool = False) -> str:
    pre = "需人工處理，今日已暫停重試；" if paused else ""
    return f"每日班未完成（{pre}連續 {runs} 班，自 {since[5:10]} {since[11:16]} 起）；資料停在 {date or '—'}。"


def build_halted(root: Path, summary_path: Path | None, now: dt.datetime, old: Any, allow_gate: bool = True,
                 gate_shift_day: str | None = None, gate_started: str | None = None) -> dict:
    """中止狀態：以既有 status.json 為底、資料日不動；見模組說明。`allow_gate=False`（手動帶 date 的補跑）不給略過資格；
    `gate_shift_day`／`gate_started`＝閘門步驟起跑當下的班次日與時刻（沒給或不合 → 不給資格）。"""
    root = Path(root)
    now_s = now.astimezone(TPE).isoformat(timespec="seconds")
    valid = (isinstance(old, dict) and type(old.get("schema")) is int and old.get("schema") == SCHEMA
             and (old.get("date") is None or (isinstance(old.get("date"), str) and DATE_RE.match(old["date"]))))
    if valid:
        base = {k: v for k, v in old.items() if k != "halt"}
    else:                                    # 既有檔不存在／壞檔：最小骨架（只讀現有產物的日期，不推斷其他檢查）
        scores_date, _ = scores_info(root)
        base = {"schema": SCHEMA, "date": latest_date(root), "run": None, "waiting": None, "scores_date": scores_date,
                "products": None, "checks": None, "degraded": []}
    oh = old.get("halt") if valid and old.get("status") == "halted" and isinstance(old.get("halt"), dict) else None
    runs0 = oh.get("runs") if oh else None
    since0 = _gen(oh.get("since")) if oh else None
    if oh and type(runs0) is int and runs0 >= 1 and since0:      # 連續中止：班數加一、起點不動
        runs, since, last_ok, prev = runs0 + 1, since0, _gen(oh.get("last_ok_generated_at")), oh.get("prev_status")
    else:                                                        # 這一串的第一班（上一份不是 halted，或其 halt 欄壞了）
        runs, since = 1, now_s
        last_ok = _gen(old.get("generated_at")) if valid and old.get("status") in OK_STATUSES else None
        prev = old.get("status") if valid else None
    ec = abort_error_class(summary_path)
    gate = None
    if allow_gate and GATE is not None and ec in GATE.NON_RETRYABLE:      # 只有不可重試錯誤才動 git；取不到（非 git 目錄等）→ None＝下一班照常實跑
        try:
            gate = GATE.make_gate(ec, gate_shift_day, gate_started, GATE.code_fingerprint(root), GATE.data_fingerprint(root),
                                  GATE.head_last_date(root))
        except Exception:  # noqa: BLE001 —— 閘門資訊取不到不得讓中止狀態寫不出去
            gate = None
    base.update({"generated_at": now_s, "status": "halted",
                 "halt": {"since": since, "runs": runs, "error_class": ec, "gate": gate,
                          "last_ok_generated_at": last_ok, "prev_status": prev if prev in OK_STATUSES else None},
                 "note": halt_note(runs, since, base.get("date"), paused=gate is not None)})
    return base


def strip_gen(obj: Any) -> Any:
    return {k: v for k, v in obj.items() if k != "generated_at"} if isinstance(obj, dict) else obj


def write_if_changed(path: Path, obj: dict, old: Any) -> bool:
    if isinstance(old, dict) and strip_gen(old) == strip_gen(obj):
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as f:
        f.write(dumps(obj))
    os.replace(tmp, path)
    return True


def parse_now(s: str | None) -> dt.datetime:
    if not s:
        return dt.datetime.now(TPE)
    t = dt.datetime.fromisoformat(s)
    return t if t.tzinfo else t.replace(tzinfo=TPE)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="產 data/web/status.json（P4-S 狀態／降級）")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parent.parent))
    ap.add_argument("--summary", default=None, help="daily_run.py --summary-out 寫的摘要 JSON")
    ap.add_argument("--out", default=None, help="預設 <root>/data/web/status.json")
    ap.add_argument("--now", default=None, help="ISO 時刻（測試注入；無時區視為台北）")
    ap.add_argument("--aborted", action="store_true",
                    help="每日班中止：以既有 status.json 為底寫 status=halted＋halt（資料日不動；docs/P4-PREVIEW.md §35）")
    ap.add_argument("--no-gate", action="store_true",
                    help="配 --aborted：不給略過資格（halt.gate＝null；手動帶 date 的補跑用，docs/P4-PREVIEW.md §36）")
    ap.add_argument("--gate-shift-day", default=None, help="配 --aborted：閘門步驟輸出的班次日（steps.gate.outputs.shift_day）")
    ap.add_argument("--gate-started", default=None, help="配 --aborted：閘門步驟輸出的起跑時刻（steps.gate.outputs.started_at）")
    a = ap.parse_args(argv)
    root = Path(a.root)
    out = Path(a.out) if a.out else root / "data" / "web" / "status.json"
    old = _read_json(out)
    sp = Path(a.summary) if a.summary else None
    obj = build_halted(root, sp, parse_now(a.now), old, allow_gate=not a.no_gate, gate_shift_day=a.gate_shift_day or None,
                       gate_started=a.gate_started or None) if a.aborted else build(root, sp, parse_now(a.now), old=old)
    try:
        changed = write_if_changed(out, obj, old)
    except OSError as e:
        print(f"[status] 寫不出 {out}：{type(e).__name__}: {e}", file=sys.stderr)
        return 2
    if a.aborted:
        print(f"[status] halted date={obj.get('date')} runs={obj['halt']['runs']} since={obj['halt']['since']} "
              f"error_class={obj['halt']['error_class']} gate={'有（同班次日其餘班次將略過）' if obj['halt']['gate'] else '無'} {'已寫' if changed else '內容未變、不重寫'} {out}")
        return 0
    print(f"[status] {obj['status']} date={obj['date']} degraded={obj['degraded']} "
          f"{'已寫' if changed else '內容未變、不重寫'} {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
