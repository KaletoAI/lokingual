# Windows-Build (PyInstaller)

Erzeugt eigenständige Windows-Binaries (`.exe`, x64) für GUI und CLI von Lokingual, die auf dem Zielrechner **keine Python-Installation** voraussetzen.

## Voraussetzungen (Build-Rechner)

- Windows 11 (x64) mit PowerShell 5.1 oder PowerShell 7
- Empfohlen: [`uv`](https://docs.astral.sh/uv/) (`winget install astral-sh.uv`) – lädt bei Bedarf automatisch das passende CPython herunter
- Alternativ ohne `uv`: installiertes Python (Standard: 3.12) inklusive Windows-Python-Launcher `py`

## Aufruf

Aus dem Repository-Root in PowerShell:

```powershell
powershell -ExecutionPolicy Bypass -File packaging\windows\build.ps1
```

Optionale Parameter:

- `-Python <version>` – Python-Version für `.venv-win` (Standard: `3.12`)
- `-SkipTests` – `pytest` vor dem Build überspringen
- `-SkipSmoke` – Smoke-Test der gebauten `.exe`-Dateien überspringen
- `-Clean` – `.venv-win`, `build/windows` und `dist/windows` vor dem Build löschen

Das Skript ist vollständig nicht-interaktiv (auch über SSH ausführbar) und beendet sich nur bei vollem Erfolg mit Exit-Code `0`.

## Ausgaben

- `build/windows/lokingual.ico` – Multi-Size-App-Icon (16–256 px), gerendert aus `src/lokingual/gui/resources/lokingual.svg`
- `dist/windows/Lokingual.exe` – eigenständige Onefile-GUI (ohne Konsolenfenster, inkl. PySide6)
- `dist/windows/lokingual-cli.exe` – eigenständige Onefile-CLI (mit Konsole, ohne PySide6/shiboken6). Eigener Name, weil Windows bei Dateinamen Groß-/Kleinschreibung ignoriert: `lokingual.exe` wäre dieselbe Datei wie `Lokingual.exe`.
- `dist/Lokingual-<version>-windows-x64.zip` – ZIP-Archiv mit beiden `.exe`-Dateien

## Smoke-Test

Sofern `-SkipSmoke` nicht angegeben ist, prüft `build.ps1` die erzeugten Binaries mit einem frischen temporären Verzeichnis für `APPDATA` und `LOCALAPPDATA`:

1. `dist/windows/lokingual-cli.exe --help` (Exit-Code `0`)
2. `dist/windows/lokingual-cli.exe games` (Exit-Code `0`)
3. `dist/windows/Lokingual.exe` mit `QT_QPA_PLATFORM=offscreen` starten und prüfen, dass der Prozess nach 20 Sekunden noch läuft (anschließend wird er beendet)

## Bekannte Grenzen

- **Keine Code-Signatur (SmartScreen):** Die erzeugten `.exe`-Dateien sind nicht mit einem Code-Signing-Zertifikat signiert. Windows SmartScreen zeigt beim ersten Start daher eine Warnung (*„Der PC wurde durch Windows geschützt“* → *„Weitere Informationen“* → *„Trotzdem ausführen“*).
- **Langsamerer Programmstart (Onefile):** Da beide Programme als PyInstaller-Onefile-Archive gebaut werden, entpacken sie ihre Laufzeitumgebung bei jedem Start zunächst in ein temporäres Verzeichnis (`%TEMP%\_MEI*`), wodurch der erste Start spürbar länger dauert als bei einem entpackten Programmordner.

## Bauen und Testen aus Linux heraus

PyInstaller kann nicht cross-kompilieren: Die `.exe` muss unter Windows entstehen. Für die lokale Windows-11-Test-VM (quickemu), die den Arbeitsbaum per SSH hineinkopiert, dieses Script ausführt und die Ergebnisse nach `dist/windows/` zurückholt, siehe [vm/README.md](vm/README.md).
