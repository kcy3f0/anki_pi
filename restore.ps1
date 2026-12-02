# Windows Restore Script for Anki Pi
# Run this script with PowerShell.

$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

$venvPath = if (Test-Path "venv\Scripts\python.exe") { "venv" } else { ".venv" }
$python = Join-Path $venvPath "Scripts\python.exe"
if (-not (Test-Path -LiteralPath $python)) { throw "找不到可用的 Python 虛擬環境。" }
$databasePath = & $python "scripts\database_path.py"
if ($LASTEXITCODE -ne 0) { throw "無法解析資料庫路徑。" }


Write-Host "==================================================" -ForegroundColor Cyan
Write-Host "       Anki Pi 資料庫還原腳本                     " -ForegroundColor Cyan
Write-Host "==================================================" -ForegroundColor Cyan

if (-not (Test-Path "backups") -or (Get-ChildItem "backups\*.db").Count -eq 0) {
    Write-Error "找不到任何可用的資料庫備份檔案！還原中止。"
    Exit
}

# 1. List backup files
Write-Host "目前可用的備份檔案清單：" -ForegroundColor Yellow
$backups = @(Get-ChildItem "backups\*.db" | Sort-Object LastWriteTime -Descending)

for ($i = 0; $i -lt $backups.Count; $i++) {
    $idx = $i + 1
    $time = $backups[$i].LastWriteTime.ToString("yyyy/MM/dd HH:mm:ss")
    $size = [Math]::Round($backups[$i].Length / 1KB, 2)
    Write-Host "  [$idx] $($backups[$i].Name) ($time) - $size KB"
}

Write-Host ""
$choice = Read-Host "請輸入欲還原的備份編號 (或按 Enter 取消)"

if ([string]::IsNullOrEmpty($choice)) {
    Write-Host "操作取消。" -ForegroundColor Yellow
    Exit
}

$choiceNumber = 0
if (-not [int]::TryParse($choice, [ref]$choiceNumber)) { throw "請輸入有效的備份編號。" }
$choiceIdx = $choiceNumber - 1

if ($choiceIdx -lt 0 -or $choiceIdx -ge $backups.Count) {
    Write-Error "輸入無效的編號，還原中止。"
    Exit
}

$targetBackup = $backups[$choiceIdx]
Write-Host ""
Write-Host "確定要將資料庫還原至 $($targetBackup.Name) 嗎？" -ForegroundColor Yellow
Write-Host "⚠️ 注意：這將會覆蓋您目前的 $databasePath！" -ForegroundColor Yellow
$confirm = Read-Host "確認還原請輸入 'y'，輸入其他字元取消"

if ($confirm.ToLower() -eq 'y') {
    $runningProcs = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe' OR Name='waitress-serve.exe'" -ErrorAction SilentlyContinue |
        Where-Object {
            $_.CommandLine -and (
                $_.CommandLine -match 'waitress-serve' -or
                $_.CommandLine -match '\bapp\.py\b' -or
                $_.CommandLine -like "*$PSScriptRoot*"
            )
        }
    if ($runningProcs) {
        Write-Warning "偵測到可能正在存取 Anki Pi 的 Python/Waitress 程序："
        $runningProcs | ForEach-Object { Write-Host "  PID $($_.ProcessId): $($_.Name) - $($_.CommandLine)" -ForegroundColor Yellow }
        $stopConfirm = Read-Host "是否先停止上述程序再繼續還原？(y=停止並繼續 / n=仍嘗試線上還原 / 其他=取消)"
        if ($stopConfirm.ToLower() -eq 'y') {
            $runningProcs | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
            Start-Sleep -Milliseconds 500
        } elseif ($stopConfirm.ToLower() -ne 'n') {
            Write-Host "操作已取消。" -ForegroundColor Yellow
            Exit 0
        }
    }
    $backupTemp = "backups\flashcards_before_restore_$([Guid]::NewGuid().ToString('N')).db"
    & $python "scripts\sqlite_restore.py" $targetBackup.FullName $databasePath $backupTemp
    if ($LASTEXITCODE -ne 0) { throw "還原失敗；請關閉使用資料庫的程式後重試。" }
    Write-Host "資料庫還原完成！" -ForegroundColor Green
} else {
    Write-Host "操作已取消。" -ForegroundColor Yellow
}
