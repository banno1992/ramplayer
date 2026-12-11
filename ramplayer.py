"""RamPlayer: a small, fast image-sequence flipbook.

Copies a sequence from the server to a local disk cache with many parallel
workers, decodes the frames into RAM and plays them on the GPU, with a
Nuke-style A/B wipe.

    ramplayer.py <sequence A> [<sequence B>]

A sequence can be any one frame of it, a pattern (render.####.exr,
render.%04d.exr) or a folder (the largest sequence in it is used).
Settings and hotkeys live in config.json next to this file.
"""
from __future__ import annotations

import collections
import ctypes
import bisect
import hashlib
import html
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import numpy as np
import OpenImageIO as oiio
from OpenGL import GL
from OpenGL.GL import shaders
from PySide6 import QtCore, QtGui, QtNetwork, QtWidgets
from PySide6.QtOpenGL import QOpenGLWindow


def ffmpeg():
    """imageio_ffmpeg, imported on first use: only movies and MP4 export need it."""
    import imageio_ffmpeg
    return imageio_ffmpeg

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
ICON_PATH = os.path.join(HERE, "ramplayer.ico")
GB = 1024 ** 3
FPS_PRESETS = [12, 23.976, 24, 25, 29.97, 30, 48, 50, 59.94, 60, 120]

DEFAULT_CONFIG = {
    "fps": 25.0,
    "ram_limit_gb": 64,
    "threads": 32,
    "local_copy": True,
    "cache_dir": "C:/ramplayer_cache",
    "disk_cache_limit_gb": 10,
    "min_free_disk_gb": 5,
    # Stay loaded after the last window closes (with a tray icon), so new windows
    # open in a fraction of a second. false = one process per window, as before.
    "background_mode": True,
    # Movies start playing as soon as they open (like Windows' player) while they
    # keep caching ahead; playback waits for any frame not decoded yet.
    "autoplay_movies": True,
    # Frames missing from a sequence: "nearest" (hold the nearest frame), "black",
    # "checkerboard", or "skip" (play only the frames that exist). The player says
    # when frames are missing and lets you switch.
    "missing_frames": "nearest",
    "keys": {
        "play_pause": ["Space"],
        "next_frame": ["Right"],
        "prev_frame": ["Left"],
        "goto_frame": ["Ctrl+G"],
        "first_frame": ["Home"],
        "last_frame": ["End"],
        "speed_up": ["]"],
        "speed_down": ["["],
        "speed_reset": ["\\"],
        "zoom_in": ["=", "+"],
        "zoom_out": ["-"],
        "fit_width": ["F"],
        "fit_height": ["H"],
        "zoom_100": ["1"],
        "loop": ["L"],
        "set_in": ["I"],
        "set_out": ["O"],
        "clear_in_out": ["Shift+I"],
        "wipe": ["W"],
        "flip_ab": ["Tab"],
        "difference": ["D"],
        "swap_ab": ["S"],
        "version_prev_b": ["Ctrl+Down"],
        "version_next_b": ["Ctrl+Up"],
        "version_prev_a": ["Ctrl+Shift+Down"],
        "version_next_a": ["Ctrl+Shift+Up"],
        "channel_r": ["R"],
        "channel_g": ["G"],
        "channel_b": ["B"],
        "channel_a": ["A"],
        "exposure_up": ["Up"],
        "exposure_down": ["Down"],
        "gamma_up": ["Shift+Up"],
        "gamma_down": ["Shift+Down"],
        "reset_grade": ["E"],
        "toggle_srgb": ["V"],
        "open_a": ["Ctrl+O"],
        "open_b": ["Ctrl+Shift+O"],
        "export_mp4": ["Ctrl+E"],
        "fullscreen": ["F11", "`"],
        "help": ["F1"],
        "quit": ["Ctrl+Q", "Ctrl+W"],
    },
}


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8-sig") as fh:
            user = json.load(fh)
        keys = user.pop("keys", {})
        cfg.update(user)
        cfg["keys"].update(keys)
    except FileNotFoundError:
        pass
    except Exception as exc:  # a broken config should not stop the player
        print(f"config.json ignored: {exc}", file=sys.stderr)
    return cfg


# --------------------------------------------------------------------------
# Sequences
# --------------------------------------------------------------------------

IMAGE_EXTS = {".exr", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".dpx", ".hdr", ".tga", ".bmp",
              ".psd", ".psb"}  # Photoshop: the flattened (composite) image is shown
LINEAR_EXTS = {".exr", ".hdr"}
MOVIE_EXTS = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".mxf", ".webm"}
OPEN_FILTER = ("Images and movies (*.exr *.png *.jpg *.jpeg *.tif *.tiff *.dpx *.hdr *.tga *.psd *.psb "
               "*.mp4 *.mov *.m4v *.mkv *.avi *.mxf *.webm);;All files (*)")
NUM_RE = re.compile(r"^(.*?)(\d+)(\.[^.]+)$")
PATTERN_RE = re.compile(r"(#+|@+|%0?\d*d|\$F\d*)")


@dataclass
class FrameFile:
    num: int
    path: str
    size: int
    mtime: float
    missing: bool = False  # a gap in the sequence, filled according to the missing-frames mode


@dataclass
class Sequence:
    directory: str
    label: str
    frames: list            # the frames that exist on disk
    movie: dict | None = None  # fps, size, codec for MP4/MOV files
    missing: list = field(default_factory=list)  # frame numbers absent between the first and last


MISSING_MODES = {"nearest": "Nearest frame", "black": "Black", "checkerboard": "Checkerboard",
                 "skip": "Skip"}


def frames_for(seq: Sequence, mode: str) -> list:
    """The frames the player steps through: every number from first to last, gaps
    included as placeholders, or (mode "skip") only the frames that exist."""
    if mode == "skip" or not seq.missing:
        return list(seq.frames)
    have = {f.num: f for f in seq.frames}
    return [have.get(k) or FrameFile(k, "", 0, 0.0, True)
            for k in range(seq.frames[0].num, seq.frames[-1].num + 1)]


def frame_ranges(nums, limit=8):
    """[1005, 1006, 1007, 1020] -> "1005-1007, 1020" (the first few runs, then "...")."""
    runs = []
    for k in sorted(nums):
        if runs and k == runs[-1][1] + 1:
            runs[-1][1] = k
        else:
            runs.append([k, k])
    text = ", ".join(f"{a}-{b}" if b > a else f"{a}" for a, b in runs[:limit])
    return text + (f", ... ({len(runs) - limit} more gaps)" if len(runs) > limit else "")


def _scandir(directory):
    try:
        return list(os.scandir(directory))
    except OSError:
        return []


class MovieReader:
    """ffmpeg decoding a movie to 8-bit RGB frames, read straight into numpy arrays.

    Uses a 64 MB pipe: Windows' default pipe passes data a few KB at a time, which
    held a 4000x4000 movie (48 MB a frame) to ~6 fps; with the big pipe the same file
    comes through at ~38 fps, as fast as ffmpeg can decode it.
    """
    PIPE_BYTES = 64 << 20

    def __init__(self, path):
        import _winapi
        import msvcrt
        from imageio_ffmpeg._parsing import LogCatcher, parse_ffmpeg_header
        self.proc = self.out = None
        rh, wh = _winapi.CreatePipe(None, self.PIPE_BYTES)
        wfd = msvcrt.open_osfhandle(wh, 0)
        cmd = [ffmpeg().get_ffmpeg_exe(), "-nostdin", "-i", path, "-map", "0:v:0",
               "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
        try:
            self.proc = subprocess.Popen(cmd, stdout=wfd, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                         creationflags=0x08000000)  # CREATE_NO_WINDOW
        except BaseException:
            os.close(wfd)
            _winapi.CloseHandle(rh)
            raise
        os.close(wfd)
        self.out = open(msvcrt.open_osfhandle(rh, os.O_RDONLY), "rb", buffering=0)
        log = LogCatcher(self.proc.stderr)
        end = time.time() + 30.0  # a big header over a slow network can take a while
        while log.is_alive() and not log.header and time.time() < end:
            time.sleep(0.005)
        if not log.header:
            text = log.get_text(0.2)
            self.close()
            raise IOError(f"ffmpeg could not read {os.path.basename(path)}:\n{text[-600:]}")
        self.meta = parse_ffmpeg_header(log.header)
        w, h = self.meta["size"]
        self.shape = (h, w, 3)
        self.frame_bytes = w * h * 3

    def read(self):
        """The next frame as an (h, w, 3) uint8 array, or None at the end."""
        arr = np.empty(self.shape, np.uint8)
        view = memoryview(arr).cast("B")
        got = 0
        while got < self.frame_bytes:
            n = self.out.readinto(view[got:])
            if not n:
                return None
            got += n
        return arr

    def close(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
        if self.out is not None:
            self.out.close()
            self.out = None
        if self.proc is not None:
            try:
                self.proc.wait(5)
            except Exception:
                pass
            self.proc = None

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def probe_movie(path: str) -> Sequence:
    """Read a movie's header (size, fps, length). The ffmpeg that read it is kept in
    movie["reader"] so the loader carries on decoding with it instead of starting a
    second one (each start re-reads the file's header: slow over the network). If
    nobody loads the movie, the reader is dropped and ffmpeg is closed."""
    reader = MovieReader(path)
    meta = reader.meta
    fps = float(meta.get("fps") or 25.0)
    count = max(1, int(round(float(meta.get("duration") or 0) * fps)))
    st = os.stat(path)
    frames = [FrameFile(i + 1, path, 0, st.st_mtime) for i in range(count)]
    directory, name = os.path.split(path)
    movie = {"fps": fps, "size": tuple(meta["size"]), "codec": str(meta.get("codec", "")).split(" ")[0],
             "reader": reader}
    return Sequence(directory, name, frames, movie)


def find_sequence(path: str) -> Sequence:
    """One directory listing finds every frame, with size and date for free."""
    path = os.path.normpath(path.strip().strip('"'))
    if os.path.splitext(path)[1].lower() in MOVIE_EXTS and os.path.isfile(path):
        return probe_movie(path)
    if os.path.isdir(path):
        directory = path
        groups = {}
        for entry in _scandir(directory):
            m = NUM_RE.match(entry.name)
            if m and m.group(3).lower() in IMAGE_EXTS and entry.is_file():
                groups.setdefault((m.group(1), m.group(3)), []).append(entry)
        if not groups:
            raise ValueError(f"No image sequence found in\n{path}")
        prefix, ext = max(groups.items(), key=lambda kv: len(kv[1]))[0]
    else:
        directory, name = os.path.split(path)
        pm = PATTERN_RE.search(name)
        nm = NUM_RE.match(name)
        if pm:
            prefix, ext = name[:pm.start()], name[pm.end():]
        elif nm:
            prefix, ext = nm.group(1), nm.group(3)
        else:
            st = os.stat(path)
            return Sequence(directory, name, [FrameFile(1, path, st.st_size, st.st_mtime)])

    plen, elen, ext_l = len(prefix), len(ext), ext.lower()
    by_num, pad = {}, 0
    for entry in _scandir(directory):
        n = entry.name
        if len(n) <= plen + elen or not n.startswith(prefix) or not n.lower().endswith(ext_l):
            continue
        mid = n[plen:len(n) - elen]
        if mid.isdigit() and int(mid) not in by_num:
            st = entry.stat()
            by_num[int(mid)] = FrameFile(int(mid), entry.path, st.st_size, st.st_mtime)
            pad = max(pad, len(mid))
    if not by_num:
        raise ValueError(f"No frames found for\n{path}")
    frames = [by_num[k] for k in sorted(by_num)]
    label = f"{prefix}{'#' * pad}{ext}" if len(frames) > 1 else os.path.basename(frames[0].path)
    missing = [k for k in range(frames[0].num, frames[-1].num + 1) if k not in by_num]
    return Sequence(directory, label, frames, missing=missing)


VERSION_RE = re.compile(r"(?<![A-Za-z0-9])[vV](\d+)(?!\d)")


def find_version(seq: Sequence, step: int, max_tries: int = 40):
    """Path of the nearest existing version above (step=1) or below (step=-1).

    The last v### in the path is the version; every v### with the same number
    (folder and filename, e.g. .../v003/shot_v003.####.exr) is changed together,
    keeping each one's padding. Missing versions are skipped over.
    """
    full = os.path.join(seq.directory, seq.label)
    found = list(VERSION_RE.finditer(full))
    if not found:
        return None, None
    current = int(found[-1].group(1))
    same = [m for m in found if int(m.group(1)) == current]
    for k in range(1, max_tries + 1):
        v = current + step * k
        if v < 0:
            break
        cand = full
        for m in reversed(same):
            cand = cand[:m.start(1)] + str(v).zfill(len(m.group(1))) + cand[m.end(1):]
        if not os.path.isdir(os.path.dirname(cand)):
            continue
        try:
            find_sequence(cand)
        except Exception:
            continue
        return cand, v
    return None, None


def is_remote(path: str) -> bool:
    if path.startswith("\\\\") or path.startswith("//"):
        return True
    drive = os.path.splitdrive(os.path.abspath(path))[0]
    if drive and sys.platform == "win32":
        return ctypes.windll.kernel32.GetDriveTypeW(drive + "\\") == 4  # DRIVE_REMOTE
    return False


# --------------------------------------------------------------------------
# Local disk cache
# --------------------------------------------------------------------------

def _dir_size(path):
    total = 0
    for entry in _scandir(path):
        if entry.is_file():
            total += entry.stat().st_size
    return total


def prepare_disk_cache(seq: Sequence, cfg) -> str | None:
    """Return a local folder to copy this sequence into, or None to read it directly.

    Oldest cached sequences are deleted until the new one fits under the limit.
    """
    root = cfg["cache_dir"]
    os.makedirs(root, exist_ok=True)
    tail = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.basename(seq.directory.rstrip("\\/")) or "seq")[:40]
    digest = hashlib.md5(seq.directory.lower().encode("utf-8")).hexdigest()[:10]
    folder = os.path.normpath(os.path.join(root, f"{tail}_{digest}"))

    need = sum(f.size for f in seq.frames)
    limit = cfg["disk_cache_limit_gb"] * GB
    if need > limit:
        return None

    others = []
    for entry in _scandir(root):
        if entry.is_dir() and os.path.normpath(entry.path) != folder:
            marker = os.path.join(entry.path, ".lastused")
            used = os.path.getmtime(marker) if os.path.exists(marker) else entry.stat().st_mtime
            others.append([used, entry.path, _dir_size(entry.path)])
    others.sort()
    here = _dir_size(folder) if os.path.isdir(folder) else 0
    total = sum(o[2] for o in others) + max(need, here)
    while others and total > limit:
        _, path, size = others.pop(0)
        shutil.rmtree(path, ignore_errors=True)
        total -= size

    free = shutil.disk_usage(root).free
    if free - max(0, need - here) < cfg["min_free_disk_gb"] * GB:
        return None

    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, ".lastused"), "w") as fh:
        fh.write(seq.directory)
    return folder


STAGE_DIR = os.path.join(os.environ.get("TEMP", HERE), "ramplayer_stage")


def _read_all(path):
    """The whole file in one request. Decoders read in small pieces, which a slow
    file server answers one round trip at a time; one big read avoids that."""
    with open(path, "rb") as fh:
        return fh.read()


def localise(frame: FrameFile, folder: str) -> str:
    """Copy one frame into the cache unless an identical copy is already there."""
    dst = os.path.join(folder, os.path.basename(frame.path))
    try:
        st = os.stat(dst)
        if st.st_size == frame.size and abs(st.st_mtime - frame.mtime) < 2:
            return dst
    except OSError:
        pass
    tmp = f"{dst}.{threading.get_ident()}.part"
    try:
        data = _read_all(frame.path)
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.utime(tmp, (frame.mtime, frame.mtime))
        os.replace(tmp, dst)
        return dst
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return frame.path  # disk full or similar: fall back to reading the server copy


def fetch_frame(frame: FrameFile, local_dir, remote) -> "Image":
    """Decode one frame: from the disk cache, from the local disk, or (from the
    server) via a staging copy made with one big read and deleted afterwards."""
    if local_dir:
        path = localise(frame, local_dir)
        if path != frame.path:
            return decode(path)
    if not remote:
        return decode(frame.path)
    tmp = os.path.join(STAGE_DIR, f"{threading.get_ident()}_{os.path.basename(frame.path)}")
    try:
        os.makedirs(STAGE_DIR, exist_ok=True)
        data = _read_all(frame.path)
        with open(tmp, "wb") as fh:
            fh.write(data)
        del data
    except OSError:
        return decode(frame.path)  # couldn't stage (disk full?): read it in place
    try:
        return decode(tmp)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def start_index(seq: Sequence, path: str) -> int:
    """Index of the frame that was clicked/opened, so it shows first."""
    name = os.path.normcase(os.path.basename(os.path.normpath(path.strip().strip('"'))))
    for i, f in enumerate(seq.frames):
        if os.path.normcase(os.path.basename(f.path)) == name:
            return i
    return 0


# --------------------------------------------------------------------------
# Decoding
# --------------------------------------------------------------------------

class Image:
    __slots__ = ("arr", "w", "h", "c", "half", "linear", "nbytes", "info")

    def __init__(self, arr, linear, info):
        self.arr = arr
        self.h, self.w, self.c = arr.shape
        self.half = arr.dtype == np.float16
        self.linear = linear
        self.nbytes = arr.nbytes
        self.info = info


# How many frames may decode at the same time. Each decoder holds Python's lock (GIL)
# for part of its work; with 32 at once the window itself barely gets a turn, so it
# opens slowly and stutters while loading. File reads are not limited (they don't
# hold the lock). EXR decoding is multi-threaded inside OpenEXR, so 4 is near its top
# speed; PNG/JPEG decode single-threaded, so they get more.
DECODE_SLOTS = {True: threading.Semaphore(4), False: threading.Semaphore(8)}


def decode(path: str) -> Image:
    with DECODE_SLOTS[os.path.splitext(path)[1].lower() in LINEAR_EXTS]:
        return _decode(path)


def _decode(path: str) -> Image:
    inp = oiio.ImageInput.open(path)
    if inp is None:
        raise IOError(oiio.geterror() or f"cannot open {path}")
    try:
        spec = inp.spec()
        names = list(spec.channelnames)
        nch = spec.nchannels
        chend = min(nch, 4)
        if chend == 4 and names[3] not in ("A", "a", "alpha", "Alpha"):
            chend = 3
        is8 = spec.format.basetype == oiio.UINT8
        px = inp.read_image(0, 0, 0, chend, "uint8" if is8 else "half")
        if px is None:
            raise IOError(inp.geterror() or f"cannot read {path}")
    finally:
        inp.close()

    px = np.asarray(px)
    if px.ndim == 2:
        px = px[:, :, None]
    if px.shape[2] < 3:
        px = np.repeat(px[:, :, :1], 3, axis=2)

    # EXRs with a bounding box smaller (or larger) than the format: place the
    # data window inside the display window, the way Nuke shows it.
    dx, dy, dw, dh = spec.x, spec.y, spec.width, spec.height
    fx, fy, fw, fh = spec.full_x, spec.full_y, spec.full_width, spec.full_height
    if fw > 0 and fh > 0 and (dx, dy, dw, dh) != (fx, fy, fw, fh):
        out = np.zeros((fh, fw, px.shape[2]), px.dtype)
        x0, y0 = max(dx, fx), max(dy, fy)
        x1, y1 = min(dx + dw, fx + fw), min(dy + dh, fy + fh)
        if x1 > x0 and y1 > y0:
            out[y0 - fy:y1 - fy, x0 - fx:x1 - fx] = px[y0 - dy:y1 - dy, x0 - dx:x1 - dx]
        px = out

    ext = os.path.splitext(path)[1].lower()
    linear = (not is8) and ext in LINEAR_EXTS
    info = f"{px.shape[1]}x{px.shape[0]} {'8-bit' if is8 else 'half'}"
    return Image(np.ascontiguousarray(px), linear, info)


# --------------------------------------------------------------------------
# Loader: parallel copy + decode into RAM, nearest-to-playhead first
# --------------------------------------------------------------------------

class Loader(QtCore.QObject):
    changed = QtCore.Signal()

    def __init__(self, seq: Sequence, cfg, force_copy=False, start=0, mode="nearest", frames=None,
                 reuse=None):
        super().__init__()
        self.seq = seq
        self.mode = mode
        self.frames = frames if frames is not None else frames_for(seq, mode)
        self.n = len(self.frames)
        self.num_to_idx = {f.num: i for i, f in enumerate(self.frames)}
        # Gaps: never loaded; shown as the nearest real frame, black or a checkerboard.
        self.holes = {i for i, f in enumerate(self.frames) if f.missing}
        self.nearest = {}
        if self.holes:
            real = [i for i in range(self.n) if i not in self.holes]
            for i in self.holes:
                k = bisect.bisect_left(real, i)
                before = real[k - 1] if k > 0 else None
                after = real[k] if k < len(real) else None
                self.nearest[i] = before if after is None or (before is not None and i - before <= after - i) \
                    else after
        self.fill = None  # the black / checkerboard frame, made once the frame size is known
        self.cache = {}
        self.inflight = set()
        self.failed = {}
        self.bytes = 0
        self.est = 0
        self.limit = int(cfg["ram_limit_gb"] * GB)
        self.playhead = start
        # The first frame loads on its own, with the full network bandwidth, so the
        # picture appears as soon as possible; the other workers start after it.
        self.first_pending = True
        self.hold_deadline = None
        self.remote = is_remote(seq.directory)
        self.stopped = False
        self.cond = threading.Condition()
        self.t0 = time.perf_counter()
        self.t_done = None
        self.info = ""
        if reuse is not None:
            # Same sequence, different missing-frames mode: keep what is already in RAM.
            with reuse.cond:
                old = dict(reuse.cache)
            for i, f in enumerate(self.frames):
                img = old.get(reuse.num_to_idx.get(f.num)) if not f.missing else None
                if img is not None and self.bytes + img.nbytes <= self.limit:
                    self.cache[i] = img
                    self.bytes += img.nbytes
                    self.est = max(self.est, img.nbytes)
                    self.info = img.info
            self.first_pending = not self.cache

        self.local_dir = None
        if seq.movie:
            # One big file reads quickly from the server; one ffmpeg decodes it in order.
            self.threads = [threading.Thread(target=self._movie_worker, daemon=True)]
            for t in self.threads:
                t.start()
            return
        if cfg["local_copy"] and (force_copy or self.remote):
            try:
                self.local_dir = prepare_disk_cache(seq, cfg)
            except OSError:
                self.local_dir = None

        count = max(1, min(int(cfg["threads"]), self.n - len(self.holes)))
        self.threads = [threading.Thread(target=self._worker, daemon=True) for _ in range(count)]
        for t in self.threads:
            t.start()

    # -- called from the UI thread
    def set_playhead(self, idx):
        if idx is None or idx == self.playhead:
            return
        with self.cond:
            self.playhead = idx
            if not self.complete():
                self.cond.notify_all()

    def go(self):
        """The first frame is on screen: load the rest now."""
        if self.first_pending:
            with self.cond:
                self.first_pending = False
                self.cond.notify_all()

    def set_limit(self, limit):
        with self.cond:
            self.limit = int(limit)
            self.cond.notify_all()

    def stop(self):
        with self.cond:
            self.stopped = True
            self.cache.clear()
            self.bytes = 0
            self.cond.notify_all()

    def complete(self):
        return len(self.cache) + len(self.failed) + len(self.holes) >= self.n

    def ready(self, idx):
        if idx in self.holes:
            if self.mode == "nearest":
                return self.ready(self.nearest[idx])
            return bool(self.cache) or self.complete()  # the fill needs a frame size
        return idx in self.cache or idx in self.failed

    def image(self, idx):
        """What to show for this frame: from RAM, or the fill for a missing frame."""
        if idx in self.holes:
            if self.mode == "nearest":
                return self.cache.get(self.nearest[idx])
            return self._fill()
        return self.cache.get(idx)

    def _fill(self):
        if self.fill is None:
            ref = next(iter(self.cache.values()), None)
            if ref is None:
                return None
            if self.mode == "checkerboard":
                y, x = np.ogrid[:ref.h, :ref.w]
                cells = ((y // 64 + x // 64) % 2).astype(np.uint8)
                arr = np.repeat((cells * 60 + 70)[:, :, None], 3, axis=2)
            else:
                arr = np.zeros((ref.h, ref.w, 3), np.uint8)
            self.fill = Image(np.ascontiguousarray(arr), False, ref.info)
        return self.fill

    # -- worker side
    def _farthest(self, ph):
        n = self.n
        return max(self.cache, key=lambda k: (k - ph) % n, default=None)

    def _pick(self):
        if self.complete():
            return None
        if self.first_pending:
            if self.inflight:
                return None
            if self.cache or self.failed:
                # First frame decoded: wait until it's on screen (go()) before loading
                # the rest, so the window gets the CPU first. At most 1 s.
                if time.perf_counter() < self.hold_deadline:
                    return None
                self.first_pending = False
        n, ph = self.n, self.playhead
        for d in range(n):
            i = (ph + d) % n
            if i in self.cache or i in self.inflight or i in self.failed or i in self.holes:
                continue
            while self.bytes + self.est > self.limit:
                victim = self._farthest(ph)
                if victim is None or (victim - ph) % n <= d:
                    return None  # RAM is full of frames nearer the playhead
                self.bytes -= self.cache.pop(victim).nbytes
            return i
        return None

    def _worker(self):
        while True:
            with self.cond:
                while True:
                    if self.stopped:
                        return
                    i = self._pick()
                    if i is not None:
                        break
                    self.cond.wait(0.5)
                self.inflight.add(i)
            frame = self.frames[i]
            img, err = None, None
            try:
                img = fetch_frame(frame, self.local_dir, self.remote)
            except Exception as exc:
                err = str(exc)
            with self.cond:
                self.inflight.discard(i)
                if self.stopped:
                    return
                if self.first_pending and self.hold_deadline is None:
                    self.hold_deadline = time.perf_counter() + (1.0 if img is not None else 0.0)
                if img is None:
                    self.failed[i] = err
                else:
                    self.cache[i] = img
                    self.bytes += img.nbytes
                    self.est = max(self.est, img.nbytes)
                    self.info = img.info
                if self.t_done is None and self.complete():
                    self.t_done = time.perf_counter()
            self.changed.emit()

    def _movie_worker(self):
        movie = self.seq.movie
        w, h = movie["size"]
        info = f"{w}x{h} {movie['codec']} {movie['fps']:g}fps"
        reason, i = "past the end of the movie", 0
        reader = movie.pop("reader", None)  # the ffmpeg that read the header, already running
        try:
            if reader is None:
                reader = MovieReader(self.frames[0].path)
            while not self.stopped and i < self.n:
                arr = reader.read()
                if arr is None:
                    break
                img = Image(arr, False, info)
                with self.cond:
                    if self.bytes + img.nbytes > self.limit:
                        reason = "RAM limit reached"
                        break
                    self.cache[i] = img
                    self.bytes += img.nbytes
                    self.info = info
                i += 1
                if i == 1 or i % 8 == 0:  # the first frame goes on screen at once
                    self.changed.emit()
        except Exception as exc:
            reason = str(exc)
        finally:
            if reader is not None:
                reader.close()
        with self.cond:
            if self.stopped:
                return
            for j in range(i, self.n):
                self.failed.setdefault(j, reason)
            self.t_done = time.perf_counter()
        self.changed.emit()

    def get_image(self, idx):
        """Frame from RAM, or decoded on the spot if it was never loaded or was evicted."""
        if idx in self.holes:
            return self.get_image(self.nearest[idx]) if self.mode == "nearest" else self._fill()
        img = self.cache.get(idx)
        if img is not None or self.seq.movie or idx is None:
            return img
        frame = self.frames[idx]
        try:
            return fetch_frame(frame, self.local_dir, self.remote)
        except Exception:
            return None

    def status(self):
        done = len(self.cache)
        secs = (self.t_done or time.perf_counter()) - self.t0
        where = "movie" if self.seq.movie else ("local cache" if self.local_dir else "direct")
        text = f"{done}/{self.n - len(self.holes)} in RAM ({secs:.1f}s, {where})"
        if self.failed:
            text += f", {len(self.failed)} failed"
        if self.seq.missing:
            text += f", {len(self.seq.missing)} missing"
        return text


# --------------------------------------------------------------------------
# GL viewer
# --------------------------------------------------------------------------

VERT = """#version 330
uniform vec4 rect;            // x0, y0, x1, y1 in NDC
out vec2 uv;
void main() {
    vec2 c = vec2(float(gl_VertexID & 1), float((gl_VertexID >> 1) & 1));
    uv = vec2(c.x, 1.0 - c.y);
    gl_Position = vec4(mix(rect.xy, rect.zw, c), 0.0, 1.0);
}
"""

FRAG = """#version 330
in vec2 uv;
out vec4 color;
uniform sampler2D texA;
uniform sampler2D texB;
uniform int hasA;
uniform int hasB;
uniform int mode;             // 0 = A, 1 = B, 2 = wipe, 3 = difference |A - B|
uniform float wipe;           // 0..1 across the image
uniform float wipePx;         // wipe line, framebuffer pixels
uniform int srgbA;
uniform int srgbB;
uniform float bScaleY;        // B's height in A's frame / A's height
uniform int channel;          // 0 = RGB, 1 = R, 2 = G, 3 = B, 4 = A
uniform float gain;           // 2 ^ exposure, applied before the view transform
uniform float gamma;          // applied after it, like a viewer gamma
vec3 toSrgb(vec3 c) {
    c = max(c, vec3(0.0));
    return mix(c * 12.92, 1.055 * pow(c, vec3(1.0 / 2.4)) - 0.055, step(vec3(0.0031308), c));
}
vec4 fetchA() { return hasA == 1 ? texture(texA, uv) : vec4(0.0); }
vec4 fetchB() {
    vec2 ub = vec2(uv.x, (uv.y - 0.5) / bScaleY + 0.5);
    return (hasB == 1 && ub.y >= 0.0 && ub.y <= 1.0) ? texture(texB, ub) : vec4(0.0);
}
vec3 display(vec4 c, int srgb) {
    vec3 rgb = channel == 1 ? vec3(c.r) : channel == 2 ? vec3(c.g) :
               channel == 3 ? vec3(c.b) : channel == 4 ? vec3(c.a) : c.rgb;
    rgb *= gain;
    if (srgb == 1) rgb = toSrgb(rgb);
    if (gamma != 1.0) rgb = pow(max(rgb, vec3(0.0)), vec3(1.0 / gamma));
    return rgb;
}
void main() {
    vec3 c;
    if (mode == 3) {
        c = display(abs(fetchA() - fetchB()), srgbA);
    } else if (mode == 1 || (mode == 2 && uv.x > wipe)) {
        c = display(fetchB(), srgbB);
    } else {
        c = display(fetchA(), srgbA);
    }
    if (mode == 2 && abs(gl_FragCoord.x - wipePx) < 1.0) c = vec3(1.0, 0.75, 0.2);
    color = vec4(c, 1.0);
}
"""


class Texture:
    INTERNAL = {(3, False): GL.GL_RGB8, (4, False): GL.GL_RGBA8,
                (3, True): GL.GL_RGB16F, (4, True): GL.GL_RGBA16F}

    def __init__(self):
        self.id = GL.glGenTextures(1)
        self.key = None
        self.shape = None
        GL.glBindTexture(GL.GL_TEXTURE_2D, self.id)
        GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_WRAP_S, GL.GL_CLAMP_TO_EDGE)
        GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_WRAP_T, GL.GL_CLAMP_TO_EDGE)

    def upload(self, key, img: Image):
        GL.glBindTexture(GL.GL_TEXTURE_2D, self.id)
        if key == self.key:
            return
        GL.glPixelStorei(GL.GL_UNPACK_ALIGNMENT, 1)
        fmt = GL.GL_RGBA if img.c == 4 else GL.GL_RGB
        typ = GL.GL_HALF_FLOAT if img.half else GL.GL_UNSIGNED_BYTE
        ptr = ctypes.c_void_p(img.arr.ctypes.data)
        shape = (img.w, img.h, img.c, img.half)
        if shape != self.shape:
            GL.glTexImage2D(GL.GL_TEXTURE_2D, 0, self.INTERNAL[(img.c, img.half)],
                            img.w, img.h, 0, fmt, typ, ptr)
            self.shape = shape
        else:
            GL.glTexSubImage2D(GL.GL_TEXTURE_2D, 0, 0, 0, img.w, img.h, fmt, typ, ptr)
        GL.glPixelStorei(GL.GL_UNPACK_ALIGNMENT, 4)  # Qt's text drawing expects the default
        self.key = key


class Viewer(QOpenGLWindow):
    # A native GL window inside a container widget: about 0.5 s quicker to start than
    # QOpenGLWidget, which makes Qt rebuild the whole window for OpenGL compositing.
    def __init__(self, player):
        super().__init__()
        self.p = player
        self.zoom = 1.0
        self.panx = 0.0
        self.pany = 0.0
        self.need_fit = True
        self.drag = None
        self.toast_text = ""
        self.toast_timer = QtCore.QTimer(self)
        self.toast_timer.setSingleShot(True)
        self.toast_timer.timeout.connect(self._clear_toast)

    def make_container(self):
        """The widget that holds this native GL window in the layout."""
        w = QtWidgets.QWidget.createWindowContainer(self)
        w.setMinimumSize(320, 180)
        w.setFocusPolicy(QtCore.Qt.ClickFocus)
        return w

    def toast(self, text, ms=1400):
        self.toast_text = text
        self.toast_timer.start(ms)
        self.update()

    def _clear_toast(self):
        self.toast_text = ""
        self.update()

    def _draw_toast(self):
        p = QtGui.QPainter(self)
        f = p.font()
        f.setPointSize(11)
        p.setFont(f)
        r = p.fontMetrics().boundingRect(self.toast_text).adjusted(-12, -6, 12, 6)
        r.moveCenter(QtCore.QPoint(self.width() // 2, 16 + r.height() // 2))
        p.setRenderHint(QtGui.QPainter.Antialiasing)
        p.setPen(QtCore.Qt.NoPen)
        p.setBrush(QtGui.QColor(0, 0, 0, 170))
        p.drawRoundedRect(r, 4, 4)
        p.setPen(QtGui.QColor(255, 255, 255))
        p.drawText(r, QtCore.Qt.AlignCenter, self.toast_text)
        p.end()

    def _draw_note(self, text):
        """A missing-frame label in the bottom-left corner."""
        p = QtGui.QPainter(self)
        f = p.font()
        f.setPointSize(10)
        f.setBold(True)
        p.setFont(f)
        r = p.fontMetrics().boundingRect(text).adjusted(-10, -5, 10, 5)
        r.moveBottomLeft(QtCore.QPoint(12, self.height() - 12))
        p.setRenderHint(QtGui.QPainter.Antialiasing)
        p.setPen(QtCore.Qt.NoPen)
        p.setBrush(QtGui.QColor(150, 40, 30, 210))
        p.drawRoundedRect(r, 4, 4)
        p.setPen(QtGui.QColor(255, 235, 225))
        p.drawText(r, QtCore.Qt.AlignCenter, text)
        p.end()

    # -- geometry (framebuffer pixels, y down)
    def dpr(self):
        return self.devicePixelRatio()

    def fb_size(self):
        d = self.dpr()
        return self.width() * d, self.height() * d

    def image_rect(self):
        w, h = self.p.ref_wh
        W, H = self.fb_size()
        cx, cy = W / 2 + self.panx, H / 2 + self.pany
        hw, hh = w * self.zoom / 2, h * self.zoom / 2
        return cx - hw, cy - hh, cx + hw, cy + hh

    def fit(self, kind):
        if not self.p.ref_wh:
            return
        w, h = self.p.ref_wh
        W, H = self.fb_size()
        self.zoom = {"width": W / w, "height": H / h}.get(kind, min(W / w, H / h))
        self.panx = self.pany = 0.0
        self.update()

    def zoom_about(self, px, py, factor):
        new = min(64.0, max(0.01, self.zoom * factor))
        factor = new / self.zoom
        W, H = self.fb_size()
        ox, oy = px - W / 2, py - H / 2
        self.panx = ox - (ox - self.panx) * factor
        self.pany = oy - (oy - self.pany) * factor
        self.zoom = new
        self.update()

    def zoom_center(self, factor):
        W, H = self.fb_size()
        self.zoom_about(W / 2, H / 2, factor)

    # -- GL
    def initializeGL(self):
        self.vao = GL.glGenVertexArrays(1)
        GL.glBindVertexArray(self.vao)
        self.prog = shaders.compileProgram(
            shaders.compileShader(VERT, GL.GL_VERTEX_SHADER),
            shaders.compileShader(FRAG, GL.GL_FRAGMENT_SHADER),
            validate=False,
        )
        GL.glBindVertexArray(0)
        names = ["rect", "texA", "texB", "hasA", "hasB", "mode", "wipe", "wipePx", "srgbA", "srgbB",
                 "bScaleY", "channel", "gain", "gamma"]
        self.loc = {n: GL.glGetUniformLocation(self.prog, n) for n in names}
        self.tex = [Texture(), Texture()]

    def paintGL(self):
        W, H = self.fb_size()
        GL.glViewport(0, 0, int(W), int(H))
        for cap in (GL.GL_BLEND, GL.GL_SCISSOR_TEST, GL.GL_DEPTH_TEST, GL.GL_STENCIL_TEST):
            GL.glDisable(cap)  # QPainter (toasts) may leave these on
        GL.glClearColor(0.16, 0.16, 0.16, 1.0)
        GL.glClear(GL.GL_COLOR_BUFFER_BIT)
        a = self._draw_image()
        note = self.p.missing_note()
        if note:
            self._draw_note(note)
        if self.toast_text:
            self._draw_toast()
        if a is not None and self.p.timing_file:
            # Diagnostics (--timing=<file>): when the first frame reached the screen.
            with open(self.p.timing_file, "w") as fh:
                fh.write(f"{time.time():.3f} {self.p.master().frames[self.p.cur].num}")
            self.p.timing_file = None
            QtCore.QTimer.singleShot(0, self.p.close)

    def release_gl(self):
        """Free this window's GPU textures (the process may live on in the background)."""
        if not hasattr(self, "prog") or not self.isValid():
            return
        self.makeCurrent()
        GL.glDeleteTextures([t.id for t in self.tex])
        GL.glDeleteProgram(self.prog)
        GL.glDeleteVertexArrays(1, [self.vao])
        self.doneCurrent()
        del self.prog

    def _draw_image(self):
        imgs = [self.p.image_for(0), self.p.image_for(1)]
        if not self.p.ref_wh:
            return None
        if self.need_fit:
            self.need_fit = False
            self.fit("all")
        W, H = self.fb_size()
        x0, y0, x1, y1 = self.image_rect()
        aw, ah = self.p.ref_wh

        GL.glUseProgram(self.prog)
        filt = GL.GL_NEAREST if self.zoom >= 1.0 else GL.GL_LINEAR
        for unit, (img, key) in enumerate(imgs):
            GL.glActiveTexture(GL.GL_TEXTURE0 + unit)
            if img is not None:
                self.tex[unit].upload(key, img)
            else:
                GL.glBindTexture(GL.GL_TEXTURE_2D, self.tex[unit].id)
            GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_MAG_FILTER, filt)
            GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_MIN_FILTER, GL.GL_LINEAR)
        GL.glActiveTexture(GL.GL_TEXTURE0)

        (a, _), (b, _) = imgs
        loc = self.loc
        GL.glUniform4f(loc["rect"], x0 / W * 2 - 1, 1 - y1 / H * 2, x1 / W * 2 - 1, 1 - y0 / H * 2)
        GL.glUniform1i(loc["texA"], 0)
        GL.glUniform1i(loc["texB"], 1)
        GL.glUniform1i(loc["hasA"], int(a is not None))
        GL.glUniform1i(loc["hasB"], int(b is not None))
        GL.glUniform1i(loc["mode"], self.p.view_mode())
        GL.glUniform1i(loc["channel"], self.p.channel)
        GL.glUniform1f(loc["gain"], 2.0 ** self.p.exposure)
        GL.glUniform1f(loc["gamma"], self.p.gamma)
        GL.glUniform1f(loc["wipe"], self.p.wipe)
        GL.glUniform1f(loc["wipePx"], x0 + self.p.wipe * (x1 - x0))
        GL.glUniform1i(loc["srgbA"], int(bool(a is not None and a.linear and self.p.view_srgb)))
        GL.glUniform1i(loc["srgbB"], int(bool(b is not None and b.linear and self.p.view_srgb)))
        bscale = (aw * b.h / b.w) / ah if (b is not None and self.p.loaders[0] is not None) else 1.0
        GL.glUniform1f(loc["bScaleY"], bscale)

        GL.glBindVertexArray(self.vao)
        GL.glDrawArrays(GL.GL_TRIANGLE_STRIP, 0, 4)
        GL.glBindVertexArray(0)
        GL.glUseProgram(0)
        return a if a is not None else b

    # -- mouse
    def _pos(self, e):
        p = e.position()
        d = self.dpr()
        return p.x() * d, p.y() * d

    def _set_wipe(self, x):
        if not self.p.ref_wh:
            return
        x0, _, x1, _ = self.image_rect()
        self.p.wipe = min(1.0, max(0.0, (x - x0) / max(1e-6, x1 - x0)))
        self.update()

    def mousePressEvent(self, e):
        x, y = self._pos(e)
        alt = bool(e.modifiers() & QtCore.Qt.AltModifier)
        if e.button() == QtCore.Qt.MiddleButton:
            self.drag = ["zoom", x, y, x] if alt else ["pan", x, y]
        elif e.button() == QtCore.Qt.LeftButton:
            if alt:
                self.drag = ["pan", x, y]
            elif self.p.view_mode() == 2:
                self.drag = ["wipe"]
                self._set_wipe(x)

    def mouseMoveEvent(self, e):
        x, y = self._pos(e)
        self.p.set_mouse(x, y)
        if not self.drag:
            return
        kind = self.drag[0]
        if kind == "pan":
            self.panx += x - self.drag[1]
            self.pany += y - self.drag[2]
            self.drag[1:] = [x, y]
            self.update()
        elif kind == "zoom":
            factor = math.exp((x - self.drag[3]) * 0.005)
            self.drag[3] = x
            self.zoom_about(self.drag[1], self.drag[2], factor)
        elif kind == "wipe":
            self._set_wipe(x)

    def mouseReleaseEvent(self, e):
        self.drag = None

    def wheelEvent(self, e):
        x, y = self._pos(e)
        self.zoom_about(x, y, 1.0015 ** e.angleDelta().y())

    def keyPressEvent(self, e):
        if not self.p.handle_key(e):
            super().keyPressEvent(e)

    def event(self, e):
        t = e.type()
        if t == QtCore.QEvent.Leave:
            self.p.set_mouse(None, None)
        elif t in (QtCore.QEvent.DragEnter, QtCore.QEvent.DragMove) and e.mimeData().hasUrls():
            e.acceptProposedAction()
            return True
        elif t == QtCore.QEvent.Drop:
            self.p.handle_drop(e.mimeData(), e.position().x() > self.width() / 2)
            e.acceptProposedAction()
            return True
        return super().event(e)


# --------------------------------------------------------------------------
# Timeline
# --------------------------------------------------------------------------

class FrameEdit(QtWidgets.QSpinBox):
    """The box that opens over the current frame number when it is clicked (or Ctrl+G).
    Enter jumps to the typed frame; Escape or clicking elsewhere closes it."""

    def __init__(self, timeline):
        super().__init__(timeline)
        self.setRange(-999999, 9999999)
        self.setKeyboardTracking(False)  # jump on Enter, not on every digit
        self.setButtonSymbols(QtWidgets.QAbstractSpinBox.NoButtons)
        self.setAlignment(QtCore.Qt.AlignCenter)
        self.setFocusPolicy(QtCore.Qt.ClickFocus)
        self.setStyleSheet("QSpinBox { background:#1b1b1b; color:#ffd27a; border:1px solid #ffbe32;"
                           " border-radius:3px; font-weight:bold; padding:0; }")
        self.hide()

    def focusOutEvent(self, e):
        super().focusOutEvent(e)
        self.close_box()

    def close_box(self):
        self.hide()
        self.parent().update()


class Timeline(QtWidgets.QWidget):
    """Cache bar, playhead, in/out marks and frame numbers.

    Rows, top to bottom: in/out tags (when set), the bar (cached frames, plus B's in
    blue), then first frame | current frame | last frame. Click the current frame to
    type one; drag an in/out mark to move it; click or drag anywhere else to scrub.
    """
    TAG_H = 14   # in/out tag row
    BAR_H = 16   # cache bar
    LABEL_H = 16  # frame numbers
    GRAB = 6     # px either side of an in/out line that grabs it

    PLAYHEAD = QtGui.QColor(255, 190, 50)
    MARK = QtGui.QColor(235, 235, 235)

    def __init__(self, player):
        super().__init__()
        self.p = player
        self.setFixedHeight(self.TAG_H + self.BAR_H + self.LABEL_H + 2)
        self.setFocusPolicy(QtCore.Qt.NoFocus)
        self.setMouseTracking(True)
        self.drag = None  # "in", "out" or "seek" while the mouse is down
        self.editor = FrameEdit(self)
        self.editor.valueChanged.connect(self._typed)
        self.setToolTip("")

    @staticmethod
    def _runs(indices):
        runs, start, prev = [], None, None
        for i in sorted(indices):
            if start is None:
                start = prev = i
            elif i == prev + 1:
                prev = i
            else:
                runs.append((start, prev))
                start = prev = i
        if start is not None:
            runs.append((start, prev))
        return runs

    # -- geometry
    def _fw(self):
        master = self.p.master()
        return self.width() / master.n if master is not None else 1.0

    def _bar_top(self):
        return self.TAG_H

    def _label_top(self):
        return self.TAG_H + self.BAR_H + 1

    def _marks(self):
        """{"in": x, "out": x} for the marks that are set."""
        fw, out = self._fw(), {}
        if self.p.in_idx is not None:
            out["in"] = self.p.in_idx * fw
        if self.p.out_idx is not None:
            out["out"] = (self.p.out_idx + 1) * fw
        return out

    def _current_rect(self):
        master = self.p.master()
        text = str(master.frames[self.p.cur].num) if master is not None else ""
        fm = QtGui.QFontMetrics(self._bold())
        w = max(52, fm.horizontalAdvance(text) + 22)
        return QtCore.QRectF((self.width() - w) / 2, self._label_top(), w, self.LABEL_H)

    def _bold(self):
        f = QtGui.QFont(self.font())
        f.setBold(True)
        return f

    # -- drawing
    def paintEvent(self, e):
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.Antialiasing, False)
        w, h = self.width(), self.height()
        p.fillRect(0, 0, w, h, QtGui.QColor(30, 30, 30))
        master = self.p.master()
        if master is None:
            return
        n, fw = master.n, self._fw()
        top, bh = self._bar_top(), self.BAR_H
        p.fillRect(QtCore.QRectF(0, top, w, bh), QtGui.QColor(22, 22, 22))

        def bar(indices, y, hh, color):
            for a, b in self._runs(indices):
                p.fillRect(QtCore.QRectF(a * fw, y, (b - a + 1) * fw, hh), color)

        bar(list(master.inflight), top + 2, 9, QtGui.QColor(170, 150, 40))
        bar(list(master.cache), top + 2, 9, QtGui.QColor(60, 150, 70))
        bar(list(master.failed), top + 2, 9, QtGui.QColor(190, 50, 50))
        bar(list(master.holes), top + 2, 9, QtGui.QColor(120, 45, 40))  # missing frames
        if master.seq.missing and not master.holes:  # "skip": tick where frames were left out
            fr = master.frames
            for i in range(1, n):
                if fr[i].num - fr[i - 1].num > 1:
                    p.fillRect(QtCore.QRectF(i * fw - 1, top, 2, bh), QtGui.QColor(230, 90, 70))
        other = self.p.loaders[1] if master is self.p.loaders[0] else None
        if other is not None:
            cached = set(other.cache)
            got = [i for i in range(n) if self.p.map_idx(other, i) in cached]
            bar(got, top + 12, 3, QtGui.QColor(70, 120, 200))

        # playhead: a block one frame wide (at least 2 px), kept inside the bar so it
        # never covers the frame numbers
        x0 = self.p.cur * fw
        pw = max(2.0, fw)
        if pw > 2:
            fill = QtGui.QColor(self.PLAYHEAD)
            fill.setAlpha(150)
            p.fillRect(QtCore.QRectF(x0, top, pw, bh), fill)
            p.fillRect(QtCore.QRectF(x0, top, 2, bh), self.PLAYHEAD)
            p.fillRect(QtCore.QRectF(x0 + pw - 2, top, 2, bh), self.PLAYHEAD)
        else:
            p.fillRect(QtCore.QRectF(x0 + fw / 2 - 1, top, 2, bh), self.PLAYHEAD)

        # in/out: dim outside the range, a line at each mark, its frame number on a tag
        lo, hi = self.p.play_range()
        marks = self._marks()
        if marks:
            shade = QtGui.QColor(0, 0, 0, 150)
            p.fillRect(QtCore.QRectF(0, top, lo * fw, bh), shade)
            p.fillRect(QtCore.QRectF((hi + 1) * fw, top, w - (hi + 1) * fw, bh), shade)
        p.setFont(self._bold())
        fm = p.fontMetrics()
        tags = {}
        for which, x in marks.items():
            num = master.frames[self.p.in_idx if which == "in" else self.p.out_idx].num
            text = f"{'In' if which == 'in' else 'Out'} {num}"
            tw = fm.horizontalAdvance(text) + 12
            # the tag sits inside the range, hanging off its line: In to the right, Out to the left
            tx = x if which == "in" else x - tw
            tags[which] = [tx, tw, text, x]
        if "in" in tags and "out" in tags:
            a, b = tags["in"], tags["out"]
            if a[0] + a[1] > b[0]:  # too close: flip both to the outside
                a[0], b[0] = a[3] - a[1], b[3]
        for which, (tx, tw, text, x) in tags.items():
            tx = min(max(0.0, tx), w - tw)
            active = self.drag == which
            p.fillRect(QtCore.QRectF(x - 1, 0, 2, top + bh), self.MARK)
            r = QtCore.QRectF(tx, 0, tw, self.TAG_H - 1)
            p.fillRect(r, QtGui.QColor(255, 210, 120) if active else self.MARK)
            p.setPen(QtGui.QColor(20, 20, 20))
            p.drawText(r, QtCore.Qt.AlignCenter, text)

        # frame numbers: first and last of the clip at the ends, the current one in the middle
        ly = self._label_top()
        p.setFont(self.font())
        p.setPen(QtGui.QColor(150, 150, 150))
        cur = self._current_rect()
        first, last = str(master.frames[0].num), str(master.frames[-1].num)
        lfm = p.fontMetrics()
        if lfm.horizontalAdvance(first) + 8 < cur.left():
            p.drawText(QtCore.QRectF(4, ly, w - 8, self.LABEL_H), QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter, first)
        if w - lfm.horizontalAdvance(last) - 8 > cur.right():
            p.drawText(QtCore.QRectF(4, ly, w - 8, self.LABEL_H), QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter, last)
        if not self.editor.isVisible():
            hover = self.underMouse() and cur.contains(self.mapFromGlobal(QtGui.QCursor.pos()).toPointF())
            p.setRenderHint(QtGui.QPainter.Antialiasing, True)
            p.setPen(QtGui.QPen(self.PLAYHEAD if hover else QtGui.QColor(110, 90, 40), 1))
            p.setBrush(QtGui.QColor(60, 48, 20) if hover else QtGui.QColor(40, 34, 22))
            p.drawRoundedRect(cur.adjusted(0.5, 0.5, -0.5, -0.5), 3, 3)
            p.setFont(self._bold())
            p.setPen(QtGui.QColor(255, 210, 120))
            p.drawText(cur, QtCore.Qt.AlignCenter, str(master.frames[self.p.cur].num))

    # -- typing a frame number
    def edit_frame(self):
        master = self.p.master()
        if master is None:
            return
        self.editor.blockSignals(True)
        self.editor.setValue(master.frames[self.p.cur].num)
        self.editor.blockSignals(False)
        self.editor.setGeometry(self._current_rect().toAlignedRect().adjusted(-6, 0, 6, 0))
        self.editor.show()
        self.editor.setFocus()
        self.editor.selectAll()
        self.update()

    def _typed(self, num):
        self.p.goto_frame_number(num)

    # -- mouse
    def _idx_at(self, x):
        master = self.p.master()
        return min(master.n - 1, max(0, int(x / max(1, self.width()) * master.n)))

    def _mark_at(self, pos):
        """The in/out mark under the mouse: its line, or its tag."""
        best = None
        for which, x in self._marks().items():
            d = abs(pos.x() - x)
            if d <= self.GRAB and (best is None or d < best[1]):
                best = (which, d)
        if best is None and pos.y() < self.TAG_H:  # on a tag
            master = self.p.master()
            fm = QtGui.QFontMetrics(self._bold())
            for which, x in self._marks().items():
                num = master.frames[self.p.in_idx if which == "in" else self.p.out_idx].num
                tw = fm.horizontalAdvance(f"{'In' if which == 'in' else 'Out'} {num}") + 12
                lo, hi = (x, x + tw) if which == "in" else (x - tw, x)
                if lo <= pos.x() <= hi:
                    return which
        return best[0] if best else None

    def mousePressEvent(self, e):
        if self.p.master() is None or e.button() != QtCore.Qt.LeftButton:
            return
        pos = e.position()
        if self._current_rect().contains(pos):
            self.edit_frame()
            return
        self.drag = self._mark_at(pos) or "seek"
        self._drag_to(pos.x())

    def mouseMoveEvent(self, e):
        if self.p.master() is None:
            return
        pos = e.position()
        if self.drag and e.buttons() & QtCore.Qt.LeftButton:
            self._drag_to(pos.x())
            return
        if self._current_rect().contains(pos):
            self.setCursor(QtCore.Qt.IBeamCursor)
            self.setToolTip(f"Click to type a frame number  [{self.p._keys_for('goto_frame')}]")
        elif self._mark_at(pos):
            self.setCursor(QtCore.Qt.SizeHorCursor)
            self.setToolTip("Drag to move")
        else:
            self.unsetCursor()
            self.setToolTip("")
        self.update()

    def leaveEvent(self, e):
        self.update()

    def mouseReleaseEvent(self, e):
        which, self.drag = self.drag, None
        if which in ("in", "out"):
            lo, hi = self.p.play_range()
            master = self.p.master()
            self.p.toast(f"Playing {master.frames[lo].num}-{master.frames[hi].num}")
        self.update()

    def _drag_to(self, x):
        master = self.p.master()
        if self.drag == "seek":
            self.p.seek(self._idx_at(x))
            return
        fw = self._fw()
        if self.drag == "in":
            idx = int(round(x / fw))
            limit = self.p.out_idx if self.p.out_idx is not None else master.n - 1
            self.p.set_in_out(min(max(0, idx), limit), self.p.out_idx)
            shown = self.p.in_idx
        else:
            idx = int(round(x / fw)) - 1
            limit = self.p.in_idx if self.p.in_idx is not None else 0
            self.p.set_in_out(self.p.in_idx, max(min(master.n - 1, idx), limit))
            shown = self.p.out_idx
        if not self.p.playing:  # show the frame the mark is on while dragging
            self.p.seek(shown)


# --------------------------------------------------------------------------
# Main window
# --------------------------------------------------------------------------

def _watch_dialog(title, seen, timeout=60.0):
    """Note when a native dialog with this title shows up (for the export log)."""
    find = ctypes.windll.user32.FindWindowW
    find.restype = ctypes.c_void_p
    t = time.perf_counter()
    while "closed" not in seen and time.perf_counter() - t < timeout:
        if find("#32770", title):
            seen["shown"] = time.perf_counter()
            return
        time.sleep(0.01)


def _log_export(job, err):
    """One line per export: how long each step took. If an export ever seems to hang,
    this shows which step it was."""
    t = job.times
    def gap(a, b):
        return f"{t[b] - t[a]:.2f}s" if t.get(a) and t.get(b) else "-"
    t["end"] = time.perf_counter()
    line = (f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {os.path.basename(job.out)}  {job.n} frames  "
            f"button->dialog shown {gap('button', 'dialog_shown')}  dialog open {gap('dialog_shown', 'saved')}  "
            f"save->encoder started {gap('saved', 'encoder')}  ->first frame {gap('saved', 'first_frame')}  "
            f"total after save {gap('saved', 'end')}  {'cancelled' if job.cancelled else (err or 'ok')}\n")
    try:
        os.makedirs(os.path.dirname(EXPORT_LOG), exist_ok=True)
        with open(EXPORT_LOG, "a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


class ToolbarSeparator(QtWidgets.QFrame):
    """A thin vertical line between tool groups, with room either side (less when compact)."""

    def __init__(self):
        super().__init__()
        self.setFrameShape(QtWidgets.QFrame.VLine)
        self.setStyleSheet("color:#444;")
        self.set_compact(False)

    def set_compact(self, compact):
        self.setFixedWidth(7 if compact else 13)


class ToolbarWidget(QtWidgets.QWidget):
    """The tool bar. It never forces the window wider: as it narrows it tells the
    player to compact or fold tools (Player._fit_toolbar)."""

    def __init__(self, on_resize):
        super().__init__()
        self.on_resize = on_resize
        self.setSizePolicy(QtWidgets.QSizePolicy.Ignored, QtWidgets.QSizePolicy.Fixed)

    def sizeHint(self):
        return QtCore.QSize(200, super().sizeHint().height())

    def minimumSizeHint(self):
        return QtCore.QSize(0, super().minimumSizeHint().height())

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.on_resize(e.size().width())


class Player(QtWidgets.QMainWindow):
    def __init__(self, cfg, force_copy=False):
        super().__init__()
        self.cfg = cfg
        self.force_copy = force_copy
        self.loaders = [None, None]
        self.retired = []
        self.cur = 0
        self.pos = 0
        self.playing = False
        self.speed = 1.0
        self.fps = float(cfg["fps"])
        self.mode = 0
        self.wipe = 0.5
        self.view_srgb = True
        self.ref_wh = None
        self.anchor_t = 0.0
        self.anchor_i = 0
        self.offset = 0  # B frame number = A frame number + offset
        self.exporting = None
        self.timing_file = None
        self.channel = 0       # 0 RGB, 1 R, 2 G, 3 B, 4 A
        self.exposure = 0.0    # stops
        self.gamma = 1.0
        self.loop = True
        self.in_idx = None
        self.out_idx = None
        mode = cfg.get("missing_frames", "nearest")
        self.missing_mode = mode if mode in MISSING_MODES else "nearest"
        self.missing_dismissed = set()  # sequences whose missing-frames notice was closed
        self.mouse = None
        self.shown = collections.deque()
        cfg["keys"] = {k: v for k, v in cfg["keys"].items() if hasattr(self, "act_" + k)}
        self.keymap = self._build_keymap(cfg["keys"])

        self.viewer = Viewer(self)
        self.timeline = Timeline(self)
        self.info = QtWidgets.QLabel()
        self.info.setMinimumWidth(1)  # long file names get cut off rather than widen the window
        self.info.setStyleSheet("color:#bbb; font-family:Consolas,monospace;")
        self.state = QtWidgets.QLabel()
        self.state.setMinimumWidth(1)
        self.state.setStyleSheet("color:#eee; font-family:Consolas,monospace;")
        self.state.setAlignment(QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter)
        self.fps_box = FpsBox()
        self.fps_box.setRange(1, 120)
        self.fps_box.setDecimals(3)
        self.fps_box.setValue(self.fps)
        self.fps_box.setSuffix(" fps")
        self.fps_box.setAlignment(QtCore.Qt.AlignCenter)
        self.fps_box.setFixedWidth(84)
        self.fps_box.setButtonSymbols(QtWidgets.QAbstractSpinBox.NoButtons)
        self.fps_box.setToolTip("Frame rate: type a value, or use - / + to step through standard rates")
        self.fps_box.setFocusPolicy(QtCore.Qt.ClickFocus)
        self.fps_box.valueChanged.connect(self._set_fps)
        self.fps_box.editingFinished.connect(lambda: self.setFocus())
        self.fps_down = self._fps_button("−", "Lower frame rate", -1)
        self.fps_up = self._fps_button("+", "Raise frame rate", 1)

        bar = QtWidgets.QHBoxLayout()
        bar.setContentsMargins(6, 0, 6, 4)
        bar.setSpacing(2)
        self.missing_btn = QtWidgets.QPushButton()
        self.missing_btn.setFocusPolicy(QtCore.Qt.NoFocus)
        self.missing_btn.setStyleSheet("QPushButton { color:#ff8a6b; }")
        self.missing_btn.setToolTip("Frames are missing from this sequence: click to choose how they show")
        self.missing_btn.clicked.connect(lambda: self._update_missing_ui(force_show=True))
        self.missing_btn.hide()
        self.mp4_btn = QtWidgets.QPushButton(" To MP4")
        self.mp4_btn.setIcon(self.style().standardIcon(QtWidgets.QStyle.SP_DialogSaveButton))
        self.mp4_btn.setToolTip("Export what's on screen (A, B or the A|B wipe) as an H.264 MP4  (Ctrl+E)")
        self.mp4_btn.setFocusPolicy(QtCore.Qt.NoFocus)
        self.mp4_btn.clicked.connect(self.act_export_mp4)
        self.pixel = QtWidgets.QLabel()
        self.pixel.setStyleSheet("color:#9cf; font-family:Consolas,monospace;")
        self.pixel.setAlignment(QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter)
        right = QtWidgets.QVBoxLayout()
        right.setSpacing(0)
        right.addWidget(self.pixel)
        right.addWidget(self.state)
        bar.addWidget(self.info, 1)
        bar.addLayout(right)
        bar.addSpacing(8)
        bar.addWidget(self.missing_btn)
        bar.addWidget(self.mp4_btn)
        bar.addSpacing(8)
        bar.addWidget(self.fps_down)
        bar.addWidget(self.fps_box)
        bar.addWidget(self.fps_up)
        self.toolbar = self._build_toolbar()

        # Frame number field: opens over the current frame number on the timeline.
        self.frame_box = self.timeline.editor

        self.tools_toggle = QtWidgets.QToolButton()
        self.tools_toggle.setFocusPolicy(QtCore.Qt.NoFocus)
        self.tools_toggle.setFixedSize(24, 30)
        self.tools_toggle.clicked.connect(lambda: self._show_tools(not self.toolbar.isVisible()))

        timeline_row = QtWidgets.QHBoxLayout()
        timeline_row.setContentsMargins(0, 0, 4, 0)
        timeline_row.setSpacing(4)
        timeline_row.addWidget(self.tools_toggle)
        timeline_row.addWidget(self.timeline, 1)

        central = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(central)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(2)
        self.viewer_box = self.viewer.make_container()
        lay.addWidget(self.viewer_box, 1)
        lay.addWidget(self.toolbar)
        self.missing_bar = self._build_missing_bar()
        lay.addWidget(self.missing_bar)
        lay.addLayout(timeline_row)
        lay.addLayout(bar)
        self.setCentralWidget(central)
        self.setAcceptDrops(True)
        self.setFocusPolicy(QtCore.Qt.StrongFocus)
        self.resize(1600, 960)
        if os.path.exists(ICON_PATH):
            self.setWindowIcon(QtGui.QIcon(ICON_PATH))
        self.settings = QtCore.QSettings("RamPlayer", "RamPlayer")
        self._show_tools(self.settings.value("show_tools", True, type=bool))

        self.timer = QtCore.QTimer(self)
        self.timer.setTimerType(QtCore.Qt.PreciseTimer)
        self.timer.timeout.connect(self._tick)
        self.timer.start(2)
        self.status_timer = QtCore.QTimer(self)
        self.status_timer.timeout.connect(self._update_status)
        self.status_timer.start(250)
        self._update_status()

    # -- tool bar
    def _keys_for(self, action):
        seqs = self.cfg["keys"].get(action) or []
        return ", ".join([seqs] if isinstance(seqs, str) else seqs)

    def _tool(self, action, text=None, icon=None, tip="", checkable=False, width=None, color=None):
        b = QtWidgets.QToolButton()
        if isinstance(icon, str):
            b.setIcon(transport_icon(icon))
            b.setIconSize(QtCore.QSize(18, 18))
        elif icon is not None:
            b.setIcon(self.style().standardIcon(icon))
        if text:
            b.setText(text)
        if icon is not None and text:
            b.setToolButtonStyle(QtCore.Qt.ToolButtonTextBesideIcon)
        b.setCheckable(checkable)
        b.setAutoRaise(True)
        b.setFocusPolicy(QtCore.Qt.NoFocus)
        b.setMinimumHeight(26)
        if width:
            b.setFixedWidth(width)
        if color:
            b.setStyleSheet(f"QToolButton {{ color:{color}; font-weight:bold; }}")
        keys = self._keys_for(action)
        b.setToolTip(tip + (f"   [{keys}]" if keys else ""))
        b.clicked.connect(lambda: self._run(action))
        return b

    def _run(self, action):
        getattr(self, "act_" + action)()
        self._sync_toolbar()

    def _build_toolbar(self):
        S = QtWidgets.QStyle
        t = self._tool
        self.tb = {
            "open_a": t("open_a", " A", S.SP_DialogOpenButton, "Open sequence or movie as A"),
            "open_b": t("open_b", " B", S.SP_DialogOpenButton, "Open sequence or movie as B"),
            "first_frame": t("first_frame", None, "first", "First frame (or in point)", width=30),
            "prev_frame": t("prev_frame", None, "prev", "Back one frame", width=30),
            "play_pause": t("play_pause", None, "play", "Play / pause", width=40),
            "next_frame": t("next_frame", None, "next", "Forward one frame", width=30),
            "last_frame": t("last_frame", None, "last", "Last frame (or out point)", width=30),
            "loop": t("loop", " Loop", S.SP_BrowserReload, "Loop on / play once", checkable=True),
            "speed_down": t("speed_down", "−", None, "Slower (0.25 steps)", width=24),
            "speed_reset": t("speed_reset", "1.00x", None, "Playback speed: click for 1x", width=52),
            "speed_up": t("speed_up", "+", None, "Faster (0.25 steps)", width=24),
            "set_in": t("set_in", "In", None, "Set in point at this frame"),
            "set_out": t("set_out", "Out", None, "Set out point at this frame"),
            "clear_in_out": t("clear_in_out", "✕", None, "Clear in/out", width=24),
            "wipe": t("wipe", "Wipe", None, "A | B wipe", checkable=True),
            "flip_ab": t("flip_ab", "A/B", None, "Show A or B full frame", checkable=True),
            "difference": t("difference", "Diff", None, "Difference |A - B|", checkable=True),
            "swap_ab": t("swap_ab", "Swap", None, "Swap A and B"),
            "version_prev_b": t("version_prev_b", "◀ v", None, "Load the previous version as B"),
            "version_next_b": t("version_next_b", "v ▶", None, "Load the next version as B"),
            "channel_r": t("channel_r", "R", None, "Red channel", True, 26, "#ff6b6b"),
            "channel_g": t("channel_g", "G", None, "Green channel", True, 26, "#6bdc6b"),
            "channel_b": t("channel_b", "B", None, "Blue channel", True, 26, "#6ba8ff"),
            "channel_a": t("channel_a", "A", None, "Alpha channel", True, 26, "#dddddd"),
            "exposure_down": t("exposure_down", "−", None, "Exposure down 0.25 stop", width=24),
            "reset_exposure": t("reset_grade", "Exp +0.00", None, "Exposure in stops: click to reset", width=76),
            "exposure_up": t("exposure_up", "+", None, "Exposure up 0.25 stop", width=24),
            "gamma_down": t("gamma_down", "−", None, "Gamma down", width=24),
            "reset_gamma": t("reset_grade", "γ 1.00", None, "Gamma: click to reset", width=60),
            "gamma_up": t("gamma_up", "+", None, "Gamma up", width=24),
            "fit_width": t("fit_width", "Fit W", None, "Fit width"),
            "fit_height": t("fit_height", "Fit H", None, "Fit height"),
            "zoom_100": t("zoom_100", "1:1", None, "100%"),
            "help": t("help", "?", None, "All keys", width=24),
        }
        # Three sections: the transport buttons sit in the exact middle of the bar,
        # the rest fill out to the left and right edges. Each group has a name so it
        # can be folded into the » menu when the window is too narrow (see _fit_toolbar).
        left = [("open", ["open_a", "open_b"]),
                ("compare", ["wipe", "flip_ab", "difference", "swap_ab"]),
                ("versions", ["version_prev_b", "version_next_b"]),
                None,  # stretch: what follows hugs the middle
                ("in_out", ["set_in", "set_out", "clear_in_out"]),
                ("speed", ["speed_down", "speed_reset", "speed_up"])]
        middle = [("transport", ["first_frame", "prev_frame", "play_pause", "next_frame", "last_frame"])]
        right = [("loop", ["loop"]),
                 ("channels", ["channel_r", "channel_g", "channel_b", "channel_a"]),
                 ("exposure", ["exposure_down", "reset_exposure", "exposure_up"]),
                 ("gamma", ["gamma_down", "reset_gamma", "gamma_up"]),
                 None,
                 ("fit", ["fit_width", "fit_height", "zoom_100"]),
                 ("help", ["help"])]
        self.tb_groups = {}   # name -> [buttons]
        self.tb_seps = []     # (separator, section, position) for _fit_toolbar
        self.tb_sections = []

        def section(groups):
            box = QtWidgets.QHBoxLayout()
            box.setContentsMargins(0, 0, 0, 0)
            box.setSpacing(1)
            entries = []
            for group in groups:
                if group is None:
                    box.addStretch(1)
                    entries.append(None)
                    continue
                name, members = group
                sep = ToolbarSeparator()
                box.addWidget(sep)
                for m in members:
                    box.addWidget(self.tb[m])
                self.tb_groups[name] = [self.tb[m] for m in members]
                entries.append((name, sep))
            self.tb_sections.append((box, entries))
            return box

        # the » menu: whatever doesn't fit
        self.tb_more = QtWidgets.QToolButton()
        self.tb_more.setText("»")
        self.tb_more.setAutoRaise(True)
        self.tb_more.setFocusPolicy(QtCore.Qt.NoFocus)
        self.tb_more.setMinimumHeight(26)
        self.tb_more.setFixedWidth(26)
        self.tb_more.setToolTip("More tools (the window is too narrow to show them all)")
        self.tb_more.setPopupMode(QtWidgets.QToolButton.InstantPopup)
        self.tb_more.setStyleSheet("QToolButton::menu-indicator { image:none; width:0; }")
        more_menu = QtWidgets.QMenu(self.tb_more)
        more_menu.aboutToShow.connect(lambda: self._fill_more_menu(more_menu))
        self.tb_more.setMenu(more_menu)
        self.tb_more.hide()

        w = ToolbarWidget(self._fit_toolbar)
        grid = QtWidgets.QGridLayout(w)
        grid.setSizeConstraint(QtWidgets.QLayout.SetNoConstraint)  # don't set the bar's minimum width
        grid.setContentsMargins(6, 2, 6, 0)
        grid.setHorizontalSpacing(6)
        grid.addLayout(section(left), 0, 0)
        grid.addWidget(ToolbarSeparator(), 0, 1)
        grid.addLayout(section(middle), 0, 2)
        grid.addWidget(ToolbarSeparator(), 0, 3)
        right_box = section(right)
        right_box.addWidget(self.tb_more)
        grid.addLayout(right_box, 0, 4)
        grid.setColumnStretch(0, 1)  # equal stretch either side keeps the middle centred
        grid.setColumnStretch(4, 1)
        self._toolbar_grid = grid
        self.tb_short = False
        self.tb_hidden = []
        return w

    # Fold order when the window narrows: first make everything compact, then move
    # groups into the » menu, least used first. The transport buttons always stay.
    TOOLBAR_FOLD = ["versions", "gamma", "speed", "fit", "help", "channels", "exposure",
                    "compare", "in_out", "loop", "open"]

    def _apply_toolbar(self, short, hidden):
        self.tb_short = short
        self.tb_hidden = hidden
        for name, buttons in self.tb_groups.items():
            for b in buttons:
                b.setVisible(name not in hidden)
        for box, entries in self.tb_sections:
            seen = False  # a separator only between two visible groups of one stretch run
            for e in entries:
                if e is None:
                    seen = False
                    continue
                name, sep = e
                sep.set_compact(short)
                sep.setVisible(seen and name not in hidden)
                seen = seen or name not in hidden
        for b, (full_w, short_w) in self._tb_widths().items():
            b.setFixedWidth(short_w if short else full_w)
        self.tb["loop"].setText("" if short else " Loop")
        self.tb["open_a"].setText("A" if short else " A")
        self.tb["open_b"].setText("B" if short else " B")
        self.tb_more.setVisible(bool(hidden))
        self._toolbar_grid.setHorizontalSpacing(2 if short else 6)
        self._sync_toolbar()

    def _tb_widths(self):
        tb = self.tb
        return {tb["reset_exposure"]: (76, 50), tb["reset_gamma"]: (60, 46), tb["speed_reset"]: (52, 44),
                tb["play_pause"]: (40, 34), tb["first_frame"]: (30, 26), tb["prev_frame"]: (30, 26),
                tb["next_frame"]: (30, 26), tb["last_frame"]: (30, 26)}

    def _toolbar_needs(self):
        """(width the bar needs with the middle exactly centred, wider side 0=left 1=right)."""
        g = self._toolbar_grid
        (lbox, _), (mbox, _), (rbox, _) = self.tb_sections
        for box in (lbox, mbox, rbox):
            box.invalidate()
        lw, rw = lbox.minimumSize().width(), rbox.minimumSize().width()
        m = g.contentsMargins()
        need = 2 * max(lw, rw) + mbox.minimumSize().width() + 2 * 13 + 4 * g.horizontalSpacing() + m.left() + m.right()
        return need, (0 if lw >= rw else 1)

    def _fit_toolbar(self, width=None):
        if not hasattr(self, "tb_groups"):
            return
        width = self.toolbar.width() if width is None else width
        bar = self.toolbar
        bar.setUpdatesEnabled(False)
        try:
            self._apply_toolbar(False, [])
            if self._toolbar_needs()[0] > width:
                self._apply_toolbar(True, [])
            side_of = {name: i for i, (_, entries) in enumerate((self.tb_sections[0], self.tb_sections[2]))
                       for e in entries if e for name in [e[0]]}
            hidden = []
            while True:
                need, wider = self._toolbar_needs()
                if need <= width:
                    break
                left = [n for n in self.TOOLBAR_FOLD if n not in hidden]
                if not left:
                    break
                # fold the least-used group from the wider side, so both sides stay full
                pick = next((n for n in left if side_of.get(n) == wider), left[0])
                hidden.append(pick)
                self._apply_toolbar(True, hidden)
        finally:
            bar.setUpdatesEnabled(True)

    def _fill_more_menu(self, menu):
        menu.clear()
        first = True
        for name in self.TOOLBAR_FOLD:
            if name not in self.tb_hidden:
                continue
            if not first:
                menu.addSeparator()
            first = False
            for b in self.tb_groups[name]:
                tip = b.toolTip()
                label, _, keys = tip.partition("   [")
                act = menu.addAction(label)
                if keys:
                    act.setShortcut(QtGui.QKeySequence(keys.rstrip("]").split(",")[0].strip()))
                    act.setShortcutVisibleInContextMenu(True)
                if b.isCheckable():
                    act.setCheckable(True)
                    act.setChecked(b.isChecked())
                act.setEnabled(b.isEnabled())
                act.triggered.connect(b.click)

    def _show_tools(self, show):
        self.toolbar.setVisible(show)
        self.tools_toggle.setArrowType(QtCore.Qt.DownArrow if show else QtCore.Qt.UpArrow)
        self.tools_toggle.setToolTip("Hide tool bar" if show else "Show tool bar")
        if hasattr(self, "settings"):
            self.settings.setValue("show_tools", show)

    def _sync_toolbar(self):
        if not hasattr(self, "tb"):
            return
        tb, S = self.tb, QtWidgets.QStyle
        if tb["play_pause"].property("playing") != self.playing:
            tb["play_pause"].setIcon(transport_icon("pause" if self.playing else "play"))
            tb["play_pause"].setProperty("playing", self.playing)
        tb["loop"].setChecked(self.loop)
        tb["speed_reset"].setText(f"{self.speed:.2f}x")
        both = bool(self.loaders[0] and self.loaders[1])
        mode = self.view_mode()
        for name, m in (("wipe", 2), ("flip_ab", 1), ("difference", 3)):
            tb[name].setChecked(both and mode == m)
        tb["flip_ab"].setText("B" if both and mode == 1 else "A/B")
        for name in ("wipe", "flip_ab", "difference", "swap_ab"):
            tb[name].setEnabled(both)
        for i, name in enumerate(("channel_r", "channel_g", "channel_b", "channel_a"), 1):
            tb[name].setChecked(self.channel == i)
        tb["reset_exposure"].setText(f"{self.exposure:+.2f}" if getattr(self, "tb_short", False) else f"Exp {self.exposure:+.2f}")
        tb["reset_gamma"].setText(f"γ {self.gamma:.2f}")

    def goto_frame_number(self, num):
        master = self.master()
        if master is None:
            return
        nums = [f.num for f in master.frames]
        idx = master.num_to_idx.get(num)
        if idx is None:  # not a frame in this clip: nearest one
            idx = min(range(len(nums)), key=lambda i: abs(nums[i] - num))
        self.playing = False
        self.seek(idx)
        self._sync_toolbar()

    def act_goto_frame(self):
        self.timeline.edit_frame()

    # -- keys
    @staticmethod
    def _build_keymap(keys):
        km = {}
        for action, seqs in keys.items():
            for s in ([seqs] if isinstance(seqs, str) else seqs):
                if s == "+":
                    km[int(QtCore.Qt.Key_Plus)] = action
                    continue
                ks = QtGui.QKeySequence(s)
                if ks.count():
                    km[ks[0].toCombined()] = action
        return km

    def handle_key(self, ev) -> bool:
        mods = ev.modifiers().value & ~QtCore.Qt.KeypadModifier.value
        combo = int(ev.key()) | mods
        action = self.keymap.get(combo)
        if action is None:
            action = self.keymap.get(combo & ~QtCore.Qt.ShiftModifier.value)
        if action is None or not hasattr(self, "act_" + action):
            return False
        repeatable = ("next_frame", "prev_frame", "zoom_in", "zoom_out",
                      "exposure_up", "exposure_down", "gamma_up", "gamma_down")
        if ev.isAutoRepeat() and action not in repeatable:
            return True
        getattr(self, "act_" + action)()
        self._sync_toolbar()
        return True

    # -- sequence management
    def master(self):
        return self.loaders[0] or self.loaders[1]

    def open(self, slot, path, keep_view=False, found=None):
        """Load a sequence or movie into A (slot 0) or B (slot 1).

        keep_view (used when stepping versions): stay on the same frame number,
        zoom and in/out range instead of starting fresh.
        found: a future already looking the sequence up (see prefetch).
        """
        try:
            seq = found.result() if found is not None else find_sequence(path)
        except Exception as exc:
            QtWidgets.QMessageBox.warning(self, "RamPlayer", str(exc))
            return False
        old = self.loaders[slot]
        old_master = self.master()
        nums = None
        if old_master is not None:
            lo, hi = self.play_range()
            nums = (old_master.frames[self.cur].num, old_master.frames[lo].num, old_master.frames[hi].num,
                    self.in_idx is not None, self.out_idx is not None)
        if old is not None:
            old.stop()
            self.retired.append(old)
        # Load the frame that will be on screen first: the one you clicked, or the
        # frame the other side is showing when stepping versions / adding a B.
        start_num = seq.frames[start_index(seq, path)].num
        if nums and (keep_view or slot == 1) and seq.frames[0].num <= nums[0] <= seq.frames[-1].num:
            start_num = nums[0]
        frames = frames_for(seq, self.missing_mode) if not seq.movie else seq.frames
        start = next((i for i, f in enumerate(frames) if f.num >= start_num), 0)
        loader = Loader(seq, self.cfg, self.force_copy, start=start, mode=self.missing_mode, frames=frames)
        loader.changed.connect(self._on_loaded)
        self.loaders[slot] = loader
        active = [l for l in self.loaders if l]
        for l in active:
            l.set_limit(self.cfg["ram_limit_gb"] * GB / len(active))
        if loader is self.master():
            if keep_view and nums:
                cur_num, in_num, out_num, has_in, has_out = nums
                self.cur = loader.num_to_idx.get(cur_num, 0)
                self.in_idx = loader.num_to_idx.get(in_num) if has_in else None
                self.out_idx = loader.num_to_idx.get(out_num) if has_out else None
            else:
                self.cur = start
                self.in_idx = self.out_idx = None
                self.ref_wh = None
                self.viewer.need_fit = True
            if seq.movie:
                self.fps_box.setValue(seq.movie["fps"])
        if slot == 1 and self.mode == 0:
            self.mode = 2
        self._update_offset()
        self._reanchor()
        self._frame_changed()
        self._update_title()
        self._update_missing_ui()
        if seq.movie and loader is self.master() and not keep_view and self.cfg.get("autoplay_movies", True):
            self.playing = True  # play straight away, caching as it goes
            self._sync_toolbar()
        return True

    def _update_offset(self):
        """Match A and B by frame number; if their ranges don't overlap at all
        (a movie from 1 against a render from 1001), line up their first frames."""
        a, b = self.loaders
        self.offset = 0
        if a and b:
            a0, a1 = a.frames[0].num, a.frames[-1].num
            b0, b1 = b.frames[0].num, b.frames[-1].num
            if a1 < b0 or b1 < a0:
                self.offset = b0 - a0

    def map_idx(self, L, i):
        """Index in loader L of the frame shown at master index i."""
        master = self.master()
        if L is master:
            return i
        sign = 1 if master is self.loaders[0] else -1
        return L.num_to_idx.get(master.frames[i].num + sign * self.offset)

    def idx_for(self, slot):
        L, master = self.loaders[slot], self.master()
        if L is None or master is None:
            return None
        return self.map_idx(L, self.cur)

    def image_for(self, slot):
        L = self.loaders[slot]
        idx = self.idx_for(slot)
        if idx is None:
            return None, None
        img = L.image(idx)
        if img is not None and L is self.master() and idx not in L.holes:
            self.ref_wh = (img.w, img.h)
        if img is not None and L.first_pending:
            QtCore.QTimer.singleShot(0, L.go)  # after this paint has gone out
        return img, (id(L), idx)

    # -- missing frames
    def _build_missing_bar(self):
        bar = QtWidgets.QFrame()
        bar.setObjectName("missingBar")
        bar.setStyleSheet("#missingBar { background:#3a2a1c; border-top:1px solid #6b4a2a; }"
                          "QLabel { color:#ffcf9a; }")
        row = QtWidgets.QHBoxLayout(bar)
        row.setContentsMargins(10, 3, 6, 3)
        row.setSpacing(4)
        self.missing_label = QtWidgets.QLabel()
        self.missing_label.setMinimumWidth(1)
        row.addWidget(self.missing_label, 1)
        row.addWidget(QtWidgets.QLabel("Show them as:"))
        self.missing_group = QtWidgets.QButtonGroup(bar)
        self.missing_buttons = {}
        tips = {"nearest": "Hold the nearest frame that exists (like Nuke's 'nearest frame')",
                "black": "Show a black frame", "checkerboard": "Show a checkerboard",
                "skip": "Leave the gaps out: play only the frames that exist"}
        for mode, text in MISSING_MODES.items():
            b = QtWidgets.QToolButton()
            b.setText(text)
            b.setCheckable(True)
            b.setAutoRaise(True)
            b.setFocusPolicy(QtCore.Qt.NoFocus)
            b.setToolTip(tips[mode])
            b.clicked.connect(lambda _=False, m=mode: self.set_missing_mode(m))
            self.missing_group.addButton(b)
            self.missing_buttons[mode] = b
            row.addWidget(b)
        row.addSpacing(10)
        self.missing_default = QtWidgets.QToolButton()
        self.missing_default.setText("Make default")
        self.missing_default.setAutoRaise(True)
        self.missing_default.setFocusPolicy(QtCore.Qt.NoFocus)
        self.missing_default.clicked.connect(self._save_missing_default)
        row.addWidget(self.missing_default)
        close = QtWidgets.QToolButton()
        close.setText("✕")
        close.setAutoRaise(True)
        close.setFocusPolicy(QtCore.Qt.NoFocus)
        close.setToolTip("Hide (the 'missing' button bottom right brings it back)")
        close.clicked.connect(self._dismiss_missing)
        row.addWidget(close)
        bar.hide()
        return bar

    def _missing_loaders(self):
        return [("AB"[s], L) for s, L in enumerate(self.loaders) if L is not None and L.seq.missing]

    def _update_missing_ui(self, force_show=False):
        gaps = self._missing_loaders()
        if not gaps:
            self.missing_bar.hide()
            self.missing_btn.hide()
            return
        both = self.loaders[0] is not None and self.loaders[1] is not None
        parts = []
        for side, L in gaps:
            k = len(L.seq.missing)
            who = f"{side}: " if both else ""
            parts.append(f"{who}{k} frame{'s' if k != 1 else ''} missing ({frame_ranges(L.seq.missing)})")
        self.missing_label.setText("⚠  " + "    ".join(parts))
        self.missing_label.setToolTip("\n".join(f"{side}: {L.seq.label}\nmissing {frame_ranges(L.seq.missing, 60)}"
                                                for side, L in gaps))
        self.missing_buttons[self.missing_mode].setChecked(True)
        is_default = self.cfg.get("missing_frames", "nearest") == self.missing_mode
        self.missing_default.setEnabled(not is_default)
        self.missing_default.setText("Default" if is_default else "Make default")
        total = sum(len(L.seq.missing) for _, L in gaps)
        self.missing_btn.setText(f"{total} missing")
        key = tuple(L.seq.label + L.seq.directory for _, L in gaps)
        if force_show:
            self.missing_dismissed.discard(key)
        show = key not in self.missing_dismissed
        self.missing_bar.setVisible(show)
        self.missing_btn.setVisible(not show)

    def _dismiss_missing(self):
        self.missing_dismissed.add(tuple(L.seq.label + L.seq.directory for _, L in self._missing_loaders()))
        self._update_missing_ui()

    def _save_missing_default(self):
        self.cfg["missing_frames"] = self.missing_mode
        try:
            with open(CONFIG_PATH, encoding="utf-8") as fh:
                data = json.load(fh)
            data["missing_frames"] = self.missing_mode
            with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2)
        except (OSError, ValueError) as exc:
            QtWidgets.QMessageBox.warning(self, "RamPlayer", f"Could not save the setting:\n{exc}")
            return
        self.toast(f"Missing frames: '{MISSING_MODES[self.missing_mode]}' from now on")
        self._update_missing_ui()

    def set_missing_mode(self, mode):
        """Switch how gaps show. Frames already in RAM are kept (no reload)."""
        if mode == self.missing_mode:
            self._update_missing_ui()
            return
        old_master = self.master()
        keep = None
        if old_master is not None:
            num = lambda i: old_master.frames[i].num if i is not None else None
            keep = (num(self.cur), num(self.in_idx), num(self.out_idx))
        self.missing_mode = mode
        for slot, L in enumerate(self.loaders):
            if L is None or not L.seq.missing or L.seq.movie:
                continue
            frames = frames_for(L.seq, mode)
            cur_num = L.frames[self.map_idx(L, self.cur) or 0].num
            start = next((i for i, f in enumerate(frames) if f.num >= cur_num), 0)
            new = Loader(L.seq, self.cfg, self.force_copy, start=start, mode=mode, frames=frames, reuse=L)
            new.changed.connect(self._on_loaded)
            L.stop()
            self.retired.append(L)
            self.loaders[slot] = new
        master = self.master()
        if master is not None and keep is not None:
            def idx(n):  # the same frame number, or the next one that exists
                if n is None:
                    return None
                return master.num_to_idx.get(n, next((i for i, f in enumerate(master.frames) if f.num >= n),
                                                     master.n - 1))
            self.cur, self.in_idx, self.out_idx = idx(keep[0]), idx(keep[1]), idx(keep[2])
        active = [l for l in self.loaders if l]
        for l in active:
            l.set_limit(self.cfg["ram_limit_gb"] * GB / len(active))
        self._update_offset()
        self._reanchor()
        self._frame_changed()
        self._update_status()
        self._update_missing_ui()
        self.toast(f"Missing frames: {MISSING_MODES[mode]}")

    def missing_note(self):
        """Text for the viewer when the frame on screen is a gap, else ''."""
        notes = []
        both = self.loaders[0] is not None and self.loaders[1] is not None
        for s in self._needed_slots():
            L = self.loaders[s]
            idx = self.map_idx(L, self.cur) if L is not None else None
            if idx is None or idx not in L.holes:
                continue
            who = "AB"[s] + ": " if both else ""
            num = L.frames[idx].num
            if L.mode == "nearest":
                notes.append(f"{who}frame {num} missing, showing {L.frames[L.nearest[idx]].num}")
            else:
                notes.append(f"{who}frame {num} missing")
        return "    ".join(notes)

    def view_mode(self):
        """What the viewer shows: 0 A, 1 B, 2 wipe, 3 difference (2/3 need both)."""
        if self.loaders[1] is None:
            return 0
        if self.loaders[0] is None:
            return 1
        return self.mode

    def _needed_slots(self):
        return {0: [0], 1: [1], 2: [0, 1], 3: [0, 1]}[self.view_mode()]

    def play_range(self):
        """(first, last) master index of the in/out range, or the whole clip."""
        master = self.master()
        if master is None:
            return 0, 0
        lo = self.in_idx if self.in_idx is not None else 0
        hi = self.out_idx if self.out_idx is not None else master.n - 1
        lo, hi = min(lo, master.n - 1), min(hi, master.n - 1)
        return (lo, hi) if lo <= hi else (hi, lo)

    def _wrap(self, p):
        lo, hi = self.play_range()
        return lo + (p - lo) % (hi - lo + 1)

    # -- pixel readout
    def set_mouse(self, x, y):
        self.mouse = None if x is None else (x, y)
        self._update_pixel()

    def _update_pixel(self):
        text = ""
        if self.mouse and self.ref_wh and self.master():
            x, y = self.mouse
            x0, y0, x1, y1 = self.viewer.image_rect()
            u, v = (x - x0) / max(1e-6, x1 - x0), (y - y0) / max(1e-6, y1 - y0)
            if 0 <= u < 1 and 0 <= v < 1:
                mode = self.view_mode()
                slots = [0, 1] if mode == 3 else [1 if (mode == 1 or (mode == 2 and u > self.wipe)) else 0]
                parts = []
                for s in slots:
                    img, _ = self.image_for(s)
                    if img is None:
                        continue
                    vv = v
                    if self.loaders[s] is not self.master():
                        aw, ah = self.ref_wh
                        vv = (v - 0.5) / ((aw * img.h / img.w) / ah) + 0.5
                        if not 0 <= vv < 1:
                            continue
                    px, py = int(u * img.w), int(vv * img.h)
                    vals = img.arr[py, px].astype(np.float32)
                    if not img.half:
                        vals = vals / 255.0
                    if not parts:  # Nuke-style coordinates: origin bottom-left
                        parts.append(f"x {px} y {img.h - 1 - py}")
                    parts.append("AB"[s] + "  " + " ".join(f"{c:.4f}" for c in vals))
                text = "   ".join(parts)
        self.pixel.setText(text)

    def _ready(self, i):
        for s in self._needed_slots():
            L = self.loaders[s]
            idx = self.map_idx(L, i)
            if idx is not None and not L.ready(idx):
                return False
        return True

    # -- playback
    def _reanchor(self):
        self.pos = self.cur
        self.anchor_i = self.cur
        self.anchor_t = time.perf_counter()

    def _tick(self):
        master = self.master()
        if not self.playing or master is None:
            return
        now = time.perf_counter()
        lo, hi = self.play_range()
        target = self.anchor_i + int((now - self.anchor_t) * self.fps * self.speed)
        if target <= self.pos:
            return
        if not self.loop and target > hi:
            target = hi  # play once: stop on the last frame of the range
            if target <= self.pos:
                self.playing = False
                return
        if not self._ready(self._wrap(target)):
            if target != self.pos + 1 and self._ready(self._wrap(self.pos + 1)):
                target = self.pos + 1
            else:
                self.anchor_i, self.anchor_t = self.pos, now  # wait for the loader
                return
            self.anchor_i, self.anchor_t = target, now
        self.pos = target
        self.cur = self._wrap(target)
        self._frame_changed()
        self.shown.append(now)
        if not self.loop and self.cur == hi:
            self.playing = False

    def _frame_changed(self):
        for s in (0, 1):
            if self.loaders[s] is not None:
                self.loaders[s].set_playhead(self.idx_for(s))
        self.viewer.update()
        self.timeline.update()
        if self.mouse:
            self._update_pixel()

    def _on_loaded(self):
        self.timeline.update()
        if not self.playing:
            self.viewer.update()

    def seek(self, idx):
        self.cur = idx
        self._reanchor()
        self._frame_changed()

    def _set_fps(self, v):
        self.fps = float(v)
        self._reanchor()

    def _fps_button(self, text, tip, direction):
        b = QtWidgets.QToolButton()
        b.setText(text)
        b.setToolTip(tip)
        b.setFixedSize(26, 24)
        f = b.font()
        f.setPointSize(f.pointSize() + 3)
        f.setBold(True)
        b.setFont(f)
        b.setFocusPolicy(QtCore.Qt.NoFocus)
        b.setAutoRepeat(True)
        b.clicked.connect(lambda: self._step_fps(direction))
        return b

    def _step_fps(self, direction):
        v = self.fps
        if direction > 0:
            nxt = next((p for p in FPS_PRESETS if p > v + 1e-3), v)
        else:
            nxt = next((p for p in reversed(FPS_PRESETS) if p < v - 1e-3), v)
        self.fps_box.setValue(nxt)

    def _update_title(self):
        names = [l.seq.label if l else None for l in self.loaders]
        title = "RamPlayer"
        if names[0]:
            title += f"  -  A: {names[0]}"
        if names[1]:
            title += f"   B: {names[1]}"
        self.setWindowTitle(title)

    def _update_status(self):
        lines = []
        for slot, tag in ((0, "A"), (1, "B")):
            L = self.loaders[slot]
            if L:
                lines.append(f"{tag}: {L.seq.label}  {L.info}  {L.status()}")
        if not lines:
            lines.append("Drop a sequence here (left half = A, right half = B), or Ctrl+O.  F1 for keys.")
        self.info.setText("\n".join(lines))

        now = time.perf_counter()
        while self.shown and now - self.shown[0] > 1.0:
            self.shown.popleft()
        master = self.master()
        frame = master.frames[self.cur].num if master else "-"
        actual = f" ({len(self.shown)})" if self.playing else ""
        view = {0: "A", 1: "B", 2: "A|B", 3: "A-B"}[self.view_mode()]
        ram = sum(l.bytes for l in self.loaders if l) / GB
        extra = ""
        if self.channel:
            extra += f"  [{'RGBA'[self.channel - 1]}]"
        if self.exposure:
            extra += f"  exp {self.exposure:+.2f}"
        if self.gamma != 1.0:
            extra += f"  gamma {self.gamma:.2f}"
        if not self.view_srgb:
            extra += "  raw"
        rng = ""
        if master and (self.in_idx is not None or self.out_idx is not None):
            lo, hi = self.play_range()
            rng = f"  in/out {master.frames[lo].num}-{master.frames[hi].num}"
        self.state.setText(f"f{frame}  {'>' if self.playing else '||'} {self.speed:.2f}x{actual}  "
                           f"{'loop' if self.loop else 'once'}{rng}  {view}{extra}  "
                           f"{self.viewer.zoom * 100:.0f}%  RAM {ram:.1f}GB ")
        self._sync_toolbar()

    # -- actions (names match the keys in config.json)
    def act_play_pause(self):
        if self.master() is None:
            return
        self.playing = not self.playing
        if self.playing:
            lo, hi = self.play_range()
            if not lo <= self.cur <= hi or (not self.loop and self.cur == hi):
                self.cur = lo
                self._frame_changed()
        self._reanchor()
        self.shown.clear()

    def _step(self, d):
        if self.master() is None:
            return
        self.playing = False
        self.seek(self._wrap(self.cur + d))

    def act_next_frame(self):
        self._step(1)

    def act_prev_frame(self):
        self._step(-1)

    def act_first_frame(self):
        if self.master():
            self.playing = False
            self.seek(self.play_range()[0])

    def act_last_frame(self):
        if self.master():
            self.playing = False
            self.seek(self.play_range()[1])

    def toast(self, text):
        self.viewer.toast(text)
        self._update_status()

    # loop and in/out
    def act_loop(self):
        self.loop = not self.loop
        self.toast("Loop on" if self.loop else "Play once (stops at the end)")

    def _set_in_out(self, which):
        master = self.master()
        if master is None:
            return
        if which == "in":
            self.in_idx = self.cur
            if self.out_idx is not None and self.out_idx < self.cur:
                self.out_idx = None
        else:
            self.out_idx = self.cur
            if self.in_idx is not None and self.in_idx > self.cur:
                self.in_idx = None
        lo, hi = self.play_range()
        self._reanchor()
        self.timeline.update()
        self.toast(f"{which.title()} point set: playing {master.frames[lo].num}-{master.frames[hi].num}")

    def set_in_out(self, in_idx, out_idx):
        """Set both marks (master indices, None = clip end), e.g. while dragging one."""
        if (in_idx, out_idx) == (self.in_idx, self.out_idx):
            return
        self.in_idx, self.out_idx = in_idx, out_idx
        self._reanchor()
        self.timeline.update()
        self._update_status()

    def act_set_in(self):
        self._set_in_out("in")

    def act_set_out(self):
        self._set_in_out("out")

    def act_clear_in_out(self):
        self.in_idx = self.out_idx = None
        self._reanchor()
        self.timeline.update()
        self.toast("In/out cleared")

    # channels, exposure, gamma
    def _set_channel(self, c):
        self.channel = 0 if self.channel == c else c  # same key again = back to RGB
        self.viewer.update()
        self.toast("RGB" if self.channel == 0 else f"{'RGBA'[self.channel - 1]} channel")

    def act_channel_r(self):
        self._set_channel(1)

    def act_channel_g(self):
        self._set_channel(2)

    def act_channel_b(self):
        self._set_channel(3)

    def act_channel_a(self):
        self._set_channel(4)

    def _grade(self, exposure=None, gamma=None):
        if exposure is not None:
            self.exposure = round(max(-10.0, min(10.0, exposure)), 2)
        if gamma is not None:
            self.gamma = round(max(0.2, min(4.0, gamma)), 2)
        self.viewer.update()
        self.toast(f"Exposure {self.exposure:+.2f} stops   Gamma {self.gamma:.2f}")

    def act_exposure_up(self):
        self._grade(exposure=self.exposure + 0.25)

    def act_exposure_down(self):
        self._grade(exposure=self.exposure - 0.25)

    def act_gamma_up(self):
        self._grade(gamma=self.gamma + 0.1)

    def act_gamma_down(self):
        self._grade(gamma=self.gamma - 0.1)

    def act_reset_grade(self):
        self._grade(exposure=0.0, gamma=1.0)

    # versions
    def _step_version(self, slot, step):
        """slot 1: load the next/previous version as B (from B if loaded, else from A).
        slot 0: swap A itself to the next/previous version, keeping B."""
        base = self.loaders[slot] or self.loaders[0] or self.loaders[1]
        if base is None:
            return
        path, version = find_version(base.seq, step)
        if path is None:
            if not VERSION_RE.search(os.path.join(base.seq.directory, base.seq.label)):
                self.toast("No v### version number in this path")
            else:
                self.toast(f"No {'newer' if step > 0 else 'older'} version found")
            return
        if self.open(slot, path, keep_view=True):
            if slot == 1 and self.mode not in (2, 3):
                self.mode = 2
            self.toast(f"{'AB'[slot]}: v{version:03d}   {self.loaders[slot].seq.label}")

    def act_version_prev_b(self):
        self._step_version(1, -1)

    def act_version_next_b(self):
        self._step_version(1, 1)

    def act_version_prev_a(self):
        self._step_version(0, -1)

    def act_version_next_a(self):
        self._step_version(0, 1)

    def _set_speed(self, s):
        self.speed = min(4.0, max(0.25, s))
        self._reanchor()
        self._update_status()

    def act_speed_up(self):
        self._set_speed(self.speed + 0.25)

    def act_speed_down(self):
        self._set_speed(self.speed - 0.25)

    def act_speed_reset(self):
        self._set_speed(1.0)

    def act_zoom_in(self):
        self.viewer.zoom_center(2.0)

    def act_zoom_out(self):
        self.viewer.zoom_center(0.5)

    def act_fit_width(self):
        self.viewer.fit("width")

    def act_fit_height(self):
        self.viewer.fit("height")

    def act_zoom_100(self):
        self.viewer.zoom_center(1.0 / self.viewer.zoom)

    def _set_mode(self, m):
        self.mode = m
        self.viewer.update()
        if self.loaders[0] and self.loaders[1]:
            self.toast({0: "A", 1: "B", 2: "Wipe A | B", 3: "Difference |A - B|"}[m])

    def act_wipe(self):
        self._set_mode(0 if self.mode == 2 else 2)

    def act_flip_ab(self):
        self._set_mode(0 if self.mode == 1 else 1)

    def act_difference(self):
        self._set_mode(0 if self.mode == 3 else 3)

    def act_swap_ab(self):
        if self.loaders[0] and self.loaders[1]:
            other_idx = self.map_idx(self.loaders[1], self.cur)
            self.loaders.reverse()
            self._update_offset()
            self.cur = other_idx if other_idx is not None else 0
            self.ref_wh = None
            self._reanchor()
            self._frame_changed()
            self._update_title()

    def act_toggle_srgb(self):
        self.view_srgb = not self.view_srgb
        self.viewer.update()

    def _open_dialog(self, slot):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, f"Open sequence or movie {'AB'[slot]}", "", OPEN_FILTER)
        if path:
            self.open(slot, path)

    # -- MP4 export
    def act_export_mp4(self):
        master = self.master()
        if master is None or self.exporting:
            return
        a, b = self.loaders
        mode = self.view_mode()
        if mode == 3:
            mode = 0  # difference view exports A
        main = b if mode == 1 else a
        seq = main.seq
        stem = export_stem(seq.label)
        if mode == 2:
            stem += "_AB"
        default = os.path.join(seq.directory, stem + ".mp4")
        if os.path.normcase(default) == os.path.normcase(seq.frames[0].path):
            default = os.path.join(seq.directory, stem + "_review.mp4")
        was_playing = self.playing
        self.playing = False  # the dialog and the export get the CPU, not playback
        self._sync_toolbar()
        t_button = time.perf_counter()
        seen = {}
        threading.Thread(target=_watch_dialog, args=("Export MP4", seen), daemon=True).start()
        out, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export MP4", default, "MP4 (*.mp4)")
        seen["closed"] = time.perf_counter()
        if not out:
            self.playing = was_playing
            self._reanchor()
            self._sync_toolbar()
            return
        if not out.lower().endswith(".mp4"):
            out += ".mp4"

        # Everything the export thread needs is captured now, so the viewer stays usable.
        lo, hi = self.play_range()  # the in/out range, or the whole clip
        frames = range(lo, hi + 1)
        n = len(frames)
        idx_main = [self.map_idx(main, i) for i in frames]
        idx_b = [self.map_idx(b, i) for i in frames] if mode == 2 else None
        job = ExportJob(out, self.fps, n, main, idx_main, b if mode == 2 else None, idx_b,
                        self.wipe, self.view_srgb)
        job.times.update(button=t_button, dialog_shown=seen.get("shown"), saved=seen["closed"])
        dlg = QtWidgets.QProgressDialog("Starting the encoder...", "Cancel", 0, n, self)
        dlg.setWindowTitle("RamPlayer - To MP4")
        dlg.setWindowModality(QtCore.Qt.WindowModal)
        dlg.setMinimumDuration(0)
        dlg.setAutoClose(False)
        dlg.setAutoReset(False)
        dlg.canceled.connect(job.cancel)
        job.progress.connect(dlg.setValue)
        job.stage.connect(dlg.setLabelText)
        job.finished.connect(lambda err: self._export_done(job, dlg, err))
        self.exporting = job
        dlg.show()
        job.start()

    def _export_done(self, job, dlg, err):
        dlg.canceled.disconnect(job.cancel)  # closing a progress dialog emits canceled
        dlg.close()
        self.exporting = None
        _log_export(job, err)
        if job.cancelled:
            return
        if err:
            QtWidgets.QMessageBox.warning(self, "RamPlayer - To MP4", f"Export failed:\n{err}")
            return
        box = QtWidgets.QMessageBox(self)
        box.setWindowTitle("RamPlayer - To MP4")
        box.setText(f"Exported {job.n} frames at {job.fps:g} fps:\n{job.out}")
        show = box.addButton("Show in Explorer", QtWidgets.QMessageBox.ActionRole)
        box.addButton(QtWidgets.QMessageBox.Ok)
        box.exec()
        if box.clickedButton() is show:
            subprocess.Popen(["explorer", "/select,", os.path.normpath(job.out)])

    def act_open_a(self):
        self._open_dialog(0)

    def act_open_b(self):
        self._open_dialog(1)

    def act_fullscreen(self):
        self.showNormal() if self.isFullScreen() else self.showFullScreen()

    HELP_SECTIONS = [
        ("Playback", [("play_pause", "Play / pause"), ("prev_frame", "Back one frame"),
                      ("next_frame", "Forward one frame"), ("first_frame", "First frame (or in point)"),
                      ("last_frame", "Last frame (or out point)"), ("goto_frame", "Type a frame number"),
                      ("loop", "Loop / play once"), ("speed_down", "Slower"), ("speed_up", "Faster"),
                      ("speed_reset", "Normal speed")]),
        ("In / out", [("set_in", "Set in point"), ("set_out", "Set out point"),
                      ("clear_in_out", "Clear in and out"), (None, "Drag a mark on the timeline to move it")]),
        ("Compare A / B", [("wipe", "Wipe A | B"), ("flip_ab", "Show A or B"), ("difference", "Difference |A − B|"),
                           ("swap_ab", "Swap A and B"), ("version_next_b", "Next version as B"),
                           ("version_prev_b", "Previous version as B"), ("version_next_a", "Next version as A"),
                           ("version_prev_a", "Previous version as A")]),
        ("Colour", [("channel_r", "Red"), ("channel_g", "Green"), ("channel_b", "Blue"), ("channel_a", "Alpha"),
                    (None, "Press a channel again for RGB"), ("exposure_up", "Exposure up"),
                    ("exposure_down", "Exposure down"), ("gamma_up", "Gamma up"), ("gamma_down", "Gamma down"),
                    ("reset_grade", "Reset exposure and gamma"), ("toggle_srgb", "sRGB view / raw values")]),
        ("View", [("fit_width", "Fit width"), ("fit_height", "Fit height"), ("zoom_100", "100%"),
                  ("zoom_in", "Zoom in"), ("zoom_out", "Zoom out"), ("fullscreen", "Full screen")]),
        ("Files", [("open_a", "Open as A"), ("open_b", "Open as B"), ("export_mp4", "Export in/out to MP4"),
                   ("help", "This help"), ("quit", "Close the window")]),
        ("Mouse", [("@Wheel", "Zoom"), ("@Middle-drag", "Pan"), ("@Alt+Left-drag", "Pan"),
                   ("@Alt+Middle-drag", "Zoom"), ("@Left-drag", "Move the wipe (wipe on)"),
                   ("@Drop a clip", "Left half = A, right half = B")]),
    ]

    def act_help(self):
        keys = self.cfg["keys"]

        def chips(seqs):
            return " ".join(f"<span class='k'>&nbsp;{html.escape(k)}&nbsp;</span>" for k in seqs)

        def section(title, rows):
            out = [f"<h3>{title}</h3><table>"]
            for action, label in rows:
                if action is None:
                    out.append(f"<tr><td colspan='2' class='note'>{html.escape(label)}</td></tr>")
                    continue
                if action.startswith("@"):
                    seqs = [action[1:]]
                else:
                    seqs = keys.get(action)
                    if not seqs:
                        continue
                    seqs = [seqs] if isinstance(seqs, str) else seqs
                out.append(f"<tr><td class='keys' width='132'>{chips(seqs)}</td><td>{html.escape(label)}</td></tr>")
            out.append("</table>")
            return "".join(out)

        listed = {a for _, rows in self.HELP_SECTIONS for a, _ in rows if a}
        extra = [(a, a.replace("_", " ").capitalize()) for a in keys
                 if a not in listed and hasattr(self, "act_" + a)]
        sections = self.HELP_SECTIONS + ([("Other", extra)] if extra else [])
        # three columns, filled in order, each up to about a third of the rows
        total = sum(len(rows) + 2 for _, rows in sections)
        cols, size = [[]], 0
        for title, rows in sections:
            if size and size + (len(rows) + 2) / 2 > total / 3 and len(cols) < 3:
                cols.append([])
                size = 0
            cols[-1].append(section(title, rows))
            size += len(rows) + 2
        while len(cols) < 3:
            cols.append([])
        page = f"""
        <style>
          body {{ color:#d8d8d8; font-size:10pt; }}
          h3 {{ color:#ffbe32; font-size:10pt; margin:12px 0 4px 0; }}
          td {{ padding:2px 6px 2px 0; vertical-align:middle; }}
          td.keys {{ white-space:nowrap; padding-right:14px; }}
          td.note {{ color:#8a8a8a; font-style:italic; }}
          .k {{ background-color:#3a3a3a; color:#f0f0f0; font-family:Consolas,monospace; }}
          .foot {{ color:#8a8a8a; }}
        </style>
        <table width='100%'><tr>{''.join(
            f"<td width='33%' style='vertical-align:top; padding-right:22px'>{''.join(c)}</td>" for c in cols)}
        </tr></table>
        <p class='foot'>To MP4 exports the in/out range as shown, without exposure, gamma or channel changes.<br>
        Change any key in <a href='file:///{CONFIG_PATH.replace(os.sep, "/")}'>config.json</a>.</p>
        """
        dlg = QtWidgets.QDialog(self)
        dlg.setWindowTitle("RamPlayer keys")
        lay = QtWidgets.QVBoxLayout(dlg)
        lay.setContentsMargins(14, 8, 14, 12)
        view = QtWidgets.QTextBrowser()
        view.setOpenExternalLinks(True)
        view.setFrameShape(QtWidgets.QFrame.NoFrame)
        view.setStyleSheet("QTextBrowser { background:transparent; }")
        view.setHtml(page)
        lay.addWidget(view)
        close = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Close)
        close.rejected.connect(dlg.reject)
        lay.addWidget(close)
        dlg.resize(1080, 600)
        self._help = dlg  # tests close it
        dlg.exec()

    def act_quit(self):
        self.close()

    # -- drag and drop
    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        self.handle_drop(e.mimeData(), e.position().x() > self.width() / 2)
        e.acceptProposedAction()

    def handle_drop(self, mime, right_half):
        """Drops on the window or on the viewer: left half = A, right half = B."""
        paths = unique_sequences([u.toLocalFile() for u in mime.urls() if u.toLocalFile()])
        if len(paths) >= 2:
            self.open(0, paths[0])
            self.open(1, paths[1])
        elif paths:
            self.open(1 if (right_half and self.loaders[0]) else 0, paths[0])
        self._sync_toolbar()

    def closeEvent(self, e):
        for l in self.loaders + self.retired:
            if l:
                l.stop()
        self.loaders = [None, None]
        self.retired = []
        self.viewer.release_gl()
        super().closeEvent(e)


def _build_luts():
    """Half-float -> 8-bit lookup tables (every half value), for fast export."""
    h = np.arange(65536, dtype=np.uint16).view(np.float16).astype(np.float32)
    c = np.clip(np.nan_to_num(h, nan=0.0, posinf=1.0, neginf=0.0), 0.0, 1.0)
    srgb = np.where(c <= 0.0031308, c * 12.92, 1.055 * np.power(c, 1 / 2.4) - 0.055)
    return np.round(srgb * 255).astype(np.uint8), np.round(c * 255).astype(np.uint8)


_LUTS = None


def to_rgb8(img: Image, view_srgb: bool) -> np.ndarray:
    """The frame as 8-bit RGB, looking the way the viewer shows it."""
    global _LUTS
    a = img.arr[:, :, :3]
    if img.half:
        if _LUTS is None:
            _LUTS = _build_luts()
        lut = _LUTS[0] if (img.linear and view_srgb) else _LUTS[1]
        a = lut[a.view(np.uint16)]
    return a


def fit_frame(a, w, h):
    """Crop or pad a frame to exactly w x h."""
    if a.shape[0] == h and a.shape[1] == w:
        return a
    out = np.zeros((h, w, 3), np.uint8)
    hh, ww = min(h, a.shape[0]), min(w, a.shape[1])
    out[:hh, :ww] = a[:hh, :ww]
    return out


FRAME_TOKEN = re.compile(r"(?:#+|@+|%0?\d*d|\$F\d*)")


def export_stem(label: str) -> str:
    """The sequence's name without frame number and extension:
    U718_Navigator_PSPosition.####.png -> U718_Navigator_PSPosition,
    shot_####_beauty.exr -> shot_beauty, review.mov -> review."""
    stem = os.path.splitext(label)[0]
    m = FRAME_TOKEN.search(stem)
    if m:
        before, after = stem[:m.start()], stem[m.end():]
        sep = before[-1:] if before[-1:] in "._-" else ""
        before, after = before.rstrip("._-"), after.lstrip("._-")
        stem = before + (sep if before and after else "") + after
    return stem.strip("._- ") or "export"


LOG_DIR = os.path.join(os.environ.get("LOCALAPPDATA", HERE), "RamPlayer")
EXPORT_LOG = os.path.join(LOG_DIR, "export_log.txt")
ERROR_LOG = os.path.join(LOG_DIR, "error_log.txt")
LAUNCH_LOG = os.path.join(LOG_DIR, "launch_log.txt")


def log_line(path, text):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {text.rstrip()}\n")
    except OSError:
        pass


def install_error_hook():
    """Running in the background (pythonw) there is no console, so an error would
    vanish and a launch would just seem to do nothing. Log it and say so."""
    def hook(etype, value, tb):
        log_line(ERROR_LOG, "".join(traceback.format_exception(etype, value, tb)))
        if sys.__stderr__ is not None:
            traceback.print_exception(etype, value, tb)
        if QtWidgets.QApplication.instance() is not None and not hook.busy \
                and threading.current_thread() is threading.main_thread():
            hook.busy = True
            try:
                QtWidgets.QMessageBox.critical(None, "RamPlayer error",
                                               f"{etype.__name__}: {value}\n\nDetails saved in\n{ERROR_LOG}")
            finally:
                hook.busy = False
    hook.busy = False
    sys.excepthook = hook
    threading.excepthook = lambda a: log_line(
        ERROR_LOG, "".join(traceback.format_exception(a.exc_type, a.exc_value, a.exc_traceback)))


class ExportJob(QtCore.QObject):
    """Encodes frames to H.264 MP4 with the bundled ffmpeg, on a background thread."""
    progress = QtCore.Signal(int)
    stage = QtCore.Signal(str)
    finished = QtCore.Signal(str)

    def __init__(self, out, fps, n, main, idx_main, other, idx_other, wipe, view_srgb):
        super().__init__()
        self.out, self.fps, self.n = out, fps, n
        self.main, self.idx_main = main, idx_main
        self.other, self.idx_other = other, idx_other
        self.wipe, self.view_srgb = wipe, view_srgb
        self.cancelled = False
        self.size = None
        self.times = {}  # step -> time.perf_counter(), for the export log

    def cancel(self):
        self.cancelled = True

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def _frame(self, i):
        img = self.main.get_image(self.idx_main[i])
        a = to_rgb8(img, self.view_srgb) if img is not None else None
        if self.other is not None:
            bimg = self.other.get_image(self.idx_other[i])
            if a is not None and bimg is not None and (bimg.w, bimg.h) == (img.w, img.h):
                a = np.array(a)  # writable copy
                x = int(round(self.wipe * img.w))
                a[:, x:] = to_rgb8(bimg, self.view_srgb)[:, x:]
        return a

    def _run(self):
        err, writer = "", None
        self.times["thread"] = time.perf_counter()
        try:
            first = next((self.main.get_image(k) for k in self.idx_main if k is not None), None)
            if first is None:
                raise RuntimeError("no frames could be read")
            w, h = first.w - first.w % 2, first.h - first.h % 2  # H.264 4:2:0 needs even sizes
            writer = ffmpeg().write_frames(
                self.out, (w, h), fps=self.fps, codec="libx264", quality=None,
                macro_block_size=1, pix_fmt_in="rgb24", pix_fmt_out="yuv420p",
                ffmpeg_log_level="error",
                output_params=["-crf", "16", "-preset", "medium",
                               "-vf", "scale=out_color_matrix=bt709:out_range=tv,"
                                      "setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709",
                               "-colorspace", "bt709", "-color_primaries", "bt709",
                               "-color_trc", "bt709", "-movflags", "+faststart"])
            writer.send(None)
            self.times["encoder"] = time.perf_counter()
            done = 0
            with ThreadPoolExecutor(8) as pool:
                for start in range(0, self.n, 16):
                    if self.cancelled:
                        break
                    for a in pool.map(self._frame, range(start, min(self.n, start + 16))):
                        frame = np.zeros((h, w, 3), np.uint8) if a is None else fit_frame(a, w, h)
                        writer.send(np.ascontiguousarray(frame))
                        done += 1
                        if done == 1:
                            self.times["first_frame"] = time.perf_counter()
                            self.stage.emit(f"Writing {os.path.basename(self.out)}")
                        self.progress.emit(done)  # every frame, so it never looks stuck
        except Exception as exc:
            err = str(exc) or exc.__class__.__name__
        finally:
            if writer is not None:
                try:
                    writer.close()
                except Exception as exc:
                    err = err or str(exc)
        if self.cancelled:
            try:
                os.remove(self.out)
            except OSError:
                pass
        self.finished.emit(err)


def transport_icon(kind, color="#e8e8e8"):
    """Bright vector icons for the tool bar (the built-in ones are too dark on the dark theme)."""
    pm = QtGui.QPixmap(64, 64)
    pm.fill(QtCore.Qt.transparent)
    p = QtGui.QPainter(pm)
    p.setRenderHint(QtGui.QPainter.Antialiasing)
    p.setPen(QtCore.Qt.NoPen)
    p.setBrush(QtGui.QColor(color))

    def tri(x0, x1, y0=14, y1=50):  # triangle pointing from x0 to x1
        p.drawPolygon(QtGui.QPolygonF([QtCore.QPointF(x0, y0), QtCore.QPointF(x0, y1),
                                       QtCore.QPointF(x1, (y0 + y1) / 2)]))

    def bar(x, w=6):
        p.drawRect(QtCore.QRectF(x, 14, w, 36))

    if kind == "play":
        tri(18, 52)
    elif kind == "pause":
        bar(16, 11), bar(37, 11)
    elif kind == "next":
        tri(16, 42), bar(42)
    elif kind == "prev":
        tri(48, 22), bar(16)
    elif kind == "last":
        tri(8, 30), tri(30, 52), bar(52)
    elif kind == "first":
        tri(56, 34), tri(34, 12), bar(6)
    p.end()
    return QtGui.QIcon(pm)


class FpsBox(QtWidgets.QDoubleSpinBox):
    """Shows 25 fps / 23.976 fps rather than 25.000 fps."""

    def textFromValue(self, v):
        return f"{v:.3f}".rstrip("0").rstrip(".")


class KeyFilter(QtCore.QObject):
    """Route hotkeys to the player wherever focus is, except while typing in a field."""

    def __init__(self, player):
        super().__init__(player)  # parented, so Python can't garbage-collect it
        self.player = player

    def eventFilter(self, obj, ev):
        if ev.type() == QtCore.QEvent.KeyPress and isinstance(obj, QtWidgets.QWidget):
            focus = QtWidgets.QApplication.focusWidget()
            if focus is not None and focus.window() is not self.player:
                return False  # another RamPlayer window's field
            if isinstance(focus, (QtWidgets.QAbstractSpinBox, QtWidgets.QLineEdit)):
                if ev.key() in (QtCore.Qt.Key_Return, QtCore.Qt.Key_Enter):
                    if isinstance(focus, QtWidgets.QAbstractSpinBox):
                        focus.interpretText()  # apply the typed value
                    self.player.setFocus()
                    if isinstance(focus, FrameEdit):
                        focus.close_box()
                    return True
                if ev.key() == QtCore.Qt.Key_Escape:
                    self.player.setFocus()
                    if isinstance(focus, FrameEdit):
                        focus.close_box()
                    self.player._frame_changed()
                    return True
                return False
            if obj.window() is self.player and self.player.handle_key(ev):
                return True
        return False


# --------------------------------------------------------------------------

def run_selftest(app, player, out_png):
    """Load everything, play for 2 s, grab a wipe frame and print timings."""
    t_start = time.perf_counter()
    stats = {}

    def wait_loaded():
        loaders = [l for l in player.loaders if l]
        if all(l.complete() for l in loaders) or time.perf_counter() - t_start > 120:
            stats["load_seconds"] = {l.seq.label: round((l.t_done or time.perf_counter()) - l.t0, 2)
                                     for l in loaders}
            stats["frames"] = {l.seq.label: f"{len(l.cache)}/{l.n}" for l in loaders}
            stats["failed"] = {l.seq.label: list(l.failed.values())[:3] for l in loaders if l.failed}
            stats["local_dir"] = {l.seq.label: l.local_dir for l in loaders}
            stats["ram_gb"] = round(sum(l.bytes for l in loaders) / GB, 2)
            player.act_play_pause()
            QtCore.QTimer.singleShot(2000, finish)
        else:
            QtCore.QTimer.singleShot(100, wait_loaded)

    def finish():
        frames_played = player.pos - player.anchor_i
        stats["played_frames_in_last_anchor"] = frames_played
        stats["shown_last_second"] = len(player.shown)
        player.act_play_pause()
        player.mode = 2
        player.wipe = 0.5
        player.viewer.update()
        QtCore.QTimer.singleShot(300, grab)

    def grab():
        player.viewer.grabFramebuffer().save(out_png)
        stats["zoom"] = round(player.viewer.zoom, 3)
        print(json.dumps(stats, indent=1), flush=True)
        app.quit()

    QtCore.QTimer.singleShot(100, wait_loaded)


def sequence_key(path):
    """Cheap identity of the sequence a path belongs to (no disk access)."""
    path = os.path.normcase(os.path.normpath(path.strip().strip('"')))
    directory, name = os.path.split(path)
    if os.path.splitext(name)[1] in MOVIE_EXTS:
        return path  # every movie is its own clip, even shot_v002.mov / shot_v003.mov
    pm = PATTERN_RE.search(name)
    if pm:
        return directory, name[:pm.start()], name[pm.end():]
    m = NUM_RE.match(name)
    return (directory, m.group(1), m.group(3)) if m else path


def unique_sequences(paths):
    """Send To with 200 frames selected passes 200 paths: keep one per sequence."""
    seen, out = set(), []
    for p in paths:
        key = sequence_key(p)
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def dark_palette():
    pal = QtGui.QPalette()
    c = QtGui.QColor
    for role, color in [
        (QtGui.QPalette.Window, c(30, 30, 30)), (QtGui.QPalette.WindowText, c(220, 220, 220)),
        (QtGui.QPalette.Base, c(42, 42, 42)), (QtGui.QPalette.AlternateBase, c(50, 50, 50)),
        (QtGui.QPalette.Text, c(220, 220, 220)), (QtGui.QPalette.Button, c(55, 55, 55)),
        (QtGui.QPalette.ButtonText, c(230, 230, 230)), (QtGui.QPalette.Highlight, c(200, 140, 40)),
        (QtGui.QPalette.HighlightedText, c(0, 0, 0)), (QtGui.QPalette.ToolTipBase, c(50, 50, 50)),
        (QtGui.QPalette.ToolTipText, c(230, 230, 230)), (QtGui.QPalette.PlaceholderText, c(120, 120, 120)),
    ]:
        pal.setColor(role, color)
    for role in (QtGui.QPalette.Text, QtGui.QPalette.ButtonText, QtGui.QPalette.WindowText):
        pal.setColor(QtGui.QPalette.Disabled, role, c(110, 110, 110))
    return pal


# --------------------------------------------------------------------------
# Background mode: one process stays loaded; every launch opens a new window in it
# --------------------------------------------------------------------------

PIPE_NAME = "RamPlayer-" + os.environ.get("USERNAME", "user").lower()
PROTOCOL = "RAMPLAYER1"
SCRIPT_MTIME = os.path.getmtime(os.path.abspath(__file__))


_PREFETCH = ThreadPoolExecutor(4)


def prefetch(args):
    """Start listing the sequences / reading the movie headers now, so it happens
    while the window is being built rather than after."""
    return [_PREFETCH.submit(find_sequence, a) for a in args[:2]]


def new_window(app, args, force_copy=False, timing=None):
    """A fresh player window showing args (A, B), brought to the front."""
    found = prefetch(args)
    player = Player(load_config(), force_copy=force_copy)
    player.timing_file = timing
    player.setAttribute(QtCore.Qt.WA_DeleteOnClose)
    app.installEventFilter(KeyFilter(player))
    player.show()
    player.raise_()
    player.activateWindow()
    for slot, path in enumerate(args[:2]):
        player.open(slot, path, found=found[slot])
    return player


def send_to_background(argv_args, timeout_ms=10000):
    """Hand a launch to the running background RamPlayer. True if it took it."""
    sock = QtNetwork.QLocalSocket()
    sock.connectToServer(PIPE_NAME)
    if not sock.waitForConnected(300):
        return False
    lines = [PROTOCOL] + [a if a.startswith("-") else os.path.abspath(a) for a in argv_args]
    sock.write(("\n".join(lines) + "\n\n").encode("utf-8"))
    sock.waitForBytesWritten(2000)
    reply = b""
    t = time.perf_counter()
    while b"\n" not in reply and (time.perf_counter() - t) * 1000 < timeout_ms:
        if sock.waitForReadyRead(100):
            reply += bytes(sock.readAll().data())
    sock.disconnectFromServer()
    return reply.startswith(b"ok")


class Background(QtCore.QObject):
    """Listens on a named pipe (this Windows user only) for launches from RamPlayer.exe,
    Nuke or another ramplayer.py, and opens each one as its own window."""

    def __init__(self, app):
        super().__init__()
        self.app = app
        self.windows = []
        self.retiring = False
        self.server = QtNetwork.QLocalServer(self)
        self.server.setSocketOptions(QtNetwork.QLocalServer.UserAccessOption)
        # Windows lets several processes serve the same pipe name, so a named mutex
        # decides which one is the background RamPlayer.
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        self.mutex = k32.CreateMutexW(None, False, "Local\\" + PIPE_NAME)
        if not self.mutex or ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            self._release_mutex()
            self.listening = False
        else:
            self.listening = self.server.listen(PIPE_NAME)
            if not self.listening:
                self._release_mutex()
        self.server.newConnection.connect(self._accept)
        self.bufs = {}
        self.tray = None

    def _release_mutex(self):
        if self.mutex:
            k32 = ctypes.WinDLL("kernel32")
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            k32.CloseHandle(self.mutex)
            self.mutex = None

    def start(self):
        self.app.setQuitOnLastWindowClosed(False)
        # The tray icon (and GPU warm-up) can wait until a window being opened is up.
        QtCore.QTimer.singleShot(1500 if self.windows else 0, self._late_start)

    def _late_start(self):
        if QtWidgets.QSystemTrayIcon.isSystemTrayAvailable() and not self.retiring:
            self.tray = QtWidgets.QSystemTrayIcon(QtGui.QIcon(ICON_PATH), self)
            self.tray.setToolTip("RamPlayer (running in the background for quick opening)")
            self.menu = menu = QtWidgets.QMenu()  # kept, or Python would delete it
            menu.addAction("Open...", self._open_dialog)
            menu.addSeparator()
            menu.addAction("Quit RamPlayer", self.quit)
            self.tray.setContextMenu(menu)
            self.tray.activated.connect(
                lambda reason: self._open_dialog() if reason == QtWidgets.QSystemTrayIcon.DoubleClick else None)
            self.tray.show()
        if not self.windows:
            warm_gpu()  # started with no window (at login): get the driver loaded now

    # -- windows
    def open(self, args, force_copy=False, timing=None):
        if self.retiring:
            return
        p = new_window(self.app, args, force_copy, timing)
        self.windows.append(p)
        p.destroyed.connect(lambda *_: QtCore.QTimer.singleShot(0, self._prune))

    def _prune(self):
        import shiboken6
        self.windows = [w for w in self.windows if shiboken6.isValid(w)]
        if self.retiring and not self.windows:
            self.app.quit()
        elif not self.windows:
            gc_collect_later()

    def _open_dialog(self):
        paths, _ = QtWidgets.QFileDialog.getOpenFileNames(None, "RamPlayer - open", "", OPEN_FILTER)
        if paths:
            self.open(unique_sequences(paths))

    def quit(self):
        for w in list(self.windows):
            w.close()
        self.app.quit()

    # -- pipe
    def _accept(self):
        while self.server.hasPendingConnections():
            sock = self.server.nextPendingConnection()
            self.bufs[id(sock)] = b""
            sock.readyRead.connect(lambda s=sock: self._read(s))
            sock.disconnected.connect(lambda s=sock: (self.bufs.pop(id(s), None), s.deleteLater()))

    def _read(self, sock):
        if id(sock) not in self.bufs:
            return  # already answered
        buf = self.bufs[id(sock)] + bytes(sock.readAll().data())
        self.bufs[id(sock)] = buf
        if b"\n\n" not in buf:
            return
        del self.bufs[id(sock)]
        lines = buf.split(b"\n\n", 1)[0].decode("utf-8", "replace").split("\n")
        if lines[0] != PROTOCOL:
            sock.write(b"bad\n")
            sock.flush()
            sock.disconnectFromServer()
            return
        if self._code_changed():
            # ramplayer.py was updated: let a fresh process take this launch (and
            # the pipe), and leave once the windows still open here are closed.
            self.server.close()
            self._release_mutex()  # the fresh process becomes the background one
            self.retiring = True
            if self.tray:
                self.tray.hide()
            sock.write(b"stale\n")
            sock.flush()
            sock.disconnectFromServer()
            if not self.windows:
                QtCore.QTimer.singleShot(500, self.app.quit)
            return
        sock.write(b"ok\n")
        sock.flush()
        sock.disconnectFromServer()
        argv = lines[1:]
        log_line(LAUNCH_LOG, "background: " + " ".join(argv))
        args = unique_sequences([a for a in argv if not a.startswith("-")])
        if "--quit" in argv:
            QtCore.QTimer.singleShot(0, self.quit)
            return
        if "--background" in argv:
            return  # just making sure it's running
        timing = next((a.split("=", 1)[1] for a in argv if a.startswith("--timing=")), None)
        QtCore.QTimer.singleShot(0, lambda: self.open(args, "--force-copy" in argv, timing))

    @staticmethod
    def _code_changed():
        try:
            return os.path.getmtime(os.path.abspath(__file__)) != SCRIPT_MTIME
        except OSError:
            return False


def warm_gpu():
    """Load the graphics driver and compile the shaders once, while nobody is waiting,
    so the first window opened later doesn't pay for it."""
    try:
        surf = QtGui.QOffscreenSurface()
        surf.create()
        ctx = QtGui.QOpenGLContext()
        if ctx.create() and ctx.makeCurrent(surf):
            prog = shaders.compileProgram(shaders.compileShader(VERT, GL.GL_VERTEX_SHADER),
                                          shaders.compileShader(FRAG, GL.GL_FRAGMENT_SHADER),
                                          validate=False)
            GL.glDeleteProgram(prog)
            ctx.doneCurrent()
    except Exception as exc:  # only an optimisation
        print(f"GPU warm-up skipped: {exc}", file=sys.stderr)


def gc_collect_later():
    import gc
    QtCore.QTimer.singleShot(1000, gc.collect)  # give frames back to Windows promptly


def main(argv):
    args = [a for a in argv[1:] if not a.startswith("--")]
    if "--quit" in argv:  # stop the background RamPlayer (closes its windows)
        QtCore.QCoreApplication(argv[:1])
        send_to_background(["--quit"])
        return 0
    force_copy = "--force-copy" in argv
    background_only = "--background" in argv  # e.g. at login: no window yet
    timing = next((a.split("=", 1)[1] for a in argv if a.startswith("--timing=")), None)
    selftest = None
    if "--selftest" in argv:
        selftest = argv[argv.index("--selftest") + 1]
        args = [a for a in args if a != selftest]
    args = unique_sequences(args)
    use_background = (background_only or load_config().get("background_mode", True)) \
        and not selftest and "--standalone" not in argv
    install_error_hook()
    log_line(LAUNCH_LOG, "start: " + " ".join(argv[1:]))

    if sys.platform == "win32":  # own taskbar icon instead of Python's
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("RamPlayer")
    fmt = QtGui.QSurfaceFormat()
    fmt.setSwapInterval(1)
    QtGui.QSurfaceFormat.setDefaultFormat(fmt)
    QtCore.QCoreApplication.setAttribute(QtCore.Qt.AA_ShareOpenGLContexts)
    app = QtWidgets.QApplication(argv[:1])
    app.setApplicationName("RamPlayer")
    app.setStyle("Fusion")
    app.setPalette(dark_palette())

    if use_background:
        bg = Background(app)
        if bg.listening:
            if not background_only:
                bg.open(args, force_copy, timing)
            bg.start()
            return app.exec()
        # Another RamPlayer is the background one: give it this launch (it may still
        # be starting up, so try for a few seconds).
        t = time.perf_counter()
        while time.perf_counter() - t < 4:
            if send_to_background([a for a in argv[1:]]):
                return 0
            time.sleep(0.2)
        if background_only:
            return 0

    found = prefetch(args)
    player = Player(load_config(), force_copy=force_copy)
    player.timing_file = timing
    app.installEventFilter(KeyFilter(player))
    player.show()
    for slot, path in enumerate(args[:2]):
        player.open(slot, path, found=found[slot])
    if selftest:
        run_selftest(app, player, selftest)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
