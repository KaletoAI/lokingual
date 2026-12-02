#!/usr/bin/env bash
# Host-Script zum Einrichten, Verwalten und Nutzen einer Windows-11-Test-VM
# (über quickemu/quickget) für den Windows-Build von Lokingual.
set -euo pipefail

SCRIPT_PATH="$(readlink -f "$0")"
SCRIPT_DIR="$(dirname "$SCRIPT_PATH")"
REPO_ROOT="$(readlink -f "$SCRIPT_DIR/../../..")"

VM_DIR="${LOKINGUAL_VM_DIR:-$HOME/VMs/lokingual-win}"
VM_SSH_PORT="${LOKINGUAL_VM_SSH_PORT:-22220}"
VM_CPUS="${LOKINGUAL_VM_CPUS:-8}"
VM_RAM="${LOKINGUAL_VM_RAM:-16G}"
VM_DISK="${LOKINGUAL_VM_DISK:-96G}"
VM_USER="${LOKINGUAL_VM_USER:-Quickemu}"
VM_HTTP_PORT="${LOKINGUAL_VM_HTTP_PORT:-8765}"

QUICKEMU_GIT_DIR="$HOME/.local/share/quickemu-git"
VM_CONF="$VM_DIR/windows-11.conf"
VM_PID_FILE="$VM_DIR/windows-11/windows-11.pid"
VM_LOG="$VM_DIR/quickemu.log"
SSH_KEY="$VM_DIR/id_ed25519"
KNOWN_HOSTS="$VM_DIR/known_hosts"
VIRTIO_ISO_URL="https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/stable-virtio/virtio-win.iso"

CLEANUP_HTTP_PID=""
CLEANUP_TMP_DIR=""

cleanup() {
  if [[ -n "${CLEANUP_HTTP_PID:-}" ]]; then
    kill "$CLEANUP_HTTP_PID" 2>/dev/null || true
    wait "$CLEANUP_HTTP_PID" 2>/dev/null || true
    CLEANUP_HTTP_PID=""
  fi
  if [[ -n "${CLEANUP_TMP_DIR:-}" && -d "$CLEANUP_TMP_DIR" ]]; then
    rm -rf -- "$CLEANUP_TMP_DIR"
    CLEANUP_TMP_DIR=""
  fi
}
trap cleanup EXIT INT TERM

die() {
  printf 'Fehler: %s\n' "$*" >&2
  exit 1
}

validate_settings() {
  [[ "$VM_SSH_PORT" =~ ^[0-9]+$ ]] || die "Ungültiger LOKINGUAL_VM_SSH_PORT: $VM_SSH_PORT"
  [[ "$VM_HTTP_PORT" =~ ^[0-9]+$ ]] || die "Ungültiger LOKINGUAL_VM_HTTP_PORT: $VM_HTTP_PORT"
  [[ "$VM_CPUS" =~ ^[0-9]+$ ]] || die "Ungültige LOKINGUAL_VM_CPUS: $VM_CPUS"
  [[ -n "$VM_USER" ]] || die "LOKINGUAL_VM_USER darf nicht leer sein."
}

SSH_COMMON_ARGS=(
  -i "$SSH_KEY"
  -o IdentitiesOnly=yes
  -o StrictHostKeyChecking=accept-new
  -o "UserKnownHostsFile=\"$KNOWN_HOSTS\""
)
SSH_INTERACTIVE_ARGS=(
  "${SSH_COMMON_ARGS[@]}"
  -p "$VM_SSH_PORT"
)
SSH_BATCH_ARGS=(
  "${SSH_COMMON_ARGS[@]}"
  -o BatchMode=yes
  -p "$VM_SSH_PORT"
)
SCP_BATCH_ARGS=(
  "${SSH_COMMON_ARGS[@]}"
  -o BatchMode=yes
  -P "$VM_SSH_PORT"
)

usage() {
  cat <<'EOF'
Verwendung: winvm.sh <Unterbefehl> [Argumente...]

Verwaltet eine lokale Windows-11-Test-VM (quickemu/quickget) zum Bauen und
Testen von Lokingual als Windows-.exe.

Unterbefehle:
  setup                     Host vorbereiten (/dev/kvm prüfen, Pakete via sudo
                            apt-get installieren, Upstream-quickemu klonen/updaten)
  create                    VM-Verzeichnis anlegen, Windows 11 per quickget laden
                            und windows-11.conf anpassen
  start [--headless]        VM im Hintergrund starten (SDL-Fenster oder headless)
  stop                      VM sauber per SSH herunterfahren (Fallback: --kill)
  status                    Prüfen, ob die VM läuft und SSH erreichbar ist
  bootstrap                 HTTP-Server starten und auf Gast-Bootstrap (OpenSSH,
                            SSH-Key, uv, Python 3.12) warten
  ssh [cmd...]              Interaktive SSH-Sitzung öffnen oder Befehl ausführen
  build [--ref <rev>] [-- <args...>]
                            Arbeitsbaum (oder mit --ref einen Commit/Branch) in die
                            VM kopieren, build.ps1 ausführen, Artefakte nach
                            dist/windows/ holen und in der VM nach
                            C:\Users\<user>\Lokingual-latest installieren
                            (Desktop-Verknüpfung "Lokingual (latest)")
  gui                       Lokingual-latest\Lokingual.exe auf dem VM-Desktop starten
  watch [--ref <branch>] [--interval <s>] [-- <args...>]
                            Jeden neuen Commit auf <branch> (Standard: main) bauen
                            und in der VM installieren (build.ps1-Standard: -SkipTests)
  watch-service install [watch-Optionen...] | uninstall | status
                            watch als systemd-User-Dienst; Log:
                            journalctl --user -u lokingual-winvm-watch -f
  --help, -h, help          Diese Hilfe anzeigen

Umgebungsvariablen (mit Standardwerten):
  LOKINGUAL_VM_DIR          $HOME/VMs/lokingual-win
  LOKINGUAL_VM_SSH_PORT     22220
  LOKINGUAL_VM_CPUS         8
  LOKINGUAL_VM_RAM          16G
  LOKINGUAL_VM_DISK         96G
  LOKINGUAL_VM_USER         Quickemu
  LOKINGUAL_VM_HTTP_PORT    8765
EOF
}

find_quickemu() {
  if [[ -x "$QUICKEMU_GIT_DIR/quickemu" ]]; then
    printf '%s\n' "$QUICKEMU_GIT_DIR/quickemu"
  elif command -v quickemu >/dev/null 2>&1; then
    command -v quickemu
  else
    die "quickemu nicht gefunden. Bitte zuerst '$0 setup' ausführen."
  fi
}

find_quickget() {
  if [[ -x "$QUICKEMU_GIT_DIR/quickget" ]]; then
    printf '%s\n' "$QUICKEMU_GIT_DIR/quickget"
  elif command -v quickget >/dev/null 2>&1; then
    command -v quickget
  else
    die "quickget nicht gefunden. Bitte zuerst '$0 setup' ausführen."
  fi
}

ensure_ssh_key() {
  mkdir -p "$VM_DIR"
  if [[ ! -f "$SSH_KEY" ]]; then
    echo "Erzeuge SSH-Schlüsselpaar unter $SSH_KEY ..."
    ssh-keygen -t ed25519 -N "" -f "$SSH_KEY" -C "lokingual-winvm" >/dev/null
  elif [[ ! -f "${SSH_KEY}.pub" ]]; then
    ssh-keygen -y -f "$SSH_KEY" > "${SSH_KEY}.pub"
  fi
}

vm_pid() {
  if [[ -f "$VM_PID_FILE" ]]; then
    local pid=""
    pid="$(tr -d '[:space:]' < "$VM_PID_FILE" 2>/dev/null || true)"
    if [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null; then
      local cmdline=""
      if [[ -r "/proc/$pid/cmdline" ]]; then
        cmdline="$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null || true)"
      fi
      if [[ -z "$cmdline" || "$cmdline" == *qemu* || "$cmdline" == *quickemu* ]]; then
        printf '%s\n' "$pid"
        return 0
      fi
    fi
  fi
  return 1
}

ssh_can_connect() {
  [[ -f "$SSH_KEY" ]] || return 1
  ssh "${SSH_BATCH_ARGS[@]}" -o ConnectTimeout=5 "${VM_USER}@127.0.0.1" "ver" >/dev/null 2>&1
}

set_conf_kv() {
  local conf="$1" key="$2" val="$3"
  local tmp="" found=0 line=""
  tmp="$(mktemp "${conf}.tmp.XXXXXX")"
  while IFS= read -r line || [[ -n "$line" ]]; do
    if [[ "$line" =~ ^[[:space:]]*${key}= ]]; then
      if [[ "$found" -eq 0 ]]; then
        printf '%s="%s"\n' "$key" "$val" >> "$tmp"
        found=1
      fi
    else
      printf '%s\n' "$line" >> "$tmp"
    fi
  done < "$conf"
  if [[ "$found" -eq 0 ]]; then
    printf '%s="%s"\n' "$key" "$val" >> "$tmp"
  fi
  cp "$tmp" "$conf"
  rm -f -- "$tmp"
}

is_iso_file() {
  local iso_path="$1"
  [[ -f "$iso_path" ]] || return 1
  local size=""
  size="$(stat -c '%s' -- "$iso_path" 2>/dev/null)" || return 1
  [[ "$size" =~ ^[0-9]+$ ]] || return 1
  [[ "$size" -gt 1048576 ]] || return 1
  local sig=""
  sig="$(dd if="$iso_path" bs=1 skip=32769 count=5 status=none 2>/dev/null | tr '\0' '?')" || return 1
  [[ "$sig" == "CD001" ]]
}

ensure_virtio_iso() {
  local target="$VM_DIR/windows-11/virtio-win.iso"
  if is_iso_file "$target"; then
    return 0
  fi

  if [[ -e "$target" || -L "$target" ]]; then
    echo "HINWEIS: $target ist kein gültiges ISO-Abbild (z. B. HTML-Seite durch Bot-Schutz) – lade neu herunter..."
  else
    echo "HINWEIS: $target fehlt – lade VirtIO-Treiber-ISO herunter..."
  fi

  command -v curl >/dev/null 2>&1 || die "curl nicht gefunden. Bitte virtio-win.iso manuell von $VIRTIO_ISO_URL herunterladen und unter $target speichern."

  mkdir -p "$(dirname "$target")"
  local part="${target}.part"
  rm -f -- "$part"

  echo "Lade VirtIO-Treiber-ISO von $VIRTIO_ISO_URL ..."
  if ! curl -fL --retry 3 -A "curl/8.12" -o "$part" "$VIRTIO_ISO_URL"; then
    rm -f -- "$part"
    die "Download von virtio-win.iso fehlgeschlagen. Bitte manuell von $VIRTIO_ISO_URL herunterladen (z. B. mit 'curl -fL -A \"curl/8.12\" -o \"$target\" \"$VIRTIO_ISO_URL\"') und unter $target speichern."
  fi

  if ! is_iso_file "$part"; then
    rm -f -- "$part"
    die "Heruntergeladene Datei für virtio-win.iso ist kein gültiges ISO-Abbild (evtl. HTML-Fehlerseite). Bitte manuell von $VIRTIO_ISO_URL herunterladen und unter $target speichern."
  fi

  mv -f -- "$part" "$target"
  echo "VirtIO-Treiber-ISO erfolgreich gespeichert unter $target."
}

check_windows_iso() {
  local win_iso="$VM_DIR/windows-11/windows-11.iso"
  local disk_img="$VM_DIR/windows-11/disk.qcow2"

  if [[ -e "$disk_img" ]] || is_iso_file "$win_iso"; then
    return 0
  fi

  mkdir -p "$VM_DIR/windows-11"

  echo ""
  if [[ -e "$win_iso" || -L "$win_iso" ]]; then
    echo "HINWEIS: $win_iso existiert zwar, ist aber kein gültiges ISO-Abbild"
    echo "(vermutlich eine HTML-Fehlerseite oder eine beschädigte/kaputte Datei)."
  else
    echo "HINWEIS: Windows-11-ISO fehlt unter $win_iso"
    echo "(der automatische Download von Microsoft wurde vermutlich blockiert)."
  fi

  cat <<EOF

Bitte das Windows-11-ISO manuell im Browser herunterladen:
  1. Im Browser öffnen:
       https://www.microsoft.com/de-de/software-download/windows11
  2. „Windows 11-Datenträgerimage (ISO) für x64-Geräte“ auswählen
     (Sprache beliebig, z. B. Deutsch oder Englisch) und herunterladen.
  3. Die ISO-Datei genau unter folgendem Pfad speichern (ggf. defekte Datei ersetzen):
       $win_iso
  4. Danach die VM starten:
       $0 start
EOF
  return 1
}

ps_quote() {
  local s="$1"
  s="${s//\'/\'\'}"
  printf "'%s'" "$s"
}

encode_ps() {
  # Progress bars of a non-interactive PowerShell come back over SSH as CLIXML noise: turn them off.
  local script="\$ProgressPreference = 'SilentlyContinue'"$'\n'"$1"
  python3 -c 'import base64, sys; sys.stdout.write(base64.b64encode(sys.argv[1].encode("utf-16le")).decode("ascii"))' "$script"
}

format_ps_build_args() {
  local out="" arg="" quoted=""
  for arg in "$@"; do
    if [[ "$arg" =~ ^-[A-Za-z][A-Za-z0-9_-]*$ ]]; then
      out+=" $arg"
    elif [[ "$arg" =~ ^-[A-Za-z][A-Za-z0-9_-]*:(\$true|\$false)$ ]]; then
      out+=" $arg"
    else
      quoted="$(ps_quote "$arg")"
      out+=" $quoted"
    fi
  done
  printf '%s' "$out"
}

cmd_setup() {
  if [[ $# -ne 0 ]]; then
    echo "Fehler: 'setup' erwartet keine weiteren Argumente." >&2
    usage >&2
    exit 2
  fi

  local kvm_ok=1
  local current_user="${USER:-$(id -un)}"
  if [[ ! -e /dev/kvm ]]; then
    echo "WARNUNG: /dev/kvm existiert nicht. Bitte Virtualisierung (VT-x / AMD-V) im BIOS/UEFI aktivieren." >&2
    kvm_ok=0
  elif [[ ! -w /dev/kvm ]]; then
    echo "HINWEIS: /dev/kvm ist für Benutzer '$current_user' nicht beschreibbar." >&2
    echo "  Bitte ausführen: sudo usermod -aG kvm $current_user" >&2
    echo "  und danach einmal komplett ab- und wieder anmelden." >&2
    kvm_ok=0
  else
    echo "/dev/kvm ist vorhanden und beschreibbar."
  fi

  local -a required_pkgs=(quickemu swtpm swtpm-tools virt-viewer git openssh-client)
  local -a missing_pkgs=()
  local pkg="" status=""
  for pkg in "${required_pkgs[@]}"; do
    status="$(dpkg-query -W -f='${db:Status-Status}' "$pkg" 2>/dev/null || true)"
    if [[ "$status" != "installed" ]]; then
      missing_pkgs+=("$pkg")
    fi
  done

  if [[ "${#missing_pkgs[@]}" -gt 0 ]]; then
    echo "Fehlende Host-Pakete: ${missing_pkgs[*]}"
    echo "Installiere benötigte Pakete per apt – sudo wird jetzt nach deinem Passwort fragen..."
    sudo apt-get update
    sudo apt-get install -y "${required_pkgs[@]}"
  else
    echo "Alle benötigten apt-Pakete sind bereits installiert."
  fi

  mkdir -p "$(dirname "$QUICKEMU_GIT_DIR")"
  if [[ -d "$QUICKEMU_GIT_DIR/.git" ]]; then
    echo "Aktualisiere Upstream-quickemu in $QUICKEMU_GIT_DIR ..."
    git -C "$QUICKEMU_GIT_DIR" pull --ff-only
  elif [[ -e "$QUICKEMU_GIT_DIR" ]]; then
    die "$QUICKEMU_GIT_DIR existiert bereits, ist aber kein Git-Repository."
  else
    echo "Klone Upstream-quickemu nach $QUICKEMU_GIT_DIR ..."
    git clone https://github.com/quickemu-project/quickemu "$QUICKEMU_GIT_DIR"
  fi

  if [[ "$kvm_ok" -eq 0 ]]; then
    echo "" >&2
    echo "Pakete und quickemu sind bereit, aber /dev/kvm ist noch nicht beschreibbar." >&2
    echo "Bitte 'sudo usermod -aG kvm $current_user' ausführen und neu anmelden." >&2
    exit 1
  fi

  echo "Host-Setup erfolgreich abgeschlossen."
}

cmd_create() {
  if [[ $# -ne 0 ]]; then
    echo "Fehler: 'create' erwartet keine weiteren Argumente." >&2
    usage >&2
    exit 2
  fi

  mkdir -p "$VM_DIR"
  ensure_ssh_key

  if [[ -f "$VM_CONF" ]]; then
    echo "$VM_CONF existiert bereits – überspringe quickget-Download."
  else
    local quickget_bin=""
    quickget_bin="$(find_quickget)"
    echo "Lade Windows 11 über $quickget_bin in $VM_DIR herunter..."
    local quickget_rc=0
    (
      cd "$VM_DIR"
      "$quickget_bin" windows 11
    ) || quickget_rc=$?
    [[ -f "$VM_CONF" ]] || die "quickget hat $VM_CONF nicht erzeugt (Exit-Code $quickget_rc)."
  fi

  ensure_virtio_iso

  set_conf_kv "$VM_CONF" "cpu_cores" "$VM_CPUS"
  set_conf_kv "$VM_CONF" "ram" "$VM_RAM"
  set_conf_kv "$VM_CONF" "disk_size" "$VM_DISK"
  echo "Konfiguration in $VM_CONF aktualisiert (cpu_cores=$VM_CPUS, ram=$VM_RAM, disk_size=$VM_DISK)."

  if ! check_windows_iso; then
    return 0
  fi

  cat <<EOF

Nächste Schritte:
  1. VM starten:
       $0 start
  2. Die Windows-11-Installation läuft unbeaufsichtigt (~20–40 Minuten,
     mehrere automatische Neustarts), bis der Desktop erscheint
     (Benutzer: Quickemu, Passwort: quickemu).
  3. Danach Gast-Umgebung vorbereiten:
       $0 bootstrap
EOF
}

cmd_start() {
  local display_mode="sdl"
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --headless)
        display_mode="none"
        shift
        ;;
      *)
        echo "Fehler: Unbekannte Option für 'start': $1" >&2
        usage >&2
        exit 2
        ;;
    esac
  done

  [[ -f "$VM_CONF" ]] || die "VM-Konfiguration $VM_CONF fehlt. Bitte zuerst '$0 create' ausführen."

  local existing_pid=""
  if existing_pid="$(vm_pid)"; then
    echo "VM läuft bereits (PID $existing_pid)."
    exit 0
  fi

  ensure_virtio_iso
  if ! check_windows_iso >&2; then
    exit 1
  fi

  if [[ ! -w /dev/kvm ]]; then
    local current_user="${USER:-$(id -un)}"
    die "/dev/kvm ist nicht beschreibbar (ggf. 'sudo usermod -aG kvm $current_user' + neu anmelden)."
  fi

  ensure_ssh_key
  local quickemu_bin=""
  quickemu_bin="$(find_quickemu)"

  echo "Starte Windows-11-VM (Anzeige: $display_mode, SSH-Port: $VM_SSH_PORT, Log: $VM_LOG)..."
  local bg_pid=""
  (
    cd "$VM_DIR"
    nohup "$quickemu_bin" --vm "windows-11.conf" --display "$display_mode" --ssh-port "$VM_SSH_PORT" >"$VM_LOG" 2>&1 </dev/null &
    printf '%s\n' "$!" > "$VM_DIR/.quickemu-launch.pid"
  )
  bg_pid="$(tr -d '[:space:]' < "$VM_DIR/.quickemu-launch.pid" 2>/dev/null || true)"
  rm -f -- "$VM_DIR/.quickemu-launch.pid"

  local i=0 started_pid=""
  for (( i = 0; i < 30; i++ )); do
    if started_pid="$(vm_pid)"; then
      echo "VM gestartet (PID $started_pid)."
      return 0
    fi
    if [[ -n "$bg_pid" ]] && ! kill -0 "$bg_pid" 2>/dev/null; then
      sleep 1
      if started_pid="$(vm_pid)"; then
        echo "VM gestartet (PID $started_pid)."
        return 0
      fi
      echo "quickemu hat sich vorzeitig beendet. Log ($VM_LOG):" >&2
      cat "$VM_LOG" >&2 || true
      exit 1
    fi
    sleep 0.5
  done

  if started_pid="$(vm_pid)"; then
    echo "VM gestartet (PID $started_pid)."
    return 0
  fi

  echo "VM-Start konnte innerhalb der Wartezeit nicht bestätigt werden. Bitte Log prüfen: $VM_LOG" >&2
  exit 1
}

cmd_stop() {
  if [[ $# -ne 0 ]]; then
    echo "Fehler: 'stop' erwartet keine weiteren Argumente." >&2
    usage >&2
    exit 2
  fi

  local pid=""
  if ! pid="$(vm_pid)"; then
    echo "VM läuft nicht."
    return 0
  fi

  if ssh_can_connect; then
    echo "Fahre Windows sauber per SSH herunter (warte bis zu 120 s)..."
    ssh "${SSH_BATCH_ARGS[@]}" -o ConnectTimeout=5 "${VM_USER}@127.0.0.1" "shutdown /s /t 0" >/dev/null 2>&1 || true
    local elapsed=0
    while (( elapsed < 120 )); do
      if ! vm_pid >/dev/null; then
        echo "VM wurde sauber heruntergefahren."
        return 0
      fi
      sleep 2
      elapsed=$(( elapsed + 2 ))
    done
    echo "Zeitüberschreitung beim sauberen Herunterfahren – erzwinge Stopp über quickemu --kill ..."
  else
    echo "SSH nicht erreichbar – beende VM über quickemu --kill ..."
  fi

  local quickemu_bin=""
  quickemu_bin="$(find_quickemu)"
  (
    cd "$VM_DIR"
    "$quickemu_bin" --vm "windows-11.conf" --kill
  )
  echo "VM gestoppt."
}

cmd_status() {
  if [[ $# -ne 0 ]]; then
    echo "Fehler: 'status' erwartet keine weiteren Argumente." >&2
    usage >&2
    exit 2
  fi

  echo "VM-Verzeichnis: $VM_DIR"
  if [[ ! -f "$VM_CONF" ]]; then
    echo "VM-Konfiguration: fehlt ($VM_CONF)"
    echo "VM-Status: nicht angelegt"
    echo "SSH-Status: nicht erreichbar"
    return 0
  fi

  local pid=""
  if pid="$(vm_pid)"; then
    echo "VM-Status: läuft (PID $pid)"
  else
    echo "VM-Status: gestoppt"
    echo "SSH-Status: nicht erreichbar (Port $VM_SSH_PORT)"
    return 0
  fi

  local ver_out=""
  if [[ -f "$SSH_KEY" ]] && ver_out="$(ssh "${SSH_BATCH_ARGS[@]}" -o ConnectTimeout=5 "${VM_USER}@127.0.0.1" "ver" 2>/dev/null)"; then
    ver_out="$(printf '%s' "$ver_out" | tr -d '\r' | sed '/^[[:space:]]*$/d' | head -n 1)"
    echo "SSH-Status: erreichbar (${VM_USER}@127.0.0.1:${VM_SSH_PORT}) – ${ver_out}"
  else
    echo "SSH-Status: nicht erreichbar (Port $VM_SSH_PORT)"
  fi
}

cmd_bootstrap() {
  if [[ $# -ne 0 ]]; then
    echo "Fehler: 'bootstrap' erwartet keine weiteren Argumente." >&2
    usage >&2
    exit 2
  fi

  local bootstrap_src="$SCRIPT_DIR/bootstrap.ps1"
  [[ -f "$bootstrap_src" ]] || die "Gast-Script nicht gefunden: $bootstrap_src"

  ensure_ssh_key

  if ! vm_pid >/dev/null; then
    echo "HINWEIS: Die VM scheint aktuell nicht zu laufen. Starte sie ggf. mit '$0 start'." >&2
  fi

  local ssh_worked_before=0
  if ssh_can_connect; then
    ssh_worked_before=1
  fi

  CLEANUP_TMP_DIR="$(mktemp -d)"
  cp "$SSH_KEY.pub" "$CLEANUP_TMP_DIR/authorized_key.pub"

  local base_url_ps=""
  base_url_ps="$(ps_quote "http://10.0.2.2:${VM_HTTP_PORT}")"
  {
    printf '$BaseUrl = %s\r\n' "$base_url_ps"
    cat "$bootstrap_src"
  } > "$CLEANUP_TMP_DIR/bootstrap.ps1"

  local http_log="$CLEANUP_TMP_DIR/http.log"
  python3 -m http.server "$VM_HTTP_PORT" --bind 127.0.0.1 --directory "$CLEANUP_TMP_DIR" >"$http_log" 2>&1 </dev/null &
  CLEANUP_HTTP_PID="$!"
  sleep 1
  if ! kill -0 "$CLEANUP_HTTP_PID" 2>/dev/null; then
    cat "$http_log" >&2 || true
    die "HTTP-Server auf 127.0.0.1:${VM_HTTP_PORT} konnte nicht gestartet werden (Port belegt? LOKINGUAL_VM_HTTP_PORT setzen)."
  fi

  cat <<EOF
========================================================================
Bootstrap-HTTP-Server läuft auf 127.0.0.1:${VM_HTTP_PORT}.

Bitte in der Windows-VM eine **Administrator-PowerShell** öffnen
(Startmenü -> Rechtsklick auf PowerShell/Terminal -> Als Administrator
ausführen) und folgende Zeile einfügen:

  irm http://10.0.2.2:${VM_HTTP_PORT}/bootstrap.ps1 | iex

Warte bis zu 30 Minuten (Prüfung alle 10 s), bis SSH mit Schlüssel klappt...
========================================================================
EOF

  if [[ "$ssh_worked_before" -eq 1 ]]; then
    echo "(Hinweis: SSH war bereits erreichbar; warte auf erneute Ausführung von bootstrap.ps1 ...)"
  fi

  local attempt=0
  for (( attempt = 1; attempt <= 180; attempt++ )); do
    sleep 10
    if [[ "$ssh_worked_before" -eq 1 ]]; then
      if ! grep -q "authorized_key.pub" "$http_log" 2>/dev/null; then
        continue
      fi
    fi
    if ssh_can_connect; then
      cleanup
      echo "Bootstrap erfolgreich: SSH-Zugriff mit Schlüssel funktioniert."
      return 0
    fi
  done

  die "Zeitüberschreitung (30 Minuten): SSH-Verbindung mit Schlüssel kam nicht zustande."
}

cmd_ssh() {
  ensure_ssh_key
  if [[ $# -eq 0 ]]; then
    exec ssh "${SSH_INTERACTIVE_ARGS[@]}" "${VM_USER}@127.0.0.1"
  else
    exec ssh "${SSH_INTERACTIVE_ARGS[@]}" "${VM_USER}@127.0.0.1" "$@"
  fi
}

# Copy the freshly built exes to C:\Users\<user>\Lokingual-latest, write VERSION.txt and keep a
# desktop shortcut pointing at it, so the VM always holds the newest build for manual testing.
install_latest_in_vm() {
  local source_desc="$1" commit="$2" subject="$3"
  local built_at=""
  built_at="$(date -Iseconds)"
  local ps_install_script=""
  ps_install_script="$(cat <<EOF
\$ErrorActionPreference = 'Stop'
\$src = Join-Path \$env:USERPROFILE 'lokingual\\dist\\windows'
\$dst = Join-Path \$env:USERPROFILE 'Lokingual-latest'
\$sourceDesc = $(ps_quote "$source_desc")
\$commit = $(ps_quote "$commit")
\$subject = $(ps_quote "$subject")
\$builtAt = $(ps_quote "$built_at")

# A running copy keeps its exe locked: stop instances started from the install folder.
Get-Process -Name Lokingual -ErrorAction SilentlyContinue |
    Where-Object { \$_.Path -and \$_.Path -like (\$dst + '\\*') } |
    Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Seconds 1

if (Test-Path -LiteralPath \$dst) {
    Get-ChildItem -LiteralPath \$dst -Force | Remove-Item -Recurse -Force
} else {
    New-Item -ItemType Directory -Path \$dst | Out-Null
}
foreach (\$name in @('Lokingual.exe', 'lokingual-cli.exe')) {
    Copy-Item -LiteralPath (Join-Path \$src \$name) -Destination \$dst
}

\$short = \$commit.Substring(0, [Math]::Min(10, \$commit.Length))
\$lines = @(
    "Quelle:    \$sourceDesc",
    "Commit:    \$commit",
    "Betreff:   \$subject",
    "Gebaut am: \$builtAt"
)
[System.IO.File]::WriteAllLines((Join-Path \$dst 'VERSION.txt'), [string[]]\$lines, (New-Object System.Text.UTF8Encoding(\$true)))

\$desktop = [Environment]::GetFolderPath('Desktop')
\$shell = New-Object -ComObject WScript.Shell
\$lnk = \$shell.CreateShortcut((Join-Path \$desktop 'Lokingual (latest).lnk'))
\$lnk.TargetPath = Join-Path \$dst 'Lokingual.exe'
\$lnk.WorkingDirectory = \$dst
\$lnk.Description = "\$short \$subject"
\$lnk.Save()

Write-Output "In der VM installiert: \$dst (Commit \$short)"
EOF
)"
  local encoded=""
  encoded="$(encode_ps "$ps_install_script")"
  ssh "${SSH_BATCH_ARGS[@]}" "${VM_USER}@127.0.0.1" \
    "powershell.exe -NoProfile -ExecutionPolicy Bypass -EncodedCommand ${encoded}" \
    || die "Installation nach C:\\Users\\${VM_USER}\\Lokingual-latest fehlgeschlagen."
}

cmd_build() {
  local ref="" label=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --ref)
        [[ $# -ge 2 && -n "$2" ]] || { echo "Fehler: --ref braucht eine Git-Revision." >&2; exit 2; }
        ref="$2"
        shift 2
        ;;
      --label)
        [[ $# -ge 2 && -n "$2" ]] || { echo "Fehler: --label braucht einen Namen." >&2; exit 2; }
        label="$2"
        shift 2
        ;;
      --)
        shift
        break
        ;;
      *)
        echo "Fehler: Unbekannte Option für 'build': $1" >&2
        usage >&2
        exit 2
        ;;
    esac
  done

  local commit="" subject="" source_desc=""
  if [[ -n "$ref" ]]; then
    commit="$(git -C "$REPO_ROOT" rev-parse --verify --quiet "${ref}^{commit}")" \
      || die "Git-Revision nicht gefunden: $ref"
    source_desc="${label:-$ref}"
  else
    commit="$(git -C "$REPO_ROOT" rev-parse HEAD)"
    source_desc="Arbeitsbaum ($(git -C "$REPO_ROOT" rev-parse --abbrev-ref HEAD))"
    if [[ -n "$(git -C "$REPO_ROOT" status --porcelain)" ]]; then
      source_desc+=" + lokale Änderungen"
    fi
  fi
  subject="$(git -C "$REPO_ROOT" log -1 --format=%s "$commit")"

  ensure_ssh_key
  if ! ssh_can_connect; then
    die "SSH zur VM ist nicht erreichbar. Läuft die VM ('$0 start') und wurde '$0 bootstrap' ausgeführt?"
  fi

  CLEANUP_TMP_DIR="$(mktemp -d)"
  local file_list="$CLEANUP_TMP_DIR/files.list"
  local src_tar="$CLEANUP_TMP_DIR/lokingual-src.tar"
  : > "$file_list"

  if [[ -n "$ref" ]]; then
    git -C "$REPO_ROOT" archive --format=tar -o "$src_tar" "$commit"
  else
    local rel_path=""
    while IFS= read -r -d '' rel_path; do
      if [[ -e "$REPO_ROOT/$rel_path" || -L "$REPO_ROOT/$rel_path" ]]; then
        printf '%s\0' "$rel_path" >> "$file_list"
      fi
    done < <(git -C "$REPO_ROOT" ls-files -co --exclude-standard -z)
    tar -C "$REPO_ROOT" --null -T "$file_list" -cf "$src_tar"
  fi

  echo "Quelle: $source_desc, Commit ${commit:0:10} – $subject"
  echo "Kopiere Quellstand in die VM (C:/Users/${VM_USER}/lokingual-src.tar)..."
  scp "${SCP_BATCH_ARGS[@]}" "$src_tar" "${VM_USER}@127.0.0.1:C:/Users/${VM_USER}/lokingual-src.tar"

  local vm_user_ps="" ps_args_str=""
  vm_user_ps="$(ps_quote "$VM_USER")"
  ps_args_str="$(format_ps_build_args "$@")"

  local ps_build_script=""
  ps_build_script="$(cat <<EOF
\$ErrorActionPreference = 'Stop'
\$vmUser = ${vm_user_ps}
\$userHome = "C:\\Users\\\$vmUser"
\$localBin = Join-Path \$userHome '.local\\bin'
if ((Test-Path -LiteralPath \$localBin) -and (\$env:Path -notlike "*\$localBin*")) {
    \$env:Path = "\$localBin;\$env:Path"
}
\$srcTar = Join-Path \$userHome 'lokingual-src.tar'
\$repoDir = Join-Path \$userHome 'lokingual'
\$venvInRepo = Join-Path \$repoDir '.venv-win'
\$venvCache = Join-Path \$userHome 'lokingual-venv'

if (Test-Path -LiteralPath \$venvInRepo) {
    if (Test-Path -LiteralPath \$venvCache) {
        Remove-Item -LiteralPath \$venvCache -Recurse -Force
    }
    Move-Item -LiteralPath \$venvInRepo -Destination \$venvCache
}

if (Test-Path -LiteralPath \$repoDir) {
    Remove-Item -LiteralPath \$repoDir -Recurse -Force
}
New-Item -ItemType Directory -Path \$repoDir -Force | Out-Null

& "\$env:SystemRoot\\System32\\tar.exe" -xf \$srcTar -C \$repoDir
if (\$LASTEXITCODE -ne 0) {
    throw "tar -xf fehlgeschlagen (Exit-Code \$LASTEXITCODE)."
}
Remove-Item -LiteralPath \$srcTar -Force -ErrorAction SilentlyContinue

if (Test-Path -LiteralPath \$venvCache) {
    Move-Item -LiteralPath \$venvCache -Destination \$venvInRepo
}

\$buildScript = Join-Path \$repoDir 'packaging\\windows\\build.ps1'
if (-not (Test-Path -LiteralPath \$buildScript)) {
    Write-Error "Build-Script nicht gefunden: \$buildScript"
    exit 1
}

\$buildExit = 0
\$global:LASTEXITCODE = 0
Push-Location -LiteralPath \$repoDir
try {
    & .\\packaging\\windows\\build.ps1${ps_args_str}
    if (\$null -ne \$LASTEXITCODE -and \$LASTEXITCODE -ne 0) {
        \$buildExit = [int]\$LASTEXITCODE
    } elseif (-not \$?) {
        \$buildExit = 1
    }
} catch {
    Write-Error \$_
    if (\$null -ne \$LASTEXITCODE -and \$LASTEXITCODE -ne 0) {
        \$buildExit = [int]\$LASTEXITCODE
    } else {
        \$buildExit = 1
    }
} finally {
    Pop-Location
}
exit \$buildExit
EOF
)"

  local encoded_build=""
  encoded_build="$(encode_ps "$ps_build_script")"

  echo "Starte Windows-Build in der VM..."
  local build_rc=0
  local remote_build_cmd="powershell.exe -NoProfile -ExecutionPolicy Bypass -EncodedCommand ${encoded_build}"
  ssh "${SSH_BATCH_ARGS[@]}" "${VM_USER}@127.0.0.1" "$remote_build_cmd" || build_rc=$?
  if [[ "$build_rc" -ne 0 ]]; then
    echo "Build in der VM fehlgeschlagen (Exit-Code $build_rc)." >&2
    exit "$build_rc"
  fi

  install_latest_in_vm "$source_desc" "$commit" "$subject"

  local ps_list_script=""
  ps_list_script="$(cat <<EOF
\$ErrorActionPreference = 'Stop'
\$vmUser = ${vm_user_ps}
\$repoDir = "C:\\Users\\\$vmUser\\lokingual"
\$items = @()
\$winDist = Join-Path \$repoDir 'dist\\windows'
if (Test-Path -LiteralPath \$winDist) {
    \$items += Get-ChildItem -Path (Join-Path \$winDist '*.exe') -File
}
\$rootDist = Join-Path \$repoDir 'dist'
if (Test-Path -LiteralPath \$rootDist) {
    \$items += Get-ChildItem -Path (Join-Path \$rootDist '*.zip') -File
}
foreach (\$item in \$items) {
    \$rel = \$item.FullName.Substring(\$repoDir.Length + 1).Replace('\\', '/')
    Write-Output \$rel
}
EOF
)"

  local encoded_list=""
  encoded_list="$(encode_ps "$ps_list_script")"
  local remote_list_cmd="powershell.exe -NoProfile -ExecutionPolicy Bypass -EncodedCommand ${encoded_list}"
  local raw_artifacts=""
  raw_artifacts="$(ssh "${SSH_BATCH_ARGS[@]}" "${VM_USER}@127.0.0.1" "$remote_list_cmd")"

  local -a rel_artifacts=()
  local line=""
  while IFS= read -r line; do
    line="${line%$'\r'}"
    if [[ -n "$line" ]]; then
      rel_artifacts+=("$line")
    fi
  done <<< "$raw_artifacts"

  if [[ "${#rel_artifacts[@]}" -eq 0 ]]; then
    die "Keine Build-Artefakte (dist/windows/*.exe oder dist/*.zip) in der VM gefunden."
  fi

  local host_dist_dir="$REPO_ROOT/dist/windows"
  mkdir -p "$host_dist_dir"

  local -a remote_specs=()
  local rel=""
  for rel in "${rel_artifacts[@]}"; do
    remote_specs+=("${VM_USER}@127.0.0.1:C:/Users/${VM_USER}/lokingual/${rel}")
  done

  echo "Hole Build-Artefakte nach $host_dist_dir ..."
  scp "${SCP_BATCH_ARGS[@]}" "${remote_specs[@]}" "$host_dist_dir/"

  echo "Geholte Dateien:"
  local base_name=""
  for rel in "${rel_artifacts[@]}"; do
    base_name="$(basename "$rel")"
    printf '%s\n' "$host_dist_dir/$base_name"
  done

  exit "$build_rc"
}

cmd_gui() {
  if [[ $# -ne 0 ]]; then
    echo "Fehler: 'gui' erwartet keine weiteren Argumente." >&2
    usage >&2
    exit 2
  fi

  ensure_ssh_key
  if ! ssh_can_connect; then
    die "SSH zur VM ist nicht erreichbar. Läuft die VM ('$0 start') und wurde '$0 bootstrap' ausgeführt?"
  fi

  local vm_user_ps=""
  vm_user_ps="$(ps_quote "$VM_USER")"
  local ps_gui_script=""
  ps_gui_script="$(cat <<EOF
\$ErrorActionPreference = 'Stop'
\$vmUser = ${vm_user_ps}
\$exePath = "C:\\Users\\\$vmUser\\Lokingual-latest\\Lokingual.exe"
if (-not (Test-Path -LiteralPath \$exePath)) {
    Write-Error "Lokingual.exe nicht gefunden unter \$exePath. Bitte zuerst 'winvm.sh build' ausfuehren."
    exit 1
}
\$quotedExe = '\\' + '"' + \$exePath + '\\' + '"'
& schtasks.exe /create /tn LokingualGui /tr \$quotedExe /sc once /st 00:00 /it /ru \$vmUser /f
if (\$LASTEXITCODE -ne 0) {
    exit \$LASTEXITCODE
}
& schtasks.exe /run /tn LokingualGui
if (\$LASTEXITCODE -ne 0) {
    exit \$LASTEXITCODE
}
EOF
)"

  local encoded_gui=""
  encoded_gui="$(encode_ps "$ps_gui_script")"
  local remote_gui_cmd="powershell.exe -NoProfile -ExecutionPolicy Bypass -EncodedCommand ${encoded_gui}"
  ssh "${SSH_BATCH_ARGS[@]}" "${VM_USER}@127.0.0.1" "$remote_gui_cmd"
  echo "Lokingual.exe wurde in der interaktiven Sitzung von '$VM_USER' gestartet."
}

log_ts() {
  printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"
}

# Build every new commit of a branch and install it in the VM (see install_latest_in_vm).
cmd_watch() {
  local ref="main" interval=60
  local -a build_args=(-SkipTests)
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --ref)
        [[ $# -ge 2 && -n "$2" ]] || { echo "Fehler: --ref braucht einen Branch." >&2; exit 2; }
        ref="$2"; shift 2 ;;
      --interval)
        [[ $# -ge 2 && "$2" =~ ^[0-9]+$ && "$2" -ge 10 ]] || { echo "Fehler: --interval braucht Sekunden (>= 10)." >&2; exit 2; }
        interval="$2"; shift 2 ;;
      --)
        shift; build_args=("$@"); break ;;
      *)
        echo "Fehler: Unbekannte Option für 'watch': $1" >&2
        usage >&2
        exit 2 ;;
    esac
  done

  local remote=""
  if git -C "$REPO_ROOT" show-ref --verify --quiet "refs/remotes/$ref"; then
    remote="${ref%%/*}"
  fi
  mkdir -p "$VM_DIR"
  local safe="${ref//\//_}"
  local ok_file="$VM_DIR/last-built-$safe" failed_file="$VM_DIR/last-failed-$safe"
  local last_ok="" last_failed="" hash="" waiting_logged=0
  [[ -f "$ok_file" ]] && last_ok="$(<"$ok_file")"
  [[ -f "$failed_file" ]] && last_failed="$(<"$failed_file")"

  trap 'log_ts "Watch beendet."; exit 0' INT TERM
  log_ts "Watch auf '$ref' (alle ${interval} s, build.ps1-Argumente: ${build_args[*]:-keine}). Zuletzt gebaut: ${last_ok:0:10}"
  while true; do
    if [[ -n "$remote" ]]; then
      git -C "$REPO_ROOT" fetch --quiet "$remote" 2>/dev/null || true
    fi
    if ! hash="$(git -C "$REPO_ROOT" rev-parse --verify --quiet "${ref}^{commit}")"; then
      log_ts "Ref '$ref' nicht gefunden."
    elif [[ "$hash" != "$last_ok" && "$hash" != "$last_failed" ]]; then
      if ssh_can_connect; then
        waiting_logged=0
        log_ts "Neuer Commit ${hash:0:10} auf '$ref' – baue..."
        if "$SCRIPT_PATH" build --ref "$hash" --label "$ref" -- "${build_args[@]}"; then
          last_ok="$hash"; printf '%s\n' "$hash" > "$ok_file"
          log_ts "Fertig: ${hash:0:10} ist in der VM installiert."
        else
          last_failed="$hash"; printf '%s\n' "$hash" > "$failed_file"
          log_ts "Build von ${hash:0:10} fehlgeschlagen – nächster Versuch beim nächsten Commit."
        fi
      elif [[ "$waiting_logged" -eq 0 ]]; then
        log_ts "Neuer Commit ${hash:0:10}, aber die VM ist nicht erreichbar – warte."
        waiting_logged=1
      fi
    fi
    sleep "$interval"
  done
}

systemd_quote() {
  local s="$1"
  s="${s//\\/\\\\}"
  s="${s//\"/\\\"}"
  s="${s//%/%%}"
  printf '"%s"' "$s"
}

cmd_watch_service() {
  local action="${1:-}"
  [[ $# -gt 0 ]] && shift
  local unit_name="lokingual-winvm-watch.service"
  local unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
  local unit_file="$unit_dir/$unit_name"
  case "$action" in
    install)
      command -v systemctl >/dev/null 2>&1 || die "systemctl nicht gefunden."
      local exec_line="" arg="" var=""
      exec_line="$(systemd_quote "$SCRIPT_PATH") watch"
      for arg in "$@"; do
        exec_line+=" $(systemd_quote "$arg")"
      done
      mkdir -p "$unit_dir"
      {
        echo "[Unit]"
        echo "Description=Lokingual: build new commits in the Windows test VM"
        echo "After=network-online.target"
        echo ""
        echo "[Service]"
        echo "Type=simple"
        while IFS= read -r var; do
          echo "Environment=$(systemd_quote "$var=${!var}")"
        done < <(compgen -e | grep '^LOKINGUAL_VM_' || true)
        echo "ExecStart=$exec_line"
        echo "Restart=on-failure"
        echo "RestartSec=30"
        echo ""
        echo "[Install]"
        echo "WantedBy=default.target"
      } > "$unit_file"
      systemctl --user daemon-reload
      systemctl --user enable --now "$unit_name"
      echo "Dienst installiert und gestartet: $unit_file"
      echo "Log: journalctl --user -u lokingual-winvm-watch -f"
      ;;
    uninstall)
      systemctl --user disable --now "$unit_name" 2>/dev/null || true
      rm -f -- "$unit_file"
      systemctl --user daemon-reload
      echo "Dienst entfernt."
      ;;
    status)
      systemctl --user status "$unit_name" --no-pager || true
      ;;
    *)
      echo "Fehler: 'watch-service' erwartet install|uninstall|status." >&2
      exit 2
      ;;
  esac
}

main() {
  if [[ $# -eq 0 ]]; then
    usage >&2
    exit 2
  fi

  local subcmd="$1"
  shift

  case "$subcmd" in
    --help|-h|help)
      usage
      exit 0
      ;;
    setup)
      validate_settings
      cmd_setup "$@"
      ;;
    create)
      validate_settings
      cmd_create "$@"
      ;;
    start)
      validate_settings
      cmd_start "$@"
      ;;
    stop)
      validate_settings
      cmd_stop "$@"
      ;;
    status)
      validate_settings
      cmd_status "$@"
      ;;
    bootstrap)
      validate_settings
      cmd_bootstrap "$@"
      ;;
    ssh)
      validate_settings
      cmd_ssh "$@"
      ;;
    build)
      validate_settings
      cmd_build "$@"
      ;;
    gui)
      validate_settings
      cmd_gui "$@"
      ;;
    watch)
      validate_settings
      cmd_watch "$@"
      ;;
    watch-service)
      validate_settings
      cmd_watch_service "$@"
      ;;
    *)
      printf 'Fehler: Unbekannter Unterbefehl: %s\n\n' "$subcmd" >&2
      usage >&2
      exit 2
      ;;
  esac
}

main "$@"
