<#
.SYNOPSIS
  BoardOps-Agent standalone local service manager (Ollama + FastAPI/Uvicorn).
  Launches independent background processes via Start-Process (survives IDE/agent restarts)
  without embedding secrets in command lines.

.EXAMPLE
  .\scripts\start_local_services.ps1 -DevDefaults
  .\scripts\start_local_services.ps1 -EnvFile .local_data\dual_node.env
  .\scripts\start_local_services.ps1 -Status
  .\scripts\start_local_services.ps1 -Stop
  .\scripts\start_local_services.ps1 -OllamaOnly
#>
[CmdletBinding()]
param(
    [switch]$Status,
    [switch]$Stop,
    [switch]$OllamaOnly,
    [switch]$ApiOnly,
    [switch]$DevDefaults,
    [string]$EnvFile = "",
    [string]$HostAddr = "0.0.0.0",
    [int]$Port = 8008,
    [string]$ModelsDir = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Path $PSScriptRoot -Parent
$LogDir = Join-Path $RepoRoot ".local_data\logs"
New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
$PidFile = Join-Path $LogDir "service_pids.json"

function Test-TcpPortOpen {
    param([string]$TargetHost, [int]$TargetPort)
    try {
        $client = New-Object System.Net.Sockets.TcpClient
        $iar = $client.BeginConnect($TargetHost, $TargetPort, $null, $null)
        $ok = $iar.AsyncWaitHandle.WaitOne(400, $false)
        if ($ok -and $client.Connected) {
            $client.EndConnect($iar)
            $client.Close()
            return $true
        }
        $client.Close()
        return $false
    } catch {
        return $false
    }
}

function Save-PidState {
    param([hashtable]$State)
    ($State | ConvertTo-Json -Depth 4) | Set-Content -LiteralPath $PidFile -Encoding UTF8
}

function Get-ServiceProcesses {
    $ollamaProcs = @(Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^ollama' })
    $apiProcs = @(Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'boardops\.api\.main' })
    return @{
        Ollama = $ollamaProcs
        Api    = $apiProcs
    }
}

if ($Status) {
    $procs = Get-ServiceProcesses
    $ollamaUp = Test-TcpPortOpen -TargetHost "127.0.0.1" -TargetPort 11434
    $apiUp = Test-TcpPortOpen -TargetHost "127.0.0.1" -TargetPort $Port
    Write-Host ("Ollama  (:11434) : {0} (PIDs: {1})" -f ($(if ($ollamaUp) { "UP" } else { "DOWN" }), (($procs.Ollama | ForEach-Object { $_.ProcessId }) -join ",")))
    Write-Host ("BoardOps(:{0})  : {1} (PIDs: {2})" -f $Port, $(if ($apiUp) { "UP" } else { "DOWN" }), (($procs.Api | ForEach-Object { $_.ProcessId }) -join ","))
    Write-Host "Logs dir         : $LogDir"
    exit 0
}

if ($Stop) {
    $procs = Get-ServiceProcesses
    if (-not $OllamaOnly) {
        foreach ($p in $procs.Api) {
            Write-Host "Stopping BoardOps API PID $($p.ProcessId)..."
            Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
        }
    }
    if (-not $ApiOnly) {
        foreach ($p in $procs.Ollama) {
            Write-Host "Stopping Ollama PID $($p.ProcessId)..."
            Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
        }
    }
    Write-Host "Stop complete."
    exit 0
}

$wantOllama = -not $ApiOnly
$wantApi = -not $OllamaOnly
$state = @{
    updated_at = (Get-Date).ToString("o")
    ollama_pid = $null
    api_pid    = $null
}

if ($wantOllama) {
    if (Test-TcpPortOpen -TargetHost "127.0.0.1" -TargetPort 11434) {
        Write-Host "[OK] Ollama already listening on 127.0.0.1:11434."
    } else {
        $ollamaExe = (Get-Command ollama -ErrorAction SilentlyContinue).Source
        if (-not $ollamaExe) {
            throw "ollama executable not found on PATH. Please install Ollama first."
        }
        $resolvedModels = $ModelsDir
        if (-not $resolvedModels) {
            $resolvedModels = $env:OLLAMA_MODELS
        }
        if (-not $resolvedModels) {
            $resolvedModels = [Environment]::GetEnvironmentVariable("OLLAMA_MODELS", "User")
        }
        if ($resolvedModels) {
            $env:OLLAMA_MODELS = $resolvedModels
        }
        $oOut = Join-Path $LogDir "ollama.stdout.log"
        $oErr = Join-Path $LogDir "ollama.stderr.log"
        $pOllama = Start-Process -FilePath $ollamaExe -ArgumentList @("serve") -WorkingDirectory $RepoRoot -WindowStyle Hidden -RedirectStandardOutput $oOut -RedirectStandardError $oErr -PassThru
        $state.ollama_pid = $pOllama.Id
        $ready = $false
        for ($i = 0; $i -lt 30; $i++) {
            Start-Sleep -Milliseconds 300
            if (Test-TcpPortOpen -TargetHost "127.0.0.1" -TargetPort 11434) {
                $ready = $true
                break
            }
        }
        if ($ready) {
            Write-Host "[OK] Ollama started (PID=$($pOllama.Id), 127.0.0.1:11434, OLLAMA_MODELS='$env:OLLAMA_MODELS')."
        } else {
            Write-Warning "Ollama process started (PID=$($pOllama.Id)) but :11434 is not ready yet; check $oErr"
        }
    }
}

if ($wantApi) {
    if (Test-TcpPortOpen -TargetHost "127.0.0.1" -TargetPort $Port) {
        Write-Host "[OK] BoardOps API already listening on 127.0.0.1:$Port."
    } else {
        $uvicornExe = Join-Path $RepoRoot ".venv\Scripts\uvicorn.exe"
        if (-not (Test-Path -LiteralPath $uvicornExe)) {
            throw "Virtualenv uvicorn not found at $uvicornExe. Run 'uv sync --extra dev --extra agent --extra distributed' first."
        }
        if ($EnvFile) {
            if (-not (Test-Path -LiteralPath $EnvFile)) {
                throw "EnvFile not found: $EnvFile"
            }
            foreach ($rawLine in (Get-Content -LiteralPath $EnvFile -Encoding UTF8)) {
                $line = $rawLine.Trim()
                if (-not $line -or $line.StartsWith("#")) { continue }
                $eqIdx = $line.IndexOf("=")
                if ($eqIdx -gt 0) {
                    $k = $line.Substring(0, $eqIdx).Trim()
                    $v = $line.Substring($eqIdx + 1).Trim().Trim("'").Trim('"')
                    [Environment]::SetEnvironmentVariable($k, $v, "Process")
                }
            }
        }
        if ($DevDefaults) {
            $env:ALLOW_DEV_DEFAULTS = "true"
            $env:SEED_DEFAULT_USERS = "true"
        }
        $env:PYTHONUNBUFFERED = "1"
        $env:PYTHONUTF8 = "1"
        $aOut = Join-Path $LogDir "boardops_api.stdout.log"
        $aErr = Join-Path $LogDir "boardops_api.stderr.log"
        $pApi = Start-Process -FilePath $uvicornExe -ArgumentList @("boardops.api.main:app", "--host", $HostAddr, "--port", "$Port") -WorkingDirectory $RepoRoot -WindowStyle Hidden -RedirectStandardOutput $aOut -RedirectStandardError $aErr -PassThru
        $state.api_pid = $pApi.Id
        $ready = $false
        for ($i = 0; $i -lt 40; $i++) {
            Start-Sleep -Milliseconds 500
            if (Test-TcpPortOpen -TargetHost "127.0.0.1" -TargetPort $Port) {
                $ready = $true
                break
            }
            if ($pApi.HasExited) {
                break
            }
        }
        if ($ready) {
            Write-Host "[OK] BoardOps API started (PID=$($pApi.Id), http://127.0.0.1:$Port/)."
        } elseif ($pApi.HasExited) {
            Write-Warning "BoardOps API exited early (ExitCode=$($pApi.ExitCode)); tail of ${aErr}:"
            if (Test-Path -LiteralPath $aErr) { Get-Content -LiteralPath $aErr -Tail 12 }
        } else {
            Write-Warning "BoardOps API process started (PID=$($pApi.Id)) but :$Port is not ready yet; check $aErr"
        }
    }
}

Save-PidState -State $state
Write-Host "Logs: $LogDir"
