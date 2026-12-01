#!/bin/bash

# 確保腳本發生錯誤時停止執行
set -e
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

# 顏色定義
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m' # No Color

# 檢查是否以 root 執行 (應該以一般使用者執行)
if [ "$EUID" -eq 0 ]; then
  echo -e "${RED}錯誤: 請不要以 root (sudo) 執行此腳本。${NC}"
  echo -e "腳本內部會在需要時自動呼叫 sudo。"
  echo -e "請使用: ./update.sh"
  exit 1
fi

echo -e "${GREEN}=== 開始更新 Anki Pi ===${NC}"

PROJECT_DIR=$(pwd)
echo -e "${YELLOW}[INFO] 專案路徑: $PROJECT_DIR${NC}"

# 0. 備份資料庫
echo -e "${YELLOW}[INFO] 正在備份資料庫...${NC}"
if [ -x "venv/bin/python" ]; then
    VENV_DIR="venv"
else
    VENV_DIR=".venv"
fi
PYTHON_BIN="$VENV_DIR/bin/python"
[ -x "$PYTHON_BIN" ] || { echo "找不到可用的 Python 虛擬環境"; exit 1; }
DB_FILE=$("$PYTHON_BIN" scripts/database_path.py)
BACKUP_DIR="backups"
MAX_BACKUPS=5

if [ -f "$DB_FILE" ]; then
    mkdir -p "$BACKUP_DIR"
    TIMESTAMP=$(date +"%Y%m%d_%H%M%S")
    COMMIT_HASH=""
    if [ -d .git ] && command -v git >/dev/null 2>&1; then
        COMMIT_HASH=$(git rev-parse --short HEAD 2>/dev/null || true)
    fi
    if [ -n "$COMMIT_HASH" ]; then
        BACKUP_FILE="$BACKUP_DIR/flashcards_${TIMESTAMP}_${COMMIT_HASH}_update.db"
    else
        BACKUP_FILE="$BACKUP_DIR/flashcards_${TIMESTAMP}_update.db"
    fi

    "$PYTHON_BIN" scripts/sqlite_backup.py "$DB_FILE" "$BACKUP_FILE"
    echo -e "${GREEN}資料庫已備份並通過完整性檢查: $BACKUP_FILE${NC}"

    # 輪替備份 (保留最新的 5 份，排除還原前安全備份 flashcards_before_restore_*)
    ls -t "$BACKUP_DIR"/flashcards_*.db 2>/dev/null \
        | grep -v '/flashcards_before_restore_' \
        | tail -n +$((MAX_BACKUPS + 1)) \
        | while IFS= read -r old_backup; do
            [ -n "$old_backup" ] && rm -f -- "$old_backup"
        done || true
else
    echo -e "${YELLOW}警告: 找不到 $DB_FILE，跳過備份。${NC}"
fi

# 偵測 Systemd 服務並於更新前停止運行中的服務
SERVICE_FILE="/etc/systemd/system/anki_pi.service"
HAS_SYSTEMD_UNIT=0
SERVICE_WAS_ACTIVE=0
if command -v systemctl >/dev/null 2>&1; then
    if systemctl cat anki_pi.service >/dev/null 2>&1 \
        || systemctl list-unit-files anki_pi.service 2>/dev/null | grep -Fq "anki_pi.service"; then
        HAS_SYSTEMD_UNIT=1
        if systemctl is-active --quiet anki_pi; then
            echo -e "${YELLOW}[INFO] 更新前暫停 anki_pi 服務...${NC}"
            sudo systemctl stop anki_pi
            SERVICE_WAS_ACTIVE=1
        fi
    fi
fi

restart_on_abort() {
    local exit_code=$?
    if [ "$exit_code" -ne 0 ] && [ "$SERVICE_WAS_ACTIVE" -eq 1 ]; then
        echo -e "${YELLOW}[INFO] 更新中斷，正在恢復 anki_pi 服務...${NC}"
        sudo systemctl start anki_pi || true
    fi
}
trap restart_on_abort EXIT

# 1. 更新程式碼
if [ -d .git ] && command -v git >/dev/null 2>&1; then
    echo -e "${YELLOW}[INFO] 正在從 Git 下載最新程式碼...${NC}"
    if ! git pull; then
        echo -e "${RED}錯誤: Git 更新失敗，可能存在檔案衝突。${NC}"
        echo -e "請手動解決衝突後再嘗試更新。"
        # 注意：這裡不自動還原資料庫，因為只是 git pull 失敗，資料庫未被修改
        exit 1
    fi
else
    echo -e "${YELLOW}警告: 未偵測到 Git 儲存庫，跳過 git pull。${NC}"
fi

# 2. 更新 Python 依賴
if [ -n "${VENV_DIR:-}" ]; then
    echo -e "${YELLOW}[INFO] 正在更新 Python 依賴...${NC}"
    "$VENV_DIR/bin/pip" install --upgrade pip
    "$VENV_DIR/bin/pip" install -r requirements.txt
else
    echo -e "${RED}錯誤: 找不到虛擬環境 (venv)。請確認安裝是否完整。${NC}"
    exit 1
fi

# 3. 更新 Systemd 服務設定並重新啟動服務
echo -e "${YELLOW}[INFO] 正在檢查 Systemd 服務...${NC}"
if [ "$HAS_SYSTEMD_UNIT" -eq 1 ]; then
    echo -e "${YELLOW}[INFO] 重新設定 Systemd 服務檔 ($SERVICE_FILE) 以確保路徑與 WSGI 設定正確...${NC}"
    USER_NAME=$(whoami)
    sudo tee "$SERVICE_FILE" >/dev/null <<EOF
[Unit]
Description=Anki Pi Web Application
After=network.target

[Service]
User=$USER_NAME
Group=$USER_NAME
WorkingDirectory=$PROJECT_DIR
Environment="PATH=$PROJECT_DIR/$VENV_DIR/bin"
Environment=FLASK_ENV=production
ExecStart=$PROJECT_DIR/$VENV_DIR/bin/waitress-serve --host=0.0.0.0 --port=10000 --threads=4 app:app
Restart=always
RestartSec=5
TimeoutStopSec=15

[Install]
WantedBy=multi-user.target
EOF
    echo -e "${YELLOW}[INFO] 重新載入 Systemd daemon...${NC}"
    sudo systemctl daemon-reload
    echo -e "${YELLOW}[INFO] 重新啟動 anki_pi 服務...${NC}"
    sudo systemctl restart anki_pi
    SERVICE_WAS_ACTIVE=0
    echo -e "${GREEN}服務已重新設定並啟動。${NC}"
else
    echo -e "${YELLOW}警告: 找不到 anki_pi 服務，跳過服務更新與重啟。${NC}"
    echo -e "如果您是在本機開發環境執行，這是正常的。"
fi

# 4. 清理舊版每日提醒 (Cron Job) 殘留 (如果存在)
RUN_REMINDER_SCRIPT="$PROJECT_DIR/run_reminder.sh"
if [ -f "$RUN_REMINDER_SCRIPT" ]; then
    echo -e "${YELLOW}[INFO] 偵測到舊版每日提醒腳本，正在清理...${NC}"
    # 移除 Crontab 中的設定 (忽略錯誤以防 crontab 為空)
    (crontab -l 2>/dev/null | grep -v -F "$RUN_REMINDER_SCRIPT" | crontab -) || true
    # 刪除實體檔案
    rm -f "$RUN_REMINDER_SCRIPT"
    echo -e "${GREEN}已成功清理舊版每日提醒 (Cron Job)。${NC}"
fi

# 5. 顯示狀態
echo -e "${GREEN}=== 更新完成！ ===${NC}"
if [ -d .git ] && command -v git >/dev/null 2>&1; then
    echo -e "目前版本資訊："
    git log -1 --format="%h - %s (%cd)" --date=short || true
fi

# 嘗試顯示服務狀態 (如果存在)
if [ "$HAS_SYSTEMD_UNIT" -eq 1 ]; then
    echo -e "\n${YELLOW}[服務狀態]${NC}"
    sudo systemctl status anki_pi --no-pager
fi
