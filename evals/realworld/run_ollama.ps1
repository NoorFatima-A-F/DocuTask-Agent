<#
.SYNOPSIS
Runs DocuTask's real-world eval on a local Ollama model. Defaults suit a CPU-only laptop with 8 GB RAM.

.DESCRIPTION
Installs Ollama if missing (winget), starts it, downloads the model once, prepares Python,
then sends the documents in batches of 50 until all are done or you press Ctrl+C.
Progress is saved after every document, so you can stop and re-run at any time.
The laptop is kept awake while the script runs (plug it in).

.EXAMPLE
powershell -ExecutionPolicy Bypass -File "A:\GitHub\DocuTask Agent\evals\realworld\run_ollama.ps1"

.EXAMPLE
powershell -ExecutionPolicy Bypass -File evals\realworld\run_ollama.ps1 -Model qwen3.5:2b -Batches 2
#>
param(
    [string]$Model = "qwen3.5:4b",   # 3.4 GB; use qwen3.5:2b if memory runs out
    [int]$NumCtx = 8192,             # longer documents are skipped, not truncated
    [int]$Batches = 25,              # 50 documents each; 979 documents in total
    [int]$TimeoutSeconds = 1800,     # per document; CPUs are slow on long documents
    [switch]$Think                   # let the model think first (much slower on a CPU)
)

$ErrorActionPreference = "Stop"
$Repo = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
Set-Location $Repo
$Api = "http://localhost:11434"
$SafeName = $Model -replace '[^A-Za-z0-9.]+', '-'
New-Item -ItemType Directory -Force -Path (Join-Path $Repo "evals\realworld\runs") | Out-Null
$Log = Join-Path $Repo "evals\realworld\runs\ollama-$SafeName.log"

function Say([string]$Message) { Write-Host "==> $Message" -ForegroundColor Cyan }
function Test-Ollama {
    try { Invoke-RestMethod -Uri "$Api/api/tags" -TimeoutSec 3 | Out-Null; return $true } catch { return $false }
}

# 1. Ollama installed?
$OllamaDir = Join-Path $env:LOCALAPPDATA "Programs\Ollama"
if (-not (Get-Command ollama -ErrorAction SilentlyContinue)) {
    if (-not (Test-Path (Join-Path $OllamaDir "ollama.exe"))) {
        Say "Installing Ollama with winget (approve any prompt that appears)..."
        winget install --id Ollama.Ollama -e --accept-source-agreements --accept-package-agreements
    }
    $env:Path = "$env:Path;$OllamaDir"
}
if (-not (Get-Command ollama -ErrorAction SilentlyContinue)) {
    throw "Ollama is not installed. Install it from https://ollama.com/download, then run this script again."
}

# 2. Ollama running?
if (-not (Test-Ollama)) {
    Say "Starting Ollama..."
    Start-Process -FilePath "ollama" -ArgumentList "serve" -WindowStyle Hidden
    for ($i = 0; $i -lt 30 -and -not (Test-Ollama); $i++) { Start-Sleep -Seconds 1 }
    if (-not (Test-Ollama)) { throw "Ollama did not start. Open the Ollama app from the Start menu, then run this script again." }
}

# 3. Model downloaded?
$Installed = @((Invoke-RestMethod -Uri "$Api/api/tags").models | ForEach-Object { $_.name })
if ($Installed -notcontains $Model) {
    Say "Downloading $Model (once; a few GB)..."
    ollama pull $Model
    if ($LASTEXITCODE -ne 0) { throw "ollama pull $Model failed. Check the model name on https://ollama.com/library" }
}

# 4. Python 3.12+ with DocuTask's dependencies
function Get-Python312 {
    $candidates = @()
    if (Get-Command py -ErrorAction SilentlyContinue) {
        $p = & py -3.12 -c "import sys; print(sys.executable)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $p) { $candidates += $p.Trim() }
    }
    if (Get-Command python -ErrorAction SilentlyContinue) {
        $p = & python -c "import sys; print(sys.executable if sys.version_info >= (3, 12) else '')" 2>$null
        if ($LASTEXITCODE -eq 0 -and $p) { $candidates += $p.Trim() }
    }
    return $candidates | Where-Object { $_ } | Select-Object -First 1
}
$Check = "import httpx, pydantic_settings, dateutil, rapidfuzz, bcrypt, jwt, sqlalchemy"
$Py = Join-Path $Repo ".venv\Scripts\python.exe"
if (-not (Test-Path $Py)) {
    $Base = Get-Python312
    if (-not $Base) { throw "Python 3.12 or newer is needed. Install it with: winget install Python.Python.3.12 , then run this script again." }
    & $Base -c $Check 2>$null
    if ($LASTEXITCODE -eq 0) {
        $Py = $Base
    } else {
        Say "Creating .venv in the repo and installing requirements (once)..."
        & $Base -m venv (Join-Path $Repo ".venv")
        if ($LASTEXITCODE -ne 0) { throw "Could not create .venv" }
    }
}
& $Py -c $Check 2>$null
if ($LASTEXITCODE -ne 0) {
    & $Py -m pip install --upgrade pip
    & $Py -m pip install -r (Join-Path $Repo "requirements.txt")
    if ($LASTEXITCODE -ne 0) { throw "pip install -r requirements.txt failed" }
}

# 5. Settings for this run, and keep the laptop awake while it runs
$env:OLLAMA_NUM_CTX = "$NumCtx"
$env:OLLAMA_TIMEOUT_SECONDS = "$TimeoutSeconds"
$env:OLLAMA_THINK = $(if ($Think) { "true" } else { "false" })
$env:PYTHONUTF8 = "1"
Add-Type -Namespace DocuTask -Name Power -MemberDefinition '[DllImport("kernel32.dll")] public static extern uint SetThreadExecutionState(uint esFlags);'
[DocuTask.Power]::SetThreadExecutionState([uint32]"0x80000001") | Out-Null

Say "Model $Model, context $NumCtx tokens, thinking $($env:OLLAMA_THINK). Log: $Log"
Say "Close browsers and other heavy apps: the model needs about 4-5 GB of the laptop's 8 GB."

# 6. Batches of 50 documents until done
$ErrorActionPreference = "Continue"   # Python writes warnings to stderr; they are not failures
for ($b = 1; $b -le $Batches; $b++) {
    Say "Batch $b of $Batches"
    & $Py evals/realworld/run.py live --plan ollama --model $Model 2>&1 |
        ForEach-Object { "$_" } | Tee-Object -FilePath $Log -Append | Tee-Object -Variable Lines
    $Text = $Lines -join "`n"
    if ($Text -match "stopped: (.+)") { Say "Stopped: $($Matches[1])"; break }
    if ($Text -match "(\d+) documents left" -and [int]$Matches[1] -eq 0) { Say "All documents answered."; break }
}

[DocuTask.Power]::SetThreadExecutionState([uint32]"0x80000000") | Out-Null
Say "Writing the report..."
& $Py evals/realworld/run.py report 2>&1 | ForEach-Object { "$_" } | Tee-Object -FilePath $Log -Append
& $Py evals/realworld/run.py status
