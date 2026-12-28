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

## Privacy

The apps collect no personal data. See [PRIVACY.md](PRIVACY.md).
