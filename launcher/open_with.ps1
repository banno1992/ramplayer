# Adds RamPlayer to Explorer's "Open with" menu for image and movie files (current user only).
#   powershell -ExecutionPolicy Bypass -File open_with.ps1           add
#   powershell -ExecutionPolicy Bypass -File open_with.ps1 -Remove   remove again
# Only adds entries to the list: it never changes what opens on double-click.
param([switch]$Remove)

$root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$exe = Join-Path $root "RamPlayer.exe"
$exts = ".exr", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".dpx", ".hdr", ".tga", ".psd", ".psb",
        ".mp4", ".mov", ".m4v", ".mkv", ".avi", ".mxf", ".webm"
$app = "HKCU:\Software\Classes\Applications\RamPlayer.exe"

if ($Remove) {
    Remove-Item $app -Recurse -Force -ErrorAction SilentlyContinue
    foreach ($e in $exts) {
        Remove-Item "HKCU:\Software\Classes\$e\OpenWithList\RamPlayer.exe" -Recurse -Force -ErrorAction SilentlyContinue
    }
    "Removed RamPlayer from Open with."
} else {
    if (-not (Test-Path $exe)) { throw "Build RamPlayer.exe first (build_launcher.ps1)." }
    New-Item "$app\shell\open\command" -Force | Out-Null
    Set-ItemProperty $app -Name FriendlyAppName -Value "RamPlayer"
    Set-Item "$app\shell\open\command" -Value "`"$exe`" `"%1`""
    New-Item "$app\DefaultIcon" -Force | Out-Null
    Set-Item "$app\DefaultIcon" -Value "`"$exe`",0"
    New-Item "$app\SupportedTypes" -Force | Out-Null
    foreach ($e in $exts) {
        Set-ItemProperty "$app\SupportedTypes" -Name $e -Value ""
        New-Item "HKCU:\Software\Classes\$e\OpenWithList\RamPlayer.exe" -Force | Out-Null
    }
    "Added RamPlayer to Open with for: $($exts -join ' ')"
}

# Tell Explorer the associations changed.
Add-Type -Namespace Win32 -Name Shell -MemberDefinition '[DllImport("shell32.dll")] public static extern void SHChangeNotify(int e, uint f, System.IntPtr a, System.IntPtr b);'
[Win32.Shell]::SHChangeNotify(0x08000000, 0, [IntPtr]::Zero, [IntPtr]::Zero)
