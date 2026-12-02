# Bootstrap-Script fuer die Lokingual-Windows-11-Test-VM (PowerShell 5.1+)
# Muss in der VM als Administrator ausgefuehrt werden:
#   irm http://10.0.2.2:8765/bootstrap.ps1 | iex

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

if (-not (Get-Variable -Name BaseUrl -ValueOnly -ErrorAction SilentlyContinue)) {
    $BaseUrl = 'http://10.0.2.2:8765'
}
$BaseUrl = ([string]$BaseUrl).TrimEnd('/')

[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

$currentIdentity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($currentIdentity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Dieses Script muss in einer PowerShell als Administrator ausgefuehrt werden (Rechtsklick -> Als Administrator ausfuehren).'
}

function Find-UvExe {
    $cmd = Get-Command uv.exe -ErrorAction SilentlyContinue
    if ($null -ne $cmd -and $cmd.Source) {
        return $cmd.Source
    }
    $candidates = @(
        (Join-Path $env:USERPROFILE '.local\bin\uv.exe'),
        (Join-Path $env:USERPROFILE '.cargo\bin\uv.exe')
    )
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate) {
            return $candidate
        }
    }
    return $null
}

Write-Host '==> [1/5] Installiere und starte OpenSSH-Server ...'
$sshCapName = 'OpenSSH.Server~~~~0.0.1.0'
$sshCap = Get-WindowsCapability -Online -Name $sshCapName
if ($sshCap.State -ne 'Installed') {
    Write-Host '    Installiere OpenSSH.Server (kann einige Minuten dauern) ...'
    Add-WindowsCapability -Online -Name $sshCapName | Out-Null
    $sshCapAfter = Get-WindowsCapability -Online -Name $sshCapName
    if ($sshCapAfter.State -ne 'Installed') {
        throw "OpenSSH.Server konnte nicht installiert werden (Status: $($sshCapAfter.State))."
    }
} else {
    Write-Host '    OpenSSH.Server ist bereits installiert.'
}

Set-Service -Name sshd -StartupType Automatic
$sshdSvc = Get-Service -Name sshd
if ($sshdSvc.Status -ne 'Running') {
    Start-Service -Name sshd
}
Write-Host '    Dienst sshd laeuft (Starttyp: Automatisch, Standard-Shell bleibt cmd.exe).'

Write-Host '==> [2/5] Pruefe Windows-Firewall fuer TCP Port 22 ...'
$fwRuleName = 'OpenSSH-Server-In-TCP'
$fwRule = Get-NetFirewallRule -Name $fwRuleName -ErrorAction SilentlyContinue
if ($null -eq $fwRule) {
    New-NetFirewallRule -Name $fwRuleName `
        -DisplayName 'OpenSSH Server (sshd)' `
        -Enabled True `
        -Direction Inbound `
        -Protocol TCP `
        -Action Allow `
        -LocalPort 22 | Out-Null
    Write-Host '    Firewall-Regel fuer TCP Port 22 wurde angelegt.'
} else {
    # On Windows 11 the rule shipped with OpenSSH only covers the 'Private' profile, while the
    # qemu user network is classified as 'Public': open it for every profile.
    Set-NetFirewallRule -Name $fwRuleName -Enabled True -Profile Any -Action Allow | Out-Null
    Write-Host '    Firewall-Regel fuer TCP Port 22 ist aktiv (alle Profile).'
}

Write-Host '==> [3/5] Hinterlege oeffentlichen SSH-Schluessel fuer Administratoren ...'
$keyUrl = "$BaseUrl/authorized_key.pub"
$pubKeyRaw = Invoke-RestMethod -Uri $keyUrl -UseBasicParsing
if ($null -eq $pubKeyRaw) {
    throw "Leere Antwort beim Laden von $keyUrl"
}
$pubKey = ([string]$pubKeyRaw).Trim()
if (-not $pubKey.StartsWith('ssh-')) {
    throw "Ungueltiger oeffentlicher SSH-Schluessel von ${keyUrl}: $pubKey"
}

$sshDir = 'C:\ProgramData\ssh'
if (-not (Test-Path -LiteralPath $sshDir)) {
    New-Item -ItemType Directory -Path $sshDir -Force | Out-Null
}

$authKeysPath = Join-Path $sshDir 'administrators_authorized_keys'
$lines = @()
if (Test-Path -LiteralPath $authKeysPath) {
    $existing = [System.IO.File]::ReadAllLines($authKeysPath)
    foreach ($line in $existing) {
        $trimmed = $line.Trim()
        if ($trimmed.Length -gt 0) {
            $lines += $trimmed
        }
    }
}

$alreadyPresent = $false
foreach ($line in $lines) {
    if ($line -eq $pubKey) {
        $alreadyPresent = $true
        break
    }
}
if (-not $alreadyPresent) {
    $lines += $pubKey
}

$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllLines($authKeysPath, [string[]]$lines, $utf8NoBom)

& icacls.exe $authKeysPath /inheritance:r /grant '*S-1-5-32-544:F' /grant '*S-1-5-18:F' | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "icacls fuer $authKeysPath fehlgeschlagen (Exit-Code $LASTEXITCODE)."
}

Write-Host '==> [4/5] Richte uv und Python 3.12 ein ...'
$uvExe = Find-UvExe
if ($null -eq $uvExe) {
    Write-Host '    Installiere uv von https://astral.sh/uv/install.ps1 ...'
    # The uv installer refuses to run under the default 'Restricted' policy and ends with 'exit',
    # which would close this shell: allow local scripts for this user and run it in a child process.
    Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope CurrentUser -Force
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -Command 'irm https://astral.sh/uv/install.ps1 | iex'
    if ($LASTEXITCODE -ne 0) {
        throw "uv-Installation fehlgeschlagen (Exit-Code $LASTEXITCODE)."
    }
    $localBin = Join-Path $env:USERPROFILE '.local\bin'
    if ((Test-Path -LiteralPath $localBin) -and ($env:Path -notlike "*$localBin*")) {
        $env:Path = "$localBin;$env:Path"
    }
    $uvExe = Find-UvExe
    if ($null -eq $uvExe) {
        throw 'uv wurde installiert, aber uv.exe wurde nicht gefunden.'
    }
} else {
    Write-Host "    uv ist bereits vorhanden: $uvExe"
}

Write-Host '    Stelle Python 3.12 ueber uv bereit ...'
& $uvExe python install 3.12
if ($LASTEXITCODE -ne 0) {
    throw "uv python install 3.12 fehlgeschlagen (Exit-Code $LASTEXITCODE)."
}

Write-Host '==> [5/5] Deaktiviere Standby und Bildschirmsperre/Monitor-Timeout (AC) ...'
& powercfg.exe /change standby-timeout-ac 0
if ($LASTEXITCODE -ne 0) {
    throw "powercfg standby-timeout-ac fehlgeschlagen (Exit-Code $LASTEXITCODE)."
}
& powercfg.exe /change monitor-timeout-ac 0
if ($LASTEXITCODE -ne 0) {
    throw "powercfg monitor-timeout-ac fehlgeschlagen (Exit-Code $LASTEXITCODE)."
}

Write-Host ''
Write-Host '======================================================================'
Write-Host 'Bootstrap erfolgreich abgeschlossen!'
Write-Host 'OpenSSH-Server, SSH-Schluessel, uv, Python 3.12 und Energieoptionen'
Write-Host 'sind eingerichtet. Auf dem Linux-Host kann jetzt gebaut werden:'
Write-Host '  packaging/windows/vm/winvm.sh build'
Write-Host '======================================================================'
