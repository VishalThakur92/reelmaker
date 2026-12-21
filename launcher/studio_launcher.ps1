# Reelmaker Studio launcher: one click always gives the latest Studio.
#
#   1. Brings this checkout up to date (fast-forward from GitHub; only on main with no
#      uncommitted changes to tracked files; skipped quietly when offline).
#   2. A Studio already running on the port that is this checkout's latest code: just opens it.
#   3. One that is out of date (another checkout, or started before the code last changed;
#      a Studio too old to answer /api/about counts as out of date): it is closed and started
#      again, unless it is rendering, exporting or setting up - then it is left alone and opened.
#   4. Otherwise starts the Studio on the most recently opened project (or the one passed).
#
# Used by the "Reelmaker Studio" shortcut (launcher/install_shortcut.ps1) and Reelmaker Studio.bat.
# This window is the Studio: closing it stops the Studio.
param([string]$Project = "", [int]$Port = 8765, [switch]$NoBrowser)   # -NoBrowser: for tests

$ErrorActionPreference = "Continue"
$Repo = Split-Path -Parent $PSScriptRoot
$Url = "http://127.0.0.1:$Port/"
$Host.UI.RawUI.WindowTitle = "Reelmaker Studio"
Set-Location $Repo

function Say($text) { Write-Host "Reelmaker Studio: $text" }

# 1. latest code
$env:GIT_TERMINAL_PROMPT = "0"
$branch = (git rev-parse --abbrev-ref HEAD 2>$null)
if ($branch -eq "main") {
    $dirty = (git status --porcelain --untracked-files=no 2>$null)
    if (-not $dirty) {
        $before = (git rev-parse HEAD 2>$null)
        git -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=10 pull --ff-only --quiet origin main 2>$null | Out-Null
        $after = (git rev-parse HEAD 2>$null)
        if ($before -ne $after) { Say "updated to the latest version ($((git log -1 --format=%s 2>$null)))" }
    } else {
        Say "this checkout has uncommitted changes: not updating it"
    }
} elseif ($branch) {
    Say "this checkout is on branch '$branch', not main: starting it as it is"
}

# the same stamp as studio.code_stamp(): newest whole-second mtime of reelmaker/*.py and studio_web/*
function Get-CodeStamp {
    $files = @(Get-ChildItem -File -Path (Join-Path $Repo "reelmaker") -Filter "*.py") +
             @(Get-ChildItem -File -Path (Join-Path $Repo "reelmaker\studio_web"))
    $newest = ($files | Measure-Object -Property LastWriteTimeUtc -Maximum).Maximum
    return [long][Math]::Floor(([DateTimeOffset]$newest).ToUnixTimeMilliseconds() / 1000)
}

function Stop-OldStudio([int]$procId) {
    $p = Get-CimInstance Win32_Process -Filter "ProcessId=$procId" -ErrorAction SilentlyContinue
    if (-not $p) { return }
    $parent = Get-CimInstance Win32_Process -Filter "ProcessId=$($p.ParentProcessId)" -ErrorAction SilentlyContinue
    Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
    # close the console that ran it too (an old Reelmaker Studio.bat waits on "pause")
    if ($parent -and $parent.Name -match '^(cmd|powershell|pwsh)\.exe$' -and
        $parent.CommandLine -match 'Reelmaker Studio|studio_launcher|reelmaker\.studio') {
        Stop-Process -Id $parent.ProcessId -Force -ErrorAction SilentlyContinue
    }
    for ($i = 0; $i -lt 50; $i++) {
        if (-not (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)) { return }
        Start-Sleep -Milliseconds 100
    }
}

# 2-3. a Studio already on the port?
$listen = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
if ($listen) {
    $about = $null
    try { $about = Invoke-RestMethod -Uri ($Url + "api/about") -TimeoutSec 4 } catch { }
    $stamp = Get-CodeStamp
    $sameDir = $false
    if ($about) {
        try { $sameDir = [IO.Path]::GetFullPath($about.code_dir).TrimEnd('\') -eq [IO.Path]::GetFullPath($Repo).TrimEnd('\') } catch { }
    }
    if ($about -and $sameDir -and ([long]$about.code_stamp -eq $stamp)) {
        Say "already running the latest version: opening it"
        if (-not $NoBrowser) { Start-Process $Url }
        exit 0
    }
    $owner = Get-CimInstance Win32_Process -Filter "ProcessId=$($listen.OwningProcess)" -ErrorAction SilentlyContinue
    if (-not $about -and -not ($owner -and $owner.CommandLine -match 'reelmaker\.studio')) {
        Say "port $Port is used by another program ($($owner.Name)). Close it and try again."
        Read-Host "Press Enter to close"
        exit 1
    }
    # out of date: busy?
    $busy = $null
    if ($about) { $busy = $about.busy }
    else {
        try {
            $r = Invoke-RestMethod -Uri ($Url + "api/render") -TimeoutSec 4
            if ($r.state -eq "rendering" -or @($r.queued).Count -gt 0) { $busy = "a render" }
        } catch { }
        try {
            $s = Invoke-RestMethod -Uri ($Url + "api/setup") -TimeoutSec 4
            if ($s.state -eq "running") { $busy = "setup" }
        } catch { }
    }
    if ($busy) {
        Say "an older Studio is running $busy, so it was left alone. Opening it; click this icon again when it is done to get the latest version."
        if (-not $NoBrowser) { Start-Process $Url }
        Start-Sleep -Seconds 8
        exit 0
    }
    Say "closing an out-of-date Studio and starting the latest version"
    Stop-OldStudio $listen.OwningProcess
}

# 4. which project: the one passed, else the most recently opened one
if (-not $Project) {
    $reg = if ($env:REELMAKER_REGISTRY) { $env:REELMAKER_REGISTRY } else { Join-Path $HOME ".reelmaker\projects.json" }
    if (Test-Path $reg) {
        try {
            $last = (Get-Content $reg -Raw -Encoding UTF8 | ConvertFrom-Json).projects |
                Where-Object { $_.path -and (Test-Path $_.path) } |
                Sort-Object { $_.opened } -Descending | Select-Object -First 1
            if ($last) { $Project = $last.path }
        } catch { }
    }
}

$serveArgs = @("-m", "reelmaker.studio", "serve")
if ($Project) { $serveArgs += $Project }
$serveArgs += @("--port", "$Port")
if ($NoBrowser) { $serveArgs += "--no-browser" }
python @serveArgs
if ($LASTEXITCODE -ne 0) {
    Say "the Studio stopped with an error (exit $LASTEXITCODE)."
    Read-Host "Press Enter to close"
}
