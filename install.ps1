# RamPlayer installer (current Windows user only; no admin rights needed).
# Easiest: double-click install.bat. Running it again is safe: it repairs/updates.
#
#   install.ps1                  everything
#   install.ps1 -NoNuke          skip the Nuke menu entry
#   install.ps1 -NoBackground    don't keep RamPlayer loaded in the background at login
param([switch]$NoNuke, [switch]$NoBackground)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

function Step($text) { Write-Host "`n== $text" -ForegroundColor Cyan }
function Done($text) { Write-Host "   $text" -ForegroundColor Green }

# 1. uv: installs the right Python and the libraries into .venv (nothing system-wide)
Step "Python environment"
$uv = (Get-Command uv -ErrorAction SilentlyContinue).Source
if (-not $uv) {
    $local = Join-Path $env:USERPROFILE ".local\bin\uv.exe"
    if (Test-Path $local) { $uv = $local }
}
if (-not $uv) {
    Write-Host "   Installing uv (Python package manager, from astral.sh) for this user..."
    powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex"
    $uv = Join-Path $env:USERPROFILE ".local\bin\uv.exe"
    if (-not (Test-Path $uv)) { throw "uv could not be installed. Install it from https://docs.astral.sh/uv/ and run this again." }
}
& $uv sync --frozen
if ($LASTEXITCODE -ne 0) { throw "uv sync failed (see above)." }
Done "Python 3.12 + PySide6, OpenImageIO, numpy, PyOpenGL, ffmpeg in $root\.venv"

# 2. If RamPlayer is already running in the background, stop it so the new files are used
if (Test-Path "$root\RamPlayer.exe") { & "$root\RamPlayer.exe" --quit; Start-Sleep -Milliseconds 800 }

# 3. RamPlayer.exe: the small launcher used by Open with / Send To / Nuke
Step "Launcher"
& "$root\launcher\build_launcher.ps1"
if (-not (Test-Path "$root\RamPlayer.exe")) { throw "Could not build RamPlayer.exe." }
Done "RamPlayer.exe built"

# 4. Explorer: Open with, Send To, Start menu
Step "Windows shortcuts"
& "$root\launcher\open_with.ps1" | Out-Null
Done "Right-click > Open with > RamPlayer (png, exr, jpg, tif, dpx, psd, mp4, mov, ...)"
$sh = New-Object -ComObject WScript.Shell
function Shortcut($path, $arguments, $desc) {
    $s = $sh.CreateShortcut($path)
    $s.TargetPath = "$root\RamPlayer.exe"
    $s.Arguments = $arguments
    $s.WorkingDirectory = $root
    $s.IconLocation = "$root\ramplayer.ico"
    $s.Description = $desc
    $s.Save()
}
Shortcut "$env:APPDATA\Microsoft\Windows\SendTo\RamPlayer.lnk" "" "Open in RamPlayer"
Done "Right-click > Send to > RamPlayer"
Shortcut "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\RamPlayer.lnk" "" "RAM-cached image sequence player"
Done "Start menu > RamPlayer"

# 5. Background mode: start at login so windows open in a fraction of a second
$startup = "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\Startup\RamPlayer (background).lnk"
if ($NoBackground) {
    Remove-Item $startup -ErrorAction SilentlyContinue
} else {
    Shortcut $startup "--background" "Keeps RamPlayer loaded so windows open instantly"
    Done "Starts in the background at login (tray icon; Quit from its menu)"
}

# 6. Nuke: Alt+Shift+E opens the selected Read/Write node(s)
if (-not $NoNuke) {
    Step "Nuke"
    $nukeDir = Join-Path $env:USERPROFILE ".nuke"
    if (-not (Test-Path $nukeDir)) {
        Write-Host "   No $nukeDir folder: skipped (run install again after using Nuke once)."
    } else {
        $src = Get-Content "$root\nuke\ramplayer_nuke.py" -Raw
        $src = $src.Replace("__RAMPLAYER_DIR__", $root)
        [IO.File]::WriteAllText("$nukeDir\ramplayer_nuke.py", $src)
        $menu = "$nukeDir\menu.py"
        $text = if (Test-Path $menu) { [IO.File]::ReadAllText($menu) } else { "" }
        if ($text -match "ramplayer_nuke") {
            Done "menu.py already loads RamPlayer: left as it is"
        } else {
            $block = @"

# >>> RamPlayer (added by install.ps1; uninstall.ps1 removes it) >>>
try:
    import nuke
    import ramplayer_nuke
    nuke.menu("Nuke").addCommand("RamPlayer/Open selected Read or Write", ramplayer_nuke.launch, "alt+shift+e")
except Exception as _rp_err:
    print("RamPlayer menu not added: %s" % _rp_err)
# <<< RamPlayer <<<
"@
            [IO.File]::WriteAllText($menu, $text + $block)
            Done "Nuke menu > RamPlayer, shortcut Alt+Shift+E (restart Nuke)"
        }
    }
}

# 7. Start it now
if (-not $NoBackground) { Start-Process "$root\RamPlayer.exe" -ArgumentList "--background" }

Write-Host "`nRamPlayer is installed." -ForegroundColor Green
Write-Host "Open a frame of a sequence with right-click > Open with > RamPlayer, or press Alt+Shift+E in Nuke. F1 in the player lists the hotkeys."
