# RamPlayer

A small, fast flipbook for checking renders on Windows. It loads an image sequence (EXR, PNG, JPEG, TIFF, DPX, PSD and more) or a movie into RAM and plays it on the GPU, with a Nuke-style A/B wipe for comparing versions.

It is built for renders on a slow file server:
- **Local copy.** Frames on a network drive are copied to a local disk cache with many parallel workers, then decoded into RAM. The server handles a few large reads far better than lots of small ones.
- **Fast first frame.** The frame you clicked loads first, on its own, so the picture appears straight away.
- **Background mode.** RamPlayer stays loaded in the tray, so a new window opens in about 0.3 s.

## Install

You need Windows 10 or 11. Admin rights aren't needed: everything is installed for your Windows user only.

1. Get the files:
   - with Git: `git clone https://github.com/banno1992/ramplayer.git` (you can clone it anywhere, for example `%USERPROFILE%\.nuke\ramplayer`), or
   - from the green **Code** button on GitHub: **Download ZIP**, then unzip it somewhere permanent.
2. Double-click **`install.bat`**.

That's it. The installer:

| Step | What it does |
|---|---|
| Python environment | Installs [uv](https://docs.astral.sh/uv/) if you don't have it, then creates a private Python 3.12 in `.venv` with PySide6, OpenImageIO, numpy, PyOpenGL and ffmpeg. Nothing is installed system-wide. |
| Launcher | Builds `RamPlayer.exe` with the C# compiler that comes with Windows. |
| Explorer | Adds **Open with → RamPlayer** for image and movie files, **Send to → RamPlayer**, and a Start menu entry. It never changes what opens on double-click. |
| Background mode | Starts RamPlayer in the tray at login, so windows open instantly. |
| Nuke | Adds **Nuke menu → RamPlayer → Open selected Read or Write**, on **Alt+Shift+E**. Restart Nuke afterwards. |

The first run downloads about 300 MB of libraries and takes a minute or two.

Options: `install.bat -NoNuke` skips the Nuke menu; `install.bat -NoBackground` doesn't start RamPlayer at login.

To **update**, run `git pull` (or download the ZIP again over the old folder), then run `install.bat` again. Running it again is always safe: it repairs or updates the install.

To **uninstall**, double-click `uninstall.bat`. Then delete the folder, and `C:\ramplayer_cache` if you want the frame cache gone too.

## Opening things

- **Explorer:** right-click any frame of a sequence → **Open with → RamPlayer** (or **Send to → RamPlayer**). The whole sequence opens, starting on the frame you clicked. Selecting several frames of one sequence still opens one window.
- **Nuke:** select a Read or Write node and press **Alt+Shift+E**. Select two nodes to get them as A and B.
- **Drag and drop** onto a window: the left half loads A, the right half loads B.
- **Command line:** `RamPlayer.exe <A> [<B>]`. Each argument can be one frame, a pattern (`render.####.exr`, `render.%04d.exr`, `render.$F4.exr`) or a folder (the biggest sequence in it is used).

**Movies** (MP4, MOV, ...) start playing straight away, like Windows' own player, and keep caching into RAM ahead of the playhead. Once cached they loop, scrub and step instantly.

**Timeline:** click or drag on the bar to scrub. Click the orange frame number under it (or press Ctrl+G) to type a frame. Set in/out with I and O, then drag either mark to move it; each shows its frame number.

**Missing frames:** if a sequence has gaps, a bar under the picture lists them and lets you choose how they show: **Nearest frame**, **Black**, **Checkerboard** (as in Nuke's Read node), or **Skip** to play only the frames that exist. Switching is instant. **Make default** keeps your choice (`missing_frames` in `config.json`). Gaps are marked on the timeline, and a label in the viewer says when the frame on screen is missing.

Every launch opens its own window. To compare two versions, open one and then:
- press **Ctrl+Shift+O** to pick B, or
- drop B on the right half of the window, or
- press **Ctrl+Up / Ctrl+Down** to load the next or previous version (`v###` in the folder or file name) as B.

## Hotkeys

Press **F1** in the player for this list. Keys can be changed in `config.json`.

| Key | Action | Key | Action |
|---|---|---|---|
| Space | play / pause | Ctrl+G | go to frame number |
| ← / → | step one frame | Home / End | first / last frame |
| `]` / `[` / `\` | faster / slower (0.25 steps) / normal speed | L | loop or play once |
| I / O / Shift+I | set in / set out / clear | | |
| F / H / 1 | fit width / fit height / 100 % | `=` `-` / wheel / Alt+middle-drag | zoom |
| middle-drag | pan | F11 or `` ` `` | full screen |
| W | A/B wipe on/off (drag to move it) | Tab | flip between A and B |
| D | difference A − B | S | swap A and B |
| Ctrl+↑ / Ctrl+↓ | next / previous version as B | Ctrl+Shift+↑ / ↓ | next / previous version of A |
| R G B A | show one channel (again = RGB) | V | sRGB view on/off for linear EXR/HDR |
| ↑ / ↓ | exposure ±0.25 stop | Shift+↑ / ↓ | gamma |
| E | reset exposure and gamma | Ctrl+E | export the in/out range to MP4 (H.264) |
| Ctrl+O / Ctrl+Shift+O | open A / open B | Ctrl+W / Ctrl+Q | close the window |

The arrow button by the timeline shows or hides the tool bar. Hover over the image to see pixel values.

## Settings (`config.json`)

| Setting | Default | Meaning |
|---|---|---|
| `fps` | 25 | default frame rate (movies use their own) |
| `ram_limit_gb` | 64 | RAM a window may use for frames; frames farthest from the playhead are dropped first |
| `threads` | 32 | parallel file reads |
| `local_copy` | true | copy frames from network drives to the local cache first |
| `cache_dir` | `C:/ramplayer_cache` | local frame cache |
| `disk_cache_limit_gb` | 10 | the least-recently-used sequences are deleted beyond this |
| `min_free_disk_gb` | 5 | never fill the disk past this; it reads straight from the server instead |
| `background_mode` | true | stay loaded in the tray after the last window closes |
| `autoplay_movies` | true | movies start playing as soon as they open while the rest caches (playback waits for frames not decoded yet) |
| `keys` | | hotkeys |

## Background mode

After you close the last window, RamPlayer keeps running with a tray icon. It uses about 200 MB of memory when idle, and gives frame memory back as windows close. The next launch then opens in about 0.3 s instead of about 1.7 s.
- **Quit it:** right-click the tray icon → **Quit RamPlayer**, or run `RamPlayer.exe --quit`.
- **Turn it off:** set `"background_mode": false` in `config.json`, and run `install.bat -NoBackground` to remove the login entry.
- **Updates:** when `ramplayer.py` is updated, the next launch starts a fresh copy automatically. The old one closes once its windows are closed.

## Troubleshooting

- **Nothing happens on Open with:** run `install.bat` again. If it still fails, run `.venv\Scripts\python.exe ramplayer.py <file>` in the folder to see the error.
- **Alt+Shift+E does nothing in Nuke:** restart Nuke after installing. Check the Script Editor for "RamPlayer menu not added".
- **Slow first start right after installing:** Windows Defender scans new programs the first few times they run. It settles down.
- **A launch (from Nuke, Explorer...) does nothing:** look in `%LOCALAPPDATA%\RamPlayer\`. `launch_log.txt` shows each launch RamPlayer received, and `error_log.txt` any error (errors also pop up a message). In Nuke the Script Editor prints `RamPlayer: opening ...` for each launch.
- **To MP4 seems slow to start:** each export adds a line to `%LOCALAPPDATA%\RamPlayer\export_log.txt`, timing the save dialog, the encoder start and the first frame. Send that line with your report.
- **The local cache isn't used:** the drive needs more free space than `min_free_disk_gb`.
