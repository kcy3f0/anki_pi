# Windows Update Script for Anki Pi
# Run this script with PowerShell.

$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

$venvPath = if (Test-Path "venv\Scripts\python.exe") { "venv" } else { ".venv" }
$python = Join-Path $venvPath "Scripts\python.exe"
if (-not (Test-Path -LiteralPath $python)) { throw "找不到可用的 Python 虛擬環境。" }
$databasePath = & $python "scripts\database_path.py"
if ($LASTEXITCODE -ne 0) { throw "無法解析資料庫路徑。" }


Write-Host "==================================================" -ForegroundColor Cyan
Write-Host "       Anki Pi 更新與備份腳本                     " -ForegroundColor Cyan
Write-Host "==================================================" -ForegroundColor Cyan

$maxBackups = 5

# 1. Backup Database

if (Test-Path $databasePath) {
    Write-Host "正在備份當前資料庫..." -ForegroundColor Yellow
    if (-not (Test-Path "backups")) {
        New-Item -ItemType Directory -Path "backups" | Out-Null
    }

    $timestamp = Get-Date -Format "yyyyMMdd_HHmmss"
    $uid = [Guid]::NewGuid().ToString('N').Substring(0, 8)
    $commitHash = ""
    if ((Test-Path ".git") -and (Get-Command git -ErrorAction SilentlyContinue)) {
        $commitHash = (& git rev-parse --short HEAD 2>$null | Select-Object -First 1)
        if ($LASTEXITCODE -ne 0) { $commitHash = "" }
    }
    if ($commitHash) {
        $backupFile = "backups\flashcards_${timestamp}_${commitHash}_${uid}_update.db"
    } else {
        $backupFile = "backups\flashcards_${timestamp}_${uid}_update.db"
    }

    if (-not $python) { throw "找不到 Python 虛擬環境，無法安全備份 SQLite。" }
    & $python "scripts\sqlite_backup.py" $databasePath $backupFile
    if ($LASTEXITCODE -ne 0) { throw "資料庫備份或完整性檢查失敗。" }

    Write-Host "資料庫備份成功：$backupFile" -ForegroundColor Green

    Get-ChildItem "backups\flashcards_*.db" -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -notlike "flashcards_before_restore_*" } |
        Sort-Object LastWriteTime -Descending |
        Select-Object -Skip $maxBackups |
        Remove-Item -Force
} else {
    Write-Host "未偵測到 flashcards.db，跳過備份。" -ForegroundColor Yellow
}

if (Test-Path "backups") {
    Get-ChildItem "backups\flashcards_before_restore_*.db" -File -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending |
        Select-Object -Skip $maxBackups |
        Remove-Item -Force
}

# 2. Pull latest code (If git repository)
$oldHead = ""
if ((Test-Path ".git") -and (Get-Command git -ErrorAction SilentlyContinue)) {
    $oldHead = (& git rev-parse HEAD 2>$null | Select-Object -First 1)
    if ($LASTEXITCODE -ne 0) { $oldHead = "" }
    Write-Host "偵測到 Git 儲存庫，嘗試拉取最新程式碼..." -ForegroundColor Yellow
    git pull
    if ($LASTEXITCODE -ne 0) { throw "Git 更新失敗，已停止更新。" }
}

# 3. Update dependencies
if ($venvPath) {
    Write-Host "正在更新 Python 依賴套件..." -ForegroundColor Yellow
    & $python -m pip install -r requirements.txt
    if ($LASTEXITCODE -ne 0) {
        if ($oldHead) {
            Write-Warning "套件更新失敗，正在將程式碼回滾至 $oldHead..."
            git reset --hard $oldHead | Out-Null
            & $python -m pip install -r requirements.txt | Out-Null
        }
        throw "套件更新失敗。"
    }
    Write-Host "套件更新完成。" -ForegroundColor Green
} else {
    Write-Warning "未偵測到 venv 虛擬環境，請先執行 .\install.ps1"
}

Write-Host "==================================================" -ForegroundColor Green
Write-Host "  更新完成！請重啟應用程式以套用變更。             " -ForegroundColor Green
Write-Host "==================================================" -ForegroundColor Green
