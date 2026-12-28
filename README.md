# Bunker Radio

A scanner radio for an RTL-SDR dongle, run from a Mac, a Windows PC or a Linux machine (a Raspberry Pi too) and used from a browser or the
Bunker Radio phone app: CB, GMRS/FRS, MURS and NOAA weather presets built in, every band from
500 kHz to 1.7 GHz, AM/FM/SSB/WFM, DMR and NXDN digital voice and texts, a second dongle as a
dual-band monitor, and an aircraft radar (ADS-B, from the internet).

You need an RTL-SDR dongle (RTL-SDR Blog V3/V4 or similar) and an antenna.

## Install on a Mac

Apple-silicon Mac with macOS 26 or later for everything (an older or Intel Mac works without DMR, and
needs [Homebrew](https://brew.sh) for the dongle driver). Open **Terminal** and paste:

```bash
curl -fsSL https://raw.githubusercontent.com/ianrcaraballo-rgb/bunker-radio/main/install-mac.sh | bash
```

It needs no administrator password, installs into your home folder (`~/BunkerRadio`) and starts with
every login. When macOS asks whether Python may find devices on your local network or accept incoming
connections, click **Allow** (the phone app needs it).

## Install on Windows

Windows 10 or 11, 64-bit. Open **PowerShell** (Start menu, type PowerShell) and paste:

```powershell
irm https://raw.githubusercontent.com/ianrcaraballo-rgb/bunker-radio/main/install-windows.ps1 | iex
```

It installs Python if needed (from Microsoft's winget), installs into your user folder
(`%LOCALAPPDATA%\BunkerRadio`) and starts with every sign-in. When Windows Firewall asks, allow
**Private networks** (the phone app needs it).

**The dongle driver, once:** Windows needs the WinUSB driver for the dongle. The installer downloads
Zadig and opens it: plug in the dongle, choose *Options > List All Devices*, pick **Bulk-In, Interface
(Interface 0)**, make sure WinUSB is selected and click **Replace Driver** (or Install Driver).

## Install on Linux

A 64-bit PC or Raspberry Pi with Ubuntu, Debian, Mint, Raspberry Pi OS or Fedora. Open a terminal and
paste (from your own account, not with sudo):

```bash
curl -fsSL https://raw.githubusercontent.com/ianrcaraballo-rgb/bunker-radio/main/install-linux.sh | bash
```

If `curl` is missing: `sudo apt install curl`. It installs into your home folder (`~/BunkerRadio`) and
starts with every login, or with the machine if it has no desktop. It asks for your password once, to add
missing packages and to let your account use the dongle and serial ports. On a 32-bit system everything
but DMR works. If the firewall is on, the installer prints the command that lets the phone app in.

## Using it

- **On the computer:** open the **Bunker Radio** app (Mac: Applications or Launchpad; Linux: the
  applications menu), or
  <http://localhost:8092> in a browser.
- **On the phone:** install the Bunker Radio app, be on the same Wi-Fi, and it finds the computer by
  itself (or type the computer's address).
- **Mesh radio:** plug in a LoRa node with MeshCore USB companion firmware and open the **MESH** tab:
  chats, nodes, map and the node's settings. On a Mac this needs Python 3.10 or newer (the one Apple
  includes is 3.9): install it from [python.org](https://www.python.org/downloads/), then run the installer again.
  On Linux it needs Python 3.10 too, and one restart of the computer after installing.
- **Mesh bot:** in **MESH > TOOLS > BOT & ALERTS**, add the people whose nodes may ask your bunker by direct message, and
  choose what each of them, and each private channel, may send: `wx`, `power`, `grid`, `status`, `ping`. People (never a
  channel) can also be allowed to work the bunker: `radio on`, `tune gmrs 1`, `tune 146.52`, `monitor on`, `screen off`,
  `cal`, `dmr`. The same place sends them alerts: grid down, battery low, traffic heard on a frequency, DMR texts
  received. It's all off until you choose it; power and grid need a source set up in **Settings**.
- **First start:** it finds your location from your internet address; change it in
  **Settings > LOCATION**. The aircraft radar map is drawn for that place in a minute or two.
- **Updates:** **Settings > UPDATES** checks this page for a newer version and installs it.

## Uninstall

- **Mac:** `launchctl bootout gui/$(id -u)/com.bunkerradio; rm -rf ~/BunkerRadio ~/Library/LaunchAgents/com.bunkerradio.plist`
- **Windows:** delete the *Bunker Radio* shortcut from the Startup folder (`shell:startup`) and the
  folder `%LOCALAPPDATA%\BunkerRadio`.
- **Linux:** `systemctl --user disable --now bunkerradio; rm -rf ~/BunkerRadio ~/.config/systemd/user/bunkerradio.service ~/.local/share/applications/bunker-radio.desktop`,
  and `sudo rm /etc/udev/rules.d/70-bunker-radio.rules /etc/modprobe.d/bunker-radio.conf`

## Replacing the older Linux version

The first Linux version (the full-screen console in `~/bunker-radio`) can't run beside this one. This one
has no full-screen console at startup, Stream Deck support, Wi-Fi setup hotspot or local ADS-B receiver:
if you use those, keep the old one. To change over, paste these in a terminal from your own account, one
block at a time.

1. Stop the old version and take it out of startup:

   ```bash
   for u in bunker-radio bunker-radio-web bunker-monitor bunker-deck; do systemctl --user disable --now $u; done
   rm -rf ~/.config/systemd/user/bunker-{radio,radio-web,monitor,deck}.service{,.d}
   rm -f ~/.config/autostart/bunker-radio-console.desktop ~/.local/share/applications/bunker-radio-{console,face,close}.desktop
   systemctl --user daemon-reload
   ```

2. Remove its system part (asks for your password; one of these services holds on to the dongle):

   ```bash
   for u in rtl_tcp bunker-adsb; do sudo systemctl disable --now $u; done
   sudo rm -f /etc/systemd/system/{rtl_tcp,bunker-adsb}.service /etc/sudoers.d/bunker-{radio,adsb} /etc/avahi/services/bunker-radio.service
   sudo systemctl daemon-reload
   ```

3. Set its folder aside, as a backup:

   ```bash
   mv ~/bunker-radio ~/bunker-radio-old
   ```

4. Restart the computer, then [install the new version](#install-on-linux).

5. If you want your presets, tuning memory and DMR settings back:

   ```bash
   cp -r ~/bunker-radio-old/presets ~/BunkerRadio/
   for f in settings.json dmr.json dmr-messages.json; do [ ! -f ~/bunker-radio-old/$f ] || cp ~/bunker-radio-old/$f ~/BunkerRadio/; done
   systemctl --user restart bunkerradio
   ```

Two messages are normal: that a unit does not exist (that part was never installed), and a long one that
unit files have no installation config. MeshCore chats carry over by
themselves; set your location and the power, weather and calendar sources again in **Settings**. The old
version also turned on automatic sign-in and turned off the screen lock: change them back in the system's
settings if you like. Once all is well, delete `~/bunker-radio-old`; don't share it, it holds your DMR keys
and saved passwords.

## Privacy

The apps collect no personal data. See [PRIVACY.md](PRIVACY.md).
