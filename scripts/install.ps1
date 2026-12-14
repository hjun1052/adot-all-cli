#Requires -Version 5.1
$ErrorActionPreference = "Stop"

$Repo = if ($env:ADOT_GITHUB_REPO) { $env:ADOT_GITHUB_REPO } else { "hjun1052/adot-all-cli" }
$Branch = if ($env:ADOT_BRANCH) { $env:ADOT_BRANCH } else { "main" }
$InstallDir = if ($env:ADOT_INSTALL_DIR) { $env:ADOT_INSTALL_DIR } else { Join-Path $env:LOCALAPPDATA "adot-cli" }

function Write-Info($msg) {
    Write-Host "[adot-cli] $msg" -ForegroundColor Cyan
}

if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    throw "Python 3.9+ (python)이 필요합니다."
}
if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    throw "git이 필요합니다."
}

$ParentDir = Split-Path -Parent $InstallDir
if (-not (Test-Path $ParentDir)) {
    New-Item -ItemType Directory -Path $ParentDir -Force | Out-Null
}

if (Test-Path (Join-Path $InstallDir ".git")) {
    Write-Info "기존 설치본 업데이트 중 ($InstallDir)..."
    git -C $InstallDir fetch origin $Branch
    git -C $InstallDir pull --ff-only origin $Branch
} else {
    Write-Info "GitHub 저장소($Repo) 클론 중..."
    $GhCmd = Get-Command gh -ErrorAction SilentlyContinue
    $GhLoggedIn = $false
    if ($GhCmd) {
        & gh auth status *> $null
        if ($LASTEXITCODE -eq 0) { $GhLoggedIn = $true }
    }

    $Token = if ($env:GH_TOKEN) { $env:GH_TOKEN } elseif ($env:GITHUB_TOKEN) { $env:GITHUB_TOKEN } else { $null }

    if ($GhLoggedIn) {
        & gh repo clone $Repo $InstallDir -- --branch $Branch
    } elseif ($Token) {
        git clone --branch $Branch "https://x-access-token:${Token}@github.com/${Repo}.git" $InstallDir
        git -C $InstallDir remote set-url origin "https://github.com/${Repo}.git"
    } else {
        git clone --branch $Branch "https://github.com/${Repo}.git" $InstallDir
    }
}

$BinDir = Join-Path $InstallDir "bin"
$UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
if (-not ($UserPath -split ";" | Where-Object { $_ -eq $BinDir })) {
    $NewPath = if ($UserPath) { "$BinDir;$UserPath" } else { $BinDir }
    [Environment]::SetEnvironmentVariable("Path", $NewPath, "User")
    $env:Path = "$BinDir;$env:Path"
    Write-Info "사용자 PATH에 추가됨: $BinDir"
}

Write-Info "설치 완료!"
& (Join-Path $BinDir "adot.cmd") --version
Write-Info "새 터미널에서 'adot' 명령을 사용할 수 있습니다. 업데이트는 'adot update'로 실행하세요."
