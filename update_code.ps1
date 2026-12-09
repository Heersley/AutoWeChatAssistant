$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    Write-Host "未检测到 Git，请先在服务器安装 Git for Windows，或用下面命令安装：" -ForegroundColor Yellow
    Write-Host "  winget install --id Git.Git -e --source winget"
    exit 1
}

if (-not (Test-Path (Join-Path $root ".git"))) {
    Write-Host "当前目录不是 Git 仓库（缺少 .git）。请先用 git clone 拉取仓库后再运行本脚本。" -ForegroundColor Red
    exit 1
}

$reqPath = Join-Path $root "requirements.txt"
$oldReqHash = if (Test-Path $reqPath) { (Get-FileHash $reqPath -Algorithm SHA256).Hash } else { "" }

Write-Host "=== 正在从 GitHub 拉取最新代码 ===" -ForegroundColor Cyan
git pull --rebase --autostash
if ($LASTEXITCODE -ne 0) {
    Write-Host "拉取失败，请检查上方输出（如果是本地改动冲突，可先运行 git status 查看）。" -ForegroundColor Red
    exit $LASTEXITCODE
}

$newReqHash = if (Test-Path $reqPath) { (Get-FileHash $reqPath -Algorithm SHA256).Hash } else { "" }
$venvPy = Join-Path $root ".venv\Scripts\python.exe"
if (($oldReqHash -ne $newReqHash) -and (Test-Path $venvPy)) {
    Write-Host "`n检测到 requirements.txt 有变化，正在更新依赖..." -ForegroundColor Cyan
    & $venvPy -m pip install -r $reqPath -i https://mirrors.aliyun.com/pypi/simple/ --trusted-host mirrors.aliyun.com
    if ($LASTEXITCODE -ne 0) {
        & $venvPy -m pip install -r $reqPath
    }
}

Write-Host "`n更新完成！（.venv、config.json、profiles.json 和 contacts.db 均保持不动）" -ForegroundColor Green
