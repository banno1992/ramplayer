// RamPlayer.exe: opens files in RamPlayer.
// Build: build_launcher.ps1.  Used by Explorer's "Open with", Send To, Nuke and login.
//
// If RamPlayer is already running in the background it is handed the files over a
// named pipe and opens a new window at once; otherwise ramplayer.py is started with
// the player's own Python (and stays in the background for next time).
//
// Explorer starts "Open with" once per selected file, so several frames of one
// sequence would open several windows. A named mutex per sequence lets only the
// first launch through.
using System;
using System.Diagnostics;
using System.IO;
using System.IO.Pipes;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;

[assembly: AssemblyTitle("RamPlayer")]
[assembly: AssemblyProduct("RamPlayer")]
[assembly: AssemblyDescription("RAM-cached image sequence player")]

static class RamPlayerLauncher
{
    static readonly string[] Movies = { ".mp4", ".mov", ".m4v", ".mkv", ".avi", ".mxf", ".webm" };

    static string SequenceKey(string path)
    {
        string full = Path.GetFullPath(path).TrimEnd('\\').ToLowerInvariant();
        string ext = Path.GetExtension(full);
        if (Array.IndexOf(Movies, ext) >= 0) return full;
        Match m = Regex.Match(Path.GetFileName(full), @"^(.*?)(\d+)(\.[^.]+)$");
        return m.Success ? Path.GetDirectoryName(full) + "|" + m.Groups[1].Value + "|" + m.Groups[3].Value : full;
    }

    [DllImport("user32.dll")]
    static extern bool AllowSetForegroundWindow(int processId);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool WaitNamedPipe(string name, int timeout);

    static string Full(string a)
    {
        if (a.StartsWith("-")) return a;
        try { return Path.GetFullPath(a); } catch { return a; }
    }

    // True if the background RamPlayer took the launch ("ok"); false if none is
    // running, it didn't answer, or it was updated ("stale") and wants a new process.
    static bool SendToBackground(string[] args)
    {
        try
        {
            string name = "RamPlayer-" + Environment.UserName.ToLowerInvariant();
            // No pipe at all = not running: answer at once (Connect would spin until its timeout).
            if (!WaitNamedPipe(@"\\.\pipe\" + name, 300) && Marshal.GetLastWin32Error() == 2) return false;
            using (var pipe = new NamedPipeClientStream(".", name, PipeDirection.InOut))
            {
                pipe.Connect(300);
                AllowSetForegroundWindow(-1);  // let the new window come to the front
                var sb = new StringBuilder("RAMPLAYER1\n");
                foreach (string a in args) sb.Append(Full(a)).Append('\n');
                sb.Append('\n');
                byte[] data = Encoding.UTF8.GetBytes(sb.ToString());
                pipe.Write(data, 0, data.Length);
                pipe.Flush();
                string reply = "";
                var reader = new Thread(() =>
                {
                    try
                    {
                        var buf = new byte[16];
                        int n = pipe.Read(buf, 0, buf.Length);
                        reply = Encoding.ASCII.GetString(buf, 0, n);
                    }
                    catch { }
                });
                reader.IsBackground = true;
                reader.Start();
                reader.Join(10000);
                return reply.StartsWith("ok");
            }
        }
        catch { return false; }
    }

    static string Quote(string arg)
    {
        // Windows command-line quoting: double any backslashes that end up before a quote.
        var sb = new StringBuilder("\"");
        int slashes = 0;
        foreach (char c in arg)
        {
            if (c == '\\') { slashes++; continue; }
            if (c == '"') { sb.Append('\\', slashes * 2 + 1); sb.Append('"'); slashes = 0; continue; }
            sb.Append('\\', slashes); slashes = 0; sb.Append(c);
        }
        sb.Append('\\', slashes * 2);
        return sb.Append('"').ToString();
    }

    static int Main(string[] args)
    {
        string dir = AppDomain.CurrentDomain.BaseDirectory;
        string pythonw = Path.Combine(dir, @".venv\Scripts\pythonw.exe");
        string script = Path.Combine(dir, "ramplayer.py");
        if (!File.Exists(pythonw)) return 1;

        Mutex gate = null;
        if (args.Length > 0 && !args[0].StartsWith("-"))
        {
            string key = SequenceKey(args[0]);
            string hash = BitConverter.ToString(MD5.Create().ComputeHash(Encoding.UTF8.GetBytes(key))).Replace("-", "");
            bool first;
            gate = new Mutex(true, @"Local\RamPlayer_" + hash, out first);
            if (!first) return 0;  // another launch is already opening this sequence
        }

        bool quit = Array.IndexOf(args, "--quit") >= 0;
        if (SendToBackground(args) || quit)  // --quit: nothing to start if none is running
        {
            if (gate != null) Thread.Sleep(3000);
            return 0;
        }

        var cmd = new StringBuilder(Quote(script));
        foreach (string a in args) cmd.Append(' ').Append(Quote(Full(a)));
        var psi = new ProcessStartInfo(pythonw, cmd.ToString());
        psi.UseShellExecute = false;
        psi.WorkingDirectory = dir;
        foreach (string name in new[] { "PYTHONPATH", "PYTHONHOME", "QT_PLUGIN_PATH" })
            psi.EnvironmentVariables.Remove(name);
        Process.Start(psi);

        if (gate != null) Thread.Sleep(3000);  // hold the gate while Explorer fires the other launches
        return 0;
    }
}
