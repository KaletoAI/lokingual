[CmdletBinding()]
param(
    [string]$Python = '3.12',
    [switch]$SkipTests,
    [switch]$SkipSmoke,
    [switch]$Clean
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

function Invoke-Native {
    param(
        [Parameter(Mandatory = $true)]
        [string]$FilePath,
        [Parameter(ValueFromRemainingArguments = $true)]
        [string[]]$Arguments = @()
    )
    $argList = @($Arguments)
    if ($argList.Count -gt 0) {
        $display = "$FilePath " + ($argList -join ' ')
    } else {
        $display = $FilePath
    }
    Write-Host ">> $display" -ForegroundColor Cyan

    $prevEap = $ErrorActionPreference
    try {
        # Prevent PowerShell 5.1 from aborting on normal stderr progress output (uv, PyInstaller)
        # when invoked non-interactively over SSH, while strictly checking $LASTEXITCODE afterwards.
        $ErrorActionPreference = 'Continue'
        $global:LASTEXITCODE = -1
        & $FilePath @argList
        $exitCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEap
    }

    if ($exitCode -ne 0) {
        throw "Befehl fehlgeschlagen mit Exit-Code ${exitCode}: $display"
    }
}

function Find-Uv {
    $cmd = Get-Command uv -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -ne $cmd -and $cmd.Source) {
        return $cmd.Source
    }
    if ($env:USERPROFILE) {
        $candidates = @(
            (Join-Path $env:USERPROFILE '.local\bin\uv.exe'),
            (Join-Path $env:USERPROFILE '.cargo\bin\uv.exe')
        )
        foreach ($candidate in $candidates) {
            if (Test-Path -LiteralPath $candidate -PathType Leaf) {
                return $candidate
            }
        }
    }
    return $null
}

function Get-PythonMajorMinor {
    param(
        [Parameter(Mandatory = $true)]
        [string]$PythonExe
    )
    $prevEap = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $global:LASTEXITCODE = -1
        $out = & $PythonExe -c "import sys; print('%d.%d' % sys.version_info[:2])"
        if ($LASTEXITCODE -ne 0) {
            return $null
        }
        return ("$out").Trim()
    } catch {
        return $null
    } finally {
        $ErrorActionPreference = $prevEap
    }
}

try {
    $repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path
    Push-Location -LiteralPath $repoRoot
    try {
        $venvDir = Join-Path $repoRoot '.venv-win'
        $venvPython = Join-Path $venvDir 'Scripts\python.exe'
        $venvPyInstaller = Join-Path $venvDir 'Scripts\pyinstaller.exe'
        $buildWinDir = Join-Path $repoRoot 'build\windows'
        $distWinDir = Join-Path $repoRoot 'dist\windows'

        if ($Clean) {
            foreach ($dir in @($venvDir, $buildWinDir, $distWinDir)) {
                if (Test-Path -LiteralPath $dir) {
                    Write-Host "Entferne $dir ..." -ForegroundColor DarkGray
                    Remove-Item -LiteralPath $dir -Recurse -Force
                }
            }
        }

        $uvExe = Find-Uv
        $pyCmd = $null
        if (-not $uvExe) {
            $pyCmd = Get-Command py -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
            if ($null -eq $pyCmd -or -not $pyCmd.Source) {
                throw "Weder 'uv' noch der Python-Launcher 'py' wurde gefunden. Bitte uv installieren (z. B. mit: winget install astral-sh.uv) oder Python $Python inkl. py-Launcher installieren."
            }
        }

        $needVenv = $true
        if (Test-Path -LiteralPath $venvPython -PathType Leaf) {
            $existingVer = Get-PythonMajorMinor -PythonExe $venvPython
            if ($Python -match '^\d+\.\d+$') {
                if ($existingVer -eq $Python) {
                    $needVenv = $false
                }
            } elseif ($null -ne $existingVer) {
                $needVenv = $false
            }
        }

        if ($needVenv) {
            if (Test-Path -LiteralPath $venvDir) {
                Remove-Item -LiteralPath $venvDir -Recurse -Force
            }
            if ($uvExe) {
                Invoke-Native $uvExe 'venv' '--python' $Python '.venv-win'
            } else {
                Invoke-Native $pyCmd.Source "-$Python" '-m' 'venv' '.venv-win'
            }
        }

        if (-not (Test-Path -LiteralPath $venvPython -PathType Leaf)) {
            throw "Virtuelle Umgebung unvollstaendig: $venvPython nicht gefunden."
        }

        if ($uvExe) {
            Invoke-Native $uvExe 'pip' 'install' '-p' '.venv-win' '-e' '.[gui,dev]' 'pyinstaller>=6.10' 'pillow'
        } else {
            Invoke-Native $venvPython '-m' 'pip' 'install' '--upgrade' 'pip'
            Invoke-Native $venvPython '-m' 'pip' 'install' '-e' '.[gui,dev]' 'pyinstaller>=6.10' 'pillow'
        }

        if (-not $SkipTests) {
            Write-Host 'Starte Test-Suite (pytest)...' -ForegroundColor Yellow
            $prevQpa = $env:QT_QPA_PLATFORM
            $prevFontDir = $env:QT_QPA_FONTDIR
            try {
                $env:QT_QPA_PLATFORM = 'offscreen'
                # Qt's offscreen platform ships no fonts on Windows; without them the layout tests
                # measure empty glyphs. Use the system fonts the real app gets.
                $env:QT_QPA_FONTDIR = Join-Path $env:WINDIR 'Fonts'
                Invoke-Native $venvPython '-m' 'pytest' '-q'
            } finally {
                $env:QT_QPA_PLATFORM = $prevQpa
                $env:QT_QPA_FONTDIR = $prevFontDir
            }
        }

        Write-Host 'Erzeuge Windows-Icon (lokingual.ico)...' -ForegroundColor Yellow
        Invoke-Native $venvPython 'packaging/windows/make_icon.py' 'src/lokingual/gui/resources/lokingual.svg' 'build/windows/lokingual.ico'
        $icoPath = Join-Path $repoRoot 'build\windows\lokingual.ico'
        if (-not (Test-Path -LiteralPath $icoPath -PathType Leaf)) {
            throw "Icon-Datei wurde nicht erzeugt: $icoPath"
        }

        Write-Host 'Baue Onefile-Exes mit PyInstaller...' -ForegroundColor Yellow
        Invoke-Native $venvPyInstaller '--noconfirm' '--clean' '--distpath' 'dist/windows' '--workpath' 'build/windows/pyi' 'packaging/windows/lokingual.spec'

        $guiExe = Join-Path $distWinDir 'Lokingual.exe'
        $cliExe = Join-Path $distWinDir 'lokingual-cli.exe'
        foreach ($exe in @($guiExe, $cliExe)) {
            if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) {
                throw "Erwartete Ausgabedatei fehlt: $exe"
            }
        }

        if (-not $SkipSmoke) {
            $smokeRoot = Join-Path ([System.IO.Path]::GetTempPath()) ('lokingual-smoke-' + [System.Guid]::NewGuid().ToString('N'))
            $smokeAppData = Join-Path $smokeRoot 'AppData\Roaming'
            $smokeLocalAppData = Join-Path $smokeRoot 'AppData\Local'
            $null = New-Item -ItemType Directory -Path $smokeAppData -Force
            $null = New-Item -ItemType Directory -Path $smokeLocalAppData -Force

            $prevAppData = $env:APPDATA
            $prevLocalAppData = $env:LOCALAPPDATA
            $prevQpa = $env:QT_QPA_PLATFORM
            try {
                $env:APPDATA = $smokeAppData
                $env:LOCALAPPDATA = $smokeLocalAppData

                Write-Host 'Smoke-Test (1/3): lokingual-cli.exe --help' -ForegroundColor Yellow
                Invoke-Native $cliExe '--help'

                Write-Host 'Smoke-Test (2/3): lokingual-cli.exe games' -ForegroundColor Yellow
                Invoke-Native $cliExe 'games'

                Write-Host 'Smoke-Test (3/3): Lokingual.exe (offscreen, 20 s)' -ForegroundColor Yellow
                $env:QT_QPA_PLATFORM = 'offscreen'
                $guiProc = Start-Process -FilePath $guiExe -PassThru
                try {
                    Start-Sleep -Seconds 20
                    $guiProc.Refresh()
                    if ($guiProc.HasExited) {
                        $guiExit = $guiProc.ExitCode
                        throw "GUI-Smoke-Test fehlgeschlagen: Lokingual.exe hat sich vorzeitig beendet (Exit-Code: $guiExit)."
                    }
                } finally {
                    if ($null -ne $guiProc) {
                        $children = @(Get-CimInstance Win32_Process -Filter "ParentProcessId = $($guiProc.Id)" -ErrorAction SilentlyContinue)
                        foreach ($child in $children) {
                            Stop-Process -Id $child.ProcessId -Force -ErrorAction SilentlyContinue
                        }
                        $guiProc.Refresh()
                        if (-not $guiProc.HasExited) {
                            Stop-Process -Id $guiProc.Id -Force -ErrorAction SilentlyContinue
                            $null = $guiProc.WaitForExit(5000)
                        }
                    }
                }
            } finally {
                $env:APPDATA = $prevAppData
                $env:LOCALAPPDATA = $prevLocalAppData
                $env:QT_QPA_PLATFORM = $prevQpa
                if (Test-Path -LiteralPath $smokeRoot) {
                    Remove-Item -LiteralPath $smokeRoot -Recurse -Force -ErrorAction SilentlyContinue
                }
            }
        }

        $pyprojectPath = Join-Path $repoRoot 'pyproject.toml'
        $pyprojectText = Get-Content -LiteralPath $pyprojectPath -Raw -Encoding UTF8
        $verMatch = [regex]::Match($pyprojectText, '(?m)^version\s*=\s*"([^"]+)"')
        if (-not $verMatch.Success) {
            throw "Konnte Version (^version = ""..."") nicht aus $pyprojectPath lesen."
        }
        $version = $verMatch.Groups[1].Value

        $distRoot = Join-Path $repoRoot 'dist'
        $null = New-Item -ItemType Directory -Path $distRoot -Force
        $zipPath = Join-Path $distRoot "Lokingual-$version-windows-x64.zip"
        if (Test-Path -LiteralPath $zipPath) {
            Remove-Item -LiteralPath $zipPath -Force
        }

        Write-Host "Erzeuge Archiv $zipPath ..." -ForegroundColor Yellow
        Compress-Archive -LiteralPath @($guiExe, $cliExe) -DestinationPath $zipPath -Force
        if (-not (Test-Path -LiteralPath $zipPath -PathType Leaf)) {
            throw "ZIP-Archiv wurde nicht erzeugt: $zipPath"
        }

        Write-Host ''
        Write-Host '=== Build erfolgreich abgeschlossen ===' -ForegroundColor Green
        foreach ($artifact in @($guiExe, $cliExe, $zipPath)) {
            $item = Get-Item -LiteralPath $artifact
            $sizeMb = [string]::Format([System.Globalization.CultureInfo]::InvariantCulture, '{0:F2}', ($item.Length / 1MB))
            Write-Host ("  {0} ({1} MB)" -f $item.FullName, $sizeMb)
        }
    } finally {
        Pop-Location
    }
    exit 0
} catch {
    [Console]::Error.WriteLine("FEHLER: $($_.Exception.Message)")
    exit 1
}
