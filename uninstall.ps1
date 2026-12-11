# Removes everything install.ps1 set up. The RamPlayer folder itself is left: delete it
# afterwards if you want it gone (and C:\ramplayer_cache, the local frame cache).
$root = Split-Path -Parent $MyInvocation.MyCommand.Path

if (Test-Path "$root\RamPlayer.exe") { & "$root\RamPlayer.exe" --quit; Start-Sleep -Milliseconds 800 }
& "$root\launcher\open_with.ps1" -Remove
foreach ($lnk in "$env:APPDATA\Microsoft\Windows\SendTo\RamPlayer.lnk",
                 "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\RamPlayer.lnk",
                 "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\Startup\RamPlayer (background).lnk") {
    Remove-Item $lnk -ErrorAction SilentlyContinue
}
"Removed Send To, Start menu and login shortcuts."

$nukeDir = Join-Path $env:USERPROFILE ".nuke"
$menu = "$nukeDir\menu.py"
if (Test-Path $menu) {
    $text = [IO.File]::ReadAllText($menu)
    $new = [regex]::Replace($text, "(?s)\r?\n# >>> RamPlayer .*?# <<< RamPlayer <<<\r?\n?", "")
    if ($new -ne $text) {
        [IO.File]::WriteAllText($menu, $new)
        Remove-Item "$nukeDir\ramplayer_nuke.py" -ErrorAction SilentlyContinue
        "Removed the RamPlayer entry from Nuke's menu.py."
    } elseif ($text -match "ramplayer_nuke") {
        "Nuke's menu.py loads RamPlayer with lines you added yourself: remove them by hand."
    }
}
"RamPlayer is uninstalled."
