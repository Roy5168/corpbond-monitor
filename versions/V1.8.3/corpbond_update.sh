#!/bin/bash
# 公司債市場觀測工具每日更新：抓櫃買日檔＋公平價格 → 重新產生 ~/Documents/CorpBond/公司債市場觀測.html
# 排程：com.juuen.corpbond-update（週一至週五 17:00；電腦睡著錯過時，醒來後 launchd 會補跑一次）
# 手動：bash ~/scripts/corpbond_update.sh
# 櫃買日檔下午才發布；當天若還抓不到，update.py 不會把該日記成完成，下次執行會自動補。
set -u
export LANG=en_US.UTF-8 PYTHONIOENCODING=utf-8
PY=/Library/Frameworks/Python.framework/Versions/3.12/bin/python3
APP="${HOME}/Documents/CorpBond"
# 不放 ~/Library/Logs：清理工具會整個刪掉
LOG_DIR="${HOME}/scripts/corpbond-logs"
LOG="${LOG_DIR}/run-$(date '+%Y-%m-%d').log"
mkdir -p "${LOG_DIR}"

# 防重入：手動執行與排程同時觸發時，第二支直接結束（兩支同時寫資料檔會互相覆蓋）。
# 鎖內記 PID；只有該 PID 已不存在（上次異常結束留下的鎖）才接手，不以時間判斷
LOCK="${LOG_DIR}/update.lock"
if ! mkdir "${LOCK}" 2>/dev/null; then
    OLD="$(cat "${LOCK}/pid" 2>/dev/null)"
    if [ -n "${OLD}" ] && kill -0 "${OLD}" 2>/dev/null; then
        echo "$(date '+%Y-%m-%d %H:%M') 另一個更新（PID ${OLD}）仍在執行，略過本次" >> "${LOG}"; exit 0
    fi
    rm -rf "${LOCK}"; mkdir "${LOCK}" || exit 0
fi
echo $$ > "${LOCK}/pid"
trap '[ "$(cat "${LOCK}/pid" 2>/dev/null)" = "$$" ] && rm -rf "${LOCK}"' EXIT

# 由腳本自己防止睡眠；不要在 launchd 的 ProgramArguments 包 caffeinate，
# 否則 TCC 會把負責程序算成 caffeinate，讀寫 ~/Documents 會被擋
/usr/bin/caffeinate -i -w $$ &

run() {
    echo "==== start $(date '+%Y-%m-%d %H:%M:%S') ===="
    # 排程常在電腦剛喚醒時觸發，網路可能還沒通：最多等 5 分鐘
    local n=0
    until /usr/bin/curl -s -o /dev/null -m 10 -A "Mozilla/5.0" "https://www.tpex.org.tw/"; do
        n=$((n+1)); [ "${n}" -ge 30 ] && { echo "等不到網路（5 分鐘）"; return 3; }
        sleep 10
    done
    "${PY}" "${APP}/update.py" || return 1
    echo "==== done $(date '+%Y-%m-%d %H:%M:%S') ===="
}

if run >>"${LOG}" 2>&1; then
    tail -3 "${LOG}"
    exit 0
else
    rc=$?
    echo "更新失敗（代碼 ${rc}），詳見 ${LOG}"
    echo "$(date '+%Y-%m-%d %H:%M') 更新失敗（代碼 ${rc}）" >> "${LOG_DIR}/ALERT.txt"
    /usr/bin/osascript -e 'display notification "公司債資料更新失敗，請查看 ~/scripts/corpbond-logs" with title "公司債市場觀測"' 2>/dev/null || true
    exit "${rc}"
fi
