<#
.SYNOPSIS
  BoardOps-Agent dual-node data & observability auth hardening helper (docker-compose.data-node.yml).
  By default, generates strong random credentials and prints ready-to-use snippets for both
  the data node and compute node .env. Pass -Apply on the data node to validate env vars,
  launch the hardened compose stack, and verify authenticated ES & Qdrant health.

.EXAMPLE
  # 1) Generate strong random credentials & configuration snippets (dry-run)
  .\scripts\deploy_data_node_auth.ps1 -DataNodeIp 192.168.31.202 -ComputeNodeIp 192.168.31.71

  # 2) On the data node after exporting env vars, deploy & verify auth
  .\scripts\deploy_data_node_auth.ps1 -Apply
#>
[CmdletBinding()]
param(
    [switch]$Apply,
    [string]$DataNodeIp = "<DATA_NODE_LAN_IP>",
    [string]$ComputeNodeIp = "<COMPUTE_NODE_LAN_IP>"
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Path $PSScriptRoot -Parent
$ComposeFile = Join-Path $RepoRoot "docker-compose.data-node.yml"

function New-StrongSecret {
    param([int]$Bytes = 24)
    $buf = New-Object byte[] $Bytes
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $rng.GetBytes($buf)
    } finally {
        $rng.Dispose()
    }
    return ([Convert]::ToBase64String($buf) -replace '\+', '-' -replace '/', '_' -replace '=', '')
}

if (-not $Apply) {
    $esPass = New-StrongSecret -Bytes 21
    $qdKey = New-StrongSecret -Bytes 24
    $pgPass = New-StrongSecret -Bytes 21
    $rdPass = New-StrongSecret -Bytes 21
    $gfPass = New-StrongSecret -Bytes 18

    Write-Host "=== 1. Data Node (run docker-compose.data-node.yml) PowerShell Setup ===" -ForegroundColor Cyan
    Write-Host @"
`$env:DATA_NODE_BIND_IP='$DataNodeIp'
`$env:DATA_NODE_IP='$DataNodeIp'
`$env:COMPUTE_NODE_IP='$ComputeNodeIp'
`$env:ES_SECURITY_ENABLED='true'
`$env:ES_PASSWORD='$esPass'
`$env:QDRANT_API_KEY='$qdKey'
`$env:POSTGRES_PASSWORD='$pgPass'
`$env:REDIS_PASSWORD='$rdPass'
`$env:GRAFANA_ADMIN_PASSWORD='$gfPass'
.\scripts\deploy_data_node_auth.ps1 -Apply
"@

    Write-Host ""
    Write-Host "=== 2. Compute/App Node (save into local .env; never commit to Git) ===" -ForegroundColor Cyan
    Write-Host @"
RAG_BACKEND=elasticsearch
ES_URL=http://${DataNodeIp}:9200
ES_USERNAME=elastic
ES_PASSWORD=$esPass
ES_INDEX_NAME=boardops_kb_120k
QDRANT_URL=http://${DataNodeIp}:6333
QDRANT_API_KEY=$qdKey
PG_DSN=postgresql://boardops:${pgPass}@${DataNodeIp}:5432/boardops
PG_REQUIRE_RLS=true
REDIS_URL=redis://:${rdPass}@${DataNodeIp}:6379/0
KAFKA_BOOTSTRAP_SERVERS=${DataNodeIp}:19092
OTEL_EXPORTER_OTLP_ENDPOINT=http://${DataNodeIp}:4317
OTEL_EXPORTER_OTLP_INSECURE=true
OBSERVABILITY_GRAFANA_URL=http://${DataNodeIp}:3000/d/boardops-v3-sre
OBSERVABILITY_JAEGER_URL=http://${DataNodeIp}:16686/
OBSERVABILITY_PROMETHEUS_URL=http://${DataNodeIp}:9090/targets
"@
    exit 0
}

# -Apply mode: strictly require all security env vars and forbid 0.0.0.0 binding
$requiredVars = @(
    "DATA_NODE_BIND_IP",
    "DATA_NODE_IP",
    "COMPUTE_NODE_IP",
    "ES_PASSWORD",
    "QDRANT_API_KEY",
    "POSTGRES_PASSWORD",
    "REDIS_PASSWORD",
    "GRAFANA_ADMIN_PASSWORD"
)
$missing = @()
foreach ($v in $requiredVars) {
    $val = [Environment]::GetEnvironmentVariable($v, "Process")
    if ([string]::IsNullOrWhiteSpace($val)) {
        $missing += $v
    }
}
if ($missing.Count -gt 0) {
    throw ("Missing required security env vars: {0} (run without -Apply first to generate snippets)" -f ($missing -join ", "))
}
if ($env:DATA_NODE_BIND_IP -eq "0.0.0.0" -or $env:DATA_NODE_BIND_IP -eq "::") {
    throw "Security redline: DATA_NODE_BIND_IP must not be 0.0.0.0 or ::; bind to a specific LAN NIC IP."
}
if ($env:ES_PASSWORD.Length -lt 12 -or $env:QDRANT_API_KEY.Length -lt 16) {
    throw "Security redline: ES_PASSWORD must be >=12 chars and QDRANT_API_KEY must be >=16 chars."
}

Write-Host "Deploying hardened data-node stack on $($env:DATA_NODE_BIND_IP)..."
docker compose -f $ComposeFile up -d
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}

Write-Host "Verifying authenticated Elasticsearch & Qdrant endpoints..."
$esAuth = [Convert]::ToBase64String([Text.Encoding]::ASCII.GetBytes("elastic:$($env:ES_PASSWORD)"))
$esUrl = "http://$($env:DATA_NODE_BIND_IP):9200/_cluster/health"
$qdUrl = "http://$($env:DATA_NODE_BIND_IP):6333/collections"

$esOk = $false
for ($i = 0; $i -lt 30; $i++) {
    try {
        $resp = Invoke-RestMethod -Uri $esUrl -Headers @{ Authorization = "Basic $esAuth" } -TimeoutSec 5
        Write-Host ("[OK] ES authenticated health: status={0}, nodes={1}" -f $resp.status, $resp.number_of_nodes)
        $esOk = $true
        break
    } catch {
        Start-Sleep -Seconds 2
    }
}
if (-not $esOk) {
    Write-Warning "Elasticsearch authenticated probe did not succeed within 60s; check 'docker logs boardops-node-es'."
}

try {
    $qdResp = Invoke-RestMethod -Uri $qdUrl -Headers @{ "api-key" = $env:QDRANT_API_KEY } -TimeoutSec 5
    Write-Host ("[OK] Qdrant authenticated probe passed (collections={0})." -f @($qdResp.result.collections).Count)
} catch {
    Write-Warning "Qdrant authenticated probe failed: $($_.Exception.Message)"
}
