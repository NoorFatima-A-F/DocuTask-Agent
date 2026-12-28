<#
.SYNOPSIS
Runs DocuTask's real-world eval on Gemini 3.5 Flash-Lite using the free tier (500 requests a day).

.DESCRIPTION
First run: asks for your Gemini API key (hidden input) and saves it in the repo's .env, fixes the
retired GEMINI_MODEL there, prepares Python, checks the key and model with Google (this uses no
quota), then sends today's batch of up to 330 documents (about 1-1.5 hours).
All 979 documents take 3 days because the free tier allows 500 requests a day.
Google's daily quota resets at midnight Pacific time: 13:00 in Pakistan in winter.

Run it once a day, or add -Schedule once to run it every day at 13:30 automatically; the daily
task removes itself when every document is done. Progress is saved after every document.

.EXAMPLE
powershell -ExecutionPolicy Bypass -File "A:\GitHub\DocuTask Agent\evals\realworld\run_gemini.ps1"

.EXAMPLE
powershell -ExecutionPolicy Bypass -File "A:\GitHub\DocuTask Agent\evals\realworld\run_gemini.ps1" -Schedule
#>
param(
    [switch]$Schedule,         # also run every day at -At until done
    [string]$At = "13:30",     # local time; after the 13:00 quota reset (Pakistan, winter)
    [switch]$Unattended        # used by the scheduled task: never prompt
)

$ErrorActionPreference = "Stop"
$Model = "gemini-3.5-flash-lite"
$TaskName = "DocuTask Gemini eval"
$Repo = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
Set-Location $Repo
$EnvFile = Join-Path $Repo ".env"
New-Item -ItemType Directory -Force -Path (Join-Path $Repo "evals\realworld\runs") | Out-Null
$Log = Join-Path $Repo "evals\realworld\runs\gemini-flash-lite.log"

function Say([string]$Message) {
    Write-Host "==> $Message" -ForegroundColor Cyan
    Add-Content -Path $Log -Value "$(Get-Date -Format s) $Message"
}

# ---- .env helpers (UTF-8 without BOM, other lines untouched) ----
function Get-EnvValue([string]$Name) {
    if (-not (Test-Path $EnvFile)) { return $null }
    $m = Select-String -Path $EnvFile -Pattern "^\s*$Name\s*=\s*(.*)$" | Select-Object -Last 1
    if (-not $m) { return $null }
    return $m.Matches[0].Groups[1].Value.Trim().Trim('"').Trim("'")
}
function Set-EnvValue([string]$Name, [string]$Value) {
    $text = ""
    if (Test-Path $EnvFile) { $text = [System.IO.File]::ReadAllText($EnvFile) }
    $line = "$Name=`"$Value`""
    $pattern = "(?m)^\s*$Name\s*=.*$"
    if ([regex]::IsMatch($text, $pattern)) {
        $text = [regex]::Replace($text, $pattern, $line.Replace('$', '$$'))
    } else {
        if ($text.Length -gt 0 -and -not $text.EndsWith("`n")) { $text += "`r`n" }
        $text += "$line`r`n"
    }
    [System.IO.File]::WriteAllText($EnvFile, $text, (New-Object System.Text.UTF8Encoding($false)))
}

# 1. API key
if ($env:GEMINI_API_KEY) {
    Say "Note: a GEMINI_API_KEY Windows environment variable is set; it overrides .env."
}
$Key = if ($env:GEMINI_API_KEY) { $env:GEMINI_API_KEY } else { Get-EnvValue "GEMINI_API_KEY" }
$LooksReal = $Key -and $Key.Length -ge 30 -and $Key -notmatch "^(dev|your|changeme|xxx)|placeholder"
if (-not $LooksReal) {
    if ($Unattended) { throw "No real GEMINI_API_KEY in .env. Run this script once by hand to enter it." }
    Write-Host ""
    Write-Host "Create a free key at https://aistudio.google.com/apikey (Create API key), then paste it here."
    Write-Host "Input is hidden. The key is saved only in this repo's .env, which git ignores."
    $secure = Read-Host -Prompt "Gemini API key" -AsSecureString
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try { $Key = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr).Trim() }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
    if (-not $Key) { throw "No key entered." }
    Set-EnvValue "GEMINI_API_KEY" $Key
    Say "Saved GEMINI_API_KEY in .env"
}

# 2. The app's model setting: gemini-1.5-* models are retired
$AppModel = Get-EnvValue "GEMINI_MODEL"
if (-not $AppModel -or $AppModel -match "^gemini-1\.") {
    Set-EnvValue "GEMINI_MODEL" $Model
    Say "Set GEMINI_MODEL=$Model in .env (was '$AppModel', a retired model)"
}

# 3. Check the key and the model with Google (a metadata call; uses no request quota)
try {
    $info = Invoke-RestMethod -Uri "https://generativelanguage.googleapis.com/v1beta/models/$Model" `
        -Headers @{ "x-goog-api-key" = $Key } -TimeoutSec 20
    Say "Key works; $($info.displayName) is available"
} catch {
    $code = 0
    if ($_.Exception.Response) { $code = [int]$_.Exception.Response.StatusCode }
    if ($code -in 400, 401, 403) { throw "Google rejected the key (HTTP $code). Create a new one at https://aistudio.google.com/apikey and run this script again; it will ask for it if you delete the GEMINI_API_KEY line in .env." }
    if ($code -eq 404) { throw "Google no longer offers $Model (HTTP 404). Tell Claude so the plan can be updated." }
    throw "Could not reach Google to check the key: $($_.Exception.Message)"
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

# 5. Optional daily task
if ($Schedule) {
    $action = New-ScheduledTaskAction -Execute "powershell.exe" `
        -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Unattended" -WorkingDirectory $Repo
    $trigger = New-ScheduledTaskTrigger -Daily -At $At
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit (New-TimeSpan -Hours 4)
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
        -Description "DocuTask real-world eval on $Model (free tier). Removes itself when done." -Force | Out-Null
    Say "Daily task '$TaskName' registered for $At (runs when you are signed in; catches up after sleep)"
}

# 6. Today's batch; keep the laptop awake meanwhile
Add-Type -Namespace DocuTaskGemini -Name Power -MemberDefinition '[DllImport("kernel32.dll")] public static extern uint SetThreadExecutionState(uint esFlags);'
[DocuTaskGemini.Power]::SetThreadExecutionState([uint32]"0x80000001") | Out-Null
Say "Sending today's batch to $Model (about 7 s apart, to stay inside the free per-minute limit)"
$env:PYTHONUTF8 = "1"
$ErrorActionPreference = "Continue"   # Python writes warnings to stderr; they are not failures
& $Py evals/realworld/run.py live --plan flash-lite 2>&1 |
    ForEach-Object { "$_" } | Tee-Object -FilePath $Log -Append | Tee-Object -Variable Lines
[DocuTaskGemini.Power]::SetThreadExecutionState([uint32]"0x80000000") | Out-Null
$Text = $Lines -join "`n"

$Left = -1
if ($Text -match "(\d+) documents left") { $Left = [int]$Matches[1] }
if ($Text -match "stopped: (.+)") { Say "Stopped: $($Matches[1])" }
& $Py evals/realworld/run.py status 2>&1 | ForEach-Object { "$_" } | Tee-Object -FilePath $Log -Append

if ($Left -eq 0) {
    Say "All documents answered. Writing the report..."
    & $Py evals/realworld/run.py report 2>&1 | ForEach-Object { "$_" } | Tee-Object -FilePath $Log -Append
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Say "Removed the daily task; nothing left to send"
    }
} elseif ($Left -gt 0) {
    Say "$Left documents left. Run this again after 13:00 tomorrow$(if ($Schedule -or (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue)) { ' (the daily task will do it)' })."
}
