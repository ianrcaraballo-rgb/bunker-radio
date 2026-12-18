# Bunker Radio for Windows: installs (or reinstalls) it in %LOCALAPPDATA%\BunkerRadio and starts it at sign-in.
#
#     irm https://raw.githubusercontent.com/ianrcaraballo-rgb/bunker-radio/main/install-windows.ps1 | iex
#
# Needs no administrator rights. What it does:
#   - installs Python 3.12 for this user (winget) if there is none
#   - downloads the newest release from GitHub (your settings in the folder are kept)
#   - makes a Python environment there with the packages the radio needs
#   - adds dsd-neo (the DMR decoder), which also brings the RTL-SDR driver library
#   - downloads Zadig and opens it once, to put the WinUSB driver on the dongle
#   - starts it now and at every sign-in (a Startup-folder shortcut), and announces it to the phone apps
#   - adds Bunker Radio to the Start menu: the console in a window of its own (Chrome or Edge)
# Testing: $env:BUNKER_SRC = "<folder from deploy/make-release.sh>" installs from that folder.

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"          # Invoke-WebRequest is far faster without its progress bar
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$Repo = if ($env:BUNKER_REPO) { $env:BUNKER_REPO } else { "ianrcaraballo-rgb/bunker-radio" }
$Dest = Join-Path $env:LOCALAPPDATA "BunkerRadio"
$DsdVersion = "v2.14.1"
$ZadigUrl = "https://github.com/pbatard/libwdi/releases/download/v1.5.1/zadig-2.9.exe"
$Ua = @{ "User-Agent" = "bunker-radio-installer/1" }

function Say($t) { Write-Host ""; Write-Host "== $t" -ForegroundColor Yellow }

function Find-Python {
    $cands = @()
    $cmd = Get-Command py -ErrorAction SilentlyContinue
    if ($cmd) { $cands += , @($cmd.Source, "-3") }
    foreach ($v in "313", "312", "311", "310") {
        $p = Join-Path $env:LOCALAPPDATA "Programs\Python\Python$v\python.exe"
        if (Test-Path $p) { $cands += , @($p) }
    }
    $cmd = Get-Command python -ErrorAction SilentlyContinue      # not the Microsoft Store stub (WindowsApps)
    if ($cmd -and $cmd.Source -notlike "*WindowsApps*") { $cands += , @($cmd.Source) }
    foreach ($c in $cands) {
        $exe = $c[0]; $pre = @($c | Select-Object -Skip 1)
        try {
            $out = & $exe @pre -c "import sys; print(sys.executable if sys.version_info >= (3, 10) else '')" 2>$null
            if ($LASTEXITCODE -eq 0 -and $out) { return $out.Trim() }
        } catch { }
    }
    return $null
}

# ------------------------------------------------------------------ stop a running copy
Get-CimInstance Win32_Process -Filter "Name like 'python%'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like "*BunkerRadio*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

Say "Python"
$Py = Find-Python
if (-not $Py) {
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        Write-Host "Python 3.10 or newer is needed. Install it from https://www.python.org/downloads/ (tick 'Add python.exe to PATH'), then run this again."
        exit 1
    }
    winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
    $Py = Find-Python
    if (-not $Py) { Write-Host "Python was installed: close this window, open PowerShell again and run the installer again."; exit 1 }
}
Write-Host "using $Py"

Say "Downloading Bunker Radio from github.com/$Repo"
New-Item -ItemType Directory -Force -Path $Dest | Out-Null
$Tmp = Join-Path $env:TEMP ("bunker-radio-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
New-Item -ItemType Directory -Force -Path $Tmp | Out-Null
if ($env:BUNKER_SRC) {
    Get-ChildItem -Path $env:BUNKER_SRC -Force | Where-Object { $_.Name -ne ".git" } |
        Copy-Item -Destination $Dest -Recurse -Force
    @{ repo = $Repo; commit = "local"; date = ""; subject = "local test" } | ConvertTo-Json | Set-Content -Encoding ascii (Join-Path $Dest "release.json")
    Write-Host "copied from $env:BUNKER_SRC"
} else {
    $c = Invoke-RestMethod -Headers $Ua -Uri "https://api.github.com/repos/$Repo/commits/main"
    $zip = Join-Path $Tmp "release.zip"
    Invoke-WebRequest -UseBasicParsing -Headers $Ua -Uri "https://codeload.github.com/$Repo/zip/$($c.sha)" -OutFile $zip
    Expand-Archive -Path $zip -DestinationPath (Join-Path $Tmp "src") -Force
    $top = Get-ChildItem (Join-Path $Tmp "src") | Select-Object -First 1
    Get-ChildItem -Path $top.FullName -Force | Copy-Item -Destination $Dest -Recurse -Force
    $subject = ($c.commit.message -split "`n")[0]
    @{ repo = $Repo; commit = $c.sha; date = $c.commit.committer.date.Substring(0, 10); subject = $subject } |
        ConvertTo-Json | Set-Content -Encoding ascii (Join-Path $Dest "release.json")
    Write-Host "release $($c.sha.Substring(0, 7)) - $subject"
}

Say "Python packages (a few minutes the first time)"
$VPy = Join-Path $Dest "venv\Scripts\python.exe"
if (-not (Test-Path $VPy)) { & $Py -m venv (Join-Path $Dest "venv") }
& $VPy -m pip install -q --disable-pip-version-check --upgrade pip
& $VPy -m pip install -q --disable-pip-version-check -r (Join-Path $Dest "requirements.txt")
if ($LASTEXITCODE -ne 0) { Write-Host "pip could not install the packages"; exit 1 }

Say "SDR driver library and DMR decoder (dsd-neo $DsdVersion)"
$Dsd = Join-Path $Dest "bin\dsd-neo"
$VerFile = Join-Path $Dsd ".version"
if ((Test-Path (Join-Path $Dsd "dsd-neo.exe")) -and (Test-Path $VerFile) -and ((Get-Content $VerFile) -eq $DsdVersion)) {
    Write-Host "already here"
} else {
    $name = "dsd-neo-msvc-x86_64-native-$DsdVersion.zip"
    $zip = Join-Path $Tmp $name
    Invoke-WebRequest -UseBasicParsing -Headers $Ua -Uri "https://github.com/arancormonk/dsd-neo/releases/download/$DsdVersion/$name" -OutFile $zip
    Expand-Archive -Path $zip -DestinationPath (Join-Path $Tmp "dsd") -Force
    if (Test-Path $Dsd) { Remove-Item -Recurse -Force $Dsd }
    New-Item -ItemType Directory -Force -Path $Dsd | Out-Null
    Copy-Item -Path (Join-Path $Tmp "dsd\bin\*") -Destination $Dsd -Recurse -Force
    Set-Content -Path $VerFile -Value $DsdVersion
    Write-Host "installed"
}

Say "Starting at sign-in"
$VPyw = Join-Path $Dest "venv\Scripts\pythonw.exe"
$Startup = [Environment]::GetFolderPath("Startup")
$Lnk = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $Startup "Bunker Radio.lnk"))
$Lnk.TargetPath = $VPyw
$Lnk.Arguments = "`"$(Join-Path $Dest 'launcher.py')`""
$Lnk.WorkingDirectory = $Dest
$Lnk.WindowStyle = 7
$Lnk.Description = "Bunker Radio"
$Lnk.Save()
Start-Process -FilePath $VPyw -ArgumentList "`"$(Join-Path $Dest 'launcher.py')`"" -WorkingDirectory $Dest -WindowStyle Hidden

Say "Bunker Radio app (Start menu)"
# its own window, no tabs or address bar: Chrome if installed, else Edge (every Windows 10/11 has it)
$Browser = @(
    (Join-Path $env:ProgramFiles "Google\Chrome\Application\chrome.exe"),
    (Join-Path ${env:ProgramFiles(x86)} "Google\Chrome\Application\chrome.exe"),
    (Join-Path $env:LOCALAPPDATA "Google\Chrome\Application\chrome.exe"),
    (Join-Path ${env:ProgramFiles(x86)} "Microsoft\Edge\Application\msedge.exe"),
    (Join-Path $env:ProgramFiles "Microsoft\Edge\Application\msedge.exe")
) | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
$Icon = Join-Path $Dest "web\icon.ico"
try {
    Add-Type -AssemblyName System.Drawing
    $src = [System.Drawing.Image]::FromFile((Join-Path $Dest "web\icon.png"))
    $bmp = New-Object System.Drawing.Bitmap -ArgumentList $src, 256, 256
    $src.Dispose()
    $png = New-Object System.IO.MemoryStream
    $bmp.Save($png, [System.Drawing.Imaging.ImageFormat]::Png)
    $bytes = $png.ToArray()
    $ico = New-Object System.IO.BinaryWriter ([System.IO.File]::Create($Icon))
    $ico.Write([uint16]0); $ico.Write([uint16]1); $ico.Write([uint16]1)                  # an .ico holding one 256 px PNG
    $ico.Write([byte]0); $ico.Write([byte]0); $ico.Write([byte]0); $ico.Write([byte]0)
    $ico.Write([uint16]1); $ico.Write([uint16]32); $ico.Write([uint32]$bytes.Length); $ico.Write([uint32]22)
    $ico.Write($bytes); $ico.Close()
} catch { $Icon = $null }
$Programs = [Environment]::GetFolderPath("Programs")
$App = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $Programs "Bunker Radio.lnk"))
if ($Browser) {
    $App.TargetPath = $Browser
    $App.Arguments = "--app=http://localhost:8092/ --window-size=1280,960"
} else {
    $App.TargetPath = "http://localhost:8092/"
}
if ($Icon -and (Test-Path $Icon)) { $App.IconLocation = "$Icon,0" }
$App.Description = "Bunker Radio"
$App.Save()
Write-Host "added Bunker Radio to the Start menu"

Say "The dongle's driver (once per dongle)"
$Zadig = Join-Path $Dest "bin\zadig.exe"
if (-not (Test-Path $Zadig)) { Invoke-WebRequest -UseBasicParsing -Headers $Ua -Uri $ZadigUrl -OutFile $Zadig }
Write-Host "Plug in the RTL-SDR dongle. In Zadig: Options > List All Devices, pick 'Bulk-In, Interface (Interface 0)',"
Write-Host "make sure WinUSB is selected on the right, click Replace Driver (or Install Driver) and close Zadig."
Write-Host "Already done for this dongle? Just close Zadig."
try { Start-Process -FilePath $Zadig -Wait } catch { Write-Host "Zadig did not start: run $Zadig yourself." }

Remove-Item -Recurse -Force $Tmp -ErrorAction SilentlyContinue
for ($i = 0; $i -lt 20; $i++) {
    try { Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:8092/" -TimeoutSec 2 | Out-Null; break } catch { Start-Sleep 1 }
}
Say "Done"
Write-Host "Bunker Radio is running: open Bunker Radio from the Start menu, http://localhost:8092 in a browser,"
Write-Host "or the Bunker Radio app on a phone"
Write-Host "on this network. If Windows Firewall asks about Python, allow Private networks (the phone app needs it)."
Start-Process (Join-Path $Programs "Bunker Radio.lnk")
