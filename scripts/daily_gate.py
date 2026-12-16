#!/usr/bin/env python3
"""每日班重試閘門（docs/P4-PREVIEW.md §36）：不可重試的錯誤，一個班次日只實跑一次；同日其餘班次略過（綠燈、不寫檔、不 commit）。

    python3 scripts/daily_gate.py --root . --force "$FORCE" --date "$RUN_DATE" --github-output "$GITHUB_OUTPUT"

純標準庫＋`git`（只讀 HEAD 的物件，淺層 clone 可算）。**回傳碼一律 0**；決定寫成 `skip=1`／`skip=0` 一行附加到 `--github-output`。
略過要**全部**成立：
1. `data/web/status.json` 目前 `status=="halted"` 且 `halt.error_class` 在 `NON_RETRYABLE`；
2. `halt.gate`（中止當時由 `build_status.py --aborted` 寫入）存在且形狀合法；
3. `halt.gate.shift_day` ＝ 現在的班次日（今天已實跑失敗過一次）；
4. `halt.gate.code_fp` ＝ 現在 HEAD 的程式指紋（程式沒變）；
5. `halt.gate.last_date` ＝ 現在 HEAD 的 `data/state/cross.json` 的 `last_date`（資料日沒前進）；
6. 不是 `force`、也沒帶 `date`（手動帶 `date` 的補跑一律實跑）。
任何一項讀不到／形狀不對／算不出（含本腳本自己拋例外）→ **照常實跑**（fail-open），只印一行 `::warning::`（只印類別，不印例外內容）。
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

TPE = dt.timezone(dt.timedelta(hours=8))
# 不可重試名單（從嚴；之後要加就加在這一處）。比的是例外類別名（`type(e).__name__`，由 daily_run.py 寫進中止摘要），不含子類別推斷。
NON_RETRYABLE = frozenset({"DailyCoreError"})
# 班次日＝台北時鐘回推 12 小時的日期：22:30／23:30 與隔日 07:10／08:15／08:45 五班同屬前一晚那一天；分界在台北 12:00。
SHIFT_BACK_HOURS = 12
# 程式指紋範圍：會影響每日班結果的程式與設定（`src/` 執行期會讀 `spec/`，見 src/iching/score/hexagram.py 的 SPEC_DIR）。
# 不含 docs／data／runs／index.html／tests／其他 workflow。
FP_PATHS = ("src", "scripts", "spec", ".github/workflows/daily.yml", "requirements-dev.txt")
STATE_PATH = "data/state/cross.json"
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
GEN_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+08:00$")
FP_RE = re.compile(r"^[0-9a-f]{64}$")
OBJ_RE = re.compile(r"^[0-9a-f]{40,64}$")
GIT_TIMEOUT = 60


def shift_day(now: dt.datetime) -> str:
    return (now.astimezone(TPE) - dt.timedelta(hours=SHIFT_BACK_HOURS)).date().isoformat()


def _git(root: Path, *args: str) -> bytes | None:
    try:
        r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, timeout=GIT_TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def code_fingerprint(root: Path) -> str | None:
    """HEAD 上 `FP_PATHS` 各路徑的 git 物件 id（目錄＝tree、檔案＝blob）串接後的 sha256；任何一條取不到 → None。
    只依賴 HEAD commit 自己的 tree，與歷史深度無關；與工作區是否乾淨無關（Actions 的 checkout 兩者相同）。"""
    out = _git(Path(root), "rev-parse", *(f"HEAD:{p}" for p in FP_PATHS))
    if out is None:
        return None
    ids = out.decode("ascii", "replace").split()
    if len(ids) != len(FP_PATHS) or not all(OBJ_RE.match(x) for x in ids):
        return None
    return hashlib.sha256("".join(f"{p}\0{i}\n" for p, i in zip(FP_PATHS, ids)).encode("utf-8")).hexdigest()


def head_last_date(root: Path) -> str | None:
    """HEAD 上狀態快照的 `last_date`（不讀工作區：中止的班可能在工作區留下未 commit 的半成品）；讀不到／形狀不對 → None。"""
    out = _git(Path(root), "show", f"HEAD:{STATE_PATH}")
    if out is None:
        return None
    try:
        d = json.loads(out.decode("utf-8")).get("last_date")
    except (ValueError, AttributeError):
        return None
    return d if isinstance(d, str) and DATE_RE.match(d) else None


def make_gate(error_class: Any, now: dt.datetime, code_fp: str | None, last_date: str | None) -> dict | None:
    """中止當時的「略過資格」（寫進 `halt.gate`）：只有不可重試錯誤、且指紋與資料日都取得到時才給；否則 None（下一班照常實跑）。"""
    if not isinstance(error_class, str) or error_class not in NON_RETRYABLE:
        return None
    if not (isinstance(code_fp, str) and FP_RE.match(code_fp) and isinstance(last_date, str) and DATE_RE.match(last_date)):
        return None
    return {"shift_day": shift_day(now), "code_fp": code_fp, "last_date": last_date}


def valid_gate(g: Any) -> bool:
    return (isinstance(g, dict) and isinstance(g.get("shift_day"), str) and bool(DATE_RE.match(g["shift_day"]))
            and isinstance(g.get("code_fp"), str) and bool(FP_RE.match(g["code_fp"]))
            and isinstance(g.get("last_date"), str) and bool(DATE_RE.match(g["last_date"])))


def decide(status: Any, *, now: dt.datetime, code_fp: str | None, last_date: str | None,
           force: bool = False, run_date: str = "") -> tuple[bool, str, bool]:
    """(skip, 理由, 是否屬閘門自身讀不到而 fail-open)。純函式：`status`＝status.json 解析結果（讀不到傳 None）。"""
    if force:
        return False, "force=true，照常實跑", False
    if run_date:
        return False, "手動帶 date 的補跑，一律實跑", False
    if not isinstance(status, dict) or type(status.get("schema")) is not int or status.get("schema") != 1:
        return False, "狀態檔讀不到或形狀不對", True
    if status.get("status") != "halted":
        return False, "目前不是中止狀態", False
    h = status.get("halt")
    if not isinstance(h, dict):
        return False, "中止狀態缺 halt 欄", True
    ec = h.get("error_class")
    if not isinstance(ec, str) or ec not in NON_RETRYABLE:
        return False, "上次中止不在不可重試名單內，照常重試", False
    g = h.get("gate")
    if g is None:
        return False, "上次中止沒有略過資格（halt.gate 為空），照常實跑", False
    if not valid_gate(g):
        return False, "halt.gate 形狀不對", True
    today = shift_day(now)
    if g["shift_day"] != today:
        return False, f"班次日已換（{g['shift_day']} → {today}），每日第一班照常實跑", False
    if code_fp is None:
        return False, "程式指紋算不出", True
    if g["code_fp"] != code_fp:
        return False, "程式指紋已變（有合併），照常實跑", False
    if last_date is None:
        return False, "狀態快照的資料日讀不到", True
    if g["last_date"] != last_date:
        return False, f"資料日已前進（{g['last_date']} → {last_date}），照常實跑", False
    gen, since, runs = status.get("generated_at"), h.get("since"), h.get("runs")
    at = gen[:16].replace("T", " ") if isinstance(gen, str) and GEN_RE.match(gen) else "（時刻不明）"
    first = since[:16].replace("T", " ") if isinstance(since, str) and GEN_RE.match(since) else "（不明）"
    n = runs if type(runs) is int and runs >= 1 else "?"
    return True, (f"同一問題（{ec}）已於 {at} 的實跑班告警（本串自 {first} 起、已實跑 {n} 班），"
                  f"程式與資料日（{last_date}）未變，班次日 {today} 本班略過；合併修正、資料日前進、換班次日或手動 force 會解除"), False


def _read_status(root: Path) -> Any:
    try:
        return json.loads((Path(root) / "data" / "web" / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _truthy(s: str | None) -> bool:
    return str(s or "").strip().lower() == "true"


def parse_now(s: str | None) -> dt.datetime:
    if not s:
        return dt.datetime.now(TPE)
    t = dt.datetime.fromisoformat(s)
    return t if t.tzinfo else t.replace(tzinfo=TPE)


def evaluate(root: Path, now: dt.datetime, force: bool, run_date: str) -> tuple[bool, str, bool]:
    status = _read_status(root)
    eligible = (not force and not run_date and isinstance(status, dict) and status.get("status") == "halted"
                and isinstance(status.get("halt"), dict) and valid_gate(status["halt"].get("gate")))
    # 只有可能略過時才動 git（平常的班不多花時間）
    fp, ld = (code_fingerprint(root), head_last_date(root)) if eligible else (None, None)
    return decide(status, now=now, code_fp=fp, last_date=ld, force=force, run_date=run_date)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="每日班重試閘門：決定本班是否略過（rc 一律 0）")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parent.parent))
    ap.add_argument("--force", default="false", help="workflow 輸入 force（'true' 才算）")
    ap.add_argument("--date", default="", help="workflow 輸入 date（非空＝手動補跑，一律實跑）")
    ap.add_argument("--now", default=None, help="ISO 時刻（測試注入；無時區視為台北）")
    ap.add_argument("--github-output", default=None, help="附加 skip=0/1 的檔案（$GITHUB_OUTPUT）")
    a = ap.parse_args(argv)
    skip = False
    try:
        skip, why, failopen = evaluate(Path(a.root), parse_now(a.now), _truthy(a.force), (a.date or "").strip())
        if skip:
            print(f"::notice::[gate] 略過本班：{why}")
        elif failopen:
            print(f"::warning::[gate] {why} → 照常實跑（fail-open）")
        else:
            print(f"[gate] 實跑：{why}")
    except Exception as e:  # noqa: BLE001 —— 閘門自身出錯不得擋班
        skip = False
        print(f"::warning::[gate] 閘門自身出錯（{type(e).__name__}）→ 照常實跑（fail-open）")
    if a.github_output:
        try:
            with open(a.github_output, "a", encoding="utf-8") as f:
                f.write(f"skip={'1' if skip else '0'}\n")
        except OSError as e:
            print(f"::warning::[gate] 寫不出 step output（{type(e).__name__}）→ 視同未略過")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
