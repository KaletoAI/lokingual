# Windows-11-Test-VM für Lokingual

Mit `packaging/windows/vm/winvm.sh` lässt sich auf einem Linux-Entwicklungsrechner (Ubuntu mit KVM, QEMU und OVMF) eine lokale Windows-11-VM über [quickemu/quickget](https://github.com/quickemu-project/quickemu) einrichten, starten, per SSH vorbereiten und darin Lokingual als Windows-`.exe` bauen sowie auf dem Windows-Desktop testen.

---

## Ressourcenbedarf & Voraussetzungen

- **Host-System:** Linux (z. B. Ubuntu 26.04) mit aktivierter Hardware-Virtualisierung (KVM: `/dev/kvm`), installiertem QEMU + OVMF sowie Internetzugang. Passwortloses `sudo` wird nicht benötigt (`setup` fragt bei fehlenden Paketen regulär über `sudo` nach dem Passwort).
- **Plattenplatz:** ca. **40–100 GB** frei unter `$LOKINGUAL_VM_DIR` (Standard: `~/VMs/lokingual-win`) für das Windows-11-ISO (~6–7 GB), VirtIO-Treiber-ISO, das dynamisch wachsende `qcow2`-Laufwerk (Maximalgröße standardmäßig `96G`) sowie Python/`uv`-Caches und Build-Artefakte.
- **Arbeitsspeicher (RAM):** Standardmäßig **`16G`** für die VM (`LOKINGUAL_VM_RAM`). Auf Hosts mit weniger Gesamtspeicher lässt sich der Wert z. B. auf `8G` oder `12G` reduzieren.
- **CPU:** Standardmäßig **`8` Kerne** (`LOKINGUAL_VM_CPUS`).

---

## Zugangsdaten der VM

Die unbeaufsichtigte Windows-11-Installation von `quickemu` richtet folgenden lokalen Administrator-Benutzer ein:

- **Benutzername:** `Quickemu`
- **Passwort:** `quickemu`

---

## Ablauf: Von null bis zur getesteten `.exe`

Alle Befehle werden vom Repository-Hauptverzeichnis auf dem Linux-Host ausgeführt (`packaging/windows/vm/winvm.sh --help` zeigt jederzeit eine Kurzübersicht).

### 1. Host vorbereiten (`setup`)

```bash
packaging/windows/vm/winvm.sh setup
```

- Prüft, ob `/dev/kvm` vorhanden und für den aktuellen Benutzer beschreibbar ist.
- Installiert fehlende Host-Pakete (`quickemu`, `swtpm`, `swtpm-tools`, `virt-viewer`, `git`, `openssh-client`) per `sudo apt-get` (fragt vorher angekündigt nach dem Passwort).
- Klont bzw. aktualisiert zusätzlich das aktuelle Upstream-Repository von `quickemu` nach `~/.local/share/quickemu-git`, da ältere Distributionspakete beim direkten Windows-Download von Microsoft häufiger fehlschlagen.

### 2. VM anlegen und Windows 11 herunterladen (`create`)

```bash
packaging/windows/vm/winvm.sh create
```

- Legt `$LOKINGUAL_VM_DIR` sowie ein eigenes SSH-Schlüsselpaar (`id_ed25519`) an.
- Lädt Windows 11 und die VirtIO-Treiber über `quickget windows 11` direkt von Microsoft herunter (wird übersprungen, falls `windows-11.conf` bereits existiert).
- Trägt `cpu_cores`, `ram` und `disk_size` idempotent in `windows-11.conf` ein.

### 3. VM starten und unbeaufsichtigte Installation abwarten (`start`)

```bash
packaging/windows/vm/winvm.sh start
```

- Startet die VM im Hintergrund mit SDL-Fenster (Log: `$LOKINGUAL_VM_DIR/quickemu.log`, SSH-Portweiterleitung `127.0.0.1:22220` → Gast-Port `22`).
- **Installation abwarten:** Beim ersten Start installiert sich Windows 11 vollständig unbeaufsichtigt. Das dauert je nach Hardware **ca. 20–40 Minuten** und umfasst mehrere automatische Neustarts. Erst fortfahren, wenn der Windows-11-Desktop angemeldet sichtbar ist.
- Das Setup fragt am Anfang nach **Sprache und Tastatur**: Die Antwortdatei von quickget legt keine Sprache fest, also einfach „Weiter“. Alles danach (Partitionierung, Konto, Online-Einrichtung) läuft automatisch.
- Für spätere Läufe ohne Grafikfenster steht `packaging/windows/vm/winvm.sh start --headless` bereit.

### 4. Gast-System vorbereiten (`bootstrap`)

Auf dem Linux-Host starten:

```bash
packaging/windows/vm/winvm.sh bootstrap
```

Das Script startet kurzzeitig einen lokalen HTTP-Server auf `127.0.0.1:8765` und gibt eine Befehlszeile aus. Nun **in der Windows-VM** eine **PowerShell als Administrator** öffnen (Rechtsklick auf Start / Terminal / PowerShell → *Als Administrator ausführen*) und die angezeigte Zeile einfügen:

```powershell
irm http://10.0.2.2:8765/bootstrap.ps1 | iex
```

Auf deutscher Tastatur kommt `|` (AltGr + `<`) im SDL-Fenster oft nicht an. Gleichwertig ohne Pipe:

```powershell
iex (irm http://10.0.2.2:8765/bootstrap.ps1)
```

`bootstrap.ps1` installiert und startet den Windows-OpenSSH-Server (`sshd`, Standard-Shell bleibt `cmd.exe`), schaltet TCP-Port 22 in der Windows-Firewall für alle Netzwerkprofile frei (das qemu-Netz gilt als „Öffentlich“), setzt die Execution Policy des Benutzers auf `RemoteSigned`, installiert `uv` sowie Python 3.12, deaktiviert Standby/Bildschirmabschaltung und trägt den öffentlichen SSH-Schlüssel mit den erforderlichen ACLs in `C:\ProgramData\ssh\administrators_authorized_keys` ein. Sobald der SSH-Login mit Schlüssel vom Host aus gelingt, beendet `winvm.sh bootstrap` den HTTP-Server automatisch und meldet Erfolg.

### 5. Lokingual in der VM bauen (`build`)

```bash
packaging/windows/vm/winvm.sh build
```

Optional lassen sich Parameter direkt an `packaging\windows\build.ps1` durchreichen:

```bash
packaging/windows/vm/winvm.sh build -- -SkipTests
packaging/windows/vm/winvm.sh build -- -Python 3.12 -Clean
```

- Packt den aktuellen Arbeitsbaum per `git ls-files -co --exclude-standard -z` (inklusive uncommitteter Änderungen, ohne ignorierte Dateien) und kopiert das Archiv per `scp` in die VM.
- Entpackt den Stand frisch nach `C:\Users\Quickemu\lokingual`, bewahrt dabei aber eine vorhandene `.venv-win` außerhalb des Ordners (`C:\Users\Quickemu\lokingual-venv`), sodass die virtuelle Umgebung nicht bei jedem Lauf neu erstellt werden muss.
- Führt `packaging\windows\build.ps1` aus und holt anschließend `dist/windows/*.exe` sowie `dist/*.zip` per `scp` nach `dist/windows/` im Host-Repository.
- Installiert den Build in der VM nach `C:\Users\Quickemu\Lokingual-latest` (mit `VERSION.txt`: Quelle, Commit, Betreff, Build-Zeit) und legt auf dem Desktop die Verknüpfung **„Lokingual (latest)“** an. Eine laufende Instanz von dort wird vorher beendet.
- `--ref <rev>` baut statt des Arbeitsbaums einen Commit oder Branch (`git archive`), z. B. `winvm.sh build --ref main -- -SkipTests`.

### 6. Gebaute GUI in der VM starten (`gui`)

```bash
packaging/windows/vm/winvm.sh gui
```

Startet `C:\Users\Quickemu\Lokingual-latest\Lokingual.exe` über eine einmalige geplante Aufgabe (`schtasks /it`) direkt sichtbar auf dem Desktop des angemeldeten Windows-Benutzers (dafür muss die VM mit Grafikfenster, also ohne `--headless`, laufen).

### 7. Immer die neueste Version in der VM (`watch`)

```bash
packaging/windows/vm/winvm.sh watch                     # baut jeden neuen Commit auf main
packaging/windows/vm/winvm.sh watch --ref origin/main   # vorher jeweils git fetch
packaging/windows/vm/winvm.sh watch -- -SkipSmoke       # andere build.ps1-Argumente
```

Prüft jede Minute (`--interval`), ob der Branch einen neuen Commit hat, und baut ihn dann mit `build --ref` (Standard-Argument `-SkipTests`, damit es schnell geht). Das Ergebnis landet wie oben in `Lokingual-latest`. Ein fehlgeschlagener Commit wird erst beim nächsten Commit erneut versucht; ist die VM aus, wartet `watch`. Zuletzt gebaut/fehlgeschlagen steht in `$LOKINGUAL_VM_DIR/last-built-<branch>` bzw. `last-failed-<branch>`.

Dauerhaft als systemd-User-Dienst:

```bash
packaging/windows/vm/winvm.sh watch-service install            # Optionen wie bei watch möglich
journalctl --user -u lokingual-winvm-watch -f                  # Log
packaging/windows/vm/winvm.sh watch-service uninstall
```

Der Dienst läuft, solange du angemeldet bist (für den Betrieb ohne Anmeldung: `loginctl enable-linger`).

### Weitere Unterbefehle

```bash
packaging/windows/vm/winvm.sh status          # Läuft die VM? Ist SSH erreichbar?
packaging/windows/vm/winvm.sh ssh             # Interaktive SSH-Sitzung (cmd.exe)
packaging/windows/vm/winvm.sh ssh ver         # Einzelnen Befehl im Gast ausführen
packaging/windows/vm/winvm.sh stop            # Sauber per SSH herunterfahren (Fallback: --kill)
packaging/windows/vm/winvm.sh --help          # Hilfe und alle Optionen anzeigen
```

---

## Umgebungsvariablen

| Variable | Standardwert | Beschreibung |
|---|---|---|
| `LOKINGUAL_VM_DIR` | `$HOME/VMs/lokingual-win` | Verzeichnis für VM-Image, Konfiguration, Log und SSH-Schlüssel |
| `LOKINGUAL_VM_SSH_PORT` | `22220` | Lokaler Host-Port für die SSH-Weiterleitung zu Gast-Port 22 |
| `LOKINGUAL_VM_CPUS` | `8` | Anzahl der virtuellen CPU-Kerne (`cpu_cores` in `windows-11.conf`) |
| `LOKINGUAL_VM_RAM` | `16G` | Arbeitsspeicher der VM (`ram` in `windows-11.conf`) |
| `LOKINGUAL_VM_DISK` | `96G` | Maximale Größe des virtuellen Laufwerks (`disk_size` in `windows-11.conf`) |
| `LOKINGUAL_VM_USER` | `Quickemu` | Windows-Administrator-Benutzer in der VM |
| `LOKINGUAL_VM_HTTP_PORT` | `8765` | Lokaler HTTP-Port auf dem Host während `bootstrap` |

Nach Änderungen an `LOKINGUAL_VM_CPUS`, `LOKINGUAL_VM_RAM` oder `LOKINGUAL_VM_DISK` einfach `packaging/windows/vm/winvm.sh create` erneut ausführen (überschreibt nur die Werte in `windows-11.conf`, ohne Windows neu herunterzuladen) und die VM neu starten.

---

## Hinweis zur Windows-Aktivierung

Windows 11 wird durch `quickemu` ohne Produktschlüssel installiert. Für lokale Build-, Paketierungs- und GUI-Tests kann Windows 11 im Evaluierungsbetrieb **ohne Aktivierung** genutzt werden: Alle System-, Entwicklungs- und Desktop-Funktionen arbeiten normal; lediglich ein Wasserzeichen unten rechts auf dem Desktop sowie Einschränkungen bei den Personalisierungseinstellungen erscheinen.

---

## Fehlerbehebung

### `quickget`-Download von Windows 11 scheitert
Microsoft ändert die Download-Mechanismen für Windows-ISOs regelmäßig, weshalb ältere `quickemu`-Pakete aus der Distribution fehlschlagen können.
1. `packaging/windows/vm/winvm.sh setup` erneut ausführen, damit `~/.local/share/quickemu-git` per `git pull --ff-only` auf den neuesten Upstream-Stand aktualisiert wird (`winvm.sh` bevorzugt automatisch `~/.local/share/quickemu-git/quickget` und `.../quickemu`).
2. Mit `~/.local/share/quickemu-git/quickget --help` bzw. `packaging/windows/vm/winvm.sh --help` prüfen, welche Optionen verfügbar sind.
3. Falls in `$LOKINGUAL_VM_DIR` ein unvollständiger Download liegt und noch keine `windows-11.conf` erzeugt wurde, das halb angelegte Unterverzeichnis `windows-11/` löschen und `packaging/windows/vm/winvm.sh create` erneut starten.

### Windows-11-ISO fehlt (Microsoft blockiert automatischen Download)
Wenn Microsoft den direkten Download per `quickget` für die eigene IP blockiert, legt `quickget` zwar `windows-11.conf` an, aber `$LOKINGUAL_VM_DIR/windows-11/windows-11.iso` fehlt (oder ist beschädigt).
- `winvm.sh create` und `winvm.sh start` erkennen dies vor dem ersten Start (`disk.qcow2` existiert noch nicht) und zeigen eine Anleitung an: Das ISO im Browser unter <https://www.microsoft.com/de-de/software-download/windows11> („Windows 11-Datenträgerimage (ISO) für x64-Geräte“, Sprache beliebig) herunterladen, genau unter `$LOKINGUAL_VM_DIR/windows-11/windows-11.iso` speichern und danach `packaging/windows/vm/winvm.sh start` ausführen.

### `virtio-win.iso` ist nur eine HTML-Seite oder fehlt
Der Bot-Schutz von `fedorapeople.org` liefert auf den Browser-User-Agent von `quickget` mitunter nur eine kleine HTML-Seite statt des echten VirtIO-Treiber-ISOs (~880 MB).
- `winvm.sh create` und `winvm.sh start` prüfen die ISO-Signatur (`CD001`) automatisch und laden `virtio-win.iso` bei Bedarf mit `curl -fL --retry 3 -A "curl/8.12"` von `https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/stable-virtio/virtio-win.iso` neu herunter. Schlägt auch das fehl, kann die Datei von dieser URL manuell geladen und unter `$LOKINGUAL_VM_DIR/windows-11/virtio-win.iso` abgelegt werden.

### Kein `/dev/kvm` oder fehlende Schreibrechte
- Existiert `/dev/kvm` überhaupt nicht, muss im BIOS/UEFI des Rechners die Hardware-Virtualisierung (**Intel VT-x** bzw. **AMD-V / SVM**) aktiviert werden.
- Existiert `/dev/kvm`, ist aber nicht beschreibbar, den eigenen Benutzer zur Gruppe `kvm` hinzufügen und sich anschließend **komplett ab- und wieder anmelden**:
  ```bash
  sudo usermod -aG kvm "$USER"
  ```

### SSH-Verbindung klappt nicht
1. Mit `packaging/windows/vm/winvm.sh status` prüfen, ob die VM tatsächlich läuft und Windows vollständig bis zum Desktop gebootet ist.
2. Falls SSH weiterhin nicht antwortet oder die Schlüsseldatei/ACL im Gast beschädigt wurde, `packaging/windows/vm/winvm.sh bootstrap` erneut starten und den angezeigten `irm ... | iex`-Befehl nochmals in einer **Administrator-PowerShell** innerhalb der VM ausführen (`bootstrap.ps1` ist idempotent).
3. Falls Port `22220` oder `8765` auf dem Host bereits belegt ist, einen freien Port über `LOKINGUAL_VM_SSH_PORT` bzw. `LOKINGUAL_VM_HTTP_PORT` wählen (bei geändertem SSH-Port die VM einmal mit `stop` und `start` neu starten).

---

## VM vollständig löschen

Um die gesamte VM inklusive virtuellem Laufwerk, ISOs und SSH-Schlüsseln rückstandsfrei zu entfernen:

```bash
packaging/windows/vm/winvm.sh stop
rm -rf "${LOKINGUAL_VM_DIR:-$HOME/VMs/lokingual-win}"
```

(bzw. `rm -rf "$LOKINGUAL_VM_DIR"`, wenn die Variable gesetzt ist). Optional kann bei Nichtgebrauch auch der Upstream-Klon unter `~/.local/share/quickemu-git` gelöscht werden.
