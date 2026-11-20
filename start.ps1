<#
One entry point for the local haoka stack (Windows PowerShell 5.1).

  start.ps1            production: backend on 8123 serving frontend/dist, open browser
  start.ps1 dev        backend + Vite dev server on 5173
  start.ps1 status     read-only: show what is running
  start.ps1 stop       stop only backend/vite processes that belong to this project
  start.ps1 rebuild    rebuild frontend/dist

This script NEVER starts xhs_bot.py and NEVER kills a process it cannot identify
as this project's backend/vite. Bound to 127.0.0.1 unless -Lan is passed in dev.
#>
param(
    [Parameter(Position = 0)]
    [ValidateSet('start', 'dev', 'stop', 'status', 'rebuild')]
    [string]$Action = 'start',
    [switch]$NoBrowser,
    [switch]$Lan,
    [switch]$RebuildFrontend
)

$ErrorActionPreference = 'Stop'

$Root        = $PSScriptRoot
$Backend     = Join-Path $Root 'backend'
$Frontend    = Join-Path $Root 'frontend'
$Dist        = Join-Path $Frontend 'dist'
$Python      = Join-Path $Backend '.venv\Scripts\python.exe'
$ViteJs      = Join-Path $Frontend 'node_modules\vite\bin\vite.js'
$DataDir     = Join-Path $Root 'data'
$PidFile     = Join-Path $DataDir 'backend.pid'
$VitePidFile = Join-Path $DataDir 'vite.pid'
$Port        = 8123
$VitePort    = 5173
$BaseUrl     = "http://127.0.0.1:$Port"
$DevUrl      = "http://127.0.0.1:$VitePort/"

# Local requests must never be routed through v2rayN / corporate proxy.
$env:NO_PROXY = '127.0.0.1,localhost'
$env:no_proxy = '127.0.0.1,localhost'

# Get-Command can return an array when the exe appears more than once in PATH.
# Always collapse to a single string path before passing it to Start-Process.
$curlInfo = @(Get-Command curl.exe -CommandType Application -ErrorAction SilentlyContinue)
$nodeInfo = @(Get-Command node.exe -CommandType Application -ErrorAction SilentlyContinue)
$CurlExe = if ($curlInfo.Count -gt 0) { [string]$curlInfo[0].Source } else { '' }
$NodeExe = if ($nodeInfo.Count -gt 0) { [string]$nodeInfo[0].Source } else { '' }


function Write-Step($msg) { Write-Host "[haoka] $msg" }
function Write-Good($msg) { Write-Host "[  OK ] $msg" -ForegroundColor Green }
function Write-Warn($msg) { Write-Host "[ WARN] $msg" -ForegroundColor Yellow }
function Fail($msg) {
    Write-Host "[ FAIL] $msg" -ForegroundColor Red
    exit 1
}


function Get-ListenerPids([int]$p) {
    $ids = @()
    try {
        $conns = Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue
        if ($conns) {
            foreach ($c in $conns) { $ids += [int]$c.OwningProcess }
        }
    } catch {
        # Old Windows without Get-NetTCPConnection: parse netstat instead.
        $lines = netstat -ano -p tcp 2>$null | Select-String (":$p\s+.*LISTENING")
        foreach ($l in $lines) {
            $parts = @(($l.ToString() -split '\s+') | Where-Object { $_ -ne '' })
            if ($parts.Count -ge 5) { $ids += [int]$parts[-1] }
        }
    }
    return @($ids | Select-Object -Unique)
}


function Test-Health {
    try {
        if ($CurlExe) {
            $code = & $CurlExe -s -o NUL -w '%{http_code}' --noproxy '*' --max-time 2 "$BaseUrl/api/health" 2>$null
            return (([string]$code).Trim() -eq '200')
        }
        $r = Invoke-WebRequest -UseBasicParsing -Uri "$BaseUrl/api/health" -TimeoutSec 2 -ErrorAction Stop
        return ($r.StatusCode -eq 200)
    } catch {
        return $false
    }
}


function Assert-Env {
    if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
        Fail "Python not found: $Python`n         Create it with:  python -m venv backend\.venv`n         then:            backend\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt"
    }
    if (-not (Test-Path -LiteralPath (Join-Path $Backend 'run.py') -PathType Leaf)) {
        Fail "backend\run.py missing. Wrong folder? Root = $Root"
    }
    if (-not (Test-Path -LiteralPath (Join-Path $Backend 'config.json') -PathType Leaf)) {
        Fail "backend\config.json missing. Copy backend\config.example.json and fill in your keys."
    }
    if (-not (Test-Path -LiteralPath $DataDir)) {
        New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
    }
}


function Assert-Node {
    if (-not $NodeExe) { Fail 'node.exe not found in PATH. Install Node.js first.' }
    if (-not (Test-Path -LiteralPath $ViteJs -PathType Leaf)) {
        Fail "Vite not found: $ViteJs`n         Run:  cd frontend; pnpm install"
    }
}


function Ensure-Dist([bool]$force) {
    $index = Join-Path $Dist 'index.html'
    if ((Test-Path -LiteralPath $index -PathType Leaf) -and -not $force) { return }
    Assert-Node
    Write-Step 'Building frontend (dist missing or rebuild requested) ...'
    Push-Location $Frontend
    try {
        & $NodeExe $ViteJs build --logLevel warn
        if ($LASTEXITCODE -ne 0) { Fail "vite build failed (exit $LASTEXITCODE)" }
    } finally {
        Pop-Location
    }
    if (-not (Test-Path -LiteralPath $index -PathType Leaf)) {
        Fail 'vite build finished but dist\index.html is missing'
    }
    Write-Good 'frontend built -> frontend\dist'
}


function Open-Url([string]$u) {
    if ($NoBrowser) { return }
    try { Start-Process -FilePath $u | Out-Null }
    catch { Write-Warn "cannot open browser automatically: $_" }
}


function Start-Backend {
    $listeners = @(Get-ListenerPids $Port)
    if ($listeners.Count -gt 0) {
        if (Test-Health) {
            Write-Good "backend already healthy on $BaseUrl (PID $($listeners -join ',')); left untouched"
            return
        }
        Write-Warn "port $Port is busy but /api/health did not answer:"
        foreach ($existing in $listeners) {
            $ci = Get-CimInstance Win32_Process -Filter "ProcessId=$existing" -ErrorAction SilentlyContinue
            $cl = if ($ci) { [string]$ci.CommandLine } else { '(unknown)' }
            Write-Warn "  PID $existing : $cl"
        }
        Fail "Refusing to kill an unknown process. Inspect it, or run: start.bat stop"
    }

    Write-Step "starting backend: $Python run.py  (minimized window)"
    try {
        $proc = Start-Process -FilePath $Python -ArgumentList 'run.py' `
            -WorkingDirectory $Backend -WindowStyle Minimized -PassThru -ErrorAction Stop
    } catch {
        Fail "cannot start backend: $_"
    }
    $ok = $false
    for ($i = 0; $i -lt 60; $i++) {
        Start-Sleep -Milliseconds 500
        if (Test-Health) { $ok = $true; break }
        if ($proc.HasExited) { break }
    }
    if (-not $ok) {
        Fail "backend did not become healthy in 30s. Run this manually to see the error:`n         cd /d $Backend`n         .venv\Scripts\python.exe run.py"
    }
    # Record the process that actually owns the port, not the launcher: some
    # Python installs spawn a child, and Stop-All must be able to kill it.
    $live = @(Get-ListenerPids $Port)
    if ($live.Count -eq 0) { $live = @($proc.Id) }
    try { [System.IO.File]::WriteAllText($PidFile, ($live -join ',')) } catch { }
    Write-Good "backend ready: $BaseUrl/  (PID $($live -join ','))"
    Write-Step 'logs are in the minimized "python.exe" window; stop.bat stops it'
}


function Start-Vite {
    $listeners = @(Get-ListenerPids $VitePort)
    if ($listeners.Count -gt 0) {
        Write-Good "vite already running on $DevUrl (PID $($listeners -join ',')); left untouched"
        return
    }
    Assert-Node
    $viteArgs = '"' + $ViteJs + '"'
    if ($Lan) { $viteArgs += ' --host 0.0.0.0' }
    Write-Step "starting vite dev server$(if ($Lan) { ' (LAN exposed)' } else { '' }) ..."
    try {
        $vp = Start-Process -FilePath $NodeExe -ArgumentList $viteArgs `
            -WorkingDirectory $Frontend -WindowStyle Minimized -PassThru -ErrorAction Stop
    } catch {
        Fail "cannot start vite: $_"
    }
    $ready = $false
    for ($i = 0; $i -lt 40; $i++) {
        Start-Sleep -Milliseconds 500
        if (@(Get-ListenerPids $VitePort).Count -gt 0) { $ready = $true; break }
        if ($vp.HasExited) { break }
    }
    if (-not $ready) { Fail "vite did not listen on $VitePort in 20s; check the minimized window" }
    $live = @(Get-ListenerPids $VitePort)
    if ($live.Count -eq 0) { $live = @($vp.Id) }
    try { [System.IO.File]::WriteAllText($VitePidFile, ($live -join ',')) } catch { }
    Write-Good "vite ready: $DevUrl  (PID $($live -join ','))"
}


function Stop-One([string]$name, [int]$p, [string]$pidFile) {
    $portIds = @(Get-ListenerPids $p)
    $ids = @()
    if (Test-Path -LiteralPath $pidFile -PathType Leaf) {
        $raw = [System.IO.File]::ReadAllText($pidFile).Trim()
        foreach ($part in ($raw -split ',')) {
            if ($part.Trim() -match '^\d+$') { $ids += [int]$part.Trim() }
        }
    }
    foreach ($i in $portIds) { $ids += $i }

    $did = 0
    foreach ($id in @($ids | Select-Object -Unique)) {
        $ci = Get-CimInstance Win32_Process -Filter "ProcessId=$id" -ErrorAction SilentlyContinue
        if (-not $ci) { continue }
        $cl = [string]$ci.CommandLine
        $exe = [string]$ci.ExecutablePath
        # A pid found on our own port and running python/node is ours even if
        # its command line is empty (spawned child); anything else must match.
        $ours = ($cl -match 'run\.py|vite') -or ($exe -eq $Python) -or
                (($portIds -contains $id) -and ($exe -match '(pythonw?|node)\.exe$'))
        if (-not $ours) {
            Write-Warn "skipped PID $id on port $p : not this project ($cl)"
            continue
        }
        try {
            Stop-Process -Id $id -Force -ErrorAction Stop
            Write-Good "stopped $name (PID $id)"
            $did++
        } catch {
            Write-Warn "could not stop PID $id : $_"
        }
    }
    try { [System.IO.File]::Delete($pidFile) } catch { }
    return $did
}


function Stop-All {
    $n = 0
    $n += Stop-One 'vite' $VitePort $VitePidFile
    $n += Stop-One 'backend' $Port $PidFile
    if ($n -eq 0) { Write-Step 'nothing to stop' }
    Start-Sleep -Milliseconds 800
    if (@(Get-ListenerPids $Port).Count -gt 0 -or @(Get-ListenerPids $VitePort).Count -gt 0) {
        Write-Warn 'some ports are still listening; inspect them manually'
    }
}


function Show-Status {
    $b = @(Get-ListenerPids $Port)
    $v = @(Get-ListenerPids $VitePort)
    Write-Host ''
    Write-Host "  root      : $Root"
    if ($b.Count -gt 0 -and (Test-Health)) {
        Write-Host "  backend   : running  $BaseUrl/  (PID $($b -join ','))" -ForegroundColor Green
    } elseif ($b.Count -gt 0) {
        Write-Host "  backend   : port $Port busy, /api/health not answering  (PID $($b -join ','))" -ForegroundColor Yellow
    } else {
        Write-Host '  backend   : stopped'
    }
    if ($v.Count -gt 0) {
        Write-Host "  vite      : running  $DevUrl  (PID $($v -join ','))" -ForegroundColor Green
    } else {
        Write-Host '  vite      : stopped'
    }
    $index = Join-Path $Dist 'index.html'
    if (Test-Path -LiteralPath $index -PathType Leaf) {
        $t = (Get-Item -LiteralPath $index).LastWriteTime.ToString('yyyy-MM-dd HH:mm:ss')
        Write-Host "  dist      : built $t"
    } else {
        Write-Host '  dist      : MISSING (start.bat will build it)' -ForegroundColor Yellow
    }
    Write-Host ''
}


Assert-Env

switch ($Action) {
    'status' {
        Show-Status
    }
    'stop' {
        Stop-All
    }
    'rebuild' {
        Ensure-Dist $true
        Write-Good 'done. A running backend serves dist from disk, no restart needed'
    }
    'dev' {
        Ensure-Dist ($RebuildFrontend.IsPresent)
        Start-Backend
        Start-Vite
        Open-Url $DevUrl
        Write-Step 'xhs_bot.py is NOT started by this script'
    }
    default {
        Ensure-Dist ($RebuildFrontend.IsPresent)
        Start-Backend
        Open-Url "$BaseUrl/"
        Write-Step 'xhs_bot.py is NOT started by this script'
    }
}
