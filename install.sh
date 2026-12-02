#!/bin/bash

# 確保腳本發生錯誤時停止執行
set -e
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

# 顏色定義
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m' # No Color

# 0. 檢查是否以 root 執行 (應該以一般使用者執行)
if [ "$EUID" -eq 0 ]; then
  echo -e "${RED}錯誤: 請不要以 root (sudo) 執行此腳本。${NC}"
  echo -e "腳本內部會在需要時自動呼叫 sudo。"
  echo -e "請使用: ./install.sh"
  exit 1
fi

echo -e "${GREEN}=== 開始安裝 Anki Pi ===${NC}"

USER_NAME=$(whoami)
USER_HOME=$(eval echo ~$USER_NAME)
PROJECT_DIR=$(pwd)

echo -e "${YELLOW}[INFO] 目前使用者: $USER_NAME${NC}"
echo -e "${YELLOW}[INFO] 安裝路徑: $PROJECT_DIR${NC}"

# 1. 安裝系統依賴
echo -e "${YELLOW}[INFO] 正在更新系統並安裝 Python 依賴...${NC}"
sudo apt-get update
sudo apt-get install -y python3-pip python3-venv git

if ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)'; then
    PY_VER=$(python3 --version 2>&1 || echo "unknown")
    echo -e "${RED}錯誤: 需要 Python 3.11 或以上版本 (目前偵測到: $PY_VER)。${NC}"
    exit 1
fi

# 2. 建立 Python 虛擬環境
VENV_DIR="venv"
[ ! -d "venv" ] && [ -d ".venv" ] && VENV_DIR=".venv"
if [ ! -d "$VENV_DIR" ]; then
    echo -e "${YELLOW}[INFO] 正在建立 Python 虛擬環境 (venv)...${NC}"
    python3 -m venv "$VENV_DIR"
else
    echo -e "${YELLOW}[INFO] 虛擬環境已存在，跳過建立。${NC}"
fi

# 3. 安裝 Python 依賴
echo -e "${YELLOW}[INFO] 正在安裝 Python 套件...${NC}"
"./$VENV_DIR/bin/pip" install --upgrade pip
"./$VENV_DIR/bin/pip" install -r requirements.txt

# 4. 設定環境變數 (.env)
if [ -f ".env" ]; then
    echo -e "${YELLOW}[INFO] .env 檔案已存在，跳過設定。${NC}"
else
    echo -e "${GREEN}=== 設定環境變數 ===${NC}"
    echo "請依序輸入以下設定 (直接按 Enter 將使用預設值或留空):"

    # 生成隨機 SECRET_KEY
    DEFAULT_SECRET_KEY=$(python3 -c 'import secrets; print(secrets.token_hex(16))')

    read -r -p "請輸入 SECRET_KEY (預設隨機產生): " INPUT_SECRET_KEY
    SECRET_KEY=${INPUT_SECRET_KEY:-$DEFAULT_SECRET_KEY}

    read -r -p "請輸入 DISCORD_WEBHOOK_URL (預設留空): " DISCORD_WEBHOOK_URL

    # 驗證並安全寫入 .env（避免換行、控制字元或未轉義引號注入）
    ANKI_SECRET_KEY="$SECRET_KEY" ANKI_DISCORD_URL="$DISCORD_WEBHOOK_URL" "./$VENV_DIR/bin/python" - <<'PY'
import os
import sys

secret = os.environ.get("ANKI_SECRET_KEY", "")
webhook = os.environ.get("ANKI_DISCORD_URL", "").strip()

for name, val in (("SECRET_KEY", secret), ("DISCORD_WEBHOOK_URL", webhook)):
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in val):
        print(f"錯誤: {name} 包含無效的控制字元或換行符號。", file=sys.stderr)
        raise SystemExit(1)

if not secret.strip():
    print("錯誤: SECRET_KEY 不可為空。", file=sys.stderr)
    raise SystemExit(1)

if webhook and not (webhook.startswith("https://") or webhook.startswith("http://")):
    print("錯誤: DISCORD_WEBHOOK_URL 必須以 http:// 或 https:// 開頭。", file=sys.stderr)
    raise SystemExit(1)

def quote_env(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    return f'"{escaped}"'

with open(".env", "w", encoding="utf-8") as fh:
    fh.write("FLASK_ENV=production\n")
    fh.write("DATABASE_PATH=flashcards.db\n")
    fh.write(f"SECRET_KEY={quote_env(secret)}\n")
    fh.write(f"DISCORD_WEBHOOK_URL={quote_env(webhook)}\n")
PY
    echo -e "${GREEN}.env 檔案已建立。${NC}"
fi
chmod 600 .env

# 5. 設定 Systemd 服務
SERVICE_FILE="/etc/systemd/system/anki_pi.service"
echo -e "${YELLOW}[INFO] 正在設定 Systemd 服務 ($SERVICE_FILE)...${NC}"

sudo tee "$SERVICE_FILE" >/dev/null <<EOF
[Unit]
Description=Anki Pi Web Application
After=network.target

[Service]
User=$USER_NAME
Group=$USER_NAME
WorkingDirectory="$PROJECT_DIR"
Environment="PATH=$PROJECT_DIR/$VENV_DIR/bin"
Environment=FLASK_ENV=production
ExecStart="$PROJECT_DIR/$VENV_DIR/bin/waitress-serve" --host=0.0.0.0 --port=10000 --threads=4 --ident="" --channel-timeout=60 app:app
Restart=always
RestartSec=5
TimeoutStopSec=15
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths="$PROJECT_DIR"
RestrictSUIDSGID=true
LockPersonality=true
MemoryMax=512M

[Install]
WantedBy=multi-user.target
EOF

echo -e "${YELLOW}[INFO] 重新載入 Systemd daemon...${NC}"
sudo systemctl daemon-reload
echo -e "${YELLOW}[INFO] 啟用並啟動 anki_pi 服務...${NC}"
sudo systemctl enable anki_pi
sudo systemctl restart anki_pi

# 6. 完成
IP_ADDRESS=$(hostname -I | awk '{print $1}')
echo -e "${GREEN}=== 安裝完成！ ===${NC}"
echo -e "服務已啟動，請瀏覽器開啟： http://$IP_ADDRESS:10000"
echo -e "若要查看服務狀態，請執行： sudo systemctl status anki_pi"
