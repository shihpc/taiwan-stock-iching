# P2 每日班（Actions 每日計分）架構方案

2026-09-14 動手前寫（CANON 第 3 條）。狀態：**§5 五題已裁定（Q1 實測、Q2–Q5 全甲，2026-09-14，P2-KICKOFF §5 #39），D-1 已交付（`src/iching/collect.py`，見 §6 第 2 點）、D-2 待做**。設計依據：`spec/P1-B3-replay.md` §B3.1／§B3.2、
`docs/P2-KICKOFF.md` §5 #11／§7、第 13 項實跑結果（§5 #38）。實作細節以程式 docstring 為準，衝突時以本檔 §1–§3 為準。

## 0. 一句話

每日班＝**用 git 內最近 320 日的「原料包」重建視窗 ＋ 當日約 22 次 API 抓當日原料 → 同一個 `step(T)` → 當日分數與狀態進 git**。
Hetzner 回補層與每日班層吃的是同一種原料包、同一支 `step()`，parity 由構造保證（§B3.2 不變式）。

## 1. 已查證的約束

| # | 約束 | 出處 |
|---|---|---|
| 1 | 每日班在 Actions 只能靠「git 內狀態＋當日 API」算出當日分數；狀態要多小在設計時實算後定 | `spec/P1-B3-replay.md:69-72` |
| 2 | 每日 API 預算「分鐘級」（§B3.5 估 16–18 次；SponsorYear 6,000 次/小時） | `:149-158` |
| 3 | workflow 只開 `workflow_dispatch`、**無 cron**；`concurrency.group: iching-commit`＋`cancel-in-progress: false`；失敗走 `notify-failure`（pipeline `iching-daily`） | `P2-KICKOFF.md` §5 #3／#11、§3 #8；`.github/workflows/checks.yml:26-28` |
| 4 | 觸發端＝`taiwan-flow-live-v2` Worker 加一個 dispatch 角色（比照 `news`），**這是對既有 repo 的唯一解除**；要等本 repo workflow 存在、PR #5 合併後 | `P2-KICKOFF.md` §4、§7 |
| 5 | 完成定義 #5：連續 10 個交易日每班有 `runs/collect/<date>-<band>.json` | §3 #5 |
| 6 | `WindowCache` 的重建語意＝「每檔最近 320 個**有成交**列」；`DailyScanner` 內部只留 61 日；`AdvTracker`（60 日）已在 `CrossDayState` 內 | `replay_state.py`、`scan.py:380`、第 13 項 |
| 7 | 兩層必須同一 `data_version`，否則 7 鍵不同、parity 無從比 | `spec/dimensions.json` |
| 8 | 時區一律台北；禁 `date.today()`／裸 `datetime.now()`；美股窗用美股曆 | `P1-B3-replay.md:55`、§B3.1 #10 |

## 2. 三條路

| 路 | 做法 | 每日 git 增量 | 缺點 |
|---|---|---|---|
| A 視窗進 git | 把 `WindowCache`（numpy 55 MB）序列化 commit | 55 MB/日 | 一年 13 GB，不可行 |
| B 每日從 API 重建 | 320 日 × 8 個資料集逐日抓 | 0 | 2,500 次請求/日，違反約束 2 |
| **C 原料包進 git（提案）** | 每日只 commit **當日**原料包 `runs/collect/<T>-daily.json.gz`；視窗由最近 320 個原料包重建；初始 320 日由 Hetzner 一次性匯出 | **實測 99.3 KB/日**（§5 Q1） | git 一年約 25 MB；重建 320 日約 20–30 秒（推估） |

C 就是 §B3.2 說的「最小集合」：原料包＝`replay_state.DayBundle` 的 JSON（價量原始值、籌碼、官方金額、期貨、VIX、美股、匯率），
**不含**廣度／產業／P_cs（那三項由每日班自己用 `DailyScanner` 從原料包算，與第 12 項同一支程式）。

## 3. 每日班一次執行（`scripts/daily_run.py`，Actions 內跑）

```
1. 讀 data/calendar_*.json、data/pool.json、data/factors.json、CrossDayState(T−1)＝data/state/cross.json
2. 決定 T（台北時區；T 必須是 calendar_tpe 的下一個交易日且 > cross.last_date；否則 no-op 退出）
3. 抓當日原料（約 22 次；表見 §4）→ 組 DayBundle(T) → 完整性檢查（§5 Q3）→ 寫 runs/collect/<T>-daily.json.gz
4. 重建：讀最近 320 個原料包（含 T）→ WindowCache.ingest ×320；讀最近 61 個 → DailyScanner.push_day ×61 → features(T)
5. step(T) → data/scores/<T>.json（scores.db 同形的列）＋ CrossDayState(T) → data/state/cross.json
6. commit（concurrency 同組）；失敗 → notify-failure
```

- 第 4 步的重建每天從零做，**不存任何中間狀態**（除 `CrossDayState`），這是決定性與 parity 的保證；成本以 Hetzner 實測
  ingest 約 50 ms/日推估 320 日 ≈ 16 s，`step` ≈ 30 s，整班 2 分鐘級（Actions 免費額度無壓力）。
- `DailyScanner` 需 61 日 `StockDay`（`close_adj`／`amount`／industry）——由原料包＋`pool.json`＋`factors.json` 導出，
  `ad_line` 在 `WindowCache` 內從 0 起算（第 13 項已驗），61 日的 scanner 從零起算的 `advance/decline` 計數與全量跑相同。
- **parity 儀式**（每週或每次改參數）：Hetzner `backfill_hetzner.py run --from` 補新日 → `replay_scores.py --resume` →
  `scripts/export_bundles.py` 匯出同一段原料包與 `diff_scores.py` 比對 git 內的每日分數；原料包也逐位比對。
  **（2026-09-28 加註）**：上述兩行的儀式描述**已由 §7.6.3「一句話貼」`scripts/hetzner_round.sh` 取代**（`run --from` 補新日的前提在真環境不成立，見 §7.6.3 第一輪實跑①②）；D-3 已於 2026-09-28 結案，**例行化規格見 §7.6.7 末段**（每週或改參數時、使用者貼一句、不建 cron）。

## 4. 當日 API 清單（推估 22 次；FinMind 21 ＋ 官方 4，其中月表每月只變一次）【2026-09-15 起除權息改 8 次 → FinMind 28、合計 29，實測 run 記的 21／23 次呼叫為改前數字；2026-09-18 裁定 #51 再加減資／分割／面額變更三源各 1 次 → FinMind 31、合計 32】

| 來源 | 次數 | 對應 DayBundle |
|---|---|---|
| TaiwanStockInfo | 1 | pool（變動才更新 `data/pool.json`，§5 Q4） |
| TaiwanStockPrice TAIEX／TPEx（單日） | 2 | `index` |
| TaiwanStockPrice 全市場單日切片 | 1 | `stocks` 價量 |
| 法人／融資／借券／集保 單日切片 | 4 | `stocks` 籌碼與發行股數 |
| TaiwanStockDividendResult（`[T−7, T]` **逐日單日切片**，2026-09-15 起；原 1 次區間查詢只回 start_date 當天，見 §7.6.3「第一輪對帳根因」） | 8 | `factors.json` 追加 |
| TaiwanStockCapitalReductionReferencePrice／TaiwanStockSplitPrice／TaiwanStockParValueChange（`[T−7, T]` **各 1 次區間查詢**，裁定 #51，2026-09-18；探測 P2 證明三源區間與逐日一致、無 DividendResult 怪癖） | 3 | `factors.json` 追加（四源走 `factor_sources.merge_factor_rows`） |
| TotalMargin／FuturesInst／FuturesDaily／VIX／^GSPC／^SOX／USD | 7 | 對應欄 |
| MonthRevenue（最新月）／FinancialStatements（最新季） | 2 | `data/fundamentals/` 增量（§5 Q5） |
| BFI82U／TPEx summary（當日）；FMTQIK／tradingIndex（當月） | 4 | `official` |

## 5. 裁定（2026-09-14 使用者裁定 Q2–Q5 全甲；Q1 為實測）

| Q | 題目 | 甲 | 乙 | 我的建議 |
|---|---|---|---|---|
| 1 | **原料包大小與存法** | 先由 Hetzner 匯出一日實測（`scripts/export_bundles.py`，本批交付），>500 KB/日再談 `actions/cache` | 不實測、直接採 C | **甲，已實測（2026-09-14 Hetzner）：2026-08-31 一日 1,970 檔＋320 列美股＝99.3 KB**（首日含美股回補，常態日會略小）→ 種子 320 日約 31 MB、每年約 25 MB，路 C 成立 |
| 2 | **每日班的 `data_version`** | 沿用回補批號 `fm-20260911-01`（同一原料血統；重新回補才換號） | 每日各給新號 `fm-<T>-daily` | **甲**：乙會讓每日班與 Hetzner 的 7 鍵永不相同，parity 無從比；血統語意寫進 `docs/data-contract` |
| 3 | **觸發時點與完整性** | Worker 台北 22:30 單一班；資料未齊（任一核心資料集當日為空）→ 寫 `runs/collect/<T>-waiting.json`、rc=0 不計分，Worker 23:30 再叫一次 | 沿用哨兵法：Worker 逐一探測落地才 dispatch | **甲**：集保 21:00 後才更新，22:30 一班＋一次補叫最簡單；哨兵法要改更多 Worker 程式 |
| 4 | **股票池與還原係數的來源** | 每日班每天抓 TaiwanStockInfo／DividendResult，**變動才**改寫 `data/pool.json`／`data/factors.json`；Hetzner parity 時以 git 內這兩檔為準 | 每日班用當天 API 結果、不落檔 | **甲**：池與係數是兩層共同輸入，不落檔就無法重現 |
| 5 | **基本面** | git 保留 `data/fundamentals/`（月營收 15 個月、季報 6 期，池內全體，推估 <3 MB），每日 2 次 API 增量更新 | 每天抓全歷史 | **甲**。**保留期數字於 D-2a 更正為 24 個月／8 期**（單檔 `data/fundamentals.json`）：引擎最長回看 18 個月（`revenue_accel`＝3+3+12），15 不夠；見 §7.3 |

**不列為裁定、但要記錄**：①`runs/collect/<date>-<band>.json` 的 `band` 取 `daily`（本專案只有一班）；②`DATA_END`／日曆延伸：每日班自己
把 T 追加進 `data/calendar_*.json`（`write_calendars` 的 `full_end` 是回補用的常數，不動）；③`backfill_hetzner.py` 寫日曆時內容不變也改
`generated_at`（每次跑都製造假 diff，2026-09-14 實測），一併修成內容相同不寫檔。

## 6. 交付切分

1. **本批（動手前）**：本檔＋`scripts/export_bundles.py`（Hetzner：`ReplaySource.read_day` → `runs/collect/<T>-daily.json.gz`，
   序列化決定性、可讀回成 `DayBundle` 逐位相同；順便量大小）。
2. **D-1 已交付（2026-09-14）**：`src/iching/collect.py`（純函式：dict 列 → `DayBundle` 各欄）——**不是「與 `replay_io` 同語意的第二份實作」，
   而是 `replay_io.ReplaySource` 改成只跑 SQL、把 dict 列交給同一組 `collect.*`**（`_qd()` 選欄→dict），列→欄的語意全站只在 `collect` 定義一次，
   兩層 parity 由構造保證。`tests/test_collect.py`：單元（缺欄／None／重複列）＋列序無關（打亂 5 次逐位同）＋**全欄 `SELECT *` 餵 `collect`
   與 `ReplaySource.read_day` 序列化逐位相同（80 日）**。兩處**刻意的語意變更**（相對 13a 的 `replay_io`）：①法人同 (stock_id, name) 重送多列
   改「後者覆蓋」（原為相加；對齊 `score_io.load_stock_inst_net`，Store 以 row_hash 去重故實務上只在「同鍵不同內容」時有差）；
   ②輸出 dict 固定序（市場依 `MARKETS`、個股代號升冪、期貨合約升冪），原為 SQL 列序；
   ③（驗收補列）`index`／`stocks` 的數值欄一律經 `_opt()` 轉 `float`，原版直接放 SQLite 原值——raw 表動態欄無型別 affinity，FinMind 的
   `Trading_Volume`／`Trading_money` 原生是 int，故 Hetzner 真實資料**必然**觸發：分數不受影響（`WindowCache.ingest` 全走 `_f()`），但
   `bundle_io.dumps` 位元組會變（`1000` → `1000.0`），**D-1 前用 `export_bundles.py` 匯出的原料包不可再與新版逐位比對**（種子匯出一律用 D-1 後的程式）；
   ④（驗收補列）VIX 同 `time` 多筆改「取最後列」（原 `ORDER BY time DESC LIMIT 1` 的 tie 順序由 SQLite 決定、未定義），Store 以 row_hash 去重，
   只在「同 time 不同值」時有差。**四者對第 13 項 Hetzner 產出的影響須以 `--limit-days 20` 重跑＋`diff_scores.py` 對 `cache/scores.db`
   實證為零**——**已於 2026-09-14 Hetzner 實跑通過**（HEAD `f4796b2`，`replay_scores.py --out cache/scores-check.db --limit-days 20 --rebuild`
   → 20 日 105,888 列、6,052 ms/計分日、RSS 400 MiB；`diff_scores.py cache/scores.db cache/scores-check.db` → 共同列 105,888、不同 0、「逐位相同」。
   第一次嘗試因 `cd` 路徑錯導致 `git pull` 未執行、用舊程式自比，結果作廢；第二次確認 HEAD 後重跑才採計）。
   `src/iching/bundle_io.py`（讀寫原料包）已於前批交付。
3. D-2：`scripts/daily_run.py`（§3 流程）＋ `.github/workflows/daily.yml`＋ Hetzner 種子匯出（320 日）。
4. D-3：parity 儀式腳本與測試（合成 DB：Hetzner 路徑 vs 原料包路徑同一 T 逐位相同）。
5. Worker dispatch 角色（另 PR，需你核准）→ 連續 10 個交易日觀察（完成定義 #5）。

## 7. D-2 驗收條件與切分（2026-09-14 動手前寫，CANON 第 3 條）

### 7.0 盤點後對 §3 的兩處更正

1. **`DailyScanner` 不是「只餵 61 日」，而是餵每日班手上全部原料包（≥320 日）**。`scan.py:380` 的 deque maxlen＝
   `max(MA∪HL∪{ret+1})`＝61 是「每檔 61 個**有效收盤**」，不是 61 個交易日——停牌／零成交日不推 deque，只餵 61 日會讓有缺口的檔
   deque 比全量跑短、`ma_eligible`／`hl_eligible` 計數就不同。餵全部持有的原料包後，只剩「近 320 日內有效收盤 <61 的檔」這一類
   殘餘邊界（與 `WindowCache` ring 的同型邊界一樣），由 D-3 parity 儀式抓、不在 D-2 內解。
2. **每日班要對每個 ingest 的日子都算 features**（不只 T）：原料包刻意不帶廣度／產業／P_cs，`WindowCache` 市場 ring 的廣度欄
   靠 `DayBundle.breadth` 逐日填，只填 T 會讓視窗內其餘 319 日全 NaN。做法＝逐日 `DailyScanner.push_day` → 寫進 **`FeatureStore(":memory:")`**
   → 用同一支 `day_breadth／day_industry／day_p_cs` 讀回塞進該日 bundle 再 ingest——與 `scan_features.py`＋`replay_io.read_day` 走**同一條程式路徑**
   （含 sqlite 的型別／排序），不另寫一份 ScanDay→dict 轉換。`in_rank_pool` 只影響當日 `P_cs`（`scan.py:16`），早期日子用從第一個原料包
   起算的新 `AdvTracker`（前 60 日池為空、離 T 逾 250 日，不影響 T 的任何視窗）；**T 當日的池必須等於 `CrossDayState.adv.eligible()`**，
   兩者不等即中止（這是每日班內建的一致性斷言）。

### 7.1 檔案格式（全部 JSON、`sort_keys`、決定性；schema 欄位版本 1）

| 檔 | 內容 | 讀取端走的既有程式 |
|---|---|---|
| `data/pool.json` | `raw_stock_info` 的 5 欄列（`stock_id/type/industry_category/stock_name/date`）原樣 | `universe.pool_from_info(rows)`（＝`feed.load_pool` 的同一步） |
| `data/factors.json` | 每檔除權息事件 `[[ex_date, before_price, after_price], …]` | `adjust.cumulative_factors(Event…)`（＝`feed.load_factors` 的同一步，含同樣的去重／壞值規則） |
| `data/fundamentals.json` | `monthly{sid:[[y,m,v]]}`／`quarters{sid:[[period,type,value]]}`（只 `NEEDED_TYPES`）／`price_at_period_end{sid:{period:close}}`；保留期＝月營收 **24 個月**、季報 **8 期**（以每檔自己的最新月／期為基準；取代裁定 #39 Q5 的 15 個月／6 期，理由見 §7.3） | `fundamentals.build_stock`（＝`replay_io.load_fundamentals` 的同一步）；日曆＝`data/calendar_tpe.json`＋`extend_calendar` |
| `data/state/cross.json` | `CrossDayState.to_json()`（含 `meta.window`／`meta.params_sha`） | `replay_scores.py` 同一支 `load_state`／`check_snapshot_meta` |
| `data/scores/<T>.json` | `{schema, tpe_date, data_version, text_version, params_sha, rows:[{model_version, …flatten_row}], diag}`；rows 依 `(market, stock_id, horizon, model_version)` 排序 | 與 `scores.db` 的列同欄，`diff` 走 `ScoreStore.rows_for_day` 同一組鍵 |
| `runs/collect/<T>-daily.json.gz` | 原料包（已定，§6 第 1 點） | `bundle_io` |

### 7.2 切分與驗收

- **D-2a（離線核心，零網路）——已交付 2026-09-14，見 7.3**：`src/iching/run_common.py`（`TEXT_VERSION`／`build_params_payload`／`load_state`／`save_state`／
  `check_snapshot_meta` 從 `replay_scores.py` 搬出、該腳本改 import，行為不變）；`src/iching/daily_core.py`（讀上表各檔 → 依 §7.0 逐日重建
  → `step(T)` → 寫 `data/scores/<T>.json`＋`data/state/cross.json`）；`scripts/export_seed.py`（Hetzner：從 cache 匯出 pool／factors／
  fundamentals／state＋最近 K 份原料包，並檢查 `trading_dates()` 與 `data/calendar_tpe.json` 一致，不一致拒匯）。
  **驗收**：①合成 DB 上 `replay_scores.py` 全量（含 `--to k` 存快照、`--resume` 到底）得參考 `scores.db`；在第 k 日 `export_seed`，
  之後每一日只用 repo 內檔案跑 `daily_core`（狀態鏈由前一日每日班產出接續、不再碰 Hetzner 狀態），每日 rows 與 `ScoreStore.rows_for_day`
  **逐位相同**、`diag` 除 `elapsed_ms` 外相同；②pool／factors／fundamentals 三檔讀回與 `feed.load_pool`／`load_factors`／
  `load_fundamentals` 的產物相等；③T 當日池斷言（§7.0 第 2 點）在測試中至少觸發一次成功路徑與一次失敗路徑；④全套測試綠、改動檔 ruff 乾淨；
  ⑤fresh-context 驗收綁 commit。
- **D-2b（網路層）——已交付 2026-09-14，見 7.4.3；覆驗（綁 `c523531`）必修無、CI #74 綠**：`src/iching/daily_fetch.py`（`fm.FinMind.get`＋`twse.OfficialClient` 抓當日 §4 清單 → dict 列 → `collect.*` → 原料包；
  pool／factors／fundamentals 增量）、`scripts/daily_run.py`（決定 T、未齊→`<T>-waiting.json`、齊→D-2a 核心、日曆追加）、
  `.github/workflows/daily.yml`。測試以 mock `get` 餵 fixture。
- **D-2c（上線）**：使用者在 Hetzner 跑 `export_seed`、commit 種子；手動 `workflow_dispatch` 一次；`backfill_hetzner.py` 日曆 `generated_at` 假 diff 修正。

### 7.3 D-2a 交付紀錄（2026-09-14）

- `src/iching/run_common.py`：`TEXT_VERSION`／`build_params_payload`／`load_state`／`save_state`／`check_snapshot_meta`／`ReplayDriverError`
  自 `scripts/replay_scores.py` 搬出，該腳本改 import（行為不變，`tests/test_replay_scores.py` 10 例照過）。
- `src/iching/daily_core.py`：§7.1 五種檔的讀寫（`pool_payload`／`factors_from_rows`（逐字對齊 `feed.load_factors` 去重／壞值規則）／
  `prune_fundamentals`＋`bridge_from_payload`）、`rebuild_from_bundles`（§7.0：逐日 `DailyScanner` → `FeatureStore(":memory:")` →
  `day_*` 讀回塞 bundle → `ingest`；T 當日排名池 ≠ `CrossDayState.adv.eligible()` 即 `DailyCoreError`）、`run_offline(root, T)`
  （待計分日逐日：重建 ≤ 該日全部原料包 → `step` → `data/scores/<日>.json` → 覆寫 `data/state/cross.json`）。
- `scripts/export_seed.py`（Hetzner）：pool／factors／fundamentals（三段 SQL 與 `replay_io.load_fundamentals` 同）／狀態（補 `meta.data_version`）／
  原料包（起點＝`rebuild_start(last_date)` 與 last_date 往前 `window+ADV_WINDOW+1` 日取早者）；日曆 ≤ last_date 與 `trading_dates()`
  不一致拒匯；寫完讀回 pool／factors 與 `load_pool`／`load_factors` 不同即 rc=2。
- `tests/test_daily_core.py` 5 例（修正批加第 5 例，見驗收補列）：①種子三檔讀回＝feed loaders、基本面橋 `inputs_for` 全檔相等、種子原料包位元組＝`read_day`；
  ②**19 日每日班鏈**（第 60 日種子、之後每日只用 repo 檔＋當日原料包，狀態鏈自接）rows 經 `diff_scores.diff_day` 與參考
  `scores.db` **0 差異**、`day_diag` 八欄相等、終點狀態快照（meta 除外）逐位相同、再叫一次為 no-op；③排名池斷言失敗路徑
  （只留 20 份原料包→拒算、不落檔）＋「不是待計分日」＋ window 不符；④保留期不改引擎算式（`revenue_yoy_3m` 三組偏移、
  `revenue_is_12m_high`）。**合成 DB 只有 80 日，種子起點退到第一天**——「種子起點晚於全量起點」的 ring／US 序列 parity **只有間接推論**
  （`tests/test_bundle_io.py` 兩邊都從第一天 ingest；13a-3 的 `--resume` 走 `read_day` 不走原料包），真實資料上由 D-3 parity 儀式直接證明。
- **兩個留給 D-2b／2c 的約束**（本批發現、未實作）：①**原料包不可任意修剪**——`ReplaySource` 首次 `read_day` 的美股／匯率
  帶「≤該日最後 window 個日期」整段，之後只帶增量；種子的第一份原料包因此承載整段序列，刪掉它會讓 `WindowCache` 的美股／匯率
  ring 變短。修剪規則要嘛保留第一份、要嘛在新的最舊一份補回整段（D-2c 定）。②月營收保留 24 個月／季報 8 期是以「每檔自己的
  最新月／期」為基準，每日班增量更新後要再跑一次 `prune_fundamentals`，且 `price_at_period_end` 對新期別要由原料包算（同「全市場
  ≤P 最近交易日、該檔 close>0」規則，D-2b 實作）。

**驗收補列（2026-09-14，fresh-context 驗收綁 `84e6e88`，修正批見 §7.3 末）**：
- **保留期改裁定值**：裁定 #39 Q5 寫「月營收 15 個月、季報 6 期」，程式取 **24／8**。計算：月營收最長回看＝`revenue_accel`（window 3）
  的前一組 `revenue_yoy_3m(…, 3, 3)` 需 latest−3..−5 與去年同期 latest−15..−17 → 18 個月；`revenue_yoy` 3→15、`revenue_high_12m`→12；
  季報 `fundamentals_dict` 用 P／P−1／P−4 → 5 期。檔案基準是每檔**最新月／期**，as-of T 的 latest 常落後 1～2 個月／期，故 24 ≥ 18+2、8 ≥ 5+2。
  15／6 會讓 `revenue_accel` 無聲缺值——**這是裁定值的變更**，不是筆誤。
- **`P_cs` 對分數 diff 不可觀測**（**⚠ 前提已於 2026-09-21 §18 失效**：`overheated` 已落地進 `SCALAR_COLS`，`P_cs` 變動現在看得到了。以下為當時綁 `84e6e88` 的歷史紀錄，不改寫）：`P_cs` 唯一消費者 `score/stock.py` 的 `overheated` 只寫進 `lr.meta`，不在 `scores_io.SCALAR_COLS`；
  驗收實測把排名池換成空集合、或把指數收盤全清掉，19 日鏈 diff 仍 0。因此補 `test_daily_features_equal_reference_features_db`：
  每日班逐日 features 與參考 `features.db` 用同一組 `day_*` 讀出逐位相同，並自證排名池清空後 P_cs 消失。
- **排名池斷言的兩個 tracker 餵料不對稱（已修）**：features 的 `P_cs` 池吃 `feed.day_records` 的成交值（有成交即收），`CrossDayState.adv`
  吃 `WindowCache.today_amounts`（所屬市場有指數列且 amount 非 None）——參考路徑本來就是兩個獨立 tracker。原版拿前者與快照比，
  某市場缺指數列（#38：真實 1,618 日為 0 日）或 amount 為 None 的日子會誤報「排名池不一致」而拒算。現改為兩個 tracker 各餵各的，
  斷言只比 `adv_score`（`daily_core.rebuild_from_bundles` docstring）。
- **中途失敗與 git 原子性**：`run_offline` 逐日「寫 scores → 覆寫 state」，某日 `step` 拋錯時前幾日已落地且互相一致；scores 寫成、state
  沒寫成 → 下次重算該日覆寫（決定性）→ 自癒。**D-2b 必須把 `data/scores/<T>.json`＋`data/state/cross.json`＋原料包放同一個 commit**。
- 其他：`_clean` 把 ±inf 寫 null 而 SQLite 存 inf（現行算式有界、無實際路徑產 inf，記一筆）；`export_fundamentals` 補表／欄守門、
  `sqlite3.Error` 納入 rc=2；`bridge_from_payload` 對 null 值＝SQL 端 `v is not None`；`write_json` 加 fsync。

## 7.4 D-2b 設計與驗收條件（2026-09-14 動手前寫）

### 7.4.0 盤點後確認的三件事

1. **美股／匯率 T 日列不進 T 日計分**：引擎上爻取「截至台北 T 08:00 已收盤的最近美股日」（`score/market.py` `us_asof` →
   `calendar.us_session_closed_by`，cutoff＝T−1 曆日），匯率走 `fx_asof_rule="us_asof"` 同一個日期。所以每日班 22:30 抓不到美股 T
   日收盤**不影響 T 的分數**；那些列會落在 T+1 的原料包。**代價：兩層的原料包不再逐檔位元組相同**（回補層 `_dated` 把 ≤T 的美股／
   匯率列放在 T 包），D-3 的原料包比對要改比「美股／匯率序列的聯集」，其餘欄位仍逐檔逐位比。
2. **除權息係數是前向累積**（`adjust.factor_at`＝最後一個 `ex_date ≤ date` 的累積值），T 日才加入的事件不改 T 之前列的係數，
   每日班在 T 追加事件與回補層事先知道該事件，ring 逐位相同。
3. **pool 每日刷新（裁定 Q4）的已知限制**：原料包只含抓取當時池內檔（D-1 語意）。新上市／新入池的檔在每日班只有入池後的列，
   回補層（全市場切片）有更早的列；該檔頭 320 日兩層可能不同。**D-3 parity 儀式對「入池未滿 320 日」的檔另列、不算差異**；
   若實際發生頻繁再改原料包語意（改存池候選全集）。

### 7.4.1 元件

- `src/iching/daily_fetch.py`：`Fetcher(fm, oc)`——`fm` 有 `get(dataset, **params) -> list[dict]`（`fm.FinMind`），`oc` 有
  `get(url, params) -> (status, body, text)`（`twse.OfficialClient`）；**只做「呼叫 → dict 列 → `collect.*`」**，不碰檔案。
  - `trading_days_since(last_date, upto)`：`TaiwanStockPrice data_id=TAIEX start=last_date+1 end=upto` → 升冪日期（1 次）。
  - `fetch_day(T, pool, last_us, last_fx) -> DayFetch(bundle, missing, warnings, counts, extras)`：§4 清單；`missing`＝核心資料集為空者
    （index 兩市場、stocks、inst、margin、shareholding、short_sale、total_margin、futures_daily、futures_inst、vix、官方法人兩市場、
    月表當日金額兩市場），美股／匯率為增量、不列核心；`extras`＝`dividend` 列（`T−7d..T`，keep-first 冪等）、
    **`capred`／`split`／`parvalue` 列（裁定 #51，2026-09-18：`TaiwanStockCapitalReductionReferencePrice`／`TaiwanStockSplitPrice`／
    `TaiwanStockParValueChange` 各 1 次全市場區間查詢 `start=T−7, end=T`，探測 P2 證明區間與逐日一致；欄位對映走
    `factor_sources.normalize_rows`；回列 `date` 落在窗外記 `<source>:shape(...)`；不進核心；`update_factors` 四源一起走
    `factor_sources.merge_factor_rows` 再對 `data/factors.json` keep-first 追加）**、`month_revenue` 列（**本公布月＋上一公布月兩個整月窗**，各 1 次）、
    `financial_statements` 列（**最近兩個季末日各 start=end=期末日**，只 `NEEDED_TYPES`；2026-09-14 實測全市場查詢視窗須對齊期別，見 §7.4.4）；`stock_info()` 另為獨立呼叫（先於 `fetch_day`）。官方參數建構器 `OFFICIAL_PARAMS` 搬到 `iching/twse.py`，
    `backfill_hetzner.py` 改 import（同一份）。
- `scripts/daily_run.py`：`--root`／`--date`（預設台北今日）／`--window`／`--max-days 5`（超過只跑前 N 日、其餘留下次；**2026-09-14 首次 dispatch 前是拒跑 rc 2，run #1 因此失敗、issue #10**）（`data_version` 取自狀態快照 `meta`，不另給）。流程：
  讀狀態 → `trading_days_since(last_date, T)` → 逐日：**先** `stock_info` → 更新 `data/pool.json`（內容變才寫；讓新入池檔當日即進原料包）
  → `fetch_day` → 有 `missing` 就寫 `runs/collect/<d>-waiting.json`（`{date, missing, at}`）並停止（rc 0，之後的日子不處理；
  **此時 pool.json 若有變已改寫、不回滾**）→ 寫原料包、刪 waiting → 更新
  `data/factors.json`（新 (stock_id,date) 追加；既有列不動＝keep-first）、`data/fundamentals.json`（(sid,y,m)／(sid,period,type)
  後者覆蓋、缺期末收盤的 **(檔, 期別)** 由原料包算：全市場 ≤P 最近原料包日、該檔 close>0；再 `prune_fundamentals`）、
  `data/calendar_tpe.json` 追加 d、`data/calendar_us.json` 追加新美股日 → `daily_core.run_offline(root, d)`。任一步例外 rc 2。
  **同一次執行內全部檔案由 workflow 一個 commit 收**（§7.3 原子性）。
- `.github/workflows/daily.yml`：只 `workflow_dispatch`（input `date` 可選）、`concurrency.group: iching-commit`／`cancel-in-progress: false`、
  `permissions: contents: write, issues: write`、Python 3.12、`pip install -r requirements-dev.txt`、`FINMIND_TOKEN` 走 secret →
  `python scripts/daily_run.py` → `git add data runs/collect`＋commit＋`pull --rebase`＋push（重試 3 次）→ `notify-failure`（`iching-daily`）。

### 7.4.2 驗收

①**端到端 parity**：測試以合成 SQLite 當假 FinMind／假官方端點（`get(dataset, **params)` 從 `raw_*` 表依 `data_id`／日期區間取列、
官方 `get(url, params)` 依日期／月份回存好的 body），第 k 日種子後逐日跑 `daily_run.main(["--date", d])`：原料包位元組＝
`ReplaySource.read_day(d)`（合成 DB 美股列 ≤T 皆在，故可逐位比）、`data/scores/<d>.json` 經 `diff_scores.diff_day` 與參考 0 差異、
狀態鏈自接；②**waiting 路徑**：抽掉某日 VIX → 寫 `<d>-waiting.json`、rc 0、無原料包／分數／狀態變動；補回後再跑 → 正常且 waiting 檔被刪；
③**補跑**：狀態落後 2 個交易日時一次跑完兩日、順序正確；超過 `--max-days` rc 2；④**三檔增量**：pool 內容不變不改寫（mtime／位元組不變）、
新除權息事件追加後 `factors_from_rows` 與參考相等、月營收／季報增量合併後 `bridge.inputs_for` 與參考相等；⑤日曆兩檔正確追加；
⑥`daily.yml` 以 `yaml.safe_load` 檢查上述欄位；⑦全套綠、改動檔 ruff 乾淨；⑧fresh-context 驗收綁 commit。

### 7.4.3 D-2b 交付紀錄（2026-09-14）

- `src/iching/twse.py`：`OFFICIAL_PARAMS` 由 `scripts/backfill_hetzner.py` 搬入（該腳本改 `T.OFFICIAL_PARAMS`），兩層同一份。
- `src/iching/daily_fetch.py`：`Fetcher(fm, oc, required=CORE_REQUIRED)`——`trading_days_since`（TAIEX 1 次）、`stock_info`、
  `fetch_day(T, pool, last_us, last_fx)`（§4 清單；月表同一次執行內快取；核心資料集為空→`missing`；美股／匯率只帶 `(last, T]`；
  extras＝除權息當日、月營收 45 日窗、季報 120 日窗只 `NEEDED_TYPES`）。資料集名全取 `config.DATASETS`。
- `src/iching/daily_pipeline.py`：`run_pipeline`（補跑上限 `max_days`；未齊寫 `<d>-waiting.json` 停止）、`update_pool`（內容不變不寫）、
  `update_factors`（新 (sid,date) 追加＝keep-first）、`update_fundamentals`（後者覆蓋、新期別期末收盤由原料包算、`prune`）、
  `append_calendar`（tpe 追加 d、us 追加新美股日）、`last_dated(root, before=T)`（美股／匯率游標＝往回找 **T 之前**最近一份有列的原料包；
  2026-09-27 起以 T 為界，原本不看 T、從目錄最新一份往回掃，補跑早於既有包的日子會覆寫 us／fx，見 §7.8）。
- `scripts/daily_run.py`：CLI（`--root/--date/--window/--max-days/--env-file/--tpex-no-verify/--no-fundamentals`），rc 0／2。
- `.github/workflows/daily.yml`：只 `workflow_dispatch`（input `date`）、`iching-commit` 同組不取消、`contents: write`、
  `FINMIND_TOKEN` secret、產出一個 commit（`git add data runs/collect`＋`pull --rebase`＋push 重試 3 次）、`notify-failure iching-daily`。
- `tests/test_daily_run.py` 6 例（修正批後）：假 FinMind／假官方端點＝合成 SQLite（`raw_*` 依 data_id／日期區間取列、官方 body 依日期／月份）。
  ①第 60 日種子（並從種子拿掉 K+2 的除息列與 2330 的一筆月營收，模擬匯出時未知）後：先 `--date K+2` 一次補兩日、再逐日到終點，
  **原料包位元組＝`ReplaySource.read_day`、分數經 `diff_scores.diff_day` 0 差異、終點狀態逐位相同**；pool 不變位元組不變、
  除權息追加後＝`load_factors`、基本面合併後 `inputs_for` 全檔相等、兩份日曆正確、重跑同日 no-op 不改檔；②抽掉 VIX → waiting 檔、rc 0、
  無原料包／分數／狀態變動，補回後正常且 waiting 刪除；③3 個待補日 > `--max-days 1` → rc 2 不寫檔；pool 多一檔 → 改寫且入池；
  ④`daily.yml` 以 `yaml.safe_load` 驗欄位。
- **未做（D-2c）**：Hetzner 種子匯出＋commit、首次手動 dispatch、原料包修剪規則（§7.3 約束①）、`backfill_hetzner.py` 日曆假 diff。
- **未驗證（只能上線觀察；2026-09-14 驗收補列）**：①FinMind 各資料集 22:30 的落地時點（Q3 甲的 23:30 補叫是保險）；②【**已於 §7.4.4 2026-09-14 實測解答：支援，視窗須對齊期別**】季報
  `TaiwanStockFinancialStatements` **全市場無 `data_id` 區間查詢是否被支援**（`config.py` note 明寫未實測；回補層有 per_stock
  fallback、每日班沒有——400 會 rc 2 看得到，200 空陣列則只在 `counts.financial_statements=0` 看得到，**首跑要看這個數字**）與回應大小；
  ③除息列 `TaiwanStockDividendResult` 的落地時點（已改回看 7 日、keep-first 冪等）；④美股 T−1 列 22:30 是否已到（不列核心；
  `warnings` 出現 `us:lag` 要看——美國假日也會觸發，只警示不擋；若真未到，T 以 T−2 美股計分且狀態推進，對回補層永久分歧）；
  ⑤平日 `trading_days_since` 為空＝「假日」或「TAIEX 未落地」不可區分（log 標 `weekday_no_taiex`，靠 23:30 補叫／隔日 catch-up 自癒）；
  ⑥合成 DB 月營收 `date` 已改「公布月 1 日」（真語意），45 日窗在此語意下驗過；⑦上游截斷守門＝`price_min_rows`（`config.PRICE_DAILY_MIN_ROWS`
  =1500）與池覆蓋 ≥50%，門檻是否合適要看首跑 `counts.price`。
- **驗收修正（綁 `a3b7543` 的 fresh-context 驗收，4 項必修）**：①`requirements-dev.txt` 補 `pyyaml`（CI run #73 整套沒跑，issue #8）；
  ②`update_fundamentals` 的期末收盤改以 **(檔, 期別)** 計缺——原以期別計，同期別 A 先申報後 B 申報者永久缺 `price_at_period_end`
  （`eps_diff_over_price` 會與回補層分歧），補 `test_price_at_period_end_filled_per_stock_period`；③每日班加上游截斷守門（同回補層
  2026-09-10 事故），補 `test_truncation_guard_writes_waiting`；④文件三處「未齊時只有 waiting 檔」改正（pool.json 可能已改寫）。
  另採：除息回看 7 日、`us:lag` 警示、`counts`／`warnings` 進 log 與 summary、`daily.yml` commit 訊息依 staged 檔判定（waiting 標明、
  `pipefail` 下無命中不炸）、`inputs.date` 走 `env`。

### 7.4.4 首跑觀察（2026-09-14，main `d43c6a4`，種子 last_date 2026-08-31）

- **離線實測（本容器，拉下種子後）**：`rebuild_from_bundles` 讀 1,618 份原料包 **131 s（81 ms/份）、RSS 877 MiB**；T 日 `adv_score` 排名池
  895 檔＝`CrossDayState.adv` 895 檔（斷言會過）。單日估 ≈ 131 s ＋ `step` ≈ 30 s ＋ 抓取 ≈ 20 s ≈ **3 分鐘／日**，9 日補跑約 27 分鐘、
  貼近 40 分鐘上限——**原料包修剪（D-2c）不是可選項**：留 400 日可降到 ≈ 35 s/日。
- **run #1**（`max_days=1`，待補 9 日）：拒跑 rc 2（issue #10，已關）。教訓：`max_days` 應「只跑前 N 日」，已改（`13f3db4`）。
- **run #2**（`date=2026-09-01`）：FinMind 約 10 次呼叫成功後，TPEx `insti/summary` **TLS 驗證失敗**（runner CA 缺中繼憑證；issue #11）。
  修法＝`daily.yml` 帶 `--tpex-no-verify`（回補層同一處理）。**尚未看到**任何一天完整跑完的 `原始列數`／`警示`。
- **run #3（`date=2026-09-01`，帶 `--tpex-no-verify`）：首次跑通**——每日班 step 3 分 05 秒（`step` 11.9 s），21 次呼叫，原料包 93.3 KB
  （1,970 檔），分數 5,835 列（6 市場＋1,943 檔×3）、排名池 895、`n_in_pool` 891、個股任一爻未知 74 檔，commit `1eb2284`
  `daily: 2026-09-01`（7 檔：原料包／scores／state／pool／factors／兩份日曆）。`警示 無`（美股 09-01 列已到）。原始列數：
  `price 45,050（未濾池的全市場切片）、inst 123,279、margin 2,217、shareholding 2,371、short_sale 2,232、futures_daily 24、us 2、
  dividend 25（7 日窗）`。**兩個問題**：
  ① **`month_revenue 0`、`financial_statements 0`**——§7.4.3 預警②成真的可能性很高：全市場不帶 `data_id` 的區間查詢對這兩個資料集
  很可能回 200 空陣列。**尚未證實**（可能是查詢形狀、也可能是 token 等級），要在 Hetzner 用同一支 client 對照「不帶 data_id 區間」
  vs「帶 data_id」兩種查詢。在解決前**不補 09-10（8 月營收公布日）以後的日子**，否則每日班的月營收會落後回補層、parity 破。
  ② **`pool.json` 每日假改寫**：TaiwanStockInfo 的 `date` 欄＝抓取日，3,313 列只因 09-11→09-14 全改寫，池成員零變動。已改為
  「導出的池（成員／type／industry_category／stock_name）變才改寫」（`daily_pipeline.update_pool`，`POOL_VOLATILE_KEYS`）。
  另：`fundamentals` 的 `px_pairs 372`／`new_periods 28` 是種子裡 2020 年前期別本來就無價（原料自 2020-01 起）、每日白讀 28 份包，
  成本 <1 s，暫不處理。
- **原料包修剪（已實作，`daily_pipeline.prune_bundles`，每次成功執行末尾）**：留最近 `BUNDLE_KEEP=480` 個交易日；被刪包的美股／匯率
  序列併進新最舊那一份（最後 `window` 個日期）再改寫，`WindowCache` 兩條 ring 與未修剪逐位相同（`test_prune_bundles_keeps_window_rings_identical`）。
  代價：那一份與回補層 `read_day` 位元組不同（D-3 比對對它只比美股／匯率以外的欄）；停牌逾 160 個交易日的檔 ring 可能比回補層短
  （§7.0 第 1 點同型邊界，D-3 另列）。首次生效會刪約 1,150 份（種子 1,618＋補跑日 − 480；最舊留到 2024-09 上旬），重建由 131 s 降到約 40 s。**中斷自癒**：先改寫新最舊包、
  再逐一刪舊包；若刪到一半中斷，殘留舊包在新最舊包之前，下次重建會以「美股序列日期倒退」大聲失敗，重跑一次 `prune_bundles` 即自癒
  （Actions 上 step 失敗不 commit、工作副本丟棄，不會汙染 main）。
  **（2026-10-13 補記）修剪只保證那兩條 ring 相同、不保證其餘重建狀態逐位相同**（10-13：修剪後 480 份重建的 8077|mid 四爻與計分時 481 份差 1 ULP）；
  排在修剪之後重建的 `scripts/build_indicators.py` 因此自 git HEAD 補回本班修剪掉的包與改寫前的新最舊包（PR-75f，`docs/P4-PREVIEW.md` §13.8「PR-75f 補記」）。
- **run #4（`date=2026-09-09`，`max_days=6`）：補 09-02／03／04／07／08／09 六個交易日一次成功**——19 分 33 秒（≈3.25 分／日）、
  123 次呼叫（每日 19～21）、原料包各 93～96 KB、分數每日 5,820～5,883 列、排名池 891→874（逐日縮）、個股任一爻未知 75～77 檔、
  市場列未知 0；除權息 +42（09-08／09 各 20 餘，除息旺季）；`pool不變`（run #3 已把 `date` 寫成 09-14，同日再抓不變——`update_pool`
  簽章化修正在分支 `f3cc8cf`，尚未上 main）。commit `caae76f`（16 檔）。`month_revenue`／`financial_statements` **六日皆 0**，
  待 Hetzner 對照查詢形狀。**09-10 起暫停補跑**（8 月營收公布日）。
- **基本面查詢形狀（2026-09-14 Hetzner 對照，同一支 `fm.FinMind`）——問題解決**：`TaiwanStockMonthRevenue` `08-01～08-31` → 2,339 列
  （`date=2026-08-01`＝7 月營收公布月）、`07-18～09-01` → **0**；`TaiwanStockFinancialStatements` `06-30～06-30` → 38,691 列、
  `05-04～09-01` → **0**；帶 `data_id=2330` 的跨月／跨季區間正常（月營收 2 列 `08-01`／`09-01`，季報 17 列 `06-30`）。結論：
  全市場查詢**支援但視窗必須對齊期別邊界**（整月／期末日）——**這是推測**：4 筆觀測同樣符合「只回 `date == start_date` 的列」
  這個替代假說，兩者下新形狀都成立；回補層的「月首～月末」「季首～季末」正是如此。**首跑觀察點**：本月窗 `end_date` 在未來（如 T=09-14 查
  09-01～09-30）Hetzner 未實打，看 `counts.month_revenue` 應≈2×2,339、`financial_statements`≈2×38,691。【run #5 實測 `month_revenue 4,667`＝回列；2026-09-15 起本月窗改 `[月首, T]`，與回補層同形，見 §7.6.3「第一輪對帳分析：月營收查詢窗」】**已知漏網**：遲交逾一季的列
  （如年報 7/1 後才補申報）每日班永久漏、與回補層分歧，列 D-3 已知邊界。每日班改為
  `month_windows(T, 2)`＋`quarter_ends(T, 2)` 共 4 次呼叫（`daily_fetch.py` 常數區塊註解），`test_fundamentals_query_windows_are_period_aligned`
  守查詢形狀。另：2330 已有 `date=2026-09-01`（8 月營收）→ 09-10 起的日子補跑時會用到，parity 無虞。
- **run #5（`date=2026-09-12`，`max_days=3`；main `ed3a048`＝PR #13 合併後）：補 09-10／09-11（09-12 為週六）成功**——4 分 46 秒
  兩日、每日 21～23 次呼叫。**基本面查詢對齊期別後有列**：`month_revenue 4,667`（≈2×2,339，本月＋上月整月窗）、`financial_statements 69,552`
  （03-31＋06-30 兩個季末日）；`data/fundamentals.json` 由此新增 2026-08 月營收 1,964 檔（`monthly_rows 3,940`／`quarter_rows 15,616`
  合併、`changed 1`），個股任一爻未知由 77 降到 70（8 月營收可得）。`警示 無`。**首次修剪**：刪 1,147 份、留 480（最舊 2024-09-20），
  commit `b8e4f69`（1,157 檔：1,147 刪／2 新／1 改寫＝新最舊包併入美股／匯率序列）；修剪後 `step` 7.4 s、每日整體約 2.4 分。
  pool 簽章化後 `pool不變`。**至此 09-01～09-11 共 8 個交易日由每日班產出並進 main。**（完成定義 #5 的起算日後經使用者裁定改為 09-14，見 §7.5 首晚實證段。）

## 7.5 Worker dispatch 角色（另案 PR，2026-09-14 使用者裁定「開」；動手前寫）

**目標**：`taiwan-flow-live-v2` 的 Cloudflare Worker 加 scheduled 角色 `iching`——**台北 22:30 與 23:30、週一～五**各 dispatch 一次
`shihpc/taiwan-stock-iching` 的 `daily.yml`（`workflow_dispatch`、`ref: main`、inputs 空＝T 為台北今日、`max_days` 預設）。
23:30 那班不看 22:30 的結果（`daily_run` 冪等：已完成→`trading_days_since` 為空 no-op；未齊→waiting 後再試；週末／假日→no-op），
比裁定 Q3 甲「未齊才補叫」更簡單、少一個狀態。

**驗收條件**：
1. 比照 `news` 角色：`wrangler.toml` 新增 cron（UTC 14:30／15:30 週一～五，dow 依 Quartz 慣例）；**分流走 `dispatchRoleForCron`
   以 `ICHING_CRON` 精確攔截、不是 `scheduledRole`**（實作時更正：22:30 落在哨兵窗 `minute%5===0`、23:30 落在晚場班窗，
   靠時分分流會誤入 sentinel）；`dispatchIching`（週末守門、secret 缺失走 `alertSecretMissing`、dispatch 失敗走 `alertJob`）。
   **KV 去重 `iching:<YYYYMMDD>:<HHMM>` 刻意不做**（實作時裁定）：CF 每條 cron 每分鐘只發一個事件、`dispatchNews` 同例無去重，
   下游 `daily_run` 冪等＋`concurrency: iching-commit` 排隊，不會雙跑。
2. `worker/test/` 新增測試：cron 路由（`ICHING_CRON` 與 toml 逐字同、回 `iching`、同分醒的哨兵／晚場班不受影響）、週末零呼叫、
   dispatch 請求形狀（URL＝`/repos/shihpc/taiwan-stock-iching/actions/workflows/daily.yml/dispatches`、body 恰 `{ref:"main"}`）、
   secret 缺失有／無通道、失敗重試＋告警當日一則、flaky 重試成功。
   `node test/<新檔>.mjs` 綠；`worker-deploy.yml` 以 glob 跑全部測試（新檔自動納入）。
3. 既有角色零改動（`news`／`sentinel`／`evening`／`health`／`morning`／`frame` 的測試全綠）；`/status` 不動。
4. **前置（使用者）**：`GH_DISPATCH_TOKEN`（fine-grained PAT）的 repository access 必須含 `taiwan-stock-iching`（Actions: write），
   否則 dispatch 回 404／403 → `alertJob`。PAT 在 GitHub 端改 access 不需重新 `wrangler secret put`。**本 session 無法驗證，
   上線首晚看 `npx wrangler tail` 或 taiwan-stock-iching 的 Actions 頁有沒有 `workflow_dispatch` run。**
5. 文件：live-v2 `CLAUDE.md`「其他 scheduled 角色」加 `iching` 一行；`PROJECT_SUMMARY.md` 快速接手段加一句；本檔 §7.5 記交付；
   `docs/schedule-map.md`（claude-harness）另案同步。
6. fresh-context 驗收綁 commit；PR 由使用者 merge；push 到 main 觸發 `worker-deploy.yml` 自動部署；當晚觀察。

**交付（2026-09-14）**：live-v2 分支 `a617f41`（角色＋cron＋測試 `worker/test/iching.mjs` 26 例＋`tickdiag.mjs` 條數守門 20→21＋
CLAUDE.md／PROJECT_SUMMARY／wrangler 註解）＋後續 commit（`alertSecretMissing` 加可選尾句，iching 缺 secret 告警明示無 GH cron 兜底）；
fresh-context 驗收綁 `a617f41`：必修無（同分醒三條 cron 以 tomllib 逐分展開實算確認互不干擾；26 支 Worker 測試全綠）。
claude-harness `docs/schedule-map.md` 補 Worker #20（tick，09-09 漏記）／#21（iching）。
**已部署（2026-09-14 10:22Z）**：live-v2 PR #8 由使用者 merge 成 `a4a548e`（含 `a617f41`＋`ecc9c99` 兩個 commit），
`worker-deploy.yml` run #27 對該 merge commit 全綠——「跑全部離線測試」與「部署 Worker」兩步皆 success（GitHub Actions
job 步驟逐一查看，非只看 run 結論）；harness PR #6（schedule-map）同時段 merge。
**✅ 首晚實證（2026-09-14）**：使用者同日更新 fine-grained PAT 涵蓋本 repo 後，Worker 22:30 那班準時 dispatch——
run #6 `created_at` **14:30:39Z**（cron `30 14 * * 2-6` 的同一分鐘，`event: workflow_dispatch`），1.5 分跑完，
commit `8d6bd9a`「daily: 2026-09-14 2026-09-14 22:32」落地：原始列數 price 46,460／inst 108,338／stocks_in_pool 1,967／
month_revenue 4,667／financial_statements 69,552，**警示無**，pool 不變、除權息 +7、基本面 new_periods 28（changed 0）、
分數 5,826 列、修剪刪 1 留 480（最舊 2024-09-23）、`n_calls` 25。原排的 22:35 手動保險班**未觸發**（22:35 檢查時
Worker 那班已完成，無需代打），保險機制就此撤除。**PAT 涵蓋本 repo 由此直接證實**（dispatch 回 204 才會有這個 run）。
23:30 第二班預期 no-op（`pending` 空 → 「沒有產出變更」）。至此 `data/scores/` 有 09-01～09-14 共 10 個交易日的分數檔；
其中**只有 09-14 是當日由主觸發產出**，09-01～09-11 是 09-14 白天的補跑（run #3～#5）。**使用者裁定（2026-09-14）：
完成定義 #5「連續 10 個交易日」從 09-14 起算**——第 10 個交易日為 2026-09-25（週五，中間無國定假日；若遇臨時休市順延），
判準＝每個交易日的 `runs/collect/<T>-daily.json.gz` 與 `data/scores/<T>.json` 皆由當日 Worker 主觸發的 run 產出並進 main，
補跑產出的不計。

## 7.6 D-3 對帳儀式（2026-09-14 使用者裁定「開 D-3，然後一路做下去」；動手前寫，CANON 第 3 條）

**目標**：對真實日子證明「每日班（GitHub Actions，原料包路徑）」與「Hetzner 回補＋重播路徑」同一 T 的**分數與原料包**逐位相同。
現有證據只有合成 DB 測試（`tests/test_daily_run.py::test_chain_end_to_end_bitwise`、`tests/test_daily_core.py::test_daily_chain_bitwise_equals_reference`）
與種子匯出當時的 20 日重驗；每日班上線後真實資料上尚無任何實證。

### 7.6.0 盤點（2026-09-14，fresh-context 子代理實查，主對話核對關鍵處）

- `scripts/diff_scores.py`（`:52-59` argparse）只吃兩個 sqlite `scores.db`，無容差、整列 dict 相等；**不吃 `data/scores/*.json`**。
  JSON→`ScoreStore.write_day` 的載入範式已在 `tests/test_daily_run.py:196-199`。
- **原料包比對沒有現成腳本。** `export_bundles.py` 與每日班共用 `bundle_io.write_bundle`（gzip `mtime=0`、`sort_keys`），
  格式同、可位元組比；但 **`us`／`fx` 兩鍵兩路切分點不同**（`replay_io._dated` `:383-391` 游標是 ReplaySource 實例狀態；
  `daily_fetch.fetch_day` `:204-215` 取 `(last_us, T]`，`last_us` 由 `daily_pipeline.last_dated` 往回掃既有包——**盤點當時不看 T**，
  補跑早於既有包的日子會取到 T 之後的包而把 us／fx 覆寫成空，2026-09-27 事故後改為只掃 T 之前的包，§7.8），
  且 `prune_bundles`（`daily_pipeline.py:207-208`）會把被刪包的 `us`／`fx` 併進新最舊包——**所以 `us`／`fx` 一律比「區間內全部包的聯集」**，
  其餘 10 個頂層鍵（`schema`／`band`／`tpe_date`／`index`／`stocks`／`official`／`futures`／`total_margin`／`vix`／`foreign_net_oi`）逐日逐位比。
- `diag`：JSON 的 `diag` 多 `rank_pool_size`／`text_version` 兩欄，sqlite `replay_day` 沒有（`scores_io.py:62-67`）→ 比對時排除這兩欄。
- 版本三元組：JSON 頂層 `data_version`／`text_version`／`params_sha`；sqlite `replay_meta.params_sha`／`versions`。比對前先核 `params_sha` 與 dv 相同。
- 未實測的一點：DB 端 `_num` 把 NaN 原樣丟給 sqlite（`scores_io.py:111-117`），JSON 端寫 `null`；`rows_for_day` 讀回是否對稱**要在真實 db 上驗**。

### 7.6.1 交付物

1. `scripts/parity_check.py`——**在 Hetzner 上跑**（`scores.db` 2.6 GB 不搬），輸入 `--cache-dir`（Hetzner cache：`scores.db`＋原料 sqlite）、
   `--repo`（本 repo 的 git checkout，讀 `data/scores/*.json`＋`runs/collect/*.json.gz`）、`--from/--to`（預設＝repo 內有分數檔的全部日期）。
   逐日輸出三段：
   - **原料包**：10 個鍵逐位（以 `bundle_io.dumps` 的字串比、差異報到「鍵／股票／欄」）；`us`／`fx` 聯集比（區間內兩側全部包的列
     以 `date` 去重，只比兩側日期範圍的交集）。
   - **分數**：JSON rows 灌臨時 `ScoreStore` → 沿用 `diff_scores.diff_day`；`diag` 比 9 欄（排除上述兩欄）；`params_sha` 不同直接 rc 2。
   - **差異歸類**（分數層）：每個有差異的 `stock_id` 歸入四類之一——①**入池未滿 320 交易日**（在 repo 原料包首次出現距 T 不足 `window` 日，
     §7.4.0 第 3 點）②**近 320 日有效收盤 <61**（§7.0 第 1 點同型邊界）③**該檔原料包本身有差異**（上游修訂：兩路抓取時刻不同，FinMind 事後修訂
     法人／持股／營收皆會造成，這是儀式必然會撞到的合法差異）④**無法解釋**。只有 ④ 讓 rc 為 1；①②③另列並印計數。市場層（`index`／
     `official`／`futures`／`total_margin`／`vix`／`foreign_net_oi`）任一鍵有差異 → 該日分數比對標「市場層原料不同，分數差異不歸類」、rc 3。
   - rc：0 全同或只有 ①②③；1 有 ④；2 版本／參數不符或開檔失敗；3 市場層原料不同。
2. `tests/test_parity_check.py`——合成 DB 世界（沿用 `tests/test_daily_core.py::world` 的建法：`build_full` → 重播到 K 存快照 →
   `export_seed` → 每日班跑完剩餘日）：①原封不動 → rc 0、四類計數全 0；②改一格分數（直接改 JSON 一列的 `score`）→ rc 1 且指到該股；
   ③把某日 `us` 列搬到隔日包（模擬切分點不同）→ 仍 rc 0；④對某檔在 repo 端刪掉入池前的列（模擬新入池）→ 該檔歸 ①、rc 0；
   ⑤改 `index` 一格 → rc 3。
3. 本節 7.6.2 記真實對帳結果（兩輪：09-01～09-14 一輪、09-25 第 10 日後一輪）。

### 7.6.2 怎樣算完成

- 上述測試 5 例綠、全套 pytest 綠、`ruff check` 改動檔乾淨；fresh-context 驗收綁 commit。
- **Hetzner 第一輪實跑**（使用者執行，指令由本節提供）：`backfill_hetzner.py run --from 2026-09-01 --to 2026-09-14`（沿用 dv，不帶 `--data-version`）
  → `replay_scores.py --resume` → `git pull` 本 repo main → `parity_check.py`。結果逐位相同或差異全部落在 ①②③且每筆有歸因，才算第一輪通過；
  出現 ④ 就是 bug，回頭修（修的是每日班或重播任一邊，修完兩邊都要重驗）。
- 第二輪在 09-25 之後同法再跑一次。兩輪都通過 → D-3 結案，parity 儀式改為每週例行（§3 所述）。

**結案登錄（2026-09-28）**

- **第一輪（09-01～09-14）的依據，誠實寫明**：`hetzner/parity-2026-09-14` `eaf5aea`（`runs/parity/2026-09-01_2026-09-14.txt`，首行
  `params_sha=6a1bb7f46402`、末行 `parity rc=1  HEAD=33a18a7  at=2026-09-15T09:17:54Z`）本身是 **rc=1**——`:579` 總結
  「不同列 58,368；歸類 ①109 ②0 ③0 ④5801 ⑤129 ⑥3；①連帶 3883 (日,檔)／2 日；⑤⑥連帶 9521 (日,檔)／5 日（由 37 檔 ⑤⑥ 傳導）」，
  ④ 集中在 09-03／04／07 三日（各 1,927／1,928／1,946 列）。「通過」的依據是 §7.6.3 的 RCA：④ 的根因＝除權息事件晚 7 日進檔
  （EXP5 單變因復現），重算覆蓋後以第二次對帳傾印還原參考、**09-01～09-14 十日逐位相同**（210,163 格）。**這是舊指紋時代的證據**
  （第一輪 `params_sha` `6a1bb7f46402`；之後指紋因 PIT 池 `pit-1`（Q9）、四源復權（裁定 #51）、裁定 #68、#69 等多次變更），而且
  main 上 09-01～09-14 的分數檔自 #79 `87c5691` 起**就是 Hetzner 重播匯出的那一份**（單一來源，兩路對帳對這段已不成立）。
  **現行指紋 `8ca174ee8bc7` 下真正的兩路對帳只在 09-15～09-23 成立**（第二輪：repo 側＝PR-5b 第五次重算覆蓋走 `daily_core` 原料包路徑，
  §7.8.5；參考側＝Hetzner 以 `87c5691` 的 `cross.json` 為 `--state` 重播，§7.6.6 重跑程序）。這個證據邊界不重驗（使用者裁定①的範圍），記在這裡讓後人知道。
- **第二輪（09-15～09-24）**：`hetzner/parity-2026-09-24` `a932f75`（父 `4197f82`），09-15～09-23 七日 **④＝0**
  （每日 ①13／⑤2／⑥2、⑦ 1～3 檔、⑤⑥連帶／⑦連帶吸收其餘，逐日表與總結行見 §7.6.7），09-24 **rc=3**——唯一來源是 us 聯集 1 處：
  SOX 09-23 收盤 參考 12534.28／repo 12534.27（市場層，該日分數不歸類；事實與成因見 §7.6.7）。
- **使用者裁定原文（2026-09-28）**：①「接受並登錄，第二輪視為通過、進凍結；對帳規則不改」②凍結 commit＝「機械定義＋tag＋索引豁免」
  ③D4 NaN→Missing 列為已知缺陷／下一版候選、現在凍結 ④1563／6949 ex_date 09-07 登錄為 §7.6.3 待裁定③第二實例、不阻擋凍結
  ⑤兩輪 txt 報告拷入 main（gz 留在 `hetzner/parity-*` 分支，不得刪除）。
- **結論：D-3 結案**（兩輪通過＝第一輪 RCA 後逐位相同＋第二輪裁定視為通過）。parity 儀式改為例行，規格見 §7.6.7 末段（取代 §3 那條）。
  凍結登錄在 `docs/pre-registration.md` §0（本 PR）。

### 7.6.3 D-3 交付紀錄（2026-09-14～15）

- **交付**：`1caf494`（`scripts/parity_check.py`＋`tests/test_parity_check.py` 6 例＋`ScoreStore.params_sha_of`）→ `11baf98`
  （驗收補強：us／fx 聯集讀區間內全部原料包、②③diag 三個正向測試＋「刪分數檔保留包仍餵聯集」、`scripts/hetzner_round.sh`）。
- **fresh-context 驗收（綁 `1caf494`）**：必修無。8 個突變 6 個被測試打紅、2 個沒有（diag 比對、② 門檻——功能在、測試守不住）
  → `11baf98` 補上，四項突變逐一實測轉紅。§7.6.0 的未驗點「DB 端 NaN vs JSON null」驗收者實測 sqlite 3.45.1 寫入 NaN 讀回 `None`，
  與 JSON `null` 對稱（仍建議真 db 上看一眼）。實作對 spec 的兩處擴充經驗收者判定合理：市場層差異**自最早差異日起**每日不歸類
  （市場 ring 跨日，只標一日會讓其後全是假 ④）；us／fx 聯集差異視為市場層（rc 3）。rc 優先序 2＞1＞3＞0。
- **⚠ 設計缺口（驗收者實測證實，非推測；需使用者裁定）**：新入池的檔在參考路徑（`scan_features.py` 走 `feed.iter_days`
  無池過濾＋當時最新池）會餵入池前的全部歷史，每日班 `rebuild_from_bundles` 只餵包內池檔、只有入池日起的列 → 兩路 `DailyScanner`
  deque 長度不同 → `ma_eligible`／`hl_eligible`／漲跌計數不同 → `day_breadth` → 市場 ring → **大盤二爻分數整天不同**
  （合成世界 19／19 日 `line_2` 81.358 vs 71.350），持續約 61 個有效收盤日（MA60／HL60 資格）；個股列在合成世界未變，
  生產上若方向分數受 `line_2` 影響則個股列也會不同（推測、未驗）。§7.4.0 第 3 點「另列、不算差異」在實務上等於
  「一有新入池檔（含 twse↔tpex 轉板、暫停後恢復），每日班之後約兩個月的大盤分數與規格路徑不一致」——這是產品正確性問題，
  不只是對帳標籤。**目前實際影響為零**：main 上 `data/pool.json` 自種子（`d4a7788`）以來只改寫過一次（`1eb2284`），
  成員零增減，唯一差異是 8472 改名（夠麻吉→納維康），第一輪對帳不會撞到。處置三案待裁定：甲＝每日班偵測新入池檔時逐檔補抓
  近 320 交易日原料（5 次 API）存 `data/entrants/<sid>.json.gz` 側檔、重建時併入、逾 window 自動清（估半天）；
  乙＝只改對帳腳本把「有 ① 檔的日子」的大盤列差異另列（半小時，等於承認那兩個月每日班是錯的）；丙＝原料包改存全市場列
  （一天，每日包約 +10%，已存的 480 份無法補救）。
- **Hetzner 回合改為「一句話貼」**（claude-harness `02-judgment.md` §6，2026-09-15 使用者裁定）：
  `bash scripts/hetzner_round.sh 2026-09-01 2026-09-14` 自己 `git pull --ff-only`＋印 HEAD → 回補 → `scan_features --resume`
  → `replay_scores --resume --window <cross.json 的 window>` → `parity_check` 寫 `runs/parity/<FROM>_<TO>.txt` → commit 到分支
  `hetzner/parity-<TO>` 並 push；session 自己 fetch 該分支讀報告，**使用者不必貼回輸出**。離線煙霧（合成世界＋本機 bare
  remote）全程 rc 0；煙霧實際抓到一個問題——初版 `replay --resume` 沒帶 `--window`，與快照參數不符即中止，已修。
  估時（真實資料）：回補 10 日約 2 分＋特徵掃描（全量重播）約 5 分＋重播 10 日約 5 分＋對帳約 1 分。
- **第一輪實跑（2026-09-15 台北 00:xx～08:xx，使用者三次貼指令，兩個真問題，皆為離線煙霧覆蓋不到的環境事實）**：
  ①第一趟 `run --from --to` 一趟跑，`daily_slice`／`official` 守門要求「同一 data_version 落地的 TAIEX 日曆涵蓋區間」，
  該守門在同一趟內先於 `index_price` 落地就評估 → 計畫＝0 中止（修法＝回補分兩趟，PR #16）。②分兩趟後 `index_price`
  仍計畫＝0：`plan.keys_for` 的區間型鍵對齊 `chunk_ranges(spec.start, spec.end)` 固定網格，`spec.end`＝`config.DATA_END`
  ＝**2026-08-31（使用者裁定的回測資料截止）**，`--from/--to` 只選塊不改塊界 → 超過截止的區間選不到任何塊 → 指數補不到 →
  日曆不涵蓋 → 全部切片中止。**§3 與 §7.6.2 寫的「`run --from` 補新日」從未在真環境驗過，是錯的前提。**
  修法＝`--data-end` 覆寫（只延伸該次 run 的鍵網格與守門，`config.DATA_END` 與回測切分不動；最後一個 year 塊鍵會由
  `~2026-08-31` 變 `~<data-end>`＝整塊重抓、冪等，`plan.py` 註解早警告過的「鍵搬家」，對對帳儀式可接受）。
  ③另一個小坑：失敗那趟的 `finally` 改寫了兩份日曆檔，使用者下一次貼的 `git pull` 被髒工作樹擋下（B1 預言成真），
  一行指令改為先 `git checkout -- data/calendar_*.json`。
- **第一輪對帳分析：月營收查詢窗（2026-09-15）**——分析起點是「T ≥ 09-10 兩側分數全部不同」，首要嫌疑為每日班的月營收窗
  `month_windows(T, 2)` 不含本月、8 月營收（`date=2026-09-01`，9 月 1～10 日公布）永遠抓不到。**核對 main `eebda5f` 後這個嫌疑不成立**：
  ①程式：`month_windows` 從 T 所在月起算，T=09-14 回 `[08-01～08-31, 09-01～09-30]`（舊 `test_fundamentals_query_windows_are_period_aligned`
  就是這樣斷言的）；②資料：`data/fundamentals.json` 種子 `d4a7788` 的 `(2026, 8)` 列＝**0**、main `b8e4f69` ＝**1,964 檔**
  （§7.4.4 run #5 也記了「新增 2026-08 月營收 1,964 檔」）。「總列數只多 127」是 `prune_fundamentals` 以每檔最新月往前
  `FUND_MONTHS_KEEP=24` 保留造成的——已滿 24 月的檔加一個月就掉最舊一個月，列數不變（1,909 檔已滿 24 月；有測試
  `test_update_fundamentals_merges_current_month_revenue_and_prunes_oldest` 鎖住這個機制）；「沒有 `date=2026-09-01` 的列」是
  看錯欄位——該檔存 `[revenue_year, revenue_month, revenue]`，不存 `date`。
  **仍做的一處對齊（不是修「抓不到」）**：本月窗由整月 `[月首, 月末]`（`end_date` 在未來，§7.4.4 原列為未實打的觀察點）改為部分窗
  `[月首, T]`——與回補層 `--data-end` 的本月部分塊同形（2026-09-15 Hetzner 實測 `2026-09-01～2026-09-14` range_slice ok），
  視窗起點仍一律月首（2026-09-14 實測 `07-18～09-01` → 0）。`REVENUE_MONTHS_BACK=2` 語意＝「上一公布月整月窗＋本月至今」，
  晚報者的追補視窗與改前相同（上月整月窗整個本月都在查），故不改 3。`quarter_ends` 不動。**T ≥ 09-10 分數差異的真因未定**，
  下一個可查的嫌疑（推測）：兩側月營收**集合**不同——每日班 09-14 抓、Hetzner 09-15 抓，逾期晚報者（含金融桶期限 15 日）
  只在後者；`FundamentalsBridge.inputs_for` 的 `industry_median_3m_yoy` 是**產業中位數**，一檔的差異會擴散到同產業全部個股列，
  「全部不同」與「少數檔差異」並不矛盾。要證實得把兩側 as-of T 的 `(sid, y, m)` 集合直接 diff（`parity_check` 目前不比基本面，
  見下一條已知限制）。
- **已知限制**：③ 只看比對區間內的包差異，區間外但仍在 ring 內的上游修訂會落成 ④（第一輪不會發生——兩側區間外資料都不重抓；
  例行化後 `--from` 要拉夠早或另判）；基本面（`data/fundamentals.json`）不在原料包內，晚報的季報／營收修訂造成的分數差異
  會落成 ④，第一輪若出現以此為首要嫌疑；分數檔早於現存原料包（>480 日被修剪）的日子只比分數。

- **第一輪對帳根因（2026-09-15 定案；RCA 筆記 `scratchpad/rca/NOTES.txt`，不進 repo）**——上一條「T ≥ 09-10 分數差異的真因未定」
  與「月營收集合不同」的嫌疑**都不是**。真因在除權息：
  - **機制**：`daily_fetch.fetch_day` 對除權息打**一次**全市場 `TaiwanStockDividendResult`、`start=T−7, end=T`（改前 `:236`）。
    FinMind 該 dataset 的全市場（不帶 `data_id`）區間查詢**把區間當單日切片、只回 `start_date` 當天的列**。於是 ex_date=T 的事件
    要到 **T+7 那班**才進 `data/factors.json`；計分當下 `load_factors` 沒有該事件 → 除息日的價格跳空被當成真跌 → 該檔 `line_2`
    → 漲跌／廣度計數 → 大盤 `line_2` → 全體 `line_6`。且事件是在 T+7 才補進檔、既寫出的分數檔與**跨日狀態（`cross.json`）**
    不會回頭重算——**污染跨日、不自癒**，之後每一日都在被污染的狀態上續算。
  - **證據一（十組計數，Actions run #3／#4／#5／#6 的 `原始列數` 行 vs `data/factors.json` 各 ex_date 列數）**：每個每日班視窗
    `[T−7, T]` 回的 `dividend` 列數**恰等於 T−7 那一天**的 ex_date 列數——T=09-01→25(=08-25)、09-02→17(=08-26)、
    09-03→33(=08-27)、09-04→16(=08-28)、09-07→13(=08-31)、09-08→21(=09-01)、09-09→20(=09-02)、09-10→15(=09-03)、
    **09-11→0**（09-04 無 ex_date 列；而窗內 09-07 起明明有 ≥7 筆，區間語意若成立不可能回 0）、09-14→7(=09-07)。
    同一批 log 的 `除權息+N`（`update_factors` 追加數）在 09-08／09-09／09-10 分別 +21／+20／+15＝整批新列，
    就是「ex 09-01／09-02／09-03 的事件到 09-08／09／10 才進檔」的直接紀錄。（免 token 打 FinMind 只回 400 free level，
    無法直接驗證視窗語意；上述是行為證據，不是 API 文件。）
  - **證據二（EXP4，每日班路徑可重現）**：以種子 `d4a7788`（`cross.json` last_date 08-31）＋1,618 份種子原料包＋`1eb2284` 的
    09-01 原料包／pool／fundamentals／日曆組成離線世界，`factors.json` 取 `1eb2284`（**無** ex 09-01 事件），
    `daily_core.run_offline(root, '2026-09-01', window=320)` 在 Python 3.12 下**逐位等於** `1eb2284:data/scores/2026-09-01.json`
    （262,575 欄，diag 只差 `elapsed_ms`）——每日班當時算出來的就是缺事件的結果，可離線復現。
  - **證據三（EXP5，決定性）**：同一世界**只**把 21 筆 ex 09-01 事件（＋1 筆 9105 08-31，取自現行 `data/factors.json`）補進
    `factors.json`，其餘一字不動，重算 09-01 即**逐位等於 Hetzner 參考**（dump 內 19,913 欄全同；dump 外 242k 欄全同；
    僅 `lines_provisional` 的 list/str 表示差）。一個變因、差異歸零。
  - **影響面**：①09-01～09-14 **十日全部**受影響（每日都有前 7 日內的 ex_date 事件缺席，且狀態鏈污染累積）；②跨日狀態污染
    **不自癒**——即使之後事件補齊，已寫出的分數檔與 `cross.json` 不會回頭重算，只有重算整段才乾淨；③`parity_check` ⑤（除權息
    係數比對）**只比兩側「現行」`factors.json`**——第一輪跑對帳時每日班的檔已在 T+7 補齊、與 Hetzner 一致，所以 ⑤ 全綠、
    看不到「計分當下缺事件」，這是 ⑤ 的盲點（as-of T 的事件集合才是該比的東西）。
  - **修法（本批，分支 `claude/dazzling-maxwell-serk13`）**：`daily_fetch.py` 除權息改**逐日單日切片**——對
    `dividend_days(T, DIVIDEND_LOOKBACK_DAYS)`＝`[T−7, T]` 每個曆日 d 各打一次 `start_date=end_date=d`（8 次；單日形狀是回補層
    已驗證的形狀），合併去重（同 `(stock_id, date)` 後者覆蓋，再交 `update_factors` keep-first），`counts.dividend`＝8 次原始列合計、
    `n_calls` 隨之 +7（§4 表已改）；任一次回列的 `date` ≠ 該 d 即記 warning `dividend:shape(start=…,got_dates=…)`（列仍照自己的
    date 收），FinMind 日後改行為不會靜默。測試：`tests/test_daily_run.py` 的 `FakeFM` 改成**模擬 FinMind 實況、只回 start_date
    當天**（舊 mock 回整段視窗，所以舊碼一直全綠——這正是沒抓到的原因），`test_chain_end_to_end_bitwise` 加斷言「ex_date=T 事件
    當班進 factors.json」＋「每日 8 次、start=end」，新增 `test_dividend_fetch_is_per_day_slices_and_flags_shape_drift`
    （去重／計數／`dividend:shape`／全空）；**突變實測**：把抓取改回單次區間查詢 → 「當班進 factors.json」那條先紅
    （`tests/test_daily_run.py:206`），已還原。
  - **重算覆蓋交付（2026-09-15 使用者裁定「覆蓋」，本批）**：以 `scripts/recompute_from_seed.py` 從種子 `d4a7788` 重算
    09-01～09-15 共 11 日並**整批覆蓋** `data/scores/2026-09-{01..15}.json`＋`data/state/cross.json`；`data/factors.json` 同批
    補進 Hetzner 逐檔抓到的 25 筆事件（ex_date 09-09～09-14，主線 10,742 列 → 10,767 列、無刪除、`data_version` 不變）。
    被覆蓋的原始版本＝每日班 commit `1eb2284`（09-01）… `5f1cbcb`（09-15，`caae76f`／`b8e4f69`／`8d6bd9a` 為其間各班）。
    重算世界：seed `d4a7788836be`（1,618 份原料包全匯入、非部分種子）、data-ref＝主線 `factors.json` 合併 25 筆後的臨時 commit
    `54af75595e60`（pool／fundamentals／日曆／59 份 entrants 側檔與 `5f1cbcb` 相同）、bundles-ref `5f1cbcb1f43e`；Python 3.12.3；
    完整 manifest 在 `recompute-summary.json`（scratchpad，不進 repo）。**驗證**：以第二輪對帳傾印 `diff2.jsonl.gz`（Hetzner 參考
    `hetzner/parity-2026-09-14`，210,163 格、10 日）還原參考，**09-01～09-14 十日全部逐位相同**（各日 5,817～5,883 列，dump 覆蓋
    19,913～22,142 格）；**09-15 無 Hetzner 參考**（第二輪只到 09-14），只記 vs 現行 `5f1cbcb` 分數檔的差異：5,841 列中
    788 列同、5,053 列不同（16,461 格）、無只在單側的列、diag 無差欄——差異方向與前十日一致（現行版是缺事件＋污染鏈的結果）。
    `cross.json` 的 `adv`／`market_lines`／`meta` 與現行相同，`market_line2`／`stock_line2`／`stock_lines` 換成乾淨鏈的值，
    `last_date` 仍 2026-09-15，下一班（09-16）從它續算。**已知限制**：①09-15 當日的 ex_date 事件（若有）不在合併檔內
    （Hetzner 逐檔匯出只到 09-14），09-15 分數仍缺那一天的事件，明晚新碼那班會抓到但 keep-first＋不回算（見待裁定③）；
    ②本批只覆蓋分數與狀態，原料包一個位元組不動（D-3 已證與參考逐位相同）。
  - **待裁定**：①重算覆蓋已交付（上一條）；②**已分辨（2026-09-16 每日班 run 35109018899，逐日切片新碼第一晚）**：8 次單日
    切片、無 `dividend:shape` 警示、原始列數 92、`factors.json` 新增 67 筆——**ex_date 09-16（當天）54 筆當班就查到**、
    09-15 12 筆、09-14 1 筆。「端點只回 start_date 當天」成立、「落後 7 天」不成立，**甲（逐檔抓）不需要**，
    `scratchpad/patches/jia-per-stock-dividend.README.md` 作廢。09-16 分數是含當日事件算的。**但同時證實③是真的會發生**：
    那 12 筆 ex 09-15 在 09-15 那班（舊碼）沒抓到、重算覆蓋時 Hetzner 逐檔匯出又只到 09-14，所以主線 09-15 分數缺這 12 筆、
    09-16 從那條鏈續算——第一次真實的「晚到／漏抓不回算」；處置見 §7.6.4。③晚到事件（T+1 之後才落地）的**回捲重算設計另案**——現行 keep-first＋不回算的結構下，任何晚到事件都是
    同型的靜默污染，只是機率較低。
    **（2026-10-09 加註，裁定 #73）第三實例＝C，出現在參考側**：例行輪只跑 `scan_features --resume`（`scripts/hetzner_round.sh:72-73`），已寫過的日子永不重寫，晚到的三源事件 1563／6949（ex_date 2026-09-07，§7.6.7 ⑤ 兩檔＝第二實例）的係數沒有套進 Hetzner `features.db` 09-07 起已寫的日子——⑦ 刷新輪的 `scan_features --rebuild` 才更正（twse 側已證實：1563／6949 自身列與 twse 大盤列 09-07 起同時變；tpex 大盤列 09-09 起的變動成因**未證實**）；刷新前的參考 `scores.db` 與 PR-C 匯入 repo 的 09-01～10-02 分數因此 09-07 起用過期特徵（推論）。處置＝裁定 #73 C（只改流程不改計分：`scripts/hetzner_replay.sh` 預設先重建特徵庫＋例行輪晚到除權事件守門＋查 tpex 09-09 成因），見 `docs/P3-KICKOFF.md` §5c 與 §7.6.7 刷新輪登錄。（第一實例＝§7.6.4 的 12 筆 ex 09-15。）
  - **附帶發現（環境，影響對帳與重現）**：**Python ≥3.12 的內建 `sum()` 對 float 改用 Neumaier 補償加法**
    （CPython 3.12 changelog），`src/iching/scan.py:482` 的 `over = c > sum(closes[nc - n:]) / n`「收盤恰等於 MA」的邊界判定會隨
    Python 版本變——RCA 的 world1／world2（3.11）對參考有 ~0.03–0.07 的 `line_2` 殘差，world3 把 `scan.sum` monkeypatch 成
    Neumaier 後歸零；world4／world5（3.12）直接逐位。Actions `setup-python` 3.12（實裝 3.12.14）與 Hetzner 一致，本機 3.11
    不一致。**對帳／重現一律用 ≥3.12**；本機快速自證：`sum([0.1]*10+[1e16,1.0,-1e16])` 3.11 得 `0.0`、3.12 得 `2.0`。
    這不是 bug 修復項，是「兩層 parity」的環境前提，記在這裡免得下次又追一輪。

### 7.6.4 第二次重算覆蓋：09-15～09-16（2026-09-16 使用者裁定「覆蓋」）

**起因**（§7.6.3 待裁定②③）：09-16 每日班（逐日切片新碼）抓到 12 筆 ex 09-15 事件，而 09-15 分數（09-15 重算覆蓋版）缺它們、
09-16 從那條鏈續算——第一次真實的「晚到／漏抓不回算」。

**方法**：①`scripts/recompute_from_seed.py`，seed `d4a7788`、**data-ref＝臨時 commit `250f80c`（＝`54af755` 的池／基本面／日曆／
59 份 entrants ＋ 主線 `127de74` 的 `factors.json`）**、bundles-ref `127de74`、`--to 2026-09-15`；**不能直接用主線當 data-ref**——
主線的池今晚已改（+7947、entrant 2938），用它重算 09-01 就與 Hetzner 參考差 2,601 列（非 PIT 池的入池效應，裁定 #44 那型），
第一次就是這樣配錯而停掉。②09-16 由 rc_out3 世界（狀態鏈到 09-15）覆上主線 `127de74` 的池／基本面／日曆／60 份 entrants／factors
與 09-16 原料包，呼叫 `daily_core.run_offline(root, "2026-09-16")` 接算（腳本 `step_0916.py`，scratchpad）。
**方法自驗**：從主線自己開跑前的狀態接算 09-16，與主線 09-16 分數 5,841／5,844 列逐位相同，僅 8077 三格 1e-14 浮點順序差
（原料包串流 vs 記憶體載入的加總順序，非語意差）。

**驗證**：09-01～09-14 十日仍與 Hetzner 參考逐位相同（含新抓到 1 筆 ex 09-14 事件的 09-14——該筆沒改變任何分數）。
**影響**：09-15 **876／5,841 列**（870 檔）不同，幾乎全是上爻（12 筆事件 → 大盤二爻 → 全體上爻），另 3675／5426／6924 二爻本身變；
09-16 只有 8077 三列 7 格（二爻 3 格＋衍生的內卦分 2 格、基礎分 2 格）≤4.3e-14；`cross.json` 差 13 個歷史項（`market_line2` tpex|short、四檔 `stock_line2`）。被覆蓋版本：
09-15＝`3838ec6`（第一次覆蓋）、09-16＝`11168f0`（今晚每日班）。**必須在 09-17 22:30 那班前合併**，否則再從污染鏈續算。

**結構性結論**：③「晚到不回算」現在有了第一個實例與一套可重複的處置（重算工具＋接算腳本），但仍是手動；自動回捲設計另案。

### 7.6.5 ⑦ 池快照差（2026-09-27 使用者裁定乙案，PR-5c）

**起因**：參考路徑的池是 Hetzner **回補當時**抓的那一份 `raw_stock_info` 快照（`feed.load_pool` 讀整表，`src/iching/feed.py:84-93`；
`replay_io.ReplaySource.pool` 亦同，`replay_io.py:89`），且回補期間**刻意凍結**——`scripts/backfill_hetzner.py:31` 明寫「回補期間不得裸
`run --force` 重抓 stock_info；要刷新走 `refresh-info`」（2026-10-01 前寫「不得 `--force` 重抓」），`info_ids_conflict()`（`:227-237`）在名單指紋不同時直接中止，per_stock 鍵以 `universe.db` 個股池為基準
（`src/iching/plan.py:139-150`）。每日班的池則每天由 TaiwanStockInfo 刷新（`daily_pipeline.update_pool`）。快照日之後才入池的檔，
參考池**結構上不可能有**；每日班有它，兩側廣度母體自其入池日起不同，而且**無限期**（母體是當日集合、新檔每日都在，不像 §7.7 的
①連帶 5 個交易日就滾出）——第二輪 D-3 若不先歸類，09-16 起每一日都會是一片④。乙案＝只在 `scripts/parity_check.py` 歸類、不改產品。

**三檔事實表**（`fb825f5` 實查：`data/pool.json` 轉換表＋480 份 `runs/collect` 首見／有效收盤；Hetzner 快照本身未見，S_ref 由回補日反推）：

| 代號 | 名稱／產業 | `pool.json` 轉換表 | repo 包首見 F₀ | 首個有效收盤 F | E_pit | E_eff＝max(E_pit,F) | 備註 |
|---|---|---|---|---|---|---|---|
| 2938 | 床的世界／居家生活類 | `emerging → tpex @2026-09-16` | 2026-09-15 | 2026-09-15 | 2026-09-16 | 2026-09-16 | 首見早於生效日＝靜態池收列（`collect.stocks_from_rows` 以池名單收列，興櫃段也收）|
| 7856 | 漢測／半導體業 | `emerging → tpex @2026-09-22` | 2026-09-15 | 2026-09-15 | 2026-09-22 | 2026-09-22 | 09-22 當日**無有效收盤**（`is_traded_row` 假）→ 第一個 ⑦ 日是 09-23 |
| 7812 | 稜研科技*-創／通信網路業 | `emerging → twse @2026-09-23` | 2026-09-15 | 2026-09-15 | 2026-09-23 | 2026-09-23 | 快照 3 列同 `date`（`same_date_multi`），最新列 twse |

三檔是否真的成 ⑦ 取決於 Hetzner 快照的 S_ref：回補於 09-11 前後抓的快照若已含 2938 的 tpex 列，⑦ 對它自動不套用（`E_eff ≤ S_ref`
→「⑦未計」、照舊①／④）。**S_ref 的語意假設**＝參考池各檔 `date` 最大值＝快照最後觀測日（`universe.pool_from_info` 取該檔最新列，
`src/iching/universe.py:139-146`）。`replay_meta` 只記 `pool_semantics="pit-1"`（`run_common.py:30`）、沒有池指紋，這是唯一可得的時點。

**定義（`scripts/parity_check.py` `compare_pools`／`pool_day`）**
- **檔級**：sid ∈ repo 池 − 參考池。E_pit＝repo PIT 池第一個 twse／tpex 段的生效日（`first_listed_date`；首段生效日 None＝資料起點），
  F＝repo 原料包首個有效收盤日，E_eff＝max(E_pit, F)。**E_eff > S_ref 才成 ⑦**（`PoolGap.counted`）；E_eff ≤ S_ref → `pool_gap_rejected`
  （「⑦未計」：快照本應有它、不是快照太舊能解釋的），照舊①／④。出池側（參考池有、repo 池沒有）`ref_only_pool` 只印計數、**本版不連帶**。
- **日級** `pool_ok(T)`，缺一不可：P_T＝{⑦ 檔: T 日 repo 池 `listed` ∧ T 是其有效收盤日 ∧ 其市場當日有指數（`diag.index_missing`）} 非空；
  每檔在原料包比對裡是「只在 repo」；參考有 diag；**diag 算術**（`src/iching/replay_step.py:123-132,160-163`）：`n_stocks` 差＝|P_T|、
  `n_stock_rows` 差＝|P_T|×len(HORIZONS)、**`n_in_pool` 相等**、其餘 diag 欄相等（`n_stock_any_unknown` 可不同——⑦ 檔自己的列可能 unknown）。
  `n_in_pool` 要求相等是刻意的：⑦ 檔一進排名池，`P_cs` 的母體（`scan.py:529-531`）就變、他檔 overheated 會動，那一日整個不吸收（保守）。
- **⑦ 檔不進 entrants**（§7.7 第 4 點加註）：它們的原料包首見日是靜態池收列的日子、早於 PIT 生效日，拿它當 E 會把 E 前整段區間錯標成
  「①連帶」、把真④蓋掉（真實 480 份包上三檔首見 09-15，區間從 09-01 起會整段錯標）。

**範圍（允許欄，模組常數 `POOL_MKT_ALLOWED`／`POOL_STK_ALLOWED_ANY`／`POOL_STK_ALLOWED_IND`，依據寫在常數上方註解）**
- 大盤列（受影響市場）：摘要欄 ∪ `line_2*`（廣度四族，`score/market.py:184-189`）∪ `line_3*`（famB `up_amount_ratio`，`:245`）。
  `line_1`／`4`／`5`／`6` 的輸入是指數／期貨／VIX／美股／匯率（`replay_state.py:341-347`），與個股母體無關。**欄集合按 market 分**
  （從 `diff_rows` 的 (market, stock_id) 重算，不用跨市場合併的 `diff_cols`）。
- 個股列（受影響市場）：摘要欄 ∪ `line_6*`（famA `market_direction` 同市場全部，`score/stock.py:678`；famB 產業相對／產業站上 MA20，
  `:682-683`）；與 ⑦ 檔**同 (市場, 產業)** 再加 `line_3*`（famB `excess_vs_industry`，`:374-376`；母體 `scan.py:465-486,511-522`）。
- 摘要欄以 `scores_io.flatten_row` 寫出的列鍵為準：`base_score`／`calibrated`／`coverage`／`flags`／`floor_applied`／`hexagram_name(_provisional)`／
  `king_wen(_provisional)`／`lines_formal`／`lines_provisional`／`line_states`／`streaks`／`inner_trigram_score`／`outer_trigram_score`。
- **仍④（附理由）**：(a) 未受影響市場的任何列（真實資料 09-16～09-22 twse 整側須逐位相同）；(b) 允許欄以外的欄；(c) 非 ⑦ 檔只在一側的列；
  (d) diag 算術不成立的整日（含 ⑦ 檔進排名池）；(e) T < E_eff（P_T 的定義排除）。歸類順序：⑦（放①之前）→ ①②③ → ⑤⑥ → **⑦連帶** →
  ⑤⑥連帶 → ④；diag 差異在 pool_ok 日歸 ⑦連帶。

**盲區（乙案的代價，寫明白）**：⑦ 出現後兩側母體無限期不同，受影響市場的大盤 `line_2`／`line_3`／摘要欄、同市場個股 `line_6`、同產業
`line_3`、以及 diag 三欄上的**真 bug 會被吸收**（合成世界案例 2(e)：改 6488 `base_score` 仍 ⑦連帶 rc 0）；同日另有 ③ 時，③ 檔自己歸③、
其餘列照樣 ⑦連帶，③ 經母體傳導的部分也被吸收。報告每輪印「⑦連帶 吸收：N 列；欄集合 …」讓它看得見。**⑦ 出現即應排程參考端刷新
`stock_info` 快照＋重播**（刷新後 S_ref 前進、⑦ 自動歸零，這是唯一的解除條件；正式路徑＝下方「解除序列（A 段）」，2026-10-01 R2；2026-10-07～09 以 v2 執行完畢）。
乙案**不改善產品正確性**——每日班與 Hetzner 哪一側的母體才對，是 P3 PIT 池的問題，不在本 PR。

**解除序列（A 段 v2；2026-10-07～09 實際執行序列）**——v1（下方沿革）寫於 prereg-v2 換版之前，以 v1 指紋快照局部重播，換版後不可行，
改為「刷新快照 → 全史重建 → 對帳」。以下逐步記**實際貼過的步驟與結果**（Hetzner `/root/projects/taiwan-stock-iching`，時間 UTC；數字取自主對話執行紀錄
＝使用者實跑截圖／貼文，結果與發現的完整登錄見 §7.6.7「刷新輪（refresh-info 後）結果登錄」）；刷新命令本身的語意與 rc 見 `docs/BACKFILL-RUNBOOK.md` 4.7。
- **A0 前置、備份與磁碟處置**（10-07 14:41–14:59）：工作樹乾淨、無跑批；`cache/scores.db.state.json` `2026-10-06 {'params_sha':'cb3f2d905846','window':320}`；
  磁碟 Avail 4.0G → 磁碟處置使用者選 B：**刪 `cache/scores_pre68.db`**（sha256 `123700e3…cdb6c`，與 `docs/P3-CALIBRATION.md:2750` 相同）與
  **`cache/scores_t717_before.db`**（sha256 `c474406d64f6d2ae9d949d3cee2b0368dfab1e2081c4e196337473eb02190178`，連同其 `.state.json`／wal／shm），
  刪前 sha 記於 `cache/logs/deleted-backups.sha256`，刪後 Avail 9.0G；`scores.db` 先 `PRAGMA wal_checkpoint(TRUNCATE)`（回 `(0,0,0)`、`scores.db-wal` 消失）
  再 `cp` 為 `cache/scores_prereg_v2_pre-refresh.db`（兩份 sha256 皆 `0f1088bd3cb9c3378fa87dc05e74d1ccbd24de39db32343eb16abf3004eaf963`）；
  刷新前池匯出 `cache/pool_before_refresh.json`（2139 檔、S_ref 2026-09-11）。
- **A1 `python3 scripts/backfill_hetzner.py refresh-info`**（10-07 15:01:55–15:01:58；前後各一次 `--dry-run`）：rc=0；`raw_stock_info` 4,321 → 4,332 列、
  代號 3,112 → 3,117、指紋 `1a39fe14cf4c` → `4b4529fcc8a5`、S_ref 2026-09-11 → **2026-10-07**；新增代號 5 檔 6660／7947／7949／7950／7951（皆不在池）、
  移除 0；restamped 5 個資料集（price_daily／inst_buysell／margin／shareholding／short_sale_balance）；FinMind 1 次；第二次 dry-run 五資料集一致、指紋＝新值。
  池比對（刷新前後 `load_pool` 匯出 diff）：刷新後池 2143、added＝2938（tpex，生效 09-16）／6604（tpex，10-06）／7812（twse，09-23）／7856（tpex，09-22）
  ——四檔刷新前已以非池 type 在 info 內、不在新增代號裡——removed 0、industry／轉換表 changed 0。
- **A2 日曆**：`git status --short --untracked-files=no` 兩次皆空（`refresh-info` 不寫日曆），無事可做。
- **A3 四檔 per_stock 補抓**（`dividend_result`／`financial_statements` 走 per_stock；主對話給出、使用者照貼並回傳 run 摘要的指令）：
  `python3 scripts/backfill_hetzner.py run --dataset dividend_result financial_statements --data-end 2026-10-06 --strategy dividend_result=per_stock financial_statements=per_stock --progress-every 50 2>&1 | tee -a cache/logs/run-newsids-$(date -u +%Y%m%d).out; echo rc=${PIPESTATUS[0]}; git checkout -- data/calendar_tpe.json data/calendar_us.json; git status --short --untracked-files=no`
  事前先以同參數跑 `plan`：兩資料集各 2,143 鍵、合計 4,286（＝2×2,143）、延伸塊 4,286／新增塊 0——**計畫數不等於待抓數**：`cmd_plan`（`scripts/backfill_hetzner.py:402-432`）只依
  鍵網格計數、**不讀 coverage**（規劃當時「計畫≈8」是錯的前提）；改以唯讀 coverage 查詢確認：兩資料集迄 10-06 各已涵蓋 2,139、四檔皆無 → 預期待補 8。
  `run`（15:16）rc=0：stock_info 計畫 1 跳過 1（未重抓、快照未被弄回舊的）、dividend_result 跳過 2,139／empty 4、financial_statements 跳過 2,139／ok 4，FinMind 8 次，`git status` 空。
  範圍外觀察：empty 鍵延伸時舊迄日鍵未被取代、逐輪累積（dividend_result 每組 288、financial_statements 每組 88），不影響本序列，另記待查。
- **A4／A5 全史重建**：`tmux new -d -s replay 'cd /root/projects/taiwan-stock-iching && HETZNER_REPLAY_SCAN=1 bash scripts/hetzner_replay.sh; …'`
  （環境變數寫在命令字串內；`HETZNER_REPLAY_SCAN=1` 使 `scripts/hetzner_replay.sh:84-85` 先跑 `scan_features --rebuild` 再 `replay_scores --rebuild`）。
  起跑 2026-10-07T15:18:49Z，腳本同步 main 2875339 → `761abae` 後以新版重新執行（15:18:53Z）；scan 用刷新後池 2143 檔、除權息 1927 檔、起點 2020-01-02，
  ≈15:27 完成；重播 ≈15:27 起、2026-10-08 02:58 log 末行 `== replay exit 0`（≈11.5 h）。完成判讀：MARK 已刪；state `2026-10-06`／`cb3f2d905846`／320；
  `replay_day` 新庫＝備份＝1,642 日（2020-01-02～2026-10-06）；`versions` 只有兩筆 v2（twse `3.4b5db7fc6f6d`／tpex `3.15407a6adb13`）。
  重播期間 `scores.db-wal` 撐大到 2,738,201,472 bytes（≈2.74 GB；推測為 `clear()` 的 DELETE 所致、未查證），完成後 wal／shm 消失、Avail 6.6G。
- **A5b 刷新前後逐列比對**（只讀，`scripts/diff_scores.py` 的 `diff_day` 逐日比新 `scores.db` 與 `scores_prereg_v2_pre-refresh.db`；
  輸出 `cache/logs/refresh-A5b.out`（10-09 03:16:40Z rc=0）與欄別分布 `cache/logs/refresh-A5b2.out`（03:48Z））：共同 1,642 日中 **1,498 日有差**、
  141,877 列、1,978 檔，首差 2020-08-10、末差 2026-10-06——結果與成因見 §7.6.7 刷新輪登錄。
- **A6 parity 10-05～10-06**（手動 `parity_check`，**不用 round 腳本**以免 `push -f` 蓋掉 `hetzner/parity-2026-10-06` `2d0dcdd`；檔名與分支帶 `-refresh`）：
  `python3 scripts/parity_check.py --cache-dir cache --repo . --from 2026-10-05 --to 2026-10-06 --show 50 --dump runs/parity/2026-10-05_2026-10-06-refresh.diff.jsonl.gz`
  ＋tee 到同名 `.txt` → commit 推 `hetzner/parity-2026-10-06-refresh`＝`c7ba6c1`（2026-10-09T02:41:28Z，rc=0）；`hetzner/parity-2026-10-06` 仍為 `2d0dcdd`。
  txt 已原樣拷入 main（裁定 #73 登錄 commit），gz 留分支。
- **v1 版本沿革（2026-10-01 R2，已被取代、未執行）**：A1 `refresh-info` → A2 日曆 → A3 `scan_features --rebuild` → A4 以 `87c5691` 的 `cross.json`
  （`last_date` 2026-09-14、`params_sha` 8ca174ee8bc7、window 320）為種子 → A5 `replay_scores --from 2026-09-15 --to <最新> --state cache/state_0914.json`
  **局部重播**（中斷不得 `--resume`）→ A6 parity 兩視窗（09-15～09-23 round 腳本 `HETZNER_ROUND_SKIP_BACKFILL=1`；09-24～09-30 手動推
  `hetzner/parity-2026-09-30-refresh`、不得蓋 `a7a8da1`）。取代理由：prereg-v2（`cb3f2d905846`，PR-C #105）後 `87c5691` 是 v1 指紋快照，
  `replay_scores` 的快照守門（`src/iching/run_common.py:52` `check_snapshot_meta`）會拒；v2 沒有 09-14 的快照（repo 上最早的 v2 快照是 `cffb1af` 的
  `cross.json`，`last_date` 2026-10-02），`--from` 又強制要前一交易日快照（`scripts/replay_scores.py:169`）→ 改全史 `--rebuild`。v1 的 A1～A6 步驟標籤由 v2 沿用。
- **預期（v1 時寫，2026-10-01）**：⑦＝0（S_ref 前進到刷新日，2938／7812／7856 的 E_eff ≤ S_ref、不再成 ⑦）；三檔改歸 ①（入池未滿 320 交易日）；可能 ⑥ +3
  （三檔的 per_stock 鍵在參考側缺——原回補時它們不在池、per_stock 鍵以池為基準，要等下一輪 round 的 `--data-end` 延伸才補；**推測、未實跑**）；
  09-24 含 us SOX 修訂葉仍不可歸類（上游修訂型，rc 3 登錄即可，例行化規格第 4 條）。**真④候選先看 diff 是否越出舊「⑦連帶 吸收欄集合」**
  （§7.6.7 兩輪報告原文：`__MARKET__` 4／5 欄＋stock 6 欄）：越出＝原本就不在盲區裡、是新 bug；沒越出＝盲區解除後露出來的、逐筆看歸因。
  - **更正（2026-10-09，刷新輪實跑後；以上「預期」為 v1 時代所寫）**：
    ①**不是只有 ≥09-16 的參考分數會變**：A1 池比對 removed／changed 皆 0 時曾據此推論「全史不變」，A5b 實測共同 1,642 日中 **1,498 日**有差、**141,877 列**、
    首差 **2020-08-10**——全史都變；②**⑥ 方向相反**：預期是參考側缺新入池檔的 per_stock 基本面，A3 補抓後實際是**repo 側缺**（四新股 `fundamentals.eps_ly`
    參考有值、repo `None`，⑥ 8 (日,檔)／4 檔）；③差異的成因不只池快照，另有三個刷新前就存在的來源——**A** repo 側 09-01～10-02 原料包缺新入池三檔成交列、
    **B** 產業營收中位數非 PIT、**C** 特徵庫增量掃描不回補晚到除權係數（事實、證據與已驗證／推測之分見 §7.6.7 刷新輪登錄；處置見裁定 #73，`docs/P3-KICKOFF.md` §5c）。
    ⑦＝0 與「新入池檔改歸 ①」成立（10-06 ①15，含四新股與短歷史股）；10-05 整日被 ①連帶（1,955）吸收、10-06 其餘差異被 ⑤⑥連帶（1,934）吸收。

**已知限制（實查後補，設計未列）**：`market_flags` 的 `F-分歧` 讀**另一市場**的基本狀態（`score/market.py:580` `flag_divergence(inp.own_state,
inp.other_market_state, …)`），⑦ 檔翻動 tpex 二爻正式態時 twse 大盤列的 `flags` 可能跟著變——依 (a) 仍計④（假警報、不是假通過），
④理由會附「只差 flags——可能是 F-分歧 跨市場連帶」提示；合成世界未觸發，故未放寬。

**rc**：`_rc` 條件不變——⑦／⑦連帶不計④，只有真④ rc 1；⑦ 與市場層（rc 3）並存時仍以優先序 2 > 1 > 3 > 0。`--dump` 多 `kind="pool_gap"`
（`date`＝E_eff、`a`＝S_ref、`b`＝E_eff、`col`＝市場/產業；不計的 class 標「⑦未計」）。

**驗收（PR-5c，`tests/test_parity_check.py`，既有 13 支不動）**：`world_gap`＝參考快照日改 DAYS[K]、W（tpex 光電業）原料表有而快照沒有、
每日班自 K+2 起看到 W（emerging→tpex 生效 DAYS[K+4]）。案例 1 正向（⑦／⑦連帶／diag 算術／twse 側零差異／T<E 無差異／dump）、
2 不洗白（未受影響市場、禁欄 ×2、算術不成立、盲區紀錄）、3 回歸（既有世界 ⑦ 0）、4 快照不較舊 → ⑦未計。六項突變各自實測轉紅：
拿掉 E_eff>S_ref → 案例 4；拿掉算術 → 2(d)；拿掉禁欄 → 2(b)（-x 先停在 (b)，(c) 同型）；拿掉市場限制 → 2(a)；拿掉 P_T 非空 → **案例 1**
（T<E 的日子 pool_ok 誤為真；設計原預期由案例 3 捕，實測案例 3 不紅——沒有 ⑦ 檔時 `pool_day` 根本不會被呼叫、M_T 為空亦擋住市場檢查）；
拿掉 entrants 排除 → 2(a) 的 T<首見日變體（改 2330 一格被「①連帶」蓋掉）。

### 7.6.6 D-3 第二輪（2026-09-27）rc=3：官方月表未滿月未重抓（PR-5d）

> **狀態（2026-09-28）**：本節記的是第二輪**第一次**實跑（rc=3，官方月表未滿月）與 PR-5d 修法；已依下方「重跑程序」重跑，結果 09-15～09-23 ④＝0、09-24 rc=3（us 聯集 1 處），結案見 §7.6.7 與 §7.6.2「結案登錄」。**`14163ce` 已被同名分支 `hetzner/parity-2026-09-24` 的重跑 commit `a932f75` 覆寫、不在任何 ref**（2026-09-28 `git branch -a --contains 14163ce` 與 `git for-each-ref --contains` 皆空；物件本身在本機物件庫仍可 `cat-file`，但無 ref 保護、隨時可能被 gc），它的報告只存於本節文字。下方 D4 三條「另案記錄、不做」已隨凍結登錄為 `docs/pre-registration.md` §0 的「已知缺陷／下一版候選」（使用者裁定③）。

**結果摘要**（`hetzner/parity-2026-09-24` `14163ce`，`runs/parity/2026-09-15_2026-09-24.txt`，HEAD `173ab55`）：比對 8 日
（09-15～09-24）**rc=3**——8 日全部「原料包 市場層 official 不同」，每日只印一葉 `official.tpex.amount_k: 參考=null repo=…`；
分數 46,779 列不同全部「市場層原料不同而未歸類」（8 日）、①～⑦ 皆 0。**⑦ 3 檔如 §7.6.5 預期**（2938／7812／7856：真 S_ref＝**2026-09-11**，
E_eff 09-16／09-23／09-22 皆晚於快照日，池快照行可見；同三檔在原料包逐日「只在 repo」）；**⑥ 40 (日,檔)／5 檔／8 日**（基本面 as-of 差、
產業中位數不同 0）；`us`／`fx` 聯集相同；diag 自 09-16 起 `n_stock_any_unknown`／`n_stock_rows` 不同（⑦ 檔進表的算術，本輪因市場層
擋在前面未走到 ⑦ 歸類）。**這一輪對「兩路分數是否逐位相同」零資訊量**：市場層一不同整日不歸類，先修原料再重跑。

**根因鏈**（診斷員實查、主對話核對；行號依改前 `173ab55`）：
1. `official_month` 的 coverage 鍵是 `YYYYMM`、**不帶迄日**（`src/iching/plan.py:132-134`）。第一輪 09-15 回補時 `202609` 首抓，
   TWSE FMTQIK／TPEx tradingIndex 月表當時只含到 09-14。
2. 第二輪（`--from 2026-09-15 --to 2026-09-24 --data-end 2026-09-24`）同鍵已在 coverage → 被 `covered` 跳過
   （`scripts/backfill_hetzner.py:538-539`）；`key_is_partial_block` 對無 `~` 的鍵一律 False（`plan.py:158-159`），月表的「未滿月」從未被處理。
   `key_shifts` 對 official_month 只會標**新月份**為純新增塊（`plan.py:189-190`），同月不會重抓。
3. 參考側 `replay_io._official`（`replay_io.py:338-356`）依 T 所在月取 `body` 解析 → 09-15 之後的日期不在表裡 → `collect.official_day`
   （`src/iching/collect.py:130-146`）回 `amount_k=None`。**twse 亦缺**（由分數反推：twse 大盤 line_3／line_4／base_score 參考側全 None），
   報告只印**第一個**不同的葉（`scripts/parity_check.py:194-213` `_diff_leaf`／`_first_diff_field`，鍵排序 `"tpex" < "twse"`）所以只看到 tpex。
4. 下游：`replay_state.py:341-347` 把 `amount_k` 缺值轉 NaN 推進市場矩陣 → `score/market.py:67-71` `_arr` 之後的指標算成 NaN
   而不是 Missing → 個股上爻族 A `market_direction` NaN → 寫入 sqlite 讀回 None。
5. 兩路的端點／參數／解析**同源**（`daily_fetch.py:213-231`、`backfill_hetzner.py:444-456`、`collect.py:122-146`、`twse.OFFICIAL_PARAMS`），
   只差**抓取時點**：每日班每天解析當月一次（月表隨日長）、回補層只在鍵首抓那一刻抓一次。

**修法（本 PR，三處＋文件）**
- **D1 回補層**（`src/iching/plan.py:154-173` `key_is_partial_block(spec, key, grid_end=None)`；`scripts/backfill_hetzner.py:544-557`）：
  `YYYYMM` 鍵給 `grid_end`（＝`P.grid_end_for(spec, data_end)`，即本次鍵網格迄日）時，`grid_end` 早於該月自然月末即「未滿月」；
  `official_month` 策略下未滿月的鍵**即使 covered 仍放回 pending 重抓**（每月至多多 1 個請求；log「未滿月重抓：202609（網格迄日 … 早於月末…）」，
  run 摘要列多 `未滿月重抓=N`、stats `refetch_month`）。鍵不變，`Store.record_success` 先 `DELETE … WHERE cov_key=?` 再插新列
  （`src/iching/store.py:225`）→ 重抓冪等、列不累積；重抓失敗（bad_stat）進 failures、舊 ok 列與 coverage 原封不動。
  **不給 `grid_end` 時 `YYYYMM` 一律 False、不帶 `--data-end` 時 grid_end＝`DATA_END`＝`2026-08-31`（月末）→ `202608` 滿月**，
  行為與改前逐字相同（`tests/test_backfill_offline.py` 既有測試不動；`_KEYS_SNAPSHOT_SHA` 鍵網格不變）。
  測試：`test_key_is_partial_block_official_month_needs_grid_end`（純函式）、`test_official_month_unfinished_month_is_refetched`
  （① grid_end 09-24 → 第二趟 202609 仍 pending、同鍵取代 1 列、第三趟冪等、grid_end 09-30 → 滿月跳過、失敗不動舊列、`--force`、tpex 同套）、
  `test_official_month_without_data_end_is_unchanged`（③）、`test_cmd_run_summary_prints_unfinished_month_refetch`（摘要列）。
  突變「拿掉 `unfinished_months` 判斷」→ ① 紅（第二趟 skipped=2／ok=0）。
- **D2 對帳報告**（`scripts/parity_check.py:204-247` `_diff_leaves`／`_leaf_line`／`_key_diff_summary`，`:461-463`，`DayResult.key_leaves`，
  `report_day`／`report_summary`＋`market_leaf_days`）：市場層鍵（`index`／`official`／`futures`／`total_margin`／`vix`／`foreign_net_oi`／
  `schema`／`band`／`tpe_date`）改**列出全部不同的葉**，每葉標種類——`參考側缺值（null）／repo 有值`、`repo 側缺值（null）／參考有值`、
  `只在 repo（參考缺鍵）`、`只在參考（repo 缺鍵）`、`兩側值不同`；一葉時摘要行＝該葉（舊格式＋標籤），多葉時摘要行「N 葉不同（各種類計數）：
  路徑…」再逐葉縮排列印；總結多一行「市場層葉差異（葉 × 種類 → 日數）」。**rc 仍 3、歸類邏輯不變**（`market_layer_since`／`_rc` 未動）；
  `stocks` 逐檔與 ⑥ 仍只印第一葉。測試：`test_market_key_lists_all_leaves_and_marks_ref_null`（純函式：twse＋tpex 的 `amount_k` 參考側 null
  → 兩葉都在、標「參考側缺值」；兩側值不同／缺鍵／NaN→null／純量鍵）、`test_official_amount_missing_on_ref_side_reports_both_markets`
  （合成世界：參考側 twse 月表只含到 T−1、tpex 本就不建而 repo 給值 → 同日兩葉、rc 3、`market_leaf_days` 兩葉各 1 日）。
- **D3 round 腳本**（`scripts/hetzner_round.sh` 檔頭註解＋第 3 步）：可選環境變數 `HETZNER_ROUND_REPLAY_STATE=<快照路徑>`——設了就以
  `replay_scores.py --from $FROM --to $TO --state <路徑> --window $WINDOW` 取代 `--resume`；未設時逐字不變。用途＝「參考分數已寫入但須重算」：
  `--resume` 只從快照 `last_date` 之後續跑（`scripts/replay_scores.py:147-164`），不會回頭重算 09-15～09-24；`--from --state` 路徑
  （`:165-175`）核「快照 last_date＝FROM 前一交易日」後從 FROM 起逐日 `write_day`，**同一 (data_version, date) 整日取代**
  （`src/iching/scores_io.py:331-333`）→ 冪等、[FROM..TO] 以外的日子不動；跑完 `cache/scores.db.state.json` 停在 TO（輸入快照不被覆寫）。
  **快照格式查證**：`scripts/export_seed.py:88-128` 讀 `cache/scores.db.state.json`（`load_state`）→ `cross.meta = {**meta, "data_version": dv}`
  → `save_state(out/data/state/cross.json)`，即 `CrossDayState.to_json()` **原樣**寫出（只多 `meta.data_version`，而 `check_snapshot_meta`
  只核 `window`／`params_sha`，`src/iching/run_common.py:52-60`）。本機靜態檢查 `git show 87c5691:data/state/cross.json`（sha256 `7c205d73…`）：
  `schema 1`、`last_date=2026-09-14`、`meta={data_version fm-20260911-01, params_sha 8ca174ee8bc7, window 320}`；`from_json→to_json`
  逐位元相同（2,856,270 bytes）；以現行碼 `build_params`＋`build_params_payload(mv, 320, cross.adv, fundamentals=True)` 重算指紋＝
  `8ca174ee8bc7`（model_version twse `p2-score-engine-2.01697576a7b0`／tpex `p2-score-engine-2.83b5c5dfdb23`），`check_snapshot_meta` PASS，
  反例（window 321、錯指紋）被擋。**驗不到的**：`last_date` 是否＝Hetzner `features.db` 上 09-15 的前一交易日（`replay_scores.py:170-172`，
  需原料 DB）、`cross.adv` 內容是否與 Hetzner 當時的 ADV 視窗一致（快照本身就是那份狀態，只能靠指紋間接證）；Hetzner 實跑時由守門判。
  **可直接當 `--state` 用的結論成立**：格式原樣、三個守門欄位齊。

**重跑程序（Hetzner，使用者貼；先 `git pull --ff-only` 拿到本 PR）**
```bash
git show 87c5691:data/state/cross.json > cache/state_0914.json      # 09-14 快照（last_date 2026-09-14，params_sha 8ca174ee8bc7，window 320）
HETZNER_ROUND_REPLAY_STATE=cache/state_0914.json bash scripts/hetzner_round.sh 2026-09-15 2026-09-24
```
- 第 1 步回補：`202609` 兩把（twse_fmtqik／tpex_trading_index）被判未滿月、自動重抓（log「未滿月重抓」）；其餘鍵照舊 covered 跳過。
  **不需 `--force`**（未滿月鍵已由回補層放回 pending；`--force` 會把 [FROM..TO] 全部鍵重抓）。
- 第 3 步：指定快照重播覆寫 09-15～09-24 參考分數。**不需 `--rebuild`**（12.6h 全量）：09-14 之前的分數與快照都沒錯，只有月表補齊後
  這 8 日要重算；`write_day` 整日取代，同一鍵重跑無害。
- 第 4 步報告預期：`official` 不再出現；若仍有市場層差異，新報告會列全部葉並標種類。⑦ 3 檔（連帶）與 ⑥ 5 檔照 §7.6.5／§7.6.3 歸類；
  出現真④才是 bug。**通過條件仍是 §7.6.2**。
- 第一輪（09-01～09-14）不受影響：`202609` 首抓時 09-01～09-14 的列本來就在。

**D4 另案記錄、不做（待裁定，附 `檔案:行號`，依 `173ab55`）**
1. 市場層指標遇 T 日 NaN 應回 Missing 而不是 NaN：`replay_state.py:341-347` 缺值以 `_f`→NaN 入矩陣；`score/market.py:67-71` `_arr`
   只擋 None／空陣列，`score/indicators.py:24-30` `sma_at` 對含 NaN 的視窗照算（`np.mean` 傳染 NaN）→ 個股上爻族 A `market_direction` NaN
   → sqlite 讀回 None，與「Missing」語意不可分。要改在 `market.py` 的取值處或 `indicators`，屬計分引擎行為變更（指紋不變但輸出變），
   需先看它會不會改動既有 parity／校準報告。
2. 每日班有 `CORE_REQUIRED` 守門（`daily_fetch.py:54-56`、`:231` `need("official_amount:<m>", …)`，缺 amount 整日中止），
   **重播路徑沒有**——`replay_io` 只把缺表記 `missing_tables`、解析失敗記 `official_errors`，「表在、該日不在」什麼都不記，
   本輪 8 日就是這樣靜默算完的。可在 `replay_scores` 加同型守門（缺 CORE 欄的日子拒寫或至少 WARNING 計數）。
3. `replay_io._body` 取 `rows[-1]` 無 `ORDER BY`（`replay_io.py:329-334`）：同 (data_version, date／month) 多列時取哪一列依 sqlite 掃描序，
   非確定；現行 `record_success` 同鍵先刪後插，一鍵一列，但 official（日鍵）與 official_month（月鍵）若日後同表混鍵就會踩到。

**驗收（PR-5d）**：全套 pytest 綠；D1 突變實測；`tblcheck` 兩份 docs 0；`bash -n scripts/hetzner_round.sh`；D3 的快照格式查證由驗收者複核；
`git diff --stat` 只含 `src/iching/plan.py`、`scripts/backfill_hetzner.py`、`scripts/parity_check.py`、`scripts/hetzner_round.sh`、
兩份測試、本檔與 `docs/P3-CALIBRATION.md`；CANON 不碰；不 push。

### 7.6.7 D-3 第二輪重跑結果與結案（2026-09-28）

**報告綁定**：分支 `hetzner/parity-2026-09-24`，commit **`a932f75`**（父 **`4197f82`**＝PR-5d 合併 commit，即重跑時 Hetzner 上的碼；
commit 時間 2026-09-28T01:55:46Z）。兩個檔：`runs/parity/2026-09-15_2026-09-24.txt`（483 行、46,702 bytes，**txt blob
`d5bbdf47019410b0f816abf5c2c013d973755bf7`**）與 `runs/parity/2026-09-15_2026-09-24.diff.jsonl.gz`（2,475,791 bytes，**gz blob
`390bc7cd3bc251d0ddb98dcfe1b9a0144efed74b`**，解壓 **132,888 列** JSON Lines）。報告首行：
`data_version=fm-20260911-01 params_sha=8ca174ee8bc7 window=320 比對 8 日（2026-09-15～2026-09-24）；repo 原料包 480 份（區間內 8 份）、參考交易日 8 日`；
末行：`parity rc=3  HEAD=4197f82  at=2026-09-28T01:55:46Z`。
**txt 已原樣拷入 main `runs/parity/`（本 PR，`git hash-object` 與上列 blob 相同）；gz 不進 main**——第一輪 `eaf5aea` 的 txt 同批拷入
（blob `73ee1578b421abd57dda73ebebadf4abbe1a7c4d`），其 gz blob `f304470c92bd21d55ff73f3f2914ae1688f36587`（4,127,243 bytes、210,223 列）。
**`hetzner/parity-2026-09-14`／`hetzner/parity-2026-09-24` 兩支分支不得刪除**：差異明細 gz 的唯一副本在那裡。
兩路的來源：repo 側＝PR-5b 第五次重算覆蓋（§7.8.5，合成種子 `14cc488`＝`87c5691` 樹去掉 8 份包，走 `daily_core` 原料包路徑）；
參考側＝Hetzner 以 `87c5691` 的 `cross.json` 為 `--state` 從 09-15 起重播（§7.6.6 重跑程序）。

**逐日歸類表**（逐格抄自報告第 2／54／106／158／210／262／314／366 行；④ 加粗）：

| 日期 | 原料包 stocks 不同 | 分數共同列 | 不同列 | diag | ① | ② | ③ | ④ | ⑤ | ⑥ | ⑦ | ⑤⑥連帶 | ⑦連帶 | 基本面 as-of 不同／產業中位數不同 |
|---|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---|---|---|
| 09-15 | 3 檔 | 5,841 | 2,952 | 相同 | 13 | 0 | 0 | **0** | 2 | 2 | 0 | 1929（⑤2＋⑥5 檔傳導） | — | 5 檔／0 產業 |
| 09-16 | 3 檔 | 5,841 | 5,844 | 不同 `n_stock_any_unknown`／`n_stock_rows`／`n_stocks` | 13 | 0 | 0 | **0** | 2 | 2 | 1 | 1061（⑤2＋⑥5 檔傳導） | 869（⑦ 1 檔傳導） | 5 檔／0 產業 |
| 09-17 | 3 檔 | 5,835 | 5,838 | 不同（同上三欄） | 13 | 0 | 0 | **0** | 2 | 2 | 1 | 1066（⑤2＋⑥5 檔傳導） | 862（⑦ 1 檔傳導） | 5 檔／0 產業 |
| 09-18 | 3 檔 | 5,838 | 5,841 | 不同（同上三欄） | 13 | 0 | 0 | **0** | 2 | 2 | 1 | 1066（⑤2＋⑥5 檔傳導） | 863（⑦ 1 檔傳導） | 5 檔／0 產業 |
| 09-21 | 3 檔 | 5,871 | 5,874 | 不同（同上三欄） | 13 | 0 | 0 | **0** | 2 | 2 | 1 | 1070（⑤2＋⑥5 檔傳導） | 870（⑦ 1 檔傳導） | 5 檔／0 產業 |
| 09-22 | 2 檔 | 5,853 | 5,856 | 不同（同上三欄） | 13 | 0 | 0 | **0** | 2 | 2 | 1 | 1068（⑤2＋⑥5 檔傳導） | 866（⑦ 1 檔傳導） | 5 檔／0 產業 |
| 09-23 | 3 檔 | 5,835 | 5,844 | 不同（同上三欄） | 13 | 0 | 0 | **0** | 2 | 2 | 3 | 85（⑤2＋⑥5 檔傳導） | 1843（⑦ 3 檔傳導） | 5 檔／0 產業 |
| 09-24 | 3 檔 | 5,832 | 5,841 | 不同（同上三欄） | — | — | — | — | — | — | — | — | — | 5 檔／0 產業 |

09-24 列：報告原文「市場層原料不同（us／fx 聯集自 2026-09-23 起不同，自 2026-09-24 起），分數差異不歸類」，故 ①～⑦連帶九欄無值。
`09-22` 的 stocks 只差 2 檔＝7856 當日無有效收盤（§7.6.5 表備註），其餘日子皆 2938／7812／7856 三檔「只在 repo」。

**總結行**（報告 `:418-420`、`:473-481` 原文數字）：
- 原料包：市場層鍵不同 0 日；stocks 逐檔不同 23 (日,檔)；**us 聯集[2026-09-15～2026-09-24] 1 處不同**；fx 聯集相同。
- 除權息係數：參考 1927 檔（池內 1916）／repo 2011 檔（池內 1916）；**⑤ 2 檔**（池內、第一個差異 ex_date ≤ 2026-09-24）；不計 84 檔（未來 ex_date／池外）。
- 基本面：參考 2059 檔／repo 2062 檔有月營收或季報（池 2142 檔）；**⑥ 40 (日,檔)／5 檔／8 日**；產業中位數不同 0 (日,產業)。
- 池快照：參考池 2139 檔（快照日 2026-09-11）／repo 池 2142 檔；**⑦ 3 檔**（2938 E_eff 09-16／7812 E_eff 09-23／7856 E_eff 09-22，皆晚於快照日）；不計 0 檔；只在參考池 0 檔。
- 分數：**不同列 43,890；歸類 ①91 ②0 ③0 ④0 ⑤14 ⑥14 ⑦8**（(日,檔) 對數）；①連帶 0 (日,檔)／0 日；⑤⑥連帶 7345 (日,檔)／7 日（由 7 檔 ⑤⑥ 傳導）；
  ⑦連帶 6173 (日,檔)／6 日；市場層原料不同而未歸類 1 日／5,841 列。（核算：①13×7＝91、⑤⑥ 2×7＝14、⑦ 0+1+1+1+1+1+3＝8、⑤⑥連帶
  1929+1061+1066+1066+1070+1068+85＝7345、⑦連帶 869+862+863+870+866+1843＝6173、不同列八日合計 43,890——與逐日表逐格相加相符。）
- **⑦連帶 吸收欄集合原文（`:479`）**：「⑦連帶 吸收（盲區，§7.6.5）：18,504 列；欄集合 `__MARKET__`: ['base_score', 'inner_trigram_score',
  'line_2', 'line_3']；diag: ['n_stock_any_unknown', 'n_stock_rows', 'n_stocks']；stock: ['base_score', 'hexagram_name_provisional',
  'king_wen_provisional', 'line_6', 'lines_provisional', 'outer_trigram_score']——這些欄上的真 bug 在這些日子看不見；⑦ 出現即應排程參考端刷新
  stock_info 快照＋重播」。
- 結果：`rc=3（市場層原料不同）`。

**09-24 rc=3 的事實與裁定**：
- 報告 `:419` 原文：`us 2026-09-23: 參考=["2026-09-23",7706.03,7761.94,7694.89,12534.28] repo=["2026-09-23",7706.03,7761.94,7694.89,12534.27]`。
  欄位序依 `src/iching/collect.py:194`（docstring `[(date, spx_c, spx_h, spx_l, sox_c)]`）與 `:204`（`out.append((d, spx Close, High, Low, sox Close))`）
  → 第 5 欄＝**SOX（費半）2026-09-23 收盤**，參考 12534.28／repo 12534.27，**差 0.01**；S&P 500 收／高／低三欄相同。`fx` 聯集相同、市場層鍵
  （`index`／`official`／…）不同 0 日——§7.6.6 的 `official` 缺值已由 PR-5d 修法消除。
- repo 那一列來自 **09-24 那班每日班**（`a36b3f1`；§7.8.5 B1 分配表「09-24 包：us 09-23←`a36b3f1`」），參考側是 Hetzner 2026-09-28 回補時抓的值。
  **成因標推測、未向上游求證**：兩路端點與解析同源（§7.6.6 根因鏈第 5 點），只差抓取時點，最合理的解釋是上游對 09-23 SOX 收盤**事後修訂 0.01**
  ——屬 §7.6.1 ③「上游修訂」那型的合法差異，但因落在 us 聯集（§7.6.3 設計：us／fx 聯集差異視為市場層）→ rc 3、09-24 整日分數不歸類。
  對「兩路分數是否逐位相同」，09-24 這一日零資訊量；09-15～09-23 七日 ④＝0 不受影響。
- **使用者裁定原文（2026-09-28）**：「接受並登錄，第二輪視為通過、進凍結；對帳規則不改」。

**⑤ 兩檔（報告 `:421-422` 原文）**：
```
    factors 1563 ex_date 2026-09-07: 只在參考（參考=0.8634447514831534 repo=None）
    factors 6949 ex_date 2026-09-07: 只在參考（參考=20.22349257418632 repo=None）
```
- repo `data/factors.json`（`4197f82`）實查：1563 只有 ex_date 2024-07-18／2025-08-12／2026-07-15 三筆、6949 只有 2025-12-10 一筆，
  **無 ex_date 2026-09-07 者**；ex_date 09-07 在 repo 只有 1268／1466／6533／7738／8099 五筆。參考側（Hetzner 逐檔回補）有、repo 側沒有，
  ex_date 早於第二輪區間（落在 09-01～09-14 那段）——與 §7.6.4 的 12 筆 ex 09-15 同型：**§7.6.3 待裁定③「晚到／漏抓不回算」的第二實例**
  （使用者裁定④）。為何 repo 缺這兩筆**未查**（每日班當時那班漏抓、或上游晚到，皆為推測）。
- 報告的 `參考=` 值是**累積後復權係數**（`adjust.cumulative_factors` 前綴連乘，`scripts/parity_check.py` ⑤ 段說明），不是單筆比。
  **6949 在 09-07 的累積係數 20.22349257418632 量級異常**——repo 該檔唯一一筆事件 2025-12-10（352.0→348.11，單筆比約 1.011），
  累積到 20 倍意味參考側在 09-07 有一筆約 20 倍的事件（分割／面額變更類，**推測、未驗**），**來源待查**；1563 的 0.8634 為除權息量級、正常。
  **成因（2026-10-01 補，已查）＝三源事件**：兩筆都不是除權息，是裁定 #51（09-18）才接進來的 capred／split∪parvalue 事件——兩檔 08-27～09-04 停牌、09-07 恢復買賣
  （1563 收 66.0→79.5；6949 收 1490.0→67.1）。由參考累積係數反推單筆：1563＝66.0／84.66＝0.7796（減資，capred band 內）、6949＝1490.0／74.5＝**20.0**
  （面額 10→0.5＝**1 拆 20，推測、由價格與係數兩證據**；超出 split／parvalue band 上限 12，進 anomalies 計數但不丟列）。repo 缺列的機制＝09-18 前每日班不抓三源、
  09-18 起抓取窗 `[T−7, T]` 永遠不含 09-07。**已於第七次重算覆蓋（§7.8.8）補入並重算 09-15～09-30**；1563 的 0.8634 不是除權息、是減資（上句「除權息量級」只對量級、不對成因）。
- 影響：⑤ 2 檔在 09-15～09-23 每日各計 2、其傳導列入 ⑤⑥連帶（表內），均不計④。**不阻擋凍結**（使用者裁定④）；
  已登錄於 `docs/pre-registration.md` §0「已知缺陷／下一版候選」第 4 條。

**結論**：09-15～09-23 七日 ④＝0（差異全部有歸因：①13 檔入池未滿 320 交易日、⑤2／⑥5 檔上游事件與基本面 as-of、⑦ 3 檔池快照差及其連帶），
09-24 rc=3 由市場層 us 聯集 1 處（SOX 0.01 修訂，推測）而非分數層。使用者裁定第二輪視為通過 → 兩輪通過 → **D-3 結案**（§7.6.2「結案登錄」）。

**例行化規格（五條，取代 §3 的「parity 儀式」條）**：
1. **觸發**：每週一次，或每次改參數（`params_sha`／`model_version` 任一變動）之後；**不建 cron、無自動觸發**——由使用者在 Hetzner 貼一句
   `bash scripts/hetzner_round.sh <FROM> <TO>`（§7.6.3「一句話貼」），session 自己 `git fetch` `hetzner/parity-<TO>` 讀 `runs/parity/<FROM>_<TO>.txt`。
   - **第 1 條補註（2026-10-01；例行第二輪 09-29～09-30 首次撞牆）**：`bash scripts/hetzner_round.sh 2026-09-29 2026-09-30` **兩次都停在第 1 步第二趟**——
     `financial_statements` 策略 range_slice、計畫 1、failed 1（鍵 `2026-07-01~2026-09-30`；FinMind 只請求 1 次、0.87s、200 空陣列 → `empty_unexpected`、
     rc=6、`set -e` 中止）。**成因兩層**：①`--data-end 2026-09-30` 讓 Q3 季塊迄日恰等於季末 → `plan.key_is_partial_block` 回 False → 不再享
     `empty_ok_partial` 豁免（`scripts/backfill_hetzner.py` 「未滿期豁免只看鍵本身的迄日」註解、`tests/test_backfill_offline.py:1418` 釘住的設計，不動）；
     ②更根本：**FinMind `TaiwanStockFinancialStatements` 全市場不帶 data_id 的區間查詢實測回空**——09-12 原始回補 2019-06-01～2026-08-31 每一季
     range_slice 鍵皆 `empty_unexpected ×1`，改走 per_stock 後 2,051 ok／88 empty（`docs/BACKFILL-RUNBOOK.md:336-340`）；每日班同一支 client 實測
     `06-30～06-30 → 38,691 列；05-04～09-01 → 0 列`（`src/iching/daily_fetch.py:32`，每日班因此用 start=end=期末日）。所以 range_slice 對這個資料集
     **任何季塊都不會成功**，不是「等 11 月 Q3 季報上線」就會好；`config.py` 原 note「失敗自動退回 per_stock」不成立——`fallback` 只在
     `PermissionRequired`（400 含 level/sponsor）觸發，200 空陣列走 `record_failure(EMPTY_UNEXPECTED)`、不退回。
     **修法＝round 固定 per_stock**：`scripts/hetzner_round.sh` 第 1 步第二趟改帶 `--strategy dividend_result=per_stock financial_statements=per_stock`
     （per_stock 鍵 `<sid>:2019-06-01~<TO>` 整段延伸並取代舊鍵，每輪多約 2,100 次請求 ≈ 25 分鐘；per_stock 屬 `empty_ok_for`，Q3 季報上線前回空只記 empty、
     不失敗），`config.py` note 同批更正（DatasetSpec 各欄位值不動）。**例行第二輪本輪以 `HETZNER_ROUND_SKIP_BACKFILL=1` 續跑**（其餘鍵已於兩次嘗試落地；
     Q3 季報兩側皆無）。
   - **09-29 輪（例行第一輪）`financial_statements` 的「ok」補記**：那一趟的 ok 是未滿期空塊被記 empty（`2026-07-01~2026-09-29` 迄日早於季末，享
     `empty_ok_partial`），**未落地任何列**——Hetzner 參考側季報停在初次回補（data_end 08-31）；11 月 Q3 季報上線前，兩側都沒有 Q3 列，對帳不受影響。
   - **例行第二輪（09-29～09-30）rc=3 第二葉：`official_month` 月末＝`--data-end` 被判「滿月」、`202609` 跳過（2026-10-01；C 案，使用者裁定）**：
     續跑後 `runs/parity/2026-09-29_2026-09-30.txt` 回 **rc=3 市場層原料不同**——參考側 09-30 `official.twse.amount_k`／`official.tpex.amount_k` 為 null。
     **機制**：`twse_fmtqik`／`tpex_trading_index` 的 coverage 鍵是 `YYYYMM`、不帶迄日，coverage 列也沒有「抓到哪一天」欄位（`src/iching/store.py` coverage 表）；
     PR-5d（§7.6.6）的「未滿月放回 pending」是**純日曆**判準 `plan.key_is_partial_block(spec, k, grid_end=…)`＝`grid_end < 月末`，`--data-end 2026-09-30`
     恰為月末 → 判滿月 → 鍵已 covered → 跳過，但上一輪（09-29）抓的月表只含到 09-29；且鍵字串不隨 data_end 改變，**10 月任何一輪 `202609` 都會繼續被跳過**
     （結構性沾黏，`--force` 以外無解）。PR-5d 只擋得住「迄日落在月中」那一半。
     **C 案判準（本 PR）**：對 covered 的 `YYYYMM` 鍵改**讀已落地 body**（`scripts/backfill_hetzner.py` `month_body_last_date`，本地 market.db、不發請求）以
     `collect.parse_month_body` 取最後資料日 `last`，`target=min(grid_end, 月末)`；`last < target` 且 `(last, target]` 內有台北交易日（同 data_version 的 TAIEX 日曆
     `tpe_calendar_from_store`）→ 放回 pending 重抓（`record_success` 同鍵取代）；`last ≥ target` → 跳過；body 讀不到／解析失敗、或日曆讀不到 → 視同未滿重抓
     （寧可多抓 1 次）；日曆非空但最後一天早於 target（同輪 `index_price` 的 TO 列尚未落地）亦視同未知、重抓；皆在 log 標原因。純函式 `plan.month_key_needs_refetch`／`plan.month_key_target`；`key_is_partial_block` 本體不動（其他策略仍用它）；
     log「未滿月重抓」改印每鍵 `last=<日期> target=<日期> 未滿月|月末`（分辨「網格迄日早於月末」與「內容未到月末」兩型）；run 摘要 `未滿月重抓=N` 與 stats
     `refetch_month` 不變；`--force` 行為不變。既有三支測試依新語意改預期（`tests/test_backfill_offline.py` 各 docstring 記了為何改），新增 6 支（事故重現、
     body 到 target 跳過、跨月 10-05 自癒沾黏鍵、09-24→09-28 其間無交易日不重抓、body 壞放回 pending、09-24→09-29→09-30→10-01 四輪模擬）；突變（判準改回
     純日曆）≥7 支紅（實作者實測 7、驗收者實測 8——純函式測試是否直接打本體依突變形狀而異）。**代價**：每輪對每個 covered 月鍵多讀一次本地 body；日曆未載入、或 TO 落在休市日的輪次（日曆最後一天必然早於 target）每個 covered 月鍵多抓 1 次（無害、冪等）。
     **本輪補救（Hetzner，待使用者執行）**：`python3 scripts/backfill_hetzner.py run --dataset twse_fmtqik tpex_trading_index --from 2026-09-30 --to 2026-09-30
     --data-end 2026-09-30 --force`（只選到 `202609` 兩把；合併本 PR 後其實不需 `--force`，但不等 PR 也能補）＋ `HETZNER_ROUND_REPLAY_STATE=cache/state_0929.json`
     （＝09-29 的 CrossDayState 快照，last_date 2026-09-29）`bash scripts/hetzner_round.sh 2026-09-30 2026-09-30` 重算 09-30 參考分數；
     rc=3 的報告保留於分支 **`hetzner/parity-2026-09-30-rc3`**（不得刪除；重跑會以 `hetzner/parity-2026-09-30` 另立分支）。
2. **區間**：FROM＝上一輪 TO 的次日、TO＝最近有分數檔的交易日；**首次例行建議 `FROM=2026-09-24`**——推測：把 09-24 包內的 us 09-23 列納入下一輪的
   聯集比對區間，若上游修訂已在兩側一致就自然消失；若仍不同，它仍是市場層（rc 3）而不會變成 ④，但那一日照樣不歸類（未實跑）。
   - **第 2 條補註（2026-10-01；例行第二輪實跑）**：①**FROM 可回頭涵蓋上一輪 TO**——當該日在上一輪之後被重算覆蓋（例：09-29 第六次重算 `03e2005`），
     重算版未曾對過，就把它再納入一次；例行第二輪 FROM=09-29（＝上一輪 TO）即此，上一輪已對過且未重算的日子仍照「次日」起算。
     ②**區間不得 FROM=TO，至少兩日**：單日區間時 repo 側區間內只有一份包，若該日包的 `us` 列為空（T 日 22:30 班寫包時美股 T 日尚未收盤，
     09-30 包實查 `us: []`），us 聯集比對會報「一側沒有任何列（參考 320 日／repo 0 日）」→ rc 3、整日不歸類——例行第二輪第二次 parity
     `479d417`（round 09-30～09-30）實跑。這是**工具退化、不是資料問題**，也不改對帳規則：改用兩日以上區間重跑即可（第三次 `a7a8da1`
     09-29～09-30 的 us 聯集[09-25～09-29] 相同、rc=0），前一日包的 us 列撐起聯集。
3. **第 3 步用 `--resume`**；`HETZNER_ROUND_REPLAY_STATE` 只在「參考分數已寫入但須重算」時設（§7.6.6 D3），例行不設。
4. **通過條件同 §7.6.2**：逐位相同，或差異全部落在 ①②③⑤⑥⑦（含 ⑤⑥連帶／⑦連帶）且每筆有歸因；出現 ④ 即 bug，修完兩邊重驗。rc 3 要逐葉看：
   上游修訂型（同 09-24 SOX）登錄即可；缺值型（同 §7.6.6 `official`）是 bug。
   - **第 4 條補註（2026-10-01；例行第二輪實跑）**：rc=3「市場層原料不同」**要先看是哪一葉**——報告「原料包：」行與其下「市場層葉差異」／`us:`／`fx:` 行
     會指名 `official`／`us`／`fx`。`official` 缺值（參考=null repo 有值）＝bug（§7.6.6 與 PR #98 兩例，修完重驗）；`us`／`fx` 單筆值不同＝上游修訂型
     （09-24 SOX 0.01）登錄即可；**`us` 聯集「一側沒有任何列」且區間為單日＝工具退化**（第 2 條補註②），不是資料問題、不算 bug、不登錄為缺陷，
     換兩日以上區間重跑即可。
5. **待辦（結案時未做、不阻擋）**：①參考端刷新 `stock_info` 快照＋重播（⑦ 的唯一解除條件）——**正式路徑已交付（2026-10-01 R2）**：
   `scripts/backfill_hetzner.py refresh-info`（重蓋指紋＋留痕）＋ §7.6.5「解除序列（A 段）」A1～A6，parity 出現 ⑦ 即排程；**已做（2026-10-07～09，v2 序列：全史重建，S_ref 2026-09-11 → 2026-10-07，`hetzner/parity-2026-10-06-refresh` `c7ba6c1` rc=0、⑦ 0；見下方刷新輪登錄）**；②重播路徑缺 CORE 守門（§7.6.6 D4 第 2 條）；
   ③D4 第 1 條 NaN→Missing、第 3 條 `replay_io._body` 無 `ORDER BY`——三者連同 ⑤ 第二實例已登錄於 `docs/pre-registration.md` §0「已知缺陷／下一版候選」。
   **（2026-10-07 加註）③的「①」＝D4 第 1 條 NaN→Missing 已於 v2 修**（裁定 #71，PR #104 `d9559cb`；登錄書 v2 於 PR-E 凍結，§0 已知缺陷①、`docs/P3-CALIBRATION.md` §37）；第 3 條與②仍待。

**例行第一輪（09-24～09-29）結果登錄（2026-09-30；rc=3，兩葉分開處置：09-24 上游修訂型登錄、09-29 缺值型 bug 回捲重算）**

**報告綁定**：分支 `hetzner/parity-2026-09-29`，commit **`36a235f`**（父 **`d17ccc7`**＝PR #92 合併 commit，即重跑時 Hetzner 上的碼；
commit 時間 2026-09-30T01:00:30Z）。兩個檔：`runs/parity/2026-09-24_2026-09-29.txt`（170 行、16,457 bytes，**txt blob
`b2d8f797fa5b888c7cbbb3d7d8772328a615d313`**）與 `runs/parity/2026-09-24_2026-09-29.diff.jsonl.gz`（759,840 bytes，**gz blob
`0266064e3c8dd7a28b70c330950dcc2aa4d437cd`**，報告自述 45,030 列 JSON Lines）。報告首行：
`data_version=fm-20260911-01 params_sha=8ca174ee8bc7 window=320 比對 2 日（2026-09-24～2026-09-29）；repo 原料包 480 份（區間內 2 份）、參考交易日 2 日`；
末行：`parity rc=3  HEAD=d17ccc7  at=2026-09-30T01:00:29Z`。**txt 已原樣拷入 main `runs/parity/`（本 PR，`git hash-object` 與上列 blob 相同）；gz 不進 main**。
**`hetzner/parity-2026-09-29` 分支不得刪除**（差異明細 gz 的唯一副本在那裡；與 `hetzner/parity-2026-09-14`／`-24` 同一條規則）。
觸發依例行化規格第 1 條（使用者在 Hetzner 貼 `bash scripts/hetzner_round.sh 2026-09-24 2026-09-29`）、區間依第 2 條（FROM＝上一輪 TO＝09-24）。

**逐日歸類表**（逐格抄自報告第 2／54 行；兩日皆「市場層原料不同，分數差異不歸類」，①～⑦ 各欄無值）：

| 日期 | 原料包 stocks 不同 | 分數共同列 | 不同列 | diag | 市場層 | 基本面 as-of 不同／產業中位數不同 |
|---|---:|---:|---:|---|---|---|
| 09-24 | 3 檔（2938／7812／7856 只在 repo） | 5,832 | 5,841 | 不同 `n_stock_any_unknown`／`n_stock_rows`／`n_stocks` | us／fx 聯集自 2026-09-23 起不同 | 5 檔／0 產業 |
| 09-29 | **814 檔**（`short_sale_balance` 參考有值 repo=null） | 5,841 | 5,850 | 不同（同上三欄） | 同上（承 09-24） | 5 檔／0 產業 |

**總結行**（報告 `:106-168` 原文數字）：
- 原料包：市場層鍵不同 0 日；stocks 逐檔不同 **817 (日,檔)**（＝09-24 的 3＋09-29 的 814）；**us 聯集[2026-09-23～2026-09-28] 1 處不同**；fx 聯集[2026-09-24～2026-09-29] 相同。
  `:107` 原文：`us 2026-09-23: 參考=["2026-09-23",7706.03,7761.94,7694.89,12534.28] repo=["2026-09-23",7706.03,7761.94,7694.89,12534.27]`——與第二輪 `:419` **逐字相同**。
- 除權息係數：⑤ 2 檔照舊（1563／6949 ex_date 2026-09-07 只在參考，累積係數值與第二輪相同）；不計 84 檔（未來 ex_date／池外）。
- 基本面：參考 2059 檔／repo 2062 檔；⑥ 10 (日,檔)／5 檔／2 日；產業中位數不同 0。
- 池快照：⑦ 3 檔照舊（2938 E_eff 09-16／7812 E_eff 09-23／7856 E_eff 09-22，皆晚於參考快照日 2026-09-11）；不計 0；只在參考池 0。
- 分數：不同列 **11,691**；歸類 ①0 ②0 ③0 ④0 ⑤0 ⑥0 ⑦0；三種連帶皆 0；**市場層原料不同而未歸類 2 日／11,691 列**（5,841＋5,850）。
- 結果：`rc=3（市場層原料不同）`。**兩日都被市場層擋在歸類之外，本輪對「兩路分數是否逐位相同」零資訊量**；⑤⑥⑦ 的計數仍是獨立段落算出、與第二輪一致。

**rc=3 兩葉分開看（例行化規格第 4 條「rc 3 要逐葉看」）**：

- **09-24 葉＝上游修訂型，登錄即可（與 §7.6.7 第二輪同一筆）**：差異仍是 09-23 SOX 收盤 12534.28 vs 12534.27（repo 側是 09-24 包內凍結的那一列 `a36b3f1`，
  參考側是 Hetzner 重抓值），本輪 FROM=09-24 把它再次納入聯集區間 `[2026-09-23～2026-09-28]`——例行化規格第 2 條的推測「若仍不同，它仍是市場層（rc 3）而不會變成 ④，
  但那一日照樣不歸類」**實跑驗證為真**（「若上游修訂已在兩側一致就自然消失」那一支沒有發生：repo 側的列在包裡不會自己更新）。
  **下一輪 FROM=2026-09-30 起，09-24 包不在區間、09-23 這一列離開聯集區間**，這一葉自然消失；不改對帳規則、不動 09-24 包（使用者 09-28 裁定「對帳規則不改」沿用）。
- **09-29 葉＝缺值型 bug（同 §7.6.6 `official` 那型），不是上游修訂**：09-29 23:30 那班（commit `d7f8fc7`，run 36590657794）抓到 `原始列數 short_sale=1301`，
  寫出的包池內 `short_sale_balance` 非空 **1,056／1,973 檔＝0.535**，而 09-22～24 三份為 1868／1973、1865／1971、1865／1971（≈0.946）——是 FinMind
  `TaiwanDailyShortSaleBalances` 當晚**部分落地**、每日班的 `need("short_sale", bool(short))`（`daily_fetch.py:212`）只驗非空就放行。分數層後果：09-29 個股列
  `line_5_reweighted` 由 09-24 的 **600 列變 2,821 列**（`ind_short_sale_change` 對窗內 NaN 回 `Missing` → 該爻降權）、`n_stock_rows` 5,844（09-24 為 5,835）；
  大盤六列 `line_6_coverage_ratio` 兩版皆 1.0（**這一項不會區分好壞版本**，B4 照列只為留痕）。參考側（Hetzner 09-30 回補）借券已完整，故 814 檔
  `參考有值 repo=null`。**守門**：PR-A 補 §7.8.7 借券餘額完整度守門（`SHORT_SALE_MIN_COVER = 0.8`，池內覆蓋率低於門檻即 waiting、不寫包、cross 不動）。
  **處置（使用者 2026-09-30 裁定「重算覆蓋 09-29」＝第六次重算覆蓋，本 PR）**：本 PR **不重算**（雲端無 token，完整借券只在 FinMind），只把狀態回捲到 09-29 班之前；
  合併後由 `daily.yml`（手動 dispatch 或當晚 22:30 班）走**生產路徑**重抓 09-29 並續算：`run_pipeline` 以 `cross.last_date`（回捲後＝09-24）為游標
  `trading_days_since(09-24, upto)`（`daily_pipeline.py:360`、`daily_fetch.py:158-163`：TAIEX 有列的日子）→ pending 含 09-29 → `fetch_day` 重抓 → 過 §7.8.7 守門 → 落地。
  若當晚借券仍部分落地，守門會寫 waiting、不寫包，等下一班（Worker 07:10 補叫班另案 PR-C）。

**回捲內容（`git show --stat d7f8fc7` 動了 11 檔，只回捲 3 檔；每項「不動」附冪等性依據，行號為 `ead0f92`）**：

| 檔 | 處置 | 依據 |
|---|---|---|
| `data/state/cross.json` | **回捲**←`797a855` 逐位（blob `40b4bb040d4b3d8f7c5019d05cf57c79f0b3e03e`，last_date 2026-09-24、params_sha 8ca174ee8bc7、window 320） | 它是每日班**唯一的進度游標**：`daily_pipeline.py:356-360` 由 `cross.last_date` 算 pending；`daily_core.py:474-477` `pending_dates` 亦以它為界；不回捲就沒有任何路徑會重抓 09-29 |
| `runs/collect/2026-09-29-daily.json.gz` | **刪**（`d7f8fc7` 版 blob `6258d5133360f3d0e89b4961fb46a5f25ed9b622`） | 它就是缺值產物本身（0.535）；留著則 `list_bundles`（`bundle_io.py:128`）仍列它、`pending_dates` 立刻視為待計分、`load_bundles`／`rebuild_from_bundles`（`daily_core.py:333`、`:519`）任何 T ≥ 09-29 的重建都會 ingest 它。重抓時 `write_bundle` 本就覆寫同路徑（`bundle_io.py:109-112`），`last_dated(root, "2026-09-29")` 只看 `< T` 的包（`daily_pipeline.py:63-64`）、與它有無無關 |
| `data/scores/2026-09-29.json` | **刪**（`d7f8fc7` 版 blob `00f12f9001926d8e35b1ad9eae93489a6f55c04f`） | `run_offline` 成功時本就覆寫（`daily_core.py:534`）；但 `build_web.py` 由 `data/scores/*.json` 取最新檔產 `data/web/`（`scripts/build_web.py:2`），重跑若走 waiting，留著的舊檔會繼續當 latest 餵網頁 |
| `data/calendar_tpe.json`／`calendar_us.json` | **不動**（已含 09-29；us 已含 09-25／09-28） | `append_calendar`（`daily_pipeline.py:198-208`）取集合差 `add`，空則 `return 0` 不寫檔（`:200-203`）——重跑 09-29 時 tpe `[d]` 與 us `[09-25, 09-28]` 都已在檔內，追加 0、位元組不變。且 `run_pipeline` 內 `append_calendar` 排在 `run_offline` 之前（`:393-394` → `:401`），09-29 班計分時日曆本就已含 09-29，重跑時的日曆狀態與原班相同 |
| `data/factors.json` | **不動**（09-29 班追加的列留著） | `update_factors`（`daily_pipeline.py:126-138`）以 `(stock_id, date)` keep-first（`:131`），`if added:`（`:135`）才寫檔——重跑抓同一窗 `[T−7, T]` 得同一批列 → 追加 0、不寫檔。若上游事後改值，keep-first 保留 09-29 班的值，與「沒回捲」的世界相同（docstring `:119-123` 的既知限制） |
| `data/fundamentals.json`／`data/pool.json`／`data/entrants/` | **不動**（`d7f8fc7` 根本沒動它們——11 檔 stat 內無此三者） | `update_fundamentals` 以鍵覆蓋＋`_write_if_changed`（`daily_pipeline.py:165-171`、`:175-181`、`:194`）；`update_pool` 比導出簽章（`:96-110`）；entrants 側檔當晚零寫入 |
| `runs/collect/2024-10-07-daily.json.gz`（被刪）／`2024-10-08-daily.json.gz`（被改寫） | **不動**（不還原 10-07、不回捲 10-08） | `prune_bundles`（`daily_pipeline.py:213-247`）：`797a855` 持有 480 份（10-07～09-24），09-29 班寫入第 481 份 → 刪 10-07、把其 us／fx 併進 10-08 改寫（`:231-240`）。回捲後持有 **479** 份，重跑 09-29 → 480 → `len(files) <= keep`（`:219`）**不刪不改寫**；改寫後的 10-08（blob `096a8bd`）已承載 10-07 的 us／fx 列，`WindowCache` 兩條 ring 與未修剪時相同（docstring `:214-217`）。若重跑同時補 09-30 → 481 → 刪 10-08、改寫 10-09，與「沒回捲、09-30 班正常跑」的結果相同。還原 10-07＋舊 10-08 只會讓重跑再做一次逐位相同的修剪（純函式、決定性），淨效果零、多 ~190 KB 二進位 churn |
| `data/web/latest.json`／`timeline.json` | **不動** | `daily.yml` 每班由 `data/scores/` 重生（`scripts/build_web.py:2`；workflow 步驟 `:68`）。合併到重跑之間線上預覽停在 09-29 缺值版——與現況相同、沒有更糟；重跑成功即覆蓋，重跑 waiting 則 latest 退回 09-24 自癒 |
| `runs/collect/2026-09-29-waiting.json` | **不還原**（`d7f8fc7` 以 `clear_waiting` 刪掉，`daily_pipeline.py:48-51`、`:388`） | 沒有任何讀者：pending 由 TAIEX 算（`:360`）不看 waiting 檔；`daily.yml:90-91` 只拿它決定 commit 訊息。重跑若 waiting 會自己寫回（`:381`）、成功則本就要刪；還原它只是多一個檔的 churn，且不在 B1 清單內 |

**回捲後靜態一致性（B2，本 PR 自測）**：`data/state/cross.json` last_date 2026-09-24 ＝ `runs/collect/` 最新持有包 09-24；`cross.meta` 不變 → `tests/test_prereg_frozen.py` 綠；
全套 pytest 綠（測試不讀 `data/scores/`／`data/web/` 現況——`test_build_web.py`／`test_page_playwright.py` 走自建 fixture，無測試因刪 09-29 而受影響）。

**已驗（B4，2026-09-30 主對話於 main `03e2005` 實查；run 36677793256）**：
- dispatch 後 main 出現**新的** `runs/collect/2026-09-29-daily.json.gz`（blob ≠ `6258d51`），池內 `short_sale_balance` 非空 ≥ 0.8×池內檔數（09-22～24 為 1865～1868／1971～1973，預期≈1,865）
  → 實測 `03e2005`（`daily: 2026-09-29`，台北 09-30 14:26，run 36677793256）新包 blob **`73ee428`**（≠ 被回捲版 `6258d51`）；job log 原始列數 `short_sale` 2232、
  `short_sale_covered` 1867、`stocks_in_pool` 1973 → 覆蓋 1867／1973＝**0.946**（與 09-22～24 同量級），無 `short_sale:partial(` 警示（§7.8.7 守門放行）；
- 新 `data/scores/2026-09-29.json` 個股列 `line_5_reweighted` 回到 ~600 列（09-24 為 600；被回捲版 2,821）；大盤六列 `line_6_coverage_ratio` 1.0（被回捲版亦 1.0，不區分）
  → 實測 blob **`68dd85d`**：個股列 5,844，`line_5_reweighted` 合計 **604**（被回捲版 2,821；09-24 為 600）；大盤 6 列（scope `market_index`，twse／tpex × short／swing／mid）
  六爻 `coverage_ratio` 全 1.0；diag `n_in_pool` 827、`n_stock_any_unknown` 74；
- 新包 us／fx 列與被回捲版**相同**：us `[2026-09-25, 7743.41, 7752.07, 7693.08, 12668.93]`、`[2026-09-28, 7683.69, 7724.15, 7666.6, 12465.24]`；fx `[2026-09-29, 31.88]`
  （重跑的游標 `last_dated(root, "2026-09-29")` 落在 09-24 包 → 重抓 `(09-24, 09-29]`，同一區間；不同即上游修訂，登錄不擋）
  → 實測 us 前兩列 `[2026-09-25, 7743.41, 7752.07, 7693.08, 12668.93]`、`[2026-09-28, 7683.69, 7724.15, 7666.6, 12465.24]` 與被回捲版逐字相同，
  但新包**多一列** `[2026-09-29, 7670.84, 7699.6, 7653.55, 12629.16]`——成因：重算時刻台北 14:26 美股 09-29 已收盤，被回捲版由 23:30 班寫入（`d7f8fc7`，台北 23:32）、抓時尚未；
  引擎只用 ≤T−1 的 us 列，屬預期、**不擋**（不是上游修訂既有列，判準「與被回捲版相同」對既有兩列成立）。fx `[2026-09-29, 31.88]` 相同；
- 09-15～09-24 八份包 blob 不動（`ead0f92` 的 `git ls-tree`：09-15 `636d962`、09-16 `645bcc3`、09-17 `f0c7f21`、09-18 `e2a6022`、09-21 `8b682bd`、09-22 `19283b2`、09-23 `2fff652`、09-24 `f0bcae6`）
  → 實測 `git ls-tree 03e2005 runs/collect/` 八份 blob 與 `ead0f92` 逐一相同（636d962／645bcc3／f0c7f21／e2a6022／8b682bd／19283b2／2fff652／f0bcae6）；
- `cross.json` last_date 推進到 09-29（或當日 upto），`params_sha` 仍 8ca174ee8bc7；`prune` 不刪（480 份）或補 09-30 時刪 10-08（481 份）——兩者皆合上表推演
  → 實測 `data/state/cross.json` blob **`93b49af`**：`last_date` 2026-09-29、`meta.params_sha` 8ca174ee8bc7、window 320；prune **不刪**（480 份，`03e2005` 仍持有 2024-10-08）
  ＝上表「回捲後 479 → 重跑 09-29 → 480 → 不刪不改寫」那一支。09-30 當班判 waiting（台北 14:25 尚缺 12 個核心資料集，寫 `runs/collect/2026-09-30-waiting.json`
  blob `58fc2c9`），09-30 由當晚 22:30 班落地（`f521392`，刪 10-08、留 480；見 §7.8.6／§7.8.7「首次線上」）。

**例行第二輪（09-29～09-30）結果登錄（2026-10-01；三次 parity，最終 rc=0）**

**報告綁定（最終那次）**：分支 `hetzner/parity-2026-09-30`，commit **`a7a8da1`**（父 **`364fa99`**＝PR #98 合併 commit，即 round 時 Hetzner 上的碼；
commit 時間 2026-10-01T01:56:56Z）。兩個檔：`runs/parity/2026-09-29_2026-09-30.txt`（170 行、17,991 bytes，**txt blob
`0ec2bd6a6b088e4b251169b65c2f3169578d413f`**）與 `runs/parity/2026-09-29_2026-09-30.diff.jsonl.gz`（662,893 bytes，**gz blob
`c49f986bbc505ab02693349936d96757e5ff0840`**，報告自述 35,403 列 JSON Lines）。報告首行：
`data_version=fm-20260911-01 params_sha=8ca174ee8bc7 window=320 比對 2 日（2026-09-29～2026-09-30）；repo 原料包 480 份（區間內 2 份）、參考交易日 2 日`；
末行：`parity rc=0  HEAD=364fa99  at=2026-10-01T01:56:56Z`。**txt 已原樣拷入 main `runs/parity/`（本 PR，`git hash-object` 與上列 blob 相同）；gz 不進 main**。
**`hetzner/parity-2026-09-30-rc3`（第一次 rc=3）／`hetzner/parity-2026-09-30-r2`（第二次 rc=3，單日）／`hetzner/parity-2026-09-30`（最終 rc=0）三支分支不得刪除**（各自 gz 的唯一副本；與 `-14`／`-24`／`-29` 同一條規則）。
觸發依例行化規格第 1 條（使用者在 Hetzner 貼 `bash scripts/hetzner_round.sh 2026-09-29 2026-09-30`）；區間**刻意不照第 2 條「FROM＝上一輪 TO 的次日」**、
取 FROM＝上一輪 TO（09-29）——09-29 已在例行第一輪之後被第六次重算覆蓋（`03e2005`，上段 B4），重算版未曾對過；見第 2 條補註。

**三次 parity 時序**（commit 時間皆 UTC；HEAD＝round 當時 Hetzner checkout；①②③ 在本小表是「第幾次」、不是歸類代號）：

| 次 | commit（時間） | HEAD | 分支 | rc | 內容 |
|---|---|---|---|---:|---|
| ① | `f30196f`（2026-10-01T00:07:24Z） | `6bd2af2`（PR #96） | `hetzner/parity-2026-09-30-rc3`（永久保留） | 3 | 第 1 步**兩次**停在 `financial_statements` rc=6（PR #97 根因，第 1 條第一個補註），以 `HETZNER_ROUND_SKIP_BACKFILL=1` 續跑。09-29 乾淨：①12 ②0 ③0 ④0 ⑤2 ⑥2 ⑦3、⑤⑥連帶 86（⑤2＋⑥5 檔傳導）、⑦連帶 1845。09-30 市場層 `official` 不同（`official.twse.amount_k` 參考=null repo=921492703.0、`official.tpex.amount_k` 參考=null repo=232219046.0，「參考側缺值（null）／repo 有值」各 1 日）、分數不歸類（5,886 列）——月鍵 `202609` 被判滿月跳過（PR #98 根因，第 1 條第三個補註）。差異明細 44,515 列 |
| ② | `479d417`（01:29:40Z） | `3138fc6`（PR #97） | `hetzner/parity-2026-09-30-r2`（2026-10-01 由主對話自本機物件庫補推；原寫在 `hetzner/parity-2026-09-30`、被 ③ 覆寫） | 3 | 第 1 條第三個補註所列補救（`--force` 重抓 `202609` 兩把＋`HETZNER_ROUND_REPLAY_STATE=cache/state_0929.json`）後 round **09-30～09-30**：市場層鍵不同 **0 日**（`official` 已補、`line_6` 參考值不再 None），但 rc=3 換成 `us 聯集 1 處不同`——報告原文 `us: 一側沒有任何列（參考 320 日／repo 0 日）`，09-30 整日仍不歸類（不同列 5,886、歸類 ①～⑦ 全 0）。**單日區間退化**：repo 側區間內只有 09-30 一份包、其 `us` 列為 `[]`（本 PR 實查 `runs/collect/2026-09-30-daily.json.gz`；該包由 09-30 22:30 班寫入——`f521392`，台北 22:34——美股 09-30 尚未收盤），參考側 320 日——對帳工具在 FROM=TO 且該日包 us 為空時**必然**誤報，屬工具限制、非資料問題（該日那行 `us／fx 聯集自  起不同` 的起日印成空字串，就是這個退化的痕跡）。差異明細 17,769 列 |
| ③ | `a7a8da1`（01:56:56Z） | `364fa99`（PR #98） | `hetzner/parity-2026-09-30` | **0** | `HETZNER_ROUND_SKIP_BACKFILL=1` round 09-29～09-30（第 1 步仍 SKIP）；結果見下表 |

**最終結果（③ `a7a8da1`）逐日歸類表**（逐格抄自報告第 2／54 行；④ 加粗）：

| 日期 | 原料包 stocks 不同 | 分數共同列 | 不同列 | diag | ① | ② | ③ | ④ | ⑤ | ⑥ | ⑦ | ⑤⑥連帶 | ⑦連帶 | 基本面 as-of 不同／產業中位數不同 |
|---|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---|---|---|
| 09-29 | 3 檔（2938／7812／7856 只在 repo） | 5,841 | 5,850 | 不同 `n_stock_any_unknown`／`n_stock_rows`／`n_stocks` | 12 | 0 | 0 | **0** | 2 | 1 | 3 | 87（⑤2＋⑥4 檔傳導） | 1845（⑦ 3 檔傳導） | 4 檔／0 產業 |
| 09-30 | 3 檔（同上） | 5,877 | 5,886 | 不同（同上三欄） | 12 | 0 | 0 | **0** | 2 | 1 | 3 | 86（⑤2＋⑥4 檔傳導） | 1858（⑦ 3 檔傳導） | 4 檔／0 產業 |

**總結行**（報告 `:106-168` 原文數字）：
- 原料包：市場層鍵不同 **0 日**；stocks 逐檔不同 6 (日,檔)（2938／7812／7856 × 2 日，只在 repo）；**us 聯集[2026-09-25～2026-09-29] 相同**；fx 聯集[2026-09-29～2026-09-30] 相同。
  第一輪的兩葉都如預期消失：09-24 SOX 葉——FROM=09-29 起 09-23 那一列離開聯集區間（第一輪登錄的推測，本輪實跑為真）；09-29 的 814 檔 `short_sale_balance`
  葉——已由第六次重算覆蓋消除（本輪 09-29 stocks 只差同三檔）。
- 除權息係數：參考 1927 檔（池內 1916）／repo 2012 檔（池內 1916）；**⑤ 2 檔照舊**（1563／6949 ex_date 2026-09-07 只在參考，累積係數值與前兩輪相同）（**成因已查，2026-10-01**：三源事件，1563 減資、6949 面額變更 1 拆 20（推測）；第七次重算覆蓋已補入，§7.8.8，下一輪 parity ⑤ 應為 0）；不計 85 檔（未來 ex_date／池外；前兩輪 84）。
- 基本面：參考 2059 檔／repo 2062 檔有月營收或季報（池 2142 檔）；**⑥ 8 (日,檔)／4 檔／2 日**；產業中位數不同 0 (日,產業)。
- 池快照：參考池 2139 檔（快照日 2026-09-11）／repo 池 2142 檔；**⑦ 3 檔照舊**（2938 E_eff 09-16／7812 E_eff 09-23／7856 E_eff 09-22，皆晚於參考快照日 2026-09-11）；不計 0 檔；只在參考池 0 檔。
- 分數：**不同列 11,736；歸類 ①24 ②0 ③0 ④0 ⑤4 ⑥2 ⑦6**（(日,檔) 對數）；①連帶 0 (日,檔)／0 日；⑤⑥連帶 173 (日,檔)／2 日（由 6 檔 ⑤⑥ 傳導）；⑦連帶 3703 (日,檔)／2 日；
  **市場層原料不同而未歸類 0 日／0 列**。（核算：①12×2＝24、⑤2×2＝4、⑥1×2＝2、⑦3×2＝6、⑤⑥連帶 87＋86＝173、⑦連帶 1845＋1858＝3703、
  不同列 5,850＋5,886＝11,736——與逐日表逐格相加相符。）
- **⑦連帶 吸收欄集合原文（`:166`）**：「⑦連帶 吸收（盲區，§7.6.5）：11,109 列；欄集合 `__MARKET__`: ['base_score', 'flags', 'inner_trigram_score', 'line_2', 'line_3']；
  diag: ['n_stock_any_unknown', 'n_stock_rows', 'n_stocks']；stock: ['base_score', 'hexagram_name_provisional', 'king_wen_provisional', 'line_6', 'lines_provisional',
  'outer_trigram_score']」——`__MARKET__` 5 欄（比 D-3 第二輪重跑（09-15～09-24）的 4 欄多 `flags`）、stock 6 欄。**「⑦ 出現即應排程參考端刷新 stock_info 快照＋重播」仍未做**
  （例行化規格第 5 條①），⑦ 盲區照舊存在：這些欄上的真 bug 在這兩日看不見。
- 結果：`rc=0（逐位相同或差異全部落在①②③⑤⑥⑦（含連帶））`。

**① 與 ③ 的 09-29 列差一格（事實登錄、成因未查）**：① 為 ⑥2／⑤⑥連帶 86（⑤2＋⑥5 檔傳導）／基本面 as-of 不同 5 檔，③ 為 ⑥1／87（⑤2＋⑥4 檔傳導）／4 檔。
repo 側兩次相同——`6bd2af2`→`364fa99` 之間 `data/`／`runs/collect/` 零 diff、09-29 分數檔同一 blob `68dd85d`——差異在參考側；最合理的解釋是 ② 的補救
（`--force` 重抓＋由 `state_0929.json` 重播）改變了參考側某一檔的基本面 as-of（**推測、未驗**）。兩版 ④ 皆 0，不影響通過判定。

**B4 最後一塊補上**：第一輪登錄的 B4 清單驗了新包／新分數檔／us・fx 列／八份包／`cross.json`，唯獨「09-29 重算版分數與 Hetzner 參考側的逐位對帳」本就屬 D-3 例行
（B4 清單無此項；§7.8.5 末「未驗到的」那條同樣把它歸給 §7.6.7 例行）。本輪 09-29 列＝repo 重算版（`03e2005`，分數 blob `68dd85d`）vs 參考側重播：④＝0、差異全部落在 ①⑤⑥⑦ 及其連帶
→ **逐位一致到已知類別**，第六次重算覆蓋就此結案。

**兩個 bug 與補救命令**（根因、修法與測試已登錄於例行化規格第 1 條的第一、第三個補註，此處只列本輪實際敲過的命令、不重述）：
- PR #97（`3138fc6`，https://github.com/shihpc/taiwan-stock-iching/pull/97）：`financial_statements` 滿期季塊 range_slice 必 rc=6 → round 改固定 per_stock。
  本輪繞過＝`HETZNER_ROUND_SKIP_BACKFILL=1 bash scripts/hetzner_round.sh 2026-09-29 2026-09-30`（①與③）。
- PR #98（`364fa99`，https://github.com/shihpc/taiwan-stock-iching/pull/98）：`official_month` 月末＝`--data-end` 被判滿月、`202609` 跳過 → 改讀已落地 body 判是否重抓。
  本輪補救＝`python3 scripts/backfill_hetzner.py run --dataset twse_fmtqik tpex_trading_index --from 2026-09-30 --to 2026-09-30 --data-end 2026-09-30 --force`
  ＋`HETZNER_ROUND_REPLAY_STATE=cache/state_0929.json bash scripts/hetzner_round.sh 2026-09-30 2026-09-30`（②；單日區間退化見上表）。
- **兩支修法都還沒在例行輪線上實跑**：③ 雖跑在 HEAD `364fa99`（含 #97／#98），但第 1 步被 SKIP——#97 的 per_stock 與 #98 的月鍵內容判準，
  要到下一輪（FROM=2026-10-01、第 1 步不 SKIP）才是首次線上實跑；屆時要看 `financial_statements` per_stock 約 2,100 次請求是否走完、
  以及 `202609` 月鍵在 10 月的輪次是否依 body 判定（log `last=… target=…`）。

**結論**：例行第二輪 **rc=0 通過**（兩日 ④＝0，差異全部有歸因：①12 檔入池未滿 320 交易日、⑤2／⑥4 檔上游事件與基本面 as-of、⑦ 3 檔池快照差及其連帶）；
不需裁定。順手實跑出兩個工具層事實（FROM=TO 退化、rc 3 要先看哪一葉），已補進例行化規格第 2／4 條補註。

**prereg-v2 第一輪例行（10-05～10-06）結果登錄（2026-10-07 PR-E；rc=0，D-3 v2：v2 凍結的前提）**

**報告綁定**：分支 `hetzner/parity-2026-10-06`，commit **`2d0dcdd`**（`2d0dcdd7224e6a0c385b7f88886a12977e0d176b`；父 **`2875339`**＝PR-D2 #107 合併 commit，即 round 時
Hetzner 上的碼；commit 時間 2026-10-06T17:32:14Z，Author `hetzner-round`）。兩個檔：`runs/parity/2026-10-05_2026-10-06.txt`（130 行、13,295 bytes，**txt blob
`b79ba2568857842d6b9b615c509ded5fd1c30e22`**）與 `runs/parity/2026-10-05_2026-10-06.diff.jsonl.gz`（633,016 bytes，**gz blob
`84f4f683481d378fbf44d749b0b46c413fa779ff`**，報告自述 34,890 列 JSON Lines）。報告首行：
`data_version=fm-20260911-01 params_sha=cb3f2d905846 window=320 比對 2 日（2026-10-05～2026-10-06）；repo 原料包 480 份（區間內 2 份）、參考交易日 2 日`；
末行：`parity rc=0  HEAD=2875339  at=2026-10-06T17:32:14Z`。**txt 已原樣拷入 main `runs/parity/`（PR-E，`git hash-object` 與上列 blob 相同）；gz 不進 main**。
**`hetzner/parity-2026-10-06` 分支不得刪除**（同 `-14`／`-24`／`-29`／`-30*` 的規則）。觸發依例行化規格第 1 條（使用者在 Hetzner 貼
`bash scripts/hetzner_round.sh 2026-10-05 2026-10-06`，轉述）；這是 **v2 指紋 `cb3f2d905846` 下的第一輪**（PR-C #105 合併後第一班每日班 10-05 起）。
其間的 v1 收尾輪 10-01～10-02（rc=0，`hetzner/parity-2026-10-02` `540328f`）只登錄於 `docs/P3-CALIBRATION.md` §37 時間軸、txt 未拷入 main。

**逐日歸類表**（逐格抄自報告第 2／54 行；④ 加粗）：

| 日期 | 原料包 stocks 不同 | 分數共同列 | 不同列 | diag | ① | ② | ③ | ④ | ⑤ | ⑥ | ⑦ | ⑤⑥連帶 | ⑦連帶 | 基本面 as-of 不同／產業中位數不同 |
|---|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---|---|---|
| 10-05 | 3 檔（2938／7812／7856 只在 repo） | 5,859 | 5,868 | 不同 `n_stock_any_unknown`／`n_stock_rows`／`n_stocks` | 11 | 0 | 0 | **0** | 0 | 0 | 3 | — | 1942（⑦ 3 檔傳導） | 4 檔／0 產業 |
| 10-06 | 4 檔（同上＋6604） | 5,838 | 5,850 | 不同（同上三欄） | 11 | 0 | 0 | **0** | 0 | 0 | 4 | — | 1935（⑦ 4 檔傳導） | 4 檔／0 產業 |

**總結行**（報告 `:106-128` 原文數字）：
- 原料包：市場層鍵不同 0 日；stocks 逐檔不同 7 (日,檔)；us 聯集[2026-10-05～2026-10-05] 相同；fx 聯集[2026-10-05～2026-10-06] 相同。
- 除權息係數：參考 1927 檔（池內 1916）／repo 1938 檔（池內 1916）；**⑤ 0 檔**（1563／6949 已由第七次重算補入 `data/factors.json`，§7.8.8——例行第二輪登錄的「下一輪 ⑤ 應為 0」本輪實跑為真）；
  不計 11 檔（全部池外：00xxx ETF／01004T／020035）。
- 基本面：參考 2059 檔／repo 2063 檔有月營收或季報（池 2143 檔）；⑥ 8 (日,檔)／4 檔／2 日；產業中位數不同 0 (日,產業)。**分數歸類 ⑥ 為 0**（as-of 不同未造成分數差、或被 ⑦連帶吸收，報告未分；未查）。
- 池快照：參考池 2139 檔（快照日 2026-09-11）／repo 池 2143 檔；**⑦ 4 檔**：2938（tpex／居家生活類，PIT 生效 09-16、E_eff 10-05）、7812（twse／通信網路業，PIT 09-23、E_eff 10-05）、
  7856（tpex／半導體業，PIT 09-22、E_eff 10-05）、**6604**（tpex／電機機械，PIT 10-06、首個有效收盤 10-06、E_eff 10-06——10-06 每日班新入池）；不計 0；只在參考池 0。
  前三檔的 E_eff 由前幾輪的 09-16／09-23／09-22 變成 10-05：PR-C 種子換血後 repo 側 09-16～10-02 的歷史消失、10-05 每日班以新入池重加（PR-C 合併代價，`docs/P3-CALIBRATION.md` §37「PR-C 驗收的「輸入差」結論與合併代價」）。
- 分數：**不同列 11,718；歸類 ①22 ②0 ③0 ④0 ⑤0 ⑥0 ⑦7**（(日,檔) 對數）；①連帶 0 (日,檔)／0 日；⑤⑥連帶 0 (日,檔)／0 日；⑦連帶 3877 (日,檔)／2 日；
  **市場層原料不同而未歸類 0 日／0 列**。（核算：①11×2＝22、⑦ 3＋4＝7、⑦連帶 1942＋1935＝3877、不同列 5,868＋5,850＝11,718——與逐日表逐格相加相符。）
- **⑦連帶 吸收欄集合原文（`:126`）**：「⑦連帶 吸收（盲區，§7.6.5）：11,631 列；欄集合 `__MARKET__`: ['base_score', 'inner_trigram_score', 'line_2', 'line_3']；
  diag: ['n_stock_any_unknown', 'n_stock_rows', 'n_stocks']；stock: ['base_score', 'hexagram_name_provisional', 'king_wen_provisional', 'line_6', 'lines_provisional',
  'outer_trigram_score']」——`__MARKET__` 4 欄（例行第二輪的 `flags` 本輪未出現）、stock 6 欄；⑦ 盲區照舊存在。
- 結果：`rc=0（逐位相同或差異全部落在①②③⑤⑥⑦（含連帶））`。

**結論**：v2 第一輪例行 **rc=0 通過**（兩日 ④＝0，差異全部有歸因：①11 檔入池未滿 320 交易日、⑦ 4 檔池快照差（參考端快照落後、非引擎差異）及其連帶）；
這是計畫 §5.6「PR-E 的前提」，登錄於 `docs/pre-registration.md` §0「D-3 結案」列（v2）。⑦ 名單多了 6604，參考端 `stock_info` 刷新（第 5 條待辦①）時一併涵蓋。**（2026-10-09：已涵蓋——⑦ 歸零，但刷新另揭露 A／B／C 三項發現，見下方刷新輪登錄）**

**刷新輪（refresh-info 後）結果登錄（2026-10-09；rc=0，⑦ 解除；另揭露 A／B／C，裁定 #73）**

**報告綁定**：分支 `hetzner/parity-2026-10-06-refresh`，commit **`c7ba6c1`**（`c7ba6c17d1c63e9e08f8df8edc71bfe9bd63aba6`；父 **`761abae`**＝`daily: 2026-10-07` 每日班 commit，
即重播與對帳時 Hetzner 上的碼；commit 時間 2026-10-09T02:41:28Z，Author `hetzner-round`）。兩個檔：`runs/parity/2026-10-05_2026-10-06-refresh.txt`（136 行、13,697 bytes，
**txt blob `2374c8f98e492948ba0b93ea205a906d22ce977c`**）與 `runs/parity/2026-10-05_2026-10-06-refresh.diff.jsonl.gz`（642,168 bytes，**gz blob
`47978a1cb886fde58073da39ef6586d3f2a6f607`**，報告自述 35,359 列 JSON Lines）。報告首行：
`data_version=fm-20260911-01 params_sha=cb3f2d905846 window=320 比對 2 日（2026-10-05～2026-10-06）；repo 原料包 480 份（區間內 2 份）、參考交易日 2 日`；
末行：`parity rc=0  HEAD=761abae  at=2026-10-09T02:41:28Z  (refresh-info 後重跑)`。**txt 已原樣拷入 main `runs/parity/`（裁定 #73 登錄 commit，`git hash-object`
與上列 blob 相同）；gz 不進 main**。**`hetzner/parity-2026-10-06-refresh` 分支不得刪除**（同既有 `hetzner/parity-*` 規則）；`hetzner/parity-2026-10-06` 仍為 `2d0dcdd`（未被覆蓋）。
執行序列見 §7.6.5「解除序列（A 段 v2）」；重播實測：起跑 2026-10-07T15:18:49Z、`replay_day` 1,642 日（2020-01-02～2026-10-06）、`params_sha` `cb3f2d905846`、
`versions` 兩筆 v2（twse `3.4b5db7fc6f6d`／tpex `3.15407a6adb13`）、`scores.db-wal` 期間撐大至 ≈2.74 GB（2,738,201,472 bytes）。

**逐日歸類表**（逐格抄自報告第 2／54 行；④ 加粗）：

| 日期 | 原料包 stocks 不同 | 分數共同列 | 不同列 | diag | ① | ② | ③ | ④ | ⑤ | ⑥ | ⑦ | 連帶 | 基本面 as-of 不同／產業中位數不同 |
|---|---|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| 10-05 | 1 檔（6604 只在參考） | 5,868 | 5,868 | 相同 | 0 | 0 | 0 | **0** | 0 | 0 | 0 | ①連帶 1955 | 4 檔／2 產業 |
| 10-06 | 相同 | 5,850 | 5,850 | 相同 | 15 | 0 | 0 | **0** | 0 | 0 | 0 | ⑤⑥連帶 1934（⑤0＋⑥4 檔傳導） | 4 檔／2 產業 |

**總結行**（報告 `:106-134` 原文數字）：
- 原料包：市場層鍵不同 0 日；stocks 逐檔不同 1 (日,檔)；us 聯集[2026-10-05～2026-10-05]相同；fx 聯集[2026-10-05～2026-10-06]相同。
- 除權息係數：參考 1927 檔（池內 1916）／repo 1943 檔（池內 1917）；**⑤ 0 檔**；不計 22 檔（未來 ex_date／池外）。
- 基本面：參考 2063 檔／repo 2063 檔有月營收或季報（池 2143 檔）；**⑥ 8 (日,檔)／4 檔／2 日**＝四新股 `fundamentals.eps_ly` 參考有值、repo `None`
  （A3 補抓後方向反轉：刷新前報告是參考側缺四檔基本面）；**產業中位數不同 4 (日,產業)＝兩日各 2 產業**（居家生活類、通信網路業，產業名取自主對話對差異明細的分析）。
- 池快照：**參考池 2143 檔（快照日 2026-10-07）＝repo 池 2143 檔；⑦ 0 檔**；不計 0；只在參考池 0。
- 分數：**不同列 11,718**（與刷新前報告同數）；歸類 ①15 ②0 ③0 ④0 ⑤0 ⑥0 **⑦0**；①連帶 1955 (日,檔)／1 日；⑤⑥連帶 1934 (日,檔)／1 日（由 4 檔 ⑤⑥ 傳導）；
  ⑦連帶 0；市場層原料不同而未歸類 0 日／0 列。（核算：5,868＋5,850＝11,718；①、①連帶、⑤⑥連帶與逐日表逐格相加相符。）
- 結果：`rc=0（逐位相同或差異全部落在①②③⑤⑥⑦（含連帶））`。

**結論**：⑦ **解除**（S_ref 2026-09-11 → 2026-10-07，四檔進參考池，⑦／⑦連帶歸零；10-06 四新股與短歷史股歸 ①）。**但大盤列差異仍在**：差異明細中 `__MARKET__` 兩日
仍不同（`base_score`／`inner_trigram_score`／`line_2`／`line_3`，twse／tpex×三 horizon），repo 側值與刷新前報告逐位相同、參考側值改變；個股 `line_6` 每（市場,horizon）
近乎同一常數位移（例 10-06 tpex mid A 33.54919853755912／B 33.553002547879395，差 −0.003804，報告 `:55`）——**本輪 rc=0 有一部分屬被 ①連帶（10-05 整日，因 6604 只在參考
原料包）／⑤⑥連帶（10-06，由 4 檔 ⑥ 傳導）遮蔽**，不是兩側一致。刷新前報告歸 ⑦連帶 的大盤欄差異因此**不全是池快照造成**。逐列比對（A5b）另顯示刷新改寫了全史。三項發現：

- **A：repo 側原料包缺新入池三檔成交列（已證實）**——PR-C `cffb1af` 以 Hetzner 舊池（2139 檔）匯出換掉 repo 09-01～10-02 原料包：
  `git show 9d87e81:runs/collect/2026-09-16-daily.json.gz` 的 stocks 1,970 檔、含 2938（close 18.55、volume 659117）／7812／7856；現行 main 版 1,967 檔、三檔皆無
  （2026-10-09 實查）。Hetzner `prices.db` 09-15～10-02 有成交列 2938 12／6604 12／7812 12／7856 11 日；features `market_breadth` 參考 `n_stocks`：09-16 tpex 874（repo 873，+1＝2938）、
  09-23 twse 1078（1077，+1＝7812）／tpex 868（866，+2＝2938＋7856）、10-02 twse 1082（1081）／tpex 868（866）（使用者貼 Hetzner 查詢）。參考側 PIT 生效後三檔進廣度母體，
  repo 每日從原料包重算看不到 → 大盤 `line_2`／`line_3` 差 → 個股 `line_6`（famA 權重 0.5，`src/iching/score/params.py:533`）。延續期與「⑥ 消失後 rc 1」為歸因代理人推測、未驗。
- **B：產業營收中位數非 PIT（程式已證實；是否為缺陷由裁定 #73 定為已知缺陷）**——`src/iching/fundamentals.py:175-191` `_industry_stats` 迭代 bridge 內**全部**池成員（靜態池），
  無 PIT `listed(sid,T)` 過濾（docstring `:31-34`「母體＝池內全體普通股」）；對照廣度有 PIT（`src/iching/replay_state.py:359`、`src/iching/feed.py:227`）。
  刷新後四新股興櫃期的月營收進入全史產業中位數：A5b 最早差異全是居家生活類 tpex（3171／6616／6195／4609／2230／5904…）自 **2020-08-10** 起的 `line_1`／`inner`／`base`
  （2938，營收年增需 15 個月資料）；通信網路業自 2026-03-10 起（7812）。＝前視／存活者偏誤。
- **C：特徵庫增量掃描不回補晚到除權係數（twse 側已證實；tpex 部分成因未證實）**——例行輪只跑 `scan_features --resume`（`scripts/hetzner_round.sh:72-73`），
  已寫過的日子永不重寫；本輪 `--rebuild` 才把晚到的 1563（減資 0.7796）／6949（分割 20.0），ex_date 09-07（§7.6.7 ⑤ 兩檔、§7.8.8）套進 09-07 起的特徵。
  專查 09-03～09-16：09-03～09-04 無差；**09-07 起 1563、6949 自身列（twse 三 horizon）與 twse 大盤列同時變**。**tpex 大盤列自 09-09 起變，成因未證實**——
  推測同類晚到事件：嫌疑 6461（tpex，ex_date 09-09，16.65→26.92）、次嫌 6129（tpex，ex_date 09-14，13.1→14.76），兩筆在 `cffb1af` 的 `data/factors.json` 有、
  在 `17da3f7`（09-26 匯出）沒有，`docs/P3-CALIBRATION.md:3098` 亦記為晚到事件；**推測、未驗**（裁定 #73 C 同批查清）。
  連帶推論：刷新前參考 `scores.db`（10-03 v2 全量重播、未重掃特徵）與 PR-C 匯入 repo 的 09-01～10-02 分數 09-07 起都用了過期特徵。

**A5b 全史差異分布**（刷新前後 db 逐列比對，§7.6.5 A5b）：差異 1,498／1,642 日、141,877 列、1,978 檔；年分布 2020 101 日、2021～2025 每年約 240 日、2026 183 日；
欄別 base 137,849、line_6 108,524、outer 108,396、inner 36,657、line_1 34,839、line_3 1,937、卦名／king_wen／lines_formal 471、provisional 249、line_2 106、只在新庫 90、streaks 30、
overheated 6、flags 2。型態：2020-08～2026-09-04 每日約 14～94 列（B）；**09-07 起跳到 3,308 列、09-09～09-14 全列（`line_6`）**（C，早於任何新股 PIT 生效）；09-15 2,816 列；
09-16 起全列＋只在新庫的四新股列（池快照＋B＋C）。

**後續**：裁定 #73（`docs/P3-KICKOFF.md` §5c）——B 登錄已知缺陷（v3 候選）＋重算統計層量化；C 改流程（重建特徵庫預設化＋例行輪晚到除權守門＋查 tpex 09-09）；
A 在兩者之後重匯 09-01 以後的原料包／分數／狀態（比照 PR-C）。**例行輪暫停待 C**（作業安排：C 上線前不跑例行輪；非 #73 裁定文字）；在 A 之前，例行輪若無 ①／⑥ 觸發，大盤列差異可能落成 ④（推測）。

**作業安排更新（2026-10-09）**：C 已上線（#114 `051ccac`）；Hetzner 舊 `features.db` 依 `docs/BACKFILL-RUNBOOK.md` §4.8 前提檢查後一次性 `--adopt-inputs` 收編
（報告分支 `hetzner/report-adopt-20261009T124728Z`＝`f17fe54`：adopt rc 0、驗證 `--resume` rc 0 寫 0）；例行輪已恢復——10-07～10-08 一輪 rc=0（見下段）。

**例行輪 2026-10-07～10-08（C 守門上線後第一輪；報告分支 `hetzner/report-round1008-20261009T140204Z`＝`a799f24`）**：`hetzner_round.sh 2026-10-07 2026-10-08` rc=0
（12:49:52Z→14:01:32Z）；回補 FinMind 4,307 次 failed 0；**`scan_features --resume` 守門通過（非 rc 4）**、掃 1,644 寫 2；計分 2 日 11,700 列；parity 分支
`hetzner/parity-2026-10-08`＝`2d12b5a`（父 `051ccac`）rc=0：10-07 ①14＋⑤⑥連帶 1,937、10-08 ①15＋⑤⑥連帶 1,932（⑥ 4 檔 `eps_ly` 傳導），⑦ 0、diag 相同、不同列 11,700。
**rc=0 不代表兩側一致**：如上段預測，A 的大盤列差異被 ⑤⑥連帶遮蔽（未經 A 前 repo 側原料包仍是舊池版本）。

**A 重匯（裁定 #73 A，2026-10-09；PR-4）**：
- **參考端匯出**：`bash scripts/hetzner_adj.sh 2026-10-08 2026-09-01` rc=0（14:04:30Z→14:42:34Z；報告分支 `hetzner/report-adj1008-20261009T144324Z`＝`8595a13`）；
  守門 `params_sha=cb3f2d905846`、`db_window=320`、`db_adjust_sources=div+capred+split+par-1`、db 1,644 日 2020-01-02～2026-10-08；`export_seed` 原料包 1,644 日；
  `check_dataset` rc 0（mismatch 合計 0）。分支 `hetzner/adj-2026-10-08`＝`b59198d`（父 `051ccac`）。
- **進 main 的內容**（比照 PR-C `cffb1af`）：`data/state/cross.json`（`last_date` 2026-10-08、`meta.params_sha` `cb3f2d905846`、window 320、data_version `fm-20260911-01`）、
  `data/pool.json`／`factors.json`／`fundamentals.json`、`data/scores` 2026-09-01～2026-10-08（26 檔）、`runs/adj/{check_dataset,event_report}_2026-10-08.*`——blob 與來源分支逐位相同；
  `data/web` 本地 `scripts/build_web.py --root .` 重生（兩次位元組相同）；**`data/backtest` 維持 main 版本**（`tests/test_backtest_gate.py` 依賴 PR-S2 輸入，換資料集另案）。
- **原料包採「先修剪」方案（不同於 PR-C 的全量帶入）**：來源分支帶 1,644 份（vs main：新增 1,164／改寫 480）。PR-C 先例全量帶入、由下一班每日班 `prune_bundles`
  修回 480 份（`a6e712c`）；本次在 PR 內以**同一支** `src/iching/daily_pipeline.py` `prune_bundles(keep=BUNDLE_KEEP=480, window=RS.WINDOW_N=320)`（＝`run_pipeline` 的呼叫，
  window＝cross.json 的 320）先修剪，舊包不進 git 歷史。證據：(a) 兩份獨立副本各跑一次、逐檔 sha256 相同，worktree 本體再跑一次與副本相同、第二次呼叫 `deleted 0`（冪等）；
  刪 1,164、留 480、`entrants_deleted 0`、最舊包 2024-10-18 併入被刪包 us／fx 末 320 日；(b) 保留日期集合 2024-10-18～2026-10-08 共 480 個，與 main 現行 `runs/collect`
  逐日相同；480 份內容全與 main 不同：477 份 `stocks` 不同（新樹多 2938 476 日／7812 415 日／7856 251 日／6604 228 日，不少任何代號）、4 份 `us` 不同
  （10-05～10-08：匯出端把美股 T 日列放在台北 T 日包，main 每日班放在 T＋1 日包；`WindowCache.ingest` 依美股日期入 ring，PR-C 的 09-01～10-02 包同型），最舊包 us／fx 與 main 逐位相同；
  **連帶：`data/calendar_us.json` 永久缺美股 2026-10-08 一日**（PR-C 已同型缺 10-02；兩日皆實查不在該檔，現有 1,699 日、末日 10-07）——美股日曆只由每日班以當日包抓到的 us 列追加
  （`daily_pipeline.append_calendar`，`run_pipeline` 內 `[x[0] for x in df.bundle.us]`），而增量游標 `last_dated` 取 T 之前最近一份包的 us 末日＝10-08，下一班只抓 `(10-08, T]`、不會再帶回 10-08。
  每日班 us／fx 序列洞守門 `series_gaps` 把它記成 `us_extra`（序列有、日曆沒有；本樹實算 `us_extra 2`、`us_gaps []`），`format_series_gaps` 回 None＝**不警示**；
  分數不讀 `calendar_us.json`（`src/iching` 內只有 `daily_pipeline` 的追加與 `series_gaps` 用到它；本節重算世界的 `calendar_us.json` 同樣缺這兩日而分數逐位相同）。若要補兩日另案處理。
  (c) 下一條重算通過。
- **閘門（離線）**：`scripts/recompute_from_seed.py --seed-commit b8bd9f1 --data-ref 614078e --bundles-ref 614078e --from 2026-10-06 --to 2026-10-08 --window 320 --python-check`
  （Python 3.12.3；種子 `b8bd9f1`＝資料 commit `614078e` 的樹、`cross.json` 倒帶到 2026-10-05、去掉 10-06～10-08 三份包的本機合成種子，不進任何分支——匯出端只有 10-08 的狀態快照）。
  倒帶規則（scratchpad 工具、不進 repo）：爻狀態取參考分數檔 09-01～10-05 該鍵最後一列的 `line_states`／`streaks`；二爻歷史去掉 10-06 起的 push、以分數檔 `line_2` 補回
  （2949／3064 停牌致分數檔不足，較舊筆取 `hetzner/adj-2026-10-02` 參考狀態、重疊段逐位相同；7812／7856 首見晚於 09-01、分數檔即完整歷史）；ADV 滿窗者以 `hetzner/adj-2026-10-02`
  狀態補 D−62～D−60（重疊段 2,038 檔逐位相同）、未滿窗去尾、6604（10-06 首見）刪除；任何核對不符即不產檔。
  **結果：10-06／10-07／10-08 三日分數列 5,850／5,856／5,844 與來源分支分數檔逐列逐欄相同（不同列 0）**，檔頂只差 `diag.elapsed_ms` 與 `diag.rank_pool_size`
  （匯出檔依設計省略後者，`scripts/export_scores.py` 檔頭表 `DIAG_NOT_IN_DB`）；**重算後的 `cross.json` 與來源分支逐位相同**（2,851,494 bytes）——閉環證明倒帶種子正確，
  且每日班從新種子可無縫續算。每日重建約 47～52 s、全程 2 分 33 秒、RSS 峰值 1.36 GB；manifest sha256 `56d2a52f…`、summary `46e3024b…`。
- **repo 端 parity 等價檢查未做**：parity 的參考側是 Hetzner `scores.db`，session 端無法跑；重匯後第一輪例行 parity 由 Hetzner 執行時記錄（推測：原料包與基本面兩側同源後，
  ⑥ 與 A 的大盤列差異應消失，未驗）。
  **（2026-10-12 補記：已由重匯後第一輪例行 parity 驗證——大盤列無差異、四新股 `eps_ly` 的 ⑥ 消失；另出現新的 ⑥ 2 檔，見下方「例行輪 2026-10-12」。）**
- **全套 pytest** 與基底同數（1,872 passed／24 skipped）。

**例行輪 2026-10-12（A 重匯 #117 後第一輪；報告分支 `hetzner/report-round1012-20261012T175532Z`＝`e3a683d`）**

**報告綁定**：報告 `runs/reports/round-2026-10-12.md`（`e3a683d`＝`e3a683dc88147aad604dd18dc6c3de8f66f44c7c`，父 `8dea640`，Author `hetzner-round`，2026-10-12T17:55:35Z）；
parity 分支 `hetzner/parity-2026-10-12`＝**`7157cb0`**（`7157cb099da6b62bf9235d79f91b5d63760b0f4c`；父 **`8dea640`**＝#126 合併 commit，即 round 當時 Hetzner 上的碼；
commit 時間 2026-10-12T17:54:01Z，Author `hetzner-round`）。兩個檔：`runs/parity/2026-10-12_2026-10-12.txt`（32 行、4,242 bytes，**txt blob
`1b7c8296f36217cdced75f1ae8a7adb991ede753`**）與 `runs/parity/2026-10-12_2026-10-12.diff.jsonl.gz`（832 bytes，**gz blob `07b489800c48cc2da958da41ccbd0c4404e99175`**，
報告自述 30 列 JSON Lines）。**txt 已原樣拷入 main `runs/parity/`（本 PR，`git hash-object` 與上列 blob 相同）；gz 不進 main**（比照 §7.6.7 歷次登錄；10-07～10-08 那輪未拷入，
本輪是 A 重匯的驗證輪、比照刷新輪拷入）。**`hetzner/parity-2026-10-12` 分支不得刪除**（同既有 `hetzner/parity-*` 規則）；`hetzner/parity-2026-10-08` 仍為 `2d12b5a`（報告自述，2026-10-12 `git fetch` 實查相同，未被覆蓋）。

**執行（已驗證＝報告分支原文數字）**：`bash scripts/hetzner_round.sh 2026-10-12 2026-10-12`（FROM＝TO；main `data/scores/` 在 10-08 之後的下一個分數日即 10-12）rc=0
（tmux `round`，16:45:28Z→17:54:04Z；腳本印的 HEAD `8dea640`；前置無殘留程序、工作樹乾淨、`df` 可用 6.0G）。
- 第 2 步 `scan_features --resume`：**非 rc 4**（晚到除權守門通過）；掃 1,645 日、寫 1 日（2026-10-12），198.7 s；預期 1,645 日全部落地；參數指紋 `084c1b9b8348`、data_version `fm-20260911-01`、池 2,143 檔。
- 第 3 步 `replay_scores --resume --window 320`：ingest 1,645 日、計分 1 日、**落地 5,850 列**，525.1 s、RSS 峰值 559 MiB；狀態快照 `last_date=2026-10-12`；**NaN 列普查 0 列**；
  `params_sha` `cb3f2d905846`；model_version twse `p2-score-engine-3.4b5db7fc6f6d`／tpex `p2-score-engine-3.15407a6adb13`。
- 第 4 步 parity：首行 `data_version=fm-20260911-01 params_sha=cb3f2d905846 window=320 比對 1 日（2026-10-12～2026-10-12）；repo 原料包 480 份（區間內 1 份）、參考交易日 1 日`；
  末行 `parity rc=0  HEAD=8dea640  at=2026-10-12T17:54:01Z`。報告分支末端狀態：`git status --short --untracked-files=no` 空、目前分支 `main`。

**每日摘要行**（報告第 2 行原文）：
`2026-10-12  原料包 相同 | 分數 共同 5,850 列 不同 4 | diag 相同 | 歸類 ①0 ②0 ③0 ④0 ⑤0 ⑥0 ⑦0 ⑤⑥連帶2（⑤0＋⑥2 檔傳導） | 基本面 as-of 不同 2 檔／產業中位數不同 0 產業`

**總結行**（報告 `:9-30` 原文數字）：
- 原料包：市場層鍵不同 0 日；stocks 逐檔不同 0 (日,檔)；us 聯集[2026-10-09～2026-10-09]相同；fx 聯集[2026-10-12～2026-10-12]相同。
- 除權息係數：參考 1928 檔（池內 1917）／repo 1943 檔（池內 1917）；**⑤ 0 檔**；不計 15 檔（未來 ex_date／池外；15 筆全是「只在 repo（池外）」）。
- 基本面：參考 2063 檔／repo 2063 檔有月營收或季報（池 2143 檔）；**⑥ 2 (日,檔)／2 檔／1 日**；產業中位數不同 0 (日,產業)。
- 池快照：參考池 2143 檔（快照日 2026-10-07）／repo 池 2143 檔；**⑦ 0 檔**；不計 0 檔；只在參考池 0 檔。
- 分數：**不同列 4**；歸類 ①0 ②0 ③0 **④0** ⑤0 ⑥0 ⑦0；①連帶 0 (日,檔)／0 日；**⑤⑥連帶 2 (日,檔)／1 日**（由 2 檔 ⑤⑥ 傳導）；⑦連帶 0；市場層原料不同而未歸類 0 日／0 列。
- 結果：`rc=0（逐位相同或差異全部落在①②③⑤⑥⑦（含連帶））`。

**判讀**：
- **大盤列（`__MARKET__`）無差異（已驗證）**：明細 gz 30 列中 `__MARKET__` 0 列（4 筆不同列全是個股 tpex 2073、6236）；對照重匯前 `hetzner/parity-2026-10-08` `2d12b5a` 的明細 gz
  有 44 列 `__MARKET__`（10-07／10-08 兩日 × twse／tpex × 三 horizon 共 12 組）。→ A（repo 側原料包缺 2938／7812／7856 成交列）造成的大盤列差異在 #117 重匯後消失，
  不再靠 ⑤⑥連帶 遮蔽。
- **重匯前的 ⑥（四新股 2938／6604／7812／7856 `fundamentals.eps_ly` 參考有值、repo `None`）消失（已驗證）**：本輪明細 gz 無這四檔、無 `eps_ly` 列。
- **新 ⑥ 2 檔（已驗證數值；成因未查）**：皆 `fundamentals.pretax_income_ly`——3664 參考 −121,073,000／repo 16,225,000；6111 參考 8,862,000／repo 83,539,000（明細 gz `class=⑥` 兩列）。
  兩端資料不同，**原因未查**（推測：兩端抓取季報的時點或版本不同，例如一側已收到更正或新一季資料，未查證）。分數層 ⑥ 本身 0 列（明細 gz 無 3664／6111 的分數列）。
- **4 列約 1e-13 的差異被 ⑤⑥連帶 吸收（歸類為已驗證；成因為推測）**：tpex mid 2073 `line_4`（A 52.38622679877759／B 52.386226798777486）、tpex 6236 `line_2` 三期間
  （mid 24.019361967415357／24.01936196741529、short 39.81137788155095／39.811377881550875、swing 25.8624088176958／25.86240881769567）；兩數十進位表示相減約 6.7e-14～1.3e-13，
  同列其餘不同欄（`base_score`／`inner_trigram_score`／`outer_trigram_score`／6236 mid `line_4`）約 4e-15～4e-14。依 `scripts/parity_check.py:52`「當日存在任何 ⑤／⑥ 檔時，
  其餘會落到④的列（大盤列與個股列）改列『⑤⑥連帶』」歸 ⑤⑥連帶（報告 `:7-8` 自述「會遮掉同日真④」）。
  **推測**：屬浮點運算順序雜訊；這 4 列是否與 3664／6111 的 ⑥ 有傳導關係、或其實是真 ④，**本輪無法判定、未查證**。若下一輪無 ⑤⑥ 而同型末位差仍出現，會落成 ④（rc≠0）——推測。

**離線重算後重產網頁產物（2026-10-11 起，裁定 #75 PR-75c）**：任何重算覆蓋 `data/scores/`（A 重匯、第 N 次重算等）並手動跑 `scripts/build_web.py --root .` 時，
**須一併跑 `scripts/build_indicators.py --root .`**（`data/web/ind/`，`docs/P4-PREVIEW.md` §13.8），否則分片的 `date`／`params_sha` 與 `latest.json` 不一致、前端不顯示子指標原始值。
該腳本要求 `data/state/cross.json` 的 `last_date`＝最新分數日（二爻歷史由它拼回），所以要在狀態快照也換成重算版之後才跑；不符時 exit 2、不寫不刪任何檔。
（PR-75f）它會比對 git `HEAD`：HEAD 有、工作區沒有且早於最舊包的原料包視為「計分後才修剪」而補回；若離線流程是先修剪再計分、且 HEAD 仍持有更舊的包，
請以 `--git-ref` 指定原料包與計分集合相同的 commit（否則差異由逐列守門攔下）。

## 7.7 甲：新入池檔歷史對齊（entrants 側檔）——驗收條件（2026-09-15 使用者裁定甲後、動手前寫）

**盤點後的事實（主對話實查）**：參考路徑的池是**靜態的最新快照**、套用到全部歷史——`scripts/scan_features.py`
一次 `load_pool(universe)` 後對每一日 `feed.day_records(d, rows, pool, …)`（`feed.py:172-175` 只留 `pool.get(sid)` 非 None 的列），
`replay_io.ReplaySource.pool` 亦同（`replay_io.py:89`）；種子匯出走 `read_day(T)`＝同一個靜態池，所以種子與參考一致。
每日班的池每天由 `TaiwanStockInfo` 刷新（`daily_pipeline.update_pool`），原料包只含抓取當時池內檔（D-1 語意）。因此兩路只在
**池成員隨時間改變**時分岔：**入池**（參考有入池前全部列、每日班只有入池日起的列）與**出池**（參考整段不含該檔；每日班
重建時以現行 `pool.json` 過濾——`rebuild_from_bundles` 走 `feed.day_records(…, pool)` 同一支過濾，出池後舊列自然被濾掉，
**這一側已對齊、不需動**；實作者要以測試證明這句話，證不出來就回報）。甲只處理入池側。

**交付物**
1. `data/entrants/<sid>.json.gz`：`{schema:1, stock_id, data_version, from, to, days:{date: <與 bundle.stocks[sid] 同形的列>}}`，
   列由 `collect.stocks_from_rows` 同一支建構器從該檔 5 個資料集（price／inst／margin／short_sale／shareholding）的
   `data_id=<sid>` 區間查詢產出（parity by construction，不另寫欄位映射）。區間＝`[T − window 交易日, T − 1]`（以 repo 日曆）；
   FinMind 沒列的日子就沒有（真新上市自然是空檔）。空 `days` 也要落檔（＝「查過了、沒有」的標記，避免每日重抓）。
2. 偵測（每日班 `run_pipeline` 內、原料包已全部載入後，**不多讀任何一份包**）：候選＝現行池內、且在持有原料包中首次出現的日期
   **晚於最舊那份包的日期**、且無側檔的 sid。（種子期就在池內的檔在最舊包就出現 → 不是候選；真新上市 → 抓到空檔 → 不再抓。）
   每檔 5 次 API；抓取失敗只記 `warnings`、**不寫側檔、不擋當日計分**，下一班自然重試。log 一行報 `entrants=N calls=5N`。
3. 併入：`rebuild_from_bundles` 在 ingest 每一日前，把該日缺 sid 的 `stocks` 補上側檔列（**只補缺、不覆蓋**）；磁碟上的原料包
   一個位元組都不改。`prune_bundles` 末尾刪掉 `to` 早於最舊持有包日期的側檔（之後任何持有包都不缺它）。
4. 對帳配套（`scripts/parity_check.py`）：比對區間內某檔的首次出現日 E 若晚於區間起日，則 **E 之前各日的大盤列差異**歸為
   「①連帶」另列（rc 0、印計數），E 起照常歸類。理由：參考池是最新快照、對 E 前各日也算進該檔，那些日子每日班當時本來就不可能
   知道它——這不是 bug，是參考路徑非 PIT 的已知性質（本節開頭）。**只有市場列適用**；個股列差異照常。
   **2026-09-27 加註（PR-5c）**：⑦ 池快照差的檔（§7.6.5：repo 池有、參考池沒有、E_eff > 參考快照日）**不進 entrants**——它們在原料包
   的首見日是靜態池收列的日子、早於 PIT 生效日，拿它當 E 會把 E 前整段區間錯標成①連帶；其連帶另由 ⑦連帶的 diag 算術守門。
5. 文件：本節記交付與驗收；`docs/P2-KICKOFF.md` #44 已記裁定。

**怎樣算完成**
- 合成世界新案例：股票 X 於 `DAYS[E]`（E≈K+4）才進 `TaiwanStockInfo` 快照、但 raw 表自始就有 X 的價量與籌碼；種子在 K 匯出時
  池不含 X。**參考**＝以含 X 的最新池重播全程。**每日班**逐日跑到最後：①`T ≥ E` 的分數與參考**逐位相同**（含大盤列與 X 自己的
  列）②`data/entrants/X.json.gz` 存在、`from/to` 正確、內容與參考 `read_day` 的 `stocks[X]` 逐日逐位相同③原料包位元組與改動前
  相同④拿掉併入邏輯（突變）→ ① 轉紅⑤`T < E` 的日子 `parity_check` 對大盤列差異歸「①連帶」、rc 0，其餘日子 rc 0。
- 出池側：合成世界讓 Y 於 `DAYS[E2]` 從快照消失 → 每日班 `T ≥ E2` 分數與「最新池不含 Y」的參考逐位相同（證明「已對齊、不需動」）。
- 抓取失敗案例：FakeFM 對 X 的 per-stock 查詢丟例外 → 當日照常計分、無側檔、`warnings` 有記；下一班成功後側檔落地。
- 全套 pytest 綠、ruff 乾淨、fresh-context 驗收綁 commit；PR 進 main 後下一班 daily run 成功（本 repo 的線上驗證）。
- **不做**：不改原料包語意（丙）、不改參考路徑的池語意（那是 P2 裁定 #6 的範圍，PIT 化屬另案）。

### 7.7.1 甲交付紀錄（2026-09-15）

- **交付**：`6784287`（10 檔）＋後續小修（壞側檔不擋計分，見下）。fresh-context 驗收綁 `6784287`：**程式必修無**；760 passed／20 skipped；
  五個突變（拿掉併入／拿掉 adopt／連帶條件反轉／斷言拿掉交集／斷言恆真）各自有測試紅、無存活。
- **與 §7.7 spec 的四處實測偏差（驗收者獨立重建世界印出差異欄確認，非實作者自述）**：
  1. **對齊點是 T ≥ E+5，不是 T ≥ E**：E～E+4 唯一差異是大盤列 `flags`——`market_flags` 讀狀態鏈 `market_line2` 的 T−5 歷史
     （`score/market.py` `line2_score_t_minus_5`），E 前那幾格是每日班當時無 X 算出的值，側檔只進 `WindowCache` 重建、不重跑 `step`，
     補不到狀態鏈。E 起大盤二爻**分數**已相同（甲要修的正是這項）。
  2. **X 自身的遲滯狀態（`stock_lines`）與 `stock_line2` 9 日歷史同理補不到**；合成世界 X 列自 E 起逐位相同是巧合（量恆定使
     `seq1_rest` 不觸發、參考在 E 的狀態恰等於首判）。生產上 X 列可能自 E 起在 `line_4`／`line_states` 不同一段時間——會落對帳的 ①
     （入池未滿 window）、不會紅；「T ≥ E+5 逐位相同**含 X 列**」對生產是推測。
  3. **第 4 點（對帳配套）由「只有市場列」改為「E 前整日」**：實測 E 前的個股列也不同（大盤方向分數→個股 `line_6`），且參考池是最新
     快照、E 前各日對每日班本來就不可比，故整日全部差異列歸「①連帶」（rc 0、印計數）；E～E+4 只差大盤 `flags` 亦歸連帶。
     **代價**：E 前整日的真 ④ 會被一併蓋掉（驗收者建議可改為「該日差異含『只在參考』的入池檔才整日連帶」，記為待辦、本批不做）。
  4. **出池側**：spec 原主張「重建過濾已對齊、不需動」——**過濾對齊為真，但排名池斷言會卡死每日班**：Y 出池後鏈上 `cross.adv`
     仍含 Y、重算端從未追蹤 Y → 每班 `DailyCoreError: 排名池不一致` rc 2，最長 59 個交易日（生產任何下市都會踩到；main 至今無
     下市所以沒發生）。修法＝兩側 `eligible()` 各取 ∩ 現行池再比，鏈上 deque 不動、自然衰減（突變證實池內不一致仍擋得住）。
     衰減中的出池檔只影響 `diag.rank_pool_size`（不在對帳 9 欄內），不影響任何分數列（`step` 只在 `in_pool` 用到、Y 已被 pool
     過濾）。修後 E2+5 起逐位相同（E2～E2+4 同樣只差大盤 flags）。
- **生產風險（驗收者以 main 真實 480 份包實跑）**：首次上線那班候選 **59 檔 → 295 次 API**（一次性）；組成多為回補期最舊幾份包的
  池缺口（首見 09-25～09-30，`2489`／`4946`…）加真 IPO（`3718`、`7835`…），多數側檔補不到任何列、約 480 日後修剪。
  `load_bundles` 480 份常駐實測 **+849 MB**（VmRSS 40→890，11.7 s），`merge_entrants` 只補列不複製（+23 MB），runner 7 GB 內。
  側檔在 `daily.yml` 的 `git add data` 範圍內，會隨每日班進 main。
- **記錄、不改**：候選定義照字面會把「最舊包恰好缺列」的檔也當候選（每次修剪邊界推進可能再觸發，5 次／檔一次性）。
- **壞側檔不擋計分（`9b2d6f1`，fresh-context 驗收必修無、兩個突變皆有測試紅）**：`read_json_gz` 對五種壞形狀（非 gzip／截斷／
  壓縮流損壞／非 JSON／空檔）一律 `BundleError`；`read_entrants` 回 (好檔, {sid: warning})，warning 格式
  `entrant:<sid>:bad-sidefile:<例外類別>:<檔名>:<訊息>`；`run_offline` 只併好檔，壞側檔且在池內的 sid **豁免排名池斷言但不 adopt**
  ——該班 X 的 `in_rank_pool` 沿用狀態鏈上早已 adopt 的合格值（驗收者實測與參考一致），只有視窗特徵因少了側檔歷史而不同；
  `fetch_entrants` 把壞側檔 sid 視為無側檔 → 下一班重抓、tmp+replace 覆蓋自癒；壞檔本身不刪、`prune_entrants` 一律留。
  `done["entrants"]` 多 `merged`／`bad` 兩鍵。待辦（驗收者建議）：測試補一條 X 列 `in_rank_pool` 與參考相同的直接斷言；
  `ENTRANT_READ_ERRORS` 含 `TypeError`／`KeyError` 偏寬，`days` 列形狀可在 `entrant_from_payload` 明確驗。

## 7.8 09-27 補跑覆寫 us／fx 事故：`last_dated` 游標須以目標日 T 為界（2026-09-27 使用者裁定「修 bug＋第五次重算覆蓋 09-15～09-24」）

**本節只記 bug 與修法（PR-5a）。09-15～09-24 分數的重算覆蓋是另一個 PR（PR-5b），本節寫成時尚未做——下文任何地方都不表示那十日的分數已修。**

### 7.8.1 現象（三輪，不只 09-27；2026-09-27 主對話實查 main `fb825f5`＋PR-5b 設計員 git 實查，本節表格由 PR-5a 逐 commit `bundle_io.read_bundle` 復核）

**觸發條件（一般化）**：每次「新種子（`cross.json` `last_date`＝09-14）合進 main 之後的第一班 `run_pipeline`，而 main 上**已有**比 09-14 更晚的
原料包（各夜每日班寫的，含 us／fx 增量列）」都會觸發——補跑 09-15 起的每一日都在有更晚包的目錄上跑。09-27 只是第三輪：

| 輪 | 種子（`last_date` 09-14） | 補跑 commit（台北） | 被清空 us／fx 的包（補跑前 → 補跑後，列數 us／fx） |
|----|------|------|------|
| 1 | `a3763e4`（#53，09-21 18:30） | `23748c2`（09-21 22:59，parent＝`a3763e4`） | 09-15 1／1→**0／0**、09-16 1／1→**0／0**、09-17 2／1→**0／0**、09-18 0／1→**4／0**、09-21（新寫）**0／5** |
| 2 | `3cf9c40`（#60，09-23 09:22） | `4484659`（09-23 22:48，parent `52d1639` 的 `last_date` 09-14） | 09-15～18 仍 **0／0**（位元組有變＝其餘欄重抓，列數不變）、09-21 0／5→**5／0** |
| 3 | `87c5691`（#79，09-27 01:39） | `92c5268`（09-27 01:58，跑 09-15／16 後 waiting 09-17；parent `last_date` 09-14→09-16）＋`6645bc6`（09-27 02:44，parent `last_date` 09-16→09-24） | 09-21 5／0→**0／0**、09-22 1／6→**0／0**、09-23 0／1→**0／0**、09-24 1／1→**1／0**；09-15～18 **位元組未變**（第 2 輪已清空，`92c5268` 重寫 09-15／16 為同位元組） |

核對方法：`git log -- runs/collect/2026-09-<d>-daily.json.gz` 列出每份包的全部版本，再對每個 commit `git cat-file -p <c>:<path>` →
`gzip.decompress` → `bundle_io.loads` 數 `len(b.us)`／`len(b.fx)`（另比 blob sha1 判「位元組是否變」）；種子與各補跑 commit 的 parent
以 `data/state/cross.json` 的 `last_date` 核（三個種子皆 09-14；`23748c2^`／`4484659^`／`92c5268^` 皆 09-14、`6645bc6^` 09-16）。
第 1 輪前一版（`a00db40`，09-18 每日班）09-15／16／17／18 分別為 1／1、1／1、2／1、0／1；第 2 輪與第 3 輪之間 09-23 每日班 `56a8972`
寫出 09-22 為 1／6、09-23 為 0／1（fx 6 列＝游標退到 09-14 後的 `(09-14, 09-22]`，見 7.8.2——增量列落到了**晚於**它們日期的包裡）。

- **現行 main（`fb825f5`）的狀態**：`runs/collect/2026-09-{15..23}-daily.json.gz` 的 `us`／`fx` **皆 0 列**、`2026-09-24` 的 `us` 1 列／`fx` 0 列；
  09-14 之前正常。
- 分數（`fb825f5` 實查）：`data/scores/2026-09-{15,16,17}.json` 大盤上爻（swing）三日同值、09-18 起恆 `47.7338`，`line_6_coverage_ratio` 0.5、
  `reweighted` 1——上爻走美股序列（CLAUDE.md 已知坑 3），美股 ring 沒有新列就只剩舊值，之後每日都在這條鏈上續算。
  **第 1 輪（09-21）起分數就已在缺 us／fx 的鏈上算**（由表格推論；第 1、2 輪的分數檔未逐輪核對）。
- 影響面：09-15～09-24 大盤上爻＋其連帶（大盤方向分數→個股 `line_6`，同 §7.6.3／§7.7.1 已觀察到的傳導路徑；個股列受影響的範圍
  **未逐列清點，屬推測**）；線上 `data/web/latest.json` 由這些分數檔產出，**線上分數受影響**。

### 7.8.2 機制（`檔案:行號` 為 `fb825f5`）

- `src/iching/daily_pipeline.py:51-62` `last_dated(root)`：從目錄裡**最新一份**原料包往回找 us／fx 各自最後日期，**不看目標日 T**；
  `:292` `run_pipeline` 對每個補跑日 d 呼叫它、把結果當 `fetch_day` 的 `last_us`／`last_fx`。
- `src/iching/daily_fetch.py:245-256` `fetch_day`：us 查 `[next_day(last_us), T]` 再過濾 `last_us < date ≤ T`（`:245`／`:249`），fx 同（`:254`／`:256`）。
- **一般化**：補跑 T 時目錄裡有日期 ≥ T 的包（**同日包也算**），游標＝從最新一份往回第一份**該序列有列**的包的最後列日期 →
  只要那個日期 ≥ T，`(cursor, T]` 為空，`write_bundle` 把 T 原本有列的包**覆寫成沒有列**；只有當 T 及其後所有包對該序列都沒有列時，
  游標才退到 T 之前，該日拿到 `(更早, T]` 的一段——這就是表格裡非零格的來源：第 1 輪 09-18 us 4（09-15～18 都已清空→退到 09-14→
  `(09-14, 09-18]`）、09-21 fx 5（同理）、第 2 輪 09-21 us 5、第 3 輪 09-24 us 1（09-24 每日班包 us 只到 09-23、fx 已到 09-24——22:30 抓不到美股 T 日收盤，
  `daily_fetch.py:9`；這一格的成因由列數推論、未開包看列日期）。三輪 12 個格子的列數都由這一條規則算得出（上表逐格核對）。
  **全程零警示**——`us:lag` 只在 `latest_us < prev_weekday(T)` 時觸發（`:250-252`），而 `b.us` 空時 `latest_us` 退回 `last_us`（≥ 前一平日）所以不叫。
- 為什麼每日班常態沒踩到：常態 T＝最新包＋1，目錄最新一份就是 T−1，游標自然 < T；§7.6.4 兩次重算覆蓋走 `recompute_from_seed.py`
  ＋`run_offline`（**不重抓、不重寫原料包**），也不經過這條路。**踩到的是「新種子合併後第一班」**——種子把 `last_date` 拉回 09-14、
  目錄裡的包卻留著，三次合併（#53／#60／#79）三次觸發；一旦補跑追到最新日，之後的常態班又回到 T＝最新包＋1，所以每輪之間看起來正常。

### 7.8.3 修法（PR-5a，本節所在 commit）

- `last_dated(root, before: str)`：簽名加 `before`（＝本次 T，必填），**只走訪 `tpe_date < before` 的包**；`run_pipeline` 傳入當日 d。
  - `<` 不是 `<=`：同日舊版包不算，重跑同一天要重抓 `(T−1 包的最後日, T]` 才冪等（測試 `test_rerun_same_day_excludes_own_bundle_from_cursor`
    斷言重跑寫出的包與第一次逐位相同；突變 `<`→`<=` 該測試紅）。
  - T 之前沒有任何含列的包 → `(None, None)`，`fetch_day` 對 None 走 500 日全量的既有語意不動。
  - `prune_bundles` 把被刪包的 us／fx 併進新最舊包的行為不動（`test_prune_bundles_keeps_window_rings_identical` 改帶 `before=K+1` 續驗）。
- 回歸測試（`tests/test_daily_run.py` 末段三支）：①`test_backfill_before_existing_bundles_uses_cursor_before_T` 重現事故形狀——目錄裡有
  T 之後的包、狀態退回 T 之前、對 T 跑 pipeline：`FakeFM` 記到的 us／fx 查詢窗＝`(T 之前最近一份含列的包的最後日, T]`、寫出的 T 包
  us／fx 非空且列日期 ≤ T、與各夜每日班原本那份逐位相同、T 之後的包一個位元組不動（突變：拿掉 `before` 過濾 → 紅）；
  ②同日重跑（上一點）；③正常增量 T＝最新包＋1 的查詢窗與寫出列與改前逐字相同（`test_chain_end_to_end_bitwise` 另以參考
  `read_day` 逐位比整份包，不受影響）。
- **修法不回溯**：已被覆寫的 09-15～09-24 包與其分數不會因這個修法自己好起來（原料包裡的列已經沒了，要重抓）。

### 7.8.4 處置

- 使用者裁定（2026-09-27）原文：「修 bug＋第五次重算覆蓋 09-15～09-24」。
- **PR-5a（本 PR）＝修 bug**：只改 `daily_pipeline.last_dated`／`run_pipeline`、加測試、寫本節；不動任何原料包、分數檔、狀態鏈。
- **PR-5b（另案，尚未做）＝重算覆蓋 09-15～09-24**：要先把那十日的 us／fx 列補回原料包（重抓或由 §7.6 對帳側的參考包補），再依 §7.6.4 的
  重算＋接算流程覆蓋分數與 `cross.json`；方法、data-ref 與驗證另寫在該 PR 的交付紀錄，**不在本節**。
- 結構性註記：這條游標原本隱含「目錄最新一份＝T−1」的前提，常態每日班成立、補跑不成立——凡「用舊狀態在有新產出的目錄上重跑」，
  每個讀目錄推游標的地方都要以 T 為界。`fetch_day` 內其他查詢窗都直接由 T 算（index／price／官方表 `[T, T]`、除權息與三源 `[T−7, T]`、
  月營收／季報以 T 定窗），不讀目錄、不受影響；`run_offline` 重建時本來就只取 `≤ d` 的包（`daily_core.py:519`）。

### 7.8.5 第五次重算覆蓋 09-15～09-24（PR-5b，2026-09-27；使用者裁定「修 bug＋第五次重算覆蓋 09-15～09-24」的後半）

**序號口徑**：本節的「第五次」依重算覆蓋序列計——第一次 `3838ec6`（§7.6.3，09-01～09-15）、第二次 `dbef881`（§7.6.4，09-15～09-16）、
第三次 `5edee86`（PIT 新種子，09-01～09-16）、第四次 `56590b7`（四源復權，09-01～09-18）、**第五次＝本節**（09-15～09-24）。
`docs/P3-CALIBRATION.md` §5 Q8 把 #79（`87c5691`，新種子換血覆蓋 09-01～09-14）稱「覆蓋 PR（第五次）」，那是把 #79 算進去的另一種計法
（#79 的 commit 標題未編號）；兩處各自註明計法，不互改。

**事故**：見 §7.8.1 的三輪表（`23748c2`／`4484659`／`92c5268`＋`6645bc6`），現行 main `fb825f5` 上 09-15～23 八份包的 `us`／`fx` 皆 0 列、
09-24 只剩 us 1 列，09-15～24 分數在缺 us／fx 的鏈上算出（大盤上爻 09-15／16／17 同值、09-18 起恆 61.256558／18.691427／47.733832、
`line_6_coverage_ratio` 0.5、`line_6_reweighted` 1，個股上爻經 `market_direction_score` 連坐）。PR-5a（§7.8.3）只修游標、不回溯。

**B1 還原 us／fx（commit `8fe6918`，原 `94cc52f` rebase 到 §7.8 更正 commit `3b391b4` 之後；兩者 `data/`＋`runs/collect/` 樹相同）**
- 來源＝git 內全部版本的聯集（`git log --all -- runs/collect/<d>-daily.json.gz`，逐版本 `bundle_io.loads` 取 `us`／`fx`，以列日期去重）：
  us 09-15～24 共 8 個美國交易日、fx 09-15～24 共 8 個台北交易日——**無缺口**，同一日期在多個版本出現者列值全部一致（無事後修訂），
  不需 FinMind token、不需 Hetzner cache。實作者與設計員各自從 git 重算一次，分配表（含列值）逐包相同。
- 分配規則：每列只放進「commit 時間最早曾承載它、且包日 T ≥ 列日期」的那份包；種子 09-14 包已有的 09-14 列不重複。結果：

  | 包 | us 列日期 | fx 列日期 | 列來源 commit |
  |---|---|---|---|
  | 09-15 | —（09-14 已在種子包） | 09-15 | `5f1cbcb` |
  | 09-16 | 09-15 | 09-16 | `11168f0` |
  | 09-17 | 09-16、09-17 | 09-17 | `a00db40` |
  | 09-18 | 09-18 | 09-18 | us←`23748c2`、fx←`a00db40` |
  | 09-21 | 09-21 | 09-21 | us←`4484659`、fx←`23748c2` |
  | 09-22 | 09-22 | 09-22 | `56a8972` |
  | 09-23 | — | 09-23 | `56a8972` |
  | 09-24 | 09-23、09-24 | 09-24 | us 09-23←`a36b3f1`、09-24←`6645bc6`（現行）、fx←`a36b3f1` |

- **裁決 B1**（只併 us／fx 兩鍵，其餘 10 鍵維持 `fb825f5` 版；不採「整包換回該夜原版」）：①每份包只動兩鍵，「10 鍵位元組不變」可逐鍵證明；
  ②自驗 ①→② 之間唯一變因＝us／fx（同 §7.6.3 EXP5 的單變因論證）；③10 鍵差異只有 09-15～18 多 2938／7812／7856 三檔興櫃期 `stocks` 列，
  `PitPool.listed()` 在重建時濾掉、對分數零影響，而 PIT 忠實性由池守、不靠包檔內容；④09-21 的「該夜原版」本身就是第 1 輪補跑版，整包換回敘事不乾淨。
- 自驗（`bundle_io.read_bundle` 讀回）：8 份包 10 鍵 `dumps_json` 逐鍵＝`fb825f5` 版；us／fx 序列＝分配表；含種子 09-14 包在內 us／fx 嚴格遞增
  （`_DatedSeries.push` 日期倒退會 raise）；`daily_core.load_bundles`（480 份）＋`rebuild_from_bundles` 走到 09-24 不 raise（載入 8.7 s、重建 51.6 s）。

**B2 合成種子**：`87c5691` 的樹含 1,636 份包（1,628 份 ≤09-14＋09-15～24 八份），`build_world` 會以「有原料包晚於 last_date」拒收，
故做本機 commit `14cc488`（`git worktree add --detach <scratch>/seed5b 87c5691 && git rm runs/collect/2026-09-{15,16,17,18,21,22,23,24}-daily.json.gz && git commit`，
不 push）；**tree sha `9fb777844738a40c0e342224afaab42fe4ffe165`**（同配方必得同 tree，驗收者可重建核對）。種子 `cross.json` `last_date` 09-14、
`params_sha 8ca174ee8bc7`、window 320。

**B3 方法自驗（重算世界配對）**：`scripts/recompute_from_seed.py --seed-commit 14cc488 --data-ref fb825f5 --bundles-ref fb825f5 --from 2026-09-15 --to 2026-09-24 --window 320 --python-check`
（Python 3.12.3；rc 0；manifest sha256 `1ac4bfa136b7ba14bb234161a3d15b7495c20a16caa5e073ab29f80774a09a5a`、summary sha256 `ce75ad4acc4b25a11c639e1024157fb174d805f336b5d916e217e83ac6248955`，兩檔留在 scratchpad `rc5b_1/`）。
結果：8 日 `rows` 全部與 `fb825f5` 相同（每日不同列 0／0 格、只在重算 0／只在現行 0；5,841／5,844／5,838／5,841／5,874／5,856／5,844／5,841 列），
`cross.json` **`cmp` 0**；**8 個分數檔 `cmp` 非 0，差異只有 `diag.elapsed_ms`**（牆鐘耗時，每次執行必不同；`diag` 其餘 12 欄相同）——
驗收條件寫的「8 檔 cmp 全 0」對含牆鐘欄的分數檔**不可能成立**（`fb825f5` 那份自己也帶每日班當時的 `elapsed_ms`），比對要排除該欄；
除此之外沒有任何位元差異。耗時：載入 1,636 份 32.0 s、每日重建 186～203 s、全程約 27 分（與 B4 並行各佔一核）。
結論：主線 data 檔（PIT 池＋四源 factors＋262 份 entrants＋日曆到 09-24）可直接當 data-ref，§7.6.4 的合成 data-ref 坑本案不存在。

**B4 正式重算**：同參數、`--data-ref/--bundles-ref 94cc52f`（＝B1 修補包 commit，rebase 後為 `8fe6918`，data／runs 樹相同）→ 產出 8 個分數檔＋`cross.json`
拷入本 PR（`data/scores/2026-09-{15,16,17,18,21,22,23,24}.json`、`data/state/cross.json`）。每檔 `params_sha=8ca174ee8bc7`、`data_version=fm-20260911-01`；
`cross.json` `last_date=2026-09-24`、`meta` 與 `fb825f5` 相同。manifest sha256 `35634909032b570749631df75e3327866753a7cbfa93b52630f220914ae91c6f`、summary sha256 `d69a9c623759e3b5d679234f7e1ec226ba0ed803d6a7cad5ccfce6a303d3e236`（scratchpad `rc5b_2/`）；rc 0；
載入 34.9 s、每日重建 193～206 s、全程約 27 分。PR 內的檔即該趟輸出的位元組（含該趟的 `diag.elapsed_ms`）；驗收者重跑時 `rows`／`diag` 其餘欄／`cross.json` 應逐位相同、`elapsed_ms` 必不同。

**B5 影響**（新值 vs `fb825f5`）：
- **09-15 `rows` 逐位不變**（5,841 列 0 差；只 `diag.elapsed_ms` 不同）——us asof 仍 09-14（新補的 fx 09-15 列與 us 都不在 ≤T−1 切片內），與設計預期一致。
- **09-16～24 每日 6 列大盤**（2 市場 × 3 期間；驗收條件寫「12 列」，實檔 `diag.n_market_rows` 為 6）`line_6_coverage_ratio` 全 1.0、`line_6_reweighted` 0、`line_6_unknown` 0，
  `line_6` 逐日 7 個相異值（不再跨日恆定）；個股列 `line_6_coverage_ratio` 全 1.0。大盤 `line_6` 新值（tpex／twse；mid／short／swing）：

  | 日 | tpex mid | tpex short | tpex swing | twse mid | twse short | twse swing | 舊值（fb825f5，tpex／twse 同） | 不同列／格 |
  |---|---|---|---|---|---|---|---|---|
  | 09-15 | 42.959873 | 21.647878 | 39.630180 | 43.001232 | 21.718678 | 39.611211 | 同左 | 0／0 |
  | 09-16 | 40.375072 | 14.034529 | 26.665264 | 40.425621 | 14.148456 | 26.642697 | 42.96／21.65／39.63（＝09-15 值） | 5,844／17,600 |
  | 09-17 | 40.167017 | 12.938608 | 30.998377 | 40.221448 | 13.061987 | 30.976346 | 同上 | 5,838／17,458 |
  | 09-18 | 48.901104 | 33.382368 | 42.384108 | 48.915946 | 33.285593 | 42.382132 | 61.256559／18.691428／47.733832（cov 0.5） | 5,841／17,670 |
  | 09-21 | 52.715213 | 38.931781 | 41.229604 | 52.721127 | 38.813285 | 41.237600 | 同上 | 5,874／17,852 |
  | 09-22 | 65.055964 | 62.366779 | 49.005461 | 65.003841 | 62.366779 | 49.024733 | 同上 | 5,856／18,333 |
  | 09-23 | 70.246869 | 85.288656 | 53.423787 | 70.197836 | 85.201814 | 53.445318 | 同上 | 5,844／18,754 |
  | 09-24 | 63.102898 | 81.086778 | 46.700805 | 63.079001 | 81.081545 | 46.720028 | 同上 | 5,841／18,772 |

- 09-16 起**每日全部列**不同（含個股，只在新／只在參考皆 0）：差欄以 `line_6`（全列）、`outer_trigram_score`、`base_score` 為主，
  臨時卦 `king_wen_provisional`／`hexagram_name_provisional`／`lines_provisional` 每日 54～193 列、正式卦 `king_wen`／`hexagram_name`／`lines_formal`／`line_states`
  09-21 起 105～278 列、`streaks` 09-23 起 225 列；09-18 與 09-21 另有 6 列（大盤）`line_6_coverage_ratio`／`line_6_reweighted` 由 0.5／1 變 1.0／0。
- `cross.json`：`last_date` 09-24、`meta`／`schema`／`adv`（amt／last_date／threshold／window）／`market_line2`／`stock_line2` 全同；
  差 **293 項**＝`market_lines` 2（`tpex|short`、`twse|short`）＋`stock_lines` 291（288 個 `|short`、3 個 `|swing`，291 檔各 1 項）。

**B6** `data/web/latest.json`／`timeline.json`＝`scripts/build_web.py --root .` 在本 PR 樹上的輸出（跑兩次位元組相同）。
**B7** 全套 pytest（3.12）：`1710 passed, 20 skipped in 291.15s`，rc 0（在 B1～B6 完成、本節寫入前的樹上跑；`tests/` 沒有任何測試讀 `P2-DAILY-PLAN.md`）（本 PR 無程式改動）。

**被覆蓋版本**：分數 09-15／16＝`92c5268` 版、09-17～24＝`6645bc6` 版；`cross.json`＝`6645bc6` 版；八份包＝`fb825f5` 版（＝第 2／3 輪補跑寫出的版本）。

**時限**：main `cross.json` `last_date` 09-24、**09-25（週五）尚未計分**；Worker 09-28 22:30 台北（14:30 UTC）那班 `upto=09-28` 必含 09-25。
本 PR 若未在該班前合併，09-25 會從污染鏈續算且 us ring 中間有洞（`us_asof` 09-24、`stale_days` 0、famA 照算不降級 → 上爻數值錯但 coverage 1.0，靜默錯）；
屆時覆蓋範圍要延到該班實際跑到的日子，且要先剔除該班包內 ≤09-24 的 fx 列再重算。**本節不表示 09-25 已修**——09-25 由合併後的下一班從本 PR 的 `cross.json` 正常續算。

**結構性缺口（另案，本 PR 不做）**：①~~沒有任何守門檢查「持有包串起來的 us／fx 序列在區間內是否有洞」——本次三輪事故全程零警示，只有事後看分數形狀才發現；
可另案在 `daily_run` 結束時比對 us 日曆與持有包聯集的缺口並 warning~~ → **已做（2026-09-30，§7.8.6）**：`run_pipeline` 在 `prune_bundles` 之後
逐日比對持有包 us／fx 聯集與日曆，有洞只 `::warning::`、不擋班。②「新種子 `last_date` 早於 main 已有包」的補跑流程本身是把每日班當回補用，
PR-5a 修游標後仍會**覆寫**已存在的包（10 鍵以當日 API 重抓），只是不再清空 us／fx。③合併後下一班以本 PR 的 `cross.json`（1,636 份包世界算出）續算，
而 main 只持 480 份包（`BUNDLE_KEEP`）——設計上等價、真實資料上未逐位證明，屬既有狀態非本 PR 新增。

**線上驗證（2026-09-29，合併後第一個交易日的每日班；主對話實查 origin/main，非本地重算）**：

- **09-25／09-28 兩天台灣休市**（使用者 2026-09-28 確認）：09-28 22:30／23:30 台北兩班（run `36436442298`／`36444053944`）皆綠但 no-op，
  log `快照 last_date=2026-09-24，2026-09-28 之前沒有新的交易日（TAIEX 無列）`、`weekday_no_taiex: true`，零 commit。上段「時限」的擔憂**沒有發生**：
  本 PR（`9d87e81`）在 09-28 班之前合併，而 09-25 本來就沒有交易日要算。
- **09-29 兩班**：22:30 班（run `36583121956`）→ `797a855 daily: waiting 2026-09-29`（核心資料未齊、寫 waiting 檔）；23:30 班（run `36590657794`）→
  **`d7f8fc7 daily: 2026-09-29`**，摘要 `status ok`、`pending [2026-09-29]`、`remaining []`、`prune deleted 1 kept 480`（刪 `2024-10-07` 包）、`n_calls 35`；
  `2026-09-29: rows=5850 calls=33 factors+4 pool_changed=False`；commit 內刪掉 `2026-09-29-waiting.json`。
- **游標修正（PR-5a）在生產環境生效的直接證據**：`runs/collect/2026-09-29-daily.json.gz` 的 `us`＝`[2026-09-25, 2026-09-28]` 兩列、`fx`＝`[2026-09-29]` 一列；
  09-24 包 `us` 末列 09-24、`fx` 末列 09-24 → 游標取自 T 之前的包，`(09-24, 09-29]` 的美股／匯率列**零洞**（09-26／27 為美股週末）。
- **上爻**：`data/scores/2026-09-29.json` 六列 `scope=market_index` 全部 `line_6_coverage_ratio` 1.0／`line_6_reweighted` 0／`line_6_unknown` 0，
  `line_6` 與 09-24 逐列不同（twse short 54.5107 vs 81.0815、mid 51.6137 vs 63.0790、swing 44.6758 vs 46.7200；tpex 同型）；
  `diag.n_market_any_unknown` 0、`index_missing` []；`params_sha` `8ca174ee8bc7`、model_version twse `p2-score-engine-2.01697576a7b0`／tpex `p2-score-engine-2.83b5c5dfdb23`。
- **B1 覆蓋物未被再次覆寫**：09-15～24 八份 `-daily.json.gz` 的 blob sha 在 `d7f8fc7` 與 `9d87e81` 逐一相同（`git rev-parse <commit>:<path>` 比對）。
- **未驗到的**：09-29 分數與 Hetzner 參考側的逐位對帳屬 D-3 例行（§7.6.7，`FROM=2026-09-24`），本段只證明「線上那班從本 PR 的 `cross.json` 正常續算、
  上爻不再降級」；結構性缺口①（us／fx 序列洞的守門）當時仍未做，2026-09-30 補上（§7.8.6）。

### 7.8.6 us／fx 序列洞守門（2026-09-30；§7.8.5 結構性缺口①；只警示不擋班）

**判準**（`src/iching/daily_pipeline.py` `series_gaps(bundles, us_calendar, tpe_calendar)`，純函式、可離線測；`bundles`＝`daily_core.load_bundles`
的 `[(tpe_date, DayBundle), …]` 或 repo 根）：取持有包 `us`／`fx` 首欄日期的聯集 U／F，`us_gaps`＝`data/calendar_us.json` 的 `dates` 在
`[min U, max U]` 內不在 U 的日；`fx_gaps`＝`data/calendar_tpe.json` 的 `dates` 在 `[min F, max F]` 內不在 F 的日；**逐日**比對，不是
`calendar.calendar_gaps`／`calendar_covers` 的月密度（缺一半以上才算）——§7.8.1 那種連續 7 個交易日的洞（09-15～23）只佔 9 月的三分之一，
月密度判準看不見（測試以此為突變：改成 `calendar_gaps` 即紅）。fx **多出**日曆的日不算洞、只計 `fx_extra`（匯率有台股休市日的報價）。
U 或 F 為空 → 該側 `gaps` 空但 `us_empty`／`fx_empty` 為 True（**空序列本身就是洞，不得靜默算成 0 缺**）。另回 `us_span`／`fx_span`（首末日）、
`us_n`／`fx_n`、`n_bundles`。

**呼叫點**：`run_pipeline` 在 `prune_bundles` 之後、`status="ok"` 之前呼叫**一次**，**只在有 `done` 的路徑**（noop／waiting 路徑不加、summary 不帶鍵），
結果進 `summary["series_gaps"]`；任一側非空或 `*_empty` → `log("::warning::[daily] us／fx 序列洞 …")`（GitHub annotation 單行：每側缺日總數、區間、
前 `SERIES_GAPS_SHOW`＝10 個缺日，全量在 summary）。`scripts/daily_run.py` 在 summary JSON 之後再印同一句、前綴換成 `[daily 摘要] `
（annotation 已由 `run_pipeline` 的 `log=print` 進 stdout 一次，不重複），**rc 仍 0**。

**只警示不擋的理由**：每日班不能因守門自身失效而缺席（同 §7.3 原料包／intraday 歸檔「務必維持 return 0」的立場）——守門整段 `try/except`，
例外記進 `summary["series_gaps"]["error"]` 並另出一行 `::warning::…守門失效（本班未判定，不擋班）`；**絕不 raise、絕不改 rc、不改任何產出檔**、
不改既有 summary 鍵的值（測試以 `summary` 鍵集合＝改前＋`series_gaps` 守）。洞的修法（重抓或由 git 版本聯集還原，§7.8.5 B1）本來就是人工另案，
擋班只會讓分數也缺席。

**讀包成本**：不再讀全部持有包——沿用迴圈內已載入的 `bundles`（`DC.load_bundles`，最後一個補跑日那次）＋`prune_bundles` 的結果：沒刪＝原列表；
有刪＝尾端 `kept` 份、只重讀被改寫的新最舊那一份（`_held_after_prune`）；列表與磁碟數量對不上時退回整批重讀。測試 `test_series_gaps_guard_after_prune_matches_disk`
以 `keep=40` 真的修剪，斷言沿用結果與「修剪後從磁碟整批重讀」逐位相同。

**現況實查（origin/main `d17ccc7`，480 份包，對真實日曆跑純函式 8.6 s）**：us 813 日 `2023-07-03`～`2026-09-28` **0 缺**；fx 805 日
`2023-06-21`～`2026-09-29` **0 缺**、`fx_extra` 10（10 個 fx 日不在台北日曆，不算洞）；`format_series_gaps` 回 None（乾淨）。

**測試**（`tests/test_daily_run.py` 末段四支，沿用 `world`／`FakeFM`／`_run`）：①`test_series_gaps_guard_reproduces_incident_shape`——K+1～K+4 正常寫包後
把 K+2、K+3 兩份包的 us／fx 直接改寫 gz 成空列（事故形狀），對 K+5 跑 → `us_gaps`／`fx_gaps` 恰為那兩日、log 恰一行 `::warning::`、分數落地；再由入口腳本跑 K+6 →
rc 0、stdout 一行 annotation＋一行 `[daily 摘要]`；②`…_clean_on_normal_increment`——正常增量兩側皆空、無 warning、summary 鍵集合＝改前＋`series_gaps`、
noop／waiting 不帶鍵；③`test_series_gaps_pure_function`——合成 3 份包（一份 us 空、fx 多一個非台北日曆日）、整側為空、repo 根＝列表、超過 10 個缺日只列前 10；
④`…_after_prune_matches_disk`（上段）＋守門自身丟例外時只記 `error`。**突變實測**：拿掉 `run_pipeline` 的守門呼叫 → ①②④ 紅（`KeyError: 'series_gaps'`）；
逐日比對改 `calendar_gaps` 月密度 → ①③ 紅（2 日洞 `us_gaps` 回 `[]`）。

**已知限制**：①只看**持有包**的聯集——被 `prune_bundles` 刪掉的歷史不看（新最舊包只留末 `window` 日，區間下限隨修剪推進）；②fx 用台北日曆是**必要非充分**：
匯率休市日不在台北日曆內時看不出（`fx_extra` 只是計數）；③us 日曆由每日班以**抓到的 us 列**追加（`append_calendar("us", bundle.us)`），抓空時序列與日曆一起缺，
區間**尾端**的洞兩邊都看不見——它擋的是 §7.8.1 那種「中間被清空」的形狀，不是「最新一班沒抓到」（後者由 `daily_fetch` 的 `us:lag` 警示負責）；
④國定假日不處理（日曆本身是交易日曆，不受影響；但 `calendar_tpe.json` 若漏日，該日就不會被判洞）。

**首次線上（2026-09-30 22:30 班，run 36729572445 → `f521392`）**：summary `series_gaps`＝
`us_span [2023-07-05, 2026-09-29] us_n 813 us_gaps [] us_extra 0`、`fx_span [2023-06-26, 2026-09-30] fx_n 805 fx_gaps [] fx_extra 10`、`n_bundles 480`
——兩側皆空、**無 `::warning::`**。09-30 包 `us` 0 列（22:34 美股 09-30 尚未收盤）——與 09-23 包同形，屬時序常態：us 序列由後續包補、補不上時洞守門會看見。
**為什麼不是 `03e2005` 那班（run 36677793256，台北 14:2x，09-29 落地）**：該班 summary **沒有 `series_gaps` 鍵**——守門位於 `prune_bundles` 之後、
`status="ok"` 之前（`prune_bundles` 呼叫 `daily_pipeline.py:413`、守門 `:417-424`、`status="ok"` `:427`），而該班 09-29 落地後接著對 09-30 判 waiting 早退（`:384-386`）在它之前。
**已知限制⑤**：「有 done 但以 waiting 收尾」的班不跑洞守門（同段的 `prune_bundles` 亦不跑），由下一個以 ok 收尾的班補看；當晚 22:30 班即是。

### 7.8.7 借券餘額完整度守門（2026-09-30；池內覆蓋率 < `SHORT_SALE_MIN_COVER` 即 waiting；使用者裁定）

**事故事實**（主對話 2026-09-30 實查）：09-29 23:30 班（run `36590657794` → `d7f8fc7`，§7.8.5）log `原始列數 short_sale=1301`——切片**非空**，
舊守門 `daily_fetch.py` `need("short_sale", bool(short))` 只驗非空 → 放行寫包。寫出的 `runs/collect/2026-09-29-daily.json.gz` 池內 `short_sale_balance`
非 None **1,056／1,973 檔＝0.535**；09-22～24 為 1,868／1,973、1,865／1,971、1,865／1,971（≈0.946）。全部 480 份持有包「非空／池內檔數」比：
min 0.535（就是 09-29）、次低 0.885（2024-12-18）、p5 0.887、中位 0.90、max 0.948。分數影響：`ind_short_sale_change` 對窗內 NaN 回 Missing
（`stock.py` `ind_short_sale_change` 一段），09-29 個股 `line_5_reweighted` 由 ~600 列變 **2,821 列**；D-3 例行第一輪報告
`origin/hetzner/parity-2026-09-29:runs/parity/2026-09-24_2026-09-29.txt` 列 09-29「stocks 814 檔不同 short_sale_balance 參考有值 repo=null」
——那不是計分器的 bug，是每日班拿到半份借券切片還照寫包。

**判準**（`src/iching/daily_fetch.py` 純函式 `short_sale_covered(stocks)`／`short_sale_partial(covered, n_stocks, min_cover)`，`fetch_day` 內呼叫；
門檻 `config.SHORT_SALE_MIN_COVER = 0.8`，`Fetcher.__init__` 參數 `short_sale_min_cover` 預設取它）：`covered`＝**池內有價量列**（＝`DayBundle.stocks` 的鍵）
且 `short_sale_balance` 非 None 的檔數——用剛建好的 `b.stocks` 算、不另打 API；借券切片**非空**且 `covered < len(b.stocks) × 0.8` → `warnings` 記
`short_sale:partial(<covered>/<n>)`、`counts` 新增 `short_sale_covered`、`need("short_sale", …)` 判缺 → **waiting、不寫包、`cross.json` 不動**
（與 `stocks` 截斷守門同語意，缺項名稱仍是 `short_sale`，waiting 檔 `missing` 含它）。**嚴格 `<`**：恰等於門檻放行（5 檔覆蓋 4 檔＝5×0.8 放行，測試以此為突變）。
切片**整個為空**走既有 `bool(short)` 那條＝`missing`、**不另記 partial 警示**（空與半份是兩種形狀，log 要分得出來）。`scripts/daily_run.py` 不必改（waiting 路徑既有）。

**門檻依據**：0.8 離歷史最低 0.885 有 8.5 個百分點、離事故 0.535 有 26.5 個百分點，兩側都有餘裕；不取更高（0.85 只剩 3.5 個百分點，池結構變一點就誤擋整班）、
不取更低（0.6 距事故只剩 6.5 個百分點，同型事故切片再多回幾百列就漏過）。**對真實包套判準**（`git show ead0f92:runs/collect/<d>-daily.json.gz` 直接算）：
09-29 `1056/1973` → partial（擋）；09-22 `1868/1973`、09-23 `1865/1971`、09-24 `1865/1971` → 放行；歷史次低 0.885 亦放行。
生產值由 `tests/conftest.py` `ORIG_SHORT_SALE_MIN_COVER` 守（`test_short_sale_min_cover_production_guard`，改壞 config 必紅）。

**只做 short_sale（使用者裁定範圍）**：margin 同一口徑的分布 **min 0.868、09-22～24 與 09-29 皆 0.939**，沒有出過事、也沒有半份切片的樣本；
inst（長格式、每檔多列）與 shareholding 的常態覆蓋未量。備查，不設守門——沒有事故形狀就定門檻等於憑印象（CANON 第 4 條）。

**與 §7.8.6 的分工**：§7.8.6 看**歷史序列有沒有洞**（持有包 us／fx 聯集對日曆逐日比對，只警示不擋）；本節看**當日一份切片完不完整**（抓取層、擋班）。
前者擋不住 09-29（那天 us／fx 都齊、洞在 `stocks` 欄內），後者也看不到中間被清空的包。兩道並存。

**代價**：FinMind 借券餘額晚落地（或先落地半份）的日子，該日 22:30／23:30 兩班都判 waiting → **當日分數缺席、等下一班補跑**（catch-up 路徑既有，`--max-days`）；
現行只有兩班，若 23:30 仍是半份就要等隔日 22:30。Worker 07:10 補叫班屬另案 PR-C。09-29 本身**沒有回頭重算**（本 PR 只加守門）：那份包與分數留在 main，
要修得走 §7.8.5 同型的「重抓該日借券 → 重寫包 → 從 09-24 `cross.json` 重算」，另案裁定。

**測試**（`tests/test_daily_run.py` 末段三支；合成 DB 刻意沒有借券表，由 `_short_sale_fm` 包一層 FakeFM 合成池內若干檔的借券列，`fetcher_for` 改 `required` 可覆寫）：
①`test_short_sale_partial_cover_writes_waiting`——只回 5 檔中 3 檔 → `fetch_day` `missing==["short_sale"]`、`warnings` 含 `short_sale:partial(3/5)`、
`counts.short_sale_covered==3`；入口腳本 rc 0、summary `status waiting`、waiting 檔 `missing==["short_sale"]`、不寫包、`cross.json` `last_date` 不變、
repo 其餘檔位元組不變；補齊 5/5 再叫 → 包落地（包內 5 檔借券全非 None）、waiting 刪除、`last_date` 推進。②`test_short_sale_cover_threshold_is_strict_less_than`——
4/5 放行、3/5 擋、純函式對 `(1056,1973)`／`(1865,1971)` 各判 partial／放行、切片全空＝missing 不記 partial。③生產常數守門。
**突變實測**：`need` 改回 `bool(short)` → ① 紅；`<` 改 `<=` → ② 紅（4/5 被擋）。

**首夜線上（2026-09-30）**：22:30 班（run 36729572445 → `f521392`）job log 原始列數 `short_sale` 2232、`short_sale_covered` 1865、`stocks_in_pool` 1971
→ 覆蓋 1865／1971＝**0.946**（與 09-22～24 同量級），`警示 無`（無 `short_sale:partial(`），落地 `daily: 2026-09-30`，5,886 列（5,880 個股＋6 大盤）；
`data/scores/2026-09-30.json`（blob `a3341ee`）`line_5_reweighted` 合計 **642**（與 09-24 的 600、重算後 09-29 的 604 同量級）、大盤 6 列六爻 coverage 1.0、diag `n_in_pool` 826。
prune：刪 2024-10-08、留 480（最舊 2024-10-09）、`first_us` 320／`first_fx` 320——合 §7.6.7 表推演「補 09-30 時刪 10-08」。23:30 班（run 36737197042）no-op
（`last_date=2026-09-30`，status noop，`weekday_no_taiex`），無 commit。**首夜守門未被觸發**（0.946 遠高於 0.8）——只證明放行路徑在生產環境如常，partial→waiting
那一支的證據仍是測試 ① 與上段對 09-29 真實包的離線判定。守門本身的**首次線上實跑**其實更早：run 36677793256（`03e2005`，台北 14:2x）09-29 切片 `short_sale` 2232／`short_sale_covered` 1867／`stocks_in_pool` 1973
→ 0.946 放行、`警示 無`；同班 09-30 切片 `short_sale` 0（`short_sale_covered` 0）→ 走「核心資料未齊」missing 路徑（12 項缺）而非 partial，與設計「切片全空仍走 missing 不記 partial」一致。
**早晨補叫班首次觀察（10-01 台北 07:10，live-v2 `ICHING_AM_CRON` 首次線上）**：daily.yml run 36789714445 於 23:10:52Z（台北 07:10:52）以
`workflow_dispatch` 觸發（本 workflow 無 GH cron，dispatch 只可能來自 Worker，故 `dispatchRoleForCron` 攔到 `iching` 路由、未落到 frame）；
`[daily] 快照 last_date=2026-09-30，2026-10-01 之前沒有新的交易日（TAIEX 無列）→ no-op`，summary `status noop`／`weekday_no_taiex true`，無 commit
——09-30 已由前晚 22:30 班落地，早晨班依設計 no-op（約 25 秒）。「23:30 仍 waiting → 早晨續算」那條路徑尚未有實例，等下一次真的發生再登錄。

### 7.8.8 第七次重算覆蓋 09-15～09-30（晚到事件 1563／6949；2026-10-01 使用者裁定「不太耗時間就回捲重算」）

**序號口徑**：沿 §7.8.5 的重算覆蓋序列——第五次 `9d87e81`（§7.8.5，09-15～09-24）、第六次 `03e2005`（§7.6.7 B4，09-29 回捲後由生產路徑重抓）、**第七次＝本節**（09-15～09-30）。

**起因（§7.6.7 ⑤ 兩檔的成因，2026-10-01 查明）**：1563／6949 ex_date 2026-09-07 **不是除權息**，是裁定 #51（09-18）才接進來的三源事件——兩檔 08-27～09-04 停牌、
09-07 恢復買賣（1563 收 66.0→79.5；6949 收 1490.0→67.1）。晚到機制：09-18 前每日班不抓三源；09-18 起抓取窗 `[T−7, T]` 永遠不含 09-07 → repo `data/factors.json`
14 個版本皆無此兩列（零列，`update_factors` 的 keep-first 不是障礙，`daily_pipeline.py:130-134`）。由 §7.6.7 報告 ⑤ 的參考累積係數反推單筆：
1563＝66.0／84.66＝0.7796（減資，capred band `[0.02, 1.01]` 內）、6949＝1490.0／74.5＝**20.0**（面額 10→0.5＝1 拆 20，**推測、由價格與係數兩證據**；超出 split／parvalue band
上限 12 → `build_factors` 的聯集 band 計入 anomalies **但不丟列**，`factor_sources.py:154-161`／`:171-172`）。

**B1 補入兩列（`data/factors.json` +2，`sources` 不動）**：追加 `["1563","2026-09-07",66.0,84.66]`、`["6949","2026-09-07",1490.0,74.5]`（4 欄形狀同既有列，以 `daily_core.write_json`
寫回、與 `update_factors` 追加在檔尾的形狀相同；blob `49fe9cb`，被覆蓋版 `6dbbc43`）。`load_factors_file` 守門（`daily_core.py:153-160`）通過：rows 11,155→11,157、stocks 2,012 不變、
`anomalies` 3→**4**（＝6949 那筆，係數 20.0 > `FACTOR_BAND_ANY` 上限 12.0；只計數、列照用）。累積係數：1563 `[…, 1.107564131220663, 0.8634447514831534]`、
6949 `[1.011174628709316, 20.22349257418632]`——末值與 §7.6.7 報告 ⑤「參考=0.8634447514831534」「參考=20.22349257418632」**bitwise 相等**。
**兩列由參考累積係數反推；2026-10-01 已以 Hetzner `cache/prices.db` 原列核對相符、不需 amend**：`raw_cap_reduction` 1563 2026-09-07 ClosingPriceonTheLastTradingDay 66.0／PostReductionReferencePrice 84.66（Reason「Cash refund」）；`raw_split_price` 6949 2026-09-07 type「面額變更」before_price 1490.0／after_price 74.5。`raw_price_daily` 1563 08-27～09-04 無列（停止買賣期）。

**B2 合成種子**：同 §7.8.5 B2 配方——`87c5691` 樹去掉 `runs/collect/2026-09-{15,16,17,18,21,22,23,24}-daily.json.gz` 八份（本次以臨時 index `git read-tree 87c5691` →
`update-index --force-remove` → `write-tree`，不 checkout），**tree sha `9fb777844738a40c0e342224afaab42fe4ffe165`＝§7.8.5 B2 記載值**（同配方同 tree，核對通過）；
本機 commit `1d3bfe8`（分支 `tmp/r7-seed`，父 `87c5691`，不 push）。種子 `cross.json` `last_date` 09-14、`params_sha 8ca174ee8bc7`、window 320，原料包 1,628 份（2020-01-02～2026-09-14）。
**data-ref**＝`5c50b9b`＋B1 的 `factors.json` 的臨時本機 commit `6eac7ec`（分支 `tmp/r7-dataref`，tree `9bee5b3`，與 `5c50b9b` 只差 `data/factors.json` 一檔，不 push）；
**bundles-ref**＝`5c50b9b`（main；區間 10 份包＋種子 1,628 份＝重算世界 1,638 份）。

**B3 重算**（Python 3.12.3，venv312；rc 0）：
```
scripts/recompute_from_seed.py --repo <wt> --seed-commit 1d3bfe853cea6534a44d71fd7e28c570e2ea8840 --data-ref 6eac7ec465222f60a5b1ff9034d44928bb7077f4 \
  --bundles-ref 5c50b9b5cf7cdb95fe3c7a0c3efe12f39a2011b8 --from 2026-09-15 --to 2026-09-30 --window 320 --python-check --out <scratch>/r7_out
```
manifest sha256 `b74a4d4ae947a5c0158f51bc82ba7298088e609cf26fd525242664d18b13039a`、summary sha256 `65338c7998a5a8a98a8cdeb453c83c2e3d939fbe27edd7fdbc2b463f3e947771`
（scratchpad `r7_out/`）。載入 1,638 份 29.9 s、每日重建 172.8～182.1 s、全程 30 分 05 秒（05:09:33Z～05:39:38Z）。區間 10 個交易日（09-25／09-28 休市）、每日
`只在重算 0／只在現行 0`、`diag` 差欄（除 `elapsed_ms`）**無**；每檔 `params_sha=8ca174ee8bc7`、`data_version=fm-20260911-01`、`model_version` twse `p2-score-engine-2.01697576a7b0`／
tpex `p2-score-engine-2.83b5c5dfdb23` 不變。產出 10 個分數檔＋`cross.json` 拷入本 commit；PR 內的檔即該趟輸出的位元組（含該趟 `diag.elapsed_ms` 10,000～11,601 ms；被覆蓋版 11,882～13,031 ms）。
驗收者重跑時 `rows`／`diag` 其餘欄／`cross.json` 應逐位相同、`elapsed_ms` 必不同（同 §7.8.5 B3 的結論）。

**B4 影響（新值 vs `5c50b9b`；實作者以獨立腳本（scratchpad `r7_impact.py`，直接讀 `git show 5c50b9b:` 與產出檔）重算一次、與 recompute 自印的逐日計數相符）**：

| 日 | 列數（舊＝新） | 不同列／格 | 不同列 twse／tpex | twse 大盤 `line_2` 舊→新（mid／short／swing） | 大盤六列 `line_6`（tpex mid／short／swing；twse 同序） |
|---|---:|---:|---:|---|---|
| 09-15 | 5,841 | 1,212／3,787 | 1,212／0 | 10.681619→10.724564／7.298919→7.298919／7.298919→7.298919 | 42.959873／21.647878／39.630180；43.001232／21.718678／39.611211（**舊＝新**） |
| 09-16 | 5,844 | 3,219／9,880 | 3,219／0 | 19.768589→19.738715／39.083373→39.016134／32.787720→32.711258 | 40.375072／14.034529／26.665264；40.425621／14.148456／26.642697（舊＝新） |
| 09-17 | 5,838 | 3,234／9,997 | 3,234／0 | 32.197652→32.167917／62.448779→62.416536／49.276924→49.214831 | 40.167017／12.938608／30.998377；40.221448／13.061987／30.976346（舊＝新） |
| 09-18 | 5,841 | 3,234／10,069 | 3,234／0 | 46.944733→46.909892／77.587566→77.557549／66.639043→66.602171 | 48.901104／33.382368／42.384108；48.915946／33.285593／42.382132（舊＝新） |
| 09-21 | 5,874 | 3,246／10,025 | 3,246／0 | 48.365191→48.330443／65.800772→65.769864／55.498390→55.423173 | 52.715213／38.931781／41.229604；52.721127／38.813285／41.237600（舊＝新） |
| 09-22 | 5,856 | 3,240／9,900 | 3,240／0 | 45.597089→45.653724／46.596332→46.566118／42.537316→42.455748 | 65.055964／62.366779／49.005461；65.003841／62.366779／49.024733（舊＝新） |
| 09-23 | 5,844 | 3,237／9,893 | 3,237／0 | 40.145140→40.204766／40.081493→40.051555／38.437483→38.405451 | 70.246869／85.288656／53.423787；70.197836／85.201814／53.445318（舊＝新） |
| 09-24 | 5,841 | 3,228／9,865 | 3,228／0 | 34.031007→33.971426／35.316101→35.286524／36.184339→36.153163 | 63.102898／81.086778／46.700805；63.079001／81.081545／46.720028（舊＝新） |
| 09-29 | 5,850 | 3,245／9,914 | 3,243／2 | 26.019039→26.045798／29.426482→29.397712／29.040908→29.010789 | 51.622432／54.398430／44.673846；51.613660／54.510676／44.675827（舊＝新） |
| 09-30 | 5,886 | 3,256／9,880 | 3,252／4 | 43.766772→43.732679／75.223515→75.192951／70.246883→70.213185 | 44.489672／33.850024／43.515782；44.489310／33.950121／43.508587（舊＝新） |

- **大盤六列 `line_6` 十日全部舊＝新**（驗收條件預期「大盤六列 line_6 新舊值」會變，**實測不變**）：大盤上爻吃的是 us／fx（§7.8.5 B5 那條鏈），本次只動個股復權價，
  碰不到它；coverage_ratio 1.0／reweighted 0 亦不變。**實際傳導鏈＝個股 line_2（1563／6949 自身）→ twse 廣度 → twse 大盤 `line_2`／`line_3`／`inner_trigram_score`／
  `base_score`（大盤 twse 三列每日只差這 4 欄）→ 全體 twse 個股的 `line_6`**（個股上爻族 A `ind_market_direction` 吃 `market_direction_score`＝大盤**當日 T** 的六爻加權 `direction_score`（`replay_step.py:120`／`aggregate.py:118`；T−5 的是另一欄 `line2_score_t_minus_5`，只供 `flag_breadth` 用——2026-10-01 驗收更正，原寫「大盤二爻 T−5 歷史」是錯的），
  `src/iching/score/stock.py:3`／`:678`、`replay_step.py` 檔頭）。所以 09-16 起每日 ≈ 全部 twse 個股列（3,216～3,249 列＝twse 個股列數 3,2xx −3～+3）不同、tpex 側 0 列；
  09-15 只有 1,212 列——twse 大盤 `line_2` 當日只有 mid 變（short／swing 7.298919 不變），故 twse mid 1,078 列全變＋swing 91／short 43 列（1563／6949 自身與同產業
  `line_3` 連帶）。
- **差欄分布**（列數）：09-16 起 `line_6` 3,216～3,249、`outer_trigram_score` 3,214～3,246、`base_score` 3,118～3,150（三欄＝上爻連坐）；`line_3` 92～213、
  `inner_trigram_score` 90～200（同產業相對強弱）；`line_2` 7～13、`line_4` 4～6、`line_5` 1（09-15～21）；臨時卦 `king_wen_provisional`／`hexagram_name_provisional`／
  `lines_provisional` 4～7 列、正式卦 `king_wen`／`hexagram_name`／`lines_formal`／`line_states` 09-16 起 4～6 列、`streaks` 0～6 列、`overheated`／`overheat_cap_applied`
  09-16 各 3 列。09-15 以 `base_score` 1,166／`outer_trigram_score` 1,123／`line_6` 1,121 為主。
- **tpex 側 6 列（09-29 `6236` mid／swing、09-30 `6236` mid／short／swing、`2941` mid）只差最後一個二進位位**（`line_2`／`inner_trigram_score`／`base_score` 差 ≤3e-14（最大 2.84e-14，09-30 `6236` swing `line_2`；2026-10-01 驗收實測更正原寫的 ≤2e-14），
  例 09-30 `2941|mid` `line_2` 48.25670021611146→48.25670021611147）——**成因未查**（推測：某個跨市場聚合的浮點加法順序隨 twse 側數值改變而變；量級是 ulp、不是訊號）。
  它們也進了 `cross.json` 的 `stock_line2`（下一條）。
- **1563／6949 自身（③方向）**：1563 三期間 `line_2` 每日**下修 19～30 分**（09-15 short 63.2751→36.0967、swing 76.7161→53.7749、mid 76.0762→56.6029；09-30 mid
  77.4629→50.9811），`base_score` 隨之下修 8～21 分，正式卦 short 09-16 起 34→51（09-22～29 為 54→51、09-30 為 34→55）、swing 09-16 起 43→58（09-21 起 34→51）、mid 09-18 起 43→58；
  6949 三期間 `line_2` 每日**上修 11～43 分**（09-15 short 28.4342→48.2455、mid 34.4046→57.1102；09-30 mid 20.1081→63.2481），mid 正式卦 09-16 起 24→11。
  判讀：係數 <1 把 1563 停牌前價格縮到 0.78 倍，09-07 的 66→79.5 不再是「相對歷史跳升 +20%」；係數 20 把 6949 停牌前 1490 縮到 74.5，1490→67.1 不再是「−95% 崩跌」
  （屬 AI 研判、與數字方向一致）。兩檔 `line_6` 只隨大盤二爻微動（≤1.5 分）。
- **`cross.json`**：`last_date` 09-30、`meta`／`schema`／`adv`（4 鍵）／`market_lines`（6 鍵）全同；差 **18 項**＝`market_line2` 3（`twse|mid`／`twse|short`／`twse|swing`）
  ＋`stock_line2` 10（1563×3、6949×3、6236×3、2941 mid）＋`stock_lines` 5（1563×3、2247 mid、6949 mid；2247 汎德永業＝1563 同產業「汽車工業」）。

**B5** `data/web/latest.json`／`timeline.json`＝`scripts/build_web.py --root .` 在本 commit 樹上的輸出（跑兩次 sha256 相同：latest `fe37bef9…`、timeline `8f3a4f8d…`）。
**B6** 全套 pytest（3.12.3，清 `__pycache__`，不 `| tail`，B1～B5 完成後、本節寫入前的樹上）：`1737 passed, 20 skipped in 295.94s`，rc 0（`tests/` 沒有任何測試讀 `P2-DAILY-PLAN.md`；本 commit 無程式改動）。**程式零改動**；`docs/pre-registration.md` §0 已知缺陷④列**不動**（凍結內容），只在本節登錄。

**被覆蓋版本（`5c50b9b`）**：分數 09-15 `a1987ec`、09-16 `be28add`、09-17 `c9cdf55`、09-18 `ce49d79`、09-21 `8dff35b`、09-22 `ce2d9aa`、09-23 `87acdcd`、09-24 `530ba42`、
09-29 `68dd85d`、09-30 `a3341ee`；`cross.json` `f64d591`；`factors.json` `6dbbc43`；web `9556a80`／`7f22d79`。**原料包一個位元組不動**：09-15～24 八份 blob
`636d962`／`645bcc3`／`f0c7f21`／`e2a6022`／`8b682bd`／`19283b2`／`2fff652`／`f0bcae6`（＝§7.8.5 B1 版）、09-29 `73ee428`、09-30 `a5268f7` 在本 commit 與 `5c50b9b` 逐一相同
（`git diff --stat 5c50b9b -- runs/ data/pool.json data/fundamentals.json data/calendar_*.json data/entrants` 為空）。

**殘留（本次不修，登錄）**：
- **09-07～09-14 六個交易日**（09-07／08／09／10／11／14）分數與狀態鏈**未重算**：帶現行 `params_sha 8ca174ee8bc7` 的最早快照是 `87c5691`（last_date 09-14），回捲起點上限＝09-15；
  那六日 repo 側與 Hetzner 參考側**兩側皆缺該事件、彼此一致**（D-3 兩輪 ⑤ 只在 09-15 起出現）。連帶的是**種子狀態本身**：`87c5691` 的 `cross.json`（二爻歷史、遲滯、streaks）
  是無事件世界算出的，本次重算從它起算——價格 ring 由 1,628 份種子包以補齊後的 factors 重建、是對的，但 ≤09-14 的二爻歷史與遲滯狀態帶著無事件值進入 09-15 之後的
  T−5／遲滯視窗。要連這段也修得從更早的種子（舊指紋）換血，使用者未裁定、不做。
- 兩列的 before／after 為反推候選值（上文 B1），已於 2026-10-01 與 Hetzner 原列核對相符（見 B1）。

**下一輪驗收指標**：D-3 例行 parity（FROM ≥ 09-15）的 **⑤ 應為 0**（1563／6949 不再「只在參考」），⑤⑥連帶隨之縮為純 ⑥ 傳導；09-15～09-30 的 ④ 仍應為 0。
若 ⑤ 仍報這兩檔＝Hetzner 原列與候選值不同，回頭 amend B1 並重跑本配方。

**自驗（本 commit，依驗收條件第 3 條）**：①`cross.json` `last_date` 2026-09-30、`meta`／`schema` 逐字不變 ✓；②十日 rows 數與被覆蓋版相同（5,841／5,844／5,838／5,841／
5,874／5,856／5,844／5,841／5,850／5,886），只在單側＝0 ✓；③1563／6949 方向見 B4 ✓；④十份原料包 blob 與 `5c50b9b` 相同 ✓；⑤pytest `1737 passed, 20 skipped`，rc 0 ✓；⑥影響表＝B4 ✓；
⑦manifest／summary sha256 見 B3、被覆蓋 blob 清單見上、`elapsed_ms` 已排除 ✓。tblcheck 本檔 0。

### 7.8.9 第八次重算覆蓋 2026-10-20（6467 興櫃轉上市，10-21 每日班 `DailyCoreError` 中止；2026-10-21 使用者裁定「清 6467＋重算 10/20」）

**序號口徑**：沿 §7.8.8——第七次＝§7.8.8（09-15～09-30）；10-08 的 A 重匯（§7.6.7 刷新輪登錄末）是 Hetzner 匯出種子＋分數，不走本序列的「repo 種子離線重算」，**不計入**（序號為主對話／實作者判斷，非裁定）。
**範圍**：只重算 **2026-10-20 一日**（＝狀態鏈上唯一被污染的一日）。結構守門（PR-B）不在本節。

**事故**：6467（泰合）興櫃轉上市。FinMind `TaiwanStockInfo` 的 10-20 版有 6467 的 `emerging` 一列＋`twse` 兩列、**日期皆 2026-10-20**（10-19 版只有 `emerging` 一列、不是池候選）
→ `universe._transition_seq` 同日平手走 `_pick` 第 ③ 層「優先 twse」→ 轉換表 `((None,'twse'),)`＝**整段歷史皆上市**。10-20 班因此：①把 10-20 原料包首見的 6467 當新入池檔，
寫側檔 `data/entrants/6467.json.gz`（`2025-06-27`～`2026-10-19`，320 日）；②重建時興櫃期成交值依「上市」計入 `adv_score`，`run_offline` 把它 `adopt` 進 `cross.adv`（60 格、合格）；
③`data/scores/2026-10-20.json` 出 6467 三列（twse、`in_rank_pool`=1、`base_score` null）、排名池 791 檔。依 Q12「興櫃時期一律不在池」，②③本來就不對。
10-21 版快照：`emerging` 列日期 10-20、`twse` 兩列 **2026-10-21** → 轉換表 `[[None,'emerging'],['2026-10-21','twse']]`（＝正確）。10-21 班重建時 6467 在 10-21 前不累積成交值，
`rebuild_from_bundles` 的排名池斷言（`src/iching/daily_core.py:438`）報 `2026-10-21 的排名池不一致：原料包重算 786 檔 vs 狀態快照 787 檔（只在快照 ['6467']）` → `daily_run` rc 2，
**之後每班都會同樣失敗**（鏈上 6467 的 deque 合格 60 日內都不會自己消失）。

**重現（離線、零網路）**：以 `dd5f93d` 樹＋真實 10-21 `TaiwanStockInfo` 池檔（下稱「10-21 池」，診斷時以免 token 匿名呼叫實抓，4,346 列）跑 `daily_pipeline.run_pipeline`，
當日原料包以 10-20 包改標 10-21 頂替（stub fetcher；不打網路）→ 上句 `DailyCoreError` 逐字重現。

**處置**（全部走既有正規路徑，程式零改動）：
- **B1 池**：`data/pool.json` 換成 10-21 池（擇「真實 10-21 池」而不是「在 10-20 池上只改 6467」，理由：①不手造快照列；②兩份池導出的 `PitPool` 只差 6467 的轉換表——
  10-20 池→10-21 池的列差異只有 3,326 列 `date` 10-20→10-21（揮發欄；其中 6467 的兩列 `twse` 正是改變其轉換表的那兩列）、加兩檔 `emerging`（7946、7957，非池候選），靜態成員／產業與其餘轉換表全同；③10-21 班 `update_pool` 拿到同一份快照時判「pool 不變」，
  下文 sim 實測 `pool不變`）。代價：`pool.json` 的 `date` 欄是 10-21，比 `cross.json` `last_date`（10-20）新一天——該欄是揮發欄、不進簽章、不影響計分。
- **B2 重算**（Python 3.12.3，`scripts/recompute_from_seed.py`，rc 0）：種子＝`712b0f3`（10-19 每日班 commit；`cross.json` `last_date` 2026-10-19、`params_sha cb3f2d905846`、原料包 480 份
  2024-10-28～2026-10-19，＝10-20 班計分時持有的集合減去 10-20 當天那一份）；data-ref＝`dd5f93d` 樹只把 `data/pool.json` 換成 10-21 池的臨時本機 commit `0603362`（不 push；其 pool／factors／fundamentals／
  calendar／entrants 與本 commit 相同，故**重現時 `--data-ref` 直接給本 commit 即可**，此時「vs 現行分數檔」應為 0 差異）；bundles-ref＝`17cf8c7`（10-20 每日班 commit；10-20 原料包 blob 與 `dd5f93d` 相同）。
  ```
  scripts/recompute_from_seed.py --repo . --seed-commit 712b0f3 --data-ref <本 commit 或 0603362> --bundles-ref 17cf8c7 \
    --from 2026-10-20 --to 2026-10-20 --window 320 --python-check --out <scratch>/r8_out
  ```
  manifest sha256 `35a3707aa589d9649ab064aae3d6cb290380fa5dfaef0da150911301a40c13dd`（data-ref＝`0603362` 那趟）；481 份包重建約 55 s、`entrants_adopted` 空（**6467 不再被 adopt**）。
  **方法自驗**：同配方但 data-ref＝`17cf8c7`（原 10-20 池）→ 10-20 `rows` 與 main 逐列相同（同 5,853／不同 0）、`diag` 只差 `elapsed_ms`、`cross.json` 與 `17cf8c7` **位元組相同**——證明配方重現了原 10-20 班，
  差異只來自池。**重跑**：同配方第二趟 `cross.json` 位元組相同、分數檔除 `diag.elapsed_ms` 外相同、manifest sha256 相同。本 commit 的分數檔＝第一趟輸出位元組（含該趟 `elapsed_ms`）。
- **B3 側檔 `data/entrants/6467.json.gz`：保留、不刪**（主對話計畫寫「刪除或重產」；實作查證後改判）。`entrant_candidates` 看的是**靜態池**＋原料包首見日（`daily_core.py:354-362`），不看 T 日市場；
  10-21 池的靜態池同樣含 6467、10-20 包同樣首見 6467，所以正確池下 10-20 班**同樣會**抓同一份側檔（`fetch_entrant` 只吃靜態 meta，6467 的產業／名稱兩池相同）——即「重產」的結果就是現檔。
  側檔留著無害：`feed.day_records`／`WindowCache` 走 PIT `members`／`listed`，10-21 前 6467 是 `emerging`、側檔的興櫃期列不進任何計分與排名池（本次重算 `adv` 無 6467、`entrants_adopted` 空即證）；
  10-21 起 6467 上市後依 Q12 從零累積 ADV，60 日後才進排名池。刪掉的話 10-21 班會重抓（5 次 API）寫回同一份。
- **B4 網頁產物**：依 `daily.yml` 順序 `build_indicators.py --root . --git-ref 712b0f3` → `build_web.py --root .` → `build_events_web.py --root .`。`--git-ref 712b0f3`：10-20 班計分後修剪掉
  2024-10-28 並改寫 2024-10-29，當班的 ind 是以修剪前集合重建的，`712b0f3` 持有該集合（§7.6.7 末「離線重算後重產網頁產物」的 PR-75f 說明）。**方法自驗**：在 `17cf8c7` 樹上同指令重跑 ind＋web，產物與
  `17cf8c7` 逐檔位元組相同（git status 空）。本次 ind「不同列 0」（逐列守門）。`ev/` 68 檔全變，**其中 66 檔與 6467 無關**：`dd5f93d` 的 `ev/` 是 PR #135 以 10-19 為 T 建的（`date` 2026-10-19），
  在 `dd5f93d` 樹上原樣重跑 `build_events_web.py` 就會 68 檔全變；與「原樣重跑」相比，本 commit 只差 `ev/64.json`／`ev/market.json`（6467 不在 `latest.json` → 本站涵蓋 2790→2789）。
  **`data/web/status.json` 不重產**：它要每日班的 `--summary`，離線沒有；不帶 summary 跑會寫成 `summary_missing` 降級＝假訊號。其餘輸入（`latest.date`／分數日／ind 日）仍是 10-20、不變，下一班自然覆寫。

**B5 驗證（10-21 班不再中止）**：同上「重現」的 sim，世界換成本 commit 樹（`data/pool.json`＝10-21 池）→ `run_pipeline` **status ok**、10-21 分數 5,853 列（6467 10-21 起為 twse 三列、`in_rank_pool` 皆 0）、
`pool不變`、`entrants=0 calls=0`、修剪 1 份。對照組（`dd5f93d` 樹＋同一份 10-21 池）同 sim 仍報上述 `DailyCoreError`。**限制**：sim 的 10-21「原料包」是 10-20 包改標，只證明排名池斷言與鏈的形狀，
不證明 10-21 分數值；真實 10-21 由合併後的每日班續算。

**B6 影響（新值 vs `17cf8c7`／`dd5f93d` 的 10-20；scratchpad `r8_impact.py` 直接讀兩檔）**：

| 項目 | 舊 | 新 |
|---|---:|---:|
| 列數 | 5,853 | 5,850（少 6467 twse mid／short／swing 三列；舊三列 `base_score` 皆 null、`in_rank_pool` 1） |
| 不同列（皆 twse）／格 | — | 3,240／9,934（tpex 0） |
| 差欄（列數） | — | `line_6` 3,237、`outer_trigram_score` 3,234、`base_score` 3,155、`line_3` 156、`inner_trigram_score` 149、`line_2` 3（＝twse 大盤三列） |
| 最大差 | — | `line_6` 0.2617（4155 swing 41.4538→41.7154）、`line_3` 0.0926（4746 short）、`outer` 0.0872、`base_score` 0.0390（4155 mid）、`inner` 0.0309、大盤 `line_2` 0.0058（twse short 10.210079→10.215893） |
| 正式卦（`king_wen`／`lines_formal`／`line_states`）翻轉 | — | **0** |
| 臨時卦翻轉 | — | **0** |
| `diag` | `rank_pool_size` 791、`n_in_pool` 789、`n_stocks` 1,949、`n_stock_rows` 5,847、`n_stock_any_unknown` 69 | 790／788／1,948／5,844／68 |
| `params_sha` | `cb3f2d905846` | `cb3f2d905846`（不變） |

傳導鏈同 §7.8.8：6467 退出 twse 排名池 → twse 廣度／產業 → twse 大盤 `line_2`（`line_3` mid／swing）→ 全體 twse 個股上爻族 A（`line_6`）。量級 ≤0.27 分、卦零翻轉。
`cross.json`：`meta`／`last_date`／`schema` 不變；`adv.amt` 去掉 6467（舊 60 格）、`stock_line2`／`stock_lines` 去掉 6467 三鍵、`market_line2` twse 三鍵末值隨大盤 `line_2` 變；其餘逐位相同。
**被覆蓋版本（`dd5f93d`）**：分數 `423c6bd`、`cross.json` `ad887ea`、`pool.json` `e3ad5c7`、`latest.json` `2c0430b`、`timeline.json` `5a82815`。**原料包一個位元組不動**（`runs/` 零 diff）。

**Hetzner parity 預期**：參考路徑的池是靜態最新快照（§7.7），下一輪 D-3 例行對帳若 FROM ≤ 10-20：10-20 的 repo 側是本節重算版；參考側若以含 6467 轉換表的新快照重播，6467 在 10-21 前同為不在池、應一致；
若參考快照是 10-20 版（6467 整段 twse）或未刷新到含 6467，10-20 會出現 6467 相關的 ⑦／①連帶與 twse 大盤列差異——屬池快照差，**不是本次重算錯誤**（推測，未實跑）。

**PR-B 待做（本節不做；已於 §7.8.10 處理）**：①結構守門——快照同日出現 `emerging` 與 `twse`／`tpex` 平手時，`_pick` 第 ③ 層「優先 twse」會把整段歷史判成上市（本事故的根因形狀），需在 `_transition_seq`／`update_pool`
層偵測並處置（設計待 PR-B）；②`daily.yml` 失敗才轉紅燈步驟的 `if` 條件（主對話計畫列為「紅燈 if bug」，具體內容由 PR-B 查證；實作者只觀察到 `build web 失敗才轉紅燈` 的 `if:` 缺 `!cancelled()`、與其餘三支不同，未判定是否即為該 bug）。

**自驗**：U1 `src/ scripts/ .github/ tests/` 零 diff ✓；U2 重算兩趟一致、方法自驗與原 10-20 班逐位相同 ✓；U3 sim 10-21 status ok、對照組仍 `DailyCoreError` ✓；U4 新 10-20 無 6467 列、`params_sha` 不變、影響表＝B6 ✓；
U5 pytest（3.12.3，清 `__pycache__`）`2097 passed, 24 skipped`，rc 0 ✓；U6 CANON 區塊 sha256 不變 ✓。

### 7.8.10 上市轉換守門＋紅燈 if 誤報修正（PR-B，2026-10-21 使用者裁定「加守門、不改池語意」）

**範圍**：§7.8.9 末「PR-B 待做」兩項。**不改**：計分、`universe._transition_seq`／`_pick` 的「同日優先上市」tie-break、`POOL_SEMANTICS`、
`model_version`／`params_sha`（指紋實算不變，見下）、`build_status`（C 方案見末段）。Hetzner 參考路徑零改動。

**A. 守門（`src/iching/daily_core.py`）**
- **位置**：`rebuild_from_bundles` 的 T 日排名池斷言（§7.8.9 事故報錯處）。新參數 `pool_reset_ok`：不一致的檔（兩側對稱差、扣 entrants 豁免）若在此集合，
  **且新池下重算的（只吃到 T−1）60 日成交值為空**，才**不拒算**、記 `diag["pool_transition_reset"]`；不在此集合的不一致**照舊** `DailyCoreError`（訊息只列不可歸因者）；
  在此集合但重算歷史**非空**者也拒算，訊息標「上市轉換嫌疑但重算歷史非空，需人工處理（見 §7.8.10）」（見下「已知限制」②）。
  `pool_reset_ok` 預設空集合＝與守門前逐字相同的行為。
- **判準（可歸因於池轉換表變動）＝`transition_suspects(pool rows, pool, 持有原料包日期, T)`**，兩條任一成立：
  ①本次池的轉換表有生效日 `e` 落在 `(最舊持有包日期, T]`——重建區間內該檔市場桶（含 Q12 興櫃期不在池）改變，快照一改（轉換日不同、或原判沒有轉換）重建 ADV 就與狀態鏈分岔；
  ②本次快照該檔有**同一 `date` 跨市場平手**（≥2 個不同 `type`；6467 的 10-20 快照 `emerging`＋`twse` 同日）——轉換表取決於第 ③ 層 tie-break，下一份快照很可能改判。
  **為什麼不是「比舊池 vs 新池」**：`cross.json` 不記錄它在哪一份池快照下累積（只有 adv／二爻／遲滯），而 `data/pool.json` 在 `update_pool` 時就被覆寫、
  失敗那班照樣可能被 commit（本檔 §7.4.1 waiting 說明），下一班就看不到舊池——只看本次池的判準在重跑時才穩定。
  **只在不一致時才查**：判準本身不觸發任何動作；沒有不一致的日子輸出與守門前相同（B3 實測逐位相同）。
- **重設（`reset_stock_state`，＝#138 手工清法的程式版）**：刪該檔 `stock_line2`／`stock_lines` 的 `<sid>|<h>` 鍵與 `cross.adv` deque；
  每日班只會走到「重算為空」（新池下 T 前不在池，例 6467）→ 不留 deque（新增 `AdvTracker.drop`），T 起從零累積（非空 `adopt` 分支只留給人工處理用）。大盤列 `market_*` 不動。新入池檔若之後成為 entrants 豁免檔，照既有 §7.7 流程。
- **記錄**：`run_offline` 每日 `days[i]["pool_transition_reset"]`（恆有、空 list＝未觸發）；`run_pipeline` 觸發時印
  `::warning::[daily] <T> 上市轉換守門：[...]`，`summary["done"][i]["pool_transition_reset"]` 恆有，頂層 `summary["pool_transition_reset"]` 只在觸發時出現（未觸發時 summary 鍵集合不變）。
- **已知限制**：①判準是「可能歸因」不是證明：2026-10-21 實池下 ① ∪ ② 共 121 檔（多為近兩年興櫃轉上市／上櫃的 77xx 等），這些檔若因**其他原因**不一致也會被重設而非拒算；
  但重設值＝新池下的重算值（＝參考路徑同池會算出的值），只會讓狀態鏈更接近參考；整條鏈斷掉時通常大量非嫌疑檔一起不一致，仍會拒算。
  ②**只自動處理「重設後新池重算歷史為空」的形狀**：新池下該檔 T 前不在池（例 6467），參考路徑同池重播時它也是 T 起才有狀態，重設後與參考層逐位一致（B1）。
  重算歷史**非空**時（雙向皆可能：「只在重算」＝新池判它較早在池；「只在快照」但新池轉換日落在 (T−60, T) 內＝T 前有部分在池日），參考路徑在那些日子
  會累積遲滯／二爻狀態，重設會把它們清掉、與參考層分岔，違反約定 7 兩層 parity → **改為拒算、交人工**（錯誤訊息見上）。
  這條收窄是**主對話依約定 7 的預設、非使用者裁定**，使用者可改（例如改成重設並接受數日遲滯差，或另寫依新池重播該檔狀態的處理）。
  **〔2026-12-08 加註〕本條已被 §7.8.11 取代**：使用者裁定這種形狀也要自動處理（7710 事故，每日班停擺 8 個交易日）。現行行為＝重算歷史非空者依新池重播，做不到才重設並 adopt；上面「拒算、交人工」與 A 段「在此集合但重算歷史非空者也拒算」的敘述只留作沿革。
  ③已被舊池污染、已發布的日子（例 10-20）守門不回頭修，仍需 §7.8.9 那種重算；守門只保證之後的班不中止。
  ④轉換生效日從區間內被挪到區間外、且新快照無平手的情形不算嫌疑（仍拒算）——推測極少見，未實見。
- **兩層 parity**：Hetzner 參考路徑（`replay_step.step` 逐日接續、`replay_scores.py` 全量）**沒有**「重建 vs 狀態鏈」的斷言——狀態就是同一份池下逐日算出來的，
  不存在兩份池的分岔，所以不需同步；本守門只在每日班「狀態鏈＋新池重建」這一層才有意義。計分函式、`step`、指紋都沒改，兩層分數的 parity 前提不變；
  被重設的檔的值改成「新池下重算」，與參考路徑（同一份新池重播）同向。既有 parity 測試 `tests/test_daily_core.py::test_daily_chain_bitwise_equals_reference`（合成世界每日班＝參考逐位相同）在本改動下照過。

**B. 紅燈 if 誤報（`.github/workflows/daily.yml`）**：status／ev／ind 三支「失敗才轉紅燈」原為 `${{ !cancelled() && steps.X.outputs.ok == '0' }}`。
每日班 rc≠0（如 §7.8.9 的 rc 2）時三支 build 步驟依隱含 `success()` 被跳過、`outputs.ok` 不存在＝null；GitHub 表達式 `==` 在型別不同時兩邊轉數字（null→0、'0'→0），
於是條件成立、多亮「build 失敗」紅燈（誤報；真因只有每日班那則）。2026-10-21 事故當時實際多亮**兩則**（status、ind；ev 紅燈步驟隨 #135 `dd5f93d` 於台北 10-22 00:02 才合併，依 commit 時間推斷事故那班的 workflow 尚無此步）；
以現行 workflow（status／ev／ind 三支）會是三則。修正＝三支都加 `steps.X.outcome == 'success'`。web 紅燈無狀態函式（隱含 success()），
前置失敗即跳過，不受影響、維持原狀。`tests/test_daily_run.py::test_daily_workflow_red_light_ifs_require_success_outcome`：凡帶狀態函式且引用 `steps.<id>.outputs.ok` 的 if
必含同 id 的 `outcome == 'success'`，並以依官方鬆散比較規則寫的小求值器證明「舊寫法被跳過也成立」「新寫法被跳過不成立、ok=0 成立」。

**C. status.json**：本 PR **不改**（最小可接受）——守門觸發只進 summary 與 `::warning::`。方案（未實作、待裁定）：`build_status` 讀 `summary["pool_transition_reset"]`，
非空時 `degraded` 加代碼 `pool_reset`（＝「本日有個股因上市轉換重設狀態鏈」），前端 `ST_CODE_TXT` 同步加中文；或只進 `note`。理由：重設不影響其他檔，不必降級整站狀態，但要看得見。

**驗證（2026-10-21，Python 3.12.3；sim＝10-20 原料包改標 10-21、stub `stock_info` 回真實 10-21 `TaiwanStockInfo`，零網路）**：
- B1：`dd5f93d` 樹（舊 cross 含 6467 60 格）＋新程式 → status ok、`pool_transition_reset=['6467']`、5,853 列；對照「`dd5f93d` 樹手工清 6467（adv／二爻／遲滯三處）＋舊程式」：
  `cross.json` **位元組相同**、10-21 分數檔除 `diag.elapsed_ms` 外相同。對照「`2810c21` 樹＋舊程式」：10-21 分數檔除 `elapsed_ms` 外相同（5,853 列 0 差異）；
  `cross.json` 只差 `market_line2` 的 twse 三鍵——那是 10-20 歷史格（`dd5f93d` 舊池值 vs §7.8.9 重算值），不是守門造成。舊程式在 `dd5f93d` 樹同 sim 仍報 `DailyCoreError … 只在快照 ['6467']`。
- B2：`2810c21` 樹在 `cross.adv` 注入與轉換無關的 1103（滿窗 1e12）→ 新程式仍 `DailyCoreError … 只在快照 ['1103']`。
  單元測試另證：嫌疑檔重算歷史非空（合成世界：快照把某合格檔改成區間中段才上市）→ 拒算、訊息含「需人工處理」，不落任何檔。
- B3：`2810c21` 樹（無轉換變動）新舊程式同 sim：`cross.json` 位元組相同、分數檔除 `elapsed_ms` 外相同；`params_sha` `cb3f2d905846`、`model_version` twse `p2-score-engine-3.4b5db7fc6f6d`／tpex `p2-score-engine-3.15407a6adb13` 不變。

### 7.8.11 上市轉換嫌疑檔「重算歷史非空」改為自動處理（7710 事故；2026-12-08 使用者裁定）

**事故**：每日班自 2026-11-26 晚間起每班同一行中止（主對話提供：連續 39 班；本節未另查 Actions 紀錄）：
`[daily 中止] DailyCoreError: 2026-11-26 的排名池不一致：['7710'] 上市轉換嫌疑但重算歷史非空，需人工處理（見 §7.8.10）（只在重算 []／只在快照 ['7710']）`。
`data/state/cross.json` `last_date` 停在 2026-11-25，待補 11-26、11-27、11-30、12-01～12-04、12-07 共 8 個交易日。

**裁定（2026-12-08，使用者）**：§7.8.10 已知限制②的保守預設（重算歷史非空 → 拒算、交人工）改掉——**這種形狀也要自動處理，不得再讓整站停擺**；
接受該檔在轉上市前後幾天的狀態可能與 Hetzner 參考路徑有幾日差異。

**根因（已驗證；證據＝git 歷史與本機重算，2026-12-08）**
1. **7710 不是 11-26 才上市**。`data/pool.json` 裡 twse 兩列的 `date` 是快照日（揮發欄，每天被改寫成抓取日：`f8d87e9`＝10-30、`1b98407`＝11-02、`56cb0b8`＝11-16、
   `a30a967`＝11-24、`3c448fc`＝11-26），不是上市日。`TaiwanStockInfo` 首次出現 7710 的 twse 列是 **2026-10-27** 那一班的快照（`2ac8352`），原料包也是 10-27 起才有 7710
   （當日成交值 1.91 億；興櫃期在狀態鏈 deque 的 38 格為 0.1～25.6 百萬、末五日 4～15 百萬——2026-12-16 依驗收量測更正，原寫「約 0.1～0.15 億」偏粗）。**推測**：實際上市日＝10-27（未對官方公告查證）。
2. **10-27 那一班的快照是 6467 的同一個形狀**（§7.8.9）：`emerging`＋`twse` 兩種 type **同日（10-27）平手** → `_pick` 第③層「優先 twse」→ 轉換表 `((None,'twse'),)`＝整段歷史皆上市。
   該班因此寫了側檔 `data/entrants/7710.json.gz`（`2025-07-02`～`2026-10-22`、240 日，全是興櫃期成交列），重建時興櫃期成交值依「上市」計入，`run_offline` 把 60 格 `adopt` 進 `cross.adv`；
   當日分數檔出 7710 三列（twse、`in_rank_pool` 0、`line_2` 有值）。依 Q12 這些本來就不對。
3. **10-28 起快照改判**：`emerging` 列日期凍在 10-27、twse 列日期逐日前移 → 轉換表 `((None,'emerging'),('2026-10-28','twse'))`（生效日＝興櫃列日期+1 曆日，比推測的實際上市日晚一天；
   屬 `_transition_seq` 的既有口徑，本節不改）。重建自此只從 10-28 起累積 7710 的成交值。
4. **為什麼潛伏 21 個交易日才爆**：狀態鏈上那條被污染的 deque（60 格＝38 格興櫃期＋10-27＋之後的在池日）滿窗但 60 日均值低於門檻 3,000 萬，兩側都「不合格」→ 排名池斷言逐日通過
   （所以 10-28 的 §7.8.10 守門沒有被觸發的機會：它只在不一致時才查）。上市後成交值逐日把均值墊高：11-24 收班後 29,853,085.7、**11-25 收班後 30,109,014.8 ≥ 門檻** →
   11-26 班狀態鏈判 7710 合格，重建側只有 21 格（10-28～11-25）不滿窗 → 「只在快照 ['7710']」；7710 是嫌疑檔（判準①：生效日 10-28 落在持有包區間內）、重算歷史 21 格非空 → 落進 §7.8.10 限制②的拒算分支。
   側檔在、狀態鏈滿窗 → 也不在 entrants 豁免內（豁免只給 `len(cross.adv 歷史) < window` 的檔）。
5. **同日兩筆 twse、產業別不同（`電子工業`／`電腦及週邊設備業`）與本事故無關**：同 type 不構成跨市場平手（判準②要 ≥2 個不同 type），`_pick` 第②層剔母類取 `電腦及週邊設備業`；
   這個形狀自 10-27 起每一份快照都有。真正的肇因形狀是第 2 點那一天的 `emerging`＋`twse` 同日平手。
6. **同型潛伏檔還有一檔**：以現行池重建到 11-25、逐檔比對狀態鏈 deque，T 日在池的檔中「兩側 deque 不同且非全零」的只有 7710 與 **7867**（10-30 快照同日平手 `f8d87e9`、轉換生效日 10-31；
   狀態鏈 60 格、均值 697 萬，重建 18 格）。其餘 56 檔差異都是「狀態鏈 60 格全 0、重建無 deque」（兩側皆不合格，無害；**推測**是快照仍留列但已無成交的檔，未逐檔查）。7867 日後若在重建滿窗前均值過門檻，會觸發同一條路徑並自動重播。（2026-12-16 依獨立驗收更正：原寫「或重建滿窗時」應不成立——重建滿 60 格那天兩側 deque 是同一批在池日、不會分岔，屬推論未實跑；所以 ADV 污染約在 2027 年 1 月下旬自行消失，但那時遲滯殘留不會被重播修掉。驗收實測 7867 的已發布遲滯自 11-02 起與同池參考不同：11-25 狀態鏈 `7867|mid` 第 2、3、4 爻與 `short`／`swing` 第 4 爻為 `yin`，參考為 `None`。）

**做法（`src/iching/daily_core.py`；計分函式、`step`、指紋、池語意、tie-break、參考路徑零改動）**
- `rebuild_from_bundles`：嫌疑檔一律不拒算，`diag["reset_history"]` 改放新池重算的（只吃到 T−1）成交值 deque（空或非空）；新增選用參數 `on_day(日期, wc)`（每日 ingest 後呼叫；省略＝不呼叫）。
  **不可歸因的不一致照舊 `DailyCoreError`**（判準與訊息未動）。
- `run_offline` 依重算歷史分流：
  - **空**（新池下 T 前不在池，例 6467）→ `reset_stock_state`，與 §7.8.10 逐字相同。
  - **非空且可重播** → **重播**（`replay_plan`＋`replay_stock_state`＋`adopt_replayed_state`）：把 T 之前的持有包再重建一遍，自該檔新池下第一個在池日起，每日在一份**空的** `CrossDayState` 上跑
    `replay_step.step`（＝唯一的計分入口；個股迴圈經 `_StepView` 縮到要重播的檔，不另寫一份計分流程），取其 `stock_line2`／`stock_lines` 的 `<sid>|<h>` 鍵換進狀態鏈，ADV 採新池重算的 deque。
    空狀態就夠的理由：個股計分只讀自己的二爻歷史／遲滯（起算日前不在池＝參考路徑同樣是空的）與當日大盤 `direction_score`，後者只由視窗算出（大盤二爻 T−5 只進旗標、不進分數）。大盤列與其他個股的狀態不讀不寫。
  - **非空但不可重播** → **重設並 adopt 重算的 ADV**（二爻歷史與遲滯自 T 重新起算）。不可重播的三種情形與留痕代碼：`listed_at_oldest_bundle`（新池下最舊持有包當天就在池——狀態早於持有包，
    沒有確定起點，例：上櫃轉上市）、`replay_start_not_warm`（起算日之前的持有包不足 `window`＝320 份——那幾天的視窗不保證與參考相同）、`replay_failed:<例外類別>`（重播本身拋錯；只記類別、不記內容，不中止）。
- **留痕**：`run_offline` 每日 `days[i]["pool_transition_detail"]`＝`{sid: {mode: "replay"|"reset", adv_days, [replay_from, replay_days] | [reason]}}`（恆有、空 dict＝未觸發），`pool_transition_reset` 照舊＝全部被處理的檔；
  `run_pipeline` 的 `::warning::[daily] <T> 上市轉換守門：[...] … → 重播 [...]…；重設 [...]（…原因 {...}）` 分列兩種，`summary["done"][i]["pool_transition_detail"]` 恆有，
  頂層 `summary["pool_transition_detail"]`＝`{日期: {...}}` 只在觸發時出現（未觸發時 summary 頂層鍵集合不變）。`build_status`／`status.json` 不改（§7.8.10 C 段方案仍未實作）。
- **成本**：觸發當班多一趟重建（本機 sim 整班 56 s → 約 97～124 s）＋每個重播日一次只含大盤與該檔的 `step`。未觸發的班零額外成本。

**驗證（2026-12-08，Python 3.12；sim＝§7.8.10 手法：`c654a57` 樹的 480 份原料包、把 11-25 包改標成 T、stub `stock_info` 回現行 `data/pool.json` 的列，零網路）**
- V1 重現：修正前程式（`c654a57`）同 sim → 逐字重現上列 `DailyCoreError`。
- V2 修正後：status ok、5,862 列、`pool_transition_detail={'7710': {'mode':'replay','adv_days':21,'replay_from':'2026-10-28','replay_days':21}}`、`::warning::` 一行。
- V3 對照組 B（**手工把 7710 的狀態改成「完整 `step`（不經 `_StepView`）自 10-28 起在空狀態上逐日算出的值」＋新池重算 ADV，再用修正前程式跑**）：`cross.json` **位元組相同**、分數檔除 `diag.elapsed_ms` 外相同（5,862 列 0 差異）
  ——`_StepView` 縮迴圈不改任何數值。
- V4 對照組 A（手工清掉 7710 的 adv／二爻／遲滯＋修正前程式；清掉後 7710 走 entrants 豁免、ADV 被 adopt 成同一組 21 格）：非 7710 的鍵與列全同；7710 自身差 4 處——
  `stock_line2` 三鍵（重播＝9 格歷史；清法＝只有 T 一格）、`stock_lines['7710|short']` 第四爻（重播 yin／清法 yang）→ 分數檔只差 1 列的 1 欄（`7710 short` 的 `line_states` `-nnnyn`／`-nnyyn`）；`adv.amt` 兩邊相同。
- V5 重播值 vs 事故前狀態鏈（11-25）：二爻歷史三鍵 9 格**全同**、遲滯 `short`／`mid` 全同；差兩處——`adv.amt['7710']` 60 格→21 格（後 21 格相同，去掉的 39 格＝38 格興櫃期＋10-27），
  `stock_lines['7710|swing']` 第四爻 `yin`→`None`（`yin` 是 10-27 那班在整段上市的錯誤歷史下定的；新池下 10-28 起該爻一直無分數，參考路徑同池＝`None`）。
- V6 非嫌疑檔仍拒算：對照組 A 的世界再把 1103（轉換表恆定、無平手）的 ADV 竄改成滿窗 1e12 → 修正後程式仍 `DailyCoreError … 只在快照 ['1103'] … 狀態鏈已斷`。
- V7 無不一致的日子輸出不變：對照組 A 的世界（無不一致）新舊程式各跑一趟 → `cross.json` 位元組相同、分數檔除 `elapsed_ms` 外相同。
- V8 連續第二天：V2 的世界接著跑 T+1（同手法）→ status ok、`pool_transition_reset=[]`、不再觸發。
- V9 指紋實算（修正前／後程式各自算）：`model_version` twse `p2-score-engine-3.4b5db7fc6f6d`／tpex `p2-score-engine-3.15407a6adb13`、`params_sha` `cb3f2d905846`，前後相同。
- V10 補跑路徑（`--max-days 5`）：`run_pipeline` 的切日與逐日迴圈未改；`tests/test_daily_run.py::test_catch_up_limit_and_pool_change` 等照過。第一個補跑日觸發重播、存檔，其後各日以新狀態續算（V8）。
- 單元測試（`tests/test_daily_core.py`，合成世界）：`test_guard_replays_nonempty_history_equals_reference`——重播後該檔的 adv／二爻歷史／遲滯與 T 日三列分數＝**同池參考路徑**（另建一份 cache、`replay_scores` 全程）逐位相同，
  其餘鍵與列＝「手工清掉該檔、不觸發守門」那趟逐位相同，隔日不再觸發；`test_guard_falls_back_to_reset_when_replay_impossible`（視窗未暖／重播拋錯 → 重設＋留痕、例外內容不外洩）；
  `test_replay_plan_and_step_view`；`test_pipeline_records_replay_in_summary_and_warning`（入口層留痕）；既有 `test_guard_still_rejects_non_transition_mismatch`、
  `test_guard_resets_transition_and_equals_manual_clean`、`test_daily_chain_bitwise_equals_reference` 照過。原 `test_guard_rejects_suspect_with_nonempty_history`（守舊行為）已由上列第一支取代。

**已知限制**
1. **sim 不證明 11-26 的分數值**：T 日原料包是 11-25 包改標，只證明斷言、重播與狀態鏈的形狀；真實 11-26～12-07 由合併後的每日班補算。
2. **重播的「與參考相同」有前提**：(a) 起算日之前要有 ≥320 份持有包（否則走重設）；但每日班平常的 parity 還靠後 160 份的停牌／缺口餘裕，重播日離 T 越遠餘裕越少——
   停牌多的檔若影響廣度／產業特徵，那幾天的大盤 `direction_score` 可能與參考有微差（**推測**，未量化；7710 這次只回看 21 日、餘裕 139 日）。(b) 基本面橋以現行 `fundamentals.json` 回看，
   晚到資料與「產業中位數非 PIT」（裁定 #73 B）會使回看日的輸入與當日實際不同。(c) 轉換生效日是 `_transition_seq` 的口徑（興櫃列日期+1），可能比實際上市日晚一天（7710：10-28 vs 推測 10-27）——參考路徑同池也是這個口徑，兩層一致，但與事實差一天。
3. **重設（退路）的代價**：該檔二爻歷史 9 日內不完整、遲滯自 T 重新起算，與參考路徑有數日差（裁定接受）。
4. **判準仍是「可能歸因」**（§7.8.10 限制①照舊）：嫌疑檔因其他原因不一致也會被重播／重設而非拒算；處理後的值＝新池下的重算值，方向上更接近參考。整條鏈斷掉時非嫌疑檔一起不一致，仍拒算。
5. **不回頭修已發布的日子**：見下「已發布資料」；潛伏中的污染（例 7867）要等不一致浮現才處理——未不一致的日子刻意零動作（輸出逐位不變的硬約束）。
6. Hetzner 參考路徑沒有這條斷言也沒有這個分流（狀態本來就是同一份池逐日算的），不需同步；下一輪 D-3 parity 若 FROM ≤ 10-27，7710／7867 在 10-27／10-30 與 7710 `swing` 第四爻（至 11-25）會出現池快照差造成的差異（**推測**，未實跑）。

**已發布資料（11-25 以前）受影響的範圍**（已驗證的部分＋未量化的部分；範圍外，記 `docs/backlog.md`）
- 10-28～11-25：排名池斷言逐日通過 ⇒ 狀態鏈與新池重建的排名池一致，**其他個股與大盤不受 7710 那條 deque 影響**；7710 自身只有 `swing` 第四爻遲滯是 10-27 的殘留（V5），`in_rank_pool` 皆 0。
- **10-27（7710）與 10-30（7867）各一日**：該檔以「整段上市」身分進 twse 母體（含興櫃期歷史），是 §7.8.9 的 10-20 同型污染；兩檔當日都不在排名池，對 twse 廣度／產業特徵與其他個股的影響**未量化**（需 §7.8.9 那種種子重算才知道）。

**合併後的確認步驟（下一步由使用者合併；高風險級）**
1. 合併後第一班（Worker 22:30／23:30 或 07:10 dispatch，或手動 dispatch `daily.yml`）log 應有：`[daily] 待補 N 個交易日，本次只跑前 5 日（2026-11-26～2026-12-02）…`、
   `::warning::[daily] 2026-11-26 上市轉換守門：['7710'] … → 重播 ['7710']…`，且**沒有** `[daily 中止]`；commit 後 `data/state/cross.json` `last_date`＝`2026-12-02`、新增 `data/scores/2026-11-26.json`～`2026-12-02.json` 五檔。
2. 第二班補完其餘日子：`last_date`＝當時最後一個資料已齊的交易日（12-07，或 12-08 若該日資料已落地）；此後每班回到一日一檔。
3. 該班 log 的 JSON 摘要行（`daily_run.py` stdout）有 `pool_transition_reset`／`pool_transition_detail`，`2026-11-26` 下 7710 為 `mode: replay`、`replay_from: 2026-10-28`。若某補跑日核心資料未齊會照常寫 waiting 並停在該日（既有行為），下一班續補。
4. 之後若出現 `上市轉換守門：['7867']`，屬根因第 6 點的預期事件，不需處置。

**自驗**（2026-12-08，Python 3.12）：`python -m pytest tests/ -q` → `2240 passed, 25 skipped`；`spec/tools` 的 `check_dims.py`（問題 0 處）／`inject_test.py`／`tblcheck.py *.md`（問題 0 處）／`gen_b5.py` 後 B5 無 diff；CANON 區塊 sha256 前後相同；`CLAUDE.md` 扣除 CANON 後 26,189 → 26,239 位元組（上限 30,000）。**階段**：①已實作（自測通過）；依鐵律 3 屬高風險（資料管線），②獨立驗收與合併由主對話／使用者接手，⑤要等合併後排程補跑實證（上列確認步驟）。

**合併後實證（2026-12-16 主對話回查；PR #193 於 2026-12-10 22:53 台北合併）**
- run 48573560231（合併後第一班）：log 有「待補 11 個交易日，本次只跑前 5 日（2026-11-26～2026-12-02）」與
  `上市轉換守門：['7710'] … → 重播 ['7710']`，無 `[daily 中止]`；摘要 `status: ok`。
- run 48581162367 補 12-03～12-09、run 48582972476 補 12-10；`data/scores/` 自 2026-11-26 起每個交易日都有檔，至 12-15 無缺。
- `data/web/status.json`（2026-12-16 07:12 產出）：`status: ok`、資料日 2026-12-15、`series_gaps` 兩側 0。合併後至 12-16 共 25 班，24 班成功。
- 唯一失敗 run 48803041440（12-11 22:30 班）：櫃買網站讀取逾時，與本案無關，下一班自行恢復。該行 log 印出了例外內容與主機名（不含金鑰），不合鐵律 1，已記 backlog。
- 驗收指出的缺口（突變未被抓到的三處、留痕只在 Actions log、88 檔只能重設、`replay_days` 標示）已記 `docs/backlog.md`。

