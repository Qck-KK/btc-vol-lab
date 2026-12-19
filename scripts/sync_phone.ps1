# Pull recorder Parquet files from a phone (Termux) to F:\btc-vol-lab\data\raw_<Name>,
# then delete files on the phone that are older than $KeepDays AND verified identical (size) locally.
# Phone side: ~/btc-recorder/sync_helper.sh (list | tar | delete | stats).
# Default = phone 1. Phone 2: -Name phone2 (reached over Tailscale).
# Host/user come from scripts\phones.local.json (not committed; template: phones.example.json),
# unless -PhoneHost / -PhoneUser are given explicitly.
param(
    [int]$KeepDays = 3,
    [string]$Name = 'phone',
    [string]$PhoneHost = '',
    [string]$PhoneUser = ''
)
$ErrorActionPreference = 'Stop'

if (-not $PhoneHost -or -not $PhoneUser) {
    $cfg = Get-Content (Join-Path $PSScriptRoot 'phones.local.json') -Raw | ConvertFrom-Json
    if (-not $PhoneHost) { $PhoneHost = $cfg.$Name.host }
    if (-not $PhoneUser) { $PhoneUser = $cfg.$Name.user }
    if (-not $PhoneHost -or -not $PhoneUser) { throw "no host/user for '$Name' in phones.local.json" }
}

$Port      = 8022
$Key       = "$env:USERPROFILE\.ssh\id_ed25519_phone"
$Helper    = 'sh btc-recorder/sync_helper.sh'
$Dest      = "F:\btc-vol-lab\data\raw_$Name"
$LogFile   = "F:\btc-vol-lab\data\sync_$Name.log"
$Daily     = "F:\btc-vol-lab\data\$($Name)_daily"
$Python    = 'F:\btc-vol-lab\.venv\Scripts\python.exe'
$CompactPy = 'F:\btc-vol-lab\scripts\compact_phone.py'
$Work      = Join-Path $env:TEMP "btc_sync_$Name"

# Absolute paths: Git's GNU tar/ssh on PATH would break Windows-style paths.
$Ssh = "$env:SystemRoot\System32\OpenSSH\ssh.exe"
$Tar = "$env:SystemRoot\System32\tar.exe"
$sshBase = "`"$Ssh`" -i `"$Key`" -p $Port -o BatchMode=yes -o ConnectTimeout=30 -o ServerAliveInterval=15 -o ServerAliveCountMax=4 $PhoneUser@$PhoneHost"
$utf8 = New-Object System.Text.UTF8Encoding($false)

function Write-Log($msg) {
    $line = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $msg"
    Add-Content -Path $LogFile -Value $line -Encoding UTF8
    Write-Output $line
}

# Runs through cmd.exe so binary pipes/redirects are not mangled by PowerShell 5.1.
function Invoke-Cmd($cmdline) {
    $out = cmd /c "$cmdline 2>&1"
    if ($LASTEXITCODE -ne 0) { throw "exit $LASTEXITCODE`: $cmdline`n$($out -join "`n")" }
    return $out
}

function Write-ListFile($path, $items) {
    [IO.File]::WriteAllText($path, (($items -join "`n") + "`n"), $utf8)
}

try {
    New-Item -ItemType Directory -Force $Dest, $Work, (Split-Path $LogFile) | Out-Null

    # Phone Wi-Fi may be in power save; retry the first connection a few times.
    $ok = $false
    for ($i = 1; $i -le 5 -and -not $ok; $i++) {
        try { Invoke-Cmd "$sshBase true" | Out-Null; $ok = $true }
        catch { Write-Log "connect attempt $i failed; retrying in 30s"; Start-Sleep -Seconds 30 }
    }
    if (-not $ok) { throw "phone unreachable at $PhoneHost`:$Port" }

    # 1. Remote listing: relpath <TAB> size <TAB> mtime_epoch
    $remote = @{}
    foreach ($l in (Invoke-Cmd "$sshBase $Helper list")) {
        $p = "$l".Split("`t")
        if ($p.Count -ne 3) { continue }
        $remote[$p[0]] = [pscustomobject]@{ Size = [int64]$p[1]; MTime = [double]::Parse($p[2], [Globalization.CultureInfo]::InvariantCulture) }
    }

    function Test-Synced($rel) {
        $f = Join-Path $Dest ($rel -replace '/', '\')
        (Test-Path -LiteralPath $f) -and ((Get-Item -LiteralPath $f).Length -eq $remote[$rel].Size)
    }

    # 2. Copy missing / size-mismatched files in one tar stream.
    $missing = @($remote.Keys | Where-Object { -not (Test-Synced $_) } | Sort-Object)
    if ($missing.Count -gt 0) {
        $listPath = Join-Path $Work 'fetch.txt'
        Write-ListFile $listPath $missing
        Invoke-Cmd "$sshBase $Helper tar < `"$listPath`" | `"$Tar`" -xf - -C`"$Dest`"" | Out-Null
    }
    $stillMissing = @($missing | Where-Object { -not (Test-Synced $_) })
    if ($stillMissing.Count -gt 0) { throw "$($stillMissing.Count) files failed verification, e.g. $($stillMissing[0]); nothing deleted" }

    # 3. Delete on phone: older than KeepDays and verified locally.
    $cutoff = [DateTimeOffset]::UtcNow.AddDays(-$KeepDays).ToUnixTimeSeconds()
    $old = @($remote.Keys | Where-Object { $remote[$_].MTime -lt $cutoff -and (Test-Synced $_) } | Sort-Object)
    $deleted = 0
    if ($old.Count -gt 0) {
        $delPath = Join-Path $Work 'delete.txt'
        Write-ListFile $delPath $old
        $deleted = @(Invoke-Cmd "$sshBase $Helper delete < `"$delPath`"" | Where-Object { "$_" -like '*.parquet' }).Count
    }

    # 4. Merge complete UTC days into one file per day under $Daily. Raw days are removed on the
    #    PC only once they are verified in the daily file and no longer exist on the phone.
    $oldSet = New-Object 'System.Collections.Generic.HashSet[string]'
    foreach ($o in $old) { [void]$oldSet.Add($o) }
    $daysOnPhone = @($remote.Keys | Where-Object { -not $oldSet.Contains($_) } |
        ForEach-Object { ($_ -split '/')[0..1] -join '/' } | Sort-Object -Unique)
    $daysPath = Join-Path $Work 'on_phone_days.txt'
    Write-ListFile $daysPath $daysOnPhone
    $ErrorActionPreference = 'Continue'
    $compactOut = & $Python $CompactPy --raw $Dest --out $Daily --on-phone $daysPath 2>&1
    $compactExit = $LASTEXITCODE
    $ErrorActionPreference = 'Stop'
    foreach ($l in $compactOut) { Write-Log "  $l" }
    if ($compactExit -ne 0) { throw "sync OK (copied=$($missing.Count) deleted_on_phone=$deleted) but compaction failed, see lines above" }

    $stats = (Invoke-Cmd "$sshBase $Helper stats") -join ' '
    $localGB = '{0:N2}' -f ((Get-ChildItem $Dest -Recurse -File -Filter *.parquet | Measure-Object Length -Sum).Sum / 1GB)
    Write-Log "OK remote=$($remote.Count) copied=$($missing.Count) deleted_on_phone=$deleted | phone: $stats | local: $localGB GB"
    exit 0
}
catch {
    Write-Log "FAIL $($_.Exception.Message)"
    exit 1
}
