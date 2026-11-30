#!/bin/bash
# 公司債市場觀測：每個工作日 17:00 把本機資料同步到最新並重新產生 HTML
# 2026-11-30 起資料由 GitHub Actions（Roy5168/corpbond-monitor）每天抓、寫回版本庫並發布網頁；
# 本機只觸發 GitHub 更新、git pull 取回資料再重產，不自己抓櫃買，避免兩份資料分岔造成合併衝突。
# GitHub 的 cron 常延遲數小時，所以每次先用 gh 觸發 workflow（幾秒內就開始），等它跑完再 pull；cron 留作備援。
# 網頁版：https://roy5168.github.io/corpbond-monitor/
# 排程：~/Library/LaunchAgents/com.juuen.corpbond-update.plist（週一至週五 17:00）
# 手動：bash ~/scripts/corpbond_update.sh        （FORCE=1 可在週末強制跑；NO_RETRY=1 不重試）
#
# 腳本放 ~/scripts：launchd 啟動的程序讀 ~/Documents 要另外授權；caffeinate 由腳本自己叫，不可包在 plist 裡。
set -uo pipefail
export LANG=en_US.UTF-8 PYTHONIOENCODING=utf-8
APP="${HOME}/Documents/CorpBond"
PY=/Library/Frameworks/Python.framework/Versions/3.12/bin/python3
GH=/opt/homebrew/bin/gh
REPO="Roy5168/corpbond-monitor"
LOG_DIR="${HOME}/scripts/corpbond-logs"     # 不放 ~/Library/Logs：清理工具會整個刪掉
TODAY="$(date '+%Y-%m-%d')"
LOG="${LOG_DIR}/run-${TODAY}.log"
RETRY_WAITS=(30 30 60)                      # 櫃買晚發布時隔一段時間再試（分鐘）
[[ "${NO_RETRY:-0}" == "1" ]] && RETRY_WAITS=()
mkdir -p "${LOG_DIR}"

# 防重入：手動執行與排程同時觸發時，第二支直接結束（核心檔案鎖，程序結束自動釋放）
LOCK="${LOG_DIR}/update.lockf"
if [ "${CORPBOND_LOCKED:-}" != "1" ]; then
    CORPBOND_LOCKED=1 /usr/bin/lockf -k -t 0 "${LOCK}" /bin/bash "$0" "$@"
    rc=$?
    if [ "${rc}" -eq 75 ]; then
        echo "$(date '+%Y-%m-%d %H:%M') 另一個更新仍在執行，略過本次" >> "${LOG}"; exit 0
    fi
    exit "${rc}"
fi

exec >>"${LOG}" 2>&1
echo "==== start $(date) ===="
/usr/bin/caffeinate -i -w $$ &

notify() {   # 訊息以參數傳給 AppleScript，不拼進指令字串（含引號也不會壞）
    /usr/bin/osascript - "$1" "$2" >/dev/null 2>&1 <<'APPLESCRIPT' || true
on run argv
    display notification (item 2 of argv) with title "公司債市場觀測" subtitle (item 1 of argv)
end run
APPLESCRIPT
}
alert() { echo "$(date '+%Y-%m-%d %H:%M') $1" >> "${LOG_DIR}/ALERT.txt"; notify "更新失敗" "$1"; }

if [[ "$(date '+%u')" -ge 6 && "${FORCE:-0}" != "1" ]]; then echo "週末，不更新"; exit 0; fi
if ! ls "${APP}/update.py" >/dev/null 2>&1; then alert "讀不到 ~/Documents/CorpBond（權限）"; exit 1; fi

wait_for_network() {
    local waited=0
    while (( waited < 300 )); do
        /usr/bin/curl -s -o /dev/null -m 10 -A "Mozilla/5.0" https://github.com/ && { echo "網路正常（等了 ${waited} 秒）"; return 0; }
        sleep 10; waited=$((waited + 10))
    done
    return 1
}

# 觸發 GitHub 更新並等它跑完（最多 20 分鐘）；失敗時設定 GH_FAIL
trigger_github() {
    local out id st waited=0 before
    # 觸發前先記下既有的手動觸發 run：gh 沒印出 run 網址時，只認觸發後才出現的新 run，不會誤拿上一次已完成的
    before=" $("${GH}" run list -R "${REPO}" -w update.yml -e workflow_dispatch -L 20 --json databaseId -q '.[].databaseId' 2>/dev/null | tr '\n' ' ') "
    out="$("${GH}" workflow run update.yml -R "${REPO}" 2>&1)" || { echo "觸發 GitHub 更新失敗：${out}"; GH_FAIL="無法觸發 GitHub 更新"; return 1; }
    id="$(printf '%s' "${out}" | /usr/bin/grep -oE 'runs/[0-9]+' | head -1 | cut -d/ -f2)"
    while [[ -z "${id}" ]] && (( waited < 180 )); do
        sleep 6; waited=$((waited + 6))
        for c in $("${GH}" run list -R "${REPO}" -w update.yml -e workflow_dispatch -L 5 --json databaseId -q '.[].databaseId' 2>/dev/null); do
            [[ "${before}" == *" ${c} "* ]] || { id="${c}"; break; }
        done
    done
    waited=0
    # 找不到 run 不直接算失敗：GitHub 佇列忙時 run 可能晚出現；等一段時間後照樣 pull，最後以有沒有抓齊今天資料判斷
    [[ -z "${id}" ]] && { echo "已觸發 GitHub 更新，但 3 分鐘內找不到新的 run，再等 4 分鐘後直接取回"; GH_WARN="觸發後找不到 GitHub 的 run"; sleep 240; return 0; }
    echo "已觸發 GitHub 更新（run ${id}），等待完成…"
    while (( waited < 1200 )); do
        sleep 20; waited=$((waited + 20))
        st="$("${GH}" run view "${id}" -R "${REPO}" --json status,conclusion -q '.status+" "+.conclusion' 2>/dev/null)"
        if [[ "${st}" == completed* ]]; then
            echo "GitHub 更新結束：${st#completed }（${waited} 秒）"
            [[ "${st}" == "completed success" ]] || GH_FAIL="run ${id} ${st#completed }"
            return 0
        fi
    done
    echo "GitHub 更新 20 分鐘還沒跑完，先 pull 現有資料"
    GH_FAIL="run ${id} 逾 20 分鐘未完成"
}

# 今天是否已抓齊：fetched.json 當日紀錄要有成交、有公平價格、兩個市場日檔都取得且沒有失敗標記
# （只看 records.csv 有今天的列不夠：可能只抓到一個市場、或公平價格還沒上架）
has_today() {
    "${PY}" - "${APP}/data/fetched.json" "${TODAY}" <<'PY'
import json, sys
try:
    e = json.load(open(sys.argv[1], encoding="utf-8")).get(sys.argv[2]) or {}
except Exception:
    sys.exit(1)
sys.exit(0 if e.get("rows") and e.get("fair") and e.get("mk", 0) >= 2 and not e.get("failed") else 1)
PY
}

attempt=0; FINAL_RC=0
while :; do
    attempt=$((attempt + 1)); GH_FAIL=""; GH_WARN=""
    if wait_for_network; then
        trigger_github
        cd "${APP}" && /usr/bin/git pull --ff-only --quiet origin main
        prc=$?; echo "git pull exit ${prc}"
        [[ ${prc} -ne 0 ]] && GH_FAIL="${GH_FAIL:+${GH_FAIL}；}git pull 失敗（本機版本庫有未提交的變更？）"
        "${PY}" "${APP}/update.py" --rebuild > "${LOG_DIR}/rebuild.tmp" 2>&1
        brc=$?; tail -1 "${LOG_DIR}/rebuild.tmp"; rm -f "${LOG_DIR}/rebuild.tmp"
        [[ ${brc} -ne 0 ]] && GH_FAIL="${GH_FAIL:+${GH_FAIL}；}本機 HTML 重產失敗（代碼 ${brc}）"
    else
        echo "網路一直不通，這次跳過"
        GH_FAIL="網路不通"
    fi
    [[ -n "${GH_FAIL}" ]] && echo "GitHub 更新有部分失敗：${GH_FAIL}"
    if has_today; then
        last="$(tail -n +2 "${APP}/data/records.csv" | cut -d, -f1 | sort | tail -1)"
        echo "完成：資料至 ${last}"
        [[ -n "${GH_FAIL}" ]] && { alert "更新有部分失敗（${GH_FAIL}）"; FINAL_RC=2; }
        break
    fi
    if (( attempt > ${#RETRY_WAITS[@]} )); then
        echo "今天沒有新資料（休市、尚未發布，或當天無成交）"
        # 找不到 run 只在最後仍沒有今天資料時才通知（休市日 GitHub 正常時不會走到這裡）
        GH_FAIL="${GH_FAIL:-${GH_WARN}}"
        [[ -n "${GH_FAIL}" ]] && { alert "更新失敗（${GH_FAIL}），請查看 GitHub Actions"; FINAL_RC=2; }
        break
    fi
    w=${RETRY_WAITS[$((attempt - 1))]}
    echo "還沒有今天的資料，${w} 分鐘後重試（第 ${attempt} 次）"
    sleep $((w * 60))
done

find "${LOG_DIR}" -name 'run-*.log' -mtime +60 -delete 2>/dev/null || true
echo "==== done $(date) ===="
exit "${FINAL_RC}"
