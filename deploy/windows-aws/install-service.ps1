#Requires -Version 5.1
#Requires -RunAsAdministrator
<#
.SYNOPSIS
    Installs (or re-installs) plaid-mcp as a Windows Service using NSSM.

.DESCRIPTION
    Run from an elevated PowerShell prompt on the Windows instance. The script:

      1. Checks the inputs (path secret length/characters, Plaid environment).
      2. With -Build: stops the service and runs `uv sync` to build the Python
         environment in .venv, with Python itself kept inside this repo folder
         (.uv-python) so the service never depends on a user profile.
      3. Creates the data folder and locks it to SYSTEM + Administrators
         (it will hold your Plaid access tokens).
      4. Removes any existing service of the same name and installs a fresh one
         that runs:  python -m plaid_mcp serve --host 0.0.0.0 --port <Port> --auth path
      5. Optionally opens the Windows Firewall port to your VPC CIDR.
      6. Starts the service and verifies:
           - GET  /health                    -> 200
           - POST /mcp/<wrong secret>        -> 404 (auth rejects it)
           - POST /mcp/<your secret>         -> 200 (MCP handshake works)

    The path secret and Plaid secret are stored in the service's registry key
    (HKLM\SYSTEM\CurrentControlSet\Services\<ServiceName>\Parameters), readable
    by local administrators. The script never prints them.

.PARAMETER AuthToken
    The URL path secret (>= 32 characters; letters, digits, '-' and '_' only).
    Your connector URL becomes https://<hostname>/mcp/<AuthToken>.

.PARAMETER PlaidClientId
    From dashboard.plaid.com -> Developers -> Keys.

.PARAMETER PlaidSecret
    The secret for the environment named in -PlaidEnv (Sandbox and Production
    secrets are different).

.PARAMETER PlaidEnv
    sandbox (default, fake banks) or production (your real accounts).

.PARAMETER Port
    Local port the service listens on. Must match the ALB target group. Default 3001.

.PARAMETER DataDir
    Folder for plaid.db (access tokens + cached transactions). Default C:\plaid-mcp-data.
    Use a different folder for sandbox and production so test data never mixes
    with real data.

.PARAMETER VpcCidr
    If given (e.g. 10.0.0.0/16), creates/replaces a Windows Firewall rule
    allowing inbound TCP <Port> from that range only.

.PARAMETER ServiceUser / ServicePassword
    Optional. Run the service as a constrained account instead of LocalSystem.

.PARAMETER Build
    Run `uv sync` first. Required on the first install and after every code update.

.EXAMPLE
    .\install-service.ps1 -Build `
        -AuthToken     "<64-char secret>" `
        -PlaidClientId "<client id>" `
        -PlaidSecret   "<sandbox secret>" `
        -PlaidEnv      sandbox `
        -DataDir       "C:\plaid-mcp-data\sandbox" `
        -VpcCidr       "10.0.0.0/16"
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$AuthToken,
    [Parameter(Mandatory = $true)][string]$PlaidClientId,
    [Parameter(Mandatory = $true)][string]$PlaidSecret,
    [ValidateSet('sandbox', 'production')][string]$PlaidEnv = 'sandbox',
    [ValidateRange(1, 65535)][int]$Port = 3001,
    [string]$ServiceName = 'PlaidMcpServer',
    [string]$DataDir = 'C:\plaid-mcp-data',
    [string]$CountryCodes = 'US',
    [string]$Products = 'transactions',
    [string]$OptionalProducts = 'liabilities',
    [ValidateRange(1, 730)][int]$DaysRequested = 730,
    [string]$PythonVersion = '3.12',
    [string]$VpcCidr,
    [string]$ServiceUser,
    [string]$ServicePassword,
    [switch]$Build
)

$ErrorActionPreference = 'Stop'

function Write-Step([string]$Text) { Write-Host ""; Write-Host "==> $Text" -ForegroundColor Cyan }
function Write-Ok([string]$Text)   { Write-Host "  OK  $Text" -ForegroundColor Green }
function Fail([string]$Text)       { Write-Host ""; Write-Host "ERROR: $Text" -ForegroundColor Red; exit 1 }

# Run a native program without letting its stderr chatter become a terminating
# PowerShell error (a Windows PowerShell 5.1 quirk with ErrorActionPreference
# Stop). Returns the exit code; output is discarded unless -Show is given.
function Invoke-Native {
    param([string]$Exe, [string[]]$ArgList, [switch]$Show)
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        if ($Show) { & $Exe @ArgList 2>&1 | ForEach-Object { Write-Host "    $_" } }
        else       { & $Exe @ArgList 2>&1 | Out-Null }
        return $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $old
    }
}
function Invoke-Nssm { param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Rest) Invoke-Native $script:NssmExe $Rest }

# ---------------------------------------------------------------------------
# 1. Locate the repo and check inputs
# ---------------------------------------------------------------------------
Write-Step "Checking inputs"

$Root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
if (-not (Test-Path (Join-Path $Root 'pyproject.toml'))) {
    Fail "Couldn't find pyproject.toml in $Root. Run this script from deploy\windows-aws\ inside the plaid-mcp folder."
}
if (-not (Test-Path (Join-Path $Root 'src\plaid_mcp\auth.py'))) {
    Fail "src\plaid_mcp\auth.py is missing: this checkout doesn't have the hardening patch. Run 'git checkout hardening' in $Root."
}
Write-Ok "Repo: $Root"

if ($AuthToken.Length -lt 32) { Fail "-AuthToken must be at least 32 characters (it is $($AuthToken.Length))." }
if ($AuthToken -notmatch '^[A-Za-z0-9_-]+$') { Fail "-AuthToken may only contain letters, digits, '-' and '_' (it goes in a URL)." }
Write-Ok "Path secret: $($AuthToken.Length) characters"

if ($ServiceUser -and -not $ServicePassword) { Fail "-ServicePassword is required with -ServiceUser." }

# -CommandType Application: only real programs, never a function or alias.
$script:NssmExe = (Get-Command nssm.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1).Source
if (-not $script:NssmExe) { Fail "NSSM not found. Install it with: winget install NSSM.NSSM  (then open a NEW elevated PowerShell)." }
Write-Ok "NSSM: $script:NssmExe"

$Python = Join-Path $Root '.venv\Scripts\python.exe'
$Logs   = Join-Path $Root 'logs'
$DbPath = Join-Path $DataDir 'plaid.db'

$existing = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue

# ---------------------------------------------------------------------------
# 2. Build (optional)
# ---------------------------------------------------------------------------
if ($Build) {
    Write-Step "Building the Python environment"

    if ($existing -and $existing.Status -ne 'Stopped') {
        $null = Invoke-Nssm stop $ServiceName
        Start-Sleep -Seconds 2
        Write-Ok "Stopped $ServiceName so its files can be replaced"
    }

    $Uv = (Get-Command uv.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1).Source
    if (-not $Uv) { Fail "uv not found. Install it with: winget install astral-sh.uv  (then open a NEW elevated PowerShell)." }
    Write-Ok "uv: $Uv"

    # Keep the interpreter inside the repo so LocalSystem never relies on a
    # user profile's AppData.
    $env:UV_PYTHON_INSTALL_DIR = Join-Path $Root '.uv-python'
    Push-Location $Root
    try {
        $code = Invoke-Native $Uv @('sync', '--frozen', '--python', $PythonVersion, '--python-preference', 'only-managed') -Show
        if ($code -ne 0) { Fail "uv sync failed (exit $code). See the output above." }
    } finally {
        Pop-Location
    }
    Write-Ok "Python environment built in .venv"
}

if (-not (Test-Path $Python)) { Fail "$Python not found. Run again with -Build." }
if ((Invoke-Native $Python @('-c', 'import plaid_mcp.auth')) -ne 0) { Fail "The environment can't import plaid_mcp.auth. Run again with -Build." }
Write-Ok "Python environment works"

# ---------------------------------------------------------------------------
# 3. Data and log folders
# ---------------------------------------------------------------------------
Write-Step "Preparing folders"

New-Item -ItemType Directory -Force -Path $DataDir | Out-Null
New-Item -ItemType Directory -Force -Path $Logs | Out-Null

# Lock the data folder: SYSTEM (S-1-5-18) and Administrators (S-1-5-32-544)
# only. SIDs avoid problems on non-English Windows.
$grants = @('*S-1-5-18:(OI)(CI)F', '*S-1-5-32-544:(OI)(CI)F')
if ($ServiceUser) { $grants += "${ServiceUser}:(OI)(CI)M" }
$icaclsArgs = @($DataDir, '/inheritance:r', '/grant:r') + $grants
if ((Invoke-Native 'icacls.exe' $icaclsArgs) -ne 0) { Fail "icacls couldn't set permissions on $DataDir." }
Write-Ok "Data folder $DataDir (SYSTEM + Administrators only)"
Write-Ok "Logs folder $Logs"

# ---------------------------------------------------------------------------
# 4. (Re)install the service
# ---------------------------------------------------------------------------
Write-Step "Installing service $ServiceName"

if ($existing) {
    $null = Invoke-Nssm stop $ServiceName
    $null = Invoke-Nssm remove $ServiceName confirm
    Start-Sleep -Seconds 2
    Write-Ok "Removed the previous $ServiceName"
}

if ((Invoke-Nssm install $ServiceName $Python) -ne 0) { Fail "nssm install failed." }

$appParams = "-m plaid_mcp serve --host 0.0.0.0 --port $Port --auth path"
$null = Invoke-Nssm set $ServiceName AppParameters $appParams
$null = Invoke-Nssm set $ServiceName AppDirectory $Root
$null = Invoke-Nssm set $ServiceName DisplayName 'Plaid MCP Server'
$null = Invoke-Nssm set $ServiceName Description 'Read-only Plaid MCP server for Claude (plaid-mcp).'
$null = Invoke-Nssm set $ServiceName Start SERVICE_AUTO_START
$null = Invoke-Nssm set $ServiceName AppStdout (Join-Path $Logs 'plaid-mcp-out.log')
$null = Invoke-Nssm set $ServiceName AppStderr (Join-Path $Logs 'plaid-mcp-err.log')
$null = Invoke-Nssm set $ServiceName AppRotateFiles 1
$null = Invoke-Nssm set $ServiceName AppRotateOnline 1
$null = Invoke-Nssm set $ServiceName AppRotateBytes 10485760
$null = Invoke-Nssm set $ServiceName AppExit Default Restart
$null = Invoke-Nssm set $ServiceName AppRestartDelay 5000

$envVars = @(
    "PROVIDER=plaid",
    "PAYWALL=none",
    "PLAID_CLIENT_ID=$PlaidClientId",
    "PLAID_SECRET=$PlaidSecret",
    "PLAID_ENV=$PlaidEnv",
    "PLAID_PRODUCTS=$Products",
    "PLAID_OPTIONAL_PRODUCTS=$OptionalProducts",
    "PLAID_COUNTRY_CODES=$CountryCodes",
    "PLAID_DAYS_REQUESTED=$DaysRequested",
    "PLAID_MCP_DB=$DbPath",
    "MCP_AUTH_TOKEN=$AuthToken",
    "PYTHONUNBUFFERED=1",
    "PYTHONUTF8=1"
)
if ((Invoke-Native $script:NssmExe (@('set', $ServiceName, 'AppEnvironmentExtra') + $envVars)) -ne 0) {
    Fail "nssm couldn't set the environment variables."
}

if ($ServiceUser) {
    if ((Invoke-Nssm set $ServiceName ObjectName $ServiceUser $ServicePassword) -ne 0) {
        Fail "nssm couldn't set the service account $ServiceUser."
    }
    Write-Ok "Runs as $ServiceUser"
} else {
    Write-Ok "Runs as LocalSystem"
}
Write-Ok "Command: python $appParams"
Write-Ok "Plaid environment: $PlaidEnv, history requested: $DaysRequested days"

# ---------------------------------------------------------------------------
# 5. Windows Firewall (optional)
# ---------------------------------------------------------------------------
if ($VpcCidr) {
    Write-Step "Opening Windows Firewall port $Port to $VpcCidr"
    $ruleName = "Plaid MCP Server port $Port"
    Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    New-NetFirewallRule -DisplayName $ruleName -Direction Inbound -Protocol TCP `
        -LocalPort $Port -Action Allow -Profile Any -RemoteAddress $VpcCidr | Out-Null
    Write-Ok "Firewall rule '$ruleName'"
}

# ---------------------------------------------------------------------------
# 6. Start and verify
# ---------------------------------------------------------------------------
Write-Step "Starting and verifying"

$null = Invoke-Nssm start $ServiceName

$base = "http://localhost:$Port"
$healthy = $false
for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Seconds 1
    try {
        $h = Invoke-RestMethod -Uri "$base/health" -TimeoutSec 3
        if ($h.status -eq 'ok') { $healthy = $true; break }
    } catch { }
}
if (-not $healthy) {
    Write-Host ""
    Write-Host "Last lines of the error log:" -ForegroundColor Yellow
    Get-Content (Join-Path $Logs 'plaid-mcp-err.log') -Tail 30 -ErrorAction SilentlyContinue
    Fail "The service didn't answer on $base/health within 30 seconds."
}
Write-Ok "GET /health -> 200"

function Get-StatusCode([string]$Uri, [string]$Body) {
    try {
        $r = Invoke-WebRequest -Uri $Uri -Method Post -Body $Body -UseBasicParsing -TimeoutSec 10 `
            -ContentType 'application/json' -Headers @{ Accept = 'application/json, text/event-stream' }
        return [int]$r.StatusCode
    } catch {
        if ($_.Exception.Response) { return [int]$_.Exception.Response.StatusCode }
        throw
    }
}

$init = '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"install-check","version":"1"}}}'

$bad = Get-StatusCode "$base/mcp/not-the-secret" $init
if ($bad -ne 404) { Fail "A wrong secret returned $bad instead of 404. Authentication isn't working; don't expose this service." }
Write-Ok "POST /mcp/<wrong secret> -> 404 (rejected, as it should be)"

$good = Get-StatusCode "$base/mcp/$AuthToken" $init
if ($good -ne 200) { Fail "The correct secret returned $good instead of 200. Check $Logs\plaid-mcp-err.log." }
Write-Ok "POST /mcp/<your secret> -> 200 (MCP handshake works)"

$svc = Get-Service -Name $ServiceName
Write-Host ""
Write-Host "Status:   $($svc.Status)"
Write-Host "Listens:  0.0.0.0:$Port"
Write-Host "Data:     $DbPath"
Write-Host "Logs:     $Logs"
Write-Host "Connector URL: https://<your hostname>/mcp/<the AuthToken you passed in>"
Write-Host ""
Write-Host "Done." -ForegroundColor Green
