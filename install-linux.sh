#!/bin/bash
# Bunker Radio for Linux: installs (or reinstalls) it in ~/BunkerRadio and starts it at login.
#
#     curl -fsSL https://raw.githubusercontent.com/ianrcaraballo-rgb/bunker-radio/main/install-linux.sh | bash
#
# For a PC or a Raspberry Pi with systemd: Ubuntu, Debian, Mint, Raspberry Pi OS (apt) or Fedora (dnf).
# Run it from your own account, not with sudo. It asks for your password for the system part only:
#   - the packages the radio needs (Python's venv, ALSA's aplay), if they are missing
#   - permission to use the dongle without being root (a udev rule), and keeping the TV driver off it
#   - your account in the group that may use serial ports, for a LoRa node (the MESH tab)
# The rest goes into your home folder:
#   - the newest release from GitHub in ~/BunkerRadio (your settings there are kept)
#   - a Python environment there with the packages the radio needs
#   - dsd-neo (the DMR decoder), which also brings the RTL-SDR driver
#   - a service of your account that runs it (systemd --user: bunkerradio), announced to the phone apps
#   - Bunker Radio in the applications menu, which opens the console
# Then open http://localhost:8092 in a browser, or the Bunker Radio app on the phone.
# (Testing: BUNKER_SRC=<folder from deploy/make-release.sh> bash install-linux.sh installs from that folder.)
set -euo pipefail

REPO="${BUNKER_REPO:-ianrcaraballo-rgb/bunker-radio}"
DEST="$HOME/BunkerRadio"
DSD_VERSION="v2.14.1"
DSD_SHA_x86_64="62d6eaf0e6ba36f85c9128d74201ff5659b76a6fa1652d8ceeed6983c6375168"
DSD_SHA_aarch64="e6e043f932db085a914382f512b02a443f72c5d9c58aac748810acb6244a9943"
UNITS="$HOME/.config/systemd/user"
RULES=/etc/udev/rules.d/70-bunker-radio.rules
BLACKLIST=/etc/modprobe.d/bunker-radio.conf

say() { printf '\n== %s\n' "$*"; }

main() {      # read whole before it runs: with curl | bash, a command could otherwise eat the rest of the script

[ "$(uname -s)" = Linux ] || { echo "This is the Linux installer."; exit 1; }
[ "$(id -u)" -ne 0 ] || { echo "Run it from your own account, without sudo (it asks when it needs to)."; exit 1; }
if [ -f "$UNITS/bunker-radio-web.service" ]; then
    echo "This machine already runs a bunker console (~/bunker-radio); the two can't share it."
    echo "It has its own updates, in Settings > UPDATES. To change over to this version, see"
    echo "\"Replacing the older Linux version\" on https://github.com/$REPO"
    exit 1
fi
if ! systemctl --user show-environment > /dev/null 2>&1; then
    echo "This needs systemd running for your account. Sign in to the machine itself, or over SSH, as you"
    echo "(not through su or sudo), and run it again."
    exit 1
fi

say "System part: packages and permissions"
NEED=()
have() { command -v "$1" > /dev/null; }
if have apt-get; then
    # ensurepip is what Debian and Ubuntu leave out of Python; without it no venv can be made
    python3 -c 'import ensurepip, venv' 2> /dev/null || NEED+=(python3 python3-venv)
    have aplay || NEED+=(alsa-utils)
    have curl || NEED+=(curl)
    # what the RTL-SDR driver and dsd-neo take from the system; a machine without a desktop may lack them
    for p in libusb-1.0-0 libxcb1 libgpg-error0; do dpkg -s $p > /dev/null 2>&1 || NEED+=("$p"); done
    # aplay's way to the desktop's sound, so the radio mixes with other programs
    if have pipewire; then dpkg -s pipewire-alsa > /dev/null 2>&1 || NEED+=(pipewire-alsa)
    elif have pulseaudio; then dpkg -s libasound2-plugins > /dev/null 2>&1 || NEED+=(libasound2-plugins); fi
    case "$(uname -m)" in x86_64|aarch64) ;; *) dpkg -s librtlsdr0 > /dev/null 2>&1 || NEED+=(librtlsdr0) ;; esac
    INSTALL="apt-get install -y"
elif have dnf; then
    python3 -c 'import ensurepip, venv' 2> /dev/null || NEED+=(python3 python3-pip)
    have aplay || NEED+=(alsa-utils)
    have curl || NEED+=(curl)
    for p in libusb1 libstdc++ libxcb libgpg-error; do rpm -q $p > /dev/null 2>&1 || NEED+=("$p"); done      # the driver's and the decoder's
    if have pipewire; then rpm -q pipewire-alsa > /dev/null 2>&1 || NEED+=(pipewire-alsa); fi
    INSTALL="dnf install -y"
else
    if ! python3 -c 'import ensurepip, venv' 2> /dev/null || ! have aplay || ! have curl; then
        echo "This installer knows apt and dnf. Here, install these yourself and run it again:"
        echo "  Python 3.9 or newer with venv and pip, alsa-utils (aplay), libusb 1.0, curl"
        exit 1
    fi
    INSTALL=""
fi
# the two USB ids RTL-SDR dongles use. 0666: any program of this computer may use it, at once, without signing in again
RULE='# RTL-SDR dongles, for Bunker Radio
SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ATTR{idVendor}=="0bda", ATTR{idProduct}=="2832", MODE="0666"
SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ATTR{idVendor}=="0bda", ATTR{idProduct}=="2838", MODE="0666"'
NOTV='# RTL-SDR dongles are for Bunker Radio, not for watching TV
blacklist dvb_usb_rtl28xxu
blacklist rtl2832_sdr
blacklist rtl2832'
SERIAL=""
for g in dialout uucp; do
    if [ -z "$SERIAL" ] && getent group $g > /dev/null; then SERIAL=$g; fi
done
JOIN=""
if [ -n "$SERIAL" ] && ! id -nG "$USER_NAME" | tr ' ' '\n' | grep -qx "$SERIAL"; then JOIN=$SERIAL; fi
if [ ${#NEED[@]} -gt 0 ] || [ "$(cat $RULES 2> /dev/null)" != "$RULE" ] ||
   [ "$(cat $BLACKLIST 2> /dev/null)" != "$NOTV" ] || [ -n "$JOIN" ]; then
    have sudo || { echo "The system part needs sudo, which isn't installed here."; exit 1; }
    echo "Your password may be asked for now, for:"
    [ ${#NEED[@]} -eq 0 ] || echo "  - installing: ${NEED[*]}"
    echo "  - permission to use the dongle${JOIN:+ and serial ports}"
    sudo -v || { echo "Nothing was installed."; exit 1; }
    if [ ${#NEED[@]} -gt 0 ]; then
        if have apt-get; then sudo apt-get update -q < /dev/null || echo "(the package list could not be fully refreshed; trying anyway)"; fi
        # shellcheck disable=SC2086
        sudo env DEBIAN_FRONTEND=noninteractive $INSTALL "${NEED[@]}" < /dev/null
    fi
    echo "$RULE" | sudo tee $RULES > /dev/null
    sudo mkdir -p /etc/modprobe.d
    echo "$NOTV" | sudo tee $BLACKLIST > /dev/null
    sudo udevadm control --reload-rules 2> /dev/null || true
    sudo udevadm trigger --subsystem-match=usb 2> /dev/null || true
    sudo modprobe -r dvb_usb_rtl28xxu 2> /dev/null || true      # it may hold a dongle that is plugged in now
    if [ -n "$JOIN" ]; then sudo usermod -aG "$JOIN" "$USER_NAME"; fi
else
    echo "already in place"
fi
# nobody signs in to a machine without a desktop (a Pi in a closet): start with the machine there
if [ "$(systemctl get-default 2> /dev/null)" = multi-user.target ] &&
   [ "$(loginctl show-user "$USER_NAME" -p Linger --value 2> /dev/null)" != yes ]; then
    sudo loginctl enable-linger "$USER_NAME" && echo "no desktop here: it will start with the machine, before anyone signs in"
fi
python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' || { echo "Python 3.9 or newer is needed; this is $(python3 --version)."; exit 1; }

say "Downloading Bunker Radio from github.com/$REPO"
mkdir -p "$DEST"
python3 - "$REPO" "$DEST" << 'EOF'
import io, json, os, shutil, sys, urllib.request, zipfile
from pathlib import Path
repo, dest = sys.argv[1], Path(sys.argv[2])
src = os.environ.get("BUNKER_SRC")     # testing: a release folder built by deploy/make-release.sh
if src:
    for f in Path(src).rglob("*"):
        if f.is_file() and ".git" not in f.relative_to(src).parts:
            out = dest / f.relative_to(src)
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, out)
    (dest / "release.json").write_text(json.dumps({"repo": repo, "commit": "local", "date": "", "subject": "local test"}, indent=1))
    print("copied from", src)
    sys.exit(0)
ua = {"User-Agent": "bunker-radio-installer/1"}
c = json.load(urllib.request.urlopen(urllib.request.Request(f"https://api.github.com/repos/{repo}/commits/main", headers=ua), timeout=30))
data = urllib.request.urlopen(urllib.request.Request(f"https://codeload.github.com/{repo}/zip/{c['sha']}", headers=ua), timeout=120).read()
z = zipfile.ZipFile(io.BytesIO(data))
top = z.namelist()[0].split("/")[0]
for name in z.namelist():
    rel = name[len(top) + 1:]
    if not rel or name.endswith("/"):
        continue
    out = dest / rel
    out.parent.mkdir(parents=True, exist_ok=True)
    with z.open(name) as f, open(out, "wb") as dst:
        shutil.copyfileobj(f, dst)
(dest / "release.json").write_text(json.dumps({"repo": repo, "commit": c["sha"], "date": c["commit"]["committer"]["date"][:10],
                                               "subject": c["commit"]["message"].splitlines()[0]}, indent=1))
print("release", c["sha"][:7], "-", c["commit"]["message"].splitlines()[0])
EOF

say "Python packages (a few minutes the first time)"
# a venv belongs to the Python it was made with: after a system upgrade, make it afresh
if [ -d "$DEST/venv" ] && [ "$("$DEST/venv/bin/python" -c 'import sys; print(sys.version_info[:2])' 2> /dev/null)" != \
                            "$(python3 -c 'import sys; print(sys.version_info[:2])')" ]; then
    rm -rf "$DEST/venv"
fi
"$DEST/venv/bin/python" -m pip --version > /dev/null 2>&1 || python3 -m venv --clear "$DEST/venv"
"$DEST/venv/bin/python" -m pip install -q --disable-pip-version-check --upgrade pip
"$DEST/venv/bin/python" -m pip install -q --disable-pip-version-check -r "$DEST/requirements.txt"

say "SDR driver and DMR decoder"
ARCH="$(uname -m)"
[ "$(getconf LONG_BIT)" = 64 ] || ARCH=32-bit        # a 64-bit kernel under a 32-bit system, as on some Pis
case "$ARCH" in x86_64) SHA=$DSD_SHA_x86_64 ;; aarch64) SHA=$DSD_SHA_aarch64 ;; *) SHA="" ;; esac
if [ -z "$SHA" ]; then
    echo "DMR needs a 64-bit PC or Raspberry Pi system; the rest works, with the system's RTL-SDR driver"
elif grep -qx "$DSD_VERSION" "$DEST/bin/dsd-neo/.version" 2> /dev/null; then
    echo "dsd-neo $DSD_VERSION already here"
else
    TMP="$(mktemp -d "$DEST/dsd-XXXXXX")"           # not /tmp: programs can't run from there on some systems
    trap 'rm -rf "$TMP"' EXIT
    IMG="dsd-neo-linux-$ARCH-portable-$DSD_VERSION.AppImage"
    curl -fL --progress-bar -o "$TMP/$IMG" "https://github.com/arancormonk/dsd-neo/releases/download/$DSD_VERSION/$IMG"
    echo "$SHA  $TMP/$IMG" | sha256sum -c --quiet - || { echo "dsd-neo's download is damaged: run this again"; exit 1; }
    chmod +x "$TMP/$IMG"
    (cd "$TMP" && "./$IMG" --appimage-extract > /dev/null < /dev/null)      # unpacked: no FUSE needed to run it
    printf '#!/bin/sh\nexec "$(dirname "$(readlink -f "$0")")/AppRun" "$@"\n' > "$TMP/squashfs-root/dsd-neo.sh"
    chmod +x "$TMP/squashfs-root/dsd-neo.sh"
    chmod 755 "$TMP/squashfs-root"
    echo "$DSD_VERSION" > "$TMP/squashfs-root/.version"
    mkdir -p "$DEST/bin"
    rm -rf "$DEST/bin/dsd-neo"
    mv "$TMP/squashfs-root" "$DEST/bin/dsd-neo"
    rm -rf "$TMP"
    trap - EXIT
    echo "dsd-neo $DSD_VERSION installed"
fi

if [ -n "$SHA" ]; then
    LACKS="$(ldd "$DEST"/bin/dsd-neo/usr/bin/dsd-neo "$DEST"/bin/dsd-neo/usr/lib/*.so* 2> /dev/null | awk '/not found/ {print $1}' | sort -u | tr '\n' ' ')"
    if [ -n "$LACKS" ] || ! "$DEST/bin/dsd-neo/dsd-neo.sh" -h > /dev/null 2>&1 < /dev/null; then
        echo "WARNING: the dongle's driver or DMR may not work here${LACKS:+: this system lacks $LACKS}"
    fi
fi

say "Starting at login"
mkdir -p "$UNITS"
cat > "$UNITS/bunkerradio.service" << EOF
[Unit]
Description=Bunker Radio (http://localhost:8092)
After=network.target sound.target pipewire.service pulseaudio.service

[Service]
ExecStart=%h/BunkerRadio/venv/bin/python -u %h/BunkerRadio/launcher.py
WorkingDirectory=%h/BunkerRadio
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable -q bunkerradio.service
systemctl --user restart bunkerradio.service

say "Bunker Radio in the applications menu"
mkdir -p "$DEST/bin" "$HOME/.local/share/applications"
# opens the console; starts the radio first if it was stopped
cat > "$DEST/bin/bunker-radio-open" << 'EOF'
#!/bin/bash
URL=http://localhost:8092/
up() { curl -s -m 1 -o /dev/null http://127.0.0.1:8092/; }
if ! up; then
    systemctl --user start bunkerradio.service
    for _ in $(seq 1 30); do up && break; sleep 0.5; done
fi
# its own window, no tabs or address bar, where a Chromium browser is installed; else the default browser
for b in google-chrome google-chrome-stable chromium chromium-browser microsoft-edge brave-browser; do
    if command -v "$b" > /dev/null; then exec "$b" --app=$URL --window-size=1280,960; fi
done
exec xdg-open $URL
EOF
chmod +x "$DEST/bin/bunker-radio-open"
cat > "$HOME/.local/share/applications/bunker-radio.desktop" << EOF
[Desktop Entry]
Type=Application
Name=Bunker Radio
Comment=Scanner radio console
Exec="$DEST/bin/bunker-radio-open"
Icon=$DEST/web/icon.png
Terminal=false
Categories=AudioVideo;HamRadio;
EOF
update-desktop-database "$HOME/.local/share/applications" 2> /dev/null || true
echo "added"

UP=""
for _ in $(seq 1 30); do
    if curl -s -m 2 -o /dev/null http://127.0.0.1:8092/; then UP=yes; break; fi
    sleep 1
done
if [ -z "$UP" ]; then
    say "Installed, but it isn't answering yet"
    echo "What it says:"
    tail -n 15 "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/bunker-web.log" 2> /dev/null || systemctl --user status --no-pager bunkerradio.service || true
    exit 1
fi
ADDR="$(hostname -I 2> /dev/null | tr ' ' '\n' | grep -m1 -E '^[0-9]+\.' || true)"
say "Done"
echo "Bunker Radio is running: open Bunker Radio in the applications menu, or http://localhost:8092 in a"
echo "browser, or the Bunker Radio app on a phone on this network${ADDR:+ (this computer is $ADDR)}."
echo "Plug in the RTL-SDR dongle if it isn't already; if it was and there is no signal, unplug it and plug it back in."
[ -z "$JOIN" ] || echo "For a LoRa node (the MESH tab), restart the computer once first."
if grep -qs '^ENABLED=yes' /etc/ufw/ufw.conf; then
    echo "This computer's firewall is on. To let the phone app in:  sudo ufw allow 8092/tcp"
elif systemctl is-active -q firewalld 2> /dev/null; then
    echo "If the phone app can't connect, open the port:  sudo firewall-cmd --permanent --add-port=8092/tcp && sudo firewall-cmd --reload"
fi
if [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
    ("$DEST/bin/bunker-radio-open" > /dev/null 2>&1 < /dev/null &)
fi
}

USER_NAME="$(id -un)"
main "$@"
