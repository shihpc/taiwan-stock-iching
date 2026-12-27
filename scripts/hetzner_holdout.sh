#!/usr/bin/env bash
# 選多空名單保留段驗證的 Hetzner「一句話貼」（docs/P4-PREVIEW.md §37；保留段**只能用一次**）：
#   指令見 docs/P4-PREVIEW.md §37.4（先 git show 取本檔到 /tmp 再執行，主機工作樹還沒更新也能跑）
# 做的事：0 同步 main（HEAD 前進即改用新版腳本重新執行）→ 1 確認遠端沒有 hetzner/holdout-* 分支（有＝已經用過，停）
#   → 2 `holdout_once.py`：先彩排驗證段、再建保留段名單、最後才算報酬；結果寫 cache/holdout/ → 3 複製到 runs/holdout/、commit 到
#   分支 hetzner/holdout-<TO> 並 push。TO 只拿來命名分支。中途失敗即停，不留結果檔；重跑同一支腳本即可（失敗時畫面會印出要貼的那一行）。
# 只差 push 沒成功時重跑：結果檔已存在（rc 4），不重算、直接補推。不連 FinMind、不需 token、不寫資料庫。
set -euo pipefail
# 自我複製後執行（同 hetzner_pit.sh，2026-09-17 第二輪實跑踩到）：bash 邊讀邊執行、第 0 步 `git pull` 換掉本檔後正在跑的仍是舊版。
# ①先把自己複製到暫存檔再執行；②第 0 步 pull 後若 HEAD 前進，改用 repo 內的新版重新執行（HETZNER_HO_PULLED=1 讓新版不再重複這一步）。
REPO_DIR=${HETZNER_HO_REPO:-$(cd "$(dirname "$0")/.." && pwd)}
if [ -z "${HETZNER_HO_SELF:-}" ]; then
  _self=$(mktemp "${TMPDIR:-/tmp}/hetzner_holdout.XXXXXX")
  cp "$0" "$_self"
  HETZNER_HO_SELF="$_self" HETZNER_HO_REPO="$REPO_DIR" exec bash "$_self" "$@"
fi
trap 'rm -f "${HETZNER_HO_SELF:-}"' EXIT
cd "$REPO_DIR"
TO=${1:?用法: hetzner_holdout.sh TO(YYYY-MM-DD，只用來命名分支 hetzner/holdout-<TO>)}
[[ "$TO" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] && [ "$(date -d "$TO" +%F 2>/dev/null)" = "$TO" ] || { echo "!! 日期須為合法的 YYYY-MM-DD：$TO"; exit 2; }
mkdir -p cache/logs
if [ -z "${HETZNER_HO_LOG:-}" ]; then
  LOG="cache/logs/holdout-$(date -u +%Y%m%dT%H%M%SZ).log"
  exec > >(tee -a "$LOG") 2>&1
  export HETZNER_HO_LOG="$LOG"
else
  LOG="$HETZNER_HO_LOG"        # 重新執行的新版：stdout 已經接在同一個 tee 上（exec 保留 fd），不再另開 log
fi
echo "== hetzner_holdout $TO  $(date -u +%FT%TZ)  log=$LOG  script=$0"

RETRY="HETZNER_HO_REPO=$REPO_DIR bash /tmp/holdout.sh $TO"
exec 9>cache/holdout.lock
flock -n 9 || { echo "!! 另一個 hetzner_holdout.sh 還在跑，這次不執行"; exit 2; }
echo "== 0 同步 main 並核對 HEAD"
git reset -q
restore_calendars() {
  for f in data/calendar_tpe.json data/calendar_us.json; do
    git ls-files --error-unmatch "$f" >/dev/null 2>&1 && git checkout -q -- "$f" || true
  done
}
restore_calendars
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  echo "!! 工作樹有未提交的追蹤檔改動，先處理再跑："; git status --short --untracked-files=no; exit 2
fi
git fetch -q origin main 9>&-
git checkout -q main
HEAD_BEFORE=$(git rev-parse HEAD)
git pull -q --ff-only origin main 9>&-
git log -1 --format='HEAD %h %ci %s'
if [ "$(git rev-parse HEAD)" != "$HEAD_BEFORE" ] && [ -z "${HETZNER_HO_PULLED:-}" ]; then
  echo "== main 已由 ${HEAD_BEFORE:0:7} 前進到 $(git rev-parse --short HEAD)，改用新版 scripts/hetzner_holdout.sh 重新執行"
  rm -f "${HETZNER_HO_SELF:-}"
  HETZNER_HO_PULLED=1 HETZNER_HO_SELF= exec bash "$REPO_DIR/scripts/hetzner_holdout.sh" "$TO"
fi
python3 -c "import sys; sys.path.insert(0,'src'); from iching.universe import POOL_SEMANTICS; print('pool_semantics', POOL_SEMANTICS)" | grep -q "pit-1" \
  || { echo "!! 這份 main 的 universe.POOL_SEMANTICS 不是 pit-1，不是 PIT 池的版本，停止"; exit 2; }

BR="hetzner/holdout-${TO}"
echo "== 1 檢查保留段是否已經用過"
USED=$(git ls-remote --heads origin 'refs/heads/hetzner/holdout-*')
if [ -n "$USED" ]; then echo "!! 遠端已有保留段結果分支，代表已經用過，不再執行："; echo "$USED"; exit 4; fi
if git cat-file -e HEAD:runs/holdout/result.json 2>/dev/null; then echo "!! main 上已有 runs/holdout/result.json，代表已經用過，不再執行"; exit 4; fi

echo "== 2 holdout_once（先彩排、再正式；要一段時間）"
set +e
python3 scripts/holdout_once.py --cache-dir cache --root .
RC=$?
set -e
[ "$RC" = 0 ] || [ "$RC" = 4 ] || { echo "!! holdout_once rc=$RC，停止。請把上面最後十行貼回；修好後重跑：$RETRY"; exit "$RC"; }

echo "== 3 結果 commit＋push 到 $BR"
MAIN_SHA=$(git rev-parse --short HEAD)
git checkout -q -B "$BR"
mkdir -p runs/holdout
cp cache/holdout/result.json cache/holdout/report.txt runs/holdout/
git add runs/holdout
git -c user.name="hetzner-holdout" -c user.email="hetzner-holdout@users.noreply.github.com" \
  commit -q -m "holdout: 選多空名單保留段驗證結果（holdout-v1），main @ ${MAIN_SHA}"
PUSH=0
git push -q origin "$BR" || PUSH=$?
git checkout -q main
[ "$PUSH" = 0 ] || { echo "!! push 失敗（rc=$PUSH），結果還在 cache/holdout/，不會重算。在這個視窗貼這一行補推：$RETRY"; exit "$PUSH"; }
grep '^HOLDOUT ' cache/holdout/report.txt
echo "== done  分支 $BR  log $LOG"
