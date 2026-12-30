#!/usr/bin/env python3
"""試算卦準確度驗證（算法、門檻與後果先登錄於 `docs/P4-PREVIEW.md` §39，本檔照抄不另訂）。

    python scripts/trial_verify.py --root .            # 判定（期末分數檔未到只列天數，不算輸贏）
    python scripts/trial_verify.py --root . --check    # 只列天數與缺漏原因

問題：早上的試算，有沒有比昨晚的正式卦更接近當晚的正式卦。甲＝五爻推算（口數），乙＝個股上爻（短線）。
只讀 git 內的 `runs/trial/`、`data/scores/`、`runs/collect/`（一律取**最早加入**的版本，需完整 git 歷史），不連網、不需 token。
結果寫 `runs/trial_verify/result.json`＋`report.txt`；結果檔已存在就不再算。

★ 期末（`END`）分數檔未到、且未滿 `FALLBACK` 日之前，本程式不計算任何輸贏或誤差——沒有略過的參數（§39.5）。

rc：0 完成／還不能判／已判過；2 中止（讀檔或 git 失敗，不寫檔）。
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import zlib
from math import comb
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

RULE = "trial-verify-v1"
SCHEMA = 1
START, END = "2026-11-10", "2027-01-22"
FALLBACK = "2027-01-26"          # 台北這一天起，期末分數檔仍缺也照現有的日子判
WINDOW_HOURS = (8, 10)           # 快照須在台北 08:00–09:59 產出（＝iching.trial.WINDOW_HOURS）
ALPHA = 0.05
MIN_DAYS = 30
MIN_STOCKS = 500
MARKETS, HORIZONS = ("twse", "tpex"), ("short", "swing", "mid")
PRIMARY_HORIZON = "short"
MARKET_ID = "__MARKET__"
OUT_DIR = Path("runs") / "trial_verify"
TPE = dt.timezone(dt.timedelta(hours=8))
SNAP_RE = re.compile(r"^runs/trial/(\d{4}-\d{2}-\d{2})-(\d{4})\.json\.gz$")
BAD_WHY = "檔案讀不懂或缺欄位"
SCORE_RE = re.compile(r"^data/scores/(\d{4}-\d{2}-\d{2})\.json$")


class VerifyError(RuntimeError):
    pass


class BadFile(VerifyError):
    """檔案讀不懂：那份快照或那一天不計（§39.2），不中止整次判定。"""


BAD = (BadFile, KeyError, TypeError, ValueError, AttributeError, IndexError)


# ---------------------------------------------------------------- 讀 git 最早版本

class FirstVersions:
    """`git log --diff-filter=A` 找每個檔最早加入的 commit；`read` 回該版內容。"""

    def __init__(self, root: Path):
        self.root = root
        if self._git("rev-parse", "--is-shallow-repository").strip() != b"false":
            raise VerifyError("git 歷史不完整（淺層 clone），取不到第一次發布的版本")
        out = self._git("log", "--reverse", "--no-renames", "--diff-filter=A", "--format=@%H", "--name-only", "HEAD",
                        "--", "runs/trial", "data/scores", "runs/collect").decode("utf-8")
        self.added: dict[str, str] = {}
        sha = ""
        for ln in out.splitlines():
            if ln.startswith("@"):
                sha = ln[1:]
            elif ln:
                self.added.setdefault(ln, sha)

    def _git(self, *a: str) -> bytes:
        try:
            return subprocess.run(["git", "-C", str(self.root), *a], capture_output=True, check=True).stdout
        except (OSError, subprocess.CalledProcessError) as e:
            raise VerifyError(f"git {a[0]} 失敗：{type(e).__name__}") from e

    def paths(self) -> list[str]:
        return sorted(self.added)

    def read(self, path: str) -> Any:
        raw = self._git("show", f"{self.added[path]}:{path}")
        try:
            return json.loads(gzip.decompress(raw) if path.endswith(".gz") else raw)
        except (OSError, EOFError, zlib.error, ValueError) as e:
            raise BadFile(f"{path} 讀不懂：{type(e).__name__}") from e


# ---------------------------------------------------------------- 純函式

def num(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def r1(v: Any) -> float | None:
    f = num(v)
    return None if f is None else round(f, 1) + 0.0


def need(n: int, alpha: float = ALPHA) -> int:
    """勝率 50% 時 P(贏 ≥ k) ≤ alpha 的最小 k；n 太小而做不到時回 n+1。"""
    tail, k = 0, n + 1
    while k > 0 and (tail + comb(n, k - 1)) <= alpha * 2 ** n:
        tail += comb(n, k - 1)
        k -= 1
    return k


def closer(new: float, old: float, truth: float) -> int:
    """+1＝new 較近、−1＝old 較近、0＝一樣近。先捨到 6 位，避免浮點尾差把平手判成輸贏。"""
    a, b = round(abs(new - truth), 6), round(abs(old - truth), 6)
    return (a < b) - (a > b)


def mean(xs: Sequence[float]) -> float | None:
    return sum(xs) / len(xs) if xs else None


def pick_snapshot(paths: Sequence[str], read: Callable[[str], Any], target: str) -> tuple[str, dict] | None:
    """同一目標日、時窗內產出的最後一份。"""
    best: tuple[dt.datetime, str, dict] | None = None
    for p in paths:
        m = SNAP_RE.match(p)
        if not m or m.group(1) != target:
            continue
        try:
            j = read(p)
            at = dt.datetime.fromisoformat(j["generated_at"]).astimezone(TPE)
        except BAD:
            continue
        if j.get("status") != "ok" or j.get("target_date") != target or not (WINDOW_HOURS[0] <= at.hour < WINDOW_HOURS[1]):
            continue
        if best is None or (at, p) > best[:2]:
            best = (at, p, j)
    return None if best is None else (best[1], best[2])


def score_index(doc: Mapping[str, Any]) -> dict[tuple[str, str, str], Mapping[str, Any]]:
    return {(r["market"], r["stock_id"], r["horizon"]): r for r in doc["rows"] if isinstance(r, dict)}


def _lines(snap: Mapping[str, Any]) -> list:
    v = snap.get("changed_market_lines")
    return v if isinstance(v, list) else []


def eligible(paths: Sequence[str], read: Callable[[str], Any], today: str = "") -> tuple[list[dict], list[dict]]:
    """回（可用日, 不計的日）。只看有沒有資料，不碰輸贏。"""
    dates = sorted(m.group(1) for p in paths if (m := SCORE_RE.match(p)))
    have = set(paths)
    days = []
    # 有試算快照、或就是期末日，卻沒有正式分數檔（只看已過去的日子；今天的正式卦晚上才有）
    want = {m.group(1) for p in paths if (m := SNAP_RE.match(p))} | ({END} if today >= FALLBACK else set())
    skipped = [{"date": d, "why": "正式分數缺檔"} for d in sorted(want - set(dates))
               if START <= d <= END and (today >= FALLBACK or d < (dates[-1] if dates else ""))]
    for i, d in enumerate(dates):
        if not START <= d <= END:
            continue
        got = pick_snapshot(paths, read, d)
        why = None
        if got is None:
            why = "沒有時窗內的試算快照"
        elif i == 0 or got[1].get("base_date") != dates[i - 1]:
            why = "快照的基底不是前一個交易日"
        else:
            try:
                s1, s0 = read(f"data/scores/{d}.json"), read(f"data/scores/{dates[i - 1]}.json")
                if not (got[1].get("params_sha") and got[1].get("params_sha") == s0.get("params_sha") == s1.get("params_sha")):
                    why = "參數指紋不同"
            except BAD:
                why = BAD_WHY
        if why:
            skipped.append({"date": d, "why": why})
            continue
        snap = got[1]
        nt = snap["night"] if isinstance(snap.get("night"), dict) else {}
        night_ok = nt.get("status") == "ok" and num(nt.get("oi_est")) is not None \
            and num(nt.get("oi_official_T")) is not None and 5 in _lines(snap)
        oi = f"runs/collect/{d}-daily.json.gz"
        a_why = None if night_ok else "夜盤未取得"
        if a_why is None and oi not in have:
            a_why = "缺當晚原料包"
        days.append({"date": d, "base": dates[i - 1], "snapshot": got[0], "oi_path": oi, "a_skip": a_why})
    return days, sorted(skipped, key=lambda x: x["date"])


def day_a(snap: Mapping[str, Any], f0: Mapping, f1: Mapping, oi_truth: float | None) -> dict[str, Any]:
    est, old = num(snap["night"]["oi_est"]), num(snap["night"]["oi_official_T"])
    if oi_truth is None:
        return {"skip": "當晚官方淨未平倉缺值"}
    en, eo = [], []
    for mk in MARKETS:
        for h in HORIZONS:
            t = r1(((snap["market"].get(f"{mk}|{h}") or {}).get("l") or [None] * 6)[4])
            a, b = (r1((f.get((mk, MARKET_ID, h)) or {}).get("line_5")) for f in (f0, f1))
            if None not in (t, a, b):
                en.append(abs(t - b))
                eo.append(abs(a - b))
    return {"oi_est": est, "oi_prev": old, "oi_truth": oi_truth, "win": closer(est, old, oi_truth),
            "err_new": abs(est - oi_truth), "err_old": abs(old - oi_truth), "l5_err_new": mean(en), "l5_err_old": mean(eo)}


def day_b(snap: Mapping[str, Any], f0: Mapping, f1: Mapping, h: str) -> dict[str, Any]:
    en, eo = [], []
    near = far = 0
    k6 = list(snap["stock_cols"]).index("l6")
    for sid, ent in snap["stocks"].items():
        if h not in ent:
            continue
        for mk in MARKETS:
            a, b = f0.get((mk, sid, h)), f1.get((mk, sid, h))
            if a is None or b is None:
                continue
            t, x, y = r1(ent[h][k6]), r1(a.get("line_6")), r1(b.get("line_6"))
            if None in (t, x, y):
                continue
            c = closer(t, x, y)
            near += c > 0
            far += c < 0
            en.append(abs(t - y))
            eo.append(abs(x - y))
    if len(en) < MIN_STOCKS:
        return {"skip": f"可比的檔只有 {len(en)}"}
    return {"n": len(en), "near": near, "far": far, "win": (near > far) - (near < far), "err_new": mean(en), "err_old": mean(eo)}


def line6_same(snap: Mapping[str, Any], f1: Mapping) -> bool | None:
    """大盤上爻是否與當晚正式相同（只核對、不判定）；沒換上爻的日子回 None。"""
    if 6 not in _lines(snap):
        return None
    return all(r1(snap["market"][k]["l"][5]) == r1((f1.get((k.split("|")[0], MARKET_ID, k.split("|")[1])) or {}).get("line_6"))
               for k in snap["market"])


def judge(rows: Sequence[Mapping[str, Any]], pairs: Sequence[tuple[str, str]]) -> dict[str, Any]:
    """`rows`＝有效日；`pairs`＝要嚴格變小的（試算誤差, 沿用誤差）欄名。"""
    w, l = sum(r["win"] > 0 for r in rows), sum(r["win"] < 0 for r in rows)
    n, errs, ok = w + l, {}, True
    for a, b in pairs:
        both = [(r[a], r[b]) for r in rows if r.get(a) is not None and r.get(b) is not None]
        x, y = mean([p[0] for p in both]), mean([p[1] for p in both])
        errs[a], errs[b] = x, y
        ok = ok and x is not None and x < y
    k = need(n)
    v = "insufficient" if n < MIN_DAYS else "pass" if w >= k and ok else "fail"
    return {"verdict": v, "days": len(rows), "n": n, "wins": w, "losses": l, "ties": len(rows) - n, "need": k,
            "errors_smaller": ok, "errors": errs}


def evaluate(days: Sequence[Mapping[str, Any]], read: Callable[[str], Any]) -> dict[str, Any]:
    got: list[dict[str, Any]] = []
    bad: list[dict[str, str]] = []
    for d in days:
        try:                                     # 整天算完才收，壞一處就整天不計（§39.2）
            snap = read(d["snapshot"])
            f0, f1 = (score_index(read(f"data/scores/{x}.json")) for x in (d["base"], d["date"]))
            one = {"a": {"skip": d["a_skip"]} if d["a_skip"] else day_a(snap, f0, f1, num(read(d["oi_path"]).get("foreign_net_oi"))),
                   **{h: day_b(snap, f0, f1, h) for h in HORIZONS}, "l6": line6_same(snap, f1)}
        except BAD:
            bad.append({"date": d["date"], "why": BAD_WHY})
            continue
        got.append({"date": d["date"], **one})

    def split(key: str) -> tuple[list[dict], list[dict]]:
        rows = [{"date": g["date"], **g[key]} for g in got]
        return [r for r in rows if "skip" not in r], [{"date": r["date"], "why": r["skip"]} for r in rows if "skip" in r]

    (a, a_skip), (b, b_skip) = split("a"), split(PRIMARY_HORIZON)
    extra = {h: split(h)[0] for h in HORIZONS if h != PRIMARY_HORIZON}
    return {"line5": {**judge(a, (("err_new", "err_old"), ("l5_err_new", "l5_err_old"))), "daily": a, "skipped": a_skip},
            "stock_line6": {**judge(b, (("err_new", "err_old"),)), "daily": b, "skipped": b_skip},
            "stock_line6_reference": {h: {k: v for k, v in judge(x, (("err_new", "err_old"),)).items() if k != "verdict"}
                                      for h, x in extra.items()},
            "market_line6_mismatch": [g["date"] for g in got if g["l6"] is False], "bad_days": bad}


def ready(score_dates: Sequence[str], today: str) -> bool:
    return END in score_dates or today >= FALLBACK


# ---------------------------------------------------------------- 報告

VERDICT_TXT = {"pass": "過關", "fail": "沒過", "insufficient": "天數不足，提請使用者裁定"}


def report(res: Mapping[str, Any]) -> str:
    out = [f"試算卦準確度驗證 {RULE}（docs/P4-PREVIEW.md §39）", f"產出 {res['generated_at']}；目標日 {START}～{END}，可用 {res['days_eligible']} 日", ""]
    for key, name in (("line5", "甲、五爻推算"), ("stock_line6", "乙、個股上爻（短線）")):
        r = res[key]
        out.append(f"{name}：{VERDICT_TXT[r['verdict']]}｜{r['n']} 天贏 {r['wins']} 天（要 {r['need']}；平手 {r['ties']}）｜平均誤差較小：{'是' if r['errors_smaller'] else '否'}")
        out += [f"  {k} = {v:.3f}" if v is not None else f"  {k} = 無" for k, v in r["errors"].items()]
        out += [f"  不計 {x['date']}：{x['why']}" for x in r["skipped"]]
    for h, r in res["stock_line6_reference"].items():
        out.append(f"（參考）個股上爻 {h}：{r['n']} 天贏 {r['wins']} 天")
    out.append(f"大盤上爻與當晚正式不同的日子：{'、'.join(res['market_line6_mismatch']) or '無'}")
    out += [f"整天不計 {x['date']}：{x['why']}" for x in res["skipped"]]
    out.append("過關只代表比沿用昨晚的卦接近當晚的正式卦，不代表能預測漲跌。")
    return "\n".join(out) + "\n"


def write(root: Path, res: Mapping[str, Any]) -> None:
    d = root / OUT_DIR
    d.mkdir(parents=True, exist_ok=True)
    for name, txt in (("report.txt", report(res)),
                      ("result.json", json.dumps(res, ensure_ascii=False, sort_keys=True, indent=1, allow_nan=False) + "\n")):
        t = d / (name + ".tmp")
        t.write_text(txt, encoding="utf-8")
        os.replace(t, d / name)       # result.json 最後落地：它存在＝已判過


def main(argv: list[str] | None = None, *, now: dt.datetime | None = None) -> int:
    ap = argparse.ArgumentParser(description="試算卦準確度驗證（docs/P4-PREVIEW.md §39）")
    ap.add_argument("--root", default=".")
    ap.add_argument("--check", action="store_true", help="只列天數與缺漏原因，不算輸贏、不寫檔")
    a = ap.parse_args(argv)
    root = Path(a.root).resolve()
    now = now or dt.datetime.now(TPE)
    try:
        if not a.check and (root / OUT_DIR / "result.json").exists():
            print("[trial_verify] 已判過（runs/trial_verify/result.json 存在）：不再計算")
            return 0
        fv = FirstVersions(root)
        cache: dict[str, Any] = {}

        def read(p: str) -> Any:
            if p.startswith("data/scores/"):         # 相鄰兩日會重複用到；只留最近幾份
                if p not in cache:
                    if len(cache) > 3:
                        cache.pop(next(iter(cache)))
                    cache[p] = fv.read(p)
                return cache[p]
            return fv.read(p)

        today = now.astimezone(TPE).date().isoformat()
        days, skipped = eligible(fv.paths(), read, today)
        ok = ready([m.group(1) for p in fv.paths() if (m := SCORE_RE.match(p))], today)
        print(f"[trial_verify] 可用 {len(days)} 日（其中五爻推算 {sum(d['a_skip'] is None for d in days)} 日）；不計 {len(skipped)} 日")
        for x in skipped + [{"date": d["date"], "why": "五爻：" + d["a_skip"]} for d in days if d["a_skip"]]:
            print(f"  {x['date']} {x['why']}")
        if a.check or not ok:
            if not ok:
                print(f"[trial_verify] {END} 的正式分數還沒進來 → 還不能判，不計算輸贏")
            return 0
        res = {"schema": SCHEMA, "rule": RULE, "start": START, "end": END, "generated_at": now.astimezone(TPE).isoformat(timespec="seconds"),
               "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), "days_eligible": len(days),
               **evaluate(days, read)}
        bad = res.pop("bad_days")
        res["days_eligible"] -= len(bad)
        res["skipped"] = sorted(skipped + bad, key=lambda x: x["date"])
        write(root, res)
        print(report(res))
        return 0
    except (VerifyError, KeyError, TypeError, ValueError, AttributeError, IndexError, OSError) as e:
        print(f"[trial_verify] 中止（未寫結果）：{type(e).__name__}: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
