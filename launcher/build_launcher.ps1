# Compiles RamPlayer.exe (next to ramplayer.py) with the C# compiler built into Windows.
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$root = Split-Path -Parent $here
$csc = "$env:WINDIR\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
& $csc /nologo /target:winexe /optimize+ "/out:$root\RamPlayer.exe" "/win32icon:$root\ramplayer.ico" "$here\RamPlayer.cs"
if ($LASTEXITCODE -eq 0) { "Built $root\RamPlayer.exe" }
