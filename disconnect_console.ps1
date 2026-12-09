$ErrorActionPreference = "Stop"
$lines = @(@(qwinsta) | Where-Object { $_ -match '^>' })
if ($lines.Count -eq 0) {
    Write-Host "未找到当前会话。" -ForegroundColor Red
    exit 1
}
$line = [string]$lines[0]
$parts = $line.Trim() -split '\s+'
if ($parts[0] -like '>console*') {
    Write-Host "当前已在控制台会话，直接关闭窗口即可，不会锁屏。" -ForegroundColor Green
    exit 0
}
$id = $parts | Where-Object { $_ -match '^\d+$' } | Select-Object -First 1
if (-not $id) {
    Write-Host ("无法解析会话 ID：" + $line) -ForegroundColor Red
    exit 1
}
Write-Host ("正在将会话 " + $id + " 移交至控制台（远程桌面会自动断开，服务器保持亮屏不锁屏）...") -ForegroundColor Cyan
tscon $id /dest:console