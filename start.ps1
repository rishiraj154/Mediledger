param(
    [switch]$NoBrowser,
    [switch]$ResetDb
)

$ErrorActionPreference = "Continue"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$LogsDir = Join-Path $Root "logs"
$PidFile = Join-Path $LogsDir "pids.json"
$IsDotSourced = ($MyInvocation.InvocationName -eq '.')

function Write-Step($msg) { Write-Host "[MediLedger] $msg" -ForegroundColor Cyan }
function Write-Ok($msg)   { Write-Host "[OK] $msg" -ForegroundColor Green }
function Write-Warn($msg) { Write-Host "[WARN] $msg" -ForegroundColor Yellow }
function Write-Err($msg)  { Write-Host "[ERROR] $msg" -ForegroundColor Red }

function Test-TcpPort([string]$HostName, [int]$Port) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $ar = $client.BeginConnect($HostName, $Port, $null, $null)
        if ($ar.AsyncWaitHandle.WaitOne(300, $false)) {
            $client.EndConnect($ar)
            return $true
        }
        return $false
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

function Stop-PidTree($PidVal) {
    if ($PidVal) {
        & taskkill /PID $PidVal /T /F 2>$null | Out-Null
    }
}

function Save-Pids($HardhatPid, $BackendPid, $SensorsPid) {
    $obj = [ordered]@{
        hardhat = $HardhatPid
        backend = $BackendPid
        sensors = $SensorsPid
    }
    $obj | ConvertTo-Json | Set-Content -Path $PidFile -Encoding UTF8
}

function Stop-PreviousRun {
    if (Test-Path $PidFile) {
        Write-Warn "Found PIDs from a previous run; cleaning up..."
        try {
            $prev = Get-Content $PidFile -Raw -ErrorAction Stop | ConvertFrom-Json
            Stop-PidTree $prev.sensors
            Stop-PidTree $prev.backend
            Stop-PidTree $prev.hardhat
            Start-Sleep -Milliseconds 400
        } catch {
            # Ignore malformed PID file
        }
        Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
    }
}

function Show-LogTail($Path, $Lines = 15) {
    if (Test-Path $Path) {
        $content = Get-Content $Path -Tail $Lines -ErrorAction SilentlyContinue
        if ($content) {
            Write-Host "--- $Path ---" -ForegroundColor DarkGray
            $content | ForEach-Object { Write-Host $_ -ForegroundColor DarkGray }
        }
    }
}

$hardhatProc = $null
$backendProc = $null
$sensorsProc = $null
$failed = $false

try {
    Write-Host ""
    Write-Host "========================================" -ForegroundColor Blue
    Write-Host "       MediLedger IoT - One-Click Start " -ForegroundColor Blue
    Write-Host "========================================" -ForegroundColor Blue
    Write-Host ""

    # 1. Check prerequisites
    Write-Step "Checking prerequisites (Python 3.10+, Node.js, npm)..."
    $pyCmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $pyCmd) { throw "Python not found on PATH. Install Python 3.10+ and re-run." }
    & python -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)"
    if ($LASTEXITCODE -ne 0) {
        $ver = (& python --version 2>&1) | Out-String
        throw "Python 3.10+ is required (found: $($ver.Trim()))."
    }

    $nodeCmd = Get-Command node -ErrorAction SilentlyContinue
    $npmCmd = Get-Command npm.cmd -ErrorAction SilentlyContinue
    $npxCmd = Get-Command npx.cmd -ErrorAction SilentlyContinue
    if (-not $nodeCmd -or -not $npmCmd -or -not $npxCmd) {
        throw "Node.js / npm / npx not found on PATH. Install Node.js 18/20/22 LTS and re-run."
    }
    $pyVer = ((& python --version 2>&1) | Out-String).Trim()
    $nodeVer = ((& node --version 2>&1) | Out-String).Trim()
    Write-Ok "$pyVer, Node $nodeVer"

    # 2. First-time setup (idempotent)
    $venvDir = Join-Path $Root "venv"
    $venvPy = Join-Path $venvDir "Scripts\python.exe"
    $venvValid = $false
    if (Test-Path $venvPy) {
        & $venvPy -m pip --version *> $null
        if ($LASTEXITCODE -eq 0) { $venvValid = $true }
    }
    if (-not $venvValid) {
        Write-Step "Creating Python virtual environment (venv)..."
        if (Test-Path $venvDir) {
            & python -m venv --clear $venvDir
        } else {
            & python -m venv $venvDir
        }
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path $venvPy)) {
            throw "Failed to create Python virtual environment."
        }
    }

    & $venvPy -c "import importlib.util, sys; sys.exit(0 if all(importlib.util.find_spec(m) for m in ('flask','web3','paho.mqtt.client')) else 1)"
    if ($LASTEXITCODE -ne 0) {
        Write-Step "Installing Python dependencies from requirements.txt..."
        & $venvPy -m pip install -r (Join-Path $Root "requirements.txt")
        if ($LASTEXITCODE -ne 0) { throw "pip install failed." }
    } else {
        Write-Ok "Python dependencies ready."
    }

    $bcDir = Join-Path $Root "blockchain"
    $nodeModulesDir = Join-Path $bcDir "node_modules"
    if (-not (Test-Path $nodeModulesDir)) {
        Write-Step "Installing Hardhat dependencies (npm install)..."
        Push-Location $bcDir
        try {
            & npm.cmd install
            if ($LASTEXITCODE -ne 0) { throw "npm install failed in blockchain/." }
        } finally {
            Pop-Location
        }
    } else {
        Write-Ok "Blockchain dependencies ready."
    }

    # 3. Clean previous run & verify ports
    New-Item -ItemType Directory -Path $LogsDir -Force | Out-Null
    Stop-PreviousRun

    if (Test-TcpPort "127.0.0.1" 8545) {
        throw "Port 8545 is already in use. Stop the existing process (or run stop.bat) and try again."
    }
    if (Test-TcpPort "127.0.0.1" 5000) {
        throw "Port 5000 is already in use. Stop the existing process (or run stop.bat) and try again."
    }

    # 4. Start Hardhat node
    $hhOut = Join-Path $LogsDir "hardhat.log"
    $hhErr = Join-Path $LogsDir "hardhat.err.log"
    Write-Step "Starting local Hardhat blockchain node on 127.0.0.1:8545..."
    $hardhatProc = Start-Process -FilePath $npxCmd.Source `
        -ArgumentList @("hardhat", "node") `
        -WorkingDirectory $bcDir `
        -WindowStyle Hidden `
        -RedirectStandardOutput $hhOut `
        -RedirectStandardError $hhErr `
        -PassThru
    $null = $hardhatProc.Handle
    Save-Pids $hardhatProc.Id $null $null

    $rpcReady = $false
    $deadline = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $deadline) {
        if ($hardhatProc.HasExited) {
            Show-LogTail $hhOut
            Show-LogTail $hhErr
            throw "Hardhat node exited unexpectedly."
        }
        try {
            $resp = Invoke-RestMethod -Uri "http://127.0.0.1:8545" -Method Post `
                -ContentType "application/json" `
                -Body '{"jsonrpc":"2.0","method":"eth_blockNumber","params":[],"id":1}' `
                -TimeoutSec 2 -ErrorAction Stop
            if ($null -ne $resp.result) {
                $rpcReady = $true
                break
            }
        } catch {
            Start-Sleep -Milliseconds 400
        }
    }
    if (-not $rpcReady) {
        Show-LogTail $hhOut
        Show-LogTail $hhErr
        throw "Timed out waiting for Hardhat node on 127.0.0.1:8545."
    }
    Write-Ok "Hardhat node is ready."

    # 5. Deploy smart contract
    Write-Step "Deploying MediLedger smart contract..."
    Push-Location $bcDir
    try {
        & npx.cmd hardhat run scripts/deploy.js --network localhost
        if ($LASTEXITCODE -ne 0) { throw "Contract deployment failed." }
    } finally {
        Pop-Location
    }
    $deployedJson = Join-Path $bcDir "deployed.json"
    if (-not (Test-Path $deployedJson)) {
        throw "deployed.json was not generated after deployment."
    }
    Write-Ok "Smart contract deployed."

    # 6. Keep persistent SQLite DB across restarts unless -ResetDb is passed
    if ($ResetDb) {
        foreach ($dbCandidate in @(
            (Join-Path $Root "backend\mediledger.db"),
            (Join-Path $Root "mediledger.db")
        )) {
            if (Test-Path $dbCandidate) {
                Remove-Item $dbCandidate -Force -ErrorAction Stop
                Write-Ok "Reset database ($dbCandidate)."
            }
        }
    } else {
        Write-Ok "Keeping existing SQLite database (backend\mediledger.db)."
    }

    # 7. Start Flask backend
    $beDir = Join-Path $Root "backend"
    $beOut = Join-Path $LogsDir "backend.log"
    $beErr = Join-Path $LogsDir "backend.err.log"
    Write-Step "Starting Flask backend on http://127.0.0.1:5000..."
    $backendProc = Start-Process -FilePath $venvPy `
        -ArgumentList @("-u", "app.py") `
        -WorkingDirectory $beDir `
        -WindowStyle Hidden `
        -RedirectStandardOutput $beOut `
        -RedirectStandardError $beErr `
        -PassThru
    $null = $backendProc.Handle
    Save-Pids $hardhatProc.Id $backendProc.Id $null

    $webReady = $false
    $deadline = (Get-Date).AddSeconds(20)
    while ((Get-Date) -lt $deadline) {
        if ($backendProc.HasExited) {
            Show-LogTail $beOut
            Show-LogTail $beErr
            throw "Flask backend exited unexpectedly."
        }
        try {
            $r = Invoke-WebRequest -Uri "http://127.0.0.1:5000/login" -UseBasicParsing -TimeoutSec 2 -ErrorAction Stop
            if ($r.StatusCode -eq 200) {
                $webReady = $true
                break
            }
        } catch {
            Start-Sleep -Milliseconds 400
        }
    }
    if (-not $webReady) {
        Show-LogTail $beOut
        Show-LogTail $beErr
        throw "Timed out waiting for Flask backend on http://127.0.0.1:5000."
    }
    Write-Ok "Flask backend is ready."

    # 8. Start sensor simulator
    $snDir = Join-Path $Root "sensors"
    $snOut = Join-Path $LogsDir "sensors.log"
    $snErr = Join-Path $LogsDir "sensors.err.log"
    Write-Step "Starting wearable sensor simulator..."
    $sensorsProc = Start-Process -FilePath $venvPy `
        -ArgumentList @("-u", "sensor_simulator.py") `
        -WorkingDirectory $snDir `
        -WindowStyle Hidden `
        -RedirectStandardOutput $snOut `
        -RedirectStandardError $snErr `
        -PassThru
    $null = $sensorsProc.Handle
    Save-Pids $hardhatProc.Id $backendProc.Id $sensorsProc.Id
    Write-Ok "Sensor simulator started."

    # 9. Open browser & monitor
    if (-not $NoBrowser) {
        Start-Process "http://127.0.0.1:5000"
    }

    Write-Host ""
    Write-Host "========================================" -ForegroundColor Green
    Write-Host " MediLedger IoT is RUNNING!             " -ForegroundColor Green
    Write-Host " URL: http://127.0.0.1:5000             " -ForegroundColor Green
    Write-Host " Logins:                                " -ForegroundColor Green
    Write-Host "   Admin : admin   / admin123           " -ForegroundColor Green
    Write-Host "   Doctor: doctor1 / doc123             " -ForegroundColor Green
    Write-Host "   Nurse : nurse1  / nurse123           " -ForegroundColor Green
    Write-Host " Logs: .\logs\                          " -ForegroundColor Green
    Write-Host " Press Q, Enter, or Ctrl+C to stop all. " -ForegroundColor Yellow
    Write-Host "========================================" -ForegroundColor Green
    Write-Host ""

    $canReadKey = [Environment]::UserInteractive -and -not [Console]::IsInputRedirected
    while ($true) {
        if ($hardhatProc.HasExited) {
            Write-Err "Hardhat node stopped unexpectedly."
            Show-LogTail $hhErr
            throw "Hardhat exited."
        }
        if ($backendProc.HasExited) {
            Write-Err "Flask backend stopped unexpectedly."
            Show-LogTail $beErr
            throw "Backend exited."
        }
        if ($sensorsProc.HasExited) {
            Write-Err "Sensor simulator stopped unexpectedly."
            Show-LogTail $snErr
            throw "Sensor simulator exited."
        }
        if ($canReadKey -and [Console]::KeyAvailable) {
            $k = [Console]::ReadKey($true)
            if ($k.Key -eq [ConsoleKey]::Q -or $k.Key -eq [ConsoleKey]::Enter) {
                break
            }
        }
        Start-Sleep -Milliseconds 500
    }
} catch {
    $failed = $true
    Write-Err $_.Exception.Message
} finally {
    Write-Host ""
    Write-Step "Stopping MediLedger IoT services..."
    if ($sensorsProc) { Stop-PidTree $sensorsProc.Id }
    if ($backendProc) { Stop-PidTree $backendProc.Id }
    if ($hardhatProc) { Stop-PidTree $hardhatProc.Id }
    Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
    Write-Ok "All services stopped."
}

if ($failed -and -not $IsDotSourced) {
    exit 1
}
