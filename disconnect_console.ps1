$ErrorActionPreference = "Stop"

# tscon 必须以管理员权限运行；若当前未提权则自动弹出 UAC 以管理员身份重新执行
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host "正在请求管理员权限以将远程桌面会话移交至本地控制台..." -ForegroundColor Yellow
    $proc = Start-Process -FilePath "powershell.exe" -Verb RunAs -ArgumentList @(
        "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "`"$PSCommandPath`""
    ) -Wait -PassThru
    exit $proc.ExitCode
}

$lines = @(@(qwinsta) | Where-Object { $_ -match '^>' })
if ($lines.Count -eq 0) {
    Write-Host "未找到当前会话。" -ForegroundColor Red
    Read-Host "按回车键关闭"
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
    Read-Host "按回车键关闭"
    exit 1
}
Write-Host ("正在将会话 " + $id + " 移交至控制台（远程桌面会自动断开，服务器保持亮屏不锁屏）...") -ForegroundColor Cyan
tscon $id /dest:console
$code = $LASTEXITCODE
if ($code -ne 0) {
    Write-Host ("会话移交失败（tscon 退出码：" + $code + "）。请勿直接关闭远程桌面窗口，否则服务器将锁屏导致视觉截图与按键模拟失效！") -ForegroundColor Red
    Read-Host "按回车键关闭"
    exit $code
}
exit 0
