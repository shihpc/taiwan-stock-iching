# 股市易經（taiwan-stock-iching）

把個股與大盤的量化狀態對應到 **64 卦六爻**，輸出可讀的現況描述與候選名單。
「股市雷達」家族第七站。

> **誠實原則**：技術指標為**現況描述、非買賣訊號**，僅供參考。狀態詞用中性色、不寫該買該賣、不做預測。
> 本站所有 AI 研判均標明為研判、非保證。

## 現況：P1 規格完成，P2 尚未開工

| 階段 | 狀態 |
|---|---|
| P0-A 盤點（唯讀）| ✅ 完成，見 `docs/P0A-report.md` |
| P0-B 初始化 | 🔄 進行中（本 commit）|
| P1 規格 | ✅ 完成，見 `spec/` |
| P2 資料 | ⬜ 未開工，前置與驗收條件見 `docs/P2-KICKOFF.md` |
| P3 驗證 | 🟡 進行中：PIT 池、回測資料出口、四源復權（裁定 #51）、`d` 校準、D-3 兩層 parity 結案、**登錄書 v1 凍結（2026-09-28，封存 `docs/pre-registration-v1.md`）→ v2 凍結（2026-10-07，裁定 #71 NaN→Missing 換版，`docs/pre-registration.md` §0；tag `prereg-v2` 待打）**已完成；統計層訓練段＋驗證段已跑（PR-S2，`docs/P3-BACKTEST-VALID.md`：短線兩市場 rejected、波段／中期 insufficient）；保留段 2026-12-27 已跑一次、用完（同樣短線 rejected、波段／中期 insufficient；選多空名單兩方向都沒過，`docs/P4-PREVIEW.md` §38） |
| P4 網站 | ✅ **P4 驗收通過、拿掉「預覽版」**（2026-11-20，`docs/P4-PREVIEW.md` §34：六分頁、日 K、事件、選多空、條件篩選、狀態、備份與還原演練）。沿革：🟡 **預覽版**（2026-09-19 使用者裁定與 P3 並行；`docs/P4-PREVIEW.md`）：`index.html` 觀大勢／診個股、`data/web/` 由每日班產；正式版四入口未做；**裁定 #74**（2026-10-09）：上線範圍＝描述性展示＋三期間依總分排序、逐期間標驗證結果（`docs/P4-PREVIEW.md` §12）；74b（資料層三期間 `bs`）與 74c（第 4 個分頁「總分排序」，§12.9）已實作 |
| P5 盤中 | ⬜ 未開工 |

**2026-09-20 起：`d` 已校準，其餘仍是候選假說。** 212 個子指標的 `d` 由訓練段 603 日以 `p85 ÷ 3` 判準校準
（`ParamSet.calibrated=True`）；**所有 `c`、族／爻權重、`Rules` 門檻常數、90 個 `n/a` 子指標仍未校準**，
仍是候選假說、不是已驗證的參數。**登錄書已凍結**（v1 2026-09-28，封存 `docs/pre-registration-v1.md`；現行 **v2 2026-10-07**，只改 D4-①(a) NaN→Missing、候選清單與判準逐字沿用 v1），凍結內容與 `model_version`／`params_sha` 見 `docs/pre-registration.md` §0。細節見 `docs/P3-CALIBRATION.md`。
校準判準已定死（`d = p85 ÷ 3`，母體限訓練段），但**尚未用真實資料跑過**。

## 佈局

```
spec/     P1 規格（B1 大盤公式／B2 個股參數字典／B3 重播清單／B4 卦文接入／B5 維度表）
          ＋基準文件（v1.2.2、S1、S1a）＋ hexagrams64.json
spec/tools/  規格自檢工具（見下）
docs/     P0-A 查核報告、P2 開工前置、預先登錄書
src/      管線程式（P2 起）
data/     產出 JSON（P2 起）
runs/     每班留痕（§16.1 要求）
```

## 規格自檢工具

`spec/` 的規格由程式守門，不靠人工掃描——這是十二輪交叉檢查換來的教訓：
同一個根因（**宣告的鍵少於實際的變動來源**）復發了九次，其中第九次就發生在
為了根治它而寫的那張表裡。人工掃描每輪都找得到，但每輪也都會再犯一次。

```bash
cd spec
python tools/check_dims.py    # 維度機檢：鍵是否涵蓋所有變動來源（9 條規則）
python tools/inject_test.py   # 故障注入：守門本身還抓不抓得到已知的 32 種回歸
python tools/tblcheck.py *.md # 表格結構：欄數／分隔列／被切斷／孤兒區塊
python tools/gen_b5.py        # 由 dimensions.json 生成 B5；md 不得手改
```

`P1-B5-dimensions.md` 是 `dimensions.json` 的**生成物**。要改維度宣告請改 JSON 後重新生成——
CI 會比對 sha256，手改 md 一定紅。

## 資料契約

新產出的 JSON 頂層必含 `schema`／`generated_at`（ISO8601 +08:00，**產出時刻**）／
`date`（**資料日**，非產出日）／`status`，見 `claude-harness/docs/data-contract.md`。

## 授權邊界（尚未取得）

- 啟用 workflow 排程（目前所有 workflow **無 cron**；觸發僅 `push`／`pull_request`／`workflow_dispatch`）
- Release 上傳
- 付費 AI
- 改既有五站（入口站接入已於 2026-09-26 由使用者授權並完成：taiwan-flow-live-v2 `/status` 第七站 `iching`（PR #10）＋
  shihpc.github.io 第 6 張卡（PR #3）；其餘四站仍未授權）
