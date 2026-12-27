#!/bin/bash
# Bunker Radio for a Mac: installs (or reinstalls) it in ~/BunkerRadio and starts it at login.
#
#     curl -fsSL https://raw.githubusercontent.com/ianrcaraballo-rgb/bunker-radio/main/install-mac.sh | bash
#
# Needs no administrator password. What it does:
#   - downloads the newest release from GitHub into ~/BunkerRadio (your settings there are kept)
#   - makes a Python environment there with the packages the radio needs (numpy, scipy, sounddevice, zeroconf)
#   - on an Apple-silicon Mac with macOS 26 or later, adds dsd-neo (the DMR decoder), which also brings the
#     RTL-SDR driver; on an older or Intel Mac the driver comes from Homebrew (brew install librtlsdr) and
#     DMR is not available
#   - starts it now and at every login (a launchd agent), and announces it to the phone apps (Bonjour)
#   - adds a Bunker Radio app to ~/Applications (Launchpad, Spotlight) that opens the console
# Then open http://localhost:8092 in a browser, or the Bunker Radio app on the phone.
# (Testing: BUNKER_SRC=<folder from deploy/make-release.sh> bash install-mac.sh installs from that folder.)
set -euo pipefail

REPO="${BUNKER_REPO:-ianrcaraballo-rgb/bunker-radio}"
DEST="$HOME/BunkerRadio"
DSD_VERSION="v2.14.1"
LABEL="com.bunkerradio"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

say() { printf '\n== %s\n' "$*"; }

say "Python"
if ! xcode-select -p > /dev/null 2>&1; then
    echo "macOS needs its Command Line Tools first (they bring Python)."
    xcode-select --install 2> /dev/null || true
    echo "A window has opened: click Install, wait for it to finish, then run this installer again."
    exit 1
fi
PY=""
# 3.10 or newer if there is one (MeshCore needs it); Apple's own 3.9 runs everything else
for min in 10 9; do
    for p in /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
        if [ -z "$PY" ] && [ -x "$p" ] && "$p" -c "import sys; sys.exit(sys.version_info < (3, $min))" 2> /dev/null; then PY="$p"; fi
    done
done
[ -n "$PY" ] || { echo "No Python 3.9 or newer found."; exit 1; }
echo "using $PY ($("$PY" --version))"

say "Downloading Bunker Radio from github.com/$REPO"
mkdir -p "$DEST"
"$PY" - "$REPO" "$DEST" << 'EOF'
import io, json, shutil, sys, urllib.request, zipfile
from pathlib import Path
import os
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
    with z.open(name) as src, open(out, "wb") as dst:
        shutil.copyfileobj(src, dst)
(dest / "release.json").write_text(json.dumps({"repo": repo, "commit": c["sha"], "date": c["commit"]["committer"]["date"][:10],
                                               "subject": c["commit"]["message"].splitlines()[0]}, indent=1))
print("release", c["sha"][:7], "-", c["commit"]["message"].splitlines()[0])
EOF

say "Python packages (a few minutes the first time)"
# a newer Python was installed since: start its packages afresh
if [ -x "$DEST/venv/bin/python" ] && "$PY" -c 'import sys; sys.exit(sys.version_info < (3, 10))' &&
   ! "$DEST/venv/bin/python" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2> /dev/null; then
    rm -rf "$DEST/venv"
fi
[ -x "$DEST/venv/bin/python" ] || "$PY" -m venv "$DEST/venv"
"$DEST/venv/bin/python" -m pip install -q --disable-pip-version-check --upgrade pip
"$DEST/venv/bin/python" -m pip install -q --disable-pip-version-check -r "$DEST/requirements.txt"

say "SDR driver and DMR decoder"
MAJOR="$(sw_vers -productVersion | cut -d. -f1)"
if [ "$(uname -m)" = "arm64" ] && [ "$MAJOR" -ge 26 ]; then
    if [ -x "$DEST/bin/dsd-neo/dsd-neo.sh" ] && grep -qx "$DSD_VERSION" "$DEST/bin/dsd-neo/.version" 2> /dev/null; then
        echo "dsd-neo $DSD_VERSION already here"
    else
        TMP="$(mktemp -d)"
        DMG="dsd-neo-macos-arm64-portable-$DSD_VERSION.dmg"
        curl -fL --progress-bar -o "$TMP/$DMG" "https://github.com/arancormonk/dsd-neo/releases/download/$DSD_VERSION/$DMG"
        hdiutil attach -nobrowse -readonly -mountpoint "$TMP/mnt" "$TMP/$DMG" > /dev/null
        rm -rf "$DEST/bin/dsd-neo"
        mkdir -p "$DEST/bin"
        cp -R "$TMP/mnt/dsd-neo-macos" "$DEST/bin/dsd-neo"
        hdiutil detach "$TMP/mnt" > /dev/null
        xattr -dr com.apple.quarantine "$DEST/bin/dsd-neo" 2> /dev/null || true
        echo "$DSD_VERSION" > "$DEST/bin/dsd-neo/.version"
        rm -rf "$TMP"
        echo "dsd-neo $DSD_VERSION installed"
    fi
elif [ -e /opt/homebrew/lib/librtlsdr.dylib ] || [ -e /usr/local/lib/librtlsdr.dylib ]; then
    echo "using Homebrew's RTL-SDR driver; DMR needs an Apple-silicon Mac with macOS 26 or later"
elif command -v brew > /dev/null; then
    brew install librtlsdr
    echo "DMR needs an Apple-silicon Mac with macOS 26 or later"
else
    echo "This Mac needs the RTL-SDR driver from Homebrew: install Homebrew (https://brew.sh),"
    echo "then run:  brew install librtlsdr   and run this installer again."
fi

say "Starting at login"
mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" << EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>$DEST/venv/bin/python</string><string>$DEST/launcher.py</string></array>
  <key>WorkingDirectory</key><string>$DEST</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ProcessType</key><string>Interactive</string>
  <key>StandardOutPath</key><string>/tmp/bunker-radio-launcher.log</string>
  <key>StandardErrorPath</key><string>/tmp/bunker-radio-launcher.log</string>
</dict>
</plist>
EOF
launchctl bootout "gui/$(id -u)/$LABEL" 2> /dev/null || true
pkill -f "$DEST/radio_web.py" 2> /dev/null || true
pkill -f "$DEST/radio.py" 2> /dev/null || true
pkill -f "$DEST/monitor.py" 2> /dev/null || true
sleep 1
launchctl bootstrap "gui/$(id -u)" "$PLIST"

say "Bunker Radio app (Applications, Launchpad, Spotlight)"
APP="$HOME/Applications/Bunker Radio.app"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cat > "$APP/Contents/Info.plist" << EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>Bunker Radio</string>
  <key>CFBundleDisplayName</key><string>Bunker Radio</string>
  <key>CFBundleIdentifier</key><string>$LABEL.launcher</string>
  <key>CFBundleExecutable</key><string>BunkerRadio</string>
  <key>CFBundleIconFile</key><string>AppIcon</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>LSUIElement</key><true/>
</dict>
</plist>
EOF
# opens the console; starts the radio first if it was stopped (launchctl bootout, a crash)
cat > "$APP/Contents/MacOS/BunkerRadio" << EOF
#!/bin/bash
if ! curl -s -m 1 -o /dev/null http://127.0.0.1:8092/; then
    launchctl kickstart "gui/\$(id -u)/$LABEL" 2> /dev/null || launchctl bootstrap "gui/\$(id -u)" "$PLIST"
    for _ in \$(seq 1 30); do curl -s -m 1 -o /dev/null http://127.0.0.1:8092/ && break; sleep 0.5; done
fi
# its own window, no tabs or address bar, where a Chromium browser is installed; else the default browser
for b in "Google Chrome" "Microsoft Edge" "Brave Browser" "Chromium"; do
    for d in /Applications "\$HOME/Applications"; do
        if [ -d "\$d/\$b.app" ]; then
            open -na "\$d/\$b.app" --args --app=http://localhost:8092/ --window-size=1280,960
            exit 0
        fi
    done
done
open "http://localhost:8092/"
EOF
chmod +x "$APP/Contents/MacOS/BunkerRadio"
if [ -f "$DEST/web/icon.png" ]; then
    SET="$(mktemp -d)/AppIcon.iconset"
    mkdir -p "$SET"
    for n in 16 32 128 256 512; do
        sips -z $n $n "$DEST/web/icon.png" --out "$SET/icon_${n}x${n}.png" > /dev/null
        sips -z $((n * 2)) $((n * 2)) "$DEST/web/icon.png" --out "$SET/icon_${n}x${n}@2x.png" > /dev/null
    done
    iconutil -c icns "$SET" -o "$APP/Contents/Resources/AppIcon.icns" || true
    rm -rf "$(dirname "$SET")"
fi
touch "$APP"
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$APP" 2> /dev/null || true
echo "added $APP (it opens in its own window when Chrome, Edge or Brave is installed)"

for _ in $(seq 1 20); do
    curl -s -o /dev/null http://127.0.0.1:8092/ && break
    sleep 1
done
say "Done"
echo "Bunker Radio is running: open the Bunker Radio app (in Applications and Launchpad), or"
echo "http://localhost:8092 in a browser, or the Bunker Radio app on a phone on this network. Plug in the RTL-SDR dongle if it isn't already."
echo "If macOS asks whether Python may find devices on the local network or accept incoming"
echo "connections, click Allow: the phone apps need it."
open -a "$APP" 2> /dev/null || open "http://localhost:8092/" 2> /dev/null || true
