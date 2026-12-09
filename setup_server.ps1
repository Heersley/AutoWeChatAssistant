$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

Write-Host "=== 1/4 检查或自动安装 Python 3.12 ===" -ForegroundColor Cyan

function Find-Python {
    $candidates = @(
        "C:\Program Files\Python312\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe",
        "C:\Program Files\Python311\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe"
    )
    foreach ($p in $candidates) {
        if (Test-Path $p) { return $p }
    }
    $cmd = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($cmd) {
        $ver = & $cmd.Source -c "import sys; print(sys.version_info >= (3, 10))" 2>$null
        if ($ver -eq "True") { return $cmd.Source }
    }
    return $null
}

$python = Find-Python
if (-not $python) {
    $installer = Join-Path $env:TEMP "python-3.12.4-amd64.exe"
    $urls = @(
        "https://registry.npmmirror.com/-/binary/python/3.12.4/python-3.12.4-amd64.exe",
        "https://repo.huaweicloud.com/python/3.12.4/python-3.12.4-amd64.exe",
        "https://www.python.org/ftp/python/3.12.4/python-3.12.4-amd64.exe"
    )
    $downloaded = $false
    foreach ($url in $urls) {
        Write-Host "正在下载 Python 3.12.4：$url"
        try {
            Invoke-WebRequest -Uri $url -OutFile $installer -UseBasicParsing -TimeoutSec 60
            if ((Test-Path $installer) -and ((Get-Item $installer).Length -gt 20MB)) {
                $downloaded = $true
                break
            }
        } catch {
            Write-Host "该镜像下载失败，切换下一个源..." -ForegroundColor Yellow
        }
    }
    if (-not $downloaded) {
        throw "Python 安装包下载失败，请检查服务器网络后重试。"
    }
    Write-Host "正在静默安装 Python 3.12.4（约 30 秒，请稍候）..."
    $proc = Start-Process -FilePath $installer -ArgumentList "/quiet", "InstallAllUsers=1", "PrependPath=1", "Include_test=0" -Wait -PassThru
    if ($proc.ExitCode -ne 0) {
        throw "Python 安装失败，退出码：$($proc.ExitCode)"
    }
    $python = Find-Python
    if (-not $python) {
        throw "安装完成但未找到 python.exe，请重开终端后重试。"
    }
}
Write-Host "使用 Python：$python" -ForegroundColor Green

Write-Host "`n=== 2/4 创建虚拟环境并安装依赖 ===" -ForegroundColor Cyan
$venvPy = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    & $python -m venv (Join-Path $root ".venv")
}
& $venvPy -m pip install --upgrade pip -i https://mirrors.aliyun.com/pypi/simple/ --trusted-host mirrors.aliyun.com
& $venvPy -m pip install -r (Join-Path $root "requirements.txt") -i https://mirrors.aliyun.com/pypi/simple/ --trusted-host mirrors.aliyun.com
if ($LASTEXITCODE -ne 0) {
    Write-Host "阿里云 PyPI 镜像失败，尝试官方源..." -ForegroundColor Yellow
    & $venvPy -m pip install -r (Join-Path $root "requirements.txt")
}

Write-Host "`n=== 3/4 关闭自动息屏与休眠 ===" -ForegroundColor Cyan
powercfg /change monitor-timeout-ac 0 | Out-Null
powercfg /change standby-timeout-ac 0 | Out-Null
Write-Host "已设为从不息屏、从不休眠。" -ForegroundColor Green

Write-Host "`n=== 4/4 初始化配置、检查 DeepSeek API Key 与微信 ===" -ForegroundColor Cyan
$cfgPath = Join-Path $root "config.json"
$exampleCfgPath = Join-Path $root "config.example.json"
if (-not (Test-Path $cfgPath) -and (Test-Path $exampleCfgPath)) {
    Copy-Item $exampleCfgPath $cfgPath
    Write-Host "已从 config.example.json 生成 config.json，启动前请先按需编辑白名单、群昵称与人设。" -ForegroundColor Yellow
}
$cfg = if (Test-Path $cfgPath) { Get-Content $cfgPath -Raw -Encoding UTF8 | ConvertFrom-Json } else { $null }
$hasKey = ($cfg -and $cfg.deepseekApiKey -and $cfg.deepseekApiKey.Trim()) -or $env:DEEPSEEK_API_KEY -or [Environment]::GetEnvironmentVariable("DEEPSEEK_API_KEY", "User")
if (-not $hasKey) {
    Write-Host "未检测到 DEEPSEEK_API_KEY。" -ForegroundColor Yellow
    $inputKey = Read-Host "请粘贴你的 DeepSeek API Key（直接回车跳过，稍后手动填进 config.json 也行）"
    if ($inputKey -and $inputKey.Trim()) {
        [Environment]::SetEnvironmentVariable("DEEPSEEK_API_KEY", $inputKey.Trim(), "User")
        $env:DEEPSEEK_API_KEY = $inputKey.Trim()
        Write-Host "已保存到本机环境变量 DEEPSEEK_API_KEY。" -ForegroundColor Green
    }
} else {
    Write-Host "已检测到 DeepSeek API Key。" -ForegroundColor Green
}

$wxPaths = @(
    "C:\Program Files\Tencent\Weixin\Weixin.exe",
    "C:\Program Files (x86)\Tencent\Weixin\Weixin.exe",
    "D:\Weixin\Weixin.exe"
)
$wxFound = $wxPaths | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $wxFound) {
    Write-Host "提示：尚未检测到微信 4.x，请到 https://pc.weixin.qq.com 下载并安装 Windows 4.x 版。" -ForegroundColor Yellow
} else {
    Write-Host "已检测到微信：$wxFound" -ForegroundColor Green
}

Write-Host "`n配置全部完成！接下来：" -ForegroundColor Green
Write-Host "1. 打开 config.json 配置你的会话白名单、群昵称和回复人设（默认开启白名单防误发）"
Write-Host "2. 双击「一键启动.bat」（首次运行会自动打开屏幕阅读器标志）"
Write-Host "3. 若提示读不到会话列表，在托盘右键彻底退出微信再重开登录，或直接由程序自动回退到免 UIA 视觉模式"
Write-Host "4. 离开远程桌面时，双击「断开远程不锁屏.bat」，不要直接点右上角叉号！"
