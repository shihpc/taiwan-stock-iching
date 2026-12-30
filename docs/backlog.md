# 待辦與已知事項（backlog）

依鐵律第 5 條：範圍外問題記在這裡，不只寫在 PR 說明。每筆寫明來源與登錄日；處理完就刪掉該筆（歷史看 git）。
「現況未查證」表示該筆抄自既有文件，登錄時沒有重新確認。

## 待處理
- B 缺陷（產業中位數非 PIT）：已登錄為 v3 候選，影響未量化（裁定 #73）。
- 每日班分數 2026-09-07～09-14 六日殘留未修。
- `data/web/pick.json` 仍帶前端不再使用的 `lists`／`cand`（2026-12-28 起，`docs/P4-PREVIEW.md` §38.3）：要瘦身時再拿掉，每日快照 `data/pick/<T>.json` 不可動。
- `scripts/model_diff.py` 報告固定印「保留段未動用」、`docs/P3-CALIBRATION.md` 尚有「尚未動用」：保留段 2026-12-27 已用完，下次改這些檔時一併改字。
- postmkt 選股二的易經附註（`PK2_ICH_NOTE`）只寫到驗證段，未提保留段結果；結論方向相同，下次改該頁時一併補。
- 試算卦（裁定 #77）驗證：2027-01-23 由 `trial-verify.yml` 自動判定（`docs/P4-PREVIEW.md` §39）；判完要依 §39.4 改畫面，並刪掉該 workflow 的排程。
以上抄自接手文件，現況未查證。

以下來源＝7710 事故（`docs/P2-DAILY-PLAN.md` §7.8.11），登錄日 2026-12-08：
- 上游 `TaiwanStockInfo` 同一代號同日多列：①轉上市當天 `emerging`＋`twse` 同日平手（6467 於 10-20、7710 於 10-27、7867 於 10-30 三次同型）使當班把整段歷史判成上市並 adopt 興櫃期成交值——守門只在之後不一致浮現時才處理，
  當班的污染沒有在源頭擋下（可在 `update_pool`／entrants adopt 前偵測同日跨市場平手）；②同日兩列 twse、產業別不同（母類＋細類）目前靠 `_pick` 第②層取細類，未查是否有落到第③層的新例。
- 已發布資料：2026-10-27（7710）與 2026-10-30（7867）兩日，該檔以「整段上市」身分進 twse 母體，對當日 twse 廣度／產業特徵與其他個股分數的影響未量化、未重算；7710 `swing` 第四爻遲滯在 10-28～11-25 的列是 10-27 的殘留。
- 潛伏污染：7867 的 `cross.adv` 仍含興櫃期成交值（60 格、均值未過門檻），日後浮現時會由 §7.8.11 自動重播；是否主動掃一次「狀態鏈 deque ≠ 新池重建」並先行清理，未決。
- 轉換生效日口徑：`_transition_seq` 以「前一組列日期+1 曆日」為生效日，轉上市當天快照同日平手時會比實際上市日晚一天（7710：10-28 vs 推測 10-27，未對官方公告查證）。
- §7.8.10 C 段（`status.json` 顯示守門觸發）仍未實作；§7.8.11 的重播／重設同樣只進 summary 與 `::warning::`。

以下來源＝§7.8.11 的獨立驗收（對 `2e05e287`）與合併後回查，登錄日 2026-12-16：
- 測試缺口：重播時 `fundamentals=None`、`entrants=None`、多檔不同起算日（`first = min(starts)` 改 `max`）三個突變全套測試抓不到；真實資料下前兩者對 7710 結果不變，但參數沒有守門。
- 守門放寬的量：11-26 實池嫌疑檔 129 檔（靜態池 2,153），其中可重播 41 檔；另 88 檔（`replay_start_not_warm` 84、`listed_at_oldest_bundle` 4）一旦不一致只能重設（清二爻歷史與遲滯）。
- 7867 已發布遲滯殘留（自 11-02 起與同池參考不同），不會被自動重播修掉；要修得做種子重算。
- `replay_days` 在多檔同時重播時是「自最早起算日的總日數」，不是各檔自己的日數。
- 驗收旁證：獨立重算鏈與 11-25 實際狀態鏈相比，2941、6236 的二爻歷史不同，原因未查。

以下來源＝每日班中止狀態（`docs/P4-PREVIEW.md` §35），登錄日 2026-12-16：
- 入口站卡片與 Worker `/status` 不顯示中止：Worker `ichingStatusFields` 對 `status:"halted"` 回空 `note`（判級仍只看資料日），入口站卡片因此只看得到資料日落後；要顯示得改 taiwan-flow-live-v2 與入口站（跨 repo，另案）。
- 中止狀態每個實跑的中止班一個 commit（`daily: halted …`，只含 `data/web/status.json`）：§36 之後不可重試錯誤降為每個班次日 1 個，可重試錯誤仍每班 1 個；長期停擺時 main 仍會累積，未另做節流。
- `[daily 中止]` 以外仍會印例外內容的地方未清查：`daily_run.write_summary` 寫不出摘要時印 `OSError` 內容（本機路徑）、`build_status.py` 寫不出時同、`daily_pipeline`／`daily_fetch` 內的 `::warning::`，以及其他 `scripts/*.py` 的中止訊息（例 `[replay 中止]`）。
- 自訂例外凡是 `raise … from e` 的（`daily_core.py` 的「讀取失敗」、`bundle_io.py`、`run_common.py`、`daily_fetch.py` 的「月表解析失敗」），中止訊息現在只印類別與上游類別、不印是哪個檔；診斷要看 traceback 以外的線索。若要保留檔名，得把這幾處的訊息改成不夾帶 `{e}`（動到 `src/iching/`，本次不做）。

以下來源＝§35 的獨立驗收（對 `098e102`）與合併後線上核對，登錄日 2026-12-16：
- 每個中止班會讓 `backup.yml` 重傳一次當日快照（約 10.8 MB）：`build_snapshot.py` 收 `data/**`（含 `data/web/status.json`），`halt.runs` 每班加一使 `content_sha256` 改變；`backup.yml` 由 daily 完成觸發、紅燈也跑。資料檔不受影響，`snap-<T>` 最後留下的版本會帶 `status:"halted"`。是否讓快照排除 `status.json` 待定。
- 入口站卡片 tooltip 的「更新於」直接顯示 Worker `/status` 的 `updated_at`；中止期間它會變成最近一班中止的時刻。入口站與 Worker 不顯示「每日班未完成」字樣（要改 taiwan-flow-live-v2 與 shihpc.github.io）。
- `build_status.py` 的 `ERR_CLASS_RE` 用 `$`，結尾換行會通過（應改 `fullmatch`）；後端 `halt.runs` 無上限而前端上限 99,999。
- 中止步驟 push：遠端新增了與本地未追蹤檔同路徑的檔案、或遠端動到同一個 `status.json` 時，三次重試都失敗（安全失敗：warning、rc 0、頁面維持舊狀態）。
- `abort_message` 對不帶上游例外的自訂例外仍印全文，其中十多處 raise 點夾 `{path}`（workflow 下為相對路徑）；多行訊息含 `::error::` 時會被 Actions 當成 annotation（既有行為）。
- 前端守門測試 `tests/test_page_playwright.py` 在 CI 整個模組 skip（`requirements-dev.txt` 沒有 playwright、workflow 沒有安裝步驟；既有狀況）。
- 未被測試守住的兩處：`build_status.py --aborted` 失敗時還原 `status.json`、前端 `runs` 上限。
- `tests/test_build_trial.py::test_trial_market_inputs_no_change_is_identity` 在本容器新舊版皆失敗（numpy 陣列真值的 `ValueError`），根因未查；CI 上是否通過未確認。
- `[daily 中止]` 只印類別後，網路類失敗看不出是哪個來源（2026-12-16 22:30 班只有 `ConnectionError`；12-11 那次還看得出是櫃買逾時）。可改為印來源代號（不印網址與例外內容）。
- 一週內兩次在 22:30 班遇到網路類失敗（12-11 櫃買讀取逾時、12-16 `ConnectionError`），都由下一班自行恢復；樣本只有兩次，先觀察，常發生再考慮在抓取層加重試。

以下來源＝重試閘門（`docs/P4-PREVIEW.md` §36），登錄日 2026-12-16：
- 實證未達：閘門要等下一次真的出現 `DailyCoreError` 才會在 Actions 上走到（首班紅＋帶 `halt.gate`、其餘班綠且無 commit）；屆時回查並補記 §36。
- 沒有「連續第 N 個班次日同一錯誤」的升級通知；一天一封信是唯一提醒。名單外的不可重試錯誤（若有）仍每班告警，名單待實際案例再擴。
- 說明行「今日已暫停重試」不比時鐘，換班次日後到下一班實跑前仍照舊顯示；入口站與 Worker `/status` 同樣看不到「已暫停重試」。
- 略過的班 job 為 success，`backup.yml` 仍會被觸發（內容未變時依其既有邏輯跳過上傳；未在 Actions 上實看）。
- `tests/test_daily_gate.py` 的端到端模擬以 stub 取代 `daily_run.py` 與各 build 腳本、不執行 `uses:` 步驟；表達式求值器是自寫的子集（`==`／`!=`／`&&`／`||`／`!`／四個狀態函式），與 GitHub 實際行為的差異只能靠線上實跑發現。
- 手動帶 `date` 的補跑失敗後不給略過資格，當日下一個排程班會再實跑一次（設計取捨，§36.3）。
- 重試閘門的排程時段（台北 22:30～隔日 10:00）寫死在 `daily_gate.py`；taiwan-flow-live-v2 Worker 調整 iching 班次時點時要一併改（跨 repo，無自動守門）。
- `force` 或解除後的實跑成功但 Commit & push 失敗時，main 仍是 halted＋`gate`，同日其餘班略過（§36.9）；是否在 push 失敗時另寫狀態，未做。
- 「排名池不一致」也取決於當班抓到的 `TaiwanStockInfo`（`update_pool` 在工作區改寫 `data/pool.json`）；上游同晚更正時成功會被延後到下一個班次日首班。是否把這個拋出點移出不可重試（需在 `src/` 細分例外類別），未決。
