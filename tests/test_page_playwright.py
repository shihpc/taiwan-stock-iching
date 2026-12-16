"""`index.html` 頁面 DOM 接線層的自動守門（Playwright；docs/P4-PREVIEW.md §10「怎麼驗 2」①–⑧＋§9 核心情境回歸）。

- playwright（Python 套件）或 Chromium 不可用時整個模組 `pytest.skip`（CI 沒裝就跳過、不假綠也不紅）。
- 本機 `http.server` 從 repo 根服務 `index.html`／`data/hexagram_text.json`（repo 內檔案），`latest.json`／`timeline.json`／
  `api.github.com` 全部由 `page.route` 餵測試內建構的 fixture——**不依賴網路**、不依賴 `data/web/` 現況。
- fixture 手算值（§10 G4 ⑤）：short 4 檔＝乾為天 1（排名池 1）＋坤為地 1（0）＋澤天夬 1（1）＋未定 1（1）；
  swing 3 檔（3008 無 swing）＝火天大有 2（2）＋乾為天 1（0）；mid 4 檔＝雷天大壯 3（3）＋未定 1（0）。
- 沙箱慣例：Chromium 在 `/opt/pw-browsers` 時自動帶 `PLAYWRIGHT_BROWSERS_PATH`（環境已設則不動）。
- §11「我的持股」（唯讀 `pm_holdings`）：`Page(init_script=…)` 在 goto 前注入 localStorage 與 Storage 寫入 spy；
  `Page.reqs` 收集全部請求（URL／headers／post_data）供「持股代號不進任何網路請求」斷言。
"""
from __future__ import annotations

import copy
import functools
import http.server
import json
import os
import re
import socket
import threading
import urllib.parse
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if "PLAYWRIGHT_BROWSERS_PATH" not in os.environ and Path("/opt/pw-browsers").is_dir():
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = "/opt/pw-browsers"

try:
    import playwright.sync_api as pw_api
except ImportError:   # 套件缺／壞都略過（不用 importorskip 的 exc_type：requirements-dev 只要求 pytest>=8，8.2 前沒有該參數）
    pytest.skip("playwright 未安裝，略過頁面 DOM 測試", allow_module_level=True)

SPEC64 = json.loads((ROOT / "spec" / "hexagrams64.json").read_text(encoding="utf-8"))
HXTEXT = {h["king_wen"]: h for h in json.loads((ROOT / "data" / "hexagram_text.json").read_text(encoding="utf-8"))["hexagrams"]}
NAME = {x["king_wen"]: x["name"] for x in SPEC64}
BITS = {x["king_wen"]: "".join(str(b) for b in x["lines_bottom_up"]) for x in SPEC64}
A, B = "c7385e78cb9f", "8ca174ee8bc7"
MV_OFF = "今日與前一日模型版本不同，不比較動爻。"
CAL_T = "部分參數已校準"          # PR-74c 版面整理（§12.9）後的精簡校準句；兩態完整說明在 #disc「詳細說明」
CAL_F = "參數未校準"
# 裁定 #74 PR-74c（docs/P4-PREVIEW.md §12.9）＋使用者 2026-10-10「非資訊性資料都可以隱藏」：#disc 常駐只留單行最低限度 DISC_REST；
# 其餘要素（不依卦象吉凶排名／回測結果／保留段未驗證／陰陽定義／校準句 #calTxt）在預設收合的「說明」details 內（DISC_MORE）。
# 原「未經回測驗證」「不建吉凶排名」已移除（DISC_GONE）
DISC_REST = ["非買賣訊號", "AI 研判、非保證"]   # 「預覽版」P4 驗收後拿掉（裁定 #76 Q7）
DISC_GONE = ["未經回測驗證", "不建吉凶排名"]
DISC_MORE = ["本站不依卦象吉凶排名",
             "驗證段短線未通過門檻、波段與中期證據不足（訓練段短線與波段亦未通過），保留段未驗證；目前沒有任何期間通過預先登錄的判定門檻",
             "本站把個股與大盤的量化狀態對應到 64 卦六爻",
             "陰陽不是買賣指令；爻態只是量化狀態的描述（陽＝較有利上漲、陰＝支撐不足或偏弱、未定＝資料不足）",
             "「部分參數已校準」指部分參數已依訓練段校準、其餘仍為未校準的起點值；尚未校準的參數在校準後數字會變"]
# §6 S2-5 ＋ §8 #53：說明文字不得出現（古文欄 .classic／.gloss 與免責卡 #disc 除外；轉弱／轉強只准在動爻句）
FORBID = ["機率", "勝率", "看多", "看空", "買進", "賣出", "多頭", "空頭", "吉", "凶", "趨勢反轉", "亢龍有悔",
          "上行", "回撤", "衍生品", "期貨選擇權"]
# 精確片語白名單（使用者 2026-10-11 裁示：「借券賣出餘額」是正式名稱、不得改寫成「借券餘額」）：掃描前只拿掉完整片語，「賣出」本身仍是禁用字
FORBID_OK = ["借券賣出餘額"]


def scrub_ok(text: str) -> str:
    for ph in FORBID_OK:
        text = text.replace(ph, "\0")
    return text


DATES = [f"2026-09-{d:02d}" for d in (1, 2, 3, 4, 5, 8, 9, 10, 11, 12, 15, 16, 17, 18, 19, 22, 23, 24, 25, 26)]
N = len(DATES)
LAST = DATES[-1]


def entry(kw, st=None, **kw_):
    """一筆期間物件；kw None＝正式卦待補（lf null、暫定卦 43 澤天夬）。"""
    if kw is None:
        e = {"kw": None, "name": None, "kwp": 43, "namep": NAME[43], "lf": None, "lp": BITS[43], "st": "yyyyy-"}
    else:
        st = st or "".join("y" if c == "1" else "n" for c in BITS[kw])
        e = {"kw": kw, "name": NAME[kw], "kwp": kw, "namep": NAME[kw], "lf": BITS[kw], "lp": BITS[kw], "st": st}
    e.update({"sk": "0,0,0,0,0,0", "l": [70, 70, 70, 70, 70, 70], "unk": [0, 0, 0, 0, 0, 0], "cov": "full"})
    e.update(kw_)
    return e


def base_latest():
    return {
        "schema": 1, "date": LAST, "data_version": "dv-test", "params_sha": B, "text_version": "0.2", "calibrated": False,
        "generated_from": "test", "n_rows": 11,
        "model_version": {"twse": ["p2-score-engine-2.01697576a7b0"], "tpex": ["p2-score-engine-2.83b5c5dfdb23"]},
        "names": {"2330": ["台積電", "半導體業"], "2317": ["鴻海", "其他電子業"], "1101": ["台泥", "水泥工業"], "3008": ["大立光", "光電業"]},
        "market": {"twse|short": entry(13, "ynyyyy"), "twse|swing": entry(49), "twse|mid": entry(42),
                   "tpex|short": entry(9), "tpex|swing": entry(63), "tpex|mid": entry(37)},
        "stocks": {
            "2330": {"market": "twse", "in_rank_pool": 1, "short": entry(1, bs=53.4, ti=61.8, to=53.0), "swing": entry(14), "mid": entry(34)},
            "2317": {"market": "twse", "in_rank_pool": 0, "short": entry(2), "swing": entry(1), "mid": entry(None)},
            "1101": {"market": "twse", "in_rank_pool": 1, "short": entry(None), "swing": entry(14), "mid": entry(34)},
            "3008": {"market": "twse", "in_rank_pool": 1, "short": entry(43, "yyyyyn"), "mid": entry(34)},
        },
    }


def base_timeline():
    ser = {}
    for code, s in base_latest()["stocks"].items():
        for h in ("short", "swing", "mid"):
            e = s.get(h)
            ser[f"{code}|{h}"] = [[e["kw"], e["st"]] if e else None for _ in range(N)]
    for k, e in base_latest()["market"].items():
        ser[k] = [[e["kw"], e["st"]] for _ in range(N)]
    # 2330|short：換卦 @D[5]／D[6]、@D[10]／D[11]；最後一日 43→1 換卦＋上爻 陰→陽（動爻）——同 §9 驗收腳本
    s = ser["2330|short"]
    s[5] = [14, "yyyyyy"]
    s[10] = [34, "yyyyyy"]
    s[N - 2] = [43, "yyyyyn"]
    ser["twse|short"][N - 2] = [1, "yyyyyy"]           # 前一日乾為天 → 今日天火同人：二爻 陽→陰（動爻）
    return {"schema": 1, "dates": list(DATES), "ps": [B] * N, "series": ser}


def scen(name):
    L, T = base_latest(), base_timeline()
    if name == "1_none":
        pass
    elif name == "2_mid":
        T["ps"] = [A] * 10 + [B] * (N - 10)
    elif name == "3_today":
        T["ps"] = [A] * (N - 1) + [B]
    elif name == "4_old":
        T.pop("ps"); L.pop("model_version"); L["params_sha"] = A
    elif name == "6_inject":
        X = '<img src=x onerror="window.__xss=1">'
        T["ps"] = [A] * 10 + [X] * (N - 10); L["params_sha"] = X
        L["model_version"] = {"twse": [X, "p2"], "tpex": [X]}
        L["names"]["2330"] = [X, X]
        L["stocks"]["3008"]["short"]["name"] = L["stocks"]["3008"]["short"]["namep"] = X   # KW_NAME[43] 由 latest 收集（name 與 namep）→ 今日卦分布卦名欄
    return L, T


HOLIDAYS = json.loads((ROOT / "tests" / "fixtures" / "twse_holidays_2026.json").read_text(encoding="utf-8"))


def status_doc(date, status="ok", **kw):
    """P4-S status.json fixture（形狀同 scripts/build_status.py）。"""
    d = {"schema": 1, "generated_at": "2026-09-26T23:40:00+08:00", "date": date, "status": status,
         "run": {"result": "ok", "upto": date, "last_date": date, "remaining": [], "n_remaining": 0}, "waiting": None,
         "scores_date": date, "products": {"web": True, "ind": True},
         "checks": {"series_gaps": None, "short_sale": None, "index_missing": [], "official_errors": []},
         "degraded": [], "note": "正常"}
    d.update(kw)
    return d


EV_COLS = ["id", "d", "t", "s", "c", "f", "m", "v", "b"]
EV_MK_COLS = ["d", "sid", "n", "mk", "t", "s", "c", "m", "in"]
EV_WIN = ["2026-08-26", LAST]


def ev_empty(key, date):
    """P4-E1 分片 fixture（形狀同 scripts/build_events_web.py）：無公告的空片／空 market。"""
    head = {"schema": 1, "date": date, "events_upto": date, "window": list(EV_WIN)}
    if key == "market":
        return {**head, "cols": EV_MK_COLS, "from": None, "to": None, "days": [], "rows": [], "counts": {}, "n": {"events": 0, "site": 0, "not_site": 0, "no_active": 0}}
    return {**head, "cols": EV_COLS, "stocks": {}}


def k_empty(key, date):
    """P4-K 分片 fixture（形狀同 scripts/build_kline.py）：與 L 同日、無任何序列的空片／空 market（畫面＝「此代號無日 K 資料」）。"""
    head = {"schema": 1, "date": date, "dates": [date], "cols": ["o", "h", "l", "c", "v"], "price_basis": "raw", "ma": [20, 60]}
    if key == "market":
        return {**head, "unit": {"v": "億元"}, "idx": {}}
    return {**head, "unit": {"v": "張"}, "stocks": {}}


def k_shard(date, ser, key="23", n=3):
    """P4-K 分片 fixture：dates＝n 個合成日（末日＝date），ser＝{代號或 twse/tpex: {k, m20, m60, x}}。"""
    dates = [f"2026-09-{d:02d}" for d in range(1, n)] + [date]
    head = {"schema": 1, "date": date, "dates": dates, "cols": ["o", "h", "l", "c", "v"], "price_basis": "raw", "ma": [20, 60]}
    if key == "market":
        return {**head, "unit": {"v": "億元"}, "idx": ser}
    return {**head, "unit": {"v": "張"}, "stocks": ser}


def lim_doc(date, stocks=None, fail=()):
    """P4-E2 lim.json fixture：各類×兩市場皆已查核（fail 內的 "cat|mk" 標為未查核）。"""
    cats = ("margin", "notice", "disposal", "term", "halt", "altered")
    ck = {f"{c}|{m}": f"{c}|{m}" not in fail for c in cats for m in ("twse", "tpex")}
    return {"schema": 1, "date": date, "checked": ck, "at": {}, "n10_snaps": 10, "n10_window": 10, "stocks": stocks or {}}


def pick_doc(L, date=None, mode="rank", state="S4", undet=(), rows=None):
    """P4-L3 pick.json fixture：以 L 的個股為排名（做多依代號序給遞減分數、做空反向）；undet 內的 "mk|h" 區塊為未判定。"""
    codes = sorted((L or {}).get("stocks", {})) if isinstance(L, dict) else []
    blocks = {}
    for mk in ("twse", "tpex"):
        mc = [c for c in codes if L["stocks"][c].get("market") == mk]
        for h in ("short", "swing", "mid"):
            key = f"{mk}|{h}"
            u = key in undet
            lg = [] if u else [{"r": i + 1, "id": c, "s": 80.0 - i, "g": "ABCD"[i % 4], "vi": ["gap"] if i % 4 else [],
                                "lq": 0 if i == 1 else 1, "rm": ["halt"] if i == 2 else [], "rs": [], "tg": ["notice"] if i == 3 else [],
                                "lu": 0, "ev": ["report"] if i == 0 else []} for i, c in enumerate(mc[:30])]
            sh = [] if u else [{"r": i + 1, "id": c, "s": 70.0 - i, "raw": 75.0 - i, "g": "B", "vi": ["chase_na"] if i == 0 else [],
                                "lq": 1, "rm": ["noc"] if i == 1 else [], "rs": ["dn"] if i == 2 else [], "tg": [], "lu": 0, "ev": [],
                                "d": {"D1": "hit" if i == 0 else "no", "D2": "unchecked", "D3": "miss" if i == 3 else "no"}}
                               for i, c in enumerate(list(reversed(mc))[:30])]
            if rows is not None and key == "twse|short":
                lg, sh = rows.get("long", lg), rows.get("short", sh)
            blocks[key] = {"basic_state": "undetermined" if u else state, "data_insufficient": False,
                           "shift_deciles": {"long": 1.0, "short": 1.5}, "quota_multiplier": {"long": 0.5, "short": 0.375},
                           "n0": {"long": 5, "short": 20}, "n": {"long": 2, "short": 7}, "threshold": {"long": None, "short": None},
                           "n_pool": len(mc), "reason": "basic_state_undetermined" if u else None, "long": lg, "short": sh}
    return {"schema": 1, "date": date or (L or {}).get("date"), "mode": mode, "params_sha": "x", "model_version": {},
            "t0": {"status": "absent", "version": None}, "lim": {"date": date or (L or {}).get("date"), "date_ok": True},
            "d2": {"status": "no_fetch", "n_checked": 0}, "ev_ok": True, "missing_bundles": [], "v_p80": {}, "top": 30, "blocks": blocks}


TRIAL_T2 = "2026-09-28"   # LAST（09-26）之後的下一交易日


def _flip(bits, k):
    return bits[:k - 1] + ("0" if bits[k - 1] == "1" else "1") + bits[k:]


def trial_doc(L, base=None, target=TRIAL_T2, changed=(5, 6), night_ok=True, **kw):
    """#77 T3 trial.json fixture：以 L 的正式卦為基底，大盤五爻 70→40、上爻 70→47（短線五爻翻爻），個股上爻 70→55。"""
    kw_of = {v: k for k, v in BITS.items()}
    mk = {}
    for key, e in L["market"].items():
        l = list(e["l"]); l[4] = 40.0 if 5 in changed else l[4]; l[5] = 47.0 if 6 in changed else l[5]
        lf = _flip(e["lf"], 5) if (key.endswith("short") and 5 in changed and e.get("lf")) else e.get("lf")
        k = kw_of.get(lf) if lf else None
        mk[key] = {"kw": k, "name": NAME.get(k), "kwp": k, "namep": NAME.get(k), "lf": lf, "lp": lf, "l": l, "bs": 30.0,
                   "flip": [5] if lf != e.get("lf") else [], "us_asof": "2026-09-25"}
    st = {}
    for code, s_ in L["stocks"].items():
        st[code] = {h: [55.0, 50.0, e["kw"], e["kwp"], e["lf"], e["lp"]] for h, e in s_.items() if h in ("short", "swing", "mid") and e}
    doc = {"schema": 1, "status": "ok", "base_date": base or L["date"], "target_date": target, "band": "0815",
           "generated_at": f"{target}T08:15:30+08:00", "holidays_loaded": True, "params_sha": L["params_sha"],
           "model_version": L.get("model_version"), "changed_market_lines": list(changed),
           "night": ({"status": "ok", "query_date": target, "net": 1365, "long": 26142, "short": 24777, "raw_sha256": "abc",
                      "oi_official_T": -92241.0, "oi_est": -90876.0} if night_ok else
                     {"status": "no_data", "query_date": target, "oi_official_T": -92241.0, "oi_est": None}),
           "us": {"window_last": "2026-09-24", "asof_formal": "2026-09-24", "asof_trial": "2026-09-25" if 6 in changed else "2026-09-24",
                  "status": "ok", "rows_added": ["2026-09-25"] if 6 in changed else []},
           "market": mk, "stock_cols": ["l6", "bs", "kw", "kwp", "lf", "lp"], "stocks": st}
    doc.update(kw)
    return doc


# ---------- 基礎設施 ----------
@pytest.fixture(scope="module")
def server():
    sock = socket.socket(); sock.bind(("127.0.0.1", 0)); port = sock.getsockname()[1]; sock.close()

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a, **k):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), functools.partial(Quiet, directory=str(ROOT)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{port}/index.html"
    srv.shutdown()


@pytest.fixture(scope="module")
def browser():
    with pw_api.sync_playwright() as p:
        b = None
        try:
            b = p.chromium.launch()
        except Exception as e1:  # noqa: BLE001 — 版本不合時退而找 PLAYWRIGHT_BROWSERS_PATH 下任一 chromium；都沒有就 skip
            root = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH", ""))
            exes = sorted(root.glob("chromium-*/chrome-linux/chrome")) if root.is_dir() else []
            for exe in reversed(exes):
                try:
                    b = p.chromium.launch(executable_path=str(exe)); break
                except Exception:  # noqa: BLE001
                    continue
            if b is None:
                pytest.skip(f"Chromium 不可用：{str(e1).splitlines()[0][:200]}")
        yield b
        b.close()


class Page:
    def __init__(self, ctx, base, L, T, hash_="", latest_status=200, HX=None, init_script=None, ind=None, html=None,
                 status="auto", cal="fixture", clock=None, ev=None, k=None, lim=None, trial=None, pick=None):
        self.errs = []
        self.reqs = []   # (url, headers dict, post_data or None)
        self.pg = ctx.new_page()
        self.pg.on("pageerror", lambda e: self.errs.append("pageerror " + str(e)))
        self.pg.on("console", lambda m: self.errs.append("console " + m.text) if m.type == "error" else None)
        self.pg.on("request", lambda r: self.reqs.append((r.url, dict(r.headers), r.post_data)))
        if init_script:   # goto 前注入（每次導覽都會先跑）：§11 用來寫 localStorage fixture 與裝 Storage 寫入 spy
            self.pg.add_init_script(init_script)
        self.pg.route("https://api.github.com/**", lambda r: r.fulfill(status=200, content_type="application/json",
                      body=json.dumps({"sha": "abcdef1234567", "commit": {"committer": {"date": "2026-09-26T00:00:00Z"}}})))
        self.pg.route("**/data/web/latest.json*", lambda r: r.fulfill(status=latest_status, content_type="application/json",
                      body=json.dumps(L, ensure_ascii=False) if latest_status == 200 else "nope"))
        self.pg.route("**/data/web/timeline.json*", lambda r: r.fulfill(status=200, content_type="application/json",
                      body=json.dumps(T, ensure_ascii=False)))
        # 本爻依據分片（裁定 #75 PR-75d）：ind=None（既有測試）→ 一律回 200 "{}"（形狀不符＝靜默不顯示依據，不留 404 console error、
        # 不依賴 data/web/ind 現況）；ind=dict → 依檔名（"23"／"market"）回 fixture，表內沒有的回 404；ind="real" → 不攔、走 http.server 真檔
        self.ind_reqs = []
        if ind != "real":
            _ind = ind

            def _ind_route(route):
                key = urllib.parse.urlsplit(route.request.url).path.rsplit("/", 1)[-1].removesuffix(".json")
                self.ind_reqs.append(key)
                if _ind is None:
                    return route.fulfill(status=200, content_type="application/json", body="{}")
                if key in _ind:
                    body = _ind[key] if isinstance(_ind[key], str) else json.dumps(_ind[key], ensure_ascii=False)
                    return route.fulfill(status=200, content_type="application/json", body=body)
                return route.fulfill(status=404, content_type="text/plain", body="nope")
            self.pg.route("**/data/web/ind/*", _ind_route)
        # P4-E1（§17）：公告事件分片 data/web/ev/*。ev=None（既有測試）→ 與 L 同日的空片／空 market（不依賴 data/web/ev 現況、不留 404）；
        # ev=dict → 依檔名（"23"／"market"）回 fixture（str 原樣），表內沒有的回 404；ev="real" → 不攔
        self.ev_reqs = []
        if ev != "real":
            _ev = ev

            def _ev_route(route):
                key = urllib.parse.urlsplit(route.request.url).path.rsplit("/", 1)[-1].removesuffix(".json")
                self.ev_reqs.append(key)
                if _ev is None:
                    return route.fulfill(status=200, content_type="application/json",
                                         body=json.dumps(ev_empty(key, L.get("date") if isinstance(L, dict) else None)))
                if key in _ev:
                    body = _ev[key] if isinstance(_ev[key], str) else json.dumps(_ev[key], ensure_ascii=False)
                    return route.fulfill(status=200, content_type="application/json", body=body)
                return route.fulfill(status=404, content_type="text/plain", body="nope")
            self.pg.route("**/data/web/ev/*", _ev_route)
        # P4-K（§19）：日 K 分片 data/web/k/*。k=None（既有測試）→ 與 L 同日的空片（不依賴 data/web/k 現況、不留 404）；
        # k=dict → 依檔名（"23"／"market"）回 fixture（str 原樣），表內沒有的回 404；k="real" → 不攔
        self.k_reqs = []
        if k != "real":
            _k = k

            def _k_route(route):
                key = urllib.parse.urlsplit(route.request.url).path.rsplit("/", 1)[-1].removesuffix(".json")
                self.k_reqs.append(key)
                if _k is None:
                    return route.fulfill(status=200, content_type="application/json",
                                         body=json.dumps(k_empty(key, L.get("date") if isinstance(L, dict) else None)))
                if key in _k:
                    body = _k[key] if isinstance(_k[key], str) else json.dumps(_k[key], ensure_ascii=False)
                    return route.fulfill(status=200, content_type="application/json", body=body)
                return route.fulfill(status=404, content_type="text/plain", body="nope")
            self.pg.route("**/data/web/k/*", _k_route)
        # P4-E2（§20）：交易限制旗標 data/web/lim.json。lim=None（既有測試）→ 與 L 同日、各類皆已查核、無旗標；
        # lim=dict／str → 原樣回；lim=int → 該 HTTP 狀態碼；lim="real" → 不攔
        self.lim_reqs = []
        if lim != "real":
            _lim = lim

            def _lim_route(route):
                self.lim_reqs.append(route.request.url)
                v = _lim if _lim is not None else lim_doc(L.get("date") if isinstance(L, dict) else None)
                if isinstance(v, int):
                    return route.fulfill(status=v, content_type="text/plain", body="nope")
                return route.fulfill(status=200, content_type="application/json",
                                     body=v if isinstance(v, str) else json.dumps(v, ensure_ascii=False))
            self.pg.route("**/data/web/lim.json*", _lim_route)
        # #77 T3（§23）：試算卦 data/web/trial.json。trial=None（既有測試）→ base_date 早於 L 的過期檔（整塊不顯示，不依賴 data/web 現況）；
        # trial=dict／str → 原樣回；trial=int → 該 HTTP 狀態碼；trial="real" → 不攔
        self.trial_reqs = []
        if trial != "real":
            _trial = trial

            def _trial_route(route):
                self.trial_reqs.append(route.request.url)
                v = _trial if _trial is not None else (trial_doc(L, base="2026-01-02") if isinstance(L, dict) and L.get("market") else "{}")
                if isinstance(v, int):
                    return route.fulfill(status=v, content_type="text/plain", body="nope")
                return route.fulfill(status=200, content_type="application/json",
                                     body=v if isinstance(v, str) else json.dumps(v, ensure_ascii=False))
            self.pg.route("**/data/web/trial.json*", _trial_route)
        # P4-L3（§26）：選多空 data/web/pick.json。pick=None（既有測試）→ 與 L 同日的排名版 fixture；dict／str → 原樣回；
        # int → 該 HTTP 狀態碼；"real" → 不攔
        self.pick_reqs = []
        if pick != "real":
            _pick = pick

            def _pick_route(route):
                self.pick_reqs.append(route.request.url)
                v = _pick if _pick is not None else (pick_doc(L) if isinstance(L, dict) and L.get("stocks") else "{}")
                if isinstance(v, int):
                    return route.fulfill(status=v, content_type="text/plain", body="nope")
                return route.fulfill(status=200, content_type="application/json",
                                     body=v if isinstance(v, str) else json.dumps(v, ensure_ascii=False))
            self.pg.route("**/data/web/pick.json*", _pick_route)
        # P4-S（§15）：status.json 與家族休市行事曆一律攔（不依賴 data/web 現況、不留 404 console error）。
        # status="auto"→與 L 同日的 ok 狀態；dict→該 JSON；str→原樣 body；int→該 HTTP 狀態碼。cal 同理（"fixture"＝tests/fixtures 快照）
        self.status_reqs = []

        def _body_route(spec, auto):
            def h(route):
                self.status_reqs.append(route.request.url)
                v = auto() if spec in ("auto", "fixture") else spec
                if isinstance(v, int):
                    return route.fulfill(status=v, content_type="text/plain", body="nope")
                return route.fulfill(status=200, content_type="application/json",
                                     body=v if isinstance(v, str) else json.dumps(v, ensure_ascii=False))
            return h
        self.pg.route("**/data/web/status.json*", _body_route(status, lambda: status_doc(L.get("date") if isinstance(L, dict) else None)))
        self.pg.route("**/taiwan-flow-live-v2/data/twse_holidays.json*", _body_route(cal, lambda: HOLIDAYS))
        if html is not None:   # 突變測試（PR-75d）：goto 前改餵改寫過的 index.html
            self.pg.route("**/index.html*", lambda r: r.fulfill(status=200, content_type="text/html; charset=utf-8", body=html))
        if HX is not None:   # 預設從 http.server 讀 repo 內真檔；注入測試才餵污染版
            self.pg.route("**/data/hexagram_text.json*", lambda r: r.fulfill(status=200, content_type="application/json",
                          body=json.dumps(HX, ensure_ascii=False)))
        if clock is not None:   # P4-S：固定台北時鐘（只凍 Date，計時器照走）
            self.pg.clock.set_fixed_time(clock)
        self.pg.goto(base + hash_)

    def wait_guide(self):
        # 格／清單由一次 innerHTML 寫入，第一個 .gcell 出現即整批在；不用 wait_for_function（其字串 predicate 走 eval，被本頁 CSP 擋）
        self.pg.wait_for_selector(".gcell[data-kw], #glist", timeout=10000)
        self.pg.wait_for_timeout(150)
        return self

    def wait_card(self):
        self.pg.wait_for_selector("#main .card .chg", timeout=10000)
        self.pg.wait_for_timeout(150)
        return self

    def wait_hold(self):
        # 持股區在首次 render 就有；timeline／hexagram_text 載完會再 render 一次（route 餵本機 fixture，毫秒級），多等一拍再操作
        self.pg.wait_for_selector("#hold", timeout=10000)
        self.pg.wait_for_timeout(400)
        return self

    def text(self, sel="body"):
        return self.pg.inner_text(sel)

    def ev(self, js, arg=None):
        return self.pg.evaluate(js, arg)

    def close(self):
        self.pg.close()


@pytest.fixture
def ctx(browser):
    c = browser.new_context(viewport={"width": 1280, "height": 900})
    yield c
    c.close()


def forbid_hits(p: Page):
    """規則欄／其餘畫面的禁用字命中：去掉動爻句（.expl p.mv）、古文欄（.classic／.gloss）、免責卡（#disc）後掃描。"""
    rest = p.text("body")
    for line in p.ev("[...document.querySelectorAll('.expl p.mv')].map(p=>p.innerText).join('\\n')").split("\n"):
        if line:
            rest = rest.replace(line, "")
    for c in p.ev("[...document.querySelectorAll('.classic,.gloss')].map(p=>p.innerText)"):
        rest = rest.replace(c, "")
    rest = scrub_ok(rest.replace(p.text("#disc"), ""))
    return [w for w in FORBID + ["轉弱", "轉強"] if w in rest]


def hex_page_expected(kw):
    """卦頁應逐字出現的字串：卦名、卦辭、六爻爻題＋爻辭、白話摘義、乾坤的用九／用六。"""
    hx = HXTEXT[kw]
    out = [hx["name"], hx["judgment"], hx["gloss_judgment"]]
    for ln, gl in zip(hx["lines"], hx["gloss_lines"]):
        out += [ln["title"], ln["text"], gl]
    if hx["extra"]:
        out += [hx["extra"]["title"], hx["extra"]["text"]]
    return out


# ---------- §10 懂卦理 ----------
def test_guide_tab_grid_and_hex_pages(server, ctx):
    """怎麼驗 2 ①②⑦：tab 出現、切換正常；64 格全在、列＝上卦欄＝下卦；點第 1／2／32／63／64 格內容與 hexagram_text.json 逐字相同；
    卦頁零本站分數（bs 值）、零個股代號；console／pageerror 零。"""
    L, T = scen("1_none")
    p = Page(ctx, server, L, T).wait_card()
    tabs = p.ev("[...document.querySelectorAll('#tabs .tab')].map(t=>[t.dataset.tab, t.innerText])")
    assert tabs == [["market", "觀大勢"], ["stock", "診個股"], ["guide", "懂卦理"], ["rank", "總分排序"], ["pick", "選多空"], ["screen", "條件篩選"]]
    p.pg.click('#tabs .tab[data-tab="guide"]'); p.wait_guide()
    assert p.ev("document.querySelector('#tabs .tab.active').dataset.tab") == "guide"
    assert p.ev("location.hash") == "#tab=guide"
    cells = p.ev("[...document.querySelectorAll('.gcell[data-kw]')].map(c=>[Number(c.dataset.kw), c.querySelector('.gn').innerText])")
    assert len(cells) == 64 and sorted(k for k, _ in cells) == list(range(1, 65))
    assert all(NAME[k] == n for k, n in cells)
    # 格順序＝列上卦、欄下卦，兩軸皆 乾兌離震巽坎艮坤：(乾,乾)=1、(坤,坤)=2、(震,巽)=32、(坎,離)=63、(離,坎)=64
    order = [k for k, _ in cells]
    tri = ["乾", "兌", "離", "震", "巽", "坎", "艮", "坤"]
    at = lambda up, lo: order[tri.index(up) * 8 + tri.index(lo)]  # noqa: E731
    assert (at("乾", "乾"), at("坤", "坤"), at("震", "巽"), at("坎", "離"), at("離", "坎")) == (1, 2, 32, 63, 64)
    heads = p.ev("[...document.querySelectorAll('.hexgrid .gh')].map(e=>e.innerText)")
    assert heads == ["上＼下"] + tri + tri
    for kw in (1, 2, 32, 63, 64):
        p.pg.click(f'.gcell[data-kw="{kw}"]'); p.pg.wait_for_selector("#ghex", timeout=5000)
        t = p.text("#ghex")
        missing = [s for s in hex_page_expected(kw) if s not in t]
        assert not missing, (kw, missing)
        assert p.ev("document.querySelector('#ghex h2').innerText") == f"{NAME[kw]}第 {kw} 卦"
        assert p.ev("[...document.querySelectorAll('#ghex .hexfig .yao')].map(y=>y.classList.contains('yang')?'1':'0').join('')") == BITS[kw]
        assert p.ev("location.hash") == f"#tab=guide&kw={kw}"
        assert p.ev("document.querySelector('.gcell.sel').dataset.kw") == str(kw)
        assert "53.4" not in t and "2330" not in t and "台積電" not in t
        assert ("用九" in t) == (kw == 1) and ("用六" in t) == (kw == 2)
    # 回到觀大勢再回來：選中的卦保留、hash 一致
    p.pg.click('#tabs .tab[data-tab="market"]'); p.wait_card()
    assert p.ev("location.hash") == ""
    p.pg.click('#tabs .tab[data-tab="guide"]'); p.wait_guide()
    assert p.ev("location.hash") == "#tab=guide&kw=64" and p.text("#ghex h2") == "火水未濟第 64 卦"
    assert not p.errs, p.errs
    p.close()


def test_guide_list_filter(server, ctx):
    """怎麼驗 2 ③：卦序清單可依卦名／卦序過濾。「乾」的命中數＝hexagram_text.json 卦名含「乾」的卦數（資料實查 1：乾為天）；
    「3」＝卦序 3（水雷屯）1 筆；空字串 64 筆；點列開該卦。"""
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, "#tab=guide").wait_guide()
    p.pg.click('.chip.gview[data-v="list"]'); p.pg.wait_for_selector("#glist .glrow", timeout=5000)
    assert p.ev("document.querySelectorAll('#glist .glrow[data-kw]').length") == 64
    exp_qian = sorted(k for k, n in NAME.items() if "乾" in n)
    p.pg.fill("#gq", "乾"); p.pg.wait_for_timeout(100)
    rows = p.ev("[...document.querySelectorAll('#glist .glrow[data-kw]')].map(r=>Number(r.dataset.kw))")
    assert rows == exp_qian, rows
    exp_tian = sorted(k for k, n in NAME.items() if "天" in n)
    assert exp_tian == [1, 5, 6, 9, 10, 11, 12, 13, 14, 25, 26, 33, 34, 43, 44]
    p.pg.fill("#gq", "天"); p.pg.wait_for_timeout(100)
    assert p.ev("[...document.querySelectorAll('#glist .glrow[data-kw]')].map(r=>Number(r.dataset.kw))") == exp_tian
    p.pg.fill("#gq", " 天 "); p.pg.wait_for_timeout(100)        # 前後空白 trim
    assert p.ev("document.querySelectorAll('#glist .glrow[data-kw]').length") == 15
    p.pg.fill("#gq", "3"); p.pg.wait_for_timeout(100)
    assert p.ev("[...document.querySelectorAll('#glist .glrow[data-kw]')].map(r=>Number(r.dataset.kw))") == [3]
    assert p.ev("document.activeElement && document.activeElement.id") == "gq"      # 過濾只重繪清單、輸入不失焦
    p.pg.fill("#gq", "無此卦"); p.pg.wait_for_timeout(100)
    assert p.ev("document.querySelectorAll('#glist .glrow[data-kw]').length") == 0 and "沒有符合的卦" in p.text("#glist")
    p.pg.fill("#gq", "既濟"); p.pg.wait_for_timeout(100)
    p.pg.click('#glist .glrow[data-kw="63"]'); p.pg.wait_for_selector("#ghex", timeout=5000)
    assert p.text("#ghex h2") == "水火既濟第 63 卦" and p.ev("location.hash") == "#tab=guide&kw=63"
    assert p.ev("document.querySelector('#gq').value") == "既濟"        # 重繪後過濾字串保留
    assert not p.errs, p.errs
    p.close()


@pytest.mark.parametrize("hash_,kw,name", [("#tab=guide&kw=32", 32, "雷風恆"), ("#tab=guide&kw=1", 1, "乾為天"), ("#tab=guide&kw=64", 64, "火水未濟")])
def test_guide_hash_direct_open(server, ctx, hash_, kw, name):
    """怎麼驗 2 ④：`#tab=guide&kw=32` 直開雷風恆（含 1／64 邊界）。"""
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, hash_).wait_guide()
    p.pg.wait_for_selector("#ghex", timeout=5000)
    assert p.text("#ghex h2") == f"{name}第 {kw} 卦" and p.ev("location.hash") == hash_
    assert not p.errs, p.errs
    p.close()


@pytest.mark.parametrize("bad", ["99", "0", "65", "abc", "3.5", "032", "%zz", "1e1"])
def test_guide_hash_bad_kw_silent(server, ctx, bad):
    """怎麼驗 2 ④：非法 kw 靜默退回——無卦頁、hash 改寫成 `#tab=guide`、console 零。"""
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, "#tab=guide&kw=" + bad).wait_guide()
    assert p.ev("document.querySelector('#ghex')") is None
    assert p.ev("location.hash") == "#tab=guide"
    assert p.ev("document.querySelectorAll('.gcell.sel').length") == 0
    assert not p.errs, p.errs
    p.close()


def test_guide_dist_counts(server, ctx):
    """怎麼驗 2 ⑤／G4：每個 horizon 檔數總和（含未定）＝該 horizon 有列的股票數（fixture 手算）；依卦序排列、不列個股、
    不放名單入口；頂部說明句在。"""
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, "#tab=guide").wait_guide()
    exp = {
        "short": ([(1, "乾為天", 1, 1), (2, "坤為地", 1, 0), (43, "澤天夬", 1, 1)], 1, 1, 4),
        "swing": ([(1, "乾為天", 1, 0), (14, "火天大有", 2, 2)], 0, 0, 3),
        "mid": ([(34, "雷天大壯", 3, 3)], 1, 0, 4),
    }
    for h, (rows, undef, undef_pool, n_rows) in exp.items():
        p.pg.click(f'#gdist .chip[data-h="{h}"]'); p.pg.wait_for_timeout(100)
        got = p.ev("[...document.querySelectorAll('#gdistTbl tbody tr')].map(r=>[...r.children].map(c=>c.innerText))")
        assert got[:-1] == [[str(k), n, str(c), str(pl)] for k, n, c, pl in rows], (h, got)
        assert got[-1] == ["—", "未定", str(undef), str(undef_pool)], (h, got)
        assert sum(int(r[2]) for r in got) == n_rows
        assert [int(r[0]) for r in got[:-1]] == sorted(int(r[0]) for r in got[:-1])     # 依卦序、不依檔數
        meta = p.text("#gdist .meta")
        assert f"有列股票 {n_rows} 檔" in meta
    d = p.text("#gdist")
    assert "僅為當日卦象計數，不是選股清單、不代表方向。" in d and LAST in d
    assert all(c not in d for c in ("2330", "2317", "1101", "3008", "台積電", "鴻海"))
    assert not any(w in d for w in ("名單", "查看", "候選"))
    assert p.ev("document.querySelectorAll('#gdist a, #gdist [data-code], #gdist .kwlink').length") == 0
    assert not p.errs, p.errs
    p.close()


def test_guide_dist_without_latest(server, ctx):
    """latest.json 讀不到：懂卦理其餘三段照常（64 格在）、分布段只顯示讀不到。"""
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, "#tab=guide", latest_status=404).wait_guide()
    assert p.ev("document.querySelectorAll('.gcell[data-kw]').length") == 64
    assert "讀不到 data/web/latest.json" in p.text("#gdist") and p.ev("document.querySelector('#gdistTbl')") is None
    assert all("404" in e for e in p.errs), p.errs
    p.close()


def test_guide_facet_tables_from_constants(server, ctx):
    """G3：本站六爻對應兩張表的每格＝index.html 的 FACET 常數（在頁面裡讀回常數逐格比對）；八卦表 8 列順序＝TRI_ORDER。"""
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, "#tab=guide").wait_guide()
    for kind in ("stock", "market"):
        rows = p.ev(f"[...document.querySelectorAll('table.gtable[data-kind=\"{kind}\"] tbody tr')].map(r=>[...r.children].map(c=>c.innerText))")
        exp = p.ev(f"FACET.{kind}.map((f,i)=>[POS[i]+' '+f.name, f.what, f.window, f.yang, f.yin]).reverse()")
        assert rows == exp, kind
    tri = p.ev("[...document.querySelectorAll('#gtri tbody tr')].map(r=>[...r.children].map(c=>c.innerText))")
    exp = p.ev("TRI_ORDER.map(n=>[n, Object.keys(TRI_NAME).find(b=>TRI_NAME[b]===n), TRI_ELEM[n], TRI.stock[n][0], TRI.stock[n][1], TRI.market[n][0], TRI.market[n][1]])")
    assert tri == exp and [r[0] for r in tri] == ["乾", "兌", "離", "震", "巽", "坎", "艮", "坤"]
    assert p.ev("TERMS[3][1]") in p.text("#gfacet .meta")
    assert not p.errs, p.errs
    p.close()


def test_guide_forbidden_words_zero(server, ctx):
    """G7：懂卦理分頁（格＋清單＋卦頁＋四段）說明文字零 S2-5／#53 禁用字（古文欄不受限）。"""
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, "#tab=guide&kw=1").wait_guide()
    p.pg.wait_for_selector("#ghex", timeout=5000)
    assert not forbid_hits(p), forbid_hits(p)
    p.pg.click('.chip.gview[data-v="list"]'); p.pg.wait_for_selector("#glist .glrow", timeout=5000)
    assert not forbid_hits(p), forbid_hits(p)
    assert not p.errs, p.errs
    p.close()


def test_stock_and_market_kwlink_jump(server, ctx):
    """怎麼驗 2 ⑧：診個股／觀大勢卦象卡的卦名可點 → 同頁切到懂卦理該卦（hash 亦更新）；正式卦待補時不掛連結。"""
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, "#tab=stock&code=2330").wait_card()
    assert p.ev("document.querySelector('#main .kwlink').dataset.kw") == "1"
    p.pg.click("#main .kwlink"); p.pg.wait_for_selector("#ghex", timeout=5000)
    assert p.ev("document.querySelector('#tabs .tab.active').dataset.tab") == "guide"
    assert p.text("#ghex h2") == "乾為天第 1 卦" and p.ev("location.hash") == "#tab=guide&kw=1"
    p.close()
    p = Page(ctx, server, L, T, "").wait_card()
    links = p.ev("[...document.querySelectorAll('#main .kwlink')].map(e=>e.dataset.kw)")
    assert links == ["13", "9"]
    p.pg.click('#main .kwlink[data-kw="9"]'); p.pg.wait_for_selector("#ghex", timeout=5000)
    assert p.text("#ghex h2") == "風天小畜第 9 卦" and p.ev("location.hash") == "#tab=guide&kw=9"
    p.close()
    p = Page(ctx, server, L, T, "#tab=stock&code=2317&h=mid").wait_card()      # 正式卦待補（kw null）→ 無連結；暫定卦 43 有
    assert p.ev("[...document.querySelectorAll('#main .kwlink')].map(e=>e.dataset.kw)") == ["43"]
    assert "正式卦待補" in p.text("#main .notice") and "暫定卦" in p.text("#main .hexname")
    assert not p.errs, p.errs
    p.close()


@pytest.mark.parametrize("bad", [99, "abc"])
def test_kwlabel_whitelist_no_link_for_bad_kw(server, ctx, bad):
    """G5：latest 某列 kw 不在 1..64（99／"abc"）→ 卦象卡仍顯示該列的卦名，但不掛 .kwlink、不帶 data-kw；正常列照掛。"""
    L, T = scen("1_none")
    L["stocks"]["2330"]["short"]["kw"] = bad; L["stocks"]["2330"]["short"]["kwp"] = bad
    L["stocks"]["2330"]["short"]["name"] = L["stocks"]["2330"]["short"]["namep"] = "假卦名"
    T["series"]["2330|short"][N - 1] = [bad, "yyyyyy"]
    p = Page(ctx, server, L, T, "#tab=stock&code=2330").wait_card()
    hexname = p.text("#main .hexname")
    assert "假卦名" in hexname and f"第 {bad} 卦" in hexname
    assert p.ev("document.querySelectorAll('#main .kwlink, #main [data-kw]').length") == 0
    p.close()
    p = Page(ctx, server, L, T, "#tab=stock&code=2330&h=swing").wait_card()     # 對照：swing 仍是 14 → 有連結
    assert p.ev("[...document.querySelectorAll('#main .kwlink')].map(e=>e.dataset.kw)") == ["14"]
    assert not p.errs, p.errs
    p.close()


@pytest.mark.parametrize("width", [375, 390, 1280])
def test_widths_no_horizontal_overflow(server, browser, width):
    """怎麼驗 2 ⑥／G6：375／390／1280 × 懂卦理（格／清單／卦頁）＋觀大勢＋診個股 scrollWidth<=innerWidth；console 零。"""
    c = browser.new_context(viewport={"width": width, "height": 900})
    L, T = scen("2_mid")
    try:
        for h in ("#tab=guide&kw=2", "#tab=guide", "", "#tab=stock&code=2330"):
            p = Page(c, server, L, T, h)
            (p.wait_guide() if "guide" in h else p.wait_card())
            if h == "#tab=guide":
                p.pg.click('.chip.gview[data-v="list"]'); p.pg.wait_for_selector("#glist .glrow", timeout=5000)
            sw, iw = p.ev("[document.documentElement.scrollWidth, innerWidth]")
            assert sw <= iw, (width, h, sw, iw)
            if "guide" in h:
                gw = p.ev("document.querySelector('.hexgrid') ? document.querySelector('.hexgrid').scrollWidth : 0")
                assert gw <= iw, (width, gw, iw)
            assert not p.errs, (width, h, p.errs)
            p.close()
    finally:
        c.close()


# ---------- §9 模型換版標示核心情境回歸（移植自 2026-09-26 驗收腳本） ----------
def card_info(p: Page, sel="#main .card"):
    return p.ev("""sel => { const c = document.querySelector(sel); if (!c) return null;
      const note = c.querySelector('.mvnote');
      return { note: note ? note.innerText : null,
        items: [...c.querySelectorAll('.chg li')].map(li => ({ d: li.querySelector('.d').innerText, sw: !!li.querySelector('.badge.mvsw'), t: li.innerText })),
        mv: [...c.querySelectorAll('.expl p.mv')].map(p => p.innerText).join('\\n'),
        mvtext: c.querySelectorAll('.mvtext').length, mvtag: c.querySelectorAll('.mvtag').length,
        lexp: [...c.querySelectorAll('.lexp')].map(x => x.textContent).join('\\n') }; }""", sel)


def test_mv_none_moving_line_and_topline(server, ctx):
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, "#tab=stock&code=2330").wait_card()
    ci = card_info(p)
    assert ci["note"] is None and not any(i["sw"] for i in ci["items"]) and len(ci["items"]) >= 4
    assert "轉強" in ci["mv"] and MV_OFF not in p.text("#main") and ci["mvtext"] == 1 and "今日完成翻轉" in ci["lexp"]
    # 頂列（使用者 2026-10-10 指示，§2 P7 註記）：常駐只有資料日；其餘在預設收合的「資料版本資訊」內，DOM 仍在、展開可見
    assert p.ev("[...document.querySelectorAll('#stats .stat')].map(e=>e.innerText)") == [f"資料日 {LAST}"]
    assert p.ev("document.querySelector('#statsMore').open") is False
    assert p.ev("[...document.querySelectorAll('#statsMoreIn .stat')].some(e=>e.checkVisibility())") is False
    p.pg.click("#statsMore summary"); p.pg.wait_for_timeout(100)
    stats = p.ev("[...document.querySelectorAll('#statsMoreIn .stat')].map(e=>e.innerText)")
    assert [s.split(" ")[0] for s in stats[:5]] == ["data_version", "params_sha", "text_version", "calibrated", "列數"]
    assert stats[:5] == ["data_version dv-test", f"params_sha {B}", "text_version 0.2", "calibrated false", "列數 11"]
    assert stats[5:] == ["模型（上市） p2-score-engine-2.01697576a7b0", "模型（上櫃） p2-score-engine-2.83b5c5dfdb23"]
    assert p.ev("[...document.querySelectorAll('#statsMoreIn .stat')].every(e=>e.checkVisibility())") is True
    assert p.ev("document.querySelectorAll('.stat.mvmix').length") == 0          # 未混版本 → 無警示格
    assert not forbid_hits(p) and not p.errs, (forbid_hits(p), p.errs)
    p.close()


def test_mv_mid_note_and_tag(server, ctx):
    """§9 P2／P3：中途換版 → 換卦紀錄段上方逐字說明；只有換版日那筆換卦加標「模型換版」；動爻照常。"""
    L, T = scen("2_mid")
    p = Page(ctx, server, L, T, "#tab=stock&code=2330").wait_card()
    ci = card_info(p)
    exp = (f"近 {N} 日含模型換版：{DATES[10]} 起改用新參數版本（params_sha {A} → {B}）。"
           "換版前後的卦象不可直接比較，換卦可能來自模型調整而非市場變化。")
    assert ci["note"] == exp
    assert {i["d"] for i in ci["items"] if i["sw"]} == {DATES[10]}
    assert {i["d"] for i in ci["items"]} >= {DATES[5], DATES[6], DATES[10], DATES[11], LAST}
    assert all(("模型換版" in i["t"]) == i["sw"] for i in ci["items"])
    assert "轉強" in ci["mv"] and ci["mvtext"] == 1
    assert not forbid_hits(p) and not p.errs
    p.close()


def test_mv_today_suppresses_moving_lines(server, ctx):
    """§9 P4：當日換版 → 不出動爻句、改一句不比較；不加強爻辭；觀大勢兩卡皆同。"""
    L, T = scen("3_today")
    p = Page(ctx, server, L, T, "#tab=stock&code=2330").wait_card()
    ci = card_info(p)
    assert ci["mv"] == MV_OFF and "轉強" not in p.text("#main") and ci["mvtext"] == 0 and ci["mvtag"] == 0
    assert "今日完成翻轉" not in ci["lexp"] and {i["d"] for i in ci["items"] if i["sw"]} == {LAST}
    p.close()
    p = Page(ctx, server, L, T, "").wait_card()
    mvs = p.ev("[...document.querySelectorAll('#main .card')].map(c=>[...c.querySelectorAll('.expl p.mv')].map(p=>p.innerText).join('|'))")
    assert mvs == [MV_OFF, MV_OFF] and "轉弱" not in p.text("#main") and p.ev("document.querySelectorAll('#main .mvtext').length") == 0
    assert not p.errs, p.errs
    p.close()


def test_mv_old_file_degrades(server, ctx):
    """§9 W3：舊檔（無 ps／model_version）→ 無說明、無標、動爻照常、頂列只有原六格。"""
    L, T = scen("4_old")
    p = Page(ctx, server, L, T, "#tab=stock&code=2330").wait_card()
    ci = card_info(p)
    assert ci["note"] is None and not any(i["sw"] for i in ci["items"]) and "轉強" in ci["mv"] and ci["mvtext"] == 1
    assert p.ev("document.querySelectorAll('#stats .stat').length") == 1 and p.ev("document.querySelectorAll('#statsMoreIn .stat').length") == 5
    assert not p.errs, p.errs
    p.close()


def test_topline_mixed_model_warning_stays_visible(server, ctx):
    """頂列收合的例外（§12.9）：同日混有多個 model_version 的中性灰警示格（.stat.mvmix，頂列唯一一種警示提示）觸發時常駐在 #stats、
    「資料版本資訊」收合時仍可見；各市場模型版本格本身收在 details 內。#siteVer（loadSiteVer）在 details 內、載入成功後展開可見。"""
    L, T = scen("1_none")
    L["model_version"] = {"twse": ["p2-a", "p2-b"], "tpex": ["p2-c"]}
    p = Page(ctx, server, L, T).wait_card()
    assert p.ev("document.querySelector('#statsMore').open") is False
    warn = p.ev("[...document.querySelectorAll('#stats .stat.mvmix')].map(e=>[e.innerText, e.checkVisibility()])")
    assert warn == [["上市：該日混有多個模型版本", True]], warn
    assert p.ev("document.querySelectorAll('#statsMore .stat.mvmix').length") == 0
    assert p.ev("document.querySelector('#siteVer').closest('#statsMore') !== null")
    p.pg.wait_for_timeout(300)   # loadSiteVer 走 route 餵的 api.github.com fixture（不用 wait_for_function：其字串 predicate 走 eval，被本頁 CSP 擋）
    assert p.ev("document.getElementById('siteVer').hidden") is False
    assert p.ev("document.getElementById('siteVer').checkVisibility()") is False     # 收合中
    p.pg.click("#statsMore summary"); p.pg.wait_for_timeout(100)
    assert p.text("#siteVer").startswith("網站版本 abcdef1") and p.ev("document.getElementById('siteVer').checkVisibility()") is True
    assert "模型（上市） p2-a、p2-b" in p.text("#statsMoreIn")
    assert not p.errs, p.errs
    p.close()


def test_disc_calibration_sentence(server, ctx):
    """§9 P5：免責卡校準句（#calTxt，在「說明」details 內）依 calibrated 布林換字；常駐句不動；讀不到資料維持未校準句。"""
    L, T = scen("1_none")
    for cal, exp in ((True, CAL_T), (False, CAL_F), ("true", CAL_F)):
        L["calibrated"] = cal
        p = Page(ctx, server, L, T).wait_card()
        d = p.text("#disc")
        assert all(w in d for w in DISC_REST) and exp not in d, (cal, d)          # 收合時校準句不在可見文字
        assert p.ev("document.getElementById('calTxt').textContent") == exp, cal
        p.pg.click("#discMore summary"); p.pg.wait_for_timeout(100)
        d2 = p.text("#disc"); p.close()
        assert f"校準：{exp}。" in d2 and not any(w in d2 for w in DISC_GONE), (cal, d2)
        if cal is True:
            assert "參數未校準" not in d2 and "calibrated=false" not in d2
    p = Page(ctx, server, L, T, "", latest_status=404)
    p.pg.wait_for_selector("#main .err", timeout=10000)
    assert p.ev("document.getElementById('calTxt').textContent") == CAL_F and all(w in p.text("#disc") for w in DISC_REST)
    p.close()


def test_disc_details_collapsed_by_default(server, ctx, browser):
    """使用者 2026-10-10 指示（§2 P1 註記、§12.9）：#disc 常駐單行＝非買賣訊號／AI 研判、非保證（P4 驗收後拿掉預覽版）；「說明」預設收合（open=false、其餘要素不在
    innerText），展開後含其餘全部要素與 #calTxt；標題下說明句 .sub 已併入 details（DOM 不存在）；375 寬常駐句一行、summary 與它同列。"""
    L, T = scen("1_none")
    p = Page(ctx, server, L, T).wait_card()
    assert p.ev("document.querySelector('#disc details#discMore').open") is False
    assert p.text("#disc .discmin") == "非買賣訊號・AI 研判、非保證"
    assert "預覽版" not in p.text("body") and "預覽版" not in p.ev("document.title")
    d = p.text("#disc")
    assert all(w in d for w in DISC_REST) and not any(w in d for w in DISC_MORE), d
    assert p.ev("document.querySelector('.sub')") is None
    p.pg.click("#discMore summary"); p.pg.wait_for_timeout(100)
    assert p.ev("document.querySelector('#discMore').open") is True
    d2 = p.text("#disc")
    assert all(w in d2 for w in DISC_MORE) and not any(w in d2 for w in DISC_GONE), d2
    assert f"校準：{CAL_F}。" in d2
    assert not p.errs, p.errs
    p.close()
    for w in (375, 390):
        c = browser.new_context(viewport={"width": w, "height": 900})
        try:
            p = Page(c, server, L, T).wait_card()
            r = p.ev("""(() => { const m = document.querySelector('#disc .discmin').getBoundingClientRect(),
              s = document.querySelector('#discMore summary').getBoundingClientRect(), lh = parseFloat(getComputedStyle(document.getElementById('disc')).lineHeight);
              return [m.height / lh, Math.abs(s.top - m.top) / lh]; })()""")
            assert r[0] < 1.5 and r[1] < 0.5, (w, r)      # 常駐句一行、summary 同一列
            p.close()
        finally:
            c.close()


DETAILS_JS = "[...document.querySelectorAll('details')].map(d => [d.id || d.className || d.tagName, d.open])"


def test_all_details_collapsed_on_load_four_tabs(server, ctx):
    """PR-74e E1（§12.8／§12.9 使用者 2026-10-10「非資訊性資料都可以隱藏」）：四分頁載入／渲染後、使用者尚未點任何 details 前，
    `document.querySelectorAll('details')` 全部 open=false，且數量 >0 才算有效。診個股走輸入框查一檔有資料的代號（2330，短線有 bs → 含 details.more）；
    懂卦理含卦頁；總分排序含展開一列（點列不是點 details）。"""
    L, T = scen("1_none")
    # 觀大勢（預設分頁）
    p = Page(ctx, server, L, T).wait_card()
    d = p.ev(DETAILS_JS)
    assert len(d) > 0 and all(o is False for _, o in d), ("market", d)
    assert {"discMore", "statsMore", "terms"} <= {k for k, _ in d}, d
    p.close()
    # 診個股：輸入代號查詢
    p = Page(ctx, server, L, T, "#tab=stock")
    p.pg.wait_for_selector("#code", timeout=10000)
    p.pg.fill("#code", "2330"); p.pg.click("#go"); p.pg.wait_for_selector("#stockCard .chg", timeout=5000); p.pg.wait_for_timeout(400)
    assert p.text("#stockCard h2").startswith("2330")
    d = p.ev(DETAILS_JS)
    assert p.ev("document.querySelectorAll('#stockCard details.more').length") == 1
    assert len(d) > 0 and all(o is False for _, o in d), ("stock", d)
    p.close()
    # 懂卦理：格／清單＋卦頁
    p = Page(ctx, server, L, T, "#tab=guide&kw=1").wait_guide()
    p.pg.wait_for_selector("#ghex", timeout=5000)
    d = p.ev(DETAILS_JS)
    assert len(d) > 0 and all(o is False for _, o in d), ("guide", d)
    p.close()
    # 選多空（P4-L3）：說明 details 預設收合
    p = wait_pick(Page(ctx, server, rank_latest(), T, "#tab=pick"))
    d = p.ev(DETAILS_JS)
    assert "pickDetail" in {k for k, _ in d} and all(o is False for _, o in d), ("pick", d)
    p.close()
    # 總分排序：榜單＋展開一列
    L2 = rank_latest()
    p = wait_rank(Page(ctx, server, L2, T, "#tab=rank"))
    p.pg.click("#rankTbl tbody tr.rkrow td:first-child"); p.pg.wait_for_selector("tr.rkx", timeout=5000)
    d = p.ev(DETAILS_JS)
    assert "rankDetail" in {k for k, _ in d}, d
    assert len(d) > 0 and all(o is False for _, o in d), ("rank", d)
    assert not p.errs, p.errs
    p.close()


def test_state_label_undetermined(server, ctx):
    """PR-74e E2：爻態欄 '-' 的標籤＝「未定（資料不足）」（STATE_TXT，與 #disc「說明」內「未定＝資料不足」同義）；
    診個股六爻表與總分排序展開列同源。fixture：entry(None) 的 st＝"yyyyy-"（上爻未定）。"""
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, "#tab=stock&code=1101").wait_card()
    st = p.ev("[...document.querySelectorAll('#stockCard tr.lrow td.st')].map(c=>c.innerText)")
    assert st == ["未定（資料不足）"] + ["陽（較有利上漲）"] * 5, st
    assert p.ev("document.querySelector('#stockCard tr.lrow td.st').classList.contains('und')") is True
    p.close()
    L2 = rank_latest()
    p = wait_rank(Page(ctx, server, L2, T, "#tab=rank"))
    p.pg.click('#rankTbl tr.rkrow[data-code="00631L"] td:first-child'); p.pg.wait_for_selector("tr.rkx", timeout=5000)
    cells = p.ev("[...document.querySelectorAll('tr.rkx tbody tr')].map(r=>r.children[2].innerText)")
    assert cells == ["未定（資料不足）"] + ["陽（較有利上漲）"] * 5, cells
    assert not p.errs, p.errs
    p.close()


X_INJ = '<img src=x onerror="window.__xss=1">'


def injected_hx():
    """污染版 hexagram_text.json：第 1 卦的 name／judgment／gloss_judgment／lines[0].title＋text／gloss_lines[0]／extra 全帶注入字串。
    lines[0].title 保留「九」讓 hexBits 仍能反推（否則該卦整個被索引略過，就測不到卦頁）。"""
    doc = json.loads((ROOT / "data" / "hexagram_text.json").read_text(encoding="utf-8"))
    h = doc["hexagrams"][0]
    assert h["king_wen"] == 1
    h["name"] = X_INJ; h["judgment"] = X_INJ + "元亨"; h["gloss_judgment"] = X_INJ + "摘義"
    h["lines"][0]["title"] = X_INJ + "初九"; h["lines"][0]["text"] = X_INJ + "潛龍"; h["gloss_lines"][0] = X_INJ + "摘"
    h["extra"] = {"title": X_INJ + "用九", "text": X_INJ + "見羣龍"}
    return doc


def test_injection_escaped_everywhere(server, ctx):
    """§9 P6／§10 G7：ps／model_version／股名／卦名帶 `<img onerror>` → 不執行、以字面顯示（診個股頂列與說明句、懂卦理今日卦分布卦名欄）；
    hexagram_text.json 七個欄位帶注入 → 8×8 格、卦序清單、卦頁全部字面顯示、零 img、__xss 未觸發。"""
    L, T = scen("6_inject")
    X = X_INJ
    p = Page(ctx, server, L, T, "#tab=stock&code=2330", HX=injected_hx()).wait_card()
    assert p.ev("window.__xss") is None and p.ev("document.querySelectorAll('#main img, #stats img, #statsMore img').length") == 0
    assert X in p.text("body") + p.ev("document.querySelector('#statsMore').textContent")
    p.pg.click('#tabs .tab[data-tab="guide"]'); p.wait_guide()
    t = p.text("#gdist")
    assert X in t and p.ev("window.__xss") is None and p.ev("document.querySelectorAll('#main img').length") == 0
    # 格：第 1 格卦名＝字面；清單：列文字＝字面；卦頁：h2／卦辭／摘義／初爻題與爻辭／初爻摘義／用九 全部字面
    assert p.ev("document.querySelector('.gcell[data-kw=\"1\"] .gn').innerText") == X
    p.pg.click('.chip.gview[data-v="list"]'); p.pg.wait_for_selector("#glist .glrow", timeout=5000)
    assert p.ev("document.querySelector('#glist .glrow[data-kw=\"1\"] .gn').innerText") == X
    p.pg.click('#glist .glrow[data-kw="1"]'); p.pg.wait_for_selector("#ghex", timeout=5000)
    hx = p.text("#ghex")
    for frag in (X + "元亨", X + "摘義", X + "初九", X + "潛龍", X + "摘", X + "用九", X + "見羣龍"):
        assert frag in hx, frag
    assert p.ev("document.querySelector('#ghex h2').innerText") == X + "第 1 卦"
    assert p.ev("window.__xss") is None and p.ev("document.querySelectorAll('#main img, #stats img, #statsMore img').length") == 0
    assert p.ev("document.querySelectorAll('#ghex .gcell, #ghex script').length") == 0
    assert not p.errs, p.errs
    p.close()


def test_injection_guard_alive_mutation(server, ctx):
    """守門本身要活著：餵一份「guideHexHtml 的 h2 不過 esc」的 index.html（page.route），同一組污染 hexagram_text.json 下注入**會**執行
    （__xss 為 1、#ghex 內出現 img）——證明上一支測試不是因為注入根本沒渲染才綠。"""
    src = (ROOT / "index.html").read_text(encoding="utf-8")
    needle = '<h2>${esc(hx.name)}<span class="mk">第 ${esc(kw)} 卦</span></h2>'
    assert src.count(needle) == 1
    mutated = src.replace(needle, '<h2>${hx.name}<span class="mk">第 ${esc(kw)} 卦</span></h2>')
    L, T = scen("1_none")
    pg = ctx.new_page()
    pg.route("**/index.html*", lambda r: r.fulfill(status=200, content_type="text/html; charset=utf-8", body=mutated))
    pg.route("https://api.github.com/**", lambda r: r.abort())
    pg.route("**/data/web/latest.json*", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps(L, ensure_ascii=False)))
    pg.route("**/data/web/timeline.json*", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps(T, ensure_ascii=False)))
    pg.route("**/data/hexagram_text.json*", lambda r: r.fulfill(status=200, content_type="application/json", body=json.dumps(injected_hx(), ensure_ascii=False)))
    pg.goto(server + "#tab=guide&kw=1"); pg.wait_for_selector("#ghex", timeout=10000); pg.wait_for_timeout(300)
    assert pg.evaluate("window.__xss") == 1 and pg.evaluate("document.querySelectorAll('#ghex h2 img').length") == 1
    pg.close()


# ---------- §11 我的持股（唯讀 pm_holdings；docs/P4-PREVIEW.md §11、驗收條件 H1–H9） ----------
HOLD_EMPTY = "尚無持股（於「盤後分析」站的持股診斷設定後，同一瀏覽器此處自動顯示）。"
HOLD_NOTE = "此區代號來自「盤後分析」站的持股診斷，本站唯讀；增刪請至該站管理。持股清單只存本機瀏覽器，持股代號不進任何網路請求。"
HOLD_SRC = "來自持股診斷（唯讀）"
HOLD_POOL = "未達流動性門檻（60 日成交值 <3,000 萬）"
HOLD_EXTRA_FORBID = ["名單", "查看", "候選", "看多", "看空", "買", "賣", "機率", "勝率", "轉弱", "轉強"]
# 正常清單：刻意不依卦序、不依代號序；含 sh／cost（不得顯示）、缺 sh 的筆、in_rank_pool=0（2317）、缺 swing（3008）、不在分數檔（9999）、
# 短線正式卦待補（1101）
HOLD_RAW = [{"c": "3008", "sh": 8848, "cost": 123.45}, {"c": "2330", "sh": None, "cost": None}, {"c": "2317"},
            {"c": "9999", "sh": 777, "cost": 9.5}, {"c": "1101"}]
HOLD_CODES = [h["c"] for h in HOLD_RAW]
HOLD_SECRETS = ["8848", "123.45", "777", "9.5", "53.4", "61.8"]   # sh／cost 值＋2330 短線 bs／ti（皆不得出現在持股區）


def hold_init(raw) -> str:
    """init_script：先寫入 pm_holdings（raw 為 list → JSON；str → 原字串，供壞 JSON 情境），再裝 Storage 寫入 spy
    （只記 localStorage 的 setItem／removeItem／clear，不記 sessionStorage——loadSiteVer 本來就會寫 sessionStorage）。"""
    text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
    return f"""
      localStorage.setItem("pm_holdings", {json.dumps(text, ensure_ascii=False)});
      window.__lsw = [];
      for (const k of ["setItem", "removeItem", "clear"]) {{
        const orig = Storage.prototype[k];
        Storage.prototype[k] = function(...a) {{ if (this === window.localStorage) window.__lsw.push(k); return orig.apply(this, a); }};
      }}
    """


def hold_rows(p: Page):
    return p.ev("""[...document.querySelectorAll('#holdTbl tbody tr.hrow')].map(r => ({
      code: r.dataset.code, cells: [...r.children].map(c => c.innerText),
      bits: [...r.querySelectorAll('.hexfig .yao')].map(y => y.classList.contains('yang') ? '1' : y.classList.contains('yin') ? '0' : '-').join(''),
      kw: [...r.querySelectorAll('.kwlink')].map(k => k.dataset.kw) }))""")


def test_hold_empty_block_and_position(server, ctx):
    """H1／H6 ①空清單：無 localStorage → 區塊在（標題＋唯讀 badge＋一句提示）、無表格、無按鈕／輸入框；位置＝輸入框之下、查詢結果之上；
    不新增 tab、不新增 hash 鍵；console 零。"""
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, "#tab=stock&code=2330").wait_card()
    assert p.ev("[...document.querySelectorAll('#tabs .tab')].length") == 6
    t = p.text("#hold")
    assert HOLD_EMPTY in t and HOLD_SRC in t and "我的持股" in t and HOLD_NOTE not in t
    assert p.ev("document.querySelector('#holdTbl')") is None
    assert p.ev("document.querySelectorAll('#hold button, #hold input, #hold .btn').length") == 0
    # 順序：.search → #hold → #stockCard（compareDocumentPosition 4＝FOLLOWING）
    assert p.ev("document.querySelector('#main .search').compareDocumentPosition(document.getElementById('hold')) & 4") == 4
    assert p.ev("document.getElementById('hold').compareDocumentPosition(document.getElementById('stockCard')) & 4") == 4
    assert p.ev("location.hash") == "#tab=stock&code=2330"
    assert p.ev("document.querySelectorAll('#main .chips').length") == 1
    assert not p.errs, p.errs
    p.close()


def test_hold_rows_three_horizons(server, ctx):
    """H5 ②正常清單：列順序＝清單原順序（不依卦序）；每列＝代號、股名、六爻圖、正式卦名（可點）；in_rank_pool=0 標未達流動性門檻；
    不在分數檔標「不在最新分數檔（date）內」；缺該期間標「該期間無列」；正式卦待補顯暫定卦；三期間切換同一組 chips；
    sh／cost／bs 值不出現；無按鈕。"""
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, "#tab=stock", init_script=hold_init(HOLD_RAW)).wait_hold()
    assert p.ev("document.querySelectorAll('#main .chips').length") == 1
    t = p.text("#hold")
    assert HOLD_NOTE in t and HOLD_SRC in t and "期間 短線" in t and HOLD_EMPTY not in t
    assert p.ev("[...document.querySelectorAll('#holdTbl thead th')].map(e=>e.innerText)") == ["代號", "股名", "六爻", "正式卦", "備註"]
    rows = hold_rows(p)
    assert [r["code"] for r in rows] == HOLD_CODES
    by = {r["code"]: r for r in rows}
    assert by["3008"]["cells"][1] == "大立光" and by["3008"]["cells"][3] == "澤天夬第 43 卦" and by["3008"]["bits"] == "111110" and by["3008"]["kw"] == ["43"]
    assert by["2330"]["cells"][1] == "台積電" and by["2330"]["cells"][3] == "乾為天第 1 卦" and by["2330"]["bits"] == "111111" and by["2330"]["cells"][4] == ""
    assert by["2317"]["cells"][3] == "坤為地第 2 卦" and by["2317"]["cells"][4] == HOLD_POOL and by["2317"]["bits"] == "000000"
    assert by["9999"]["cells"][1] == "" and by["9999"]["cells"][3] == "—" and by["9999"]["cells"][4] == f"不在最新分數檔（{LAST}）內" and by["9999"]["bits"] == "" and by["9999"]["kw"] == []
    assert "正式卦待補" in by["1101"]["cells"][3] and "暫定卦：澤天夬第 43 卦" in by["1101"]["cells"][3] and by["1101"]["bits"] == "11111-" and by["1101"]["kw"] == ["43"]
    assert not any(x in t for x in HOLD_SECRETS), t
    assert p.ev("document.querySelectorAll('#hold button, #hold input, #hold .btn').length") == 0
    # 波段：3008 缺 swing → 該期間無列；其餘照 fixture（2330／1101 火天大有 14、2317 乾為天 1）
    p.pg.click('#main .chip[data-h="swing"]'); p.pg.wait_for_timeout(150)
    rows = hold_rows(p); by = {r["code"]: r for r in rows}
    assert [r["code"] for r in rows] == HOLD_CODES and "期間 波段" in p.text("#hold")
    assert by["3008"]["cells"][3] == "—" and by["3008"]["cells"][4] == "該期間無列" and by["3008"]["bits"] == "" and by["3008"]["kw"] == []
    assert by["2330"]["cells"][3] == "火天大有第 14 卦" and by["2330"]["bits"] == BITS[14] and by["1101"]["kw"] == ["14"]
    assert by["2317"]["cells"][3] == "乾為天第 1 卦" and by["2317"]["cells"][4] == HOLD_POOL
    assert p.ev("location.hash") == "#tab=stock&h=swing"
    # 中期：2317 正式卦待補（暫定 43）；2330／1101／3008 雷天大壯 34
    p.pg.click('#main .chip[data-h="mid"]'); p.pg.wait_for_timeout(150)
    rows = hold_rows(p); by = {r["code"]: r for r in rows}
    assert [r["code"] for r in rows] == HOLD_CODES
    assert "正式卦待補" in by["2317"]["cells"][3] and by["2317"]["kw"] == ["43"] and HOLD_POOL in by["2317"]["cells"][4]
    assert all(by[c]["cells"][3] == "雷天大壯第 34 卦" for c in ("2330", "1101", "3008"))
    assert not any(x in p.text("#hold") for x in HOLD_SECRETS)
    assert not p.errs, p.errs
    p.close()


@pytest.mark.parametrize("raw", ["{bad", '{"c":"2330"}', "null", "7", '"2330"', "[]"])
def test_hold_bad_raw_shows_empty(server, ctx, raw):
    """H3 ③壞 JSON ④非陣列（物件／null／數字／字串）／空陣列 → 空清單一句提示、無表格、console 零、不寫回。"""
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, "#tab=stock", init_script=hold_init(raw)).wait_hold()
    assert HOLD_EMPTY in p.text("#hold") and p.ev("document.querySelector('#holdTbl')") is None
    assert p.ev("window.__lsw") == [] and p.ev('localStorage.getItem("pm_holdings")') == raw
    assert not p.errs, p.errs
    p.close()


def test_hold_bad_entries_skipped(server, ctx):
    """H3 ⑤壞筆：c 非字串、7 碼、3 碼、`<img onerror>`、null、缺 c 靜默略過；小寫／空白正規化後命中；重複只留一筆；注入不執行、不寫回。"""
    raw = [{"c": 1234}, {"c": "1234567"}, {"c": "123"}, {"c": X_INJ}, None, {"sh": 5}, {"c": " 2330 "}, {"c": "00631l", "sh": 3},
           {"c": "2330"}, {"c": "2317 "}, {"c": ""}]
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, "#tab=stock", init_script=hold_init(raw)).wait_hold()
    rows = hold_rows(p)
    assert [r["code"] for r in rows] == ["2330", "00631L", "2317"]
    by = {r["code"]: r for r in rows}
    assert by["00631L"]["cells"][4] == f"不在最新分數檔（{LAST}）內" and by["2330"]["cells"][3] == "乾為天第 1 卦"
    t = p.text("#hold")
    assert X_INJ not in t and "1234567" not in t and p.ev("window.__xss") is None and p.ev("document.querySelectorAll('#main img').length") == 0
    assert p.ev("window.__lsw") == [] and json.loads(p.ev('localStorage.getItem("pm_holdings")')) == raw   # 壞筆不寫回
    assert not p.errs, p.errs
    p.close()


def test_hold_click_row_single_code_hash(server, ctx):
    """H4 ⑥點列 → 查詢該單一代號：hash 只含該代號（其餘持股代號不進 hash）、卡片顯示該股；列內卦名連結仍跳懂卦理；Enter 鍵等同點擊。"""
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, "#tab=stock", init_script=hold_init(HOLD_RAW)).wait_hold()
    assert p.ev("location.hash") == "#tab=stock" and p.ev("document.querySelector('#stockCard')") is None
    p.pg.click('tr.hrow[data-code="2317"] td:nth-child(2)'); p.pg.wait_for_selector("#stockCard .chg", timeout=5000)
    assert p.ev("location.hash") == "#tab=stock&code=2317"
    assert p.text("#stockCard h2").startswith("2317 鴻海") and p.ev("document.querySelector('#code').value") == "2317"
    assert not any(c in p.ev("location.hash") for c in HOLD_CODES if c != "2317")
    assert [r["code"] for r in hold_rows(p)] == HOLD_CODES     # 查詢後持股表仍在、順序不變
    # 9999（不在分數檔）：點列 → 既有「查無代號」錯誤句
    p.pg.click('tr.hrow[data-code="9999"] td:nth-child(1)'); p.pg.wait_for_timeout(200)
    assert p.ev("location.hash") == "#tab=stock&code=9999" and "查無代號 9999" in p.text("#main .err")
    # 鍵盤：列聚焦後 Enter
    p.pg.focus('tr.hrow[data-code="2330"]'); p.pg.keyboard.press("Enter"); p.pg.wait_for_selector("#stockCard .chg", timeout=5000)
    assert p.ev("location.hash") == "#tab=stock&code=2330" and p.text("#stockCard h2").startswith("2330 台積電")
    # 列內卦名連結 → 懂卦理該卦（hash 只有 kw，不帶任何持股代號）
    p.pg.click('tr.hrow[data-code="3008"] .kwlink'); p.pg.wait_for_selector("#ghex", timeout=5000)
    assert p.text("#ghex h2") == "澤天夬第 43 卦" and p.ev("location.hash") == "#tab=guide&kw=43"
    assert not p.errs, p.errs
    p.close()


def test_hold_codes_never_in_requests_and_no_storage_writes(server, ctx):
    """H2／H4 ⑦⑧：走完載入→三期間→點列→跳懂卦理→回診個股，所有請求的 URL（path＋query）／headers／body 不含任何持股代號；
    localStorage 的 setItem／removeItem／clear 呼叫 0 次（spy）；spy 本身活著。"""
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, "#tab=stock", init_script=hold_init(HOLD_RAW)).wait_hold()
    for h in ("swing", "mid", "short"):
        p.pg.click(f'#main .chip[data-h="{h}"]'); p.pg.wait_for_timeout(100)
    p.pg.click('tr.hrow[data-code="2317"] td:nth-child(1)'); p.pg.wait_for_selector("#stockCard .chg", timeout=5000)
    p.pg.click('tr.hrow[data-code="2330"] .kwlink'); p.pg.wait_for_selector("#ghex", timeout=5000)
    p.pg.click('#tabs .tab[data-tab="stock"]'); p.pg.wait_for_selector("#stockCard .chg", timeout=5000)
    p.pg.click('#tabs .tab[data-tab="market"]'); p.wait_card()
    from urllib.parse import urlsplit
    assert len(p.reqs) >= 4, p.reqs       # index.html／latest／timeline／hexagram_text（api.github 由 route 回應，亦計入）
    seen = set()
    for url, headers, body in p.reqs:
        u = urlsplit(url); seen.add(u.path.rsplit("/", 1)[-1])
        blob = u.path + "?" + u.query + "|" + json.dumps(headers, ensure_ascii=False) + "|" + (body or "")
        # netloc（127.0.0.1:<隨機 port>）排除：port 可能恰好含 4 位數字，與持股代號無關
        assert not any(c in blob for c in HOLD_CODES), (url, headers, body)
    assert {"latest.json", "timeline.json", "hexagram_text.json"} <= seen, seen
    assert p.ev("window.__lsw") == []
    # spy 活著：測試端自己呼叫一次 setItem 應被記到
    p.ev('localStorage.setItem("__probe", "1")'); assert p.ev("window.__lsw") == ["setItem"]
    p.ev('localStorage.removeItem("__probe")'); assert p.ev("window.__lsw") == ["setItem", "removeItem"]
    assert not p.errs, p.errs
    p.close()


@pytest.mark.parametrize("width", [375, 390, 1280])
def test_hold_widths_no_horizontal_overflow(server, browser, width):
    """H8 ⑨：有持股清單時，診個股（無查詢／有查詢）三寬度 scrollWidth<=innerWidth；表格包 .tblwrap；console 零。"""
    c = browser.new_context(viewport={"width": width, "height": 900})
    L, T = scen("1_none")
    try:
        for h in ("#tab=stock", "#tab=stock&code=2330&h=mid"):
            p = Page(c, server, L, T, h, init_script=hold_init(HOLD_RAW)).wait_hold()
            if "code=" in h:
                p.wait_card()
            assert p.ev("document.querySelector('#holdTbl').closest('.tblwrap') !== null")
            assert p.ev("document.querySelectorAll('#main .chips').length") == 1, (width, h)   # 有清單＋有查詢：期間 chips 仍只一組
            sw, iw = p.ev("[document.documentElement.scrollWidth, innerWidth]")
            assert sw <= iw, (width, h, sw, iw)
            assert len(hold_rows(p)) == 5 and not p.errs, (width, h, p.errs)
            p.close()
    finally:
        c.close()


def test_hold_injection_escaped(server, ctx):
    """H7 注入：scen 6_inject 的污染股名（2330 names）與卦名（3008 短線 name／namep）進持股區 → 不執行、以字面顯示、#hold 零 img。"""
    L, T = scen("6_inject")
    p = Page(ctx, server, L, T, "#tab=stock", init_script=hold_init([{"c": "2330"}, {"c": "3008"}])).wait_hold()
    rows = hold_rows(p); by = {r["code"]: r for r in rows}
    assert [r["code"] for r in rows] == ["2330", "3008"]
    assert by["2330"]["cells"][1] == X_INJ                      # 股名欄字面
    assert by["3008"]["cells"][3].startswith(X_INJ)             # 卦名欄字面（kwLabel 內 esc）
    assert p.ev("document.querySelectorAll('#hold img, #main img').length") == 0 and p.ev("window.__xss") is None
    assert p.ev("window.__lsw") == []
    assert not p.errs, p.errs
    p.close()


def test_hold_forbidden_words_zero(server, ctx):
    """H7 ⑩：持股區可見文字零 FORBID、零「轉弱／轉強」、零「名單／查看／候選／看多／看空／買／賣／機率／勝率」；整頁規則欄亦零禁用字。"""
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, "#tab=stock&code=2330", init_script=hold_init(HOLD_RAW)).wait_hold().wait_card()
    t = p.text("#hold")
    assert not [w for w in FORBID + HOLD_EXTRA_FORBID if w in t], [w for w in FORBID + HOLD_EXTRA_FORBID if w in t]
    assert not forbid_hits(p), forbid_hits(p)
    assert p.ev("document.querySelectorAll('#main .chips').length") == 1      # 有清單＋有查詢：chips 只一組
    p.pg.click('#main .chip[data-h="mid"]'); p.pg.wait_for_timeout(150)
    t = p.text("#hold")
    assert not [w for w in FORBID + HOLD_EXTRA_FORBID if w in t]
    assert not p.errs, p.errs
    p.close()


# ---------- 裁定 #74 PR-74b：資料層三期間皆帶 bs，頁面行為零變動 ----------
def test_74b_swing_mid_bs_in_data_not_rendered(server, ctx):
    """74b 只改 `build_web.py`（swing／mid 也輸出 `bs`），`index.html` 不改：頁面以 `state.h === "short"` 閘住 bs 顯示，
    所以 latest 的 swing／mid 帶 `bs`（個股與大盤列）時，觀大勢／診個股的波段／中期畫面 DOM 仍不出現該值、無 `.bs` 元素；
    短線照舊顯示（對照組）。排序分頁與三期間顯示總分屬 74c。"""
    L, T = scen("1_none")
    SW, MI, MSW, MMI = 87.5, 18.5, 71.5, 33.5              # 刻意選 fixture 其餘欄位不會出現、且 toFixed(1) 不變形的值
    L["stocks"]["2330"]["swing"]["bs"] = SW; L["stocks"]["2330"]["mid"]["bs"] = MI
    L["market"]["twse|swing"]["bs"] = MSW; L["market"]["twse|mid"]["bs"] = MMI
    secrets = [str(v) for v in (SW, MI, MSW, MMI)]
    for hash_ in ("#tab=stock&code=2330&h=swing", "#tab=stock&code=2330&h=mid", "#h=swing", "#h=mid"):
        p = Page(ctx, server, L, T, hash_).wait_card()
        t = p.text("body") + "\n" + p.ev("document.querySelector('#main').textContent")   # textContent 含收合中 <details> 的內容（body 會含 inline script 原始碼，故限 #main）
        assert not any(s in t for s in secrets), (hash_, [s for s in secrets if s in t])
        assert "base_score" not in t, hash_
        assert p.ev("document.querySelectorAll('#main .bs, #main .bsv').length") == 0, hash_
        assert not p.errs, (hash_, p.errs)
        p.close()
    p = Page(ctx, server, L, T, "#tab=stock&code=2330").wait_card()           # 對照：短線仍顯示 bs
    assert p.ev("document.querySelectorAll('#main .bs').length") == 1
    assert p.ev("document.querySelector('#main .bs').textContent") == "53.4"
    assert not p.errs, p.errs
    p.close()


# ---------- 裁定 #74 PR-74c：總分排序分頁（docs/P4-PREVIEW.md §12.9；驗收條件 C1–C9） ----------
RK_IND = ["電子業", "金融業", "航運業", "食品業"]
HORIZONS_PY = [("short", "短線"), ("swing", "波段"), ("mid", "中期")]
RANK_FORBID = FORBID + ["候選", "推薦", "強勢", "選多空", "連續確認天數", "轉弱", "轉強"]


def _html_obj3(src, name):
    blk = re.search(rf"^const {name} = \{{\n(.*?)\n\}};$", src, re.MULTILINE | re.DOTALL).group(1)
    d = dict(re.findall(r'^\s*(short|swing|mid): "([^"]*)",$', blk, re.MULTILINE))
    assert set(d) == {"short", "swing", "mid"}, (name, d)
    return d


def _html_line(src, name):
    return re.search(rf'^const {name} = "([^"]*)";', src, re.MULTILINE).group(1)


def _html_rank_consts():
    """從 index.html 抽 RANK_DISC_H（完整句）三期間與 RANK_XMKT_TXT／RANK_RANK_NOTE 的字面值（畫面必須逐字＝常數）。"""
    src = (ROOT / "index.html").read_text(encoding="utf-8")
    return _html_obj3(src, "RANK_DISC_H"), _html_line(src, "RANK_XMKT_TXT"), _html_line(src, "RANK_RANK_NOTE")


def _html_rank_brief():
    """常駐短語 RANK_DISC_S 三期間、分頁常駐免責 RANK_WARN_TXT、details 內免責 RANK_MORE_TXT。"""
    src = (ROOT / "index.html").read_text(encoding="utf-8")
    return _html_obj3(src, "RANK_DISC_S"), _html_line(src, "RANK_WARN_TXT"), _html_line(src, "RANK_MORE_TXT")


def rank_latest():
    """base_latest ＋ 70 檔合成股：兩市場四產業、短線 bs 兩兩同分、池外每 10 檔 1 檔、短線 bs 缺（null／字串）與缺 mid 物件；
    另加 00631L 與 5100 同分（代號字串序 "00631L" < "5100"）。swing／mid 的 bs 走另一組公式（各期間排序不同）。"""
    L = base_latest()
    for i in range(70):
        code = str(5100 + i)
        s = {"market": "twse" if i % 3 else "tpex", "in_rank_pool": 0 if i % 10 == 9 else 1,
             "short": entry(1, bs=round(80 - (i // 2) * 0.5, 2)),
             "swing": entry(14, bs=round(30 + (i * 7 % 40) * 0.75, 2)),
             "mid": entry(34, bs=round(50 + (i * 13 % 23) * 0.25, 2))}
        if i % 17 == 5:
            s["short"]["bs"] = None
        if i % 17 == 6:
            s["short"]["bs"] = "70"          # 字串數字不是有限數 → 缺值
        if i % 19 == 3:
            del s["mid"]
        L["stocks"][code] = s
        L["names"][code] = [f"股{i:02d}", RK_IND[i % 4]]
    L["stocks"]["00631L"] = {"market": "twse", "in_rank_pool": 1, "short": entry(None, bs=80.0), "swing": entry(14), "mid": entry(34)}
    L["names"]["00631L"] = ["槓桿", "電子業"]
    return L


def rank_expected(L, h, mk="all", ind=""):
    rows, in_pool, missing, out_pool = [], 0, 0, 0
    for code, s in L["stocks"].items():
        if mk != "all" and s["market"] != mk:
            continue
        if ind and L["names"].get(code, [None, None])[1] != ind:
            continue
        if s.get("in_rank_pool") != 1:
            out_pool += 1; continue
        in_pool += 1
        bs = (s.get(h) or {}).get("bs")
        if not isinstance(bs, (int, float)) or isinstance(bs, bool):
            missing += 1; continue
        rows.append((code, float(bs)))
    rows.sort(key=lambda r: (-r[1], r[0]))
    out, prev = [], None
    for i, (code, bs) in enumerate(rows):
        rank = prev[2] if prev and prev[1] == bs else i + 1
        prev = (code, bs, rank); out.append(prev)
    return out, in_pool, missing, out_pool


def rank_dom(p: Page):
    return p.ev("""[...document.querySelectorAll('#rankTbl tbody tr.rkrow')].map(r =>
      [Number(r.children[0].innerText), r.dataset.code, r.querySelector('.rkbs').innerText])""")


def wait_rank(p: Page):
    p.pg.wait_for_selector("#rankTbl, #rank .notice", timeout=10000)
    p.pg.wait_for_timeout(400)      # timeline／hexagram_text 載完會再 render 一次，多等一拍再操作
    return p


def count_text(exp):
    """常駐計數一行（使用者 2026-10-10 指示縮短）；完整計數見 full_count（在「數字與說明」details 內）。"""
    _, in_pool, _, _ = exp
    return f"列入 {len(exp[0])} 檔・池內 {in_pool}"


def full_count(exp, h_label, date=LAST):
    _, in_pool, missing, out_pool = exp
    return f"完整計數：列入 {len(exp[0])} 檔（池內 {in_pool}，其中總分缺值 {missing}；池外（未達流動性門檻）{out_pool} 未列）・{h_label}・資料日 {date}。"


def test_rank_sort_ties_pool_and_counts(server, ctx):
    """C2：三期間各自依 bs 高→低、同分並列名次（competition）、同分依代號升冪；池外與 bs 缺值（null／字串／缺期間物件）不列入；
    榜頭計數＝資料算出；顯示全部後逐列與 Python 參考實作完全相同。"""
    L, T = rank_latest(), base_timeline()
    for h, hl in HORIZONS_PY:
        p = wait_rank(Page(ctx, server, L, T, f"#tab=rank&h={h}" if h != "short" else "#tab=rank"))
        exp = rank_expected(L, h)
        assert p.text("#rankCount") == count_text(exp), (h, p.text("#rankCount"))
        assert p.ev("document.querySelector('#rankDetail .rk-c').textContent") == full_count(exp, hl)
        if len(exp[0]) > 50:
            p.pg.click("#rkMore"); p.pg.wait_for_selector("#rankTbl tbody tr.rkrow:nth-child(51)", timeout=5000)
        got = rank_dom(p)
        assert got == [[r, c, f"{b:.2f}"] for c, b, r in exp[0]], h
        listed = {c for _, c, _ in got}
        pool_out = {c for c, s in L["stocks"].items() if s.get("in_rank_pool") != 1}
        assert not (listed & pool_out), h
        assert not p.errs, (h, p.errs)
        p.close()
    # 同分具體點名（參考實作自身的健全性）：短線 00631L、5100、5101 同為 80.00 → 同名次 1、代號字串序 00631L 在前；
    # 5102／5103 同為 79.50 → 名次 4（跳號）；5105 bs 缺 → 5104 名次 6
    exp = rank_expected(L, "short")[0]
    assert [c for c, _, _ in exp[:6]] == ["00631L", "5100", "5101", "5102", "5103", "5104"]
    assert [r for _, _, r in exp[:6]] == [1, 1, 1, 4, 4, 6]


def test_rank_top50_and_show_all(server, ctx):
    """C3：預設前 50 名；「顯示全部」展開到全部列入檔數；再點收回 50；按鈕文字含總檔數；切期間／市場／產業時重設回前 50。"""
    L, T = rank_latest(), base_timeline()
    exp = rank_expected(L, "short")[0]
    assert len(exp) > 50
    p = wait_rank(Page(ctx, server, L, T, "#tab=rank"))
    assert len(rank_dom(p)) == 50
    assert p.text("#rkMore") == f"顯示全部（共 {len(exp)} 檔）"
    p.pg.click("#rkMore"); p.pg.wait_for_timeout(150)
    assert len(rank_dom(p)) == len(exp) and p.text("#rkMore") == "只顯示前 50 名"
    p.pg.click("#rkMore"); p.pg.wait_for_timeout(150)
    assert len(rank_dom(p)) == 50
    # 切期間／市場／產業時「顯示全部」重設回前 50（驗收建議 2）
    p.pg.click("#rkMore"); p.pg.wait_for_timeout(150); assert len(rank_dom(p)) == len(exp)
    p.pg.click('#rank .chip[data-h="swing"]'); p.pg.wait_for_timeout(150)
    assert len(rank_dom(p)) == 50 and p.text("#rkMore").startswith("顯示全部")
    p.pg.click("#rkMore"); p.pg.wait_for_timeout(150); assert len(rank_dom(p)) > 50
    p.pg.click('#rank .chip[data-mk="tpex"]'); p.pg.click('#rank .chip[data-mk="all"]'); p.pg.wait_for_timeout(150)
    assert len(rank_dom(p)) == 50
    p.pg.click("#rkMore"); p.pg.wait_for_timeout(150); assert len(rank_dom(p)) > 50
    p.pg.select_option("#rkInd", "電子業"); p.pg.select_option("#rkInd", ""); p.pg.wait_for_timeout(150)
    assert len(rank_dom(p)) == 50
    assert not p.errs, p.errs
    p.close()


def test_rank_market_and_industry_filter(server, ctx):
    """C3：市場（上櫃）與產業篩選；名次在篩選後範圍內重算（從 1 起、competition）；計數只算篩選範圍；hash 同步（mk／ind）；
    畫面說明名次定義。"""
    L, T = rank_latest(), base_timeline()
    _, _, note = _html_rank_consts()
    p = wait_rank(Page(ctx, server, L, T, "#tab=rank&h=swing"))
    assert p.ev("document.querySelector('#rankDetail .rk-n').textContent") == note   # 名次定義在「數字與說明」內
    p.pg.click('#rank .chip[data-mk="tpex"]'); p.pg.wait_for_timeout(150)
    exp = rank_expected(L, "swing", "tpex")
    assert p.ev("location.hash") == "#tab=rank&mk=tpex&h=swing"
    assert rank_dom(p) == [[r, c, f"{b:.2f}"] for c, b, r in exp[0]][:50]
    assert rank_dom(p)[0][0] == 1 and p.text("#rankCount") == count_text(exp)
    assert set(p.ev("[...document.querySelectorAll('#rankTbl tbody tr.rkrow')].map(r=>r.children[4].innerText)")) == {"上櫃"}
    p.pg.select_option("#rkInd", "金融業"); p.pg.wait_for_timeout(150)
    exp = rank_expected(L, "swing", "tpex", "金融業")
    assert rank_dom(p) == [[r, c, f"{b:.2f}"] for c, b, r in exp[0]]
    assert p.text("#rankCount") == count_text(exp)
    assert p.ev("document.querySelector('#rankDetail .rk-c').textContent") == full_count(exp, "波段")
    assert p.ev("location.hash") == "#tab=rank&mk=tpex&ind=" + urllib.parse.quote("金融業") + "&h=swing"
    assert set(p.ev("[...document.querySelectorAll('#rankTbl tbody tr.rkrow')].map(r=>r.children[3].innerText)")) == {"金融業"}
    # 產業下拉選項＝池內（in_rank_pool===1）個股的既有產業（去重升冪）；只有池外股的產業（2317 的「其他電子業」）不列
    opts = p.ev("[...document.querySelectorAll('#rkInd option')].map(o=>o.value)")
    assert opts == [""] + sorted({v[1] for k, v in L["names"].items() if k in L["stocks"] and L["stocks"][k].get("in_rank_pool") == 1})
    assert "其他電子業" not in opts and L["stocks"]["2317"]["in_rank_pool"] == 0
    assert all(L["names"][k][1] != "其他電子業" for k, s in L["stocks"].items() if s.get("in_rank_pool") == 1)
    p.pg.click('#rank .chip[data-mk="all"]'); p.pg.select_option("#rkInd", ""); p.pg.wait_for_timeout(150)
    assert p.ev("location.hash") == "#tab=rank&h=swing"
    assert not p.errs, p.errs
    p.close()


_IND_Q = urllib.parse.quote("航運業")


@pytest.mark.parametrize("hash_,h,mk,ind,canon", [
    (f"#tab=rank&mk=twse&ind={_IND_Q}&h=mid", "mid", "twse", "航運業", f"#tab=rank&mk=twse&ind={_IND_Q}&h=mid"),
    (f"#tab=rank&h=mid&ind={_IND_Q}&mk=twse", "mid", "twse", "航運業", f"#tab=rank&mk=twse&ind={_IND_Q}&h=mid"),   # 鍵序不同 → 寫回正規序
    ("#tab=rank&mk=tpex", "short", "tpex", "", "#tab=rank&mk=tpex"),
])
def test_rank_hash_direct_open(server, ctx, hash_, h, mk, ind, canon):
    """C1：hash 直開落在正確期間／市場／產業，且 replaceState 寫回正規序（tab、mk、ind、h）；正規序輸入往返不變。"""
    L, T = rank_latest(), base_timeline()
    p = wait_rank(Page(ctx, server, L, T, hash_))
    assert p.ev("document.querySelector('#tabs .tab.active').dataset.tab") == "rank"
    assert p.ev("document.querySelector('#rank .chip[data-h].active').dataset.h") == h
    assert p.ev("document.querySelector('#rank .chip[data-mk].active').dataset.mk") == mk
    assert p.ev("document.querySelector('#rkInd').value") == ind
    exp = rank_expected(L, h, mk, ind)
    assert rank_dom(p) == [[r, c, f"{b:.2f}"] for c, b, r in exp[0]][:50]
    assert p.ev("location.hash") == canon
    assert not p.errs, p.errs
    p.close()


@pytest.mark.parametrize("bad", [
    "#tab=rank&h=xxx&mk=foo&ind=" + urllib.parse.quote("不存在產業"),
    "#tab=rank&mk=TWSE&ind=" + urllib.parse.quote('<img src=x onerror="window.__xss=1">'),
    "#tab=rank&ind=%zz&mk=",
    "#tab=rank&ind=" + "A" * 41,
    "#tab=rank&ind=" + urllib.parse.quote("其他電子業"),     # names 裡有、但只有池外股（2317）→ 不在白名單
])
def test_rank_hash_invalid_silent(server, ctx, bad):
    """C1：非法 h／mk／ind（不在池內產業清單——含只有池外股的產業、注入字串、壞百分比編碼、超長）→ 靜默退回預設（短線／全部／全部）、hash 收斂成 #tab=rank、
    不炸、注入不執行。"""
    L, T = rank_latest(), base_timeline()
    p = wait_rank(Page(ctx, server, L, T, bad))
    assert p.ev("document.querySelector('#rank .chip[data-h].active').dataset.h") == "short"
    assert p.ev("document.querySelector('#rank .chip[data-mk].active').dataset.mk") == "all"
    assert p.ev("document.querySelector('#rkInd').value") == ""
    assert p.ev("location.hash") == "#tab=rank"
    assert p.ev("window.__xss") is None and p.ev("document.querySelectorAll('#main img').length") == 0
    assert len(rank_dom(p)) == 50
    assert not p.errs, p.errs
    p.close()


def test_rank_disclosure_and_disclaimer(server, ctx):
    """C5／C6a（使用者 2026-10-10 指示後的版面）：
    - 常駐只有本期間短語 `.rk-s`＝RANK_DISC_S[h]（三期間逐字），分頁免責與完整句都不在收合時的可見文字；
    - 「數字與說明」details 預設收合；展開後 分頁免責 RANK_WARN_TXT（僅為總分排序、非買賣訊號、非候選名單）、完整句 RANK_DISC_H[h]、
      跨市場句、RANK_MORE_TXT（保留段未驗證／不依卦象吉凶／AI 研判、非保證）、完整計數、名次定義逐字；展開狀態在切期間重繪後保持；
    - 全站 #disc 常駐「非買賣訊號」「AI 研判、非保證」；舊頂部大框與舊常駐行（.rk-line）不存在；1280×900 首屏同時看得到常駐揭露與表頭。"""
    disc, xmkt, note = _html_rank_consts()
    brief, warn, more = _html_rank_brief()
    L, T = rank_latest(), base_timeline()
    p = wait_rank(Page(ctx, server, L, T, "#tab=rank"))
    assert p.ev("document.querySelectorAll('#rankWarn, .rkwarn, #rankDisc .rk-line').length") == 0
    for must in ("僅為總分排序", "非買賣訊號", "非候選名單"):
        assert must in warn, must
    for must in ("不依卦象吉凶", "保留段未驗證", "AI 研判、非保證"):
        assert must in more, must
    for must in ("非買賣訊號", "AI 研判、非保證"):
        assert must in p.text("#disc .discmin"), must
    for h, _ in HORIZONS_PY:
        p.pg.click(f'#rank .chip[data-h="{h}"]'); p.pg.wait_for_timeout(120)
        assert p.text("#rankDisc .rk-s") == brief[h], h
        assert p.ev("document.querySelector('#rankDetail').open") is False
        t = p.text("#rankDisc")
        assert disc[h] not in t and xmkt not in t and warn not in t and note not in t, (h, t)
        top = p.ev("[document.querySelector('#rankDisc').getBoundingClientRect().top, document.querySelector('#rankTbl thead').getBoundingClientRect().bottom, innerHeight]")
        assert 0 <= top[0] and top[1] <= top[2], (h, top)
    for h, _ in HORIZONS_PY:      # 展開一次後切期間：保持展開、內容跟著期間換
        if not p.ev("document.querySelector('#rankDetail').open"):
            p.pg.click("#rankDetail summary"); p.pg.wait_for_timeout(100)
        p.pg.click(f'#rank .chip[data-h="{h}"]'); p.pg.wait_for_timeout(120)
        assert p.ev("document.querySelector('#rankDetail').open") is True, h
        assert p.text("#rankDetail .rk-w") == warn + "。" and p.text("#rankDetail .rk-h") == disc[h], h
        assert p.text("#rankDetail .rk-x") == xmkt and p.text("#rankDetail .rk-dw") == more and p.text("#rankDetail .rk-n") == note
        assert p.text("#rankDetail .rk-c").startswith("完整計數：列入 ")
    assert not p.errs, p.errs
    p.close()


def test_rank_expand_row_and_stock_link(server, ctx):
    """C4：點列展開＝代號／產業／市場／流動性「達門檻」／六爻圖／各爻分數與爻態（LINE_NAMES／STATE_TXT 同源）／候選變化天數／未知／覆蓋；
    不出現「連續確認天數」；正式卦缺時卦欄標「暫定」；連到診個股的 href＝#tab=stock&code=（波段帶 &h=），點了真的切到該檔。"""
    L, T = rank_latest(), base_timeline()
    L["stocks"]["5100"]["swing"]["sk"] = "1,0,0,0,0,2"
    L["stocks"]["5100"]["swing"]["unk"] = [0, 0, 1, 0, 0, 0]
    L["stocks"]["5100"]["swing"]["bs"] = 99.0      # 讓 5100 在波段榜首（預設只顯示前 50）
    p = wait_rank(Page(ctx, server, L, T, "#tab=rank"))
    first = p.ev("document.querySelector('#rankTbl tbody tr.rkrow').dataset.code")
    assert first == "00631L"
    assert "暫定" in p.ev("document.querySelector('#rankTbl tbody tr.rkrow').children[5].innerText")
    p.pg.click('#rank .chip[data-h="swing"]'); p.pg.wait_for_timeout(120)
    p.pg.click('#rankTbl tr.rkrow[data-code="5100"] td:first-child'); p.pg.wait_for_selector("tr.rkx", timeout=5000)
    x = p.text("tr.rkx")
    for must in ("代號 5100", "產業 電子業", "市場 上櫃", "流動性：達門檻", "覆蓋 完整", "候選變化天數", "上 外部環境", "初 營運基礎",
                 "陽（較有利上漲）"):
        assert must in x, must
    assert "連續確認天數" not in p.text("#main")
    cells = p.ev("[...document.querySelectorAll('tr.rkx tbody tr')].map(r=>[...r.children].map(c=>c.innerText))")
    assert len(cells) == 6 and cells[0][0] == "上 外部環境" and cells[0][3] == "2" and cells[5][3] == "1" and cells[3][4] == "未知"
    assert p.ev("document.querySelectorAll('tr.rkx .hexfig .yao').length") == 6
    assert p.ev("document.querySelector('tr.rkx a.rkgo').getAttribute('href')") == "#tab=stock&code=5100&h=swing"
    p.pg.click('#rankTbl tr.rkrow[data-code="5100"] td:first-child'); p.pg.wait_for_timeout(100)   # 再點收合
    assert p.ev("document.querySelectorAll('tr.rkx').length") == 0
    p.pg.click('#rankTbl tr.rkrow[data-code="5100"] td:first-child'); p.pg.wait_for_selector("tr.rkx a.rkgo", timeout=5000)
    p.pg.click("tr.rkx a.rkgo"); p.pg.wait_for_selector("#stockCard", timeout=5000)
    assert p.ev("document.querySelector('#tabs .tab.active').dataset.tab") == "stock"
    assert p.text("#stockCard h2").startswith("5100")
    assert not p.errs, p.errs
    p.close()


def test_rank_injection_escaped(server, ctx):
    """C7：池內股的股名、產業、卦名（name／namep）帶 `<img onerror>` → 榜單、產業下拉、展開列全部字面顯示、零 img、__xss 未觸發。"""
    L, T = rank_latest(), base_timeline()
    L["names"]["5100"] = [X_INJ, X_INJ]
    for h in ("short", "swing", "mid"):
        L["stocks"]["5100"][h]["name"] = L["stocks"]["5100"][h]["namep"] = X_INJ
    p = wait_rank(Page(ctx, server, L, T, "#tab=rank"))
    row = p.ev("[...document.querySelector('#rankTbl tr.rkrow[data-code=\"5100\"]').children].map(c=>c.innerText)")
    assert row[2].startswith(X_INJ) and row[3] == X_INJ and row[5].startswith(X_INJ)
    assert X_INJ in p.ev("[...document.querySelectorAll('#rkInd option')].map(o=>o.textContent)")
    p.pg.click('#rankTbl tr.rkrow[data-code="5100"] td:first-child'); p.pg.wait_for_selector("tr.rkx", timeout=5000)
    assert X_INJ in p.text("tr.rkx")
    p.pg.select_option("#rkInd", X_INJ); p.pg.wait_for_timeout(150)
    assert [r[1] for r in rank_dom(p)] == ["5100"]
    assert p.ev("window.__xss") is None and p.ev("document.querySelectorAll('#main img').length") == 0
    assert not p.errs, p.errs
    p.close()


def test_rank_forbidden_words_zero(server, ctx):
    """C1／C5：分頁免責兩段（details 內 .rk-w 刻意寫「非候選名單」、.rk-dw 刻意寫「不依卦象吉凶」）與全站 #disc 以外，
    排序分頁可見文字（details 展開、展開一列）零禁用詞（S2-5＋#53 清單，另加 候選／推薦／強勢／選多空／連續確認天數）；三期間皆檢。"""
    L, T = rank_latest(), base_timeline()
    p = wait_rank(Page(ctx, server, L, T, "#tab=rank"))
    for h, _ in HORIZONS_PY:
        p.pg.click(f'#rank .chip[data-h="{h}"]'); p.pg.wait_for_timeout(120)
        if not p.ev("document.querySelector('#rankDetail').open"):
            p.pg.click("#rankDetail summary"); p.pg.wait_for_timeout(100)
        p.pg.click("#rankTbl tbody tr.rkrow td:first-child"); p.pg.wait_for_selector("tr.rkx", timeout=5000)
        assert p.text("#rankDetail .rk-h")      # details 確實展開、完整句在掃描範圍內
        rest = p.text("#main").replace(p.text("#rankDisc .rk-w"), "").replace(p.text("#rankDisc .rk-dw"), "")
        rest = scrub_ok(rest.replace("候選變化", ""))   # 「候選變化天數」是 sk 的既定欄名（C4）；借券賣出餘額以精確片語放行
        hits = [w for w in RANK_FORBID if w in rest]
        assert not hits, (h, hits)
    assert not p.errs, p.errs
    p.close()


@pytest.mark.parametrize("width", [375, 390, 1280])
def test_rank_widths_no_horizontal_overflow(server, browser, width):
    """C8：375／390／1280 × 三期間 × 市場篩選 scrollWidth<=innerWidth（含展開一列後）；榜單表包 .tblwrap；
    ≤480px 可見欄只剩 名次／股名／卦／總分（代號併入股名第二行）。"""
    c = browser.new_context(viewport={"width": width, "height": 900})
    L, T = rank_latest(), base_timeline()
    try:
        for h, _ in HORIZONS_PY:
            for mk in ("all", "twse", "tpex"):
                hs = "#tab=rank" + (f"&mk={mk}" if mk != "all" else "") + (f"&h={h}" if h != "short" else "")
                p = wait_rank(Page(c, server, L, T, hs))
                assert p.ev("document.querySelector('#rankTbl').closest('.tblwrap') !== null")
                sw, iw = p.ev("[document.documentElement.scrollWidth, innerWidth]")
                assert sw <= iw, (width, hs, sw, iw)
                vis = p.ev("[...document.querySelectorAll('#rankTbl thead th')].filter(t=>t.offsetParent!==null&&t.getBoundingClientRect().width>0).map(t=>t.innerText)")
                # 揭露與榜單表頭可同屏：揭露框頂到表頭底的距離 ≤ 667px（常見小手機視窗高）；1280 另在 test_rank_disclosure_and_disclaimer 驗首屏
                span = p.ev("document.querySelector('#rankTbl thead').getBoundingClientRect().bottom - document.querySelector('#rankDisc').getBoundingClientRect().top")
                assert 0 < span <= 667, (width, hs, span)
                # PR-74c 版面整理目標：三寬度首屏（高 900）即看得到期間 chips 與榜單表頭
                tb = p.ev("[document.querySelector('#rank .chips').getBoundingClientRect().top, document.querySelector('#rankTbl thead').getBoundingClientRect().bottom, innerHeight]")
                assert 0 <= tb[0] and tb[1] <= tb[2], (width, hs, tb)
                if width <= 480:
                    assert vis == ["名次", "股名", "卦", "總分"], (width, vis)
                    tw = p.ev("(()=>{const w=document.querySelector('#rankTbl').closest('.tblwrap');return [w.scrollWidth,w.clientWidth]})()")
                    assert tw[0] <= tw[1], (width, hs, tw)          # 四欄不需要橫捲就全部看得到
                else:
                    assert vis == ["名次", "代號", "股名", "產業", "市場", "卦", "六爻", "總分"], (width, vis)
                p.pg.click("#rankTbl tbody tr.rkrow td:first-child"); p.pg.wait_for_selector("tr.rkx", timeout=5000)
                sw, iw = p.ev("[document.documentElement.scrollWidth, innerWidth]")
                assert sw <= iw, (width, hs, "expanded", sw, iw)
                if width <= 480:
                    tw = p.ev("(()=>{const w=document.querySelector('#rankTbl').closest('.tblwrap');return [w.scrollWidth,w.clientWidth]})()")
                    assert tw[0] <= tw[1], (width, hs, "expanded", tw)   # 展開列不撐寬榜單（總分欄不被擠出）
                assert not p.errs, (width, hs, p.errs)
                p.close()
    finally:
        c.close()


def test_four_tabs_console_clean(server, ctx):
    """C8：四個分頁逐一點擊（含排序分頁三期間與市場篩選），console error／pageerror 為 0；切回觀大勢／診個股時波段不出 bs（74b 守門仍成立）。"""
    L, T = rank_latest(), base_timeline()
    p = Page(ctx, server, L, T).wait_card()
    for t in ("stock", "guide", "pick", "rank", "market", "rank"):
        p.pg.click(f'#tabs .tab[data-tab="{t}"]'); p.pg.wait_for_timeout(200)
        assert p.ev("document.querySelector('#tabs .tab.active').dataset.tab") == t
    for h, _ in HORIZONS_PY:
        p.pg.click(f'#rank .chip[data-h="{h}"]'); p.pg.wait_for_timeout(100)
        p.pg.click('#rank .chip[data-mk="tpex"]'); p.pg.wait_for_timeout(100)
    p.pg.click('#tabs .tab[data-tab="market"]'); p.pg.wait_for_timeout(200)
    assert p.ev("document.querySelectorAll('#main .bs, #main .bsv, #main .rkbs').length") == 0
    assert not p.errs, p.errs
    p.close()


def test_rank_without_latest(server, ctx):
    """latest.json 讀不到時排序分頁與其他依賴資料的分頁一樣只出一行錯誤、不炸。"""
    L, T = rank_latest(), base_timeline()
    p = Page(ctx, server, L, T, "#tab=rank", latest_status=404)
    p.pg.wait_for_selector("#main .err", timeout=10000)
    assert "讀不到 data/web/latest.json" in p.text("#main")
    assert not [e for e in p.errs if "404" not in e], p.errs     # 404 本身會留一筆資源載入錯誤（預期）；不得有 pageerror
    p.close()


# ---------- PR-75a：個股代號外連 Yahoo 股市（使用者 2026-10-11 指示；驗收條件 Y1–Y4） ----------
YQ = "https://tw.stock.yahoo.com/quote/"
CSP_75A = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
           "object-src 'none'; base-uri 'none'; form-action 'none'; connect-src 'self' https://api.github.com")


def yq_attrs(p: Page, sel):
    """sel 命中的每個 a.yq：[href, target, rel, 文字]。"""
    return p.ev("s => [...document.querySelectorAll(s)].map(a => [a.getAttribute('href'), a.getAttribute('target'), a.getAttribute('rel'), a.textContent])", sel)


def yq_stub(ctx):
    """popup 導向 Yahoo 時餵本機 stub（沙箱無外網；也證明連結真的開了新分頁、去的是該檔 URL）。"""
    ctx.route("https://tw.stock.yahoo.com/**", lambda r: r.fulfill(status=200, content_type="text/html", body="<!doctype html><title>yq</title>"))


def test_yahoo_links_three_places(server, ctx, browser):
    """Y1：總分排序榜單代號（寬版代號欄＋≤480px 併入股名第二行那處）、展開列代號、診個股卦象卡代號皆為
    <a href=YQ+代號 target=_blank rel="noopener noreferrer">；觀大勢不出現 a.yq；CSP meta 逐字不變。"""
    L, T = rank_latest(), base_timeline()
    p = wait_rank(Page(ctx, server, L, T, "#tab=rank"))
    assert p.ev("document.querySelector('meta[http-equiv=\"Content-Security-Policy\"]').content") == CSP_75A
    codes = p.ev("[...document.querySelectorAll('#rankTbl tbody tr.rkrow')].map(r => r.dataset.code)")
    assert len(codes) == 50
    for col in ("td.rk-opt a.yq", ".rk-c2 a.yq"):
        got = yq_attrs(p, f"#rankTbl tbody tr.rkrow {col}")
        assert got == [[YQ + c, "_blank", "noopener noreferrer", c] for c in codes], col
    assert "00631L" in codes and [YQ + "00631L", "_blank", "noopener noreferrer", "00631L"] in yq_attrs(p, "#rankTbl td.rk-opt a.yq")
    p.pg.click('#rankTbl tr.rkrow[data-code="5100"] td:first-child'); p.pg.wait_for_selector("tr.rkx", timeout=5000)
    assert yq_attrs(p, "tr.rkx a.yq") == [[YQ + "5100", "_blank", "noopener noreferrer", "5100"]]
    assert "代號 5100" in p.text("tr.rkx")
    p.close()
    p = Page(ctx, server, L, T, "#tab=stock&code=2330").wait_card()
    assert yq_attrs(p, "#stockCard h2 a.yq") == [[YQ + "2330", "_blank", "noopener noreferrer", "2330"]]
    assert p.text("#stockCard h2").startswith("2330 台積電")
    p.pg.click('#tabs .tab[data-tab="market"]'); p.pg.wait_for_timeout(200)
    assert p.ev("document.querySelectorAll('#main a.yq').length") == 0          # 大盤列不是個股、不加連結
    assert not p.errs, p.errs
    p.close()
    c = browser.new_context(viewport={"width": 375, "height": 900})
    try:
        p = wait_rank(Page(c, server, L, T, "#tab=rank"))
        vis = p.ev("[...document.querySelectorAll('#rankTbl tbody tr.rkrow a.yq')].filter(a => a.offsetParent !== null).map(a => a.closest('td,span').className)")
        assert len(vis) == 50 and set(vis) == {"rk-c2"}, vis[:3]       # 375：代號欄隱藏，可見連結只在股名第二行
        p.close()
    finally:
        c.close()


@pytest.mark.parametrize("width", [1280, 375])
def test_yahoo_link_click_no_expand(server, browser, width):
    """Y2：點代號連結只開新分頁（popup URL＝YQ+代號），不展開／收合榜單列、不改 hash、主頁不發新請求；點列其他位置仍展開；
    展開列內的代號連結點了不收合；鍵盤 Enter 同；診個股卦象卡代號點了不改 hash。"""
    c = browser.new_context(viewport={"width": width, "height": 900})
    yq_stub(c)
    L, T = rank_latest(), base_timeline()
    try:
        p = wait_rank(Page(c, server, L, T, "#tab=rank&mk=tpex"))
        sel = '#rankTbl tr.rkrow[data-code="5100"] ' + ("td.rk-opt a.yq" if width > 480 else ".rk-c2 a.yq")
        h0, n0 = p.ev("location.hash"), len(p.reqs)
        with c.expect_page() as pop:
            p.pg.click(sel)
        pg2 = pop.value; pg2.wait_for_load_state()
        assert pg2.url == YQ + "5100"
        pg2.close()
        p.pg.wait_for_timeout(150)
        assert p.ev("document.querySelectorAll('tr.rkx').length") == 0
        assert not p.ev("document.querySelector('#rankTbl tr.rkrow[data-code=\"5100\"]').classList.contains('open')")
        assert p.ev("location.hash") == h0 and len(p.reqs) == n0, p.reqs[n0:]
        p.pg.click('#rankTbl tr.rkrow[data-code="5100"] td:first-child'); p.pg.wait_for_selector("tr.rkx", timeout=5000)
        with c.expect_page() as pop:
            p.pg.click("tr.rkx a.yq")
        pop.value.close(); p.pg.wait_for_timeout(150)
        assert p.ev("document.querySelectorAll('tr.rkx').length") == 1         # 展開列內的代號連結不收合
        p.pg.focus(sel)
        with c.expect_page() as pop:
            p.pg.keyboard.press("Enter")
        pop.value.close(); p.pg.wait_for_timeout(150)
        assert p.ev("document.querySelectorAll('tr.rkx').length") == 1         # 鍵盤 Enter 也不收合
        assert p.ev("location.hash") == h0
        assert not p.errs, p.errs
        p.close()
        p = Page(c, server, L, T, "#tab=stock&code=2330").wait_card()
        h0 = p.ev("location.hash")
        with c.expect_page() as pop:
            p.pg.click("#stockCard h2 a.yq")
        assert pop.value.url == YQ + "2330"
        pop.value.close(); p.pg.wait_for_timeout(150)
        assert p.ev("location.hash") == h0 and p.ev("document.querySelector('#tabs .tab.active').dataset.tab") == "stock"
        assert not p.errs, p.errs
        p.close()
    finally:
        c.close()


def test_yahoo_bad_code_no_link_escaped(server, ctx):
    """Y1／Y4：不過 CODE_RE 的代號（fixture 注入：小寫、7 位、帶 <img onerror>）照舊列入榜單但只顯示 esc 後的文字、不產生 a 元素，
    __xss 未觸發、#main 零 img；合法代號照常有連結。"""
    L, T = rank_latest(), base_timeline()
    bad = ["abcd", "1234567", X_INJ]
    for i, code in enumerate(bad):
        L["stocks"][code] = {"market": "twse", "in_rank_pool": 1, "short": entry(1, bs=99.0 - i), "swing": entry(14), "mid": entry(34)}
        L["names"][code] = [f"壞{i}", "電子業"]
    p = wait_rank(Page(ctx, server, L, T, "#tab=rank"))
    rows = p.ev("""[...document.querySelectorAll('#rankTbl tbody tr.rkrow')].slice(0, 3).map(r =>
      [r.dataset.code, r.querySelectorAll('a').length, r.children[1].textContent, r.querySelector('.rk-c2').textContent])""")
    assert rows == [[c, 0, c, c] for c in bad], rows
    assert p.ev("window.__xss") is None and p.ev("document.querySelectorAll('#main img').length") == 0
    assert p.ev("document.querySelectorAll('#rankTbl tbody tr.rkrow a.yq').length") == 2 * 50 - 2 * 3   # 其餘 47 列各兩處
    assert not p.errs, p.errs
    p.close()


# ---------- 裁定 #75 PR-75d：六爻表逐爻顯示子指標原始值（本爻依據；docs/P4-PREVIEW.md §13、驗收條件 D1–D8＋使用者 2026-10-11 裁示） ----------
IND_FX = json.loads((ROOT / "tests" / "fixtures" / "ind_23_market_2026-10-08.json").read_text(encoding="utf-8"))
IND_OFF = "指標資料與分數日期不一致，暫不顯示本爻依據。"
IND_COLS = ["項目", "數值", "口徑／備註"]
# 2330 10-08 短線六爻表（初→上；[項目, 數值, 口徑／備註]）——與 tests/explain_cases.mjs 的 IND_2330_S 相同
IND_2330_S = [
    [["營收資料月", "2026-08", "當日可得的最新月"], ["單月營收年增率", "+53.32%", ""], ["營收加速度", "+24.45 個百分點", "近 3 月合計年增率減前 3 月合計年增率"]],
    [["收盤距 5 日均線", "−0.35%", ""], ["收盤距 20 日均線", "+3.04%", ""], ["20 日均線 5 日變化", "+1.47%", ""], ["高低點結構", "未成明確型態", "看近 20 日、擺動點前後 2 根確認"]],
    [["10 日超額報酬", "+0.49 個百分點", "個股 +3.66%、加權指數 +3.17%"], ["5 日超額報酬", "−0.39 個百分點", "個股 +1.59%、加權指數 +1.99%"],
     ["10 日對同產業超額", "+2.66 個百分點", "同產業報酬中位數 +0.99%（96 檔，含本股）"], ["5 日超額加速度", "−1.27 個百分點", "近 5 日超額減前 5 日超額"]],
    [["當日量價情境", "其他", "當日量為前 20 日均量的 1.05 倍；當日跌 1.35%；回檔看近 5 日"], ["5 日平均收盤位置", "0.581", "0＝收在當日最低、1＝收在當日最高"],
     ["延續（基準 20 日、確認 3 日）", "確認窗未滿", "最近一次突破或跌破事件在 2 個交易日前"]],
    [["外資 5 日淨賣超", "11,282 張（占同期成交 10.90%）", "同期成交 103,481 張"], ["外資 3 日淨賣超", "15,139 張（占同期成交 24.86%）", "同期成交 60,888 張"],
     ["投信 5 日淨買超", "1,857 張（占同期成交 1.79%）", "同期成交 103,481 張"], ["投信 3 日淨買超", "1,014 張（占同期成交 1.67%）", "同期成交 60,888 張"],
     ["外資 5 日買超天數", "1 日", "5 日中外資買超的日數"], ["融資餘額 5 日變化", "+3.03%", "30,658 → 31,586 張；同期股價 +1.59%；融資增加且同期股價上漲，記中性"],
     ["借券賣出餘額 5 日變化", "−0.0085%", "14,198,514 → 11,985,514 股；變化量占發行股數"]],
    [["所屬大盤方向分數", "51.74", "上市・短線"], ["同產業 5 日報酬相對加權指數", "−2.79 個百分點", "同產業中位數 −0.80%（含本股）、加權指數 +1.99%"],
     ["產業內站上 20 日均線家數比", "70.8%", ""]],
]
TBL_JS = "el => el ? [...el.querySelectorAll('table.indtbl tbody tr')].map(r => [r.querySelector('.ind-i').childNodes[0].textContent, r.querySelector('.ind-v').textContent, r.querySelector('td.ind-n').textContent]) : null"


def ind_fx(date=LAST, sha=B, **over):
    """fixture 分片：10-08 逐值副本，date／params_sha 換成測試 latest.json 的值（預設一致）。over：key → 改寫函式或整檔字串。"""
    out = {}
    for k in ("23", "market"):
        j = copy.deepcopy(IND_FX[k]); j["date"], j["params_sha"] = date, sha
        out[k] = j
    for k, f in over.items():
        out[k] = f(out[k]) if callable(f) else f
    return out


def open_lexps(p: Page, sel="#stockCard"):
    """點開卡內六個爻列（.lexp 展開）。"""
    for i in range(6):
        p.pg.click(f'{sel} tr.lrow[data-i="{i}"] td:first-child'); p.pg.wait_for_timeout(30)
    p.pg.wait_for_timeout(250)


def ind_texts(p: Page, sel="#stockCard"):
    """各爻依據容器的可見文字（初→上；空容器回 ""）。"""
    return p.ev("s => [0,1,2,3,4,5].map(i => { const e = document.querySelector(s + ' .lexp[data-i=\"' + i + '\"] .ind'); return e ? e.innerText : null; })", sel)


def ind_tables(p: Page, sel="#stockCard"):
    """各爻依據表（初→上）：每列 [項目, 數值, 口徑／備註]（DOM textContent，不受寬度影響）；無表 → None。"""
    return [p.pg.eval_on_selector(f'{sel} .lexp[data-i="{i}"] .ind', TBL_JS) if p.ev(f"!!document.querySelector('{sel} .lexp[data-i=\"{i}\"] .ind table')") else None
            for i in range(6)]


def card_tables(p: Page, k: int):
    return [p.ev(f"(() => {{ const e = document.querySelectorAll('#main .card')[{k}].querySelector('.lexp[data-i=\"{i}\"] .ind'); return ({TBL_JS})(e && e.querySelector('table') ? e : null); }})()")
            for i in range(6)]


def test_ind_stock_on_demand_cache_and_2330(server, ctx):
    """D1／D2／D5＋裁示 1：首屏（觀大勢）與未查詢的診個股不抓分片；查 2330 才抓 23.json 一次；同分片的 2317、切期間不再抓；
    六爻展開後每爻是一張「項目｜數值｜口徑／備註」小表，2330 短線六爻表逐格＝§13.3 數字；不出 ATR 倍數與「以 ATR14 計」、不附免責句；名詞說明有還原價口徑。"""
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, ind=ind_fx()).wait_card()
    first = [urllib.parse.urlsplit(u).path for u, _, _ in p.reqs]
    assert p.ind_reqs == [] and not any("/data/web/ind/" in u for u in first), first
    p.pg.click('#tabs .tab[data-tab="stock"]'); p.pg.wait_for_selector("#code", timeout=5000); p.pg.wait_for_timeout(200)
    assert p.ind_reqs == []
    p.pg.fill("#code", "2330"); p.pg.click("#go"); p.pg.wait_for_selector("#stockCard .chg", timeout=5000); p.pg.wait_for_timeout(300)
    assert p.ind_reqs == ["23"]
    open_lexps(p)
    assert ind_tables(p) == IND_2330_S
    assert p.ev("[...document.querySelectorAll('#stockCard .lexp .ind')].map(e => e.querySelector('.ind-h').innerText)") == ["本爻依據"] * 6
    assert p.ev("[...document.querySelectorAll('#stockCard .ind table.indtbl')].every(t => t.closest('.tblwrap') && [...t.querySelectorAll('thead th')].map(h => h.innerText).join('|') === '項目|數值|口徑／備註')")
    whole = "\n".join(ind_texts(p))
    assert "ATR" not in whole and "描述性資料" not in whole and "非買賣訊號" not in whole and "借券餘額" not in whole
    terms = p.ev("document.querySelector('#termsBody').textContent")
    assert "還原（後復權）價" in terms and "借券賣出餘額與發行股數以股計" in terms and "四捨五入到整張" in terms
    for h in ("swing", "mid", "short"):
        p.pg.click(f'#main .chip[data-h="{h}"]'); p.pg.wait_for_timeout(150)
    p.pg.fill("#code", "2317"); p.pg.click("#go"); p.pg.wait_for_selector("#stockCard .chg", timeout=5000); p.pg.wait_for_timeout(300)
    open_lexps(p)
    assert p.ind_reqs == ["23"] and all(ind_tables(p))     # 同分片只抓一次、2317 也有依據表
    assert not forbid_hits(p), forbid_hits(p)
    assert not p.errs, p.errs
    p.close()


def test_ind_market_lazy_on_first_expand(server, ctx):
    """D1／D2：觀大勢載入不抓 market.json；第一次展開某爻才抓、只抓一次；上市與上櫃兩張卡都有大盤依據表（讀 market.json）。"""
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, ind=ind_fx()).wait_card()
    assert p.ind_reqs == []
    p.pg.click('#main .card >> nth=0 >> tr.lrow[data-i="0"] td:first-child'); p.pg.wait_for_timeout(400)
    assert p.ind_reqs == ["market"]
    for i in range(1, 6):
        p.pg.click(f'#main .card >> nth=0 >> tr.lrow[data-i="{i}"] td:first-child'); p.pg.wait_for_timeout(20)
    p.pg.click('#main .card >> nth=1 >> tr.lrow[data-i="5"] td:first-child'); p.pg.wait_for_timeout(300)
    t0, t1 = card_tables(p, 0), card_tables(p, 1)
    assert t0[0][0] == ["加權指數收盤", "49,313.44", "指數無還原"] and t0[0][1] == ["收盤距 5 日均線", "−0.23%", ""], t0[0]
    assert ["VIX（百分位窗 250 日）", "歷史不足", ""] in t0[4] and ["美元兌台幣 5 個觀測日變化", "−0.14%", "匯率對齊日 2026-10-07"] in t0[5]
    assert not any(r[0].startswith("S&P 500 距") for r in t0[5])                    # 使用者裁示「S&P 那列拿掉」
    assert "ATR" not in json.dumps([t0, t1], ensure_ascii=False)                     # 本爻依據零 ATR 倍數（無例外）
    assert ["外資 5 日淨賣超", "占市場成交金額 0.41%", ""] in t0[3]
    assert t1[5][0] == ["美股對齊日", "2026-10-07", "台北當日 08:00 前已收盤的最近美股交易日"]
    assert p.ind_reqs == ["market"]
    assert not p.errs, p.errs
    p.close()


@pytest.mark.parametrize("which", ["date", "sha"])
def test_ind_mismatch_neutral_sentence(server, ctx, which):
    """D3：分片 date 或 params_sha 與 latest.json 不同 → 每爻只顯示中性一句、不出任何依據表；卦象表其他內容照常。"""
    L, T = scen("1_none")
    ind = ind_fx(date="2026-09-25") if which == "date" else ind_fx(sha=A)
    p = Page(ctx, server, L, T, "#tab=stock&code=2330", ind=ind).wait_card()
    open_lexps(p)
    assert ind_texts(p) == [IND_OFF] * 6 and ind_tables(p) == [None] * 6
    assert "53.32" not in p.text("#stockCard") and p.ev("document.querySelectorAll('#stockCard tr.lrow').length") == 6
    assert not p.errs, p.errs
    p.close()


def test_ind_404_bad_and_null_horizon_silent(server, ctx):
    """D3：分片 404／壞 JSON／schema 不符 → 靜默（依據容器全空、不出任何字）；某期間列為 null（mismatch 剔除）→ 該期間不顯示、其他期間照顯示。
    404 只留瀏覽器自己的資源載入錯誤一筆，不得有 pageerror。"""
    L, T = scen("1_none")
    for ind, label in (({"market": IND_FX["market"]}, "404"), (ind_fx(**{"23": "{bad json"}), "bad"),
                       (ind_fx(**{"23": lambda j: dict(j, schema=2)}), "schema")):
        p = Page(ctx, server, L, T, "#tab=stock&code=2330", ind=ind).wait_card()
        open_lexps(p)
        assert ind_texts(p) == [""] * 6, (label, ind_texts(p))
        assert p.ev("[...document.querySelectorAll('#stockCard .ind')].every(e => getComputedStyle(e).display === 'none')"), label
        assert len(p.ev("[...document.querySelectorAll('#stockCard .lexp .rule')]")) == 6
        assert not [e for e in p.errs if not ("404" in e and label == "404")], (label, p.errs)
        p.close()

    def null_swing(j):
        j["stocks"]["2330"]["swing"] = None
        return j
    p = Page(ctx, server, L, T, "#tab=stock&code=2330&h=swing", ind=ind_fx(**{"23": null_swing})).wait_card()
    open_lexps(p)
    assert ind_texts(p) == [""] * 6
    p.pg.click('#main .chip[data-h="short"]'); p.pg.wait_for_selector("#stockCard .chg", timeout=5000); p.pg.wait_for_timeout(200)
    open_lexps(p)
    assert ind_tables(p) == IND_2330_S and p.ind_reqs == ["23"]
    assert not p.errs, p.errs
    p.close()


def test_ind_missing_codes_plain_words(server, ctx):
    """D4：x 的缺值代碼在畫面上轉白話（E 無信用交易資格／Z 分母為零／H 歷史不足／M 缺資料／表外→原因未登錄），項目照帶窗長，不出現代碼本身。"""
    def patch(j):
        r = j["stocks"]["2330"]["short"]; c = j["cols"][str(r[0])]
        for n, v in {"5D.margin_scenario": "E", "1A.revenue_accel": "Z", "2A.dist_ma_short": "H", "5E.short_sale_change": "M",
                     "6A.market_direction": "Q", "3A.excess_long": "H", "5A.foreign_strength_long": "H"}.items():
            r[1][c["x"].index(n)] = v
        return j
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, "#tab=stock&code=2330", ind=ind_fx(**{"23": patch})).wait_card()
    open_lexps(p)
    t = ind_tables(p)
    assert t[0][2] == ["營收加速度", "分母為零", "近 3 月合計年增率減前 3 月合計年增率"] and t[1][0] == ["收盤距 5 日均線", "歷史不足", ""]
    assert t[2][0] == ["10 日超額報酬", "歷史不足", ""] and t[4][5] == ["融資餘額 5 日變化", "無信用交易資格", ""]
    assert t[4][6] == ["借券賣出餘額 5 日變化", "缺資料", ""] and t[5][0] == ["所屬大盤方向分數", "原因未登錄", "上市・短線"]
    assert t[4][0] == ["外資 5 日淨買賣超", "歷史不足", ""]          # 缺值時方向未知 → 中性項目名，不預設「淨買超」
    assert not any(c[1] in ("E", "Z", "H", "M", "Q") for rows in t for c in rows), t
    assert not p.errs, p.errs
    p.close()


def test_ind_market_net_missing_neutral(server, ctx):
    """PR-75e（F2）：大盤四爻「外資／投信 N 日淨買賣超」x 缺值時方向未知 → 項目名寫中性「淨買賣超」、數值寫白話，
    不得出現「淨買超／淨賣超」（同個股五爻的中性化；index.html indMarketRows i === 3）。上市、上櫃兩張卡都驗。"""
    def patch(j):
        for k in ("twse|short", "tpex|short"):
            r = j["rows"][k]; c = j["cols"][str(r[0])]
            r[1][c["x"].index("4A.foreign_net_ratio")] = "H"
            r[1][c["x"].index("4B.trust_net_ratio")] = "M"
        return j
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, ind=ind_fx(market=patch)).wait_card()
    for k in (0, 1):
        p.pg.click(f'#main .card >> nth={k} >> tr.lrow[data-i="3"] td:first-child'); p.pg.wait_for_timeout(400)
    for k in (0, 1):
        t3 = card_tables(p, k)[3]
        assert ["外資 5 日淨買賣超", "歷史不足", ""] in t3 and ["投信 5 日淨買賣超", "缺資料", ""] in t3, (k, t3)
        items = [r[0] for r in t3]
        assert not any("淨買超" in it or "淨賣超" in it for it in items), (k, items)
    assert p.ind_reqs == ["market"]
    assert not p.errs, p.errs
    p.close()


def ind_inject():
    def f(j):
        r = j["stocks"]["2330"]["short"]; c = j["cols"][str(r[0])]
        r[2][c["a"].index("1.rev_ym")] = X_INJ                      # indStr 收 ≤40 字（X_INJ 37 字）
        return j

    def g(j):
        for k in j["rows"]:
            row = j["rows"][k]; c = j["cols"][str(row[0])]
            row[2][c["a"].index("6.us_asof")] = "<b>x</b>"
            row[2][c["a"].index("6.fx_asof")] = "<i>y</i>"
        return j
    return ind_fx(**{"23": f, "market": g})


def test_ind_injection_escaped(server, ctx):
    """D6：分片內自由字串欄位（營收資料月、美股／匯率對齊日）帶 HTML → 依據表格內以字面顯示、零 img／b／i 元素、__xss 未觸發。"""
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, "#tab=stock&code=2330", ind=ind_inject()).wait_card()
    open_lexps(p)
    assert ind_tables(p)[0][0] == ["營收資料月", X_INJ, "當日可得的最新月"]
    assert p.ev("window.__xss") is None and p.ev("document.querySelectorAll('#stockCard .ind img, #stockCard .ind td b, #stockCard .ind td i').length") == 0
    p.pg.click('#tabs .tab[data-tab="market"]'); p.wait_card()
    p.pg.click('#main .card >> nth=0 >> tr.lrow[data-i="5"] td:first-child'); p.pg.wait_for_timeout(400)
    t = card_tables(p, 0)[5]
    assert t[0][1] == "<b>x</b>" and t[-1][2] == "匯率對齊日 <i>y</i>", t
    assert p.ev("document.querySelectorAll('#main .ind td b, #main .ind td i, #main img').length") == 0
    assert not p.errs, p.errs
    p.close()


def test_ind_injection_guard_alive_mutation(server, ctx):
    """D8 突變（DOM 側）：依據表的數值格／口徑格不過 esc 的 index.html → 同一組注入**會**變成元素（img onerror 觸發、b／i 出現），證明上一支不是因為沒渲染才綠。"""
    src = (ROOT / "index.html").read_text(encoding="utf-8")
    needle = '`<td class="ind-v">${esc(v)}</td><td class="ind-n">${esc(n)}</td></tr>`'
    assert src.count(needle) == 1
    mutated = src.replace(needle, '`<td class="ind-v">${v}</td><td class="ind-n">${n}</td></tr>`')
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, "#tab=stock&code=2330", ind=ind_inject(), html=mutated).wait_card()
    open_lexps(p)
    p.pg.wait_for_timeout(300)
    assert p.ev("window.__xss") == 1 and p.ev("document.querySelectorAll('#stockCard .ind img').length") == 1
    p.close()
    p = Page(ctx, server, L, T, "", ind=ind_inject(), html=mutated).wait_card()
    p.pg.click('#main .card >> nth=0 >> tr.lrow[data-i="5"] td:first-child'); p.pg.wait_for_timeout(400)
    assert p.ev("document.querySelectorAll('#main .ind td b, #main .ind td i').length") >= 2
    p.close()


def test_ind_rank_expand_and_switch(server, ctx):
    """D1／D2 總分排序（§13.4 第 4 項：使用者 2026-10-11 裁示保留）：展開某列才抓該檔分片、展開列內有六爻依據表（上→初，各附爻名）；
    開關 RANK_IND_ON=false（route 改寫 index.html）→ 不出清單、不抓分片。"""
    L, T = rank_latest(), base_timeline()
    p = wait_rank(Page(ctx, server, L, T, "#tab=rank&ind=" + urllib.parse.quote("半導體業"), ind=ind_fx()))
    assert [r[1] for r in rank_dom(p)] == ["2330"] and p.ind_reqs == []
    p.pg.click('#rankTbl tr.rkrow[data-code="2330"] td:first-child'); p.pg.wait_for_selector("tr.rkx", timeout=5000); p.pg.wait_for_timeout(400)
    assert p.ind_reqs == ["23"]
    heads = p.ev("[...document.querySelectorAll('tr.rkx .indlist .ind')].map(e => e.querySelector('.ind-h').innerText)")
    assert heads == ["上 外部環境", "五 籌碼供需", "四 量價確認", "三 相對動能", "二 價格趨勢", "初 營運基礎"], heads
    tabs = p.ev(f"[...document.querySelectorAll('tr.rkx .indlist .ind')].map({TBL_JS})")
    assert tabs == IND_2330_S[::-1]
    assert "價格類百分比為還原價口徑" in p.text("tr.rkx .indlist .k")
    p.pg.click('#rankTbl tr.rkrow[data-code="2330"] td:first-child'); p.pg.wait_for_timeout(100)
    p.pg.click('#rankTbl tr.rkrow[data-code="2330"] td:first-child'); p.pg.wait_for_selector("tr.rkx .indlist table", timeout=5000); p.pg.wait_for_timeout(200)
    assert p.ind_reqs == ["23"] and p.ev("document.querySelectorAll('tr.rkx .indlist table.indtbl').length") == 6
    rest = scrub_ok(p.text("tr.rkx"))
    assert not [w for w in RANK_FORBID if w in rest.replace("候選變化", "")], rest
    assert not p.errs, p.errs
    p.close()
    src = (ROOT / "index.html").read_text(encoding="utf-8")
    needle = "const RANK_IND_ON = true;"
    assert src.count(needle) == 1
    off = src.replace(needle, "const RANK_IND_ON = false;")
    p = wait_rank(Page(ctx, server, L, T, "#tab=rank&ind=" + urllib.parse.quote("半導體業"), ind=ind_fx(), html=off))
    p.pg.click('#rankTbl tr.rkrow[data-code="2330"] td:first-child'); p.pg.wait_for_selector("tr.rkx", timeout=5000); p.pg.wait_for_timeout(400)
    assert p.ev("document.querySelectorAll('tr.rkx .indlist').length") == 0 and p.ind_reqs == []
    assert not p.errs, p.errs
    p.close()


def test_forbid_whitelist_exact_phrase():
    """裁示 3：禁用字白名單只放行完整片語「借券賣出餘額」；其他含「賣出」的句子（含「借券賣出」「融資賣出」）仍被擋。"""
    def hits(t):
        return [w for w in FORBID if w in scrub_ok(t)]
    assert FORBID_OK == ["借券賣出餘額"] and "賣出" in FORBID
    assert hits("借券賣出餘額 5 日變化") == []
    assert hits("融資賣出增加") == ["賣出"] and hits("借券賣出增加") == ["賣出"] and hits("借券賣出餘額增加、外資賣出") == ["賣出"]


@pytest.mark.parametrize("width", [375, 390, 1280])
def test_ind_widths_no_overflow(server, browser, width):
    """D7＋裁示 1：375／390／1280 × 觀大勢（兩卡六爻全展開）＋診個股 2330 三期間（六爻全展開）＋總分排序展開一列：頁面 scrollWidth<=innerWidth；
    每張依據表所在 .tblwrap 不需橫捲（scrollWidth<=clientWidth）、格內不裁切；≤480px 口徑欄隱藏、改在項目下方小字；details 仍全部收合；console／pageerror 0。"""
    c = browser.new_context(viewport={"width": width, "height": 900})
    try:
        L, T = scen("1_none")
        p = Page(c, server, L, T, ind=ind_fx()).wait_card()
        for k in range(2):
            for i in range(6):
                p.pg.click(f'#main .card >> nth={k} >> tr.lrow[data-i="{i}"] td:first-child'); p.pg.wait_for_timeout(20)
        p.pg.wait_for_timeout(400)
        pages = [("market", p)]
        for h in ("short", "swing", "mid"):
            q = Page(c, server, L, T, "#tab=stock&code=2330" + ("" if h == "short" else f"&h={h}"), ind=ind_fx()).wait_card()
            open_lexps(q); pages.append((h, q))
        r = wait_rank(Page(c, server, rank_latest(), T, "#tab=rank&ind=" + urllib.parse.quote("半導體業"), ind=ind_fx()))
        r.pg.click('#rankTbl tr.rkrow[data-code="2330"] td:first-child'); r.pg.wait_for_selector("tr.rkx .indlist table", timeout=5000); r.pg.wait_for_timeout(400)
        pages.append(("rank", r))
        for label, pg in pages:
            sw, iw = pg.ev("[document.documentElement.scrollWidth, innerWidth]")
            assert sw <= iw, (width, label, sw, iw)
            vis = pg.ev("[...document.querySelectorAll('#main .ind table.indtbl')].filter(t => t.offsetParent !== null).map(t => { const w = t.closest('.tblwrap');"
                        " return [w.scrollWidth - w.clientWidth, w.getBoundingClientRect().right <= innerWidth + 0.5,"
                        " [...t.querySelectorAll('td')].filter(d => d.offsetParent !== null).every(d => d.scrollWidth <= d.clientWidth + 1)]; })")
            assert len(vis) >= 6 and all(d <= 0 and ok and cells for d, ok, cells in vis), (width, label, vis[:3])
            ncol = pg.ev("(() => { const t = [...document.querySelectorAll('#main .ind table.indtbl')].find(t => t.offsetParent !== null);"
                         " return [[...t.querySelectorAll('thead th')].filter(h => getComputedStyle(h).display !== 'none').length,"
                         " [...t.querySelectorAll('.ind-n2')].some(s => getComputedStyle(s).display !== 'none')]; })()")
            assert ncol == ([2, True] if width <= 480 else [3, False]), (width, label, ncol)
            assert all(o is False for _, o in pg.ev(DETAILS_JS)), (width, label)
            assert not pg.errs, (width, label, pg.errs)
            pg.close()
    finally:
        c.close()


def test_ind_real_data_files(server, ctx):
    """D8 真實資料組：不攔 latest.json／timeline.json／data/web/ind（全走 http.server 讀 repo 現況）。真實 latest 與真實分片同一班產出
    （date／params_sha 相同）→ 2330 短線六爻都有依據表，二爻前三列的百分比＝真實分片輔助欄（不釘死某日數字，每日班更新後仍成立）；
    觀大勢上市短線初爻第一列是指數收盤；只抓 23.json 與 market.json 各一次。"""
    latest = json.loads((ROOT / "data" / "web" / "latest.json").read_text(encoding="utf-8"))
    shard = json.loads((ROOT / "data" / "web" / "ind" / "23.json").read_text(encoding="utf-8"))
    if shard["date"] != latest["date"] or shard["params_sha"] != latest["params_sha"] or "2330" not in latest["stocks"]:
        pytest.skip("repo 內 data/web/ind 與 latest.json 不同日（每日班中途？），真實資料組不適用")
    reqs = []
    pg = ctx.new_page()
    errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.on("console", lambda m: errs.append(m.text) if m.type == "error" else None)
    pg.on("request", lambda r: reqs.append(urllib.parse.urlsplit(r.url).path))
    pg.route("https://api.github.com/**", lambda r: r.abort())
    # P4-S：status.json（repo 內可能尚未產出）與家族行事曆（他 repo 檔）一律餵 fixture，不留 404
    pg.route("**/data/web/status.json*", lambda r: r.fulfill(status=200, content_type="application/json",
             body=json.dumps(status_doc(latest["date"]), ensure_ascii=False)))
    pg.route("**/taiwan-flow-live-v2/data/twse_holidays.json*", lambda r: r.fulfill(status=200, content_type="application/json",
             body=json.dumps(HOLIDAYS, ensure_ascii=False)))
    # P4-E2：lim.json 由每日班產出、repo 內可能尚未存在 → 餵與 latest 同日的空 fixture，不留 404
    pg.route("**/data/web/lim.json*", lambda r: r.fulfill(status=200, content_type="application/json",
             body=json.dumps(lim_doc(latest["date"]), ensure_ascii=False)))
    pg.goto(server + "#tab=stock&code=2330"); pg.wait_for_selector("#stockCard .lrow", timeout=15000); pg.wait_for_timeout(800)
    for i in range(6):
        pg.click(f'#stockCard tr.lrow[data-i="{i}"] td:first-child'); pg.wait_for_timeout(30)
    pg.wait_for_timeout(500)
    tabs = [pg.eval_on_selector(f'#stockCard .lexp[data-i="{i}"] .ind', TBL_JS) for i in range(6)]
    assert all(t and all(len(r) == 3 and r[0] and r[1] for r in t) for t in tabs), tabs
    r = shard["stocks"]["2330"]["short"]; cols = shard["cols"][str(r[0])]["a"]
    a = dict(zip(cols, r[2]))

    def sg(v):
        s = f"{abs(v):.2f}"
        return s if float(s) == 0 else ("−" if v < 0 else "+") + s
    for k, row in (("2.dev_s_pct", 0), ("2.dev_l_pct", 1), ("2.slope_pct", 2)):
        if isinstance(a[k], (int, float)):
            assert tabs[1][row][1] == sg(a[k]) + "%", (k, a[k], tabs[1])
    pg.click('#tabs .tab[data-tab="market"]'); pg.wait_for_selector("#main .card .lrow", timeout=5000)
    pg.click('#main .card >> nth=0 >> tr.lrow[data-i="0"] td:first-child'); pg.wait_for_timeout(800)
    mt = pg.evaluate(f"({TBL_JS})(document.querySelectorAll('#main .card')[0].querySelector('.lexp[data-i=\"0\"] .ind'))")
    assert mt[0][0] == "加權指數收盤", mt
    assert [x for x in reqs if "/data/web/ind/" in x] == ["/data/web/ind/23.json", "/data/web/ind/market.json"], reqs
    assert not [e for e in errs if "api.github.com" not in e and "ERR_FAILED" not in e], errs
    pg.close()


# ---------- P4-S 頂列狀態詞（docs/P4-PREVIEW.md §15，S7）----------
ST_FORBID = ["機率", "勝率", "看多", "看空", "買進", "賣出"]
NOT_FOUND = "status of 404"


def st_page(ctx, base, date, clock, status="auto", cal="fixture", **kw):
    L, T = scen("1_none")
    L["date"] = date
    if status == "auto":
        status = status_doc(date)
    p = Page(ctx, base, L, T, status=status, cal=cal, clock=clock, **kw).wait_card()
    p.pg.wait_for_selector("#stPill:not([hidden])", timeout=10000)
    p.pg.wait_for_timeout(300)   # 行事曆（非阻塞）載完後的重繪
    return p


def st_check(p, word, n404=0):
    pill = p.text("#stPill")
    assert pill == f"狀態 {word}", pill
    assert p.ev("[...document.querySelectorAll('#stats .stat')].map(e=>e.innerText)")[0].startswith("資料日 ")
    errs = [e for e in p.errs if NOT_FOUND not in e]
    assert not errs and len(p.errs) == n404, p.errs
    assert not any("Refused to" in e for e in p.errs)
    body = scrub_ok(p.text("body"))
    assert not [w for w in ST_FORBID if w in body], [w for w in ST_FORBID if w in body]
    assert p.ev("document.querySelectorAll('#main .card').length") >= 1        # 其他功能照常（觀大勢卡片渲染）
    return pill


@pytest.mark.parametrize("date,clock,word", [
    ("2026-10-15", "2026-10-15T23:50:00+08:00", "正常"),            # 平日 23:45 後、資料日＝今日
    ("2026-10-14", "2026-10-15T21:00:00+08:00", "正常"),            # 平日 23:45 前、資料日＝前一交易日
    ("2026-10-14", "2026-10-15T23:50:00+08:00", "等待資料發布"),    # ok 但落後（23:45 後仍停在前一交易日）
    ("2026-10-13", "2026-10-15T21:00:00+08:00", "等待資料發布"),
    ("2026-10-16", "2026-10-18T12:00:00+08:00", "休市定格"),        # 週日、資料日＝週五
])
def test_status_ok_words(server, ctx, date, clock, word):
    p = st_page(ctx, server, date, clock)
    st_check(p, word)
    cls = {"正常": "st-ok", "等待資料發布": "st-warn", "休市定格": "st-unk"}[word]
    assert p.ev("document.getElementById('stPill').className") == "stat " + cls
    assert p.ev("document.getElementById('stNote').hidden") is True       # ok 不出說明行
    # 狀態產出在「資料版本資訊」內（收合中不可見）、#siteVer 改名「網站版本」
    assert p.ev("document.getElementById('stGen').closest('#statsMore') !== null")
    p.pg.click("#statsMore summary"); p.pg.wait_for_timeout(100)
    assert p.text("#stGen") == "狀態產出 2026-09-26 23:40" and p.text("#siteVer").startswith("網站版本 ")
    p.close()


def test_status_waiting(server, ctx):
    S = status_doc("2026-10-15", "waiting", waiting={"date": "2026-10-16", "missing": ["short_sale", "vix"]},
                   checks={"series_gaps": None, "short_sale": {"covered": 1000, "stocks": 1942}, "index_missing": [], "official_errors": []})
    p = st_page(ctx, server, "2026-10-15", "2026-10-16T23:50:00+08:00", status=S)
    st_check(p, "等待資料發布")
    assert p.text("#stNote") == ("等待資料發布：2026-10-16 尚缺借券賣出餘額、臺指選擇權波動率指數（借券賣出餘額覆蓋 1000／1942 檔），"
                                 "維持 2026-10-15 的最後有效卦。")
    assert p.ev("document.getElementById('stNote').className") == "notice stnote"
    p.close()


def test_status_degraded(server, ctx):
    S = status_doc("2026-10-15", "degraded", degraded=["web_stale", "catching_up", "series_gap", "ind_stale", "index_missing"],
                   scores_date="2026-10-16", run={"result": "ok", "upto": "2026-10-16", "last_date": "2026-10-16",
                                                  "remaining": ["2026-10-19"] * 3, "n_remaining": 3},
                   checks={"series_gaps": {"us": {"gaps": 1, "empty": False}, "fx": {"gaps": 0, "empty": False}, "error": None},
                           "short_sale": None, "index_missing": ["tpex"], "official_errors": []})
    p = st_page(ctx, server, "2026-10-15", "2026-10-16T23:50:00+08:00", status=S)
    st_check(p, "部分降級")
    nt = p.text("#stNote")
    for frag in ("部分降級：", "網頁資料停在 2026-10-15（分數檔已到 2026-10-16）", "尚有 3 個交易日待補", "美股／匯率序列有缺日",
                 "本爻依據未更新", "大盤指數缺值：上櫃"):
        assert frag in nt, (frag, nt)
    assert p.ev("document.getElementById('stPill').className") == "stat st-warn"
    p.close()


@pytest.mark.parametrize("status,n404", [
    (404, 1), ("{broken json", 0), ("mismatch", 0), ("schema_true", 0), ("bad_status", 0)])
def test_status_unknown(server, ctx, status, n404):
    S = status
    if status == "mismatch":
        S = status_doc("2026-10-14")
    elif status == "schema_true":
        S = {**status_doc("2026-10-15"), "schema": True}
    elif status == "bad_status":
        S = status_doc("2026-10-15", "fine")
    p = st_page(ctx, server, "2026-10-15", "2026-10-15T23:50:00+08:00", status=S)
    st_check(p, "查詢失敗（未知）", n404=n404)
    assert p.ev("document.getElementById('stPill').className") == "stat st-unk"
    assert "只表示無法確認狀態" in p.ev("document.getElementById('stPill').title")
    assert p.ev("document.getElementById('stNote').hidden") is True
    # 其他功能照常：切到總分排序與懂卦理
    p.pg.click(".tab[data-tab=rank]"); p.pg.wait_for_timeout(200)
    assert "總分" in p.text("#main")
    p.pg.click(".tab[data-tab=guide]"); p.wait_guide()
    assert not [e for e in p.errs if NOT_FOUND not in e], p.errs
    p.close()


@pytest.mark.parametrize("cal,word,n404", [
    ("fixture", "休市定格", 0),                    # 2026-10-09 國慶補假（行事曆有列）＋資料日＝前一交易日
    (404, "等待資料發布", 1),                      # 行事曆 404 → fail-open 只排週末：10-09 當平日、23:45 後應有當日資料
    ("{bad", "等待資料發布", 0),
    ({**HOLIDAYS, "schema": True}, "等待資料發布", 0),
    ({**HOLIDAYS, "years": ["2026"]}, "等待資料發布", 0),
    ({**HOLIDAYS, "years": [2027]}, "等待資料發布", 0),   # 該年不在 years → 只排週末
])
def test_status_holiday(server, ctx, cal, word, n404):
    p = st_page(ctx, server, "2026-10-08", "2026-10-09T23:50:00+08:00", cal=cal)
    st_check(p, word, n404=n404)
    if word == "休市定格":
        assert "國慶" in p.ev("document.getElementById('stPill').title") or "休市" in p.ev("document.getElementById('stPill').title")
    p.close()


def test_status_note_injection(server, ctx):
    X = '<img src=x onerror="window.__xss=1">'
    S = status_doc("2026-10-15", "waiting", waiting={"date": X, "missing": [X, "vix"]}, degraded=["zzz_unknown"], note=X,
                   scores_date=X, generated_at=X)
    p = st_page(ctx, server, "2026-10-15", "2026-10-16T23:50:00+08:00", status=S)
    st_check(p, "等待資料發布")
    nt = p.text("#stNote")
    assert nt.count(X) == 2 and "最新交易日 尚缺" in nt                      # missing 未知項與 note 以字面顯示；非法日期不顯示
    assert p.ev("document.querySelectorAll('#stNote img, #stPill img, #stGen img').length") == 0
    assert p.ev("window.__xss") is None and p.ev("document.getElementById('stGen').hidden") is True
    p.close()


def test_status_widths_no_overflow(server, browser):
    S = status_doc("2026-10-15", "degraded", degraded=["web_stale", "catching_up", "series_gap", "ind_stale", "series_check_error"],
                   scores_date="2026-10-16", run={"result": "ok", "upto": "2026-10-16", "last_date": "2026-10-16",
                                                  "remaining": [], "n_remaining": 12})
    W = status_doc("2026-10-15", "waiting", waiting={"date": "2026-10-16", "missing": list(
        ["index:twse", "index:tpex", "stocks", "inst", "margin", "shareholding", "short_sale", "total_margin", "futures_daily"])})
    for width in (375, 390, 1280):
        c = browser.new_context(viewport={"width": width, "height": 900})
        try:
            for st in (S, W):
                p = st_page(c, server, "2026-10-15", "2026-10-16T23:50:00+08:00", status=st)
                assert p.ev("document.documentElement.scrollWidth <= window.innerWidth"), width
                assert p.ev("document.getElementById('stNote').checkVisibility()") is True
                assert not p.errs, p.errs
                p.close()
        finally:
            c.close()


# ---------- 每日班中止（docs/P4-PREVIEW.md §35）：status=halted ----------
HALT = {"since": "2026-10-16T22:31:05+08:00", "runs": 3, "error_class": "DailyCoreError",
        "last_ok_generated_at": "2026-10-15T23:40:00+08:00", "prev_status": "ok"}


def halted_doc(date, halt=HALT, **kw):
    d = status_doc(date, "halted", note="每日班未完成（連續 3 班，自 10-16 22:31 起）；資料停在 %s。" % date,
                   generated_at="2026-10-17T07:12:00+08:00", **kw)
    if halt != "absent":
        d["halt"] = halt
    return d


def test_status_halted(server, ctx):
    """halted：狀態詞「每日班未完成」中性灰（st-unk，不新增判級）；說明行＝連續班數＋起點＋資料停在哪一天；date 與 latest 相同不落入未知。"""
    p = st_page(ctx, server, "2026-10-15", "2026-10-17T09:00:00+08:00", status=halted_doc("2026-10-15"))
    st_check(p, "每日班未完成")
    assert p.ev("document.getElementById('stPill').className") == "stat st-unk"
    assert "不代表已顯示的資料有誤" in p.ev("document.getElementById('stPill').title")
    assert p.text("#stNote") == "每日班未完成（連續 3 班，自 10-16 22:31 起）；資料停在 2026-10-15。"
    assert p.ev("document.getElementById('stNote').className") == "notice stnote"
    assert "DailyCoreError" not in p.text("body")                          # 例外類別名不上畫面
    assert len(p.status_reqs) == 2                                         # status.json＋行事曆各一次，沒有多的請求
    p.pg.click("#statsMore summary"); p.pg.wait_for_timeout(100)
    assert p.text("#stGen") == "狀態產出 2026-10-17 07:12"
    p.pg.click(".tab[data-tab=rank]"); p.pg.wait_for_timeout(200)          # 其他功能照常
    assert "總分" in p.text("#main") and not p.errs
    p.close()


def test_status_halted_date_mismatch_is_unknown(server, ctx):
    p = st_page(ctx, server, "2026-10-15", "2026-10-17T09:00:00+08:00", status=halted_doc("2026-10-14"))
    st_check(p, "查詢失敗（未知）")
    assert p.ev("document.getElementById('stNote').hidden") is True
    p.close()


HALT_X = '<img src=x onerror="window.__xss=1">'


@pytest.mark.parametrize("halt,want", [
    ("absent", "每日班未完成；資料停在 2026-10-15。"),
    (None, "每日班未完成；資料停在 2026-10-15。"),
    ([3], "每日班未完成；資料停在 2026-10-15。"),
    ("x", "每日班未完成；資料停在 2026-10-15。"),
    ({"runs": "3", "since": HALT_X}, "每日班未完成；資料停在 2026-10-15。"),
    ({"runs": 3.5, "since": "2026-10-16 22:31"}, "每日班未完成；資料停在 2026-10-15。"),
    ({"runs": 0, "since": "2026-10-16T22:31:05+08:00"}, "每日班未完成（自 10-16 22:31 起）；資料停在 2026-10-15。"),
    ({"runs": 39, "since": HALT_X, "error_class": HALT_X}, "每日班未完成（連續 39 班）；資料停在 2026-10-15。"),
    ({"runs": True, "since": None}, "每日班未完成；資料停在 2026-10-15。"),
])
def test_status_halted_bad_halt_fields(server, ctx, halt, want):
    """halt 欄逐欄型別檢查：不合的欄位不顯示；note 字串不直接上畫面（halted 一律自組）；注入字串不成為元素。"""
    S = halted_doc("2026-10-15", halt=halt)
    S["note"] = HALT_X
    p = st_page(ctx, server, "2026-10-15", "2026-10-17T09:00:00+08:00", status=S)
    st_check(p, "每日班未完成")
    assert p.text("#stNote") == want
    assert p.ev("document.querySelectorAll('#stNote img, #stPill img, #stGen img').length") == 0 and p.ev("window.__xss") is None
    p.close()


def test_status_halted_widths_no_overflow(server, browser):
    S = halted_doc("2026-10-15", halt={**HALT, "runs": 99999})
    for width in (375, 390, 1280):
        c = browser.new_context(viewport={"width": width, "height": 900})
        try:
            p = st_page(c, server, "2026-10-15", "2026-10-17T09:00:00+08:00", status=S)
            assert p.ev("document.documentElement.scrollWidth <= window.innerWidth"), width
            assert p.ev("document.getElementById('stNote').checkVisibility()") is True
            assert p.ev("(()=>{const r=document.getElementById('stPill').getBoundingClientRect();return r.left>=0&&r.right<=window.innerWidth})()")
            assert p.ev("[...document.querySelectorAll('#stats .stat')].every(e=>e.checkVisibility())")
            assert not p.errs, p.errs
            p.close()
        finally:
            c.close()


# ---------- 重試閘門（docs/P4-PREVIEW.md §36）：halt.gate 合法時說明行多半句 ----------
GATE = {"shift_day": "2026-10-16", "code_fp": "a" * 64, "data_fp": "d" * 64, "last_date": "2026-10-15"}
PAUSED = "每日班未完成（需人工處理，今日已暫停重試；連續 3 班，自 10-16 22:31 起）；資料停在 2026-10-15。"
PLAIN = "每日班未完成（連續 3 班，自 10-16 22:31 起）；資料停在 2026-10-15。"


def test_status_halted_paused_note(server, ctx):
    S = halted_doc("2026-10-15", halt={**HALT, "gate": GATE})
    S["note"] = HALT_X                                                     # note 不上畫面
    p = st_page(ctx, server, "2026-10-15", "2026-10-17T09:00:00+08:00", status=S)
    st_check(p, "每日班未完成")
    assert p.text("#stNote") == PAUSED
    assert p.ev("document.getElementById('stPill').className") == "stat st-unk"          # 中性灰、不新增判級
    assert p.ev("document.getElementById('stNote').className") == "notice stnote"
    body = p.text("body")
    assert "DailyCoreError" not in body and "a" * 64 not in body and "d" * 64 not in body   # 類別名與指紋不上畫面
    assert len(p.status_reqs) == 2 and not p.errs
    p.close()


@pytest.mark.parametrize("gate,want", [
    (None, PLAIN), ("absent", PLAIN), ([], PLAIN), ("x", PLAIN), (True, PLAIN), ({}, PLAIN),
    ({**GATE, "code_fp": "abc"}, PLAIN), ({**GATE, "code_fp": HALT_X}, PLAIN), ({**GATE, "shift_day": HALT_X}, PLAIN),
    ({**GATE, "shift_day": 20261016}, PLAIN), ({**GATE, "last_date": None}, PLAIN),
    ({"shift_day": "2026-10-16", "code_fp": "a" * 64, "data_fp": "d" * 64}, PLAIN),
    ({"shift_day": "2026-10-16", "code_fp": "a" * 64, "last_date": "2026-10-15"}, PLAIN),      # 舊格式（沒有 data_fp）
    ({**GATE, "data_fp": "abc"}, PLAIN), ({**GATE, "data_fp": HALT_X}, PLAIN), ({**GATE, "data_fp": None}, PLAIN),
    ({**GATE, "extra": HALT_X}, PAUSED),
])
def test_status_halted_gate_field_checks(server, ctx, gate, want):
    """halt.gate 逐欄型別檢查：三欄都合法才多半句；不合就退回原句。注入字串不成為元素。"""
    h = dict(HALT)
    if gate != "absent":
        h["gate"] = gate
    p = st_page(ctx, server, "2026-10-15", "2026-10-17T09:00:00+08:00", status=halted_doc("2026-10-15", halt=h))
    st_check(p, "每日班未完成")
    assert p.text("#stNote") == want
    assert p.ev("document.querySelectorAll('#stNote img, #stPill img, #stGen img').length") == 0 and p.ev("window.__xss") is None
    p.close()


def test_status_halted_paused_without_runs_since(server, ctx):
    p = st_page(ctx, server, "2026-10-15", "2026-10-17T09:00:00+08:00",
                status=halted_doc("2026-10-15", halt={"runs": "x", "since": None, "gate": GATE}))
    assert p.text("#stNote") == "每日班未完成（需人工處理，今日已暫停重試）；資料停在 2026-10-15。"
    p.close()


@pytest.mark.parametrize("width", [375, 390, 1280])
@pytest.mark.parametrize("font", [16, 20.8, 25.6])
def test_status_halted_paused_widths_and_font_scale(server, browser, width, font):
    """375／390／1280 × 根字級 100／130／160%：不橫捲、說明行可見、不遮分頁列。"""
    S = halted_doc("2026-10-15", halt={**HALT, "runs": 99999, "gate": GATE})
    c = browser.new_context(viewport={"width": width, "height": 900})
    try:
        p = st_page(c, server, "2026-10-15", "2026-10-17T09:00:00+08:00", status=S)
        p.ev(f"document.documentElement.style.fontSize='{font}px'")
        p.pg.wait_for_timeout(150)
        assert p.ev("document.documentElement.scrollWidth <= window.innerWidth"), (width, font)
        assert p.ev("document.getElementById('stNote').checkVisibility()") is True
        assert "今日已暫停重試；連續 99999 班" in p.text("#stNote")
        assert p.ev("""(()=>{const n=document.getElementById('stNote').getBoundingClientRect();
          return [...document.querySelectorAll('.tab')].every(t=>{const r=t.getBoundingClientRect();
            return r.width>0 && (r.bottom<=n.top+0.5 || r.top>=n.bottom-0.5 || r.right<=n.left+0.5 || r.left>=n.right-0.5)})})()"""), (width, font)
        assert p.ev("(()=>{const r=document.getElementById('stNote').getBoundingClientRect();return r.left>=0&&r.right<=window.innerWidth+0.5})()")
        assert not p.errs, p.errs
        p.close()
    finally:
        c.close()


# ---------- P4-E1 公告事件（事件層 1，docs/P4-PREVIEW.md §17）----------
EV_X = '<img src=x onerror="window.__xss=1">'
EV_NONE = f"近 20 交易日（{EV_WIN[0]}～{EV_WIN[1]}）收錄範圍內無公告"
EV_ERR = "公告資料無法讀取（未知）"
EV_OFF = "公告資料與分數日期不一致，暫不顯示"
EV_INFER = "本站未對公告做分類或影響判讀（事件層 1 只呈現原文）"
EV_BODY = "1.事實發生日：民國115年09月20日\n2.內容：詳見 https://example.com/a?b=1\n3.其他：無"


def ev_shard(stocks, date=LAST, **over):
    j = {**ev_empty("23", date), "stocks": stocks}
    j.update(over)
    return j


def ev_rows_2330():
    return [["e3", LAST, "18:01:02", "公告本公司董事會決議股利分派", "第14款", "2026-09-25", 0, 2, EV_BODY],
            ["e2", LAST, "07:00:00", "代子公司公告取得設備", None, None, 1, 1, None],
            ["e1", "2026-09-20", "16:30:00", "說明媒體報導", "第51款", "2026-09-20", 0, 1, "單行原文"]]


def ev_market(rows, date=LAST, frm="2026-09-25", to=LAST):
    return {**ev_empty("market", date), "from": frm, "to": to, "days": sorted({r[0] for r in rows}), "rows": rows}


def test_ev_stock_three_sections_lazy_and_cache(server, ctx):
    """E1-6 ①：首屏（觀大勢）與未查詢的診個股不抓 ev；查 2330 才抓 23.json 一次（2317 同前綴不再抓）；事實／推論／未知三欄；
    原文預設收合、保留換行、網址不轉連結；全文缺失標「未知：全文未收錄，僅主旨」；更正版註記；外連只一條、rel 正確；不出現「無事件」。"""
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, ev={"23": ev_shard({"2330": ev_rows_2330()})}).wait_card()
    assert p.ev_reqs == []
    p.pg.click('#tabs .tab[data-tab="stock"]'); p.pg.wait_for_selector("#code", timeout=5000); p.pg.wait_for_timeout(200)
    assert p.ev_reqs == []
    p.pg.fill("#code", "2330"); p.pg.click("#go"); p.pg.wait_for_selector("#evBox .evsec", timeout=5000); p.pg.wait_for_timeout(200)
    assert p.ev_reqs == ["23"]
    assert p.ev("[...document.querySelectorAll('#evBox .evsec')].map(e => e.dataset.k)") == ["fact", "infer", "unk"]
    assert p.ev("[...document.querySelectorAll('#evBox .evsec > .k')].map(e => e.innerText)") == ["事實", "推論", "未知"]
    box = p.text("#evBox")
    assert box.startswith("公告（官方重大訊息）")
    for must in (f"{LAST} 18:01:02", "公告本公司董事會決議股利分派", "符合條款：第14款", "事實發生日：2026-09-25", "更正第 2 版",
                 "代子公司公告取得設備", "符合條款：未載明", "未知：全文未收錄，僅主旨", "說明媒體報導", EV_INFER,
                 "收錄截至 " + LAST, "公告依發言公司歸屬", "影響方向與大小未評估", "2026-10-17 前的週五／週六發言日只有主旨", "共 3 則"):
        assert must in box, must
    assert p.ev("[...document.querySelectorAll('#evBox .evl > li')].map(li => li.querySelector('.d').innerText)") == \
        [f"{LAST} 18:01:02", f"{LAST} 07:00:00", "2026-09-20 16:30:00"]
    assert p.ev("[...document.querySelectorAll('#evBox details.evb')].map(d => d.open)") == [False, False]
    assert p.ev("document.querySelector('#evBox .evbody').textContent") == EV_BODY            # 換行原樣保留
    assert p.ev("getComputedStyle(document.querySelector('#evBox .evbody')).whiteSpace") == "pre-wrap"
    links = p.ev("[...document.querySelectorAll('#evBox a')].map(a => [a.getAttribute('href'), a.rel, a.target])")
    assert links == [["https://mops.twse.com.tw/mops/", "noopener noreferrer", "_blank"]]   # 原文網址不轉連結
    assert "無事件" not in p.text("body")
    p.pg.fill("#code", "2317"); p.pg.click("#go"); p.pg.wait_for_selector("#evBox .evsec", timeout=5000); p.pg.wait_for_timeout(200)
    assert p.ev_reqs == ["23"] and EV_NONE in p.text("#evBox") and "無事件" not in p.text("body")
    for h in ("swing", "mid"):
        p.pg.click(f'#main .chip[data-h="{h}"]'); p.pg.wait_for_timeout(120)
    assert p.ev_reqs == ["23"]
    assert not forbid_hits(p), forbid_hits(p)
    assert not p.errs and not any("Refused to" in e for e in p.errs), p.errs
    p.close()


def test_ev_stock_injection_escaped(server, ctx):
    """E1-6 ②：主旨／原文／條款／事實發生日／時間注入 <img onerror> → 以字面顯示、不執行、#evBox 內零 img。"""
    L, T = scen("1_none")
    rows = [["x1", LAST, EV_X, EV_X, EV_X, EV_X, 0, 1, EV_X + "\n" + EV_X], ["x2", LAST, "10:00:00", EV_X, None, None, 1, EV_X, None]]
    p = Page(ctx, server, L, T, "#tab=stock&code=2330", ev={"23": ev_shard({"2330": rows})}).wait_card()
    p.pg.wait_for_selector("#evBox .evsec", timeout=5000)
    p.ev("document.querySelectorAll('#evBox details').forEach(d => d.open = true)"); p.pg.wait_for_timeout(100)
    t = p.text("#evBox")
    assert t.count(EV_X) >= 4 and "時間未載明" in t and "事實發生日：未載明" in t
    assert p.ev("document.querySelectorAll('#evBox img, #main img').length") == 0 and p.ev("window.__xss") is None
    assert not p.errs, p.errs
    p.close()


@pytest.mark.parametrize("case,expect,n404", [
    ("empty", EV_NONE, 0), ("other_code", EV_NONE, 0), ("404", EV_ERR, 1), ("broken", EV_ERR, 0),
    ("schema", EV_ERR, 0), ("cols", EV_ERR, 0), ("date", EV_OFF, 0), ("row_not_list", EV_ERR, 0)])
def test_ev_stock_degrade(server, ctx, case, expect, n404):
    """E1-6 ④⑤⑥：空片／該檔不在片內 → 「近 20 交易日（起～迄）收錄範圍內無公告」；404／壞檔／schema／cols 不符 → 讀取失敗（未知）；
    date≠latest → 日期不一致暫不顯示。皆不出現「無事件」、卡片其他內容照常；404 只留 Chromium 那一則資源錯誤。"""
    L, T = scen("1_none")
    ev = {"empty": {"23": ev_shard({})}, "other_code": {"23": ev_shard({"2317": ev_rows_2330()})}, "404": {},
          "broken": {"23": "{broken"}, "schema": {"23": ev_shard({}, schema=2)}, "cols": {"23": ev_shard({}, cols=["id"])},
          "date": {"23": ev_shard({"2330": ev_rows_2330()}, date="2026-09-25")}, "row_not_list": {"23": ev_shard({"2330": {"a": 1}})}}[case]
    p = Page(ctx, server, L, T, "#tab=stock&code=2330", ev=ev).wait_card()
    p.pg.wait_for_timeout(500)
    t = p.text("#evBox")
    assert expect in t and "無事件" not in p.text("body"), t
    assert "公告本公司" not in t
    if expect != EV_NONE:
        assert not p.ev("document.querySelectorAll('#evBox .evsec').length")
    assert p.ev("document.querySelectorAll('#stockCard tr.lrow').length") == 6
    assert not [e for e in p.errs if NOT_FOUND not in e] and len(p.errs) == n404, p.errs
    p.close()


def test_ev_market_list_lazy_link_injection(server, ctx):
    """E1-6 觀大勢：區塊預設收合、首屏不抓 market.json；展開才抓一次；主旨清單（時間↓）、市場、條款、全文缺失；
    本站涵蓋的代號可點跳診個股（hash 導覽、接著只抓該檔前綴），未涵蓋者純文字；注入以字面顯示。"""
    L, T = scen("1_none")
    rows = [[LAST, "9999", "非本站", "otc", "18:00:00", "外站公告", "第20款", 1, 0],
            [LAST, "2330", "台積電", "sii", "17:00:00", "本站公告" + EV_X, None, 0, 1],
            ["2026-09-25", "1101", EV_X, "sii", "19:00:00", "第三則", "第51款", 0, 1]]
    p = Page(ctx, server, L, T, ev={"market": ev_market(rows), "23": ev_shard({"2330": ev_rows_2330()})}).wait_card()
    assert p.ev_reqs == [] and p.ev("document.getElementById('evMk').open") is False
    assert p.ev("document.getElementById('evMkBody').innerText") == ""
    p.pg.click("#evMk summary"); p.pg.wait_for_selector("#evMkBody .evmkl", timeout=5000); p.pg.wait_for_timeout(100)
    assert p.ev_reqs == ["market"]
    t = p.text("#evMkBody")
    assert t.startswith(f"最近交易日 2026-09-25（含之後週末／假日至 {LAST}）公告主旨")      # 使用者 2026-10-19 決定
    assert p.text("#evMk summary") == "最近交易日公告主旨（官方重大訊息，全市場）"
    assert "共 3 則" in t and "（全文未收錄，僅主旨）" in t and "上櫃" in t and "第20款" in t and t.count(EV_X) == 2
    assert p.ev("[...document.querySelectorAll('#evMkBody .evmkl li .d')].map(e => e.innerText)") == \
        [f"{LAST} 18:00:00", f"{LAST} 17:00:00", "2026-09-25 19:00:00"]                     # 每則帶發言日；發言日↓、時間↓
    assert p.ev("[...document.querySelectorAll('#evMkBody a.evgo')].map(a => a.getAttribute('href'))") == \
        ["#tab=stock&code=2330", "#tab=stock&code=1101"]
    assert p.ev("document.querySelectorAll('#main img').length") == 0 and p.ev("window.__xss") is None
    assert "無事件" not in p.text("body") and not forbid_hits(p)
    p.pg.click('#main .chip[data-h="swing"]'); p.pg.wait_for_timeout(150)          # 重繪後維持展開、不重抓
    assert p.ev("document.getElementById('evMk').open") is True and p.ev_reqs == ["market"]
    p.pg.click('#evMkBody a.evgo >> nth=0'); p.pg.wait_for_selector("#evBox .evsec", timeout=5000); p.pg.wait_for_timeout(200)
    assert p.ev("location.hash").startswith("#tab=stock&code=2330") and p.ev_reqs == ["market", "23"]
    assert not p.errs, p.errs
    p.close()


@pytest.mark.parametrize("case,expect,n404", [("404", EV_ERR, 1), ("empty", EV_NONE, 0), ("date", EV_OFF, 0), ("broken", EV_ERR, 0)])
def test_ev_market_degrade(server, ctx, case, expect, n404):
    L, T = scen("1_none")
    ev = {"404": {}, "empty": None, "date": {"market": ev_market([[LAST, "2330", "台積電", "sii", "17:00:00", "x", None, 0, 1]], date="2026-09-25")},
          "broken": {"market": "{"}}[case]
    p = Page(ctx, server, L, T, ev=ev).wait_card()
    p.pg.click("#evMk summary"); p.pg.wait_for_timeout(500)
    t = p.text("#evMkBody")
    assert expect in t and "無事件" not in p.text("body"), t
    assert not [e for e in p.errs if NOT_FOUND not in e] and len(p.errs) == n404, p.errs
    p.close()


def test_ev_never_loaded_by_holdings_or_rank(server, ctx):
    """E1-6 ⑦：持股表在（未查詢、切三期間）→ ev 請求 0；總分排序展開列 → ev 請求 0（持股代號不進任何網路請求，§11 H4）。"""
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, "#tab=stock", init_script=hold_init(HOLD_RAW)).wait_hold()
    for h in ("swing", "mid", "short"):
        p.pg.click(f'#main .chip[data-h="{h}"]'); p.pg.wait_for_timeout(100)
    assert p.ev("document.querySelectorAll('#holdTbl tr.hrow').length") == 5
    assert p.ev_reqs == [] and not any("/data/web/ev/" in u for u, _, _ in p.reqs)
    p.close()
    L2 = rank_latest()
    p = wait_rank(Page(ctx, server, L2, base_timeline(), "#tab=rank", init_script=hold_init(HOLD_RAW)))
    p.pg.click("#rankTbl tr.rkrow >> nth=0"); p.pg.wait_for_selector("tr.rkx", timeout=5000); p.pg.wait_for_timeout(300)
    assert p.ev_reqs == [] and not any("/data/web/ev/" in u for u, _, _ in p.reqs)
    p.close()


@pytest.mark.parametrize("width", [375, 390, 1280])
def test_ev_widths_no_horizontal_overflow(server, browser, width):
    """E1-6 ⑧：診個股公告區（原文展開、長網址）＋觀大勢主旨清單（展開）三寬度 scrollWidth<=innerWidth；console 零、零 Refused to；CSP 不變。"""
    c = browser.new_context(viewport={"width": width, "height": 900})
    try:
        L, T = scen("1_none")
        long = "https://example.com/" + "a" * 300
        rows = ev_rows_2330() + [["e9", LAST, "08:00:00", "長主旨" + "長" * 120 + long, "第51款", None, 0, 1, long + "\n" + "字" * 400]]
        mrows = [[LAST, "2330", "台積電", "sii", "17:00:00", "長主旨" + long, "第51款", 0, 1]] * 30
        ev = {"23": ev_shard({"2330": rows}), "market": ev_market(mrows)}
        p = Page(c, server, L, T, "#tab=stock&code=2330", ev=ev).wait_card()
        p.pg.wait_for_selector("#evBox .evsec", timeout=5000)
        p.ev("document.querySelectorAll('#evBox details').forEach(d => d.open = true)"); p.pg.wait_for_timeout(100)
        assert p.ev("document.documentElement.scrollWidth <= window.innerWidth"), width
        p.pg.click('#tabs .tab[data-tab="market"]'); p.wait_card()
        p.pg.click("#evMk summary"); p.pg.wait_for_selector("#evMkBody .evmkl", timeout=5000); p.pg.wait_for_timeout(100)
        assert p.ev("document.documentElement.scrollWidth <= window.innerWidth"), width
        assert p.ev("document.querySelector('#evMkBody .evmkl').scrollHeight > document.querySelector('#evMkBody .evmkl').clientHeight")  # 限高可捲
        assert p.ev("document.querySelector('meta[http-equiv=\"Content-Security-Policy\"]').content") == CSP_75A
        assert not p.errs and not any("Refused to" in e for e in p.errs), p.errs
        p.close()
    finally:
        c.close()


def test_ev_csp_meta_bytes_unchanged():
    """E1-6：CSP meta 行與 P4-S 版本逐字相同（新資料源為同源 data/web/ev/，connect-src 'self' 已涵蓋）。"""
    src = (ROOT / "index.html").read_text(encoding="utf-8")
    line = next(ln for ln in src.splitlines() if 'http-equiv="Content-Security-Policy"' in ln)
    assert line == f'<meta http-equiv="Content-Security-Policy" content="{CSP_75A}">'


def test_ev_long_subject_clause_truncated_not_replaced(server, ctx):
    """超長主旨（>2000）／條款（>40）／名稱（>40）截斷加「…」，不換成「（無主旨）」／「未載明」；上限內原樣。"""
    L, T = scen("1_none")
    subj, cl = "甲" * 2001, "款" * 41
    rows = [["x1", LAST, "10:00:00", subj, cl, None, 1, 1, None], ["x2", LAST, "09:00:00", "乙" * 2000, "款" * 40, None, 1, 1, None]]
    mrows = [[LAST, "2330", "名" * 41, "sii", "10:00:00", subj, cl, 1, 1]]
    p = Page(ctx, server, L, T, "#tab=stock&code=2330", ev={"23": ev_shard({"2330": rows}), "market": ev_market(mrows)}).wait_card()
    p.pg.wait_for_selector("#evBox .evsec", timeout=5000)
    t = p.text("#evBox")
    assert "甲" * 2000 + "…" in t and "甲" * 2001 not in t and "（無主旨）" not in t
    assert "符合條款：" + "款" * 40 + "…" in t and "符合條款：未載明" not in t
    assert "乙" * 2000 in t and "乙" * 2000 + "…" not in t                                 # 恰在上限：原樣
    assert "符合條款：" + "款" * 40 + "　" in t
    p.pg.click('#tabs .tab[data-tab="market"]'); p.wait_card()
    p.pg.click("#evMk summary"); p.pg.wait_for_selector("#evMkBody .evmkl", timeout=5000)
    mt = p.text("#evMkBody")
    assert "甲" * 2000 + "…" in mt and "款" * 40 + "…" in mt and "名" * 40 + "…" in mt and "（無主旨）" not in mt
    assert not p.errs, p.errs
    p.close()


# ---------- P4-K 日 K（docs/P4-PREVIEW.md §19）----------

def _k_ser(date_n=3):
    k = [[100.0, 105.0, 99.0, 104.0, 1000], [104.0, 104.5, 101.0, 102.0, 1500], [102.0, 103.0, 101.5, 102.0, None]]
    return {"k": k[:date_n], "m20": [None, 101.5, 102.25], "m60": [None, None, 100.0], "x": [[LAST, 102.5, 102.0]]}


def test_k_stock_lazy_render_and_readout(server, ctx):
    """K1：首屏（觀大勢）只抓 market、不抓個股分片；查 2330 才抓 23.json 一次（2317 同前綴不再抓）；日 K 在卦象卡之後、換卦紀錄之前；
    3 根 K 棒（漲紅、跌綠、平灰）、兩條均線、1 個除權息 ◆（title 前→後參考價）；讀數列預設末日，含量缺「—」與除權息參考價；
    點第一根 → 讀數換成第一日；註記含「原始價」與「失真」；console 零。"""
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, k={"23": k_shard(LAST, {"2330": _k_ser()}), "market": k_empty("market", LAST)}).wait_card()
    p.pg.wait_for_timeout(300)
    assert p.k_reqs == ["market"]
    p.pg.click('#tabs .tab[data-tab="stock"]'); p.pg.wait_for_selector("#code", timeout=5000)
    p.pg.fill("#code", "2330"); p.pg.click("#go"); p.pg.wait_for_selector("#stockCard .kbox svg.kchart", timeout=5000)
    assert p.k_reqs == ["market", "23"]
    order = p.ev("[...document.querySelector('#stockCard').children].map(e => e.className.split(' ')[0])")
    assert "kbox" in order
    pos = p.ev("(() => { const h = document.getElementById('stockCard').innerHTML; return [h.indexOf('class=\"hexrow'), h.indexOf('class=\"kbox'), h.indexOf('id=\"evBox')]; })()")
    assert 0 <= pos[0] < pos[1] < pos[2], pos                               # 卦象卡之後、公告之前
    fills = p.ev("[...document.querySelectorAll('#stockCard svg.kchart rect')].map(r => r.getAttribute('fill'))")
    assert fills[:2] == ["#ef4444", "#ef4444"] and "#22c55e" in fills and "#8aa0c0" in fills       # 第 1 根漲（含量柱）、第 2 根跌、第 3 根平
    assert p.ev("document.querySelectorAll('#stockCard svg.kchart path').length") == 2
    titles = p.ev("[...document.querySelectorAll('#stockCard svg.kchart title')].map(t => t.textContent)")
    assert titles == [f"除權息日 {LAST}：除權息前參考價 102.50 → 除權息後參考價 102.00"]
    rd = p.text("#stockCard .kread")
    assert rd.startswith(LAST) and "收 102.00" in rd and "量 — 張" in rd and "MA60 100.00" in rd and "除權息前參考價 102.50" in rd
    note = p.text("#stockCard .knote")
    assert "原始價" in note and "失真" in note
    p.pg.locator("#stockCard svg.kchart").scroll_into_view_if_needed()
    bb = p.pg.eval_on_selector("#stockCard svg.kchart", "e => { const r = e.getBoundingClientRect(); return [r.x, r.y, r.width, r.height]; }")
    p.pg.mouse.click(bb[0] + 3, bb[1] + bb[3] / 3); p.pg.wait_for_timeout(100)
    assert p.text("#stockCard .kread").startswith("2026-09-01") and "開 100.00" in p.text("#stockCard .kread")
    p.pg.fill("#code", "2317"); p.pg.click("#go"); p.pg.wait_for_timeout(300)
    assert p.k_reqs == ["market", "23"] and "此代號無日 K 資料" in p.text("#stockCard .kbox")
    assert not p.errs, p.errs
    p.close()


def test_k_exdiv_on_holiday_marks_next_day(server, ctx):
    """K4：除權息日落在區間中段的休市日（不在 dates；dates＝09-01、09-02、LAST）→ ◆ 標在其後第一個交易日（LAST），
    title 寫原始日期；讀數列（預設末日）含除權息參考價；點第一根則不含。"""
    L, T = scen("1_none")
    ser = {**_k_ser(), "x": [["2026-09-10", 101.0, 100.0]]}
    p = Page(ctx, server, L, T, hash_="#tab=stock&code=2330", k={"23": k_shard(LAST, {"2330": ser})})
    p.pg.wait_for_selector("#stockCard svg.kchart", timeout=5000); p.pg.wait_for_timeout(200)
    titles = p.ev("[...document.querySelectorAll('#stockCard svg.kchart title')].map(t => t.textContent)")
    assert titles == ["除權息日 2026-09-10：除權息前參考價 101.00 → 除權息後參考價 100.00"], titles
    x_last = p.ev("(() => { const s = document.querySelector('#stockCard svg.kchart'), n = +s.dataset.n, pl = +s.dataset.pl, pw = +s.dataset.pw;"
                  " return [+s.querySelector('title').parentNode.getAttribute('x'), pl + pw / n * (n - 0.5)]; })()")
    assert abs(x_last[0] - x_last[1]) < 0.2, x_last                       # ◆ 在最後一根（LAST）上
    rd = p.text("#stockCard .kread")
    assert rd.startswith(LAST) and "除權息日 2026-09-10" in rd, rd
    p.pg.locator("#stockCard svg.kchart").scroll_into_view_if_needed()
    bb = p.pg.eval_on_selector("#stockCard svg.kchart", "e => { const r = e.getBoundingClientRect(); return [r.x, r.y, r.width, r.height]; }")
    p.pg.mouse.click(bb[0] + 3, bb[1] + bb[3] / 3); p.pg.wait_for_timeout(100)
    rd = p.text("#stockCard .kread")
    assert rd.startswith("2026-09-01") and "除權息" not in rd, rd
    assert not p.errs, p.errs
    p.close()


def test_k_degrade_off_err(server, ctx):
    """K2：分片 date≠L.date → 不一致句、不畫；404 → 無法讀取（未知）；壞形狀（k 長度不符）→ 無法讀取。"""
    L, T = scen("1_none")
    for kk, txt in ((k_shard("2026-01-01", {"2330": _k_ser()}), "日 K 資料與分數日期不一致"),
                    ("x", "日 K 資料無法讀取（未知）"),
                    (k_shard(LAST, {"2330": {**_k_ser(), "k": [[1, 1, 1, 1, 1]]}}), "日 K 資料無法讀取（未知）")):
        p = Page(ctx, server, L, T, hash_="#tab=stock&code=2330", k={"23": kk} if kk != "x" else {})
        p.pg.wait_for_selector("#stockCard .kbox", timeout=5000); p.pg.wait_for_timeout(400)
        assert txt in p.text("#stockCard .kbox") and p.ev("document.querySelectorAll('#stockCard svg.kchart').length") == 0
        p.errs = [e for e in p.errs if "404" not in e]
        assert not p.errs, p.errs
        p.close()


def test_k_market_cards_and_no_overflow(server, ctx):
    """K3：觀大勢兩張大盤卡各一張日 K（量單位億元）；375／390／1280 診個股與觀大勢 scrollWidth<=innerWidth。"""
    L, T = scen("1_none")
    mser = {"twse": {**_k_ser(), "x": []}, "tpex": {**_k_ser(), "x": []}}
    for w in (375, 390, 1280):
        p = Page(ctx, server, L, T, k={"23": k_shard(LAST, {"2330": _k_ser()}), "market": k_shard(LAST, mser, key="market")})
        p.pg.set_viewport_size({"width": w, "height": 900})
        p.wait_card(); p.pg.wait_for_selector("#main .kbox svg.kchart", timeout=5000); p.pg.wait_for_timeout(200)
        assert p.ev("document.querySelectorAll('#main .card .kbox svg.kchart').length") == 2
        assert "億元" in p.text("#main .kbox .kread")
        assert p.ev("document.documentElement.scrollWidth <= innerWidth"), w
        p.pg.goto(server + "#tab=stock&code=2330"); p.pg.wait_for_selector("#stockCard .kbox svg.kchart", timeout=5000); p.pg.wait_for_timeout(200)
        assert p.ev("document.documentElement.scrollWidth <= innerWidth"), w
        assert not p.errs, p.errs
        p.close()


# ---------- P4-E2 交易限制旗標（docs/P4-PREVIEW.md §20）----------

def test_lim_flags_lazy_and_render(server, ctx):
    """LM1：首屏不抓 lim.json；查 2330 才抓一次（再查 2317 不重抓）；在日 K 之後、公告之前；旗標文字、未檢查、資格與免責；三寬度不溢出。"""
    L, T = scen("1_none")
    stocks = {"2330": {"dp": {"st": "active", "from": "2026-09-20", "to": LAST, "measure": "第一次處置"}, "ms": 1, "dn": 1,
                       "nt": {"d": LAST, "cnt": 3, "info": "x"}, "n10": 4,
                       "tm": {"from": LAST, "to": LAST, "reason": "除息", "infer": True}},
              "2317": {"noc": 1}}
    doc = lim_doc(LAST, stocks, fail=("halt|twse",))
    for w in (375, 390, 1280):
        p = Page(ctx, server, L, T, lim=doc)
        p.pg.set_viewport_size({"width": w, "height": 900})
        p.wait_card(); p.pg.wait_for_timeout(200)
        assert p.lim_reqs == []
        p.pg.click('#tabs .tab[data-tab="stock"]'); p.pg.wait_for_selector("#code", timeout=5000)
        p.pg.fill("#code", "2330"); p.pg.click("#go"); p.pg.wait_for_selector("#limBox ul li", timeout=5000)
        assert len(p.lim_reqs) == 1
        pos = p.ev("(() => { const h = document.getElementById('stockCard').innerHTML; return [h.indexOf('class=\"kbox'), h.indexOf('id=\"limBox'), h.indexOf('id=\"evBox')]; })()")
        assert 0 <= pos[0] < pos[1] < pos[2], pos
        t = p.text("#limBox")
        for must in (f"資料日 {LAST}", "停牌／暫停交易未檢查", "處置中（2026-09-20～" + LAST + "）：第一次處置", f"{LAST} 列入注意股", "近 10 份每日快照中 4 天列入",
                     "暫停融券賣出；前一交易日跌停，資料日當日禁止平盤下融（借）券賣出", "得為融資融券標的", "（推定）", "不代表一定有券可借"):
            assert must in t, (must, t)
        assert "累計" not in t and "較早開始的停牌可能未列" in t
        assert p.ev("document.documentElement.scrollWidth <= innerWidth"), w
        p.pg.fill("#code", "2317"); p.pg.click("#go"); p.pg.wait_for_selector("#limBox ul li", timeout=5000)
        t2 = p.text("#limBox")
        assert len(p.lim_reqs) == 1 and "非融資融券標的" in t2 and "—（非融資融券標的）" in t2
        assert not p.errs, p.errs
        p.close()


def test_lim_degrade(server, ctx):
    """LM2：date 不一致 → 中性句；404 → 無法讀取（未知）；壞形狀 → 無法讀取；皆不出現旗標列表。"""
    L, T = scen("1_none")
    for lim, txt in ((lim_doc("2026-01-01"), "交易限制資料與分數日期不一致"), (404, "交易限制資料無法讀取（未知）"),
                     ({"schema": 2}, "交易限制資料無法讀取（未知）")):
        p = Page(ctx, server, L, T, hash_="#tab=stock&code=2330", lim=lim)
        p.pg.wait_for_selector("#limBox", timeout=5000); p.pg.wait_for_timeout(400)
        assert txt in p.text("#limBox") and p.ev("document.querySelectorAll('#limBox ul').length") == 0
        assert not [e for e in p.errs if "404" not in e], p.errs
        p.close()


def test_lim_injection_escaped(server, ctx):
    """LM3：處置措施／原因／注意資訊注入 <img onerror> → 字面顯示、不執行。"""
    L, T = scen("1_none")
    X = '<img src=x onerror="window.__xss=1">'
    doc = lim_doc(LAST, {"2330": {"dp": {"st": "active", "from": LAST, "to": LAST, "measure": X}, "nt": {"d": LAST, "cnt": 1, "info": X},
                                  "tm": {"from": LAST, "to": LAST, "reason": X, "infer": False}}})
    p = Page(ctx, server, L, T, hash_="#tab=stock&code=2330", lim=doc)
    p.pg.wait_for_selector("#limBox ul li", timeout=5000); p.pg.wait_for_timeout(200)
    assert p.ev("window.__xss") is None and p.ev("document.querySelectorAll('#limBox img').length") == 0 and X in p.text("#limBox")
    p.close()



# ---------- #77 T3 試算卦（docs/P4-PREVIEW.md §23）----------
def _trial_box_text(p, sel="#main .card .trialbox"):
    p.pg.wait_for_selector(sel + " h3", timeout=5000)
    return p.text(sel)


def test_trial_market_block_render_order_and_widths(server, ctx):
    """TR1：觀大勢兩張大盤卡皆在卦象卡之後、日 K 之前出現試算卦；推算／美股／翻爻／標示文字；切期間與分頁不重抓；三寬度不溢出。"""
    L, T = scen("1_none")
    doc = trial_doc(L)
    for w in (375, 390, 1280):
        p = Page(ctx, server, L, T, trial=doc)
        p.pg.set_viewport_size({"width": w, "height": 900})
        p.wait_card()
        t = _trial_box_text(p)
        for must in (f"試算卦｜目標 {TRIAL_T2}", "試算", "五爻推算", "70.0 → 40.0（陽→陰）",
                     f"外資台指期淨未平倉 −90,876 口＝{LAST} 官方 −92,241＋夜盤外資淨額 +1,365",
                     "70.0 → 47.0", "美股收盤 2026-09-24 → 2026-09-25", f"依據：正式卦 {LAST}＋夜盤（歸屬 {TRIAL_T2}）＋美股收盤至 2026-09-25",
                     "其餘爻沿用正式卦", "AI 研判，未經回測，非保證。"):
            assert must in t, (must, t)
        assert p.ev("document.querySelectorAll('#main .card .trialbox h3').length") == 2
        pos = p.ev("(() => { const h = document.querySelector('#main .card').innerHTML; return [h.indexOf('class=\"hexrow'), h.indexOf('class=\"trialbox'), h.indexOf('class=\"kbox')]; })()")
        assert 0 <= pos[0] < pos[1] < pos[2], pos
        assert p.ev("document.documentElement.scrollWidth <= innerWidth"), w
        p.pg.click('.chip[data-h="swing"]'); p.pg.wait_for_timeout(200)
        assert "（陽→陰）" not in p.text("#main .card .trialbox") and "70.0 → 40.0" in p.text("#main .card .trialbox")
        p.pg.click('#tabs .tab[data-tab="rank"]'); p.pg.wait_for_timeout(200)
        p.pg.click('#tabs .tab[data-tab="market"]'); p.pg.wait_for_timeout(200)
        assert len(p.trial_reqs) == 1
        assert not p.errs, p.errs
        p.close()


def test_trial_stock_block(server, ctx):
    """TR2：診個股查 2330 → 卦象卡之後、日 K 之前出現試算卦（只有上爻、隨大盤試算方向）；整頁只抓 trial.json 一次。"""
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, trial=trial_doc(L))
    p.wait_card()
    p.pg.click('#tabs .tab[data-tab="stock"]'); p.pg.wait_for_selector("#code", timeout=5000)
    p.pg.fill("#code", "2330"); p.pg.click("#go")
    t = _trial_box_text(p, "#stockCard .trialbox")
    assert "上 外部環境：70.0 → 55.0（隨大盤試算方向重算）" in t and "AI 研判，未經回測，非保證。" in t
    assert "五爻" not in t and "夜盤未取得" not in t
    pos = p.ev("(() => { const h = document.getElementById('stockCard').innerHTML; return [h.indexOf('class=\"hexrow'), h.indexOf('class=\"trialbox'), h.indexOf('class=\"kbox')]; })()")
    assert 0 <= pos[0] < pos[1] < pos[2], pos
    assert len(p.trial_reqs) == 1 and not p.errs, p.errs
    p.close()


@pytest.mark.parametrize("variant", ["stale_base", "caught_up", "params", "status"])
def test_trial_hidden_when_not_live(server, ctx, variant):
    """TR3：正式卦已換日（base_date ≠ latest.date）、目標日不晚於正式卦、params_sha 不同、status 不是 ok → 整塊不佔位、不出錯。"""
    L, T = scen("1_none")
    doc = {"stale_base": lambda: trial_doc(L, base="2026-09-25"), "caught_up": lambda: trial_doc(L, target=LAST),
           "params": lambda: trial_doc(L, params_sha="zzz"), "status": lambda: trial_doc(L, status="no_new_inputs")}[variant]()
    p = Page(ctx, server, L, T, trial=doc)
    p.wait_card(); p.pg.wait_for_timeout(300)
    assert len(p.trial_reqs) == 1
    assert p.ev("[...document.querySelectorAll('#main .trialbox')].every(e => e.innerHTML === '' && e.offsetHeight === 0)")
    assert not p.errs, p.errs
    p.close()


@pytest.mark.parametrize("bad", [404, "not json", {"schema": 2}, "cols"])
def test_trial_read_failure_neutral_notice(server, ctx, bad):
    """TR3b：讀取失敗／形狀不符 → 中性句「試算卦資料無法讀取（未知）。」，其餘卡片照常。"""
    L, T = scen("1_none")
    if bad == "cols":
        bad = trial_doc(L, stock_cols=["l6", "bs", "kw", "kwp", "lp", "lf"])   # 欄序不符＝形狀不符
    p = Page(ctx, server, L, T, trial=bad)
    p.wait_card()
    t = _trial_box_text(p)
    assert "試算卦資料無法讀取（未知）。" in t
    p.errs = [e for e in p.errs if "404" not in e and "Failed to load resource" not in e]
    assert not p.errs, p.errs
    p.close()


def test_trial_night_missing(server, ctx):
    """TR4：夜盤未取得（只換上爻）→「夜盤未取得」標示、五爻沿用正式值、依據寫夜盤未取得。"""
    L, T = scen("1_none")
    p = Page(ctx, server, L, T, trial=trial_doc(L, changed=(6,), night_ok=False))
    p.wait_card()
    t = _trial_box_text(p)
    assert "夜盤未取得" in t and "夜盤未取得，沿用正式值" in t and "五爻推算" not in t and "70.0 → 47.0" in t
    assert f"夜盤（歸屬 {TRIAL_T2}）未取得" in t
    assert not p.errs, p.errs
    p.close()


def test_trial_injection_escaped(server, ctx):
    """TR5：trial.json 內的字串（卦名、產出時刻、日期以外欄位）一律逃逸，不執行。"""
    L, T = scen("1_none")
    X = '<img src=x onerror="window.__xss=1">'
    doc = trial_doc(L, generated_at=X)
    doc["market"]["twse|short"]["name"] = X
    doc["us"]["asof_trial"] = X
    p = Page(ctx, server, L, T, trial=doc)
    p.wait_card()
    t = _trial_box_text(p)
    p.pg.wait_for_timeout(200)
    assert p.ev("window.__xss === undefined")
    assert p.ev("document.querySelectorAll('#main .trialbox img').length") == 0
    assert "<img" in t and "美股收盤 2026-09-24 → —" in t and "產出 —" in t
    assert not p.errs, p.errs
    p.close()


def test_trial_provisional_branch_with_array_lp(server, ctx):
    """TR6：試算正式爻未全部確立（lf null）→ 用 lp／kwp 標「試算暫定卦」並畫六爻圖；後端的 lp 是 0/1 陣列（build_trial.py
    lines_provisional），前端字串與陣列都收。大盤與個股各一。"""
    L, T = scen("1_none")
    doc = trial_doc(L)
    m = doc["market"]["twse|short"]
    m.update(lf=None, kw=None, name=None, kwp=36, namep=NAME[36], lp=[int(c) for c in BITS[36]])
    doc["stocks"]["2330"]["short"] = [55.0, 50.0, None, 36, None, [int(c) for c in BITS[36]]]
    p = Page(ctx, server, L, T, trial=doc)
    p.wait_card()
    t = _trial_box_text(p)
    assert "試算暫定卦（六爻未全部確認）" in t and NAME[36] in t
    assert p.ev("document.querySelector('#main .card .trialbox').querySelectorAll('.hexfig .yao').length") == 6
    assert "（陽→陰）" not in t                                          # 試算 lf 不齊 → 不判翻爻
    p.pg.click('#tabs .tab[data-tab="stock"]'); p.pg.wait_for_selector("#code", timeout=5000)
    p.pg.fill("#code", "2330"); p.pg.click("#go")
    t2 = _trial_box_text(p, "#stockCard .trialbox")
    assert "試算暫定卦（六爻未全部確認）" in t2 and p.ev("document.querySelectorAll('#stockCard .trialbox .hexfig .yao').length") == 6
    assert not p.errs, p.errs
    p.close()


# ---------------------------------------------------------------------------
# P4-L3 選多空分頁（docs/P4-PREVIEW.md §26）
PICK_TAGS_PY = ["AI 研判，未經回測，非保證", "依量化分數排序，不依卦象吉凶", "不代表一定有券可借", "門檻與名額皆為候選假說", "已列入事後驗證"]


def wait_pick(p):
    p.pg.wait_for_selector("#pickTbl, #pickBox .notice", timeout=10000)
    p.pg.wait_for_timeout(300)
    return p


def test_pick_lazy_load_and_first_screen(server, ctx):
    """PK1：首屏（觀大勢）不抓 pick.json；進分頁抓一次；切期間／市場／方向不再抓。"""
    L, T = rank_latest(), base_timeline()
    p = Page(ctx, server, L, T).wait_card()
    assert p.pick_reqs == []
    p.pg.click('#tabs .tab[data-tab="pick"]'); wait_pick(p)
    assert len(p.pick_reqs) == 1
    for sel in ('#pick .chip[data-h="mid"]', '#pick .chip[data-pmk="tpex"]', '#pick .chip[data-pd="short"]', '#pick .chip[data-h="swing"]'):
        p.pg.click(sel); p.pg.wait_for_timeout(120)
    assert len(p.pick_reqs) == 1
    assert p.ev("location.hash") == "#tab=pick&pm=tpex&pd=short&h=swing"
    assert not p.errs, p.errs
    p.close()


def test_pick_render_long_short(server, ctx):
    """PK2：常駐標示逐字；排名版說明句；做多表頭與列；做空多扣分前與扣分項欄；不出現候選級／資格字樣。"""
    L, T = rank_latest(), base_timeline()
    p = wait_pick(Page(ctx, server, L, T, "#tab=pick"))
    assert [p.ev(f"document.querySelectorAll('#pick .pkt')[{i}].textContent") for i in range(5)] == PICK_TAGS_PY
    assert "方向門檻尚未校準，暫不分級：下表只是方向排名，不是候選名單。" in p.text("#pickBox")
    assert "基本狀態 S4（陰陰）" in p.text("#pickBox") and "名額（僅供參考）做多 2／做空 7" in p.text("#pickBox")
    heads = p.ev("[...document.querySelectorAll('#pickTbl thead th')].map(e=>e.textContent)")
    assert heads == ["名次", "代號", "股名", "總分", "風險", "交易限制／旗標"]
    rows = p.ev("document.querySelectorAll('#pickTbl tbody tr').length")
    tw = sorted(c for c in L["stocks"] if L["stocks"][c]["market"] == "twse")
    assert rows == min(30, len(tw))
    first = p.ev("document.querySelector('#pickTbl tbody tr').innerText")
    assert L["names"][tw[0]][0] in first and "80.00" in first and "財報類公告" in first
    t = p.text("#pickTbl")
    assert "流動性未達" in t and "停牌" in t and "注意股" in t and "跳空" in t
    p.pg.click('#pick .chip[data-pd="short"]'); p.pg.wait_for_timeout(200)
    heads = p.ev("[...document.querySelectorAll('#pickTbl thead th')].map(e=>e.textContent)")
    assert heads == ["名次", "代號", "股名", "做空分數", "扣分前", "風險", "交易限制／旗標", "扣分項"]
    t = p.text("#pickTbl")
    assert "追價（缺值）" in t and "非信用交易標的" in t and "前日跌停（禁平盤下放空）" in t
    assert "跌深" in t and "軋空未檢查" in t and "融資出盡（缺值扣分）" in t
    main = p.text("#main")
    for w in ("放空公開資格", "資格已確認", "做空研究候選", "做多候選"):
        assert w not in main
    p.pg.click('#pickDetail summary'); p.pg.wait_for_timeout(100)
    assert "扣分前 0.92～0.99、扣分後 0.80～0.97" in p.text("#pickDetail")
    assert "做空分數未經任何回測。" in p.text("#pickDetail") and "總分排序" in p.text("#pickDetail")
    assert not p.errs, p.errs
    p.close()


def test_pick_long_disclosure_uses_rank_disc(server, ctx):
    """PK3：做多說明沿用總分排序的逐期間驗證結果（RANK_DISC_H 原文）。"""
    L, T = rank_latest(), base_timeline()
    disc = _html_obj3((ROOT / "index.html").read_text(encoding="utf-8"), "RANK_DISC_H")
    for h in ("short", "swing", "mid"):
        p = wait_pick(Page(ctx, server, L, T, f"#tab=pick&h={h}" if h != "short" else "#tab=pick"))
        p.pg.click('#pickDetail summary'); p.pg.wait_for_timeout(100)
        assert p.text("#pickDetail .pk-h") == "總分的逐期間驗證結果：" + disc[h]
        p.close()


def test_pick_degrade(server, ctx):
    """PK4：date 不一致／404／壞形狀 → 中性句、無表格；未判定 → 原因句；空名單 → 說明句。"""
    L, T = rank_latest(), base_timeline()
    for pk, txt in ((pick_doc(L, date="2026-01-01"), "選多空資料與分數日期不一致，暫不顯示。"), (404, "選多空資料無法讀取（未知）。"),
                    ({"schema": 2}, "選多空資料無法讀取（未知）。"), ("{bad", "選多空資料無法讀取（未知）。")):
        p = wait_pick(Page(ctx, server, L, T, "#tab=pick", pick=pk))
        assert txt in p.text("#pickBox") and p.ev("document.querySelectorAll('#pickTbl').length") == 0
        assert not [e for e in p.errs if "404" not in e], p.errs
        p.close()
    p = wait_pick(Page(ctx, server, L, T, "#tab=pick", pick=pick_doc(L, undet=("twse|short",))))
    assert "基本狀態未判定（大盤資料不足），本市場本期間兩方向都不出排名。" in p.text("#pickBox")
    assert "基本狀態 未判定" in p.text("#pickBox") and p.ev("document.querySelectorAll('#pickTbl').length") == 0
    p.pg.click('#pick .chip[data-pmk="tpex"]'); p.pg.wait_for_timeout(150)
    assert p.ev("document.querySelectorAll('#pickTbl').length") == 1
    p.close()
    p = wait_pick(Page(ctx, server, L, T, "#tab=pick", pick=pick_doc(L, rows={"long": []})))
    assert "目前沒有可排序的個股。" in p.text("#pickBox")
    p.close()


def test_pick_hash_whitelist(server, ctx):
    """PK5：pm／pd 只收白名單，非法值靜默退回預設；其他分頁不寫 pm／pd。"""
    L, T = rank_latest(), base_timeline()
    p = wait_pick(Page(ctx, server, L, T, "#tab=pick&pm=xx&pd=%3Cimg%3E"))
    assert p.ev("document.querySelector('#pick .chip[data-pmk].active').dataset.pmk") == "twse"
    assert p.ev("document.querySelector('#pick .chip[data-pd].active').dataset.pd") == "long"
    assert p.ev("location.hash") == "#tab=pick"
    p.pg.click('#tabs .tab[data-tab="rank"]'); p.pg.wait_for_timeout(200)
    assert "pm=" not in p.ev("location.hash") and "pd=" not in p.ev("location.hash")
    p.close()


def test_pick_injection_escaped(server, ctx):
    """PK6：股名與各標籤欄注入字串不執行、以字面顯示；代號不合白名單的列不出現。"""
    L, T = rank_latest(), base_timeline()
    tw = sorted(c for c in L["stocks"] if L["stocks"][c]["market"] == "twse")
    L["names"][tw[0]] = [X_INJ, X_INJ]
    row = {"r": 1, "id": tw[0], "s": 80.0, "g": X_INJ, "vi": [X_INJ], "lq": 1, "rm": [X_INJ], "rs": [X_INJ], "tg": [X_INJ], "lu": 0, "ev": [X_INJ]}
    bad = {**row, "r": 2, "id": X_INJ}
    srow = {**row, "raw": X_INJ, "d": {"D1": X_INJ}}
    p = wait_pick(Page(ctx, server, L, T, "#tab=pick", pick=pick_doc(L, rows={"long": [row, bad], "short": [srow]})))
    assert X_INJ in p.text("#pickTbl") and p.ev("document.querySelectorAll('#pickTbl tbody tr').length") == 1
    p.pg.click('#pick .chip[data-pd="short"]'); p.pg.wait_for_timeout(200)
    assert X_INJ in p.text("#pickTbl")
    assert p.ev("window.__xss") is None and p.ev("document.querySelectorAll('#main img').length") == 0
    p.close()


@pytest.mark.parametrize("width", [375, 390, 1280])
def test_pick_widths_no_horizontal_overflow(server, browser, width):
    """PK7：三寬度兩方向皆無頁面級水平捲軸；≤480px 代號與扣分前欄隱藏、代號併入股名第二行。"""
    L, T = rank_latest(), base_timeline()
    c = browser.new_context(viewport={"width": width, "height": 900})
    tw = sorted(x for x in L["stocks"] if L["stocks"][x]["market"] == "twse")
    busy = [{"r": i + 1, "id": x, "s": 70.0 - i, "raw": 75.0 - i, "g": "D", "vi": ["vol", "chase", "gap", "dd"], "lq": 0,
             "rm": ["noc", "tm_active"], "rs": ["dn", "tm_upcoming"], "tg": ["notice", "altered"], "lu": 1, "ev": ["report", "long_black"],
             "d": {"D1": "miss", "D2": "unchecked", "D3": "miss"}} for i, x in enumerate(tw[:10])]   # 旗標最多的列：守桌機不需橫捲
    p = wait_pick(Page(c, server, L, T, "#tab=pick", pick=pick_doc(L, rows={"short": busy})))
    p.pg.click('#pickDetail summary'); p.pg.wait_for_timeout(100)   # 展開說明（state.pmore 跨方向保留）
    for d in ("long", "short"):
        p.pg.click(f'#pick .chip[data-pd="{d}"]'); p.pg.wait_for_timeout(200)
        assert p.ev("document.getElementById('pickDetail').open") is True
        sw, iw = p.ev("[document.documentElement.scrollWidth, innerWidth]")
        assert sw <= iw, (width, d, sw, iw)
        vis = p.ev("[...document.querySelectorAll('#pickTbl thead th')].filter(e=>getComputedStyle(e).display!=='none').map(e=>e.textContent)")
        if width <= 480:
            assert "代號" not in vis and "扣分前" not in vis
            assert p.ev("getComputedStyle(document.querySelector('#pickTbl .pk-c2')).display") == "block"
        else:
            assert "代號" in vis
            tw_ = p.ev("[document.querySelector('#pick .tblwrap').scrollWidth, document.querySelector('#pick .tblwrap').clientWidth]")
            assert tw_[0] <= tw_[1], (d, tw_)   # 桌機：旗標／扣分項欄可換行，表格不需橫捲
    assert not p.errs, p.errs
    p.close()
    c.close()


def test_pick_rank_tab_untouched(server, ctx):
    """PK8：總分排序分頁的文案常數與禁用詞守門不受影響（分頁內不出現「選多空」）。"""
    L, T = rank_latest(), base_timeline()
    p = Page(ctx, server, L, T, "#tab=rank")
    wait_rank(p)
    assert "選多空" not in p.text("#main")
    assert p.pick_reqs == []
    p.close()



# ---------------------------------------------------------------------------
# P4-L3b 候選分級（docs/P4-PREVIEW.md §28）
def pick_grade_doc(L, short_list=False, empty_long=False, outside=True):
    """mode=grade fixture：每區塊做多候選＝排名前 2 名、做空確認＝排名 1、3，研究＝排名 2；outside=True 時做空另加一檔前 30 名外的候選（只在 cand）。"""
    d = pick_doc(L, mode="grade")
    d["t0"] = {"status": "ok", "version": "q84.40-cb3f2d905846"}
    for k, b in d["blocks"].items():
        lg, sh = b["long"], b["short"]
        extra = []
        if outside and sh:
            extra = [{**sh[-1], "id": "9999", "r": 77, "s": 50.0, "raw": 66.0}]
        b["threshold"] = {"long": 65.42, "short": 71.26}
        b["lists"] = {"long": [] if empty_long else [r["id"] for r in lg[:2]],
                      "short_confirmed": [sh[0]["id"], sh[2]["id"]] if len(sh) > 2 else [],
                      "short_research": [sh[1]["id"]] + [x["id"] for x in extra] if len(sh) > 1 else [],
                      "short_list": {"long": False, "short": short_list}, "watch": {"long": 100, "short": 90}, "reason": None}
        b["cand"] = {"long": [r for r in lg if r["id"] in b["lists"]["long"]],
                     "short": [r for r in sh if r["id"] in b["lists"]["short_confirmed"] + b["lists"]["short_research"]] + extra}
    return d


def _grade_latest():
    L = rank_latest()
    L["names"]["9999"] = ["前三十外", "測試業"]
    return L


def test_pick_grade_long(server, ctx):
    """PG1：做多候選表依 lists 順序、門檻／名額／觀望／版本、模式句、排序說明、排名表標題。"""
    L, T = _grade_latest(), base_timeline()
    doc = pick_grade_doc(L)
    p = wait_pick(Page(ctx, server, L, T, "#tab=pick", pick=doc))
    b = doc["blocks"]["twse|short"]
    ids = p.ev("[...document.querySelectorAll('#pickCandL tbody tr')].map(t=>t.querySelector('a, .pk-c2').textContent)")
    assert ids == b["lists"]["long"]
    t = p.text("#pickBox")
    assert "方向門檻已依訓練段資料校準" in t and "門檻版本 q84.40-cb3f2d905846" in t
    assert "名額 2・門檻 65.42・觀望（未列入候選）100 檔" in t
    assert "做多候選（2 檔）" in t and "候選順序＝分數在池內的百分位減風險等級減項" in t
    assert "方向排名（前 30，依分數排列；未套門檻、名額與風險減項）" in t
    assert p.ev("document.querySelectorAll('#pickTbl').length") == 1
    assert "放空公開資格已確認" not in t
    assert not p.errs, p.errs
    p.close()


def test_pick_grade_short_groups_and_outside_top30(server, ctx):
    """PG2：做空分兩組；前 30 名外的候選取 cand 列（分數有值）；名單不足句。"""
    L, T = _grade_latest(), base_timeline()
    doc = pick_grade_doc(L, short_list=True)
    p = wait_pick(Page(ctx, server, L, T, "#tab=pick&pd=short", pick=doc))
    b = doc["blocks"]["twse|short"]
    t = p.text("#pickBox")
    assert "放空公開資格已確認（2 檔）" in t and "做空研究候選（2 檔）" in t
    assert "不代表一定有券可借" in t and "停券期間未明" in t and "只列為研究參考" in t and "（以扣分前分數比較）" in t
    assert "名單不足：通過門檻且未被剔除的個股少於名額，依規則不補足。" in t
    rc = p.ev("[...document.querySelectorAll('#pickCandR tbody tr')].map(t=>t.innerText)")
    assert len(rc) == 2 and "前三十外" in rc[1] and "50.00" in rc[1] and "66.00" in rc[1]
    cc = p.ev("[...document.querySelectorAll('#pickCandC tbody tr')].length")
    assert cc == len(b["lists"]["short_confirmed"])
    assert not p.errs, p.errs
    p.close()


def test_pick_grade_empty_and_rank_unchanged(server, ctx):
    """PG3：做多候選空 → 說明句；mode=rank 時沒有候選區塊、沒有排名表標題（L3 行為不變）。"""
    L, T = _grade_latest(), base_timeline()
    p = wait_pick(Page(ctx, server, L, T, "#tab=pick", pick=pick_grade_doc(L, empty_long=True)))
    assert "做多候選（0 檔）" in p.text("#pickBox") and "今日沒有符合條件的個股。" in p.text("#pickBox")
    assert p.ev("document.querySelectorAll('#pickCandL').length") == 0
    p.close()
    p = wait_pick(Page(ctx, server, L, T, "#tab=pick"))
    assert p.ev("document.querySelectorAll('#pickCands, .pkrankh').length") == 0
    assert "方向門檻尚未校準，暫不分級" in p.text("#pickBox") and "門檻版本" not in p.text("#pickBox")
    p.close()


def test_pick_grade_undetermined(server, ctx):
    """PG4：未判定區塊只出原因句，不出候選。"""
    L, T = _grade_latest(), base_timeline()
    doc = pick_grade_doc(L)
    doc["blocks"]["twse|short"].update({"basic_state": "undetermined", "reason": "basic_state_undetermined", "long": [], "short": []})
    p = wait_pick(Page(ctx, server, L, T, "#tab=pick", pick=doc))
    assert "基本狀態未判定" in p.text("#pickBox") and p.ev("document.querySelectorAll('#pickCands').length") == 0
    p.close()


def test_pick_grade_injection(server, ctx):
    """PG5：lists 內非代號字串略過；cand 列與版本字串注入不執行。"""
    L, T = _grade_latest(), base_timeline()
    doc = pick_grade_doc(L)
    b = doc["blocks"]["twse|short"]
    b["lists"]["long"] = [X_INJ] + b["lists"]["long"]
    b["cand"]["long"][0] = {**b["cand"]["long"][0], "vi": [X_INJ], "tg": [X_INJ]}
    doc["t0"]["version"] = X_INJ
    p = wait_pick(Page(ctx, server, L, T, "#tab=pick", pick=doc))
    assert p.ev("document.querySelectorAll('#pickCandL tbody tr').length") == 2
    assert X_INJ in p.text("#pickBox")
    assert p.ev("window.__xss") is None and p.ev("document.querySelectorAll('#main img').length") == 0
    p.close()


@pytest.mark.parametrize("width", [375, 390, 1280])
def test_pick_grade_widths(server, browser, width):
    """PG6：分級畫面三寬度兩方向無頁面級水平捲軸；≤480px 候選表代號欄隱藏、代號併入股名第二行。"""
    L, T = _grade_latest(), base_timeline()
    c = browser.new_context(viewport={"width": width, "height": 900})
    p = wait_pick(Page(c, server, L, T, "#tab=pick", pick=pick_grade_doc(L)))
    for d in ("long", "short"):
        p.pg.click(f'#pick .chip[data-pd="{d}"]'); p.pg.wait_for_timeout(200)
        sw, iw = p.ev("[document.documentElement.scrollWidth, innerWidth]")
        assert sw <= iw, (width, d, sw, iw)
        if width <= 480:
            assert p.ev("getComputedStyle(document.querySelector('#pick table.pkcand .pk-c2')).display") == "block"
            assert p.ev("getComputedStyle(document.querySelector('#pick table.pkcand th.pk-opt')).display") == "none"
    assert not p.errs, p.errs
    p.close()
    c.close()


@pytest.mark.parametrize("width", [375, 390, 1280])
def test_status_pick_codes(server, browser, width):
    """P4-L5（§29）：pick_stale／pick_ungraded 在頂列說明行顯示中文、不出現代碼原文、三寬度不溢出。"""
    S = status_doc("2026-10-15", "degraded", degraded=["pick_stale", "pick_ungraded"],
                   products={"web": True, "ind": True, "pick": False},
                   checks={"series_gaps": None, "short_sale": None, "index_missing": [], "official_errors": [],
                           "pick": {"date": "2026-10-14", "mode": "rank", "t0": "absent", "d2": "ok", "lim_date_ok": True}})
    c = browser.new_context(viewport={"width": width, "height": 900})
    p = st_page(c, server, "2026-10-15", "2026-10-15T23:50:00+08:00", status=S)
    st_check(p, "部分降級")
    assert p.text("#stNote") == "部分降級：選多空資料未更新（選多空分頁可能不顯示）；選多空未啟用門檻分級（暫以方向排名顯示）。"
    assert "pick_" not in p.text("body")
    sw, iw = p.ev("[document.documentElement.scrollWidth, innerWidth]")
    assert sw <= iw
    p.close()
    c.close()


# ---------- P4-F 條件篩選（docs/P4-PREVIEW.md §30）----------
SF_DISC = "依條件列出、不排序不評價；非買賣訊號、非候選名單。"
SF_IND = ["半導體業", "電子零組件業", "航運業"]
SF_KWS = [1, 14, 34, 43]


def sf_latest(n=130):
    """base_latest ＋ n 檔合成股（代號 6100+i）：兩市場、三產業、池外每 5 檔 1 檔、短線卦輪 1／14／34／43、
    每 7 檔 1 檔正式卦待補、每 6 檔 1 檔初爻未定、每 11 檔 1 檔 bs 缺、每 13 檔 1 檔缺 swing。"""
    L = base_latest()
    for i in range(n):
        code = str(6100 + i)
        kw = SF_KWS[i % 4]
        sh = entry(None if i % 7 == 3 else kw, bs=None if i % 11 == 2 else round(40 + i * 0.3, 2))
        if i % 6 == 1:
            sh["st"] = "-" + sh["st"][1:]
        s = {"market": "tpex" if i % 2 else "twse", "in_rank_pool": 0 if i % 5 == 4 else 1,
             "short": sh, "swing": entry(SF_KWS[(i + 1) % 4]), "mid": entry(34)}
        if i % 13 == 7:
            del s["swing"]
        L["stocks"][code] = s
        L["names"][code] = [f"篩{i:03d}", SF_IND[i % 3]]
    return L


def sf_timeline(L):
    """每檔每期間 N 日；6100+i 中 i%4==0 者短線前一日正式卦不同（換卦）、i%8==2 者前一日列缺（null，不算換卦）。"""
    ser = {}
    for code, s in L["stocks"].items():
        for h in ("short", "swing", "mid"):
            e = s.get(h)
            ser[f"{code}|{h}"] = [[e["kw"], e["st"]] if e else None for _ in range(N)]
    for k, e in L["market"].items():
        ser[k] = [[e["kw"], e["st"]] for _ in range(N)]
    for code in L["stocks"]:
        if code.startswith("61"):
            i = int(code) - 6100
            if i % 4 == 0:
                ser[f"{code}|short"][N - 2] = [64, "nynyny"]
            if i % 8 == 2:
                ser[f"{code}|short"][N - 2] = None
    return {"schema": 1, "dates": list(DATES), "ps": [B] * N, "series": ser}


def sf_expected(L, T, h="short", mk="all", ind="", pool="all", kw=None, lines=("",) * 6, chg=False, lim=None, limv="all", ev=None):
    LIMF = {"any": lambda f: len(f) > 0, "none": lambda f: len(f) == 0, "halt": lambda f: bool(f.get("ht")),
            "disposal": lambda f: bool(f.get("dp")), "notice": lambda f: bool(f.get("nt") or f.get("n10")),
            "altered": lambda f: bool(f.get("al")), "noc": lambda f: bool(f.get("noc")),
            "short": lambda f: bool(f.get("ms") or f.get("sbl") or f.get("dn")), "term": lambda f: bool(f.get("tm"))}
    CATS = {"halt": ["halt"], "disposal": ["disposal"], "notice": ["notice"], "altered": ["altered"], "noc": ["margin"],
            "short": ["margin"], "term": ["term"]}
    allc = ["halt", "disposal", "notice", "altered", "margin", "term"]
    idx = T["dates"].index(L["date"]) if chg else None
    out, unk = [], 0
    for code in sorted(L["stocks"]):
        s = L["stocks"][code]
        c = s.get(h)
        if not c:
            continue
        if mk != "all" and s["market"] != mk:
            continue
        if ind and L["names"].get(code, [None, None])[1] != ind:
            continue
        if pool == "in" and s.get("in_rank_pool") != 1:
            continue
        if pool == "out" and s.get("in_rank_pool") == 1:
            continue
        if kw is not None and not (c.get("lf") is not None and c.get("kw") == kw):
            continue
        st = c.get("st") or ""
        if any(lines[i] and (st[i] if i < len(st) else "") != lines[i] for i in range(6)):
            continue
        if chg:
            ser = T["series"].get(f"{code}|{h}")
            a, b = (ser[idx - 1], ser[idx]) if ser else (None, None)
            if not (a and b and a[0] is not None and b[0] is not None and a[0] != b[0]):
                continue
        if ev is not None and code not in ev:
            continue
        if lim is not None and limv != "all":
            f = lim["stocks"].get(code, {})
            on = LIMF[limv](f)
            ck = all(lim["checked"].get(f"{x}|{s['market']}") is True for x in CATS.get(limv, allc))
            hit = on and ck if limv == "none" else on        # none 的判定式即「沒有旗標」
            if (on and not ck) if limv == "none" else (not on and not ck):
                unk += 1
            if not hit:
                continue
        out.append(code)
    return out, unk


def wait_sf(p):
    p.pg.wait_for_selector("#sfCount", timeout=10000)
    p.pg.wait_for_timeout(400)
    return p


def sf_codes(p):
    return p.ev("[...document.querySelectorAll('#sfTbl tbody tr')].map(r => r.querySelector('td').innerText.trim())")


def sf_count(p):
    return int(p.ev("document.querySelector('#sfCount b').textContent"))


def sf_set(p, sel, v):
    p.pg.select_option(sel, v); p.pg.wait_for_timeout(150)


def test_screen_tab_default_and_lazy(server, ctx):
    """SF1：第 6 個分頁；首屏與進分頁皆不抓 lim.json／ev；預設不套條件＝全體依代號；常駐標示逐字；hash 只有 tab；不出現分級字樣。"""
    L = sf_latest(); T = sf_timeline(L)
    p = Page(ctx, server, L, T).wait_card()
    p.pg.click('#tabs .tab[data-tab="screen"]'); wait_sf(p)
    assert p.ev("location.hash") == "#tab=screen"
    assert SF_DISC in p.text("#screen .sfdisc")
    exp, _ = sf_expected(L, T)
    assert sf_count(p) == len(exp) and sf_codes(p) == exp[:100]
    assert p.lim_reqs == [] and p.ev_reqs == [] and p.pick_reqs == []
    t = p.text("#main")
    for w in ("做多", "做空", "候選級", "放空公開資格", "推薦"):
        assert w not in t, w
    assert "非候選名單" in t
    assert not p.errs, p.errs
    p.close()


def test_screen_basic_conditions(server, ctx):
    """SF2：市場／產業／流動性／正式卦／爻態／換卦逐項與組合，與 Python 期望逐筆相同；換期間重算；切分頁回來條件保留。"""
    L = sf_latest(); T = sf_timeline(L)
    p = wait_sf(Page(ctx, server, L, T, "#tab=screen"))
    sf_set(p, "#sfMk", "tpex")
    assert sf_codes(p) == sf_expected(L, T, mk="tpex")[0][:100]
    sf_set(p, "#sfInd", "航運業")
    assert sf_codes(p) == sf_expected(L, T, mk="tpex", ind="航運業")[0]
    sf_set(p, "#sfPool", "out")
    assert sf_codes(p) == sf_expected(L, T, mk="tpex", ind="航運業", pool="out")[0]
    p.pg.click("#sfReset"); p.pg.wait_for_timeout(150)
    sf_set(p, "#sfKw", "43")
    exp = sf_expected(L, T, kw=43)[0]
    assert sf_codes(p) == exp and "3008" in exp
    sf_set(p, "#sfL0", "n")
    assert sf_codes(p) == sf_expected(L, T, kw=43, lines=("n", "", "", "", "", ""))[0]
    p.pg.click("#sfReset"); p.pg.wait_for_timeout(150)
    sf_set(p, "#sfL0", "y"); sf_set(p, "#sfL5", "n")
    assert sf_codes(p) == sf_expected(L, T, lines=("y", "", "", "", "", "n"))[0][:100]
    p.pg.click("#sfReset"); p.pg.wait_for_timeout(150)
    sf_set(p, "#sfChg", "yes")
    exp = sf_expected(L, T, chg=True)[0]
    assert sf_codes(p) == exp and "6100" in exp and "6102" not in exp
    p.pg.click('#screen .chip[data-h="swing"]'); p.pg.wait_for_timeout(200)
    assert sf_codes(p) == sf_expected(L, T, h="swing", chg=True)[0] == []
    assert p.ev("location.hash") == "#tab=screen&h=swing"
    p.pg.click('#tabs .tab[data-tab="rank"]'); p.pg.wait_for_timeout(150)
    p.pg.click('#tabs .tab[data-tab="screen"]'); p.pg.wait_for_timeout(150)
    assert p.ev("document.getElementById('sfChg').value") == "yes"
    assert not p.errs, p.errs
    p.close()


def test_screen_cells_and_more(server, ctx):
    """SF3：欄位（暫定卦標示、bs 缺顯示 —）；超過 100 筆有「顯示全部」，展開後全數、再收回；換條件重設回前 100。"""
    L = sf_latest(); T = sf_timeline(L)
    p = wait_sf(Page(ctx, server, L, T, "#tab=screen"))
    exp = sf_expected(L, T)[0]
    assert len(exp) > 100 and len(sf_codes(p)) == 100
    p.pg.click("#sfMore"); p.pg.wait_for_timeout(200)
    assert sf_codes(p) == exp
    p.pg.click("#sfMore"); p.pg.wait_for_timeout(200)
    assert len(sf_codes(p)) == 100
    p.pg.click("#sfMore"); p.pg.wait_for_timeout(200)
    sf_set(p, "#sfMk", "twse")
    assert len(sf_codes(p)) == min(100, len(sf_expected(L, T, mk="twse")[0]))
    row = p.ev("[...document.querySelectorAll('#sfTbl tbody tr')].find(r => r.innerText.includes('6110')).innerText")
    assert "暫定" in row
    row = p.ev("[...document.querySelectorAll('#sfTbl tbody tr')].find(r => r.innerText.includes('6102')).innerText")
    assert row.rstrip().endswith("—")
    heads = p.ev("[...document.querySelectorAll('#sfTbl thead th')].map(e=>e.textContent)")
    assert heads == ["代號", "股名", "產業", "市場", "卦", "六爻", "總分"]
    assert not p.errs, p.errs
    p.close()


def test_screen_lim_condition(server, ctx):
    """SF4：交易限制旗標選了才抓 lim.json（一次）；any／none／各類與 Python 期望相同；未查核類別的檔不列入並計數。"""
    L = sf_latest(); T = sf_timeline(L)
    lim = lim_doc(L["date"], {"6100": {"ht": {"from": "2026-09-20"}}, "6101": {"noc": 1}, "6104": {"dn": 1},
                               "6105": {"n10": 2}, "6106": {"al": 1}, "2330": {"dp": {"st": "active", "from": "2026-09-20", "to": "2026-10-02"}}},
                  fail=("term|tpex",))
    p = wait_sf(Page(ctx, server, L, T, "#tab=screen", lim=lim))
    assert p.lim_reqs == []
    for v in ("any", "none", "halt", "disposal", "notice", "altered", "noc", "short", "term"):
        sf_set(p, "#sfLim", v); p.pg.wait_for_timeout(200)
        exp, unk = sf_expected(L, T, lim=lim, limv=v)
        assert sf_codes(p) == exp[:100], v
        assert f"不列入（{unk} 檔）" in p.text("#screen"), (v, unk)
    assert len(p.lim_reqs) == 1
    assert sf_expected(L, T, lim=lim, limv="term")[1] > 0
    flagged = set(lim["stocks"])
    allc = ("halt", "disposal", "notice", "altered", "margin", "term")
    ok_mk = {m for m in ("twse", "tpex") if all(lim["checked"][f"{c}|{m}"] for c in allc)}
    none_direct = sorted(c for c, s in L["stocks"].items() if c not in flagged and s["market"] in ok_mk)
    assert sf_expected(L, T, lim=lim, limv="none")[0] == none_direct
    assert sf_expected(L, T, lim=lim, limv="any")[0] == sorted(flagged)
    sf_set(p, "#sfLim", "none"); p.pg.wait_for_timeout(200)
    p.pg.click("#sfMore") if p.ev("!!document.getElementById('sfMore')") else None
    p.pg.wait_for_timeout(200)
    assert sf_codes(p) == none_direct and not (set(sf_codes(p)) & flagged)
    assert not p.errs, p.errs
    p.close()


@pytest.mark.parametrize("bad", [404, "wrongdate"])
def test_screen_lim_degrade(server, ctx, bad):
    """SF5：lim 讀不到／日期不一致 → 說明句、條件不套用（筆數＝全體）。"""
    L = sf_latest(); T = sf_timeline(L)
    lim = 404 if bad == 404 else lim_doc("2026-09-25", {"6100": {"ht": {}}})
    p = wait_sf(Page(ctx, server, L, T, "#tab=screen", lim=lim))
    sf_set(p, "#sfLim", "halt"); p.pg.wait_for_timeout(300)
    t = p.text("#screen")
    assert ("交易限制資料無法讀取（未知）" if bad == 404 else "交易限制資料與分數日期不一致") in t and "條件未套用" in t
    assert sf_count(p) == len(sf_expected(L, T)[0])
    assert all("404" not in e or "lim.json" in e or "Failed to load resource" in e for e in p.errs)
    p.close()


def test_screen_ev_condition_and_degrade(server, ctx):
    """SF6：最近交易日有公告——選了才抓 ev/market.json；只認 in==1 的代號；讀不到時說明句、不套用。"""
    L = sf_latest(); T = sf_timeline(L)
    mk = ev_empty("market", L["date"])
    mk.update({"from": LAST, "to": LAST, "days": [LAST], "rows": [
        [LAST, "6100", "篩000", "sii", "10:00:00", "主旨A", "第1款", 0, 1],
        [LAST, "6103", "篩003", "otc", "11:00:00", "主旨B", "第2款", 0, 1],
        [LAST, "9999", "外", "sii", "12:00:00", "主旨C", "第3款", 0, 0],
        [LAST, "6105", "篩005", "otc", "12:00:00", "主旨D", "第3款", 0, 0]]})
    p = wait_sf(Page(ctx, server, L, T, "#tab=screen", ev={"market": mk}))
    assert p.ev_reqs == []
    sf_set(p, "#sfEv", "yes"); p.pg.wait_for_timeout(300)
    assert sf_codes(p) == ["6100", "6103"] and p.ev_reqs == ["market"]
    assert "本站未對公告做分類或影響判讀" in p.text("#screen")
    p.close()
    p = wait_sf(Page(ctx, server, L, T, "#tab=screen", ev={}))
    sf_set(p, "#sfEv", "yes"); p.pg.wait_for_timeout(300)
    assert "公告資料無法讀取（未知）" in p.text("#screen") and sf_count(p) == len(sf_expected(L, T)[0])
    p.close()


def test_screen_chg_unavailable(server, ctx):
    """SF7：timeline 不含資料日 → 「今日換卦」說明句、不套用。"""
    L = sf_latest(); T = sf_timeline(L)
    T["dates"] = [d.replace("2026-09", "2026-08") for d in T["dates"]]
    p = wait_sf(Page(ctx, server, L, T, "#tab=screen"))
    sf_set(p, "#sfChg", "yes")
    assert "換卦紀錄無法讀取或缺前一日" in p.text("#screen") and sf_count(p) == len(sf_expected(L, T)[0])
    assert not p.errs, p.errs
    p.close()


def test_screen_injection(server, ctx):
    """SF8：股名／產業含 HTML → 以文字顯示、不執行；產業下拉值經 esc。"""
    L = sf_latest(); T = sf_timeline(L)
    X = '<img src=x onerror="window.__xss=1">'
    L["names"]["6100"] = [X, X]
    p = wait_sf(Page(ctx, server, L, T, "#tab=screen"))
    sf_set(p, "#sfInd", X)
    assert sf_codes(p) == ["6100"] and X in p.text("#sfTbl")
    assert p.ev("window.__xss") is None and p.ev("document.querySelectorAll('#sfTbl img').length") == 0
    assert not p.errs, p.errs
    p.close()


@pytest.mark.parametrize("width", [375, 390, 1280])
def test_screen_widths(server, browser, width):
    """SF9：三寬度不水平溢出；≤480px 藏次要欄、代號併入股名欄。"""
    L = sf_latest(); T = sf_timeline(L)
    c = browser.new_context(viewport={"width": width, "height": 900})
    p = wait_sf(Page(c, server, L, T, "#tab=screen"))
    for v in ("all", "tpex"):
        sf_set(p, "#sfMk", v)
        sw, iw = p.ev("[document.documentElement.scrollWidth, innerWidth]")
        assert sw <= iw, (width, v, sw, iw)
    disp = p.ev("getComputedStyle(document.querySelector('#sfTbl th.sf-opt')).display")
    assert (disp == "none") == (width <= 480)
    assert not p.errs, p.errs
    p.close()
    c.close()
