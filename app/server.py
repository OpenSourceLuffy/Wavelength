#!/usr/bin/env python3
"""Wavelength: your own radio stations, live, from a music folder - the way ErsatzTV runs TV channels.
(It began as GTA Radio - the GTA games' radio rips as live stations - which the GTA mode plugin still does best.)

- Every station has a schedule worked out from a fixed starting point (1 Jan 2026), so it always
  "knows where it would be" - tune in and you join mid-song, like the game.
- Nothing plays while nobody listens: a stream only exists while a player is connected.
- No transcoding while playing: the MP3 frames are sent as they are, paced in real time.
  Clips in a different format from their station's songs (GTA VI's mono DJ lines) are converted
  once, in the background, into a cache - the music folder itself is only ever read.
- GTA VI stations get their station audio between songs: idents, DJ talk, a song's own DJ intro
  right before it and its outro after it, lines into the ads, talk segments; night versions at night.

Folders: MUSIC/<game>/<station>/<ARTIST - Title>.mp3, with GTA VI's
<station>/Station Audio & Extras/{Idents,DJ Talk,Ads & News Intros,Song Intros & Outros,Talk & Segments}/.
Standard library only (plus ffmpeg for the one-time conversion).
"""
import array
import asyncio
import base64
import binascii
import bisect
import colorsys
import contextlib
import datetime
import difflib
import hashlib
import hmac
import inspect
import html
import importlib.util
import io
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zoneinfo

MUSIC = os.environ.get("MUSIC", "/music")
CACHE = os.environ.get("CACHE", "/cache")
PORT = int(os.environ.get("PORT", "8781"))
VERSION = "1.0.0"
UA = f"Wavelength/{VERSION} (self-hosted radio; +https://github.com/OpenSourceLuffy/Wavelength)"   # (how it names itself to the services it asks)
# An optional password for everything that changes the radio (settings, favorites, jobs, the Last.fm key). Unset:
# anyone who can open the page can change them - fine at home or behind a VPN. Listening never needs it.
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")   # (the release - shown in Settings and /api/health; a "v1.0.0" git tag publishes it)


def _radio_tz():
    """The radio's time zone: RADIO_TZ, else the standard TZ every container takes, else UTC."""
    name = (os.environ.get("RADIO_TZ") or os.environ.get("TZ") or "UTC").strip().lstrip(":")
    try:
        return zoneinfo.ZoneInfo(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        print(f"Time zone {name!r} isn't known - using UTC (set TZ, e.g. America/New_York)", flush=True)
        return zoneinfo.ZoneInfo("UTC")


TZ = _radio_tz()
EPOCH = datetime.datetime(2026, 1, 1, tzinfo=TZ).timestamp()  # every schedule starts here
BUFFER = 15.0       # seconds of audio a player gets ahead of the clock (starts playing at once; 5 s let a
                    # short hiccup - server or Wi-Fi - break the sound up on the iPhone, 2026-12-02)
SCAN_AT = 4         # the NAS is read for new / removed files each day at this hour (radio time), and at start-up
EXTRAS = "Station Audio & Extras"
AD_FOLDERS = {"ads", "commercials", "adverts"}  # (in a game's folder: its commercials, not a station)
NEWS_FOLDERS = {"news"}                        # (in a game's folder: its news bulletins, played in some ad breaks)
NIGHT = (20, 6)     # night versions of idents / DJ lines from 20:00 to 06:00


def rel_key(path):
    """A file's key in the caches (lengths, silences, converted copies): its path inside the main music folder - as
    before, so nothing is measured again - or "@" + its full path for a file from another folder."""
    ap = os.path.abspath(path)
    root = os.path.abspath(MUSIC)
    if ap == root or ap.startswith(root + os.sep):
        return os.path.relpath(ap, root)
    return "@" + ap.lstrip("/\\").replace(":", "")


def tmp_for(path):
    """A temporary file for saving `path` safely (written, then renamed over it) - its own per process and
    thread: two savers of the same file at once (a scan and the start-up read on a first start) shared one
    "<file>.tmp", and one renamed it away from under the other (FileNotFoundError - the station never came on)."""
    return f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"


def replace_file(src, dst):
    """os.replace, waiting a moment if Windows says no: there a file can't be replaced while something has it
    open (another thread reading or saving it), which made the page fail on a first start on Windows."""
    for i in range(20):
        try:
            return os.replace(src, dst)
        except PermissionError:
            if os.name != "nt" or i == 19:
                raise
            time.sleep(0.1)


def log(*a):
    # (in the radio's own time zone, with its name - the container's clock is UTC, which put a drive at 2:40 PM
    # in the log as 19:40)
    print(datetime.datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S %Z"), *a, flush=True)


def who_listens(headers, query, peer):
    """Which device and connection a player is on, for the log: "iPhone (iOS 18.2, Home Screen app), via
    Tailscale, screen locked". A web page can't see the audio output (CarPlay, Bluetooth...), but the device, the
    way in and a locked screen usually tell a drive from the living room."""
    ua = headers.get("user-agent", "")
    m = re.search(r"\((iPhone|iPad|Macintosh|Windows|Android|Linux)", ua)
    dev = {"Macintosh": "Mac"}.get(m.group(1), m.group(1)) if m else "a player"
    ver = re.search(r"OS (\d+)[_.](\d+)", ua) if dev in ("iPhone", "iPad") else None
    browser = ("Chrome" if "CriOS" in ua else "Firefox" if "FxiOS" in ua else "Edge" if "EdgiOS" in ua or "Edg/" in ua
               else "Chrome" if "Chrome/" in ua else "Safari" if "Safari/" in ua else "")
    if not browser and ua:   # (not a browser: a radio app, VLC, a car's own player...)
        browser = ua.split("/")[0][:24]
    app = "Home Screen app" if query.get("app") == "1" else browser
    parts = ", ".join(x for x in (f"iOS {ver.group(1)}.{ver.group(2)}" if ver else "", app) if x)
    host = headers.get("host", "").rsplit(":", 1)[0]
    if host.startswith("100.") or host.endswith(".ts.net") or (peer or "").startswith("100."):
        way = "via Tailscale"   # (usually away from home - but a phone set to the Tailscale address uses it at home too)
    elif re.match(r"(192\.168|10\.|172\.(1[6-9]|2\d|3[01])\.)", host) or host.endswith(".local"):
        way = "on the home network"
    elif host in ("localhost", "127.0.0.1"):
        way = "on this computer"
    else:
        way = f"via {host}" if host else "from somewhere"
    screen = {"hidden": "screen locked or page in the background", "visible": "screen on"}.get(query.get("vis", ""), "")
    return ", ".join(x for x in (f"{dev} ({parts})" if parts else dev, way, screen) if x)


# --- MP3 frames ---------------------------------------------------------------------------
BITRATES = {1: [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0],        # MPEG-1 layer III
            2: [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0]}              # MPEG-2 / 2.5
RATES = {3: [44100, 48000, 32000], 2: [22050, 24000, 16000], 0: [11025, 12000, 8000]}


def frame_header(b, i):
    """(length, samples, sample rate, channels, kbps) of the layer III frame at b[i], or None."""
    if i + 4 > len(b) or b[i] != 0xFF or (b[i + 1] & 0xE0) != 0xE0:
        return None
    ver, layer = (b[i + 1] >> 3) & 3, (b[i + 1] >> 1) & 3
    br_i, sr_i, pad = (b[i + 2] >> 4) & 15, (b[i + 2] >> 2) & 3, (b[i + 2] >> 1) & 1
    if ver == 1 or layer != 1 or br_i in (0, 15) or sr_i == 3:
        return None
    kbps = BITRATES[1 if ver == 3 else 2][br_i]
    sr = RATES[ver][sr_i]
    samples = 1152 if ver == 3 else 576
    length = (144 if ver == 3 else 72) * kbps * 1000 // sr + pad
    channels = 1 if (b[i + 3] >> 6) == 3 else 2
    return length, samples, sr, channels, kbps


def id3_size(b):
    if b[:3] == b"ID3" and len(b) >= 10:
        return 10 + ((b[6] & 127) << 21 | (b[7] & 127) << 14 | (b[8] & 127) << 7 | (b[9] & 127)) + (10 if b[5] & 16 else 0)
    return 0


def first_frame(b, start=0):
    """Position of the first real frame (two in a row), from `start`."""
    i = start
    while i < len(b) - 4:
        h = frame_header(b, i)
        if h and frame_header(b, i + h[0]):
            return i, h
        i += 1
    return None, None


def probe(path):
    """{"dur", "sr", "ch"} from the file's start (a Xing / Info frame count if there is one, else its size)."""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        skip = id3_size(f.read(10))   # (a tag - often with cover art - before the audio)
        f.seek(skip)
        head = f.read(64 * 1024)
    pos, h = first_frame(head, 0)
    if h is None:
        return None
    length, samples, sr, ch, kbps = h
    tag = head[pos:pos + length]
    for name in (b"Xing", b"Info"):
        at = tag.find(name)
        if at != -1 and int.from_bytes(tag[at + 4:at + 8], "big") & 1:
            frames = int.from_bytes(tag[at + 8:at + 12], "big")
            return {"dur": frames * samples / sr, "sr": sr, "ch": ch}
    audio = size - (skip + pos) - 128
    return {"dur": max(0.0, audio * 8 / (kbps * 1000)), "sr": sr, "ch": ch}


def frames_of(path):
    """[(start, end, seconds)] of every audio frame (the Xing / Info frame and tags left out)."""
    with open(path, "rb") as f:
        b = f.read()
    i, h = first_frame(b, id3_size(b))
    out = []
    if h is None:
        return out, b
    if b"Xing" in b[i:i + h[0]] or b"Info" in b[i:i + h[0]]:
        i += h[0]
    while i < len(b):
        h = frame_header(b, i)
        if not h:
            j, h = first_frame(b, i + 1)  # (junk or a tag in the middle: find the next frame)
            if h is None:
                break
            i = j
            continue
        out.append((i, i + h[0], h[1] / h[2]))
        i += h[0]
    return out, b


# Where each frame is in a file - worked out once and kept (in memory and in CACHE/frames), so a stream reads
# only the part it plays. (The older games' stations are one file of up to 2.5 hours / 390 MB each: reading
# all of it for every listener held up tune-in and used that much memory per listener.)
FRAME_DIR = os.path.join(CACHE, "frames")
_FRAMES = {}          # key -> (starts, ends, end times), most recently used last
_FRAMES_LOCK = threading.Lock()


def frame_index(path):
    """(starts, ends, end_times): array of each frame's byte start / end, and the time (s) its sound ends."""
    st = os.stat(path)
    key = f"{path}|{st.st_size}|{int(st.st_mtime)}"
    with _FRAMES_LOCK:
        if key in _FRAMES:
            _FRAMES[key] = _FRAMES.pop(key)
            return _FRAMES[key]
    disk = os.path.join(FRAME_DIR, hashlib.sha1(key.encode()).hexdigest() + ".bin")
    idx = None
    try:
        with open(disk, "rb") as f:
            n = int.from_bytes(f.read(8), "little")
            idx = tuple(array.array(t) for t in "qqd")
            for a in idx:
                a.frombytes(f.read(n * a.itemsize))
            if any(len(a) != n for a in idx):
                idx = None
    except (OSError, ValueError):
        idx = None
    if idx is None:
        frames, _ = frames_of(path)
        starts, ends, times, t = array.array("q"), array.array("q"), array.array("d"), 0.0
        for a, b, sec in frames:
            t += sec
            starts.append(a)
            ends.append(b)
            times.append(t)
        idx = (starts, ends, times)
        try:
            os.makedirs(FRAME_DIR, exist_ok=True)
            tmp = f"{disk}.{os.getpid()}.{threading.get_ident()}.tmp"
            with open(tmp, "wb") as f:
                f.write(len(starts).to_bytes(8, "little"))
                for a in idx:
                    f.write(a.tobytes())
            replace_file(tmp, disk)
        except OSError:
            pass
    with _FRAMES_LOCK:
        _FRAMES[key] = idx
        # (about 24 bytes a frame: up to ~70 MB kept; the rest read back from CACHE/frames when wanted)
        while len(_FRAMES) > 1 and sum(len(v[0]) for v in _FRAMES.values()) > 3_000_000:
            _FRAMES.pop(next(iter(_FRAMES)))
    return idx


# The music's bytes, in 256 KB pieces (about 6 s of a song) kept in memory and shared by every listener: a piece
# is read from the NAS once however many players want it (several at once crawled - 20-30 s for 240 KB, 2026-12-11),
# the next piece is fetched while this one plays (one such read at a time, so a slow NAS isn't asked for more), and a
# paused station's spot is kept ready (warm_at) so Play starts from memory. (1 MB pieces made the first sound wait
# for a whole megabyte - nothing at all for 15 s on a slow link.)
_BLOCK = 256 << 10
_BLOCKS_MAX = 160 << 20
_BLOCKS = {}            # (path, size, mtime, k) -> bytes, most recently used last
_BLOCKS_SIZE = [0]
_BLOCKS_WAIT = {}       # key -> threading.Event: being read now
_BLOCKS_LOCK = threading.Lock()
_STATS = {}             # path -> (when, (size, mtime)) - a stat on the NAS isn't free either


def _ident(path):
    now = time.time()
    got = _STATS.get(path)
    if got and now - got[0] < 300:
        return got[1]
    st = os.stat(path)
    _STATS[path] = (now, (st.st_size, int(st.st_mtime)))
    if len(_STATS) > 20000:
        _STATS.clear()
    return _STATS[path][1]


def _block(path, ident, k):
    key = (path, ident, k)
    with _BLOCKS_LOCK:
        data = _BLOCKS.get(key)
        if data is not None:
            _BLOCKS[key] = _BLOCKS.pop(key)
            return data
        ev = _BLOCKS_WAIT.get(key)
        mine = ev is None
        if mine:
            ev = _BLOCKS_WAIT[key] = threading.Event()
    if not mine:   # (another player is reading this piece: wait for it rather than read it again)
        ev.wait(90)
        with _BLOCKS_LOCK:
            data = _BLOCKS.get(key)
        if data is not None:
            return data
        mine = False
    try:
        with open(path, "rb") as f:
            f.seek(k * _BLOCK)
            data = f.read(_BLOCK)
        with _BLOCKS_LOCK:
            if key not in _BLOCKS:
                _BLOCKS[key] = data
                _BLOCKS_SIZE[0] += len(data)
                while _BLOCKS_SIZE[0] > _BLOCKS_MAX and len(_BLOCKS) > 1:
                    _BLOCKS_SIZE[0] -= len(_BLOCKS.pop(next(iter(_BLOCKS))))
        return data
    finally:
        if mine:
            with _BLOCKS_LOCK:
                _BLOCKS_WAIT.pop(key, None)
            ev.set()


_PREFETCHING = threading.Lock()   # (one read ahead at a time for the whole radio)


def _prefetch(path, ident, k):
    with _BLOCKS_LOCK:
        if (path, ident, k) in _BLOCKS or (path, ident, k) in _BLOCKS_WAIT:
            return
    if k * _BLOCK >= ident[0] or not _PREFETCHING.acquire(blocking=False):
        return

    def fetch():
        try:
            with contextlib.suppress(OSError):
                _block(path, ident, k)
        finally:
            _PREFETCHING.release()
    threading.Thread(target=fetch, daemon=True).start()


def read_range(path, a, b):
    """Bytes a..b of a file, from the shared cache (read in 1 MB pieces); the piece after them is fetched aside."""
    if b <= a:
        return b""
    ident = _ident(path)
    first, last = a // _BLOCK, (b - 1) // _BLOCK
    out = b"".join(_block(path, ident, k) for k in range(first, last + 1))
    _prefetch(path, ident, last + 1)
    return out[a - first * _BLOCK:b - first * _BLOCK]


_WARMING = threading.Lock()


def warm_at(s, t, secs=20):
    """Read what station s plays from moment t into the cache (a paused station: Play then starts from memory).
    One at a time - the page asks every 15 s while paused, and a slow NAS mustn't pile them up."""
    if not _WARMING.acquire(blocking=False):
        return
    try:
        _warm_at(s, t, secs)
    finally:
        _WARMING.release()


def _warm_at(s, t, secs):
    with contextlib.suppress(Exception):
        start, x = on_air(s, t)
        for item, path, seg_from, seg_len in plan_slot(LIB.stations[s], x, start):
            if seg_from + seg_len <= t:
                continue
            if seg_from > t + secs:
                break
            starts, ends, times = frame_index(path)
            i = bisect.bisect_right(times, max(0.0, t - seg_from) + item.get("lead", 0.0))
            j = bisect.bisect_right(times, max(0.0, t - seg_from) + item.get("lead", 0.0) + secs)
            if i < len(starts):
                read_range(path, starts[i], ends[min(len(ends) - 1, j)])


# --- the library --------------------------------------------------------------------------
def listdir(d):
    """A folder's names. Python's own listing (os.listdir) leaves files out of big folders on Docker
    Desktop's view of a network share (65 of 155 in one folder, 2026-12-01) while `find` lists them all,
    so both are asked."""
    names = set(os.listdir(d))
    if os.name == "nt":   # (Windows' own "find" is a different command - and its listing doesn't miss files)
        return sorted(names)
    try:
        out = subprocess.run(["find", d, "-mindepth", "1", "-maxdepth", "1", "-print0"],
                             capture_output=True, timeout=120).stdout
        names |= {os.fsdecode(x).rstrip("/").rsplit("/", 1)[-1] for x in out.split(b"\0") if x}
    except (OSError, subprocess.SubprocessError):
        pass
    return sorted(names)


def norm(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", norm(s)).strip("-")


def part_of_day(name):
    n = name.lower()
    for tag in ("night", "morning", "evening", "afternoon"):
        if f"({tag})" in n:
            return tag
    return None


class Library:
    """Every station: its songs and extras with their lengths, read from MUSIC; lengths kept in CACHE."""

    def __init__(self):
        self.stations = {}   # slug -> station dict
        self.info_path = os.path.join(CACHE, "lengths.json")
        try:
            with open(self.info_path) as f:
                self.info = json.load(f)
        except (OSError, ValueError):
            self.info = {}

    def length(self, path):
        # (Docker's link to the NAS now and then fails to read a file that is there - once at start-up it
        # stopped the whole radio, 2026-12-02: try again once, else leave the file out until the next scan)
        try:
            st = os.stat(path)
        except OSError:
            time.sleep(0.5)
            try:
                st = os.stat(path)
            except OSError as e:
                log("couldn't read", rel_key(path), "-", e.strerror)
                return None
        key = f"{rel_key(path)}|{st.st_size}|{int(st.st_mtime)}"  # (the same inside and outside Docker)
        if key not in self.info:
            try:
                self.info[key] = probe(path)
            except OSError:
                self.info[key] = None
        return self.info[key]

    def scan(self, apply=True, check=None):
        """Every station - in each music folder, and the hand-made ones (put in use now, or - apply=False - only
        returned)."""
        found = {}
        for root in music_folders():
            self.scan_root(root, found, check)
        for cs in LIBCFG["stations"]:
            if check:
                check()
            try:
                st = self.custom_station(cs)
            except OSError as e:
                log(f"{cs.get('name')}: couldn't read it - {e}")
                st = None
            if st and st["slug"] not in found:
                found[st["slug"]] = st
        os.makedirs(CACHE, exist_ok=True)
        tmp = tmp_for(self.info_path)
        with open(tmp, "w") as f:
            json.dump(self.info, f)
        replace_file(tmp, self.info_path)
        self.save_list(found)
        if apply:
            self.stations = found
        _SPLIT.clear()
        log(f"library: {len(found)} stations, {sum(len(s['songs']) for s in found.values())} songs, "
            f"{sum(len(v) for s in found.values() for v in s['extras'].values())} station clips")
        return found

    def scan_root(self, root, found, check=None):
        """The stations in one music folder: <collection>/<station>/ (see the top of this file)."""
        # ("Ads" at the top: commercials for every collection's ad breaks - a collection's own "Ads" folder comes first)
        shared_ads = []
        for name in listdir(root):
            if name.lower() in AD_FOLDERS and os.path.isdir(os.path.join(root, name)):
                shared_ads += [self.item(os.path.join(root, name, f), "Ads")
                               for f in listdir(os.path.join(root, name)) if f.lower().endswith(".mp3")]
        shared_ads = [x for x in shared_ads if x]
        for game in listdir(root):
            gdir = os.path.join(root, game)
            if not os.path.isdir(gdir) or game.startswith((".", "_")) or game.lower() in AD_FOLDERS | NEWS_FOLDERS:
                continue
            short = re.sub(r"\s*\(\d{4}\)\s*$", "", game)
            # (a game's own "Ads" folder: commercials any of its stations can play - not a station)
            game_ads = []
            for name in listdir(gdir):
                if name.lower() in AD_FOLDERS and os.path.isdir(os.path.join(gdir, name)):
                    game_ads += [self.item(os.path.join(gdir, name, f), "Ads")
                                 for f in listdir(os.path.join(gdir, name)) if f.lower().endswith(".mp3")]
            game_ads = [x for x in game_ads if x] or shared_ads
            game_news = []   # (a game's "News" folder: bulletins its stations play now and then instead of the ads)
            for name in listdir(gdir):
                if name.lower() in NEWS_FOLDERS and os.path.isdir(os.path.join(gdir, name)):
                    game_news += [self.item(os.path.join(gdir, name, f), "News")
                                  for f in listdir(os.path.join(gdir, name)) if f.lower().endswith(".mp3")]
            game_news = [x for x in game_news if x]
            for name in listdir(gdir):
                if name.lower() in AD_FOLDERS | NEWS_FOLDERS:
                    continue
                if check:
                    check()   # (a cancelled job stops here - nothing is saved or put in use)
                sdir = os.path.join(gdir, name)
                if not os.path.isdir(sdir) or name.startswith("."):
                    continue
                title = re.sub(r"^\d+\.\s*", "", name)
                year = re.search(r"\((\d{4})\)\s*$", game)
                st = {"slug": slug(f"{short} {title}"), "name": title, "game": short, "dir": sdir,
                      "year": int(year.group(1)) if year else 0,
                      "songs": [], "extras": {}}
                if st["slug"] in found:   # (the same collection / station name in two music folders: the first counts)
                    log(f"{short} / {title}: also in {root} - the one in the first music folder is used")
                    continue
                for f in sorted(listdir(sdir), key=natural):
                    if f.lower().endswith(".mp3") and not re.search(r"\[stem \d+\]", f, re.I):  # (a mix's stems: the full mix plays)
                        st["songs"].append(self.item(os.path.join(sdir, f), "song"))
                edir = os.path.join(sdir, EXTRAS)
                if os.path.isdir(edir):
                    for kind in listdir(edir):
                        kdir = os.path.join(edir, kind)
                        if os.path.isdir(kdir):
                            st["extras"][kind] = [self.item(os.path.join(kdir, f), kind)
                                                  for f in listdir(kdir) if f.lower().endswith(".mp3")]
                st["songs"] = [x for x in st["songs"] if x]
                for k in list(st["extras"]):
                    st["extras"][k] = [x for x in st["extras"][k] if x]
                if game_ads and st["songs"] and not st["extras"].get("Ads") and any(st["extras"].get(k) for k in ("Ads & News Intros", "DJ Talk", "Song Intros & Outros", "Idents")):
                    # (the game's commercials - or the shared ones - for its stations with station audio;
                    #  a station's own "Ads" folder replaces them: GTA V's country stations have their own list)
                    st["extras"]["Ads"] = [dict(x) for x in game_ads]
                if game_news and st["songs"] and st["extras"].get("Ads & News Intros"):
                    st["extras"]["News"] = [dict(x) for x in game_news]
                if self.finish(st):
                    found[st["slug"]] = st

    def finish(self, st):
        """A station's last steps - its format, its type, where each file's sound starts and ends. False if it has
        nothing to play."""
        if not st["songs"] and not any(st["extras"].values()):
            return False
        every = st["songs"] + [x for v in st["extras"].values() for x in v]
        st["format"] = max(((x["sr"], x["ch"]) for x in (st["songs"] or every)),
                           key=lambda f: sum(1 for x in (st["songs"] or every) if (x["sr"], x["ch"]) == f))
        st["auto_kind"] = station_kind(st)
        # (the older games: one long recording of the station, played round and round)
        st["auto_loop"] = st["auto_kind"] == "sequence" and len(st["songs"]) == 1 and not any(st["extras"].values())
        apply_kind(st)   # (unless the editor says otherwise)
        if st["kind"] != "podcast":  # (the measured start / end of each file, where known)
            for x in st["songs"] + [y for v in st["extras"].values() for y in v]:
                p = playable_path(st, x)
                e = EDGES.get(edge_key(p)) if p else None
                if e:
                    x["lead"], x["dur"] = e["lead"], round(e["tail"] - e["lead"], 3)
        return True

    def custom_station(self, cs):
        """A station made in the editor: songs from any folders (with their subfolders) and playlists, and
        station audio from the folders chosen for it."""
        st = {"slug": cs["id"], "name": cs["name"], "game": cs.get("collection") or "My stations", "dir": None,
              "year": int(cs.get("year") or 0), "songs": [], "extras": {}, "custom": True}
        seen = set()
        for src in cs.get("sources") or []:
            paths = m3u_entries(src) if src.lower().endswith((".m3u", ".m3u8")) else mp3s_in(src)
            for path in paths:
                if path in seen:
                    continue
                seen.add(path)
                x = self.item(path, "song")
                if x:
                    x["title"] = track_title(path, x["title"])
                    st["songs"].append(x)
        for kind, folder in (cs.get("extras") or {}).items():
            if kind in EXTRA_KINDS and folder:
                st["extras"][kind] = [x for x in (self.item(p, kind) for p in mp3s_in(folder)) if x]
        return st if self.finish(st) else None

    LIST_PATH = os.path.join(CACHE, "library.json")

    def save_list(self, found):
        """The stations and their files as last read - the radio starts from this, then looks for changes."""
        try:
            tmp = tmp_for(self.LIST_PATH)
            with open(tmp, "w") as f:
                json.dump({s: {k: v for k, v in st.items() if not k.startswith("_")} for s, st in found.items()}, f)
            replace_file(tmp, self.LIST_PATH)
        except (OSError, TypeError, ValueError) as e:
            log("couldn't save the station list:", e)

    def load_list(self):
        try:
            with open(self.LIST_PATH) as f:
                found = json.load(f)
        except (OSError, ValueError):
            return None
        for st in found.values():
            st["format"] = tuple(st.get("format") or ())
            # (the type its files suggest - a list saved before the editor has only the one it played as)
            st.setdefault("auto_kind", st["kind"])
            st.setdefault("auto_loop", bool(st.get("loop")))
            apply_kind(st)   # (and the one chosen in the editor, if any)
        return found or None

    def item(self, path, kind):
        info = self.length(path)
        if not info or info["dur"] < 0.5:
            return None
        base = re.sub(r"^\d+\.\s*", "", os.path.splitext(os.path.basename(path))[0])  # ("08. Artist - Title")
        return {"path": path, "kind": kind, "dur": round(info["dur"], 3), "sr": info["sr"], "ch": info["ch"],
                "title": base, "pod": part_of_day(base)}


def natural(s):
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", s)]


# ---- where music can come from (the editor's Music folders and hand-made stations) --------------------------------
# The main music folder (MUSIC) always; more folders and hand-made stations are set in the editor and kept in
# cache/library_config.json. Only folders inside MUSIC or a MEDIA_ROOTS folder (in Docker: what's mounted under
# /media) can be used or browsed - the rest of the computer can't.
LIBCFG_PATH = os.path.join(CACHE, "library_config.json")
MEDIA_ROOTS = [os.path.abspath(p) for p in os.environ.get("MEDIA_ROOTS", "").split(os.pathsep) if p.strip()]
EXTRA_KINDS = ["Idents", "DJ Talk", "Song Intros & Outros", "Ads & News Intros", "Talk & Segments", "Ads", "Time of Day"]
# (a song's own intro / outro: "DJ Intro - Artist - Title 01.mp3", "Intro - Artist - Title.mp3" or
#  "Station - DJ Outro - Artist - Title.mp3" - matched to the song "Artist - Title")
IO_NAME = re.compile(r"(?:^|\bDJ |- )(Intro|Outro) - (.+)$")
WALK_MAX = 20000   # (files read from one source folder, at most)


def roots():
    return [os.path.abspath(MUSIC)] + [r for r in MEDIA_ROOTS if r != os.path.abspath(MUSIC)]


def inside_roots(path):
    """Whether a path is inside the main music folder or a MEDIA_ROOTS folder (links followed)."""
    try:
        real = os.path.realpath(path)
    except (OSError, ValueError):
        return False
    return any(real == os.path.realpath(r) or real.startswith(os.path.realpath(r).rstrip(os.sep) + os.sep) for r in roots())


def load_libcfg():
    try:
        with open(LIBCFG_PATH) as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    d = d if isinstance(d, dict) else {}
    return {"folders": [p for p in d.get("folders") or [] if isinstance(p, str)],
            "stations": [x for x in d.get("stations") or [] if isinstance(x, dict) and x.get("id") and x.get("name")]}


LIBCFG = load_libcfg()


def save_libcfg():
    os.makedirs(CACHE, exist_ok=True)
    with open(tmp_for(LIBCFG_PATH), "w") as f:
        json.dump(LIBCFG, f, indent=1)
    replace_file(tmp_for(LIBCFG_PATH), LIBCFG_PATH)


def music_folders():
    """The folders read for collections and stations: the main one, then the ones added in the editor."""
    out = [MUSIC]
    for p in LIBCFG["folders"]:
        if os.path.isdir(p) and inside_roots(p) and os.path.abspath(p) not in map(os.path.abspath, out):
            out.append(p)
    return out


def mp3s_in(folder):
    """Every MP3 in a folder and its subfolders, in name order (not station audio / ads folders, not hidden ones)."""
    if not (os.path.isdir(folder) and inside_roots(folder)):
        return []
    out, todo = [], [folder]
    while todo and len(out) < WALK_MAX:
        d = todo.pop(0)
        try:
            names = listdir(d)
        except OSError:
            continue
        for n in sorted(names, key=natural):
            if n.startswith("."):
                continue
            p = os.path.join(d, n)
            if n.lower().endswith(".mp3") and not re.search(r"\[stem \d+\]", n, re.I):
                out.append(p)
            elif n != EXTRAS and n.lower() not in AD_FOLDERS | NEWS_FOLDERS and os.path.isdir(p):
                todo.append(p)
    return out[:WALK_MAX]


def m3u_entries(path):
    """A playlist's MP3s that are here (an entry may be relative to the playlist, or a full path)."""
    if not (os.path.isfile(path) and inside_roots(path)):
        return []
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "://" in line:
            continue
        p = line.replace("\\", "/")
        p = p if os.path.isabs(p) else os.path.join(os.path.dirname(path), p)
        p = os.path.normpath(p)
        if p.lower().endswith(".mp3") and os.path.isfile(p) and inside_roots(p):
            out.append(p)
    return out


def m3u_count(path):
    """(found, listed) - how many of a playlist's entries are here."""
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            listed = sum(1 for l in f.read().splitlines() if l.strip() and not l.strip().startswith("#"))
    except OSError:
        listed = 0
    return len(m3u_entries(path)), listed


def track_title(path, title):
    """A hand-made station's song title as "Artist - Title": its file name when that already says so, else the
    artist from the folders above it (Artist/Album/01 Track.mp3) and the track without its number."""
    if " - " in title:
        return title
    parts = os.path.normpath(path).split(os.sep)
    track = re.sub(r"^\s*(\d+[-.]?)?\d+\s*[-.]?\s*", "", title).strip() or title
    if len(parts) >= 3:
        artist = re.sub(r"\s*\(\d{4}\)\s*$", "", parts[-3]).strip()
        if artist and not artist.isdigit():
            return f"{artist} - {track}"
    return track


def browse(path, files=False):
    """The editor's folder picker: the folders and playlists in a folder (the roots when none is given) - and with
    files, its MP3s too (a set time's clip)."""
    if not path:
        return {"path": "", "parent": None, "dirs": [{"name": r, "path": r} for r in roots() if os.path.isdir(r)], "playlists": [], "mp3s": 0, "files": []}
    if not (os.path.isdir(path) and inside_roots(path)):
        raise ValueError("that folder can't be used")
    dirs, lists, mp3s, mp3_list = [], [], 0, []
    for n in sorted(listdir(path), key=natural):
        if n.startswith("."):
            continue
        p = os.path.join(path, n)
        if os.path.isdir(p):
            dirs.append({"name": n, "path": p})
        elif n.lower().endswith((".m3u", ".m3u8")):
            lists.append({"name": n, "path": p})
        elif n.lower().endswith(".mp3"):
            mp3s += 1
            if files and len(mp3_list) < 1000:
                mp3_list.append({"name": n, "path": p})
    parent = os.path.dirname(path.rstrip(os.sep))
    at_root = any(os.path.abspath(path) == r for r in roots())
    return {"path": path, "parent": "" if at_root else parent, "dirs": dirs[:500], "playlists": lists[:200], "mp3s": mp3s, "files": mp3_list}


def update_libcfg(d):
    """The editor's Music folders and hand-made stations. Raises ValueError with what's wrong."""
    if "folders" in d:
        folders = []
        for p in d["folders"] or []:
            p = str(p).strip()
            if not p:
                continue
            if not (os.path.isdir(p) and inside_roots(p)):
                raise ValueError(f"{p} isn't a folder the radio can use")
            if os.path.abspath(p) != os.path.abspath(MUSIC) and p not in folders:
                folders.append(p)
        LIBCFG["folders"] = folders
    if d.get("station"):
        x = d["station"]
        name = " ".join(str(x.get("name") or "").split())[:80]
        if not name:
            raise ValueError("give the station a name")
        sources = [str(p) for p in x.get("sources") or [] if str(p).strip()]
        if not sources:
            raise ValueError("add a folder or playlist for its music")
        for p in sources:
            ok = os.path.isfile(p) if p.lower().endswith((".m3u", ".m3u8")) else os.path.isdir(p)
            if not (ok and inside_roots(p)):
                raise ValueError(f"{p} can't be used")
        extras = {}
        for k, p in (x.get("extras") or {}).items():
            if k in EXTRA_KINDS and p:
                if not (os.path.isdir(p) and inside_roots(p)):
                    raise ValueError(f"{p} can't be used")
                extras[k] = p
        collection = " ".join(str(x.get("collection") or "").split())[:80] or "My stations"
        sid = x.get("id") if any(c["id"] == x.get("id") for c in LIBCFG["stations"]) else None
        if not sid:   # (a new one: an id from its names, kept for good - like a folder station's)
            base, n = slug(f"{collection} {name}") or "station", 2
            sid = base
            while sid in LIB.stations or any(c["id"] == sid for c in LIBCFG["stations"]):
                sid, n = f"{base}-{n}", n + 1
        entry = {"id": sid, "name": name, "collection": collection, "year": int(x.get("year") or 0),
                 "sources": sources, "extras": extras}
        LIBCFG["stations"] = [c for c in LIBCFG["stations"] if c["id"] != sid] + [entry]
    if d.get("delete_station"):
        LIBCFG["stations"] = [c for c in LIBCFG["stations"] if c["id"] != d["delete_station"]]
    save_libcfg()
    return LIBCFG


def is_song(title, station):
    """ "ARTIST - Title", not a show ("Drunk Kings - Episode #402 - ...") or a part ("Hit The Bricks 3")."""
    return (" - " in title and not title.lower().startswith(station.lower() + " -")
            and not re.search(r"\bepisode\b|#\d", title, re.I))


def station_kind(st):
    """gta: songs with station audio between them; shuffle: songs; talk: shows in order with talk
    clips between them (WKTT, The Wipe); sequence: episodes / a mix, in order."""
    music = sum(1 for x in st["songs"] if is_song(x["title"], st["name"]))
    if st["songs"] and (st["extras"].get("Idents") or st["extras"].get("DJ Talk") or st["extras"].get("Song Intros & Outros")):
        return "gta"   # (GTA V's stations have only the DJ intros cut from their broadcasts)
    if st["songs"] and music >= 0.6 * len(st["songs"]) and len(st["songs"]) >= 6:
        return "shuffle"
    if st["extras"].get("Talk & Segments"):
        return "talk"
    if st["songs"] and all(x["title"].lower().startswith(st["name"].lower() + " - ") for x in st["songs"]):
        return "podcast"  # ("Drunk Kings - Episode #402 - Family": episodes, played on demand - not live)
    return "sequence"


# --- silence at the start / end of a file ---------------------------------------------------------
# Many rips end in seconds of silence (up to 7.6 s in a sample of songs; idents ~2 s), so a song then an
# ident could mean 10 s of dead air. Where the sound really starts and ends is measured once per file
# (its first 15 s and last 25 s only), and the schedule and streams use just that part - cut at MP3
# frames, so still no transcoding.
EDGES_PATH = os.path.join(CACHE, "edges.json")
SILENCE = "silencedetect=n=-50dB:d=0.4"
MIN_TRIM = 0.8    # (silence shorter than this is left)
KEEP_TAIL = 0.3   # (a moment of the fade kept)


def edge_key(path):
    st = os.stat(path)
    if os.path.abspath(path).startswith(os.path.abspath(CACHE) + os.sep):
        return f"c:{os.path.relpath(path, CACHE)}|{st.st_size}|{int(st.st_mtime)}"
    return f"m:{rel_key(path)}|{st.st_size}|{int(st.st_mtime)}"


def _silences(args):
    out = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", *args, "-af", SILENCE, "-f", "null", "-"],
                         capture_output=True, text=True, timeout=120).stderr
    starts = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", out)]
    ends = [float(x) for x in re.findall(r"silence_end: (-?[\d.]+)", out)]
    return starts, ends


def measure_edges(path, dur):
    """{"lead", "tail"}: seconds of silence to skip at the start, and where the sound ends."""
    lead, tail = 0.0, dur
    starts, ends = _silences(["-t", "15", "-i", path])
    if starts and starts[0] <= 0.05 and ends and ends[0] >= MIN_TRIM:
        lead = max(0.0, ends[0] - 0.05)
    ss = max(0.0, dur - 25)
    starts, ends = _silences(["-ss", f"{ss:.3f}", "-i", path])
    if starts:
        last = starts[-1]
        open_ended = len(ends) < len(starts) or ends[-1] >= (dur - ss) - 0.3
        if open_ended and (dur - ss) - last >= MIN_TRIM:
            tail = min(dur, ss + last + KEEP_TAIL)
    if tail - lead < 1.0:  # (silent, or nearly: left as it is)
        lead, tail = 0.0, dur
    return {"lead": round(lead, 3), "tail": round(tail, 3)}


def load_edges():
    try:
        with open(EDGES_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


EDGES = load_edges()


async def measure_all(lib):
    """Measure every file not measured yet (3 at a time); then rescan so the schedules use it."""
    def gather():  # (a look at every file on the NAS: aside, not on the main loop - see convert_all)
        todo, seen = [], set()
        for st in list(lib.stations.values()):
            if st["kind"] == "podcast":
                continue
            for x in st["songs"] + [y for v in st["extras"].values() for y in v]:
                p = playable_path(st, x)
                if p and p not in seen:
                    seen.add(p)
                    try:
                        if edge_key(p) not in EDGES:
                            todo.append((p, x))
                    except OSError:
                        pass
        return todo
    todo = await asyncio.to_thread(gather)
    if not todo:
        return
    log(f"measuring silence at the start / end of {len(todo)} files (once)")
    sem = asyncio.Semaphore(3)
    done = 0

    async def one(p, x):
        nonlocal done
        async with sem:
            try:
                info = probe(p)
                EDGES[edge_key(p)] = await asyncio.to_thread(measure_edges, p, info["dur"] if info else x["dur"])
            except Exception as e:
                log("couldn't measure", p, str(e)[:100])
            done += 1
            if done % 200 == 0:
                save_edges()
    await asyncio.gather(*(one(p, x) for p, x in todo))
    save_edges()
    log(f"measured {len(todo)} files - the schedules now use their real start / end")
    enqueue("scan")


def save_edges():
    tmp = tmp_for(EDGES_PATH)
    with open(tmp, "w") as f:
        json.dump(EDGES, f)
    replace_file(tmp, EDGES_PATH)


# --- one-time conversion of clips in another format ------------------------------------------
def cached_path(item):
    return os.path.join(CACHE, "converted", rel_key(item["path"]))


def playable_path(st, item):
    """The file to stream: the original, or its converted copy (None while it's still to be made)."""
    if (item["sr"], item["ch"]) == st["format"]:
        return item["path"]
    p = cached_path(item)
    return p if os.path.exists(p) else None


# The DJ's clips are ripped ~4.5 LU quieter than the songs (-16 vs -11.5 LUFS): made 3 dB louder in the same
# one-time conversion (a limiter keeps peaks under full scale) - about 1.5 LU under the music, like radio.
# Bump CONVERT_VERSION when the settings change: the converted copies are then made again.
CONVERT_VERSION = "3: DJ clips set 1.5 LU under their station's songs, limited"
DJ_UNDER = 1.5   # (the DJ this far under the station's songs, as on radio)
# (GTA VI's DJ clips were ripped ~4.5 LU under its songs; GTA V's, cut from mastered broadcasts, ~5 LU over
# its quiet song rips - so the level is set from each station's own songs, not a fixed boost)


def loudness(path):
    """Integrated loudness (LUFS) of a file, or None."""
    try:
        e = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", path, "-af", "ebur128", "-f", "null", "-"],
                           capture_output=True, text=True, timeout=600).stderr
        m = re.findall(r"I:\s+(-?[\d.]+) LUFS", e)
        v = float(m[-1]) if m else None
        return v if v is not None and v > -70 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def station_loudness(st):
    """The median loudness of (up to 8 of) a station's songs."""
    songs = [x for x in st["songs"]][:: max(1, len(st["songs"]) // 8)][:8]
    vals = sorted(v for v in (loudness(x["path"]) for x in songs) if v is not None)
    return vals[len(vals) // 2] if vals else None
DJ_KINDS = {"DJ Talk", "Song Intros & Outros", "Ads & News Intros"}


async def convert_all(lib):
    mark = os.path.join(CACHE, "converted", ".version")
    try:
        with open(mark) as f:
            same = f.read() == CONVERT_VERSION
    except OSError:
        same = False
    if not same and os.path.isdir(os.path.join(CACHE, "converted")):
        log(f"conversion settings changed ({CONVERT_VERSION}): the converted copies are made again")
        await asyncio.to_thread(shutil.rmtree, os.path.join(CACHE, "converted"), True)
    os.makedirs(os.path.join(CACHE, "converted"), exist_ok=True)
    with open(mark, "w") as f:
        f.write(CONVERT_VERSION)
    def gather():
        # (looks at ~10,000 files through Docker's link to the NAS: done aside - on the main loop it held up
        # every page and stream for ~25 s after each library read, 2026-12-02)
        todo, seen = [], set()
        for st in list(lib.stations.values()):
            for x in st["songs"] + [y for v in st["extras"].values() for y in v]:
                # (a shared ad is listed by every station: one copy is made, once)
                if (x["sr"], x["ch"]) != st["format"] and cached_path(x) not in seen and not os.path.exists(cached_path(x)):
                    seen.add(cached_path(x))
                    todo.append((st, x))
        return todo
    todo = await asyncio.to_thread(gather)
    if not todo:
        return
    log(f"converting {len(todo)} clips to their station's format (once; kept in the cache)")
    sem = asyncio.Semaphore(2)
    levels = {}
    for slug in {st["slug"] for st, x in todo if x["kind"] in DJ_KINDS}:
        levels[slug] = await asyncio.to_thread(station_loudness, lib.stations[slug])
    log("station loudness (LUFS): " + ", ".join(f"{lib.stations[k]['name']} {v:.1f}" for k, v in levels.items() if v is not None))

    async def one(st, x):
        async with sem:
            dst = cached_path(x)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            tmp = dst + ".part.mp3"
            sr, ch = st["format"]
            boost = []
            if x["kind"] in DJ_KINDS and levels.get(st["slug"]) is not None:   # (the DJ's clips; songs, idents, ads keep theirs)
                own = await asyncio.to_thread(loudness, x["path"])
                if own is not None:
                    gain = max(-12.0, min(6.0, levels[st["slug"]] - DJ_UNDER - own))
                    boost = ["-af", f"volume={gain:.1f}dB,alimiter=limit=0.95:level=disabled"]
            p = await asyncio.create_subprocess_exec(
                "ffmpeg", "-v", "error", "-y", "-i", x["path"], "-map", "0:a:0", "-map_metadata", "-1", *boost,
                "-ar", str(sr), "-ac", str(ch), "-c:a", "libmp3lame", "-b:a", "192k", "-write_xing", "0", tmp,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
            _, err = await p.communicate()
            if p.returncode == 0:
                replace_file(tmp, dst)
            else:
                log("couldn't convert", x["path"], err.decode(errors="replace")[-200:])
    await asyncio.gather(*(one(st, x) for st, x in todo))
    log("conversion done")


# --- the schedules -----------------------------------------------------------------------------
def is_night(t, mix=None):
    m = mix or MIX_NORMAL
    h = datetime.datetime.fromtimestamp(t, TZ).hour
    return h >= m["night"] or h < m["morning"]


_SPLIT = {}


def pick(rng, pool, t, mix=None):
    """A clip for the time of day: the night ones at night, the others by day (any if there are none)."""
    if not pool:
        return None
    key = (id(pool), len(pool))
    if key not in _SPLIT:  # (split once per pool, not on every pick)
        _SPLIT[key] = ([x for x in pool if x["pod"] == "night"], [x for x in pool if x["pod"] != "night"])
    night, day = _SPLIT[key]
    return rng.choice((night if is_night(t, mix) else day) or pool)


def for_the_hour(pool, t, mix=None):
    """Time-of-day lines for the hour at t: the part of the day it's in (Settings -> Station mix -> Times of day;
    normally morning 6-12, afternoon 12-17, evening 17-20, night 20-6, radio time)."""
    if not pool:
        return []
    m = mix or MIX_NORMAL
    h = datetime.datetime.fromtimestamp(t, TZ).hour
    part = "morning" if m["morning"] <= h < m["afternoon"] else "afternoon" if m["afternoon"] <= h < m["evening"] \
        else "evening" if m["evening"] <= h < m["night"] else "night"
    return [x for x in pool if x["pod"] == part]


def song_key(title):
    return norm(re.sub(r"\s+\d+$", "", title))


# How often the station's own audio is mixed in between songs (Settings - Station mix). NORMAL is the rules as
# they always were, so the same timelines; 0 = never. Each schedule keeps the mix it was made with.
MIX_NORMAL = {"ads_every": 12, "ident_every": 3, "dj_every": 5, "talk_every": 15, "intro_pct": 35, "outro_pct": 20,
              # (the parts of the day, by the hour each starts (radio time): time-of-day lines - "(Morning)" ... "(Night)"
              #  in their names - play in their part; night versions of clips - "(Night)" - from night to morning)
              "morning": 6, "afternoon": 12, "evening": 17, "night": 20}
MIX_LIMITS = {"ads_every": (3, 100), "ident_every": (1, 50), "dj_every": (2, 100), "talk_every": (2, 100),
              "intro_pct": (0, 100), "outro_pct": (0, 100), "morning": (0, 23), "afternoon": (0, 23), "evening": (0, 23), "night": (0, 23)}
DAY_PARTS = ("morning", "afternoon", "evening", "night")


def build_cycle(st, k, t0, mix=None, ovl=None):
    """Cycle k of a station's schedule: one pass through its songs, with station audio between them.
    The same station and k always give the same cycle, so the schedule is known without being stored."""
    mix = mix or MIX_NORMAL
    ads, idents, dj, talk = mix["ads_every"], mix["ident_every"], mix["dj_every"], mix["talk_every"]
    rng = random.Random(f"{st['slug']}:{k}")
    items, t = [], t0

    def add(x):
        nonlocal t
        if x:
            items.append((t, x))
            t += x["dur"]

    if st["kind"] == "podcast":  # (on demand: no live schedule)
        return items, t + 86400 * 365
    if st["kind"] == "sequence":
        for x in st["songs"] + [y for v in st["extras"].values() for y in v]:
            add(x)
        return items, t
    if st["kind"] == "talk":  # (show parts in order, a talk clip after every other part)
        talk = st["extras"].get("Talk & Segments", [])
        ads = st["extras"].get("Ads", [])
        for n, x in enumerate(st["songs"], 1):
            add(x)
            if ads:  # (an ad break after each show part, as in the game - only stations with their own ads)
                for ad in rng.sample(ads, min(len(ads), rng.choice((1, 2)))):
                    add(ad)
            if n % 2 == 0 and talk:
                add(rng.choice(talk))
        return items, t
    songs = st["songs"][:]
    rng.shuffle(songs)
    for i in range(1, len(songs)):  # (no artist twice in a row)
        if norm(songs[i]["title"].split(" - ")[0]) == norm(songs[i - 1]["title"].split(" - ")[0]):
            j = rng.randrange(len(songs))
            songs[i], songs[j] = songs[j], songs[i]
    if st["kind"] == "shuffle":
        for x in songs:
            add(x)
        return items, t
    ex = st["extras"]
    if "_io" not in st:  # (each song's own DJ intros / outros, found once per station)
        st["_io"] = ({}, {})
        for x in ex.get("Song Intros & Outros", []):
            m = IO_NAME.search(x["title"])
            if m:
                st["_io"][0 if m.group(1) == "Intro" else 1].setdefault(song_key(m.group(2)), []).append(x)
    intros, outros = st["_io"]
    for n, song in enumerate(songs, 1):
        key = song_key(song["title"])
        ident_done = False
        na = k * len(songs) + n  # (ad breaks count on from the last pass: a station with fewer songs than "ads every" still gets them)
        if talk and n % talk == 0 and ex.get("Talk & Segments"):
            add(pick(rng, ex["Talk & Segments"], t, mix))
        elif ads and na % ads == 0 and dj and ex.get("Ads & News Intros"):   # (DJs off: no "into the ads" line either)
            add(pick(rng, ex["Ads & News Intros"], t, mix))
            if ex.get("News") and rng.random() < 0.3:   # (now and then the news instead of the ads, as in the game)
                add(rng.choice(ex["News"]))
            elif ex.get("Ads"):  # (an ad break, when there are ads - "Ads" in a game's or station's folder)
                for ad in rng.sample(ex["Ads"], min(len(ex["Ads"]), rng.choice((1, 2)))):
                    add(ad)
            if idents:
                add(pick(rng, ex.get("Idents", []), t, mix))
                ident_done = True  # (12 is also a multiple of 3: not a second ident - seen as "ident + ident")
        elif ads and na % ads == 0 and ex.get("Ads"):  # (ads but no "into the ads" lines - GTA V's rips: a plain break)
            for ad in rng.sample(ex["Ads"], min(len(ex["Ads"]), rng.choice((1, 2)))):
                add(ad)
            if idents and ex.get("Idents"):
                add(pick(rng, ex["Idents"], t, mix))
                ident_done = True
        elif dj and n % dj == 0 and (ex.get("DJ Talk") or ex.get("Time of Day")):
            # (a station with time-of-day lines - "Good morning Los Santos" - plays one now and then, at the right
            # hour; stations without them draw nothing extra, so their timelines don't change)
            tod = for_the_hour(ex.get("Time of Day"), t, mix)
            if tod and (rng.random() < 0.35 or not ex.get("DJ Talk")):
                add(rng.choice(tod))
            elif ex.get("DJ Talk"):
                add(pick(rng, ex["DJ Talk"], t, mix))
        if idents and n % idents == 0 and ex.get("Idents") and not ident_done:
            add(pick(rng, ex["Idents"], t, mix))
        ci = rng.choice(intros[key]) if intros.get(key) and rng.random() < mix["intro_pct"] / 100 else None
        co = rng.choice(outros[key]) if outros.get(key) and rng.random() < mix["outro_pct"] / 100 else None
        # (the DJ over the song's start / end, where it fits - ovl: the station's plans, as its schedule was made
        # with them; otherwise before / after the song, as it always was)
        pi = (ovl or {}).get(ci["path"]) if ci else None
        po = (ovl or {}).get(co["path"]) if co else None
        if ci and not pi:
            add(ci)
        if pi or po:
            add(dict(song, dur=round(song["dur"] + (pi["pre"] if pi else 0.0) + (po["post"] if po else 0.0), 6), song_dur=song["dur"],
                     pre=pi["pre"] if pi else 0.0, pi=pi, po=po, ovl_i=ci if pi else None, ovl_o=co if po else None))
        else:
            add(song)
        if co and not po:
            add(co)
    return items, t


def schedule_code():
    """The code that decides a station's timeline (its cycles' order and lengths)."""
    return "".join(inspect.getsource(f) for f in (build_cycle, pick, is_night, song_key, norm, part_of_day, for_the_hour)) + IO_NAME.pattern


class Schedule:
    """Where each station is at any moment: its cycles laid end to end from EPOCH (lengths remembered)."""

    def __init__(self, st, use_saved=True):
        self.st = st
        # (the mix it's made with - kept, so a change doesn't upset it midway. Only stations that mix station audio
        # between songs use it: for the rest it's left at Normal, so a mix change doesn't touch them)
        self.mix = dict(current_mix()) if st["kind"] == "gta" else dict(MIX_NORMAL)
        self.ovl = ovl_table(st) if st["kind"] == "gta" else {}   # (where the DJ goes over the music - kept, like the mix)
        self.starts = [EPOCH]          # cycle k starts at starts[k]
        self.cache = {}
        self.lock = threading.RLock()  # (the warm-up thread and requests both extend the schedule)
        self.until = EPOCH             # (known up to here: the end of the furthest cycle worked out)
        # (working the cycles out from EPOCH takes a while - and longer every month - so their start
        # times are kept in the cache, for as long as the station's files and rules stay the same)
        sig = json.dumps([EPOCH, NIGHT, st["kind"], [(x["title"], x["dur"]) for x in st["songs"]],
                          {k: [(x["title"], x["dur"]) for x in v] for k, v in sorted(st["extras"].items())}])
        # (the saved start times stay good until the station's files or the scheduling rules change - only the
        # code that lays out a cycle counts, so editing anything else no longer means minutes of working out)
        self.sig = hashlib.sha1((sig + json.dumps(self.mix, sort_keys=True) + json.dumps(self.ovl, sort_keys=True) + schedule_code()).encode()).hexdigest()
        self.saved_path = os.path.join(CACHE, "schedules", st["slug"] + ".json")
        self.saved = 1
        # (a full broadcast - the same recording(s) in the same order, round and round: every cycle is as long as
        # the last, so where it is now is arithmetic. Worked out cycle by cycle from 1 Jan it took ~2 minutes for
        # the older games - GTA II's 90-second loops came round 422,000 times; this takes a millisecond)
        self.period = None
        if st["kind"] == "sequence":
            items, end = build_cycle(st, 0, EPOCH, self.mix, self.ovl)
            if items and end > EPOCH:
                self.period = end - EPOCH
                self.until = float("inf")
                return
        try:
            if not use_saved:   # (a rebuild from scratch: worked out again from EPOCH)
                raise OSError
            with open(self.saved_path) as f:
                d = json.load(f)
            if d.get("sig") == self.sig and d.get("starts"):
                self.starts = d["starts"]
                self.saved = len(self.starts)
                self.until = self.starts[-1]
        except (OSError, ValueError):
            pass

    def ready(self, t=None):
        """Worked out up to now (a quick look - no waiting for the lock)."""
        # (the end of the furthest cycle worked out - not the start of the last one: a cycle can be hours long,
        # and checking its start kept 28 long stations "tuning in" for good, 2026-12-02)
        return self.st["kind"] == "podcast" or self.until > (t or time.time())

    def save(self):
        with self.lock:
            self._save()

    def _save(self):
        if len(self.starts) > self.saved:
            os.makedirs(os.path.dirname(self.saved_path), exist_ok=True)
            tmp = tmp_for(self.saved_path)
            try:
                with open(tmp, "w") as f:
                    json.dump({"sig": self.sig, "starts": self.starts}, f)
                replace_file(tmp, self.saved_path)
                self.saved = len(self.starts)
            except OSError as e:   # (only a copy to start from next time: never let it fail a page or a stream)
                log(f"{self.st['name']}: couldn't save its schedule ({e}) - trying again later")
                with contextlib.suppress(OSError):
                    os.remove(tmp)

    def cycle(self, k):
        if self.period:   # (a full broadcast: cycle k starts at k periods after EPOCH)
            if k not in self.cache:
                if len(self.cache) > 8:
                    self.cache.clear()
                self.cache[k] = build_cycle(self.st, k, EPOCH + k * self.period, self.mix, self.ovl)[0]
            return self.cache[k]
        with self.lock:
            while len(self.starts) <= k:
                _, end = build_cycle(self.st, len(self.starts) - 1, self.starts[-1], self.mix, self.ovl)
                self.starts.append(end)
                if len(self.starts) - self.saved >= 200:
                    self._save()
            if k not in self.cache:
                if len(self.cache) > 8:
                    self.cache.clear()
                self.cache[k] = build_cycle(self.st, k, self.starts[k], self.mix, self.ovl)[0]
            return self.cache[k]

    def at(self, t):
        """(start, item) playing at time t."""
        if self.period:
            items = self.cycle(int((t - EPOCH) // self.period))
            for start, x in reversed(items):
                if start <= t:
                    return start, x
            return items[0] if items else None
        k = len(self.starts) - 2 if len(self.starts) > 1 else 0
        while True:
            items = self.cycle(k)
            if not items:
                return None
            end = items[-1][0] + items[-1][1]["dur"]
            if t < self.starts[k]:
                k -= 1
            elif t >= end:
                k += 1
            else:
                if end > self.until:
                    self.until = end
                for start, x in reversed(items):
                    if start <= t:
                        return start, x
                return items[0]

    def songs_around(self, t, before=5, after=5):
        """The last `before` songs that finished before t (newest first), and the next `after` songs to start after it."""
        if self.period:
            return [], []
        if not self.at(t):  # (also works out the cycles up to t)
            return [], []
        k = max(i for i, s0 in enumerate(self.starts) if s0 <= t)
        songs = [(s0, x) for kk in range(max(0, k - 1), k + 3) for s0, x in self.cycle(kk) if x["kind"] == "song"]
        past = [(s0, x) for s0, x in songs if s0 + x["dur"] <= t]
        future = [(s0, x) for s0, x in songs if s0 > t]
        return past[-before:][::-1], future[:after]


# --- song info and artwork (Apple's iTunes Search API, looked up once per song, kept in the cache) ---
INFO_PATH = os.path.join(CACHE, "info.json")
ART_SONGS = os.path.join(CACHE, "art", "songs")
ART_STATIONS = os.path.join(CACHE, "art", "stations")
ART_GAMES = os.path.join(CACHE, "art", "games")    # (each game's logo, <game slug>.png - shown over its shelf)
INFO_GAP = 3.5          # seconds between lookups (Apple allows about 20 a minute)
INFO_RETRY = 30 * 86400  # a song with no match is asked about again after this long


VERSION_WORDS = r"\b(live|remix|mix|version|edit|emote|karaoke|instrumental|sped up|slowed|acoustic|demo|cover|tribute)\b"


def split_song(title):
    """("ARTIST FT. X", "Title") from "ARTIST FT. X - Title" (GTA V: "Artist Feat. X - Title")."""
    artist, sep, name = title.partition(" - ")
    return (artist.strip(), name.strip()) if sep else ("", title.strip())


def lead_artist(artist):
    return re.split(r"\s+(?:ft\.?|feat\.?|featuring|&|x|and|with|,)\s+|,\s*", artist, maxsplit=1, flags=re.I)[0].strip()


def bare(name):
    return norm(re.sub(r"[\(\[].*?[\)\]]", " ", name))


def save_art(url):
    """A cover picture from a URL, kept in CACHE/art/songs under a name made from the URL; its file name."""
    art = hashlib.sha1(url.encode()).hexdigest()[:16] + ".jpg"
    path = os.path.join(ART_SONGS, art)
    if not os.path.exists(path):
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=30) as r:
            data = r.read()
        os.makedirs(ART_SONGS, exist_ok=True)
        with open(tmp_for(path), "wb") as f:
            f.write(data)
        replace_file(tmp_for(path), path)
    return art


def _agrees(our_artist, our_name, their_artist, their_name):
    """The same song? Its title and lead artist agree (as Apple's matching is checked)."""
    ours, theirs = bare(our_name), bare(their_name or "")
    t = 1.0 if ours and (ours == theirs or (len(ours) > 3 and (ours in theirs or theirs in ours))) else \
        difflib.SequenceMatcher(None, ours, theirs).ratio()
    lead = norm(lead_artist(our_artist))
    a = 1.0 if lead and lead in norm(their_artist or "") else difflib.SequenceMatcher(None, lead, norm(their_artist or "")).ratio()
    return t >= 0.85 and a >= 0.7


def deezer_lookup(title):
    """Deezer's match for a song Apple didn't have: names, album, year and its big cover (no key needed)."""
    artist, name = split_song(title)
    lead = lead_artist(artist)
    plain = re.sub(r"[\(\[].*?[\)\]]", " ", name).strip()
    q = urllib.parse.quote(f'artist:"{lead}" track:"{plain}"')
    with urllib.request.urlopen(urllib.request.Request(f"https://api.deezer.com/search?q={q}&limit=10",
                                                       headers={"User-Agent": UA}), timeout=20) as r:
        results = json.load(r).get("data") or []
    for x in results:
        if _agrees(artist, name, (x.get("artist") or {}).get("name"), x.get("title")):
            alb = x.get("album") or {}
            year = None
            if alb.get("id"):
                with contextlib.suppress(Exception):
                    with urllib.request.urlopen(f"https://api.deezer.com/album/{alb['id']}", timeout=20) as r:
                        year = (json.load(r).get("release_date") or "")[:4] or None
            art = save_art(alb["cover_xl"]) if alb.get("cover_xl") else None
            return {"status": "found", "at": time.time(), "artist": (x.get("artist") or {}).get("name"), "title": x.get("title"),
                    "album": alb.get("title"), "year": year, "genre": None, "art": art, "from": "deezer"}
    return None


MB_UA = UA
_MB = {"next": 0.0}


def mb_lookup(title):
    """MusicBrainz: the song's first release year (the original, not a remaster's) and, through the Cover Art
    Archive, a cover - for songs nothing else found. One request a second at most, as MusicBrainz asks."""
    artist, name = split_song(title)
    lead = lead_artist(artist)
    plain = re.sub(r"[\(\[].*?[\)\]]", " ", name).strip()
    esc = lambda t: re.sub(r'([+\-&|!(){}\[\]^"~*?:\\/])', r"\\\1", t)
    q = urllib.parse.quote(f'recording:"{esc(plain)}" AND artist:"{esc(lead)}"')
    time.sleep(max(0.0, _MB["next"] - time.time()))
    _MB["next"] = time.time() + 1.5   # (MusicBrainz turns away anything quicker than ~1 a second: some room)
    with urllib.request.urlopen(urllib.request.Request(f"https://musicbrainz.org/ws/2/recording/?query={q}&fmt=json&limit=10",
                                                       headers={"User-Agent": MB_UA}), timeout=20) as r:
        recs = json.load(r).get("recordings") or []
    best = None
    for x in recs:
        credit = " ".join(c.get("name", "") for c in x.get("artist-credit") or [])
        if int(x.get("score") or 0) >= 85 and _agrees(artist, name, credit, x.get("title")) and x.get("first-release-date"):
            if not best or x["first-release-date"] < best["first-release-date"]:
                best = x
    if not best:
        return None
    rg = next((rel.get("release-group", {}).get("id") for rel in best.get("releases") or []
               if (rel.get("release-group") or {}).get("primary-type") in ("Album", "Single", "EP")), None)
    return {"year": best["first-release-date"][:4], "rg": rg, "title": best.get("title"),
            "artist": " ".join(c.get("name", "") + c.get("joinphrase", "") for c in best.get("artist-credit") or []).strip()}


LYRICS_PATH = os.path.join(CACHE, "lyrics.json")


class Lyrics:
    """LRCLIB (free, no key): a song's lyrics - timed to the song when they're synced. Looked up when the song
    is on; kept in CACHE/lyrics.json (a song with none is asked about again after 30 days)."""
    def __init__(self):
        try:
            with open(LYRICS_PATH) as f:
                self.data = json.load(f)
        except (OSError, ValueError):
            self.data = {}
        self.lock = threading.Lock()

    def peek(self, artist, title):
        """What's known (None: never looked up, or a miss old enough to ask again) - no network."""
        hit = self.data.get(norm(f"{artist} - {title}"))
        if hit and (hit.get("synced") or hit.get("plain") or time.time() - hit["at"] < 30 * 86400):
            return hit
        return None

    def known(self, artist, title):
        return self.peek(artist, title) is not None

    def put(self, artist, title, value):
        with self.lock:
            self.data[norm(f"{artist} - {title}")] = value
            with open(tmp_for(LYRICS_PATH), "w") as f:
                json.dump(self.data, f)
            replace_file(tmp_for(LYRICS_PATH), LYRICS_PATH)

    def get(self, artist, title, album=None, length=None):
        key = norm(f"{artist} - {title}")
        hit = self.data.get(key)
        if hit and (hit.get("synced") or hit.get("plain") or time.time() - hit["at"] < 30 * 86400):
            return hit
        plain = re.sub(r"\s*[\(\[].*?[\)\]]", "", title).strip()
        q = urllib.parse.urlencode({"track_name": plain, "artist_name": lead_artist(artist)})
        with urllib.request.urlopen(urllib.request.Request(f"https://lrclib.net/api/search?{q}",
                                                           headers={"User-Agent": UA}), timeout=20) as r:
            results = json.load(r) or []
        # (the version closest in length - the radio's copy can differ from the album's - synced ones first)
        good = [x for x in results if _agrees(artist, title, x.get("artistName"), x.get("trackName")) and not x.get("instrumental")]
        good.sort(key=lambda x: (not x.get("syncedLyrics"), abs((x.get("duration") or 0) - (length or x.get("duration") or 0))))
        x = good[0] if good else {}
        out = {"at": time.time(), "synced": x.get("syncedLyrics") or None, "plain": x.get("plainLyrics") or None,
               "duration": x.get("duration")}
        with self.lock:
            self.data[key] = out
            with open(tmp_for(LYRICS_PATH), "w") as f:
                json.dump(self.data, f)
            replace_file(tmp_for(LYRICS_PATH), LYRICS_PATH)
        return out


LYRICS = Lyrics()


class SongInfo:
    def __init__(self):
        try:
            with open(INFO_PATH) as f:
                self.data = json.load(f)
        except (OSError, ValueError):
            self.data = {}
        self.wanted = set()   # (stations someone listens to: their songs first)
        self.busy = False     # (the "Look up song info" job is running: the background loop waits)

    def get(self, title):
        return self.data.get(song_key(title))

    def save(self):
        tmp = tmp_for(INFO_PATH)
        with open(tmp, "w") as f:
            json.dump(self.data, f)
        replace_file(tmp, INFO_PATH)

    def lookup(self, title):
        """Apple's best match for the song, if its artist and title really agree; and its cover art."""
        artist, name = split_song(title)
        lead = lead_artist(artist)
        plain = re.sub(r"[\(\[].*?[\)\]]", " ", name)
        term = urllib.parse.quote(f"{lead} {plain}".strip())
        req = urllib.request.Request(f"https://itunes.apple.com/search?media=music&entity=song&limit=10&term={term}",
                                     headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            results = json.load(r).get("results") or []
        best, score = None, 0.0
        ours = bare(name)
        tags = set(re.findall(VERSION_WORDS, name.lower()))
        for x in results:
            theirs = bare(x.get("trackName", ""))
            t = 1.0 if ours and (ours == theirs or (len(ours) > 3 and (ours in theirs or theirs in ours))) else \
                difflib.SequenceMatcher(None, ours, theirs).ratio()
            a = 1.0 if norm(lead) and norm(lead) in norm(x.get("artistName", "")) else \
                difflib.SequenceMatcher(None, norm(lead), norm(x.get("artistName", ""))).ratio()
            # (a live / remixed / other version only when ours is one too)
            extra = set(re.findall(VERSION_WORDS, (x.get("trackName", "") + " " + x.get("collectionName", "")).lower())) - tags
            total = t + a - 0.6 * bool(extra)
            if t >= 0.85 and a >= 0.7 and total > score:
                best, score = x, total
        if not best:
            try:
                dz = deezer_lookup(title)
            except Exception:
                dz = None
            return dz or self.lastfm_fallback(title) or {"status": "none", "at": time.time()}
        art = None
        if best.get("artworkUrl100"):
            art = hashlib.sha1(best["artworkUrl100"].encode()).hexdigest()[:16] + ".jpg"   # (the same name as always)
            if not os.path.exists(os.path.join(ART_SONGS, art)):
                url = best["artworkUrl100"].replace("100x100bb", "600x600bb")
                replace_file(os.path.join(ART_SONGS, save_art(url)), os.path.join(ART_SONGS, art))
        return {"status": "found", "at": time.time(), "artist": best.get("artistName"), "title": best.get("trackName"),
                "album": best.get("collectionName"), "year": (best.get("releaseDate") or "")[:4] or None,
                "genre": best.get("primaryGenreName"), "art": art}

    def lastfm_fallback(self, title):
        """Apple had no match: Last.fm's album art and name for the song, if it has them."""
        if not lastfm_key():
            return None
        artist, name = split_song(title)
        try:
            t = LFM.track(lead_artist(artist), re.sub(r"\s*[\(\[].*?[\)\]]", "", name).strip())
        except Exception:
            return None
        if not t.get("image"):
            return None
        art = hashlib.sha1(t["image"].encode()).hexdigest()[:16] + ".jpg"
        path = os.path.join(ART_SONGS, art)
        if not os.path.exists(path):
            with urllib.request.urlopen(urllib.request.Request(t["image"], headers={"User-Agent": UA}), timeout=30) as r:
                data = r.read()
            os.makedirs(ART_SONGS, exist_ok=True)
            with open(tmp_for(path), "wb") as f:
                f.write(data)
            replace_file(tmp_for(path), path)
        return {"status": "found", "at": time.time(), "artist": artist, "title": name, "album": t.get("album"),
                "year": None, "genre": (t.get("tags") or [None])[0], "art": art, "from": "lastfm"}

    def todo(self):
        out = []
        for st in LIB.stations.values():
            if st["kind"] not in ("gta", "shuffle"):
                continue
            for x in st["songs"]:
                d = self.data.get(song_key(x["title"]))
                if not d or (d["status"] == "none" and time.time() - d["at"] > INFO_RETRY):
                    out.append((0 if st["slug"] in self.wanted else 1, x["title"]))
        for b in bios().values():   # (the published song lists of the one-file broadcasts - for their bio pages - last)
            for t in b.get("songs") or []:
                d = self.data.get(song_key(t))
                if " - " in t and (not d or (d["status"] == "none" and time.time() - d["at"] > INFO_RETRY)):
                    out.append((2, t))
        return [t for _, t in sorted(set(out))]

    def mb_todo(self):
        """Songs MusicBrainz hasn't been asked about: every found one (for its original year) and the ones nothing
        found (for anything at all) - those again after INFO_RETRY."""
        return [k for k, d in self.data.items() if "mb" not in d or (d["mb"] is None and time.time() - d.get("mb_at", 0) > INFO_RETRY)]

    def mb_apply(self, key, title):
        d = self.data[key]
        m = mb_lookup(title)
        d["mb"], d["mb_at"] = m, time.time()
        if not m:
            return
        if d.get("status") == "found":
            if m["year"] and (not d.get("year") or m["year"] < str(d["year"])):
                d["orig_year"] = m["year"]   # (Apple / Deezer gave a reissue's year)
        else:   # (nothing else found it: MusicBrainz's names, year and the Cover Art Archive's cover)
            art = None
            if m.get("rg"):
                with contextlib.suppress(Exception):
                    art = save_art(f"https://coverartarchive.org/release-group/{m['rg']}/front-500")
            self.data[key] = {"status": "found", "at": time.time(), "artist": m["artist"], "title": m["title"], "album": None,
                              "year": m["year"], "genre": None, "art": art, "from": "musicbrainz", "mb": m, "mb_at": time.time()}

    # ---- side files: everything looked up for a song is also written next to it on the NAS, so it's kept with the
    # music (and other players can use it) and never asked for again - "Song.json" (names, album, year, original
    # year, genre, whether it has lyrics), "Song.lrc" (lyrics) and "Song.jpg" (cover). Only these three are written;
    # an MP3 is never changed. The radio reads them back before it asks any service.
    def songs(self):
        """[(station, song item)] - every song on the music stations."""
        return [(st, x) for st in LIB.stations.values() if st["kind"] in ("gta", "shuffle") and not st.get("loop")
                for x in st["songs"] if is_song(x["title"], st["name"])]

    def import_side(self, st, x):
        """What a song's side files already say, taken in (nothing asked of any service). True if it had them."""
        base = os.path.splitext(x["path"])[0]
        try:
            with open(base + ".json") as f:
                side = json.load(f)
        except (OSError, ValueError):
            return False
        key = song_key(x["title"])
        if key not in self.data or self.data[key].get("status") != "found":
            art = None
            if os.path.exists(base + ".jpg"):
                with contextlib.suppress(OSError):
                    with open(base + ".jpg", "rb") as f:
                        data = f.read()
                    art = hashlib.sha1(data).hexdigest()[:16] + ".jpg"
                    if not os.path.exists(os.path.join(ART_SONGS, art)):
                        os.makedirs(ART_SONGS, exist_ok=True)
                        with open(os.path.join(ART_SONGS, art), "wb") as f:
                            f.write(data)
            self.data[key] = {"status": "found" if side.get("title") else "none", "at": time.time(), "artist": side.get("artist"),
                              "title": side.get("title"), "album": side.get("album"), "year": side.get("year"),
                              "genre": side.get("genre"), "art": art, "from": "side file"}
            if side.get("original_year"):
                self.data[key]["orig_year"] = side["original_year"]
            if "musicbrainz" in side:
                self.data[key]["mb"], self.data[key]["mb_at"] = side["musicbrainz"], time.time()
        card = song_card(st, x)
        if side.get("lyrics") and not LYRICS.known(card["artist"], card["title"]):
            synced = plain = None
            with contextlib.suppress(OSError):
                with open(base + ".lrc") as f:
                    text = f.read()
                synced, plain = (text, None) if re.search(r"^\[\d+:\d+", text, re.M) else (None, text)
            LYRICS.put(card["artist"], card["title"], {"at": time.time(), "synced": synced, "plain": plain, "duration": None})
        return True

    def write_side(self, st, x):
        """The song's side files, made or brought up to date (written only when something changed)."""
        key = song_key(x["title"])
        info = self.data.get(key) or {}
        card = song_card(st, x)
        lyr = LYRICS.peek(card["artist"], card["title"])
        if not info or lyr is None:
            return False
        found = info.get("status") == "found"
        side = {"title": info.get("title") if found else None, "artist": info.get("artist") if found else None,
                "album": info.get("album"), "year": info.get("year"), "original_year": info.get("orig_year"),
                "genre": info.get("genre"), "source": info.get("from") or ("apple" if found else None),
                "lyrics": "synced" if lyr.get("synced") else "plain" if lyr.get("plain") else None,
                "lyrics_source": "lrclib" if (lyr.get("synced") or lyr.get("plain")) else None,
                "looked_up": time.strftime("%Y-%m-%d", time.localtime(info.get("at") or time.time()))}
        if "mb" in info:
            side["musicbrainz"] = info["mb"]
        base = os.path.splitext(x["path"])[0]
        text = json.dumps(side, indent=1, ensure_ascii=False)
        changed = False
        try:
            with open(base + ".json") as f:
                same = json.load(f) == side
        except (OSError, ValueError):
            same = False
        if not same:
            with open(base + ".json", "w") as f:   # (written in place: renames on the NAS share misbehave)
                f.write(text)
            changed = True
        words = lyr.get("synced") or lyr.get("plain")
        if words and not os.path.exists(base + ".lrc"):
            with open(base + ".lrc", "w") as f:
                f.write(words)
            changed = True
        if found and info.get("art") and not os.path.exists(base + ".jpg") and os.path.exists(os.path.join(ART_SONGS, info["art"])):
            with open(os.path.join(ART_SONGS, info["art"]), "rb") as f, open(base + ".jpg", "wb") as g:
                g.write(f.read())
            changed = True
        return changed

    async def run(self):
        """In the background: Apple's info for new songs only. Lyrics, MusicBrainz and the side files are the Settings
        job "Look up song info" (queued by itself after a scan finds new songs)."""
        while True:
            todo = [] if self.busy else self.todo()
            if not todo:
                await asyncio.sleep(600)
                continue
            log(f"song info: {len(todo)} songs to look up (one every {INFO_GAP:g} s)")
            done = 0
            for title in todo[:200]:
                if self.busy:
                    break
                try:
                    self.data[song_key(title)] = await asyncio.to_thread(self.lookup, title)
                    done += 1
                except Exception as e:  # (no internet, Apple busy...: try again later)
                    log("song info: lookup failed -", str(e)[:120])
                    await asyncio.sleep(60)
                if done % 20 == 0:
                    self.save()
                await asyncio.sleep(INFO_GAP)
            self.save()

INFO = SongInfo()


# ---- Last.fm (only with LASTFM_API_KEY set): an artist's bio, tags and similar artists, and a song's tags and
# album art when Apple had none. Looked up when someone's listening, kept in CACHE/lastfm.json (redone after 30 days).
LASTFM_ENV = os.environ.get("LASTFM_API_KEY", "").strip()
LASTFM_KEY_PATH = os.path.join(CACHE, "lastfm_key")   # (the key saved from Settings - wins over .env's)


def lastfm_key():
    try:
        with open(LASTFM_KEY_PATH) as f:
            return f.read().strip() or LASTFM_ENV
    except OSError:
        return LASTFM_ENV


def lastfm_status():
    """For Settings: whether a key is set and where from - never the key itself, just its last 4 characters."""
    k = lastfm_key()
    return {"set": bool(k), "hint": ("…" + k[-4:]) if k else "", "from": ("settings" if os.path.exists(LASTFM_KEY_PATH) else "env") if k else None}


def lastfm_save(key):
    """Settings' Save: the key is tried on Last.fm first (an artist lookup) - only a working one is kept. An empty
    key removes it (back to .env's, if there is one)."""
    key = (key or "").strip()
    if not key:
        try:
            os.remove(LASTFM_KEY_PATH)
        except OSError:
            pass
        return dict(lastfm_status(), ok=True)
    if not re.fullmatch(r"[0-9a-fA-F]{32}", key):
        return dict(lastfm_status(), ok=False, error="That doesn't look like a Last.fm API key (32 letters and numbers).")
    q = urllib.parse.urlencode({"method": "artist.getInfo", "artist": "Kenny Loggins", "api_key": key, "format": "json"})
    try:
        with urllib.request.urlopen(urllib.request.Request(f"https://ws.audioscrobbler.com/2.0/?{q}", headers={"User-Agent": UA}), timeout=20) as r:
            d = json.load(r)
    except urllib.error.HTTPError as e:
        try:
            d = json.load(e)
        except Exception:
            d = {"error": e.code, "message": str(e)}
    except Exception as e:
        return dict(lastfm_status(), ok=False, error=f"Couldn't reach Last.fm to check the key ({str(e)[:80]}).")
    if d.get("error"):
        return dict(lastfm_status(), ok=False, error="Last.fm didn't accept that key" + (f": {d.get('message')}" if d.get("message") else "."))
    tmp = tmp_for(LASTFM_KEY_PATH)
    with open(tmp, "w") as f:
        f.write(key)
    os.chmod(tmp, 0o600)
    replace_file(tmp, LASTFM_KEY_PATH)
    return dict(lastfm_status(), ok=True)
LASTFM_PATH = os.path.join(CACHE, "lastfm.json")
LASTFM_AGE = 30 * 86400


class LastFM:
    def __init__(self):
        try:
            with open(LASTFM_PATH) as f:
                self.data = json.load(f)
        except (OSError, ValueError):
            self.data = {}
        self.data.setdefault("artists", {}); self.data.setdefault("tracks", {})
        self.lock = threading.Lock()

    def save(self):
        with self.lock:
            with open(tmp_for(LASTFM_PATH), "w") as f:
                json.dump(self.data, f)
            replace_file(tmp_for(LASTFM_PATH), LASTFM_PATH)

    def call(self, method, **params):
        q = urllib.parse.urlencode(dict(params, method=method, api_key=lastfm_key(), format="json", autocorrect=1))
        req = urllib.request.Request(f"https://ws.audioscrobbler.com/2.0/?{q}", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)

    @staticmethod
    def tags(block):
        return [t["name"] for t in ((block or {}).get("tag") or []) if isinstance(t, dict) and t.get("name")][:6]

    def artist(self, name):
        k = norm(name)
        hit = self.data["artists"].get(k)
        if hit and time.time() - hit["at"] < LASTFM_AGE:
            return hit
        a = self.call("artist.getInfo", artist=name).get("artist") or {}
        bio = re.sub(r"<a [^>]*>.*?</a>\.?", "", (a.get("bio") or {}).get("summary") or "", flags=re.S).strip()
        out = {"at": time.time(), "name": a.get("name") or name, "bio": html.unescape(bio),
               "tags": self.tags(a.get("tags")),
               "similar": [x["name"] for x in ((a.get("similar") or {}).get("artist") or [])][:8],
               "listeners": int((a.get("stats") or {}).get("listeners") or 0) or None}
        self.data["artists"][k] = out
        self.save()
        return out

    def track(self, artist, title):
        k = norm(f"{artist} - {title}")
        hit = self.data["tracks"].get(k)
        if hit and time.time() - hit["at"] < LASTFM_AGE:
            return hit
        t = self.call("track.getInfo", artist=artist, track=title).get("track") or {}
        imgs = {i.get("size"): i.get("#text") for i in ((t.get("album") or {}).get("image") or []) if isinstance(i, dict)}
        out = {"at": time.time(), "tags": self.tags(t.get("toptags")), "album": (t.get("album") or {}).get("title"),
               "image": imgs.get("extralarge") or imgs.get("large") or None,
               "listeners": int(t.get("listeners") or 0) or None}
        self.data["tracks"][k] = out
        self.save()
        return out


LFM = LastFM()


def song_extra(artist, title):
    """The Now Playing extras for a song: tags, the artist's bio and similar artists - with the stations that play
    each similar artist (tap to tune in)."""
    if not lastfm_key() or not artist:
        return {"enabled": bool(lastfm_key())}
    a = LFM.artist(lead_artist(artist))
    t = LFM.track(lead_artist(artist), re.sub(r"\s*[\(\[].*?[\)\]]", "", title or "").strip()) if title else {}
    plays = {}
    for st in LIB.stations.values():
        if st["kind"] in ("gta", "shuffle"):
            for x in st["songs"]:
                plays.setdefault(norm(lead_artist(split_song(x["title"])[0])), set()).add(st["slug"])
    similar = [{"name": n, "stations": sorted(plays.get(norm(n), ()))[:3]} for n in a.get("similar", [])]
    return {"enabled": True, "artist": a.get("name"), "bio": a.get("bio"), "tags": t.get("tags") or a.get("tags") or [],
            "similar": similar, "listeners": a.get("listeners")}


_ART = {"t": 0.0, "stations": set(), "games": set()}


def art_files():
    """What's in the artwork folders - read once a minute, not ~400 look-ups for every station list."""
    if time.time() - _ART["t"] > 60:
        for key, d in (("stations", ART_STATIONS), ("games", ART_GAMES),
                       ("custom_station", ART_CUSTOM["station"]), ("custom_collection", ART_CUSTOM["collection"])):
            try:
                _ART[key] = set(os.listdir(d))
            except OSError:
                _ART[key] = set()
        _ART["t"] = time.time()
    return _ART


# ---- "Match the Station": each station logo's own colours - a primary and (if it has one) a second, different
# one - worked out once (ffmpeg reads the logo as raw pixels) and kept in CACHE/palettes.json
PALETTES_PATH = os.path.join(CACHE, "palettes.json")
try:
    with open(PALETTES_PATH) as f:
        PALETTES = json.load(f)
except (OSError, ValueError):
    PALETTES = {}
PAL_BY_SLUG = {}


def logo_colors(path):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-vf", "scale=48:48:flags=area", "-frames:v", "1",
                          "-f", "rawvideo", "-pix_fmt", "rgba", "-"], capture_output=True, timeout=60, stdin=subprocess.DEVNULL).stdout
    bins, opaque, coloured = {}, 0, 0
    for i in range(0, len(raw) - 3, 4):
        r, g, b, a = raw[i], raw[i + 1], raw[i + 2], raw[i + 3]
        if a < 160:
            continue
        opaque += 1
        h, sat, v = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
        if sat < 0.35 or v < 0.25:   # (white, black, greys: not the logo's colour)
            continue
        coloured += 1
        w = sat * v
        e = bins.setdefault(int(h * 12) % 12, [0.0, 0.0, 0.0, 0.0])
        e[0] += w; e[1] += r * w; e[2] += g * w; e[3] += b * w
    if not opaque or coloured < 0.06 * opaque:
        return None   # (a black / white logo: its game's theme is used)
    ranked = sorted(bins.items(), key=lambda kv: -kv[1][0])
    hexc = lambda e: "#%02x%02x%02x" % tuple(round(e[k] / e[0]) for k in (1, 2, 3))
    top_bin, top = ranked[0]
    second = next((e for b, e in ranked[1:] if min(abs(b - top_bin), 12 - abs(b - top_bin)) >= 2 and e[0] >= 0.15 * top[0]), None)
    return {"p": hexc(top), "s": hexc(second) if second else None}


def compute_palettes():
    """Every station logo's colours (only new / changed logos are read)."""
    files, changed = art_files()["stations"], 0
    for slug in list(LIB.stations):
        name = next((f"{slug}.{e}" for e in ("jpg", "png", "webp") if f"{slug}.{e}" in files), None)
        if not name:
            PAL_BY_SLUG[slug] = None
            continue
        path = os.path.join(ART_STATIONS, name)
        try:
            stt = os.stat(path)
        except OSError:
            continue
        key = f"{name}|{stt.st_size}|{int(stt.st_mtime)}"
        if key not in PALETTES:
            try:
                PALETTES[key] = logo_colors(path)
            except (OSError, subprocess.SubprocessError):
                PALETTES[key] = None
            changed += 1
        PAL_BY_SLUG[slug] = PALETTES[key]
    if changed:
        with open(tmp_for(PALETTES_PATH), "w") as f:
            json.dump(PALETTES, f)
        replace_file(tmp_for(PALETTES_PATH), PALETTES_PATH)
        log(f"station colours: {changed} logos read")


def station_art(st):
    mine = custom_art("station", st["slug"])
    if mine:   # (a logo set in the editor - with its time, so a new one shows at once)
        return f"/art/custom/station/{mine}?v={int(os.path.getmtime(os.path.join(ART_CUSTOM['station'], mine)))}"
    have = art_files()["stations"]
    for ext in ("jpg", "png", "webp"):
        if f"{st['slug']}.{ext}" in have:
            return f"/art/station/{st['slug']}.{ext}"
    return f"/art/station/{st['slug']}.svg"  # (a drawn tile)


def game_logo(game):
    mine = custom_art("collection", game)
    if mine:
        return f"/art/custom/collection/{mine}?v={int(os.path.getmtime(os.path.join(ART_CUSTOM['collection'], mine)))}"
    return f"/art/game/{slug(game)}.png" if f"{slug(game)}.png" in art_files()["games"] else None


def tile_svg(st):
    """A title tile for a station without a logo, in colours from its name."""
    h = int(hashlib.sha1(st["slug"].encode()).hexdigest()[:4], 16) % 360
    words = st["name"].split()
    lines, line = [], ""
    for w in words:
        if len(line + " " + w) > 12 and line:
            lines.append(line)
            line = w
        else:
            line = (line + " " + w).strip()
    lines.append(line)
    text = "".join(f'<tspan x="40" dy="{0 if i == 0 else 58}">{html.escape(l)}</tspan>' for i, l in enumerate(lines[:4]))
    y = 300 - 29 * (len(lines[:4]) - 1)
    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 600 600"><defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
<stop offset="0" stop-color="hsl({h},70%,55%)"/><stop offset="1" stop-color="hsl({(h + 40) % 360},75%,30%)"/></linearGradient></defs>
<rect width="600" height="600" fill="url(#g)"/><text y="{y}" fill="#fff" font-family="-apple-system,Helvetica,Arial,sans-serif"
font-size="54" font-weight="800">{text}</text><text x="40" y="550" fill="#fff" fill-opacity=".75" font-family="-apple-system,Helvetica,Arial,sans-serif"
font-size="26" font-weight="600">{html.escape(st['game'])} · {'Podcast' if st['kind'] == 'podcast' else 'Talk' if st['kind'] == 'talk' else 'Radio'}</text></svg>"""


def song_card(st, x, start=None):
    """What the page shows for a song: names (Apple's when it matched), album, year, genre, artwork."""
    artist, name = split_song(x["title"])
    info = INFO.get(x["title"]) or {}
    found = info.get("status") == "found"
    return {"title": (info.get("title") if found else None) or name or x["title"],
            "artist": (info.get("artist") if found else None) or artist or st["name"],  # (a show segment: the station)
            "album": info.get("album") if found else None, "year": (info.get("orig_year") or info.get("year")) if found else None,
            "genre": info.get("genre") if found else None,
            "art": f"/art/song/{info['art']}" if found and info.get("art") else station_art(st),
            "start": start + x.get("pre", 0.0) if start is not None else None, "length": round(x.get("song_dur", x["dur"]))}


# ---- station bios (CACHE/bios.json, keyed by station slug): genre, hosts, description, and - for the long
# one-file broadcasts - the published song list. Read again whenever the file changes (edit it, no restart).
BIOS_PATH = os.path.join(CACHE, "bios.json")
_BIOS = {"m": None, "d": {}}


def bios():
    try:
        m = os.path.getmtime(BIOS_PATH)
    except OSError:
        return {}
    if m != _BIOS["m"]:
        try:
            with open(BIOS_PATH) as f:
                _BIOS["d"] = json.load(f)
            _BIOS["m"] = m
        except (OSError, ValueError):
            pass
    return _BIOS["d"]


# ---- a host's photo: Wikipedia's picture for the person - only when the page is clearly about a performer
# (a host known only by a character name - "Toni" - finds nothing, rather than someone else's face). Kept in
# CACHE/hosts.json + CACHE/art/hosts/; a miss is tried again after 30 days.
HOSTS_PATH = os.path.join(CACHE, "hosts.json")
ART_HOSTS = os.path.join(CACHE, "art", "hosts")
_HOSTS = {}
PERFORMER = re.compile(r"singer|musician|rapper|disc jockey|\bdj\b|actor|actress|model|presenter|host|comedian|"
                       r"record producer|broadcaster|songwriter|drummer|guitarist|composer|radio|television personality|band", re.I)


WIKI_UA = UA
_WIKI = {"next": 0.0, "until": 0.0, "lock": threading.Lock()}


def wiki_summary(title):
    """Wikipedia's page summary - one request every 1.5 s at most, and none while Wikipedia has asked us to wait."""
    with _WIKI["lock"]:
        if time.time() < _WIKI["until"]:
            raise TimeoutError("Wikipedia asked to wait")
        time.sleep(max(0.0, _WIKI["next"] - time.time()))
        _WIKI["next"] = time.time() + 1.5
        req = urllib.request.Request("https://en.wikipedia.org/api/rest_v1/page/summary/" + urllib.parse.quote(title.replace(" ", "_")),
                                     headers={"User-Agent": WIKI_UA})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return {}
            if e.code == 429:
                _WIKI["until"] = time.time() + float(e.headers.get("retry-after") or 60)
            raise


# (hosts whose Wikipedia page needs its exact title - a shared name, another name, or not a "performer" page)
HOST_WIKI = {"George Clinton": "George Clinton (funk musician)", "Karl Lagerfeld": "Karl Lagerfeld",
             "Luke Campbell": "Luther Campbell", "Jesco White": "Jesco White", "Don Cheto": "Don Cheto"}


def host_image(name):
    if not _HOSTS:
        try:
            with open(HOSTS_PATH) as f:
                _HOSTS.update(json.load(f))
        except (OSError, ValueError):
            _HOSTS["_"] = {}
    real = re.sub(r"\s*[\(\[].*?[\)\]]", "", name).strip().strip('"')
    hit = _HOSTS.get(real)
    if hit and (hit.get("img") or time.time() - hit["at"] < 30 * 86400):
        return f"/art/host/{hit['img']}" if hit.get("img") else None
    img = None
    try:
        # (the person's page; a name shared by several pages - "George Clinton" - is tried as a musician, a DJ...)
        exact = HOST_WIKI.get(real)
        for title in [exact] if exact else [real] + [f"{real} ({w})" for w in ("musician", "rapper", "singer", "DJ", "actor", "actress", "broadcaster")]:
            d = wiki_summary(title)
            if d.get("type") != "disambiguation":
                break
        src = (d.get("thumbnail") or {}).get("source")
        if d.get("type") == "standard" and src and (exact or PERFORMER.search((d.get("description") or "") + " " + (d.get("extract") or "")[:300])):
            img = hashlib.sha1(src.encode()).hexdigest()[:16] + ".jpg"
            path = os.path.join(ART_HOSTS, img)
            if not os.path.exists(path):
                with urllib.request.urlopen(urllib.request.Request(src, headers={"User-Agent": WIKI_UA}), timeout=15) as r:
                    data = r.read()
                os.makedirs(ART_HOSTS, exist_ok=True)
                with open(tmp_for(path), "wb") as f:
                    f.write(data)
                replace_file(tmp_for(path), path)
    except Exception:   # (no answer - the network, Wikipedia busy: not remembered, asked again next time)
        return None
    _HOSTS[real] = {"img": img, "at": time.time()}
    try:
        with open(tmp_for(HOSTS_PATH), "w") as f:
            json.dump(_HOSTS, f)
        replace_file(tmp_for(HOSTS_PATH), HOSTS_PATH)
    except OSError:
        pass
    return f"/art/host/{img}" if img else None


def station_bio(s):
    """A station's page: its bio, and every song on it - from its own files (with Apple's info and art), or for a
    one-file broadcast the published list."""
    st = LIB.stations[s]
    b = bios().get(s, {})
    songs = []
    if st["kind"] in ("gta", "shuffle") and not st.get("loop"):
        for x in st["songs"]:
            if is_song(x["title"], st["name"]):
                c = song_card(st, x)
                songs.append({k: c[k] for k in ("title", "artist", "album", "year", "art")})
        songs.sort(key=lambda c: (norm(c["artist"] or ""), norm(c["title"] or "")))
    elif b.get("songs"):
        for t in b["songs"]:
            c = song_card(st, {"title": t, "dur": 0})
            songs.append({k: c[k] for k in ("title", "artist", "album", "year", "art")})
    shows = [x["title"] for x in st["songs"]] if st["kind"] in ("talk", "sequence") and not st.get("loop") else []
    return {"slug": s, "name": shown_name(s, st), "game": shown_game(st["game"]), "year": covr(st["game"]).get("year") or st.get("year", 0), "art": station_art(st),
            "game_logo": game_logo(st["game"]), "kind": st["kind"], "loop": bool(st.get("loop")),
            "genre": b.get("genre") or "", "hosts": [{"name": h, "image": host_image(h)} for h in (b.get("hosts") or [])],
            "description": b.get("description") or "",
            "songs": songs, "shows": shows}


# --- the web server -------------------------------------------------------------------------
LIB = Library()

# ---- settings shared by every device (favorites, theme, endless rows) - kept in CACHE/prefs.json
PREFS_PATH = os.path.join(CACHE, "prefs.json")
THEMES = ("system", "light", "dark", "match",   # (match: a plugin's "Match the ..." - e.g. the GTA mode plugin's game themes)
          "station")                            # ("Match the Station" - colours from the selected station's logo)
THEME_ID = re.compile(r"[a-z][a-z0-9-]{0,29}")  # (a plugin's own themes)


def load_prefs():
    p = {"favorites": [], "theme": "system", "endless": True, "shuffle": False, "np_next": False, "np_recent": False, "np_station": True, "np_artist": False, "nightly_scan": False, "side_files": False, "brand_name": "", "preset": "none", "mix": dict(MIX_NORMAL)}
    try:
        with open(PREFS_PATH) as f:
            p.update(json.load(f))
    except (OSError, ValueError):
        pass
    return p


PREFS = load_prefs()


# ---- the radio's name and logo ------------------------------------------------------------------------------------
# Wavelength unless you've set your own - or a plugin gives a default name (plugin.json "defaults": the GTA mode
# plugin's "GTA Radio"). GTA mode was built in until 2026-12-08: a radio that had it on ("preset": "gta") is offered
# the plugin in Settings.
BRAND_DIR = os.path.join(CACHE, "brand")          # (an uploaded logo, as the app's icon sizes)
ICON_SIZES = {"icon-512.png": 512, "icon-192.png": 192, "apple-touch-icon.png": 180}
STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


def brand():
    """The radio's name and logo for the page: {"name", "default_name", "custom_logo", "v" (changes with the logo),
    "words" (a plugin's wording), "gta_plugin" (GTA mode was on: offer its plugin)}."""
    logo = os.path.join(BRAND_DIR, "icon-512.png")
    custom = os.path.isfile(logo)
    dflt = plugin_defaults()
    default = dflt.get("brand_name") or "Wavelength"
    return {"name": PREFS.get("brand_name") or default, "default_name": default, "custom_logo": custom,
            "v": int(os.path.getmtime(logo)) if custom else "default", "words": dflt.get("words", {}), "dj_over_max": dflt.get("dj_over_max", 6),
            "gta_plugin": PREFS.get("preset") == "gta" and "gta-mode" not in installed_plugins()}


def icon_file(name):
    """An app icon: the uploaded logo, else the default."""
    for d in (BRAND_DIR, STATIC):
        f = os.path.join(d, name)
        if os.path.isfile(f):
            return f
    return os.path.join(STATIC, name)


def save_logo(data):
    """A logo picture (bytes, any format ffmpeg reads) -> the app's icon sizes, cropped to a square. Raises ValueError
    if it isn't a picture."""
    os.makedirs(BRAND_DIR, exist_ok=True)
    src = tmp_for(os.path.join(BRAND_DIR, "upload"))
    with open(src, "wb") as f:
        f.write(data)
    try:
        for name, px in ICON_SIZES.items():
            out = tmp_for(os.path.join(BRAND_DIR, name)) + ".png"
            r = subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", src, "-frames:v", "1", "-vf",
                                f"scale={px}:{px}:force_original_aspect_ratio=increase:flags=lanczos,crop={px}:{px}", out],
                               capture_output=True, timeout=60)
            if r.returncode or not os.path.isfile(out):
                raise ValueError("that isn't a picture the radio can read (use a PNG, JPG or WebP)")
            replace_file(out, os.path.join(BRAND_DIR, name))
    finally:
        with contextlib.suppress(OSError):
            os.remove(src)


# ---- your changes to the library (the library editor): kept apart from what's found in the music folder ----------
# A station's id is its slug, made from its collection's and its own folder's names - it stays the same however it's
# renamed here, so favorites and schedules keep. A collection is known by its folder's name (without the year).
# {"stations": {id: {"name", "hidden", "kind", "genre", "order"}}, "collections": {folder name: {"name", "hidden", "year"}}}
OVERRIDES_PATH = os.path.join(CACHE, "overrides.json")
KINDS = {"gta": "Full station", "shuffle": "Shuffle", "talk": "Talk", "podcast": "Podcast", "sequence": "In order",
         "loop": "Looping broadcast"}   # ("loop": one long recording, round and round - kind "sequence" with loop)
ART_CUSTOM = {"station": os.path.join(CACHE, "art", "custom", "stations"), "collection": os.path.join(CACHE, "art", "custom", "collections")}


def load_overrides():
    try:
        with open(OVERRIDES_PATH) as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    d = d if isinstance(d, dict) else {}
    return {"stations": d.get("stations") if isinstance(d.get("stations"), dict) else {},
            "collections": d.get("collections") if isinstance(d.get("collections"), dict) else {}}


OVERRIDES = load_overrides()


def ovr(s):
    return OVERRIDES["stations"].get(s) or {}


def covr(game):
    return OVERRIDES["collections"].get(game) or {}


def shown_name(s, st):
    return ovr(s).get("name") or st["name"]


def shown_game(game):
    return covr(game).get("name") or game


def is_hidden(s, st):
    return bool(ovr(s).get("hidden") or covr(st["game"]).get("hidden"))


def apply_kind(st):
    """The station's type: the one chosen in the editor, else what its files look like (st["auto_kind"])."""
    want = ovr(st["slug"]).get("kind")
    if want in KINDS:
        st["kind"] = "sequence" if want == "loop" else want
        st["loop"] = want == "loop"
    else:
        st["kind"], st["loop"] = st["auto_kind"], st["auto_loop"]


def update_overrides(d):
    """The editor's changes: {"stations": {id: {...}}, "collections": {name: {...}}} - a value of "" / null / false
    takes that change back. Returns the stations whose type changed (they get new timetables)."""
    retyped = []
    for s, ch in ((d or {}).get("stations") or {}).items():
        if not isinstance(ch, dict) or not re.fullmatch(r"[a-z0-9-]{1,120}", str(s)):
            continue
        cur = dict(OVERRIDES["stations"].get(s) or {})
        for k, limit in (("name", 80), ("genre", 40)):
            if isinstance(ch.get(k), str):
                v = " ".join(ch[k].split())[:limit]
                cur.pop(k, None) if not v else cur.update({k: v})
        if isinstance(ch.get("hidden"), bool):
            cur.pop("hidden", None) if not ch["hidden"] else cur.update(hidden=True)
        if "kind" in ch and (ch["kind"] in KINDS or ch["kind"] in ("", None)):
            if (cur.get("kind") or "") != (ch["kind"] or ""):
                retyped.append(s)
            cur.pop("kind", None) if not ch["kind"] else cur.update(kind=ch["kind"])
        if "order" in ch and (ch["order"] is None or (isinstance(ch["order"], int) and not isinstance(ch["order"], bool))):
            cur.pop("order", None) if ch["order"] is None else cur.update(order=max(0, min(9999, ch["order"])))
        if cur:
            OVERRIDES["stations"][s] = cur
        else:
            OVERRIDES["stations"].pop(s, None)
    for g, ch in ((d or {}).get("collections") or {}).items():
        if not isinstance(ch, dict) or not isinstance(g, str) or not g or len(g) > 200:
            continue
        cur = dict(OVERRIDES["collections"].get(g) or {})
        if isinstance(ch.get("name"), str):
            v = " ".join(ch["name"].split())[:80]
            cur.pop("name", None) if not v else cur.update(name=v)
        if isinstance(ch.get("hidden"), bool):
            cur.pop("hidden", None) if not ch["hidden"] else cur.update(hidden=True)
        if "year" in ch and (ch["year"] is None or (isinstance(ch["year"], int) and not isinstance(ch["year"], bool))):
            cur.pop("year", None) if not ch["year"] else cur.update(year=max(1, min(9999, ch["year"])))
        if cur:
            OVERRIDES["collections"][g] = cur
        else:
            OVERRIDES["collections"].pop(g, None)
    os.makedirs(CACHE, exist_ok=True)
    with open(tmp_for(OVERRIDES_PATH), "w") as f:
        json.dump(OVERRIDES, f, indent=1)
    replace_file(tmp_for(OVERRIDES_PATH), OVERRIDES_PATH)
    # (a new type: a new timetable, worked out at once on its own - not behind a long job in the queue - while the
    #  station plays on its old one; then both switch over together, so it never drops off the page)
    retyped = [x for x in retyped if x in LIB.stations]
    if retyped:
        threading.Thread(target=retype, args=(retyped,), daemon=True).start()
    return OVERRIDES


def retype(slugs):
    try:
        for s in slugs:
            st = dict(LIB.stations[s])
            apply_kind(st)
            sch = Schedule(st)
            if st["kind"] != "podcast":
                sch.at(time.time() + 3600)
                sch.save()
            LIB.stations[s] = st
            SCHED[s] = sch
        GEN["n"] += 1   # (a page playing one of them reconnects, on its new timetable)
        log(f"station type changed: {', '.join(shown_name(s, LIB.stations[s]) for s in slugs)} - new timetable{'s' if len(slugs) > 1 else ''} in use")
    except Exception as e:
        log(f"station type change failed - {type(e).__name__}: {e}")


def custom_art(kind, key):
    """A logo uploaded in the editor (for a station: its id; a collection: slug of its folder name), else None."""
    name = f"{slug(key) if kind == 'collection' else key}.png"
    return name if name in art_files()["custom_" + kind] else None


def save_custom_art(kind, key, data):
    """A logo for a station / collection: kept as it is (up to 800 px), as a PNG."""
    d = ART_CUSTOM[kind]
    os.makedirs(d, exist_ok=True)
    src = tmp_for(os.path.join(d, "upload"))
    with open(src, "wb") as f:
        f.write(data)
    out = os.path.join(d, f"{slug(key) if kind == 'collection' else key}.png")
    try:
        tmp = tmp_for(out) + ".png"
        r = subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", src, "-frames:v", "1", "-vf",
                            "scale='min(800,iw)':'min(800,ih)':force_original_aspect_ratio=decrease:flags=lanczos", tmp],
                           capture_output=True, timeout=60)
        if r.returncode or not os.path.isfile(tmp):
            raise ValueError("that isn't a picture the radio can read (use a PNG, JPG or WebP)")
        replace_file(tmp, out)
    finally:
        with contextlib.suppress(OSError):
            os.remove(src)
    _ART["t"] = 0   # (seen at once)


# ---- your own CSS and JavaScript for the page (Settings -> Advanced; ?safe=1 on the address leaves them out) ------
CUSTOM_FILES = {"css": os.path.join(CACHE, "custom.css"), "js": os.path.join(CACHE, "custom.js")}
CUSTOM_MAX = 200 * 1024


def custom_code(kind):
    try:
        with open(CUSTOM_FILES[kind], encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def save_custom_code(kind, text):
    if len(text.encode()) > CUSTOM_MAX:
        raise ValueError(f"that's more than {CUSTOM_MAX // 1024} KB")
    if not text.strip():
        with contextlib.suppress(OSError):
            os.remove(CUSTOM_FILES[kind])
        return
    with open(tmp_for(CUSTOM_FILES[kind]), "w", encoding="utf-8") as f:
        f.write(text)
    replace_file(tmp_for(CUSTOM_FILES[kind]), CUSTOM_FILES[kind])


# ---- webhooks: the radio tells other things what's happening (Settings -> Webhooks) ------------------------------
# "song": a new song (or show) on a station someone's listening to; "listener": someone tunes in or out; "report":
# "Report a problem". Sent as JSON (Home Assistant and the like) or as a Discord message. In the background - a slow
# or failing one never holds the radio up; failures are logged now and then, not every time.
WEBHOOKS_PATH = os.path.join(CACHE, "webhooks.json")
HOOK_EVENTS = ("song", "listener", "report")
_HOOK_FAILED = {}
LAST_HOST = {"host": ""}   # (the address the page was last opened at - for artwork links in webhooks)


def load_hooks():
    try:
        with open(WEBHOOKS_PATH) as f:
            d = json.load(f)
        return [h for h in d.get("hooks") or [] if isinstance(h, dict) and h.get("url")]
    except (OSError, ValueError, AttributeError):
        return []


HOOKS = load_hooks()


def save_hooks(hooks):
    out = []
    for h in (hooks or [])[:20]:
        if not isinstance(h, dict):
            continue
        url = str(h.get("url") or "").strip()
        if not re.match(r"https?://[^\s/]+", url):
            raise ValueError(f"{url or 'an empty address'} isn't a web address (http:// or https://)")
        out.append({"id": re.sub(r"[^a-z0-9]", "", str(h.get("id") or ""))[:24] or hashlib.sha1(url.encode()).hexdigest()[:10],
                    "url": url[:500], "format": "discord" if h.get("format") == "discord" else "json",
                    "events": [e for e in HOOK_EVENTS if e in (h.get("events") or [])],
                    "enabled": h.get("enabled") is not False})
    HOOKS[:] = out
    with open(tmp_for(WEBHOOKS_PATH), "w") as f:
        json.dump({"hooks": out}, f, indent=1)
    replace_file(tmp_for(WEBHOOKS_PATH), WEBHOOKS_PATH)
    return out


def hook_text(event, data):
    if event == "song":
        who = f"{data['title']} - {data['artist']}" if data.get("artist") else data.get("title", "")
        return f"🎵 {who} · {data.get('station')}"
    if event == "listener":
        return f"{'📻' if data.get('change') == 'joined' else '👋'} {data.get('station')}: listener {data.get('change')} ({data.get('listeners')} now) - {data.get('who') or ''}"
    if event == "report":
        return f"⚠️ Problem reported - {data.get('station') or 'no station'} - {data.get('who')}" + (f": \"{data['note']}\"" if data.get("note") else "")
    return f"{brand()['name']}: {data.get('text', 'test')}"


def deliver(h, event, data):
    """One webhook, one event (in its own thread). Returns (ok, detail)."""
    body = {"event": event, "radio": brand()["name"], "time": datetime.datetime.now(TZ).isoformat(timespec="seconds"), **data}
    if h["format"] == "discord":
        payload = {"username": brand()["name"][:80], "content": hook_text(event, data)[:1900]}
        if event == "song" and data.get("art", "").startswith("http"):
            payload["embeds"] = [{"title": str(data.get("title"))[:250], "description": f"{data.get('artist') or ''}\n{data.get('station')}"[:1000],
                                  "thumbnail": {"url": data["art"]}}]
    else:
        payload = body
    req = urllib.request.Request(h["url"], data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return True, f"{r.status}"
    except urllib.error.HTTPError as e:
        detail = f"HTTP {e.code}"
    except Exception as e:
        detail = f"{type(e).__name__}: {e}"
    if time.time() - _HOOK_FAILED.get(h["id"], 0) > 600:
        _HOOK_FAILED[h["id"]] = time.time()
        log(f"webhook {h['url'][:40]}...: couldn't send \"{event}\" - {detail}")
    return False, detail


def notify(event, data):
    plugin_event(event, data)
    for h in HOOKS:
        if h.get("enabled") and event in h.get("events", []):
            threading.Thread(target=deliver, args=(h, event, data), daemon=True).start()


def art_url(path):
    return f"http://{LAST_HOST['host']}{path}" if path and path.startswith("/") and LAST_HOST["host"] else (path or "")


def song_watch():
    """Background: a "song" webhook when what's on air changes on a station someone's listening to."""
    seen = {}
    while True:
        time.sleep(5)
        try:
            if not HANDLERS.get("song") and not any(h.get("enabled") and "song" in h.get("events", []) for h in HOOKS):
                seen.clear()
                continue
            for s, n in list(LISTENERS.items()):
                if n <= 0 or s not in LIB.stations:
                    seen.pop(s, None)
                    continue
                now = now_playing(s)
                if not now:
                    continue
                key = (now.get("title"), now.get("start"))
                if s in seen and seen[s] != key:
                    st = LIB.stations[s]
                    notify("song", {"station": shown_name(s, st), "station_id": s, "collection": shown_game(st["game"]),
                                    "title": now.get("title"), "artist": now.get("artist"), "album": now.get("album"),
                                    "year": now.get("year"), "is_song": bool(now.get("is_song")), "length": now.get("length"),
                                    "art": art_url(now.get("art")), "listeners": n})
                seen[s] = key   # (the first look at a station only notes what's on - no webhook for it)
        except Exception as e:
            log(f"song webhooks: {type(e).__name__}: {e}")


def library_view(host):
    """The editor's view: every station and collection - hidden ones too - with what the folders say and what's
    been changed."""
    sch, now = schedules(), time.time()
    cols = {}
    stations = []
    for s, st in LIB.stations.items():
        o = ovr(s)
        stations.append({"id": s, "name": shown_name(s, st), "folder": st["name"], "collection": st["game"],
                         "kind": "loop" if st.get("loop") else st["kind"], "chosen_kind": o.get("kind") or "",
                         "auto_kind": "loop" if st.get("auto_loop") else st.get("auto_kind", st["kind"]),
                         "genre": o.get("genre") or bios().get(s, {}).get("genre") or "", "chosen_genre": o.get("genre") or "",
                         "hidden": bool(o.get("hidden")), "order": o.get("order"), "art": station_art(st),
                         "custom_art": bool(custom_art("station", s)), "songs": len(st["songs"]),
                         "ready": sch[s].ready(now) if s in sch else False})
        c = cols.setdefault(st["game"], {"key": st["game"], "folder": st["game"], "stations": 0, "folder_year": st.get("year", 0)})
        c["stations"] += 1
    for g, c in cols.items():
        o = covr(g)
        c.update(name=shown_game(g), year=o.get("year") or c["folder_year"], chosen_year=o.get("year"),
                 hidden=bool(o.get("hidden")), logo=game_logo(g), custom_art=bool(custom_art("collection", g)))
    custom = {c["id"]: c for c in LIBCFG["stations"]}
    for x in stations:
        c = custom.get(x["id"])
        if c:   # (a hand-made station: where its music comes from)
            x["custom"] = {"sources": [{"path": p, "playlist": p.lower().endswith((".m3u", ".m3u8")),
                                         "found": m3u_count(p) if p.lower().endswith((".m3u", ".m3u8")) else None} for p in c["sources"]],
                           "extras": c.get("extras") or {}, "collection": c.get("collection"), "year": c.get("year") or 0}
    pending = [c for c in LIBCFG["stations"] if c["id"] not in LIB.stations]
    return {"folders": [{"path": p, "main": i == 0, "ok": os.path.isdir(p)} for i, p in enumerate([MUSIC] + LIBCFG["folders"])],
            "roots": roots(), "extra_kinds": EXTRA_KINDS,
            "pending": [{"id": c["id"], "name": c["name"], "collection": c.get("collection")} for c in pending],
            "collections": sorted(cols.values(), key=lambda c: (-c["year"], c["name"].lower())),
            "stations": sorted(stations, key=lambda x: (x["collection"], x["order"] if x["order"] is not None else 9999, x["name"].lower())),
            "kinds": KINDS}


def current_mix():
    mix = dict(MIX_NORMAL)
    mix.update({k: v for k, v in (PREFS.get("mix") or {}).items() if k in MIX_NORMAL})
    return mix


def update_prefs(d):
    """Only known settings, checked, are kept."""
    if isinstance(d.get("favorites"), list):
        seen = []
        for x in d["favorites"]:
            if isinstance(x, str) and re.fullmatch(r"[a-z0-9-]{1,120}", x) and x not in seen:
                seen.append(x)
        PREFS["favorites"] = seen[:500]
    if isinstance(d.get("custom_themes"), list):   # (themes made in Settings: name + four colours each)
        themes = []
        for t in d["custom_themes"][:30]:
            if not isinstance(t, dict):
                continue
            cols = {k: t.get(k) for k in ("bg", "surface", "ink", "accent")}
            if not all(isinstance(v, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", v) for v in cols.values()):
                continue
            tid = str(t.get("id") or "")
            if not re.fullmatch(r"[a-z0-9]{1,24}", tid) or any(x["id"] == tid for x in themes):
                continue
            themes.append({"id": tid, "name": " ".join(str(t.get("name") or "My theme").split())[:40], **{k: v.lower() for k, v in cols.items()}})
        PREFS["custom_themes"] = themes
        if str(PREFS.get("theme", "")).startswith("custom:") and not any("custom:" + x["id"] == PREFS["theme"] for x in themes):
            PREFS["theme"] = "system"   # (the theme in use was deleted)
    if d.get("theme") in THEMES or (isinstance(d.get("theme"), str) and THEME_ID.fullmatch(d["theme"])) or (isinstance(d.get("theme"), str) and d["theme"].startswith("custom:")
                                    and any("custom:" + x["id"] == d["theme"] for x in PREFS.get("custom_themes") or [])):
        PREFS["theme"] = d["theme"]
    if isinstance(d.get("endless"), bool):
        PREFS["endless"] = d["endless"]
    if isinstance(d.get("brand_name"), str):   # (the radio's name: "" = the default for the preset)
        PREFS["brand_name"] = " ".join(d["brand_name"].split())[:40]
    if d.get("preset") == "none":   # (the "GTA mode is a plugin now" note, dismissed or done)
        PREFS["preset"] = "none"
    for k in ("shuffle", "np_next", "np_recent", "np_station", "np_artist", "np_lyrics", "nightly_scan", "side_files", "dj_over"):   # (Now Playing: shuffle stations; Up Next / Recently Played open)
        if isinstance(d.get(k), bool):
            PREFS[k] = d[k]
    if "dj_over_max" in d and (d["dj_over_max"] in OVL_CAPS or d["dj_over_max"] is None):
        PREFS["dj_over_max"] = d["dj_over_max"]
        ovl_soon()
    if isinstance(d.get("dj_over"), bool):
        ovl_soon()   # (the DJ over the music on / off: new timetables for the stations that change)
    if isinstance(d.get("mix"), dict):   # (each number checked; 0 = never)
        mix = dict(MIX_NORMAL)
        mix.update({k: v for k, v in PREFS.get("mix", {}).items() if k in MIX_NORMAL})
        before = {k: mix[k] for k in DAY_PARTS}
        for k, (lo, hi) in MIX_LIMITS.items():
            v = d["mix"].get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                v = int(v)
                mix[k] = 0 if v <= 0 and not k.endswith("_pct") else max(lo, min(hi, v))
        if not mix["morning"] < mix["afternoon"] < mix["evening"] < mix["night"]:
            mix.update(before)   # (the parts of the day must come in order - else they stay as they were)
        PREFS["mix"] = mix
    os.makedirs(CACHE, exist_ok=True)
    with open(tmp_for(PREFS_PATH), "w") as f:
        json.dump(PREFS, f)
    replace_file(tmp_for(PREFS_PATH), PREFS_PATH)
    return PREFS


# ---- plugins (Settings -> Plugins), like Stash's and Jellyfin's: each a folder in CACHE/plugins/<id> with a
# plugin.json; installed from plugin sources - index.json files listing plugins and where their zips are.
# A plugin has a page part (JavaScript / CSS added to the page, in the listener's browser), a server part (a Python
# file the radio loads at start, with full access - only from authors you trust), or both.
PLUGINS_DIR = os.path.join(CACHE, "plugins")
PLUGIN_DATA = os.path.join(CACHE, "plugin-data")
PLUGINS_PATH = os.path.join(CACHE, "plugins.json")
DEFAULT_SOURCE = "https://raw.githubusercontent.com/OpenSourceLuffy/Wavelength-plugins/main/index.json"
PLUGIN_EVENTS = ("song", "listener", "report")
SETTING_TYPES = ("text", "number", "bool", "select", "secret")


def load_plugin_state():
    try:
        with open(PLUGINS_PATH) as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    srcs = d.get("sources")
    return {"sources": [x for x in srcs if isinstance(x, str)] if isinstance(srcs, list) else [DEFAULT_SOURCE],
            "enabled": {k: bool(v) for k, v in (d.get("enabled") or {}).items()},
            "settings": {k: v for k, v in (d.get("settings") or {}).items() if isinstance(v, dict)}}


PLUGSTATE = load_plugin_state()
LOADED = {}     # (server parts loaded at start: id -> {"version", "error"})
HANDLERS = {}   # (event -> [(id, function)])
ROUTES = {}     # ((id, method, "/sub/path") -> function)


def save_plugin_state():
    os.makedirs(CACHE, exist_ok=True)
    with open(tmp_for(PLUGINS_PATH), "w") as f:
        json.dump(PLUGSTATE, f, indent=1)
    replace_file(tmp_for(PLUGINS_PATH), PLUGINS_PATH)


def plugin_file_ok(base, name):
    """A file a manifest names: inside the plugin's folder, and there."""
    if not isinstance(name, str) or not name or name.startswith(("/", "\\")) or ".." in name.replace("\\", "/").split("/"):
        return False
    f = os.path.realpath(os.path.join(base, name))
    return f.startswith(os.path.realpath(base) + os.sep) and os.path.isfile(f)


def check_manifest(m, base, pid=None):
    """plugin.json, checked and tidied - raises ValueError saying what's wrong."""
    if not isinstance(m, dict):
        raise ValueError("plugin.json isn't an object")
    mid = str(m.get("id") or "")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", mid):
        raise ValueError("plugin.json needs an \"id\": lowercase letters, numbers and dashes")
    if pid and mid != pid:
        raise ValueError(f"plugin.json says it's \"{mid}\", not \"{pid}\"")
    page = m.get("page") or {}
    js = [x for x in (page.get("js") or []) if plugin_file_ok(base, x)]
    css = [x for x in (page.get("css") or []) if plugin_file_ok(base, x)]
    server = m.get("server") if plugin_file_ok(base, m.get("server")) and str(m.get("server")).endswith(".py") else None
    if not (js or css or server or m.get("defaults")):
        raise ValueError("it has nothing to run: no page files, no server file and no defaults")
    settings = []
    for x in m.get("settings") or []:
        if isinstance(x, dict) and re.fullmatch(r"[A-Za-z0-9_]{1,40}", str(x.get("key") or "")) and x.get("type", "text") in SETTING_TYPES:
            settings.append({"key": x["key"], "label": str(x.get("label") or x["key"])[:80], "type": x.get("type", "text"),
                             "help": str(x.get("help") or "")[:300], "default": x.get("default"),
                             "options": [str(o) for o in x.get("options") or []][:50]})
    dflt = m.get("defaults") if isinstance(m.get("defaults"), dict) else {}
    defaults = {}
    if isinstance(dflt.get("brand_name"), str) and dflt["brand_name"].strip():
        defaults["brand_name"] = " ".join(dflt["brand_name"].split())[:40]
    if dflt.get("dj_over_max") in (4, 6, 8, 10, 12):
        defaults["dj_over_max"] = dflt["dj_over_max"]
    if isinstance(dflt.get("words"), dict):
        defaults["words"] = {k: str(v)[:80] for k, v in dflt["words"].items() if k in ("like-one", "like-all") and isinstance(v, str)}
    return {"id": mid, "name": str(m.get("name") or mid)[:60], "version": str(m.get("version") or "0")[:20], "defaults": defaults,
            "description": str(m.get("description") or "")[:500], "author": str(m.get("author") or "")[:80],
            "url": str(m.get("url") or "")[:300] if str(m.get("url") or "").startswith(("http://", "https://")) else "",
            "min_wavelength": str(m.get("min_wavelength") or ""), "page": {"js": js, "css": css}, "server": server,
            "settings": settings}


def installed_plugins():
    out = {}
    try:
        names = sorted(os.listdir(PLUGINS_DIR))
    except OSError:
        return out
    for pid in names:
        base = os.path.join(PLUGINS_DIR, pid)
        if pid.startswith(".") or not os.path.isdir(base):
            continue
        try:
            with open(os.path.join(base, "plugin.json"), encoding="utf-8") as f:
                out[pid] = check_manifest(json.load(f), base, pid)
        except (OSError, ValueError) as e:
            out[pid] = {"id": pid, "name": pid, "version": "?", "broken": str(e), "page": {"js": [], "css": []}, "server": None, "settings": []}
    return out


def plugin_defaults():
    """What enabled plugins set by default (plugin.json "defaults"): {"brand_name", "dj_over_max", "words"} - the
    first plugin (by id) to set one wins. Your own settings always come first."""
    out = {}
    for pid, m in installed_plugins().items():
        if m.get("broken") or not PLUGSTATE["enabled"].get(pid):
            continue
        for k, v in (m.get("defaults") or {}).items():
            out.setdefault(k, v)
    return out


def vtuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v))[:4]) or (0,)


def plugin_settings(pid, man=None, secrets=True):
    """A plugin's settings: what was saved, else the defaults (secret ones left out for the page)."""
    man = man or installed_plugins().get(pid) or {}
    saved = PLUGSTATE["settings"].get(pid, {})
    return {x["key"]: saved.get(x["key"], x["default"]) for x in man.get("settings", []) if secrets or x["type"] != "secret"}


def save_plugin_settings(pid, values):
    man = installed_plugins().get(pid)
    if not man or man.get("broken"):
        raise ValueError("no such plugin")
    cur = dict(PLUGSTATE["settings"].get(pid, {}))
    for x in man["settings"]:
        if x["key"] not in (values or {}):
            continue
        v = values[x["key"]]
        if x["type"] == "bool":
            v = bool(v)
        elif x["type"] == "number":
            try:
                v = float(v) if "." in str(v) else int(v)
            except (TypeError, ValueError):
                raise ValueError(f"{x['label']}: a number")
        elif x["type"] == "select":
            if str(v) not in x["options"]:
                raise ValueError(f"{x['label']}: one of {', '.join(x['options'])}")
            v = str(v)
        else:
            v = str(v)[:2000]
            if x["type"] == "secret" and not v:
                continue   # (left blank: kept)
        cur[x["key"]] = v
    PLUGSTATE["settings"][pid] = cur
    save_plugin_state()


def needs_restart(pid, man):
    """Whether this plugin's server part only changes after a restart."""
    run = LOADED.get(pid)
    want = bool(man and man.get("server") and not man.get("broken") and PLUGSTATE["enabled"].get(pid))
    if want:
        return not run or run["version"] != man["version"]
    return bool(run and not run.get("error"))


def plugins_view():
    inst = installed_plugins()
    out = []
    for pid, m in inst.items():
        sv = plugin_settings(pid, m)
        out.append({**m, "enabled": bool(PLUGSTATE["enabled"].get(pid)), "restart": needs_restart(pid, m),
                    "error": (LOADED.get(pid) or {}).get("error"),
                    "values": {k: ("" if any(x["key"] == k and x["type"] == "secret" for x in m["settings"]) else v) for k, v in sv.items()},
                    "secrets_set": [x["key"] for x in m.get("settings", []) if x["type"] == "secret" and sv.get(x["key"])]})
    gone = [pid for pid in LOADED if pid not in inst and not LOADED[pid].get("error")]
    return {"plugins": out, "sources": PLUGSTATE["sources"], "restart": any(p["restart"] for p in out) or bool(gone),
            "default_source": DEFAULT_SOURCE, "version": VERSION}


_SOURCES = {"at": 0, "data": None}


def http_get(url, limit, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"too big (over {limit // 1048576 or 1} MB)")
    return data


def fetch_sources(force=False):
    """Every source's plugins (asked again after 5 minutes, or when forced)."""
    if not force and _SOURCES["data"] is not None and time.time() - _SOURCES["at"] < 300:
        return _SOURCES["data"]
    inst = installed_plugins()
    out = []
    for url in PLUGSTATE["sources"]:
        src = {"url": url, "name": url, "plugins": []}
        try:
            d = json.loads(http_get(url, 2 * 1048576))
            src["name"] = str(d.get("name") or url)[:80]
            for x in d.get("plugins") or []:
                if not isinstance(x, dict) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", str(x.get("id") or "")) or not x.get("download"):
                    continue
                have = inst.get(x["id"])
                src["plugins"].append({
                    "id": x["id"], "name": str(x.get("name") or x["id"])[:60], "version": str(x.get("version") or "0")[:20],
                    "description": str(x.get("description") or "")[:500], "author": str(x.get("author") or "")[:80],
                    "url": str(x.get("url") or "")[:300] if str(x.get("url") or "").startswith(("http://", "https://")) else "",
                    "page": bool(x.get("page")), "server": bool(x.get("server")),
                    "min_wavelength": str(x.get("min_wavelength") or ""),
                    "too_new": bool(x.get("min_wavelength")) and vtuple(x["min_wavelength"]) > vtuple(VERSION),
                    "installed": have["version"] if have else None,
                    "update": bool(have) and vtuple(x.get("version")) > vtuple(have["version"])})
        except Exception as e:
            src["error"] = f"{type(e).__name__}: {e}"[:200]
        out.append(src)
    _SOURCES.update(at=time.time(), data=out)
    return out


def source_entry(source, pid):
    d = json.loads(http_get(source, 2 * 1048576))
    for x in d.get("plugins") or []:
        if isinstance(x, dict) and x.get("id") == pid:
            return x, urllib.parse.urljoin(source, str(x.get("download")))
    raise ValueError(f"{source} doesn't list \"{pid}\"")


def install_plugin(source, pid):
    """Download a plugin's zip from a source and put it in place (an update keeps its settings and data)."""
    if source not in PLUGSTATE["sources"]:
        raise ValueError("that source isn't in the list")
    entry, url = source_entry(source, pid)
    if not url.startswith(("https://", "http://")):
        raise ValueError("its download isn't a web address")
    if entry.get("min_wavelength") and vtuple(entry["min_wavelength"]) > vtuple(VERSION):
        raise ValueError(f"it needs Wavelength {entry['min_wavelength']} or newer")
    data = http_get(url, 20 * 1048576, timeout=60)
    want = str(entry.get("sha256") or "").lower()
    if want and hashlib.sha256(data).hexdigest() != want:
        raise ValueError("the download doesn't match the source's checksum")
    return install_zip(data, pid)


def install_zip(data, pid=None):
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ValueError("the download isn't a zip")
    names = [n for n in z.namelist() if not n.endswith("/")]
    tops = {n.split("/")[0] for n in names}
    prefix = next(iter(tops)) + "/" if len(tops) == 1 and "plugin.json" not in names else ""   # (zipped with or without its folder)
    if prefix + "plugin.json" not in names:
        raise ValueError("no plugin.json in it")
    if sum(i.file_size for i in z.infolist()) > 100 * 1048576:
        raise ValueError("it unpacks to over 100 MB")
    os.makedirs(PLUGINS_DIR, exist_ok=True)
    tmp = os.path.join(PLUGINS_DIR, f".new-{os.getpid()}-{threading.get_ident()}")
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        for n in names:
            if not n.startswith(prefix):
                continue
            rel = n[len(prefix):]
            parts = rel.replace("\\", "/").split("/")
            if not rel or rel.startswith("/") or ".." in parts or ":" in parts[0]:
                raise ValueError(f"unsafe file name in the zip: {n}")
            dest = os.path.join(tmp, *parts)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with z.open(n) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
        with open(os.path.join(tmp, "plugin.json"), encoding="utf-8") as f:
            man = check_manifest(json.load(f), tmp, pid)
        final = os.path.join(PLUGINS_DIR, man["id"])
        old = final + f".old-{os.getpid()}"
        if os.path.exists(final):
            os.rename(final, old)
        os.rename(tmp, final)
        shutil.rmtree(old, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    PLUGSTATE["enabled"].setdefault(man["id"], True)
    save_plugin_state()
    _SOURCES["data"] = None
    log(f"plugin {man['id']} {man['version']} installed" + (" - its server part starts after a restart" if man["server"] else ""))
    return man


def uninstall_plugin(pid):
    base = os.path.join(PLUGINS_DIR, pid)
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", pid) or not os.path.isdir(base):
        raise ValueError("no such plugin")
    shutil.rmtree(base)
    PLUGSTATE["enabled"].pop(pid, None)
    PLUGSTATE["settings"].pop(pid, None)
    save_plugin_state()
    _SOURCES["data"] = None
    log(f"plugin {pid} removed (its data, if any, stays in plugin-data/{pid})")


class PluginAPI:
    """What a server plugin's setup(radio) gets."""

    def __init__(self, pid, man):
        self.id, self.version, self.plugin_version = pid, VERSION, man["version"]
        self.data_dir = os.path.join(PLUGIN_DATA, pid)
        self.folder = os.path.join(PLUGINS_DIR, pid)

    def on(self, event, fn=None):
        """radio.on("song", fn) - or @radio.on("song"). Events: song, listener, report (each gets a dict)."""
        if event not in PLUGIN_EVENTS:
            raise ValueError(f"no event \"{event}\" - there's {', '.join(PLUGIN_EVENTS)}")

        def add(f):
            HANDLERS.setdefault(event, []).append((self.id, f))
            return f
        return add(fn) if fn else add

    def route(self, path, methods=("GET",)):
        """@radio.route("/recent") - answered at /api/plugin/<id>/recent. The function gets a request dict and
        returns a dict / list (sent as JSON), a str, bytes, or (status number, content type, body)."""
        def add(f):
            for meth in methods:
                ROUTES[(self.id, meth.upper(), "/" + path.strip("/"))] = f
            return f
        return add

    def every(self, seconds, fn):
        """Runs fn every so many seconds (at least 5), in its own thread."""
        def loop():
            while True:
                time.sleep(max(5, seconds))
                try:
                    fn()
                except Exception as e:
                    self.log(f"every {seconds} s: {type(e).__name__}: {e}")
        threading.Thread(target=loop, daemon=True, name=f"plugin-{self.id}").start()

    def settings(self):
        return plugin_settings(self.id)

    def log(self, *a):
        log(f"plugin {self.id}:", *a)

    def stations(self):
        return [{"id": s, "name": shown_name(s, st), "collection": shown_game(st["game"]), "kind": st["kind"],
                 "genre": st.get("genre"), "listeners": LISTENERS.get(s, 0)}
                for s, st in LIB.stations.items() if not is_hidden(s, st)]

    def now_playing(self, station_id):
        return now_playing(station_id) if station_id in LIB.stations else None

    def listeners(self):
        return {s: n for s, n in LISTENERS.items() if n > 0}


def load_server_plugins():
    for pid, man in installed_plugins().items():
        if man.get("broken") or not man.get("server") or not PLUGSTATE["enabled"].get(pid):
            continue
        LOADED[pid] = {"version": man["version"], "error": None}
        try:
            base = os.path.join(PLUGINS_DIR, pid)
            if os.path.isdir(os.path.join(base, "lib")):
                sys.path.append(os.path.join(base, "lib"))   # (pure-Python packages a plugin brings with it)
            spec = importlib.util.spec_from_file_location(f"wavelength_plugin_{pid.replace('-', '_')}", os.path.join(base, man["server"]))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            if hasattr(mod, "setup"):
                api = PluginAPI(pid, man)
                os.makedirs(api.data_dir, exist_ok=True)
                mod.setup(api)
            log(f"plugin {pid} {man['version']}: server part running")
        except Exception as e:
            LOADED[pid]["error"] = f"{type(e).__name__}: {e}"[:300]
            for ev in HANDLERS:
                HANDLERS[ev] = [h for h in HANDLERS[ev] if h[0] != pid]
            for k in [k for k in ROUTES if k[0] == pid]:
                del ROUTES[k]
            log(f"plugin {pid}: its server part didn't start - {LOADED[pid]['error']}")


def plugin_event(event, data):
    for pid, fn in HANDLERS.get(event, []):
        def run(pid=pid, fn=fn):
            try:
                fn(dict(data))
            except Exception as e:
                log(f"plugin {pid}: \"{event}\" - {type(e).__name__}: {e}")
        threading.Thread(target=run, daemon=True).start()


def page_plugins():
    """The enabled plugins' page parts: tags for the page, and what the page's plugin API is told."""
    head, tail, info = [], [], []
    for pid, m in installed_plugins().items():
        if m.get("broken") or not PLUGSTATE["enabled"].get(pid) or not (m["page"]["js"] or m["page"]["css"]):
            continue
        v = urllib.parse.quote(m["version"])
        head += [f'<link rel="stylesheet" href="/plugins/{pid}/{urllib.parse.quote(c)}?v={v}" data-plugin="{pid}">' for c in m["page"]["css"]]
        tail += [f'<script src="/plugins/{pid}/{urllib.parse.quote(j)}?v={v}" data-plugin="{pid}"></script>' for j in m["page"]["js"]]
        info.append({"id": pid, "name": m["name"], "version": m["version"], "settings": plugin_settings(pid, m, secrets=False)})
    return head, tail, info


def restart_radio():
    log("restarting (for plugins)")
    os.execv(sys.executable, [sys.executable] + sys.argv)


# ---- what the page watches: BOOT changes when the radio restarts, GEN when new schedules are put in use, PAGE
# when the page itself is updated - a page that's playing reconnects its station; one that isn't reloads
BOOT = f"{time.time():.0f}"
GEN = {"n": 0}


def page_version():
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "index.html"), "rb") as f:
            return hashlib.sha1(f.read()).hexdigest()[:12]
    except OSError:
        return ""


PAGE = page_version()

# ---- "Rebuild schedules" (Settings): what it's doing, for the page

SCHED = {}
LISTENERS = {}


def schedules():
    for s, st in LIB.stations.items():
        if s not in SCHED or SCHED[s].st is not st:
            SCHED[s] = Schedule(st)
    return SCHED


def display(st, x):
    return x["title"] if x["kind"] in ("song", "Event") else f"{st['name']}"


LABELS = {"Event": "Set time", "Idents": "Station ident", "DJ Talk": "DJ", "Song Intros & Outros": "DJ", "Ads": "Advert", "News": "News", "Time of Day": "DJ",
          "Ads & News Intros": "DJ", "Talk & Segments": "Talk"}


def now_playing(s, t=None):
    """What's on air: the song (with Apple's info and artwork), or the station's own audio between songs."""
    t = t or time.time()
    found = on_air(s, t)
    if not found:
        return None
    start, x = found
    st = LIB.stations[s]
    plan = _PLANS.get((s, round(start, 3), round(x["dur"], 3)))   # (its file failed: what's really playing is a stand-in)
    if plan and plan[0][0] is not x and not (x.get("pi") or x.get("po") or x.get("cut")):   # (the DJ-over parts aren't stand-ins)
        for y, _, seg_from, seg_len in plan:
            if seg_from <= t < seg_from + seg_len:
                start, x = seg_from, dict(y, dur=seg_len)
                break
    if x["kind"] == "song" and not st.get("loop"):
        card = song_card(st, x, start)
        # (lead: the silence skipped at the song's start - lyrics are timed from the track's very beginning)
        card.update(is_song=st["kind"] in ("gta", "shuffle"), elapsed=max(0, round(t - card["start"])), lead=round(x.get("lead", 0.0), 2))
        return card
    # (an advert shows its own name - "Pisswasser", "Up 'n' Atom" - with "Advert" under it)
    return {"is_song": False, "title": x["title"] if x["kind"] in ("Ads", "Event") else st["name"],
            "artist": "Full broadcast" if st.get("loop") else LABELS.get(x["kind"], "On air"), "album": None, "year": None,
            "genre": None, "art": station_art(st), "start": start, "length": round(x["dur"]), "elapsed": round(t - start)}


def station_summary(s, host):
    st = LIB.stations[s]
    if st["kind"] == "podcast":
        return {"slug": s, "name": shown_name(s, st), "game": shown_game(st["game"]), "kind": "podcast", "art": station_art(st),
                "game_logo": game_logo(st["game"]), "colors": PAL_BY_SLUG.get(s), "genre": ovr(s).get("genre") or bios().get(s, {}).get("genre") or "",
                "order": ovr(s).get("order"), "year": covr(st["game"]).get("year") or st.get("year", 0),
                "episodes": len(st["songs"]), "now": None}
    return {"slug": s, "name": shown_name(s, st), "game": shown_game(st["game"]), "kind": st["kind"], "loop": bool(st.get("loop")),
            "year": covr(st["game"]).get("year") or st.get("year", 0), "game_logo": game_logo(st["game"]), "order": ovr(s).get("order"),
            "colors": PAL_BY_SLUG.get(s), "genre": ovr(s).get("genre") or bios().get(s, {}).get("genre") or "",
            "art": station_art(st), "listeners": LISTENERS.get(s, 0), "now": now_playing(s), "stream": f"http://{host}/listen/{s}.mp3"}


def episodes(s):
    """A podcast's episodes, in order: "Drunk Kings - Episode #402 - Family" -> number 402, title "Family"."""
    st = LIB.stations[s]
    out = []
    for i, x in enumerate(st["songs"]):
        rest = x["title"][len(st["name"]) + 3:]
        m = re.match(r"Episode\s*#?(\d+)\s*-\s*(.+)$", rest, re.I)
        out.append({"i": i, "number": int(m.group(1)) if m else None, "title": (m.group(2) if m else rest).strip(),
                    "length": round(x["dur"]), "url": f"/episode/{s}/{i}.mp3"})
    return out


def station_detail(s, host, delay=0.0):
    """A station's Now Playing, Up Next and Recently Played - at the live moment, or `delay` seconds ago for a
    listener who paused and played on from there."""
    st = LIB.stations[s]
    now = time.time()
    t = now - delay
    past, future = schedules()[s].songs_around(t) if st["kind"] in ("gta", "shuffle") else ([], [])
    d = dict(station_summary(s, host), server_time=now, delay=round(delay, 1),
             recent=[song_card(st, x, s0) for s0, x in past], next=[song_card(st, x, s0) for s0, x in future])
    if delay:
        d["now"] = now_playing(s, t)
    return d


# A file that can't be read when its turn comes (deleted, renamed, the NAS out): the slot it had is filled from the
# same station - another song cut where it would have ended, or other idents / ads / DJ lines of the same kind -
# chosen the same way for every listener; the file is marked bad until the next read of the library.
BAD = {}          # path -> when it failed
BAD_SCAN = {"at": 0.0}
BAD_MANY, BAD_WINDOW, BAD_SCAN_GAP = 5, 15 * 60, 6 * 3600


def mark_bad(path):
    """A file that couldn't be read (a stand-in plays instead). Several different ones failing within a short
    while usually means files were moved, renamed or removed on the NAS: a Scan is queued by itself - at most
    once every 6 hours, so a NAS that's down doesn't set off scan after scan. (There's no scan at start-up any
    more; this and the nightly one keep the station list up to date.)"""
    t = time.time()
    BAD[path] = t
    recent = sum(1 for v in BAD.values() if t - v < BAD_WINDOW)
    if recent >= BAD_MANY and t - BAD_SCAN["at"] > BAD_SCAN_GAP:
        BAD_SCAN["at"] = t
        log(f"{recent} files couldn't be read in the last {BAD_WINDOW // 60} minutes - scanning the NAS for changes")
        enqueue("scan")
_PLANS = {}       # (slug, start) -> plan, for the listeners who come along in the same slot


def usable(st, item):
    p = playable_path(st, item)
    if not p:
        return None   # (not converted yet - not bad)
    if p in BAD:
        return None
    try:
        frame_index(p)
        return p
    except (OSError, ValueError) as e:
        mark_bad(p)
        log(f"{st['name']}: can't read {os.path.relpath(p, MUSIC) if p.startswith(MUSIC) else p} ({getattr(e, 'strerror', None) or e}) - a stand-in plays")
        return None


def plan_slot(st, x, start):
    """[(item, path, from, seconds)] that fill the slot [start, start + dur): x itself, or stand-ins."""
    key = (st["slug"], round(start, 3), round(x["dur"], 3))   # (the length too: an item cut short by a set time)
    if key in _PLANS:
        return _PLANS[key]
    if x["kind"] == "Event":   # (a set time: its clip, converted to the station's format if it isn't yet)
        ev = next((e for e in EVENTS["list"] if e["id"] == x.get("event")), None)
        if ev:
            x = event_item(ev, st, make=True)
    if x.get("cut"):   # (cut short by a set time: its plan, stopping when the set time starts)
        full = plan_slot(st, x["cut"], start)
        end = start + x["dur"]
        plan = [(y, py, f, min(n, end - f)) for y, py, f, n in full if f < end - 0.05]
        _PLANS[key] = plan
        return plan
    p = usable(st, x)
    if p and (x.get("pi") or x.get("po")):
        plan = ovl_slot(st, x, start, p)
    elif p:
        plan = [(x, p, start, x["dur"])]
    else:
        pool = (st["songs"] if x["kind"] == "song" else st["extras"].get(x["kind"], [])) or st["songs"]
        cands = [y for y in pool if y["path"] != x["path"]]
        random.Random(f"{st['slug']}:{start:.3f}:stand-in").shuffle(cands)
        cands.sort(key=lambda y: y["dur"] < x["dur"])   # (one long enough first, if there is one)
        plan, t, need = [], start, x["dur"]
        for y in cands:
            if need <= 0.5 or len(plan) >= 6:
                break
            py = usable(st, y)
            if py:
                seg = min(y["dur"], need)
                plan.append((y, py, t, seg))
                t, need = t + seg, need - seg
    if len(_PLANS) > 500:
        _PLANS.clear()
    _PLANS[key] = plan
    return plan


# ---- set times (the library editor's Set times): a clip played at a set time - every day, on chosen days, or on
# one date - on chosen stations. It cuts in at that moment, like the news on the hour; afterwards the station is
# where its timetable is then. Kept in CACHE/events.json; each clip converted once to each station format it plays
# in (CACHE/events/). The timetables themselves don't change: on_air() lays the set times over them.
EVENTS_PATH = os.path.join(CACHE, "events.json")
EVENT_DIR = os.path.join(CACHE, "events")
def _read_events():
    try:
        with open(EVENTS_PATH) as f:
            return json.load(f).get("events", [])
    except (OSError, ValueError, AttributeError):
        return []


EVENTS = {"list": _read_events()}


def save_events(items):
    out = []
    for e in (items or [])[:200]:
        if not isinstance(e, dict):
            continue
        path = str(e.get("path") or "")
        if not (path.lower().endswith(".mp3") and os.path.isfile(path) and inside_roots(path)):
            raise ValueError(f"{os.path.basename(path) or 'a set time'}: choose an MP3 inside the music folders")
        m = re.fullmatch(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", str(e.get("time") or ""))
        if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59 or int(m.group(3) or 0) > 59:
            raise ValueError(f"{e.get('name') or 'a set time'}: give it a time, like 15:00")
        date = str(e.get("date") or "")
        if date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            raise ValueError(f"{e.get('name') or 'a set time'}: the date should look like 2026-12-31")
        days = sorted({int(d) for d in e.get("days") or [] if str(d).isdigit() and 0 <= int(d) <= 6}) or list(range(7))
        stations = "all" if e.get("stations") == "all" else [x for x in e.get("stations") or [] if x in LIB.stations]
        if stations != "all" and not stations:
            raise ValueError(f"{e.get('name') or 'a set time'}: choose at least one station")
        info = probe(path) or {}
        if not info.get("dur"):
            raise ValueError(f"{os.path.basename(path)} can't be read")
        out.append({"id": re.sub(r"[^a-z0-9]", "", str(e.get("id") or ""))[:16] or hashlib.sha1(f"{path}{time.time()}".encode()).hexdigest()[:10],
                    "name": " ".join(str(e.get("name") or os.path.splitext(os.path.basename(path))[0]).split())[:80],
                    "path": path, "time": f"{int(m.group(1)):02d}:{m.group(2)}" + (f":{m.group(3)}" if m.group(3) and m.group(3) != "00" else ""),
                    "days": days, "date": date, "stations": stations, "enabled": e.get("enabled") is not False,
                    "dur": round(info["dur"], 3), "mtime": int(os.path.getmtime(path))})
    EVENTS["list"] = out
    _OCC.clear()
    os.makedirs(CACHE, exist_ok=True)
    with open(tmp_for(EVENTS_PATH), "w") as f:
        json.dump({"events": out}, f, indent=1)
    replace_file(tmp_for(EVENTS_PATH), EVENTS_PATH)
    threading.Thread(target=prepare_events, daemon=True).start()
    return out


def event_audio(ev, fmt):
    """The set time's clip in a station's format (sample rate, channels) - converted once, kept in CACHE/events."""
    sr, ch = fmt
    out = os.path.join(EVENT_DIR, f"{ev['id']}-{ev['mtime']}-{sr}-{ch}.mp3")
    if not os.path.exists(out):
        os.makedirs(EVENT_DIR, exist_ok=True)
        r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", ev["path"], "-map", "0:a:0", "-map_metadata", "-1", "-ar", str(sr), "-ac", str(ch),
                            "-c:a", "libmp3lame", "-b:a", "256k", "-write_xing", "0", "-f", "mp3", out + ".part"], capture_output=True, timeout=600)
        if r.returncode:
            raise ValueError(r.stderr.decode(errors="replace")[-200:])
        replace_file(out + ".part", out)
    return out


def prepare_events():
    """Each set time's clip in every format its stations play in, made ahead (and old copies removed)."""
    keep = set()
    for ev in list(EVENTS["list"]):
        for s in (LIB.stations if ev["stations"] == "all" else ev["stations"]):
            st = LIB.stations.get(s)
            if st and st["kind"] != "podcast":
                try:
                    keep.add(os.path.basename(event_audio(ev, st["format"])))
                except (OSError, ValueError, subprocess.SubprocessError) as e:
                    log(f"set time {ev['name']}: couldn't convert it ({str(e)[:100]})")
    if os.path.isdir(EVENT_DIR):
        for f in os.listdir(EVENT_DIR):
            if f.endswith(".mp3") and f not in keep:
                with contextlib.suppress(OSError):
                    os.remove(os.path.join(EVENT_DIR, f))


def events_for(s):
    st = LIB.stations.get(s)
    if not st or st["kind"] == "podcast":
        return []
    return [e for e in EVENTS["list"] if e["enabled"] and (e["stations"] == "all" or s in e["stations"])]


_OCC = {}


def occurrences(ev, t0, t1):
    """The start times (epoch) of a set time between t0 and t1, in the radio's time zone."""
    out = []
    d = datetime.datetime.fromtimestamp(t0 - ev["dur"] - 86400, TZ).date()
    last = datetime.datetime.fromtimestamp(t1, TZ).date()
    hh, mm, ss = (int(x) for x in (ev["time"] + ":00").split(":")[:3])
    while d <= last:
        key = (ev["id"], ev["time"], d)
        if key not in _OCC:
            ok = d.isoformat() == ev["date"] if ev["date"] else d.weekday() in ev["days"]
            _OCC[key] = datetime.datetime(d.year, d.month, d.day, hh, mm, ss, tzinfo=TZ).timestamp() if ok else None
            if len(_OCC) > 20000:
                _OCC.clear()
        start = _OCC.get(key)
        if start is not None and start + ev["dur"] > t0 and start < t1:
            out.append(start)
        d += datetime.timedelta(days=1)
    return out


def event_item(ev, st, make=False):
    """A set time as a timetable item - its clip in the station's format (made now with make; plan_slot does, aside)."""
    sr, ch = st["format"]
    path = os.path.join(EVENT_DIR, f"{ev['id']}-{ev['mtime']}-{sr}-{ch}.mp3")
    if make:
        try:
            path = event_audio(ev, st["format"])
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            log(f"set time {ev['name']}: couldn't convert it ({str(e)[:100]})")
    return {"kind": "Event", "path": path, "sr": st["format"][0], "ch": st["format"][1], "dur": ev["dur"], "lead": 0.0,
            "title": ev["name"], "pod": None, "event": ev["id"]}


def on_air(s, t, sch=None):
    """(start, item) on station s at time t: a set time if one is on, else the timetable's item - cut short where a
    set time starts during it."""
    sch = sch or schedules()[s]
    evs = events_for(s)
    if evs:
        for ev in evs:
            for st0 in occurrences(ev, t, t + 0.001):
                if st0 <= t < st0 + ev["dur"]:
                    return st0, event_item(ev, LIB.stations[s])
    found = sch.at(t)
    if not found or not evs:
        return found
    start, x = found
    nxt = min((o for ev in evs for o in occurrences(ev, t, start + x["dur"]) if t < o < start + x["dur"]), default=None)
    if nxt is not None:
        x = dict(x, dur=round(nxt - start, 6), cut=x)
    return start, x


def items_with_events(s, sch, t0, t1):
    """items_between with the set times laid over: the parts of items around them, and the set times themselves."""
    evs = events_for(s)
    occ = sorted((o, o + ev["dur"], ev) for ev in evs for o in occurrences(ev, t0, t1))
    if not occ:
        yield from items_between(sch, t0, t1)
        return
    st = LIB.stations[s]
    done = set()
    for start, x in items_between(sch, t0, t1):
        end, a = start + x["dur"], start
        for o0, o1, ev in occ:
            if o1 <= a or o0 >= end:
                continue
            if o0 > a:
                yield a, dict(x, dur=o0 - a)
            if (o0, ev["id"]) not in done:
                done.add((o0, ev["id"]))
                yield o0, event_item(ev, st)
            a = max(a, o1)
        if a < end:
            yield a, dict(x, dur=end - a)


# ---- the DJ over the music: a song's DJ intro over its opening (before the singing), its outro over the ending,
# like the games - instead of before / after it. Where the singing starts and ends comes from the song's timed
# lyrics (LRCLIB, when they're for this version of the song); without them the DJ talks over at most ovl_cap()
# seconds. Clips with music in them (GTA V's, cut from the game's broadcasts) still play before / after.
# Every pairing can be heard and vetoed at /review/overlaps; Settings -> Station mix switches it all off.
#
# Only the overlap is mixed (ffmpeg) - a "head" file (the DJ's lead-in and the song up to just after the DJ) and a
# "tail" (the ending with the outro) - kept in CACHE/overlap; the rest of the song streams from its own file as
# always. The join back into the song is seamless: the head is encoded without LAME's bit reservoir, timed to the
# sample with the song's own frames, and its last frame repacked one bitrate step up to carry the bytes the song's
# next frame borrows from the frames before it (an MP3 frame's main_data_begin) - checked bit-exact after the
# join (2026-12-07). Only MPEG-1 stations (32 / 44.1 / 48 kHz) - all the ones with intros.
OVL_PATH = os.path.join(CACHE, "overlaps.json")           # (measurements: each clip's bass, each song's timing)
OVL_MARKS_PATH = os.path.join(CACHE, "overlap_marks.json")  # (your marks: "good" / "veto")
OVL_DIR = os.path.join(CACHE, "overlap")
OVL_RENDER = "1"          # (bump when the mixing changes: the parts are made again)
OVL_TEST = "1"            # (bump when the join test changes: it's run again)
OVL_CAPS = (4, 6, 8, 10, 12)   # (Settings: seconds the DJ talks over the music at most when the singing's timing isn't
                                #  known - 6, or a plugin's default: the GTA mode plugin's 10, the games' intros being made for it)


def ovl_cap():
    v = PREFS.get("dj_over_max")
    return float(v) if v in OVL_CAPS else float(plugin_defaults().get("dj_over_max") or 6)
OVL_MUSIC = -8.0          # (a clip's bass this close to its overall level (dB): it has music in it - GTA VI voices
                          #  measure -22 to -9, FlyLo FM's clips over music -7 and -4)
OVL_SR = (32000, 44100, 48000)
SPF, LAME_DELAY = 1152, 1105


def ovl_read(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


OVL = ovl_read(OVL_PATH, {})
OVL.setdefault("clips", {})
OVL.setdefault("songs", {})
OVL_MARKS = ovl_read(OVL_MARKS_PATH, {})
_OVL_LOCK = threading.Lock()


def save_ovl():
    with _OVL_LOCK:
        os.makedirs(CACHE, exist_ok=True)
        for path, d in ((OVL_PATH, OVL), (OVL_MARKS_PATH, OVL_MARKS)):
            with open(tmp_for(path), "w") as f:
                json.dump(d, f)
            replace_file(tmp_for(path), path)


def io_pairs(st):
    """[(clip, "i" | "o", song)]: each DJ intro / outro of a station with the song it's for."""
    by = {song_key(x["title"]): x for x in st["songs"]}
    out = []
    for x in st["extras"].get("Song Intros & Outros", []):
        m = IO_NAME.search(x["title"])
        if m and song_key(m.group(2)) in by:
            out.append((x, "i" if m.group(1) == "Intro" else "o", by[song_key(m.group(2))]))
    return out


def ovl_plan(st, clip, kind, song, marks=True):
    """How the DJ goes over the song (seconds from where the song's sound starts) - None: before / after it."""
    if PREFS.get("dj_over") is False or st["format"][0] not in OVL_SR:
        return None
    rk = rel_key(clip["path"])
    c, sm = OVL["clips"].get(rk), OVL["songs"].get(rel_key(song["path"]))
    if not (OVL.get("selftest") or {}).get("ok"):
        return None   # (this computer's ffmpeg hasn't passed the join test - see ovl_selftest)
    music = c and c.get("bass") is not None and c["bass"] > OVL_MUSIC and OVL_MARKS.get(rk) != "force"
    if not c or not sm or c.get("bass") is None or music or (marks and OVL_MARKS.get(rk) == "veto"):
        return None
    L, D, lead, sr = clip["dur"], song["dur"], song.get("lead", 0.0), st["format"][0]
    if D < 45 or L < 1:
        return None
    if kind == "i":
        known = sm.get("v") is not None
        end = sm["v"] - lead - 0.6 if known else 0.3 + ovl_cap()   # (the DJ done by here)
        if not known and sm.get("v_other") is not None:
            end = min(end, sm["v_other"] - lead - 0.6)
        if end < 1.5:
            return None
        vs = 0.3 if 0.3 + L <= end else end - L                  # (where the DJ starts; before the song if it's long)
        pre = max(0.0, -vs)
        if L - pre < 1.5:
            return None
        pre = -(-round(pre * sr) // SPF) * SPF / sr               # (whole frames)
        return {"t": "i", "vs": round(vs, 3), "pre": round(pre, 6), "L": round(L, 3),
                "basis": "lyrics" if known else "other lyrics" if sm.get("v_other") is not None else "estimate"}
    known = sm.get("last") is not None
    # (without the singing's end: over the fade, or the last 3 s - the song's ending, as a DJ would)
    room = D - (sm["last"] - lead + 4.0) if known else min(8.0, max(3.0, (sm.get("fade") or 0.0) + 1.0))
    room = min(max(ovl_cap(), 10.0), room)
    if room < 1.5:
        return None
    ov = min(L, room)
    return {"t": "o", "b": round(D - ov, 3), "post": round(L - ov, 3), "L": round(L, 3), "basis": "lyrics" if known else "estimate"}


def ovl_table(st):
    """{clip path: plan} for a station's intros / outros that go over their songs."""
    out = {}
    for clip, kind, song in io_pairs(st):
        pl = ovl_plan(st, clip, kind, song)
        if pl:
            out[clip["path"]] = pl
    return out


def clip_bass(path):
    """How much of a clip is bass (dB under its overall level): a DJ's voice alone has little; music under it, lots."""
    def mean(af):
        e = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", path, "-af", af, "-f", "null", "-"],
                           capture_output=True, text=True, timeout=120).stderr
        m = re.findall(r"mean_volume: (-?[\d.]+) dB", e)
        return float(m[-1]) if m else None
    a, b = mean("volumedetect"), mean("lowpass=f=120,lowpass=f=120,volumedetect")
    return None if a is None or b is None else round(b - a, 1)


def song_timing(st, x):
    """When the singing starts and ends in the file - from its timed lyrics, if they're for this version (LRCLIB
    gives the length it timed them to)."""
    p = playable_path(st, x)
    length = frame_index(p)[2][-1]
    card = song_card(st, x)
    hit = LYRICS.peek(card["artist"], card["title"]) or {}
    out = {"len": round(length, 2), "v": None, "last": None, "lyr": "none"}
    if hit.get("synced"):
        ts = []
        for mm, ss, text in re.findall(r"^\[(\d+):(\d+(?:\.\d+)?)\](.*)$", hit["synced"], re.M):
            if re.sub(r"\[\d+:\d+(?:\.\d+)?\]", "", text).strip():
                ts.append(int(mm) * 60 + float(ss))
        if ts and hit.get("duration") and abs(hit["duration"] - length) <= 3:
            out.update(v=round(min(ts), 2), last=round(max(ts), 2), lyr="synced")
        elif ts:
            # (timed to another version - the album's, usually, where the radio's is an edit: its opening is
            # mostly the same, so where the singing starts there only ever makes the DJ stop sooner)
            out.update(v_other=round(min(ts), 2), lyr="another version")
    return out


def song_fade(st, x):
    """How long the song's ending fades (seconds before its sound ends that are well under its level)."""
    p = playable_path(st, x)
    end = x.get("lead", 0.0) + x["dur"]
    start = max(0.0, end - 30)
    e = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-ss", f"{start:.2f}", "-t", f"{end - start:.2f}", "-i", p,
                        "-af", "ebur128", "-f", "null", "-"], capture_output=True, text=True, timeout=120).stderr
    pts = [(float(t), float(m)) for t, m in re.findall(r"t:\s*([\d.]+)\s+TARGET:\S+ LUFS\s+M:\s*(-?[\d.]+)", e)]
    vals = sorted(m for _, m in pts if m > -70)
    if not vals:
        return 0.0
    loud = [t for t, m in pts if m >= vals[len(vals) // 2] - 6]
    return round(max(0.0, min(20.0, (end - start) - max(loud))), 2) if loud else 0.0


def overlaps_job(j):
    """Measure what the DJ-over plans need (new clips and songs only; lyrics looked at again), then new timetables
    for the stations whose plans changed."""
    j.update(phase="testing")
    ovl_selftest()
    j.update(phase="measuring")
    clips, songs = [], {}
    for st in list(LIB.stations.values()):
        if st["kind"] != "gta" or st["format"][0] not in OVL_SR:
            continue
        for clip, kind, song in io_pairs(st):
            if rel_key(clip["path"]) not in OVL["clips"]:
                clips.append((st, clip))
            sm = OVL["songs"].get(rel_key(song["path"]))
            if sm is None or sm.get("lyr") != "synced" or (kind == "o" and "fade" not in sm):
                songs.setdefault(rel_key(song["path"]), [st, song, set()])[2].add(kind)
    j.update(total=len(clips) + len(songs), done=0)
    if clips or songs:
        log(f"DJ over the music: measuring {len(clips)} clips and {len(songs)} songs")
    for n, (st, clip) in enumerate(clips, 1):
        checkpoint(j)
        p = playable_path(st, clip)
        if p:
            try:
                OVL["clips"][rel_key(clip["path"])] = {"bass": clip_bass(p)}
            except (OSError, subprocess.SubprocessError) as e:
                log(f"DJ over the music: {os.path.basename(clip['path'])[:50]} - {e}")
        j["done"] += 1
        if n % 100 == 0:
            save_ovl()
    for rk, (st, song, kinds) in songs.items():
        checkpoint(j)
        try:
            if playable_path(st, song):
                sm = OVL["songs"].get(rk, {})
                sm.update(song_timing(st, song))
                if "o" in kinds and "fade" not in sm:
                    sm["fade"] = song_fade(st, song)
                OVL["songs"][rk] = sm
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            log(f"DJ over the music: {os.path.basename(song['path'])[:50]} - {e}")
        j["done"] += 1
    save_ovl()
    checkpoint(j)
    stale = {s for s, sch in list(SCHED.items()) if sch.st["kind"] == "gta" and sch.ovl != ovl_table(sch.st)}
    if stale:
        reschedule(j, lambda st: st["slug"] in stale, False, "DJ over the music updated")


_OVL_TIMER = {"t": None}


def ovl_soon():
    """New timetables a little after the last change (marks come in a few at a time)."""
    if _OVL_TIMER["t"]:
        _OVL_TIMER["t"].cancel()
    _OVL_TIMER["t"] = threading.Timer(20, lambda: enqueue("overlaps"))
    _OVL_TIMER["t"].daemon = True
    _OVL_TIMER["t"].start()


def mp3_borrow(h):
    """An MPEG-1 Layer III frame's main_data_begin: bytes of its data that are in the frames before it."""
    crc = 2 if (h[1] & 1) == 0 else 0
    return int.from_bytes(h[4 + crc:6 + crc], "big") >> 7


def mp3_data_at(h):
    """Where an MPEG-1 Layer III frame's main data starts (after its header, CRC and side info)."""
    return 4 + (2 if (h[1] & 1) == 0 else 0) + (17 if (h[3] >> 6) == 3 else 32)


def ovl_encode(song_bytes, voice, filt, sr, ch, br=256):
    """The mix as MP3 frames: br kbps, no bit reservoir (each frame's data in itself) - [(bytes)]."""
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "mp3", "-i", "pipe:0", "-i", voice, "-filter_complex", filt, "-map", "[o]",
                        "-ar", str(sr), "-ac", str(ch), "-c:a", "libmp3lame", "-b:a", f"{br}k", "-reservoir", "0", "-write_xing", "0",
                        "-id3v2_version", "0", "-write_id3v1", "0", "-f", "mp3", "pipe:1"], input=song_bytes, capture_output=True, timeout=180)
    if r.returncode or not r.stdout:
        raise ValueError(r.stderr.decode(errors="replace")[-300:])
    b = r.stdout
    out, i = [], 0
    i, h = first_frame(b, 0)
    while i is not None and i < len(b):
        h = frame_header(b, i)
        if not h:
            break
        out.append(b[i:i + h[0]])
        i += h[0]
    return out


DUCK = "sidechaincompress=threshold=0.05:ratio=4:attack=20:release=600"


def pcm_of(mp3):
    """Mono 16-bit samples of some MP3 frames (ffmpeg)."""
    r = subprocess.run(["ffmpeg", "-v", "error", "-f", "mp3", "-i", "pipe:0", "-ac", "1", "-f", "s16le", "pipe:1"],
                       input=mp3, capture_output=True, timeout=60)
    a = array.array("h")
    a.frombytes(r.stdout[:len(r.stdout) // 2 * 2])
    return a


def frame_misfit(t, o, f):
    """How far frame f of t is from the same frame of o (dB, after matching their levels): about -30 for the same
    music re-encoded, -120 for the very same frames, near 0 for music shifted in time. None for a quiet frame."""
    a, b = t[f * SPF:(f + 1) * SPF], o[f * SPF:(f + 1) * SPF]
    if len(a) < SPF or len(b) < SPF:
        return None
    oo = sum(x * x for x in b)
    if oo < SPF * 100 * 100:   # (quiet: nothing to tell by)
        return None
    g = sum(x * y for x, y in zip(a, b)) / oo
    res = sum((x - g * y) ** 2 for x, y in zip(a, b))
    return 10 * math.log10(res / oo + 1e-12)


def check_join(song_p, starts, ends, head=None, k=None, back=12, tail=None, k2=None):
    """Whether a head / tail joins its song as it should, decoded and compared with the song itself: the song's
    own frames after a head exactly as in the file (the borrowed bytes are right), and the music either side of
    the join in time (not shifted by an encoder that delays differently). Raises ValueError if not."""
    if head:
        a = k - back   # (back: song frames the head ends with - 12, fewer if the song starts later in it)
        o = pcm_of(read_range(song_p, starts[a], ends[min(len(starts) - 1, k + 9)]))
        t = pcm_of(b"".join(head[-back:]) + read_range(song_p, starts[k], ends[min(len(starts) - 1, k + 9)]))
        before = [frame_misfit(t, o, f) for f in range(max(1, back - 6), back)]
        after = [frame_misfit(t, o, f) for f in range(k - a + 1, k - a + 8)]
        if any(v is not None and v > -60 for v in after):
            raise ValueError(f"the song after the join isn't as in its file ({max(v for v in after if v is not None):.0f} dB)")
        if any(v is not None and v > -12 for v in before):
            raise ValueError(f"the music before the join is out of step ({max(v for v in before if v is not None):.0f} dB)")
    if tail:
        a = max(0, k2 - 8)
        o = pcm_of(read_range(song_p, starts[a], ends[min(len(starts) - 1, k2 + 9)]))
        t = pcm_of(read_range(song_p, starts[a], ends[k2 - 1]) + b"".join(tail[:9]))
        after = [frame_misfit(t, o, f) for f in range(k2 - a + 1, k2 - a + 7)]
        if any(v is not None and v > -12 for v in after):
            raise ValueError(f"the music after the join is out of step ({max(v for v in after if v is not None):.0f} dB)")


def ovl_selftest():
    """The joins rest on how this ffmpeg's MP3 encoder behaves (its delay, the frames it adds): tried once per ffmpeg
    version on made-up audio - an intro, one starting before the song, and an outro. If it fails, the DJ stays
    before / after songs and the log and review page say why."""
    try:
        ver = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True, timeout=30).stdout.split("\n")[0][:120]
    except (OSError, subprocess.SubprocessError) as e:
        ver = f"no ffmpeg ({e})"
    known = OVL.get("selftest") or {}
    if known.get("ffmpeg") == ver and known.get("v") == OVL_TEST and known.get("ok"):   # (a failure is tried again each time)
        return known
    d = os.path.join(OVL_DIR, "selftest")
    os.makedirs(d, exist_ok=True)
    res = {"ffmpeg": ver, "v": OVL_TEST, "ok": False, "why": ""}
    try:
        song, voice = os.path.join(d, "song.mp3"), os.path.join(d, "voice.mp3")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "anoisesrc=d=60:c=pink:a=0.25:seed=7", "-f", "lavfi", "-i",
                        "sine=f=220:d=60", "-filter_complex", "[0][1]amix=inputs=2,tremolo=f=2:d=0.6,aformat=channel_layouts=stereo",
                        "-ar", "48000", "-c:a", "libmp3lame", "-b:a", "320k", song], check=True, capture_output=True, timeout=120)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=700:d=4", "-af", "tremolo=f=5:d=0.9,aformat=channel_layouts=stereo",
                        "-ar", "48000", "-c:a", "libmp3lame", "-b:a", "192k", voice], check=True, capture_output=True, timeout=60)
        st = {"format": (48000, 2), "slug": "selftest", "name": "self-test"}
        times = frame_index(song)[2]
        base = {"path": song, "kind": "song", "sr": 48000, "ch": 2, "lead": 0.0, "dur": round(times[-1] - 0.5, 3), "title": "self-test"}
        clip = {"path": voice, "kind": "Song Intros & Outros", "sr": 48000, "ch": 2, "lead": 0.0, "dur": 4.0, "title": "self-test"}
        pre = 42 * SPF / 48000
        for pi, po in (({"t": "i", "vs": 0.3, "pre": 0.0, "L": 4.0}, None),
                       ({"t": "i", "vs": -1.0, "pre": pre, "L": 4.0}, None),
                       (None, {"t": "o", "b": base["dur"] - 3.0, "post": 1.0, "L": 4.0})):
            x = dict(base, song_dur=base["dur"], pre=pi["pre"] if pi else 0.0, pi=pi, po=po, ovl_i=clip if pi else None, ovl_o=clip if po else None)
            r = render_ovl(st, x, keep=False)   # (checks its own joins - raises if they're wrong)
            for f in (r.get("head"), r.get("tail")):
                if f:
                    with contextlib.suppress(OSError):
                        os.remove(f)
        res["ok"] = True
    except Exception as e:
        res["why"] = f"{type(e).__name__}: {str(e)[:200]}"
    finally:
        shutil.rmtree(d, ignore_errors=True)
    log(f"DJ over the music: join test with {ver} " + ("passed" if res["ok"] else f"FAILED - the DJ stays before / after songs ({res['why']})"))
    OVL["selftest"] = res
    save_ovl()
    return res
_OVL_MEM = {}
_OVL_MADE = threading.Lock()


def render_ovl(st, x, keep=True):
    """The head (intro) / tail (outro) of song item x with the DJ over it - made once, kept in CACHE/overlap.
    {"head", "head_len", "k", "tail", "tail_len", "k2"}: k = the song frame the head joins, k2 = where the tail
    takes over."""
    song_p = playable_path(st, x)
    key = hashlib.sha1(json.dumps([OVL_RENDER, song_p, os.path.getsize(song_p), (x.get("ovl_i") or {}).get("path"),
                                   (x.get("ovl_o") or {}).get("path"), x.get("pi"), x.get("po"), st["format"]], sort_keys=True).encode()).hexdigest()[:24]
    if key in _OVL_MEM:
        return _OVL_MEM[key]
    with _OVL_MADE:
        meta_p = os.path.join(OVL_DIR, key + ".json")
        m = ovl_read(meta_p, None)
        if m and all(os.path.exists(m[f]) for f in ("head", "tail") if m.get(f)):
            _OVL_MEM[key] = m
            return m
        starts, ends, times = frame_index(song_p)
        sr, ch = st["format"]
        n = len(starts)
        lead, D = x.get("lead", 0.0), x.get("song_dur", x["dur"])
        fstart = lambda q: times[q - 1] if q else 0.0
        i0 = bisect.bisect_right(times, lead)          # (the frame the song's sound starts in)
        T0 = fstart(i0)
        out = {}
        os.makedirs(OVL_DIR, exist_ok=True)
        if x.get("pi"):
            pi, clip = x["pi"], x["ovl_i"]
            P = round(pi["pre"] * sr / SPF)
            # (the join: the frame that borrows least in the 2 s after the DJ. The head's last frame, repacked to
            # 320 kbps, carries what it borrows - room for 191 bytes at 256 kbps; a song that borrows more there
            # (a dense mix: Giza, 297 at least) gets a head a step lower, 192 kbps leaving 384, down to 128)
            lo = T0 + pi["vs"] + pi["L"] + 0.4
            cands = [q for q in range(max(i0 + 1, bisect.bisect_left(times, lo)), n - 2) if lo <= fstart(q) < lo + 2.0]
            if not cands:
                raise ValueError("no frame to join the song at")
            bor = {q: mp3_borrow(read_range(song_p, starts[q], starts[q] + 6)) for q in cands}
            k = min(cands, key=lambda q: bor[q])
            room = lambda kbps: 144 * 320000 // sr - (144 * kbps * 1000 // sr + 1)
            br = next((kbps for kbps in (256, 224, 192, 160, 128) if room(kbps) >= bor[k]), None)
            if br is None:
                raise ValueError("no frame to join the song at")
            j0 = max(0, i0 - 2)
            off = LAME_DELAY - P * SPF + (i0 - j0) * SPF
            hv = max(0, P * SPF + round(pi["vs"] * sr) - LAME_DELAY)
            sf = f"atrim=start_sample={off}" if off >= 0 else f"adelay=delays={-off}S:all=1"
            filt = (f"[0:a]{sf},asetpts=N/SR/TB[s];[1:a]atrim=start={clip.get('lead', 0.0)}:duration={clip['dur']},asetpts=N/SR/TB,"
                    f"adelay=delays={hv}S:all=1,apad[v];[v]asplit[v1][v2];[s][v1]{DUCK}[d];[d][v2]amix=inputs=2:normalize=0:duration=first[o]")
            fr = ovl_encode(read_range(song_p, starts[j0], ends[min(n - 1, k + 1)]), playable_path(st, clip), filt, sr, ch, br)
            want = P + k - i0
            if len(fr) < want:
                raise ValueError(f"the head came out short ({len(fr)} of {want} frames)")
            fr = fr[:want]
            # (the bytes song frame k borrows: the last ones of the frames before it, headers and side info left out)
            need, q, res = mp3_borrow(read_range(song_p, starts[k], starts[k] + 6)), k - 1, b""
            while need > 0 and q >= 0:
                fb = read_range(song_p, starts[q], ends[q])
                md = fb[mp3_data_at(fb):]
                take = md[max(0, len(md) - need):]
                res, need, q = take + res, need - len(take), q - 1
            last = fr[-1]
            size = 144 * 320000 // sr
            if len(last) + len(res) > size:
                raise ValueError("the join doesn't fit")
            hdr = bytearray(last[:4])
            hdr[2] = (hdr[2] & 0x0D) | (14 << 4)        # (320 kbps, no padding byte)
            fr[-1] = bytes(hdr) + last[4:] + b"\0" * (size - len(last) - len(res)) + res
            check_join(song_p, starts, ends, head=fr, k=k, back=min(12, k - i0))
            hp = os.path.join(OVL_DIR, key + "-head.mp3")
            with open(hp + ".part", "wb") as f:
                f.write(b"".join(fr))
            replace_file(hp + ".part", hp)
            out.update(head=hp, head_len=len(fr) * SPF / sr, k=k)
        if x.get("po"):
            po, clip = x["po"], x["ovl_o"]
            k2 = bisect.bisect_right(times, T0 + po["b"] - 0.4)
            if out.get("k"):
                k2 = max(k2, out["k"] + 40)
            e = min(n - 1, bisect.bisect_right(times, lead + D))
            if k2 >= e - 4 or k2 < 3:
                raise ValueError("no room for the outro")
            j1 = k2 - 2
            hv = max(0, 2 * SPF + round((T0 + po["b"] - fstart(k2)) * sr) - LAME_DELAY)
            whole = max((e + 1 - j1) * SPF - LAME_DELAY, hv + round(clip["dur"] * sr)) + SPF
            filt = (f"[0:a]atrim=start_sample={LAME_DELAY},asetpts=N/SR/TB,apad=whole_len={whole}[s];"
                    f"[1:a]atrim=start={clip.get('lead', 0.0)}:duration={clip['dur']},asetpts=N/SR/TB,adelay=delays={hv}S:all=1,"
                    f"apad=whole_len={whole}[v];[v]asplit[v1][v2];[s][v1]{DUCK}[d];[d][v2]amix=inputs=2:normalize=0:duration=first[o]")
            fr = ovl_encode(read_range(song_p, starts[j1], ends[e]), playable_path(st, clip), filt, sr, ch)[2:]
            check_join(song_p, starts, ends, tail=fr, k2=k2)
            # (the song's frames end at k2; the tail goes on from there - its first frame borrows nothing)
            tp = os.path.join(OVL_DIR, key + "-tail.mp3")
            with open(tp + ".part", "wb") as f:
                f.write(b"".join(fr))
            replace_file(tp + ".part", tp)
            out.update(tail=tp, tail_len=len(fr) * SPF / sr, k2=k2)
        if keep:
            with open(meta_p, "w") as f:
                json.dump(out, f)
            _OVL_MEM[key] = out
        return out


def ovl_slot(st, x, start, p):
    """plan_slot's parts for a song with the DJ over it: [head], the song's own frames, [tail]."""
    try:
        r = render_ovl(st, x)
    except Exception as e:
        log(f"{st['name']}: DJ over {x['title'][:40]} couldn't be made ({type(e).__name__}: {str(e)[:120]}) - before / after it instead")
        r = None
    end = start + x["dur"]
    if not r:   # (as it always was: the DJ, the song - a little shorter - the DJ)
        segs, t = [], start
        if x.get("pi") and usable(st, x["ovl_i"]):
            segs.append((x["ovl_i"], usable(st, x["ovl_i"]), t, x["ovl_i"]["dur"]))
            t += x["ovl_i"]["dur"]
        tail = x["ovl_o"]["dur"] if x.get("po") and usable(st, x["ovl_o"]) else 0.0
        segs.append((x, p, t, max(1.0, end - t - tail)))
        if tail:
            segs.append((x["ovl_o"], usable(st, x["ovl_o"]), end - tail, tail))
        return segs
    times = frame_index(p)[2]
    segs, t, body_from = [], start, x.get("lead", 0.0)
    if r.get("head"):
        segs.append((dict(x, lead=0.0), r["head"], t, r["head_len"] + 0.001))
        t += r["head_len"]
        body_from = times[r["k"] - 1]
    body_to = times[r["k2"] - 1] if r.get("tail") else x.get("lead", 0.0) + x["song_dur"]
    segs.append((dict(x, lead=body_from), p, t, body_to - body_from - 0.001))
    t += body_to - body_from
    if r.get("tail"):
        segs.append((dict(x, lead=0.0), r["tail"], t, max(0.5, end - t)))
    return segs


def ovl_warm():
    """Background: the DJ-over parts of what's on and coming up, on stations someone's listening to - made before
    they're needed. Old parts are cleared out now and then."""
    last_prune = 0
    while True:
        time.sleep(10)
        try:
            for s, n in list(LISTENERS.items()):
                if n <= 0 or s not in LIB.stations or s not in SCHED:
                    continue
                st, sch = LIB.stations[s], SCHED[s]
                f = sch.at(time.time())
                for _ in range(4):
                    if not f:
                        break
                    start, x = f
                    if (x.get("pi") or x.get("po")) and playable_path(st, x):
                        try:
                            render_ovl(st, x)
                        except Exception as e:
                            log(f"{st['name']}: DJ over {x['title'][:40]} couldn't be made ahead ({str(e)[:100]})")
                    f = sch.at(start + x["dur"] + 0.01)
            if time.time() - last_prune > 3600 and os.path.isdir(OVL_DIR):
                last_prune = time.time()
                metas = sorted((os.path.getmtime(os.path.join(OVL_DIR, f)), f) for f in os.listdir(OVL_DIR) if f.endswith(".json"))
                for _, f in metas[:max(0, len(metas) - 2500)]:   # (the oldest, beyond 2,500 songs' worth)
                    key = f[:-5]
                    _OVL_MEM.pop(key, None)
                    for suffix in (".json", "-head.mp3", "-tail.mp3"):
                        with contextlib.suppress(OSError):
                            os.remove(os.path.join(OVL_DIR, key + suffix))
        except Exception as e:
            log(f"DJ over the music: {type(e).__name__}: {e}")


# ---- /review/overlaps: every pairing, to hear and veto
_OVL_IDS = {}


def ovl_rows():
    rows = []
    _OVL_IDS.clear()
    for s, st in sorted(LIB.stations.items(), key=lambda kv: (-kv[1].get("year", 0), kv[1]["name"])):
        if st["kind"] != "gta":
            continue
        for clip, kind, song in io_pairs(st):
            rk = rel_key(clip["path"])
            cid = hashlib.sha1(rk.encode()).hexdigest()[:12]
            _OVL_IDS[cid] = (s, clip, kind, song)
            plan = ovl_plan(st, clip, kind, song, marks=False)
            c, sm = OVL["clips"].get(rk), OVL["songs"].get(rel_key(song["path"]))
            why = None
            if PREFS.get("dj_over") is False:
                why = "switched off"
            elif st["format"][0] not in OVL_SR:
                why = "not for this station's format"
            elif not c or not sm or c.get("bass") is None:
                why = "not measured yet"
            elif not (OVL.get("selftest") or {}).get("ok"):
                why = "this computer's ffmpeg didn't pass the join test"
            elif c["bass"] > OVL_MUSIC and OVL_MARKS.get(rk) != "force":
                why = "the clip has the song in it already"
            elif not plan:
                why = "the singing starts right away" if kind == "i" else "the singing goes on to the end"
            rows.append({"id": cid, "station": shown_name(s, st), "game": shown_game(st["game"]), "kind": kind,
                         "song": song["title"], "clip": clip["title"], "plan": plan, "why": why, "mark": OVL_MARKS.get(rk, "")})
    return rows


def ovl_preview(cid, now=False):
    """What the stream sends around the overlap (about 20 s) - or, with now, the DJ before / after it, as now."""
    if cid not in _OVL_IDS:
        ovl_rows()
    s, clip, kind, song = _OVL_IDS[cid]
    st = LIB.stations[s]
    p, vp = playable_path(st, song), playable_path(st, clip)
    if not p or not vp:
        raise ValueError("not ready")
    starts, ends, times = frame_index(p)
    lead, D = song.get("lead", 0.0), song["dur"]
    sec = lambda t: bisect.bisect_right(times, t)
    vfr, vb = frames_of(vp)
    voice = b"".join(vb[a:b] for a, b, _ in vfr)
    plan = None if now else ovl_plan(st, clip, kind, song, marks=False)
    if not plan:
        if kind == "i":
            q = sec(lead)
            return voice + read_range(p, starts[q], ends[min(len(starts) - 1, sec(lead + 8))])
        return read_range(p, starts[sec(lead + D - 8)], ends[min(len(starts) - 1, sec(lead + D))]) + voice
    x = dict(song, song_dur=D, pre=plan.get("pre", 0.0), pi=plan if kind == "i" else None, po=plan if kind == "o" else None,
             ovl_i=clip if kind == "i" else None, ovl_o=clip if kind == "o" else None)
    r = render_ovl(st, x)
    if kind == "i":
        with open(r["head"], "rb") as f:
            head = f.read()
        k = r["k"]
        return head + read_range(p, starts[k], ends[min(len(starts) - 1, sec(times[k - 1] + 7))])
    with open(r["tail"], "rb") as f:
        tail = f.read()
    k2 = r["k2"]
    return read_range(p, starts[sec(times[k2 - 1] - 8)], ends[k2 - 1]) + tail


OVL_PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>DJ over the music - __NAME__</title><style>
:root { color-scheme: dark; } body { margin: 0; background: #000; color: #f5f5f7; font: 15px/1.4 -apple-system, Helvetica, Arial, sans-serif; }
.w { max-width: 720px; margin: 0 auto; padding: calc(16px + env(safe-area-inset-top)) 16px 60px; }
h1 { font-size: 26px; margin: 0 0 4px; } p { color: #98989d; margin: 4px 0 12px; } a { color: #fa2d48; }
.bar { position: sticky; top: 0; background: #000d; backdrop-filter: blur(10px); -webkit-backdrop-filter: blur(10px); padding: 10px 0; z-index: 2; }
.row1 { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
button, select { font: inherit; border: 0; border-radius: 999px; padding: 7px 12px; background: #2c2c2e; color: #f5f5f7; cursor: pointer; }
select { border-radius: 10px; max-width: 100%; }
#all { background: #fa2d48; font-weight: 700; } #count { color: #98989d; font-size: 13px; }
.tabs { display: flex; gap: 4px; flex-wrap: wrap; margin-top: 8px; } .tabs button { font-size: 13px; } .tabs button.on { background: #f5f5f7; color: #000; }
ul { list-style: none; margin: 0; padding: 0; } li { border-top: 1px solid #333; padding: 12px 0; } li.playing { background: #1c1c1e; }
.t { font-weight: 600; } .s { color: #98989d; font-size: 13px; margin: 2px 0 8px; } .st { color: #fa2d48; font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: .04em; }
.v button.play { background: #fa2d48; font-weight: 700; } .v button.play.on { background: #f5f5f7; color: #000; } #more { margin: 14px 0; width: 100%; } .v { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; } .v button { font-size: 13px; padding: 7px 12px; }
.v button.on[data-m=good] { background: #34c759; color: #000; } .v button.on[data-m=veto] { background: #ff9f0a; color: #000; }
.v button.now.on { background: #0a84ff; } .back { display: inline-block; margin: 0 0 10px; font-size: 16px; text-decoration: none; } .empty { color: #98989d; padding: 20px 0; }
</style></head><body><div class="w">
<a class="back" href="/">&lsaquo; Back to the radio</a>
<h1>DJ over the music</h1>
<p>Each song's DJ intro talks over its opening, and the outro over its ending, <span id="like">like a real radio station</span>. Listen, and <b>Veto</b> any that sound wrong: those go back to playing before / after the song. <span id="note"></span></p>
<div class="bar"><div class="row1"><button id="all">&#9654; Play all</button><select id="st" aria-label="Station"></select><span id="count"></span></div>
<div class="tabs" id="tabs"><button data-tab="todo" class="on">To review</button><button data-tab="good">Sounds good</button><button data-tab="veto">Vetoed</button><button data-tab="apart">Before / after</button></div></div>
<ul id="l"></ul></div>
<script>
let rows = [], tab = "todo", station = "", chain = false, shown = 40, list = [];
// (one player for the whole page - a player per row was over 1,500 of them, too much for Safari)
const player = new Audio(); player.preload = "none";
let playing = null;   // ({id, now} of what the player has)
const esc = (t) => String(t ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const pw = () => { try { return localStorage.getItem("gta-admin") || ""; } catch (e) { return ""; } };
async function send(id, mark) {
  const go = () => fetch("/api/overlaps/mark", { method: "POST", headers: { "Content-Type": "application/json", "X-Radio-Password": encodeURIComponent(pw()) }, body: JSON.stringify({ id, mark }) });
  let r = await go();
  if (r.status === 401) { const p = prompt("Changing the radio needs its password:"); if (!p) return false; try { localStorage.setItem("gta-admin", p); } catch (e) {} r = await go(); }
  return r.ok;
}
let cap = 6;
const isGood = (m) => m === "good" || m === "force";
const inTab = (r) => tab === "apart" ? !r.plan : tab === "veto" ? r.plan && r.mark === "veto" : tab === "good" ? r.plan && isGood(r.mark) : r.plan && !r.mark;
function what(r) {
  const p = r.plan, n = (x) => x.toFixed(1).replace(/\\.0$/, "");
  const num = (r.clip.match(/(\\d+)$/) || [])[1], label = (r.kind === "i" ? "Intro" : "Outro") + (num ? " " + Number(num) : "");
  if (!p) return `${label} - plays ${r.kind === "i" ? "before" : "after"} the song: ${esc(r.why)}`;
  const by = p.basis === "lyrics" ? "timed by the song's lyrics" : p.basis === "other lyrics" ? "timed by lyrics for another version of the song"
    : r.kind === "i" ? `no timed lyrics - at most ${cap} s over the music` : "no timed lyrics - over the song's last seconds";
  if (r.kind === "i") { const over = p.L - p.pre; return `${label} - the DJ ${p.pre > 0.05 ? `starts ${n(p.pre)} s early, then ` : ""}talks over the first ${n(over + Math.max(0, p.vs))} s · ${by}`; }
  return `${label} - the DJ talks over the last ${n(p.L - p.post)} s${p.post > 0.05 ? ` and ${n(p.post)} s after` : ""} · ${by}`;
}
function render() {
  list = rows.filter((r) => (!station || r.station === station) && inTab(r));
  const counts = { todo: 0, good: 0, veto: 0, apart: 0 };
  for (const r of rows) if (!station || r.station === station) counts[!r.plan ? "apart" : r.mark === "veto" ? "veto" : isGood(r.mark) ? "good" : "todo"]++;
  document.querySelectorAll("#tabs button").forEach((b) => { b.textContent = b.textContent.replace(/ \\(\\d+\\)$/, "") + ` (${counts[b.dataset.tab]})`; b.classList.toggle("on", b.dataset.tab === tab); });
  document.getElementById("count").textContent = "";
  const can = (r) => r.plan || r.why !== "not measured yet";
  document.getElementById("l").innerHTML = list.slice(0, shown).map((r) => `<li data-id="${r.id}"><div class="st">${esc(r.station)}</div><div class="t">${esc(r.song)}</div>
    <div class="s">${what(r)}</div>
    <div class="v">${can(r) ? `<button class="play" data-play>${r.plan ? "&#9654; Play" : "&#9654; Play as it is"}</button>` : ""}
      ${r.plan && r.mark === "force" ? `<button class="now" data-now>&#9654; As it is now</button><button data-m="force" class="on">Overlapped anyway - undo</button>`
      : r.plan ? `<button class="now" data-now>&#9654; As it is now</button><button data-m="good" class="${r.mark === "good" ? "on" : ""}">Sounds good</button>
      <button data-m="veto" class="${r.mark === "veto" ? "on" : ""}">${r.mark === "veto" ? "Vetoed - undo" : "Veto"}</button>`
      : r.why === "the clip has the song in it already" ? `<button data-m="force">Overlap anyway</button>` : ""}</div></li>`).join("")
    + (list.length > shown ? `<li><button id="more">Show ${Math.min(40, list.length - shown)} more (${list.length - shown} left)</button></li>` : "")
    || `<li class="empty">Nothing here.</li>`;
  paintPlaying();
}
function paintPlaying() {
  document.querySelectorAll("li[data-id]").forEach((li) => {
    const me = playing && playing.id === li.dataset.id && !player.paused;
    li.classList.toggle("playing", !!me);
    const b = li.querySelector("[data-play]"), n = li.querySelector("[data-now]"), r = rows.find((x) => x.id === li.dataset.id);
    if (b) { const on = me && !playing.now; b.classList.toggle("on", on); b.innerHTML = on ? "&#10073;&#10073; Pause" : r && r.plan ? "&#9654; Play" : "&#9654; Play as it is"; }
    if (n) { const on = me && playing.now; n.classList.toggle("on", on); n.innerHTML = on ? "&#10073;&#10073; Pause" : "&#9654; As it is now"; }
  });
}
function play(id, now) {
  if (playing && playing.id === id && playing.now === now && !player.paused) { player.pause(); return; }
  if (!playing || playing.id !== id || playing.now !== now) { player.src = `/api/overlaps/${id}.mp3${now ? "?as=now" : ""}`; playing = { id, now }; }
  player.play().catch(() => {});
}
["play", "pause", "ended"].forEach((ev) => player.addEventListener(ev, paintPlaying));
player.addEventListener("ended", () => {   // (Play all: on to the next one in the list)
  if (!chain || !playing) return;
  const i = list.findIndex((r) => r.id === playing.id), nx = list.slice(i + 1).find((r) => r.plan || r.why !== "not measured yet");
  if (!nx) return;
  if (list.indexOf(nx) >= shown) { shown = list.indexOf(nx) + 40; render(); }
  const li = document.querySelector(`li[data-id="${nx.id}"]`); if (li) li.scrollIntoView({ block: "center" });
  play(nx.id, !nx.plan);
});
document.getElementById("l").addEventListener("click", async (e) => {
  if (e.target.id === "more") { shown += 40; render(); return; }
  const li = e.target.closest("li[data-id]"); if (!li) return;
  const r = rows.find((x) => x.id === li.dataset.id);
  if (e.target.closest("[data-play]")) { chain = false; play(r.id, !r.plan); return; }
  if (e.target.closest("[data-now]")) { chain = false; play(r.id, true); return; }
  const b = e.target.closest("[data-m]"); if (!b) return;
  const mark = r.mark === b.dataset.m ? "" : b.dataset.m;
  if (!(await send(r.id, mark))) return;
  if (b.dataset.m === "force") { load(); return; }   // (it moves between the lists - asked again: its plan comes from the radio)
  r.mark = mark; li.querySelectorAll("[data-m]").forEach((x) => x.classList.toggle("on", x.dataset.m === mark));
  const vb = li.querySelector("[data-m=veto]"); if (vb) vb.textContent = mark === "veto" ? "Vetoed - undo" : "Veto";
  setTimeout(render, 600);
});
document.getElementById("tabs").onclick = (e) => { const b = e.target.closest("[data-tab]"); if (b) { tab = b.dataset.tab; chain = false; shown = 40; render(); } };
document.getElementById("st").onchange = (e) => { station = e.target.value; shown = 40; render(); };
document.getElementById("all").onclick = () => { const r = list.find((x) => x.plan || x.why !== "not measured yet"); if (!r) return;
  chain = true; const li = document.querySelector(`li[data-id="${r.id}"]`); if (li) li.scrollIntoView({ block: "center" }); play(r.id, !r.plan); };
async function load() {
  const d = await (await fetch("/api/overlaps", { cache: "no-store" })).json();
  rows = d.rows; cap = d.cap;
  document.getElementById("like").textContent = d.like;
  const names = [...new Set(rows.map((r) => r.station))];
  document.getElementById("st").innerHTML = `<option value="">All stations</option>` + names.map((n) => `<option${n === station ? " selected" : ""}>${esc(n)}</option>`).join("");
  const waiting = rows.filter((r) => r.why === "not measured yet").length;
  const st = d.selftest;
  document.getElementById("note").textContent = !d.on ? "It's switched off in Settings -> Station mix."
    : st && !st.ok ? `It's not in use: this computer's ffmpeg didn't pass the join test (${st.why}) - an update of ffmpeg may fix it.`
    : waiting ? `Still measuring ${waiting} - this page fills in as they're done.` : "";
  render();
  if (waiting) setTimeout(load, 15000);
}
load();
</script></body></html>"""


# ---- Jellyfin / Emby (and VLC, radio apps): /stations.m3u lists every live station - for Live TV's "M3U tuner" -
# and /guide.xml is their timetables as an XMLTV guide, every song a programme with its artwork. Jellyfin matches a
# station to its guide by tvg-id (the station's id), and reads tvg-logo, group-title and tvg-chno from the playlist.
def live_stations():
    """The live stations in the page's order: newest collection first, then the editor's order and name."""
    items = [(s, st) for s, st in LIB.stations.items() if st["kind"] != "podcast" and not is_hidden(s, st)]
    return sorted(items, key=lambda kv: (-(covr(kv[1]["game"]).get("year") or kv[1].get("year", 0)), shown_game(kv[1]["game"]),
                                         ovr(kv[0]).get("order") if ovr(kv[0]).get("order") is not None else 9999, shown_name(*kv)))


def stations_m3u(host):
    q = lambda v: str(v).replace('"', "'").replace("\n", " ")
    lines = ["#EXTM3U"]
    for n, (s, st) in enumerate(live_stations(), 1):
        name, game = shown_name(s, st), shown_game(st["game"])
        lines.append(f'#EXTINF:-1 tvg-id="{s}" tvg-chno="{n}" tvg-name="{q(name)}" tvg-logo="http://{host}{station_art(st)}" '
                     f'group-title="{q(game)}",{name}')
        lines.append(f"http://{host}/listen/{s}.mp3")
    return "\n".join(lines) + "\n"


_GUIDE = {}


def items_between(sch, t0, t1):
    """(start, item) of a schedule from the one playing at t0 to the last starting before t1 - cycle by cycle."""
    if sch.period:
        k = int((t0 - EPOCH) // sch.period)
    else:
        if not sch.at(t0):   # (also works the cycles out up to t0)
            return
        k = max(0, bisect.bisect_right(sch.starts, t0) - 1)
    for _ in range(100000):
        items = sch.cycle(k)
        if not items:
            return
        for start, x in items:
            if start + x["dur"] <= t0:
                continue
            if start >= t1:
                return
            yield start, x
        k += 1


def guide_xml(host, hours=24):
    """XMLTV for the next `hours` (and the last one) of every live station - songs as programmes (title, artist, album,
    year, cover); the station's own audio between them (DJ, ads, idents) as one programme per break. Made at most once
    every 5 minutes for the same address and span."""
    key = (host, hours)
    if key in _GUIDE and time.time() - _GUIDE[key][0] < 300:
        return _GUIDE[key][1]
    e = lambda v: html.escape(str(v), quote=True)
    stamp = lambda t: datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y%m%d%H%M%S +0000")
    now = time.time()
    start_at, end_at = now - 3600, now + hours * 3600
    out = ['<?xml version="1.0" encoding="UTF-8"?>', f'<tv generator-info-name="{e(UA)}">']
    progs = []
    for n, (s, st) in enumerate(live_stations(), 1):
        out.append(f'<channel id="{e(s)}"><display-name>{e(shown_name(s, st))}</display-name><display-name>{n}</display-name>'
                   f'<icon src="http://{host}{e(station_art(st))}"/></channel>')
        sch = schedules().get(s)
        if not sch:
            continue
        brk = None   # (station audio between songs: [start, end, labels])

        def flush():
            nonlocal brk
            if brk and brk[1] > brk[0]:
                labels = list(dict.fromkeys(brk[2]))
                progs.append(f'<programme start="{stamp(brk[0])}" stop="{stamp(brk[1])}" channel="{e(s)}">'
                             f'<title>{e(" · ".join(labels))}</title><desc>{e(shown_name(s, st))}</desc>'
                             f'<category>Radio</category><icon src="http://{host}{e(station_art(st))}"/></programme>')
            brk = None
        for t0, x in items_with_events(s, sch, start_at, end_at):
            t1 = t0 + x["dur"]
            if x["kind"] == "Event":
                flush()
                progs.append(f'<programme start="{stamp(t0)}" stop="{stamp(t1)}" channel="{e(s)}"><title>{e(x["title"])}</title>'
                             f'<desc>{e(shown_name(s, st))}</desc><category>Radio</category><icon src="http://{host}{e(station_art(st))}"/></programme>')
            elif x["kind"] == "song" and not st.get("loop"):
                flush()
                c = song_card(st, x, t0)
                is_song = st["kind"] in ("gta", "shuffle")
                title = c["title"] if is_song else x["title"]
                desc = " · ".join(str(v) for v in (c["artist"] if is_song else None, c.get("album"), c.get("year"), shown_name(s, st)) if v)
                art = c["art"] if c["art"].startswith("http") else f"http://{host}{c['art']}"
                progs.append(f'<programme start="{stamp(t0)}" stop="{stamp(t1)}" channel="{e(s)}"><title>{e(title)}</title>'
                             + (f'<sub-title>{e(c["artist"])}</sub-title>' if is_song and c.get("artist") else "")
                             + f'<desc>{e(desc)}</desc><category>{"Music" if is_song else "Radio"}</category>'
                             + (f'<category>{e(c["genre"])}</category>' if c.get("genre") else "")
                             + f'<icon src="{e(art)}"/></programme>')
            elif st.get("loop"):   # (a full broadcast: one long programme per recording)
                flush()
                progs.append(f'<programme start="{stamp(t0)}" stop="{stamp(t1)}" channel="{e(s)}"><title>{e(shown_name(s, st))}</title>'
                             f'<desc>Full broadcast</desc><category>Radio</category><icon src="http://{host}{e(station_art(st))}"/></programme>')
            else:
                label = x["title"] if x["kind"] == "Ads" else LABELS.get(x["kind"], "On air")
                if brk:
                    brk[1] = t1
                    brk[2].append(label)
                else:
                    brk = [t0, t1, [label]]
        flush()
    xml = "\n".join(out + progs + ["</tv>"]) + "\n"
    _GUIDE.clear()
    _GUIDE[key] = (time.time(), xml)
    return xml


# ---- preview pages (CACHE/preview/<name>/*.mp3): clips to listen to before they go on air, each marked
# Good / Cut off / Two lines / Not the DJ (kept in notes.json there) - opened only by their link
PREVIEW = os.path.join(CACHE, "preview")


def preview_notes(d):
    try:
        with open(os.path.join(d, "notes.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def preview_index():
    """The list of listening pages, with how many clips each has and how many are marked."""
    rows = []
    for name in (sorted(os.listdir(PREVIEW)) if os.path.isdir(PREVIEW) else []):
        d = os.path.join(PREVIEW, name)
        if not os.path.isdir(d):
            continue
        files = [f for f in os.listdir(d) if f.endswith(".mp3")]
        marks = {k: v for k, v in preview_notes(d).items() if v and k in files}
        good = sum(1 for v in marks.values() if v == "good")
        info = f"{len(files)} clips · {len(marks)} marked"
        if marks:
            info += f" · {good} good"
        if len(marks) > good:
            info += f" · {len(marks) - good} to fix"
        rows.append(f'<a href="/preview/{name}"><b>{html.escape(name)}</b><span>{info}</span></a>')
    style = (":root { color-scheme: dark; } body { margin: 0; background: #000; color: #f5f5f7; font: 16px/1.35 -apple-system, Helvetica, Arial, sans-serif; }"
             ".w { max-width: 720px; margin: 0 auto; padding: calc(16px + env(safe-area-inset-top)) 16px 40px; } h1 { font-size: 28px; margin: 0 0 12px; }"
             "a { display: flex; justify-content: space-between; gap: 10px; padding: 14px 4px; border-top: 1px solid #333; color: inherit; text-decoration: none; }"
             "a span { color: #98989d; font-size: 14px; text-align: right; }")
    return ('<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>Previews</title><style>{style}</style></head><body><div class="w"><h1>Previews</h1>'
            + ("".join(rows) or "<p>Nothing to listen to.</p>") + "</div></body></html>")


def preview_page(name, d):
    files = sorted(f for f in os.listdir(d) if f.endswith(".mp3"))
    notes = preview_notes(d)
    try:  # (optional captions.json: {file: text} - e.g. what the DJ says)
        with open(os.path.join(d, "captions.json")) as fh:
            caps = json.load(fh)
    except (OSError, ValueError):
        caps = {}
    rows = "".join(
        f'''<li data-f="{html.escape(f)}"><div class="t"><b>{i}</b> {html.escape(os.path.splitext(f)[0])}</div>{f'<div class="c">{html.escape(caps[f])}</div>' if caps.get(f) else ""}
        <audio controls preload="none" src="/preview/{name}/{urllib.parse.quote(f)}"></audio>
        <div class="v">{"".join(f'<button data-v="{v}" class="{"on" if notes.get(f) == v else ""}">{t}</button>' for v, t in (("good", "Good"), ("cut", "Cut off"), ("two", "Two in one"), ("other", "Something's wrong")))}</div></li>'''
        for i, f in enumerate(files, 1))
    return f'''<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Preview - {html.escape(name)}</title><style>
:root {{ color-scheme: dark; }} body {{ margin: 0; background: #000; color: #f5f5f7; font: 15px/1.35 -apple-system, Helvetica, Arial, sans-serif; }}
.w {{ max-width: 720px; margin: 0 auto; padding: calc(16px + env(safe-area-inset-top)) 16px 60px; }}
h1 {{ font-size: 26px; margin: 0 0 4px; }} p {{ color: #98989d; margin: 4px 0 12px; }}
.bar {{ position: sticky; top: 0; background: #000d; backdrop-filter: blur(10px); padding: 10px 0; display: flex; gap: 8px; align-items: center; z-index: 2; }}
button {{ font: inherit; border: 0; border-radius: 999px; padding: 7px 12px; background: #2c2c2e; color: #f5f5f7; cursor: pointer; }}
#all {{ background: #fa2d48; font-weight: 700; }} #count {{ color: #98989d; font-size: 13px; }}
ul {{ list-style: none; margin: 0; padding: 0; }} li {{ border-top: 1px solid #333; padding: 10px 0; }} li.playing {{ background: #1c1c1e; }}
.t {{ font-weight: 600; margin-bottom: 6px; }} .c {{ color: #98989d; font-size: 13px; margin: -2px 0 6px; }} .t b {{ color: #fa2d48; margin-right: 6px; }} audio {{ width: 100%; height: 36px; }}
.v {{ display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }} .v button {{ font-size: 13px; padding: 6px 10px; }}
.v button.on[data-v=good] {{ background: #34c759; color: #000; }} .v button.on:not([data-v=good]) {{ background: #ff9f0a; color: #000; }}
</style></head><body><div class="w"><h1>{html.escape(name)}</h1>
<p>{len(files)} clips, not on the radio yet. Mark each one - your marks are saved on the radio.</p>
<div class="bar"><button id="all">&#9654; Play all</button><span id="count"></span></div><ul id="l">{rows}</ul></div>
<script>
const items = [...document.querySelectorAll("li")];
function count() {{ const n = items.filter((li) => li.querySelector(".on")).length; document.getElementById("count").textContent = n + " of " + items.length + " marked"; }}
count();
document.getElementById("l").addEventListener("click", async (e) => {{
  const b = e.target.closest("[data-v]"); if (!b) return;
  const li = b.closest("li"), v = b.classList.contains("on") ? "" : b.dataset.v;
  li.querySelectorAll("[data-v]").forEach((x) => x.classList.toggle("on", x.dataset.v === v));
  count();
  try {{ await fetch("/preview/{name}/note", {{ method: "POST", headers: {{ "Content-Type": "application/json" }}, body: JSON.stringify({{ file: li.dataset.f, verdict: v }}) }}); }} catch (e) {{}}
}});
// (one at a time; Play all goes on to the next when one ends)
let chain = false;
items.forEach((li, i) => {{ const a = li.querySelector("audio");
  a.addEventListener("play", () => {{ items.forEach((x) => {{ if (x !== li) x.querySelector("audio").pause(); x.classList.toggle("playing", x === li); }}); }});
  a.addEventListener("ended", () => {{ if (chain && items[i + 1]) {{ items[i + 1].scrollIntoView({{ block: "center" }}); items[i + 1].querySelector("audio").play(); }} }});
}});
document.getElementById("all").onclick = () => {{ chain = true; const first = items.find((li) => !li.querySelector(".on")) || items[0];
  first.scrollIntoView({{ block: "center" }}); first.querySelector("audio").play(); }};
</script></body></html>'''


MAX_DELAY = 7 * 86400   # (how far behind the live moment a paused listener can carry on from: a week)
# A paused player's moment, by its stream's id: when the phone wakes the paused player (Play on the lock screen - a
# new stream can't start there) and it asks for its stream again, it gets the station from that moment.
RESUME = {}             # stream id -> {"at": moment, "used": when it was first asked for again}
PAGE_STREAMS = {}       # page id -> (stream id, {writers}) of its newest stream: one for an older stream id is closed (iOS
                        # kept up to 6 open) - but not Safari's own extra requests for the same stream, which it needs
                        # (closing those made it retry and give up: nothing played, 2026-12-11 12:43)


def resume_for(sid):
    r = RESUME.get(sid)
    if not r:
        return None
    if r.get("used") and time.time() - r["used"] > 15:   # (asked for again within 15 s - Safari asks twice - then done)
        RESUME.pop(sid, None)
        return None
    r.setdefault("used", time.time())
    return r["at"]


def delay_arg(q):
    """?delay=<seconds>: a listener who paused and played on from there - the station as it was that long ago."""
    try:
        d = float(q.get("delay", 0))
    except (TypeError, ValueError):
        return 0.0
    return min(MAX_DELAY, max(0.0, d)) if d == d else 0.0   # (d == d: not NaN)


def behind_text(delay):
    return f"{delay / 3600:.1f} h" if delay >= 3600 else f"{delay / 60:.0f} min" if delay >= 90 else f"{delay:.0f} s"


async def stream(writer, s, icy, why="", who="", delay=0.0, page="", sid=""):
    st = LIB.stations[s]
    if page:
        old = PAGE_STREAMS.get(page)
        if old is not None and old[0] != sid:
            for w in old[1]:
                with contextlib.suppress(Exception):
                    w.close()   # (this page's earlier stream - it has moved on)
            old = None
        if old is None:
            old = PAGE_STREAMS[page] = (sid, set())
        old[1].add(writer)
    sch = schedules()[s]
    LISTENERS[s] = LISTENERS.get(s, 0) + 1
    INFO.wanted.add(s)  # (its songs' info is looked up first)
    # (why: the page says why it reconnected - "drift 0.93", "waited 6 s", "error"... - so a stutter can be traced)
    log(f"{st['name']}: listener joined ({LISTENERS[s]} now)" + (f" - {who}" if who else "")
        + (f" - {behind_text(delay)} behind live" if delay else "") + (f" - reconnected: {why[:40]}" if why else ""))
    notify("listener", {"station": shown_name(s, st), "station_id": s, "change": "joined", "listeners": LISTENERS[s], "who": who, "reconnect": why or None})
    meta_every, since_meta, last_title = 16000, 0, None
    behind_said = 0.0

    def clock():   # (the station's time for this listener: the live moment, or as long ago as they paused for)
        return time.time() - delay
    pos = clock()  # the schedule time of the audio sent so far
    try:
        while True:
            st, sch = LIB.stations[s], schedules()[s]  # (a rescan may have changed the schedule)
            found = on_air(s, pos, sch) if sch.ready(pos) else await asyncio.to_thread(on_air, s, pos, sch)  # (not worked out yet: aside)
            if not found:
                await asyncio.sleep(5)
                continue
            start, x = found
            end = start + x["dur"]
            plan = await asyncio.to_thread(plan_slot, st, x, start)   # (x - or stand-ins if its file fails)
            for item, path, seg_from, seg_len in plan:
              if pos >= seg_from + seg_len - 0.05:
                  continue
              try:
                  starts, ends, times = await asyncio.to_thread(frame_index, path)
              except (OSError, ValueError):
                  mark_bad(path)
                  continue
              n = len(starts)
              lead = item.get("lead", 0.0)        # (silence at the start, skipped)
              stop_at = lead + seg_len            # (where the sound ends - the silence after it isn't sent)
              want = pos - seg_from + lead
              i = bisect.bisect_right(times, want)  # (the first frame still sounding at `want`)
              acc = times[i - 1] if i else 0.0
              pos = seg_from + acc - lead
              if os.environ.get("RADIO_DEBUG"):
                  log(f"DEBUG {s} item={item['title'][:30]!r} kind={item['kind']} start-now={start - clock():.1f} "
                      f"pos-now={pos - clock():.1f} want={want:.1f} lead={lead:.2f} dur={item['dur']:.1f} stop_at={stop_at:.1f} "
                      f"real={times[-1] if n else 0:.1f} frames={n} from={i} path={os.path.basename(path)[:30]!r}")
              title = display(st, item) if item["kind"] in ("song", "Event") else last_title or st["name"]
              blob, base, upto = b"", 0, i   # (read a few hundred frames at a time, not the whole file)
              for m in range(i, n):
                  if acc >= stop_at:
                      break
                  if writer.transport.is_closing():  # (the listener has gone: stop - it used to keep sending
                      raise ConnectionError          #  into the closed connection for minutes)
                  if m >= upto:
                      upto = min(n, m + 256)
                      base = starts[m]
                      t_read = time.time()
                      try:
                          blob = await asyncio.to_thread(read_range, path, base, ends[upto - 1])
                      except OSError as e:   # (the file failed part-way: marked bad, on to what's next)
                          mark_bad(path)
                          log(f"{st['name']}: reading {os.path.basename(path)[:40]} failed ({e.strerror or e}) - skipped")
                          break
                      if time.time() - t_read > 1:   # (the NAS slow to hand over a piece of the track)
                          log(f"{st['name']}: slow read - {time.time() - t_read:.1f} s for {(ends[upto - 1] - base) // 1024} KB of {os.path.basename(path)[:40]}")
                  sec = times[m] - (times[m - 1] if m else 0.0)
                  acc += sec
                  chunk = blob[starts[m] - base:ends[m] - base]
                  if icy:
                      out = bytearray()
                      while chunk:
                          room = meta_every - since_meta
                          out += chunk[:room]
                          since_meta += len(chunk[:room])
                          chunk = chunk[room:]
                          if since_meta == meta_every:
                              text = f"StreamTitle='{title.replace(chr(39), '')}';".encode() if title != last_title else b""
                              last_title = title
                              text += b"\0" * (-len(text) % 16)
                              out += bytes([len(text) // 16]) + text
                              since_meta = 0
                      writer.write(bytes(out))
                  else:
                      writer.write(chunk)
                  pos += sec
                  ahead = pos - clock() - BUFFER
                  if pos < clock() - 1 and time.time() - behind_said > 30:   # (the listener's head start is gone)
                      behind_said = time.time()
                      log(f"{st['name']}: stream behind the clock by {clock() - pos:.1f} s")
                  if ahead > 0.25:
                      await asyncio.wait_for(writer.drain(), 30)   # (a player that stops reading for 30 s has gone)
                      await asyncio.sleep(ahead)
              await asyncio.wait_for(writer.drain(), 30)
              if os.environ.get("RADIO_DEBUG"):
                  log(f"DEBUG {s} done item={item['title'][:30]!r} pos-end={pos - end:.2f} pos-now={pos - clock():.1f}")
              pos = max(pos, seg_from + seg_len + 1e-6)   # (on to the next part at its own time - see below)
            # On to the next track at the schedule's own time for it. (The position counted from the frames can
            # land a hair before `end` - rounding - and asking the schedule for that moment gave the same track
            # again: its silent last frame was then sent over and over. Seen as long silences at song changes,
            # 2026-12-01.) Also keeps to the schedule when a file's real length differs.
            pos = end + 1e-6
    except (ConnectionError, asyncio.CancelledError, asyncio.TimeoutError, OSError):
        pass
    finally:
        if page and page in PAGE_STREAMS:
            PAGE_STREAMS[page][1].discard(writer)
            if not PAGE_STREAMS[page][1]:
                PAGE_STREAMS.pop(page, None)
        LISTENERS[s] -= 1
        log(f"{st['name']}: listener left ({LISTENERS[s]} now)")
        notify("listener", {"station": shown_name(s, st), "station_id": s, "change": "left", "listeners": LISTENERS[s]})


_PREV = {}   # ((id, now) -> mp3 bytes): the last few previews - Safari asks for each one several times, in pieces


async def send_bytes(writer, method, headers, data):
    """MP3 bytes made here, with byte ranges - Safari's player asks for pieces and won't play without them."""
    size = len(data)
    start, end = 0, size - 1
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", headers.get("range", ""))
    partial = bool(m and (m.group(1) or m.group(2)))
    if partial:
        if m.group(1):
            start = int(m.group(1))
            end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
        else:
            start = max(0, size - int(m.group(2)))
        if start > end:
            writer.write(f"HTTP/1.1 416 Range Not Satisfiable\r\nContent-Range: bytes */{size}\r\nConnection: close\r\n\r\n".encode())
            return
    writer.write((f"HTTP/1.1 {'206 Partial Content' if partial else '200 OK'}\r\nContent-Type: audio/mpeg\r\n"
                  f"Accept-Ranges: bytes\r\nContent-Length: {end - start + 1}\r\nCache-Control: no-cache\r\n"
                  + (f"Content-Range: bytes {start}-{end}/{size}\r\n" if partial else "") + "Connection: close\r\n\r\n").encode())
    if method != "HEAD":
        writer.write(data[start:end + 1])


async def send_file(writer, method, headers, path):
    """An episode as it is, with byte ranges so players can skip around in it."""
    size = os.path.getsize(path)
    start, end = 0, size - 1
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", headers.get("range", ""))
    if m and (m.group(1) or m.group(2)):
        if m.group(1):
            start = int(m.group(1))
            end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
        else:
            start = max(0, size - int(m.group(2)))
        if start > end:
            writer.write(f"HTTP/1.1 416 Range Not Satisfiable\r\nContent-Range: bytes */{size}\r\nConnection: close\r\n\r\n".encode())
            return
    partial = bool(m and (m.group(1) or m.group(2)))
    writer.write((f"HTTP/1.1 {'206 Partial Content' if partial else '200 OK'}\r\nContent-Type: audio/mpeg\r\n"
                  f"Accept-Ranges: bytes\r\nContent-Length: {end - start + 1}\r\nCache-Control: no-cache\r\n"
                  + (f"Content-Range: bytes {start}-{end}/{size}\r\n" if partial else "") + "Connection: close\r\n\r\n").encode())
    if method == "HEAD":
        return
    with open(path, "rb") as f:
        f.seek(start)
        left = end - start + 1
        while left > 0:
            chunk = await asyncio.to_thread(f.read, min(256 * 1024, left))
            if not chunk:
                break
            writer.write(chunk)
            left -= len(chunk)
            await writer.drain()


async def handle(reader, writer):
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 15)
    except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
        writer.close()
        return
    lines = head.decode("latin-1").split("\r\n")
    try:
        method, target, _ = lines[0].split(" ", 2)
    except ValueError:
        writer.close()
        return
    headers = {k.strip().lower(): v.strip() for k, _, v in (l.partition(":") for l in lines[1:] if l)}
    path = urllib.parse.unquote(urllib.parse.urlsplit(target).path)
    host = headers.get("host", f"localhost:{PORT}")
    if path in ("/", "/index.html", "/api/stations"):
        LAST_HOST["host"] = host   # (where the page is opened - webhooks' artwork links use it)
    body = b""
    if method == "POST":  # (a settings change: small JSON - a picture or your own code can be bigger)
        limit = (12 * 1048576 if path in ("/api/brand/logo", "/api/art/station", "/api/art/collection")
                 else 1048576 if path == "/api/custom" or path.startswith("/api/plugin/") else 65536)
        try:
            n = int(headers.get("content-length", "0"))
            if n > limit:
                msg = json.dumps({"error": f"that's too big ({limit // 1048576 or 1} MB at most)"})
                writer.write(f"HTTP/1.1 413 Payload Too Large\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n{msg}".encode())
                await writer.drain()
                writer.close()
                return
            body = await asyncio.wait_for(reader.readexactly(n), 60) if n else b""
        except (ValueError, asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError):
            writer.close()
            return

    def allowed():
        """Whether this request may change the radio: no password set, or the page sent the right one."""
        given = urllib.parse.unquote(headers.get("x-radio-password", ""))   # (sent URL-encoded: any characters work)
        return not ADMIN_PASSWORD or hmac.compare_digest(given.encode(), ADMIN_PASSWORD.encode())

    async def refused():
        await asyncio.sleep(1)   # (a wrong password: slowly, so it can't be guessed at speed)
        reply("401 Unauthorized", "application/json", json.dumps({"error": "password", "locked": True}))

    def reply(code, ctype, body):
        body = body.encode() if isinstance(body, str) else body
        cache = "public, max-age=86400" if path.startswith("/art/") and code.startswith("200") else "no-store"
        writer.write(f"HTTP/1.1 {code}\r\nContent-Type: {ctype}\r\nContent-Length: {len(body)}\r\n"
                     f"Cache-Control: {cache}\r\nConnection: close\r\n\r\n".encode())
        if method != "HEAD":
            writer.write(body)

    try:
        m = re.fullmatch(r"/listen/([a-z0-9-]+?)(?:\.mp3)?/?", path)
        ep = re.fullmatch(r"/episode/([a-z0-9-]+)/(\d+)\.mp3", path)
        if ep and ep.group(1) in LIB.stations and LIB.stations[ep.group(1)]["kind"] == "podcast" \
                and int(ep.group(2)) < len(LIB.stations[ep.group(1)]["songs"]):
            await send_file(writer, method, headers, LIB.stations[ep.group(1)]["songs"][int(ep.group(2))]["path"])
        elif m and m.group(1) in LIB.stations and LIB.stations[m.group(1)]["kind"] != "podcast":
            s = m.group(1)
            st = LIB.stations[s]
            icy = headers.get("icy-metadata") == "1"
            writer.write(("HTTP/1.0 200 OK\r\nContent-Type: audio/mpeg\r\nCache-Control: no-cache, no-store\r\n"
                          f"icy-name: {st['name']} ({st['game']})\r\nicy-genre: {brand()['name'].replace(chr(13), '').replace(chr(10), '')}\r\n"
                          + ("icy-metaint: 16000\r\n" if icy else "") + "\r\n").encode())
            await writer.drain()
            if method != "HEAD":
                q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(target).query).items()}
                peer = (writer.get_extra_info("peername") or ("",))[0]
                delay, why = delay_arg(q), re.sub(r"[^\w .:-]", "", q.get("why", ""))
                at = resume_for(q.get("t", ""))
                if at is not None:   # (the paused player asking again: on from the moment it paused at)
                    delay, why = min(MAX_DELAY, max(0.0, time.time() - at)), (why + " resumed").strip()
                await stream(writer, s, icy, why, who_listens(headers, q, peer), delay, re.sub(r"[^\w-]", "", q.get("page", ""))[:40],
                             q.get("t", "")[:40])
        elif path in ("/", "/index.html"):
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "index.html"), "rb") as f:
                page = f.read().decode("utf-8")
            if not re.search(r"(^|&)safe=1(&|$)", urllib.parse.urlsplit(target).query):   # (?safe=1: no plugins)
                head, tail, info = page_plugins()
                page = page.replace("</head>", "".join(head) + "</head>", 1)
                i = page.rfind("</body>")
                info_js = json.dumps(info).replace("</", "<\\/")
                page = page[:i] + f"<script>wavelength._installed({info_js});</script>" + "".join(tail) + page[i:]
            reply("200 OK", "text/html; charset=utf-8", page)
        elif (mp := re.fullmatch(r"/plugins/([a-z0-9][a-z0-9-]{0,39})/(.+)", path)):   # (a page plugin's files)
            base = os.path.join(PLUGINS_DIR, mp.group(1))
            if PLUGSTATE["enabled"].get(mp.group(1)) and plugin_file_ok(base, mp.group(2)):
                ext = mp.group(2).rsplit(".", 1)[-1].lower()
                with open(os.path.join(base, mp.group(2)), "rb") as fh:
                    reply("200 OK", {"js": "text/javascript; charset=utf-8", "css": "text/css; charset=utf-8", "json": "application/json",
                                     "png": "image/png", "jpg": "image/jpeg", "svg": "image/svg+xml", "webp": "image/webp",
                                     "woff2": "font/woff2", "html": "text/html; charset=utf-8", "mp3": "audio/mpeg"}.get(ext, "application/octet-stream"), fh.read())
            else:
                reply("404 Not Found", "text/plain", "not found")
        elif path in ("/apple-touch-icon.png", "/icon-192.png", "/icon-512.png"):   # (the Home Screen app's icon)
            with open(icon_file(path[1:]), "rb") as f:
                reply("200 OK", "image/png", f.read())
        elif path == "/manifest.webmanifest":   # (Add to Home Screen: opens full screen, with the radio's name)
            reply("200 OK", "application/manifest+json", json.dumps({
                "name": brand()["name"], "short_name": brand()["name"][:12], "start_url": "/", "scope": "/", "display": "standalone",
                "background_color": "#000000", "theme_color": "#000000",
                "icons": [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
                          {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
                          {"src": "/apple-touch-icon.png", "sizes": "180x180", "type": "image/png"}]}))
        elif (m5 := re.fullmatch(r"/art/thumb/(96|128|192|256|384|512)/(song|station|game|host)/([A-Za-z0-9._-]+\.(?:jpg|png|webp))", path)):
            # (the lock screen's / Control Centre's smaller artwork: made once with ffmpeg, kept in CACHE/art/thumbs)
            src = os.path.join({"song": ART_SONGS, "station": ART_STATIONS, "game": ART_GAMES, "host": ART_HOSTS}[m5.group(2)], m5.group(3))
            if os.path.isfile(src):
                ext = "png" if m5.group(3).endswith((".png", ".webp")) else "jpg"
                out = os.path.join(CACHE, "art", "thumbs", m5.group(1), f"{m5.group(2)}-{os.path.splitext(m5.group(3))[0]}.{ext}")
                if not os.path.exists(out):
                    os.makedirs(os.path.dirname(out), exist_ok=True)
                    px = m5.group(1)
                    await asyncio.to_thread(subprocess.run, ["ffmpeg", "-v", "error", "-y", "-i", src, "-vf",
                                            f"scale={px}:{px}:force_original_aspect_ratio=decrease", out + "." + ext],
                                            capture_output=True)
                    if os.path.exists(out + "." + ext):
                        replace_file(out + "." + ext, out)
                if os.path.exists(out):
                    with open(out, "rb") as fh:
                        reply("200 OK", "image/png" if ext == "png" else "image/jpeg", fh.read())
                else:
                    reply("404 Not Found", "text/plain", "no")
            else:
                reply("404 Not Found", "text/plain", "no")
        elif path == "/api/stations":
            # (only stations whose timeline is worked out up to now - the rest are still being worked out in the
            # background and turn up in a later call; the page asks again every 2 s while any are missing)
            sch, now = schedules(), time.time()
            show_all = "all=1" in urllib.parse.urlsplit(target).query   # (the editor: hidden stations too)
            ready = [s for s in LIB.stations if sch[s].ready(now) and (show_all or not is_hidden(s, LIB.stations[s]))]
            cur_job = JOBS["current"]   # (the gear spins on the page while a job runs)
            reply("200 OK", "application/json", json.dumps({"server_time": now, "job": cur_job["label"] if cur_job else None,
                                                            "pending": len(LIB.stations) - len(ready),
                                                            "prefs": PREFS, "jobs": jobs_view(),
                                                            "version": {"boot": BOOT, "gen": GEN["n"], "page": PAGE, "app": VERSION},
                                                            "locked": bool(ADMIN_PASSWORD), "brand": brand(),
                                                            "reading": bool(LIB.scanning and not LIB.stations),
                                                            "stations": [station_summary(s, host) for s in ready]}))
        elif method == "POST" and ADMIN_PASSWORD and not allowed() and (
                path in ("/api/prefs", "/api/rebuild", "/api/scan", "/api/meta", "/api/jobs/cancel", "/api/lastfm", "/api/unlock",
                         "/api/brand/logo", "/api/overrides", "/api/art/station", "/api/art/collection", "/api/library/config",
                         "/api/custom", "/api/webhooks", "/api/webhooks/test", "/api/restart", "/api/overlaps/mark", "/api/events")
                or path.startswith(("/preview/", "/api/plugins/", "/api/plugin/"))):
            await refused()   # (settings, jobs, the Last.fm key, review marks: only with the password, when one is set)
        elif path == "/api/brand/logo" and method == "POST":   # (Settings: a new logo - {"image": data URL} - or {"reset": true})
            try:
                d = json.loads(body or b"{}")
                if d.get("reset"):
                    shutil.rmtree(BRAND_DIR, ignore_errors=True)
                else:
                    m = re.match(r"data:image/[a-z0-9.+-]+;base64,(.+)$", str(d.get("image") or ""), re.S)
                    if not m:
                        raise ValueError("send a picture")
                    data = base64.b64decode(m.group(1))
                    if len(data) > 8 * 1024 * 1024:
                        raise ValueError("that picture is too big (8 MB at most)")
                    await asyncio.to_thread(save_logo, data)
                reply("200 OK", "application/json", json.dumps(brand()))
            except (ValueError, binascii.Error) as e:
                reply("400 Bad Request", "application/json", json.dumps({"error": str(e)}))
        elif path == "/api/browse":   # (the editor's folder picker - only inside the music folder / MEDIA_ROOTS)
            if ADMIN_PASSWORD and not allowed():
                await refused()
            else:
                try:
                    q = urllib.parse.parse_qs(urllib.parse.urlsplit(target).query)
                    reply("200 OK", "application/json", json.dumps(await asyncio.to_thread(browse, q.get("path", [""])[0], q.get("files", [""])[0] == "1")))
                except (ValueError, OSError) as e:
                    reply("400 Bad Request", "application/json", json.dumps({"error": str(e)}))
        elif path == "/api/library/config" and method == "POST":   # (Music folders, hand-made stations: then a scan)
            try:
                update_libcfg(json.loads(body or b"{}"))
                j = enqueue("scan")
                reply("200 OK", "application/json", json.dumps({"ok": True, "job": j["label"]}))
            except ValueError as e:
                reply("400 Bad Request", "application/json", json.dumps({"error": str(e)}))
        elif path in ("/custom.css", "/custom.js"):   # (your own CSS / JavaScript - Settings -> Advanced)
            kind = path.rsplit(".", 1)[1]
            reply("200 OK", "text/css; charset=utf-8" if kind == "css" else "text/javascript; charset=utf-8", custom_code(kind))
        elif path == "/api/custom" and method == "POST":
            try:
                d = json.loads(body or b"{}")
                for kind in ("css", "js"):
                    if isinstance(d.get(kind), str):
                        save_custom_code(kind, d[kind])
                reply("200 OK", "application/json", json.dumps({"ok": True}))
            except ValueError as e:
                reply("400 Bad Request", "application/json", json.dumps({"error": str(e)}))
        elif path == "/api/custom":
            if ADMIN_PASSWORD and not allowed():
                await refused()
            else:
                reply("200 OK", "application/json", json.dumps({"css": custom_code("css"), "js": custom_code("js")}))
        elif path == "/review/overlaps":   # (every DJ intro / outro going over its song, to hear and veto)
            reply("200 OK", "text/html; charset=utf-8", OVL_PAGE.replace("__NAME__", html.escape(brand()["name"])))
        elif path == "/api/overlaps":
            rows = await asyncio.to_thread(ovl_rows)
            reply("200 OK", "application/json", json.dumps({"rows": rows, "on": PREFS.get("dj_over") is not False,
                                                            "cap": ovl_cap(), "like": brand()["words"].get("like-all", "like a real radio station"), "selftest": OVL.get("selftest"), "busy": bool(JOBS["current"] and JOBS["current"]["kind"] == "overlaps")}))
        elif (mo := re.fullmatch(r"/api/overlaps/([0-9a-f]{12})\.mp3", path)):
            try:
                pk = (mo.group(1), "as=now" in urllib.parse.urlsplit(target).query)
                if pk not in _PREV:
                    if len(_PREV) > 12:
                        _PREV.pop(next(iter(_PREV)))
                    _PREV[pk] = await asyncio.to_thread(ovl_preview, *pk)
                await send_bytes(writer, method, headers, _PREV[pk])
            except Exception as e:
                reply("404 Not Found", "text/plain", f"couldn't make it: {e}")
        elif path == "/api/overlaps/mark" and method == "POST":
            try:
                d = json.loads(body or b"{}")
                if d.get("id") not in _OVL_IDS:
                    await asyncio.to_thread(ovl_rows)
                s_, clip_, _, _ = _OVL_IDS[d["id"]]
                rk = rel_key(clip_["path"])
                was = OVL_MARKS.get(rk)
                if d.get("mark") in ("good", "veto", "force"):
                    OVL_MARKS[rk] = d["mark"]
                else:
                    OVL_MARKS.pop(rk, None)
                save_ovl()
                _PREV.clear()
                if was != OVL_MARKS.get(rk) and {was, OVL_MARKS.get(rk)} & {"veto", "force"}:
                    ovl_soon()   # (a veto changes that station's timetable - a little after the last one)
                reply("200 OK", "application/json", json.dumps({"ok": True}))
            except (ValueError, KeyError, TypeError) as e:
                reply("400 Bad Request", "application/json", json.dumps({"error": str(e)}))
        elif path == "/api/events" and method == "POST":   # (the library editor's Set times)
            try:
                items = (json.loads(body or b"{}") or {}).get("events")
                reply("200 OK", "application/json", json.dumps({"events": await asyncio.to_thread(save_events, items)}))
            except (ValueError, TypeError, AttributeError) as e:
                reply("400 Bad Request", "application/json", json.dumps({"error": str(e)}))
        elif path == "/api/events":
            reply("200 OK", "application/json", json.dumps({"events": EVENTS["list"], "tz": TZ.key,
                                                            "stations": [{"id": s, "name": shown_name(s, st), "collection": shown_game(st["game"])}
                                                                         for s, st in live_stations()]}))
        elif path == "/api/plugins":   # (Settings -> Plugins: what's installed)
            reply("200 OK", "application/json", json.dumps(plugins_view()))
        elif path == "/api/plugins/available":   # (what the sources offer; ?refresh=1 asks them again)
            data = await asyncio.to_thread(fetch_sources, "refresh=1" in urllib.parse.urlsplit(target).query)
            reply("200 OK", "application/json", json.dumps({"sources": data}))
        elif path.startswith("/api/plugins/") and method == "POST":
            try:
                d = json.loads(body or b"{}")
                act = path.rsplit("/", 1)[1]
                if act == "install":
                    man = await asyncio.to_thread(install_plugin, str(d.get("source") or ""), str(d.get("id") or ""))
                    msg = f"{man['name']} {man['version']} installed"
                elif act == "uninstall":
                    await asyncio.to_thread(uninstall_plugin, str(d.get("id") or ""))
                    msg = "Removed"
                elif act == "enable":
                    if str(d.get("id")) not in installed_plugins():
                        raise ValueError("no such plugin")
                    PLUGSTATE["enabled"][str(d["id"])] = bool(d.get("enabled"))
                    save_plugin_state()
                    ovl_soon()   # (a plugin's defaults can change the DJ-over plans)
                    msg = "On" if d.get("enabled") else "Off"
                elif act == "settings":
                    save_plugin_settings(str(d.get("id") or ""), d.get("values") or {})
                    msg = "Saved"
                elif act == "sources":
                    srcs = [str(x).strip() for x in d.get("sources") or [] if str(x).strip()][:20]
                    bad = [x for x in srcs if not re.match(r"https?://[^\s/]+", x)]
                    if bad:
                        raise ValueError(f"{bad[0]} isn't a web address (http:// or https://)")
                    PLUGSTATE["sources"] = list(dict.fromkeys(srcs))
                    save_plugin_state()
                    _SOURCES["data"] = None
                    msg = "Saved"
                else:
                    raise ValueError("unknown action")
                reply("200 OK", "application/json", json.dumps({"ok": True, "msg": msg, **plugins_view()}))
            except urllib.error.URLError as e:
                reply("502 Bad Gateway", "application/json", json.dumps({"error": f"couldn't download it: {getattr(e, 'reason', e)}"}))
            except (ValueError, OSError, AttributeError, KeyError, TypeError) as e:
                reply("400 Bad Request", "application/json", json.dumps({"error": str(e)}))
        elif path == "/api/restart" and method == "POST":
            reply("200 OK", "application/json", json.dumps({"ok": True}))
            await writer.drain()
            asyncio.get_running_loop().call_later(0.5, restart_radio)
        elif (mr := re.fullmatch(r"/api/plugin/([a-z0-9][a-z0-9-]{0,39})(/.*)?", path)):   # (a server plugin's own routes)
            fn = ROUTES.get((mr.group(1), "GET" if method == "HEAD" else method, "/" + (mr.group(2) or "").strip("/")))
            if not fn or not PLUGSTATE["enabled"].get(mr.group(1)):
                reply("404 Not Found", "application/json", json.dumps({"error": "not found"}))
            else:
                try:
                    js = json.loads(body) if body else None
                except ValueError:
                    js = None
                req = {"method": method, "path": mr.group(2) or "/", "headers": headers, "body": body, "json": js,
                       "query": {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(target).query).items()}}
                try:
                    res = await asyncio.to_thread(fn, req)
                    code, ctype = 200, None
                    if isinstance(res, tuple):
                        code, ctype, res = res
                    if isinstance(res, (dict, list)) or res is None:
                        ctype, res = ctype or "application/json", json.dumps(res)
                    elif isinstance(res, str):
                        ctype = ctype or "text/plain; charset=utf-8"
                    reply(f"{int(code)} {'OK' if int(code) < 400 else 'Error'}", ctype or "application/octet-stream", res)
                except Exception as e:
                    log(f"plugin {mr.group(1)}: {path} - {type(e).__name__}: {e}")
                    reply("500 Internal Server Error", "application/json", json.dumps({"error": f"{type(e).__name__}: {e}"}))
        elif path == "/api/webhooks/test" and method == "POST":
            try:
                hid = json.loads(body or b"{}").get("id")
            except ValueError:
                hid = None
            h = next((x for x in HOOKS if x["id"] == hid), None)
            if not h:
                reply("404 Not Found", "application/json", json.dumps({"error": "no such webhook"}))
            else:
                ok, detail = await asyncio.to_thread(deliver, h, "test", {"text": f"a test from {brand()['name']} - webhooks work"})
                reply("200 OK", "application/json", json.dumps({"ok": ok, "detail": detail}))
        elif path == "/api/webhooks" and method == "POST":
            try:
                reply("200 OK", "application/json", json.dumps({"hooks": save_hooks(json.loads(body or b"{}").get("hooks"))}))
            except (ValueError, AttributeError) as e:
                reply("400 Bad Request", "application/json", json.dumps({"error": str(e)}))
        elif path == "/api/webhooks":   # (the addresses can hold secrets - a Discord one does: only with the password, if set)
            if ADMIN_PASSWORD and not allowed():
                await refused()
            else:
                reply("200 OK", "application/json", json.dumps({"hooks": HOOKS, "events": HOOK_EVENTS}))
        elif path == "/api/library":   # (the library editor: every station and collection, with what's been changed)
            reply("200 OK", "application/json", json.dumps(library_view(host)))
        elif (m6 := re.fullmatch(r"/art/custom/(station|collection)/([a-z0-9-]+\.png)", path)):
            f = os.path.join(ART_CUSTOM[m6.group(1)], m6.group(2))
            if os.path.isfile(f):
                with open(f, "rb") as fh:
                    reply("200 OK", "image/png", fh.read())
            else:
                reply("404 Not Found", "text/plain", "not found")
        elif (m6 := re.fullmatch(r"/api/art/(station|collection)", path)) and method == "POST":
            # (the editor: a logo for a station / collection - {"id" or "collection", "image": data URL} or "reset")
            try:
                d = json.loads(body or b"{}")
                kind = m6.group(1)
                key = d.get("id") if kind == "station" else d.get("collection")
                if kind == "station" and key not in LIB.stations:
                    raise ValueError("no such station")
                if kind == "collection" and key not in {st["game"] for st in LIB.stations.values()}:
                    raise ValueError("no such collection")
                if d.get("reset"):
                    with contextlib.suppress(OSError):
                        os.remove(os.path.join(ART_CUSTOM[kind], f"{slug(key) if kind == 'collection' else key}.png"))
                    _ART["t"] = 0
                else:
                    m = re.match(r"data:image/[a-z0-9.+-]+;base64,(.+)$", str(d.get("image") or ""), re.S)
                    if not m:
                        raise ValueError("send a picture")
                    data = base64.b64decode(m.group(1))
                    if len(data) > 8 * 1024 * 1024:
                        raise ValueError("that picture is too big (8 MB at most)")
                    await asyncio.to_thread(save_custom_art, kind, key, data)
                st = LIB.stations.get(key) if kind == "station" else None
                reply("200 OK", "application/json", json.dumps({"ok": True, "art": station_art(st) if st else game_logo(key)}))
            except (ValueError, binascii.Error) as e:
                reply("400 Bad Request", "application/json", json.dumps({"error": str(e)}))
        elif path == "/api/overrides" and method == "POST":   # (the library editor's changes)
            try:
                reply("200 OK", "application/json", json.dumps(update_overrides(json.loads(body or b"{}"))))
            except (ValueError, AttributeError):
                reply("400 Bad Request", "text/plain", "changes as JSON, please")
        elif path == "/api/overrides":
            reply("200 OK", "application/json", json.dumps(OVERRIDES))
        elif path == "/api/unlock" and method == "POST":   # (the page checking a password - right, if it got here)
            reply("200 OK", "application/json", json.dumps({"ok": True}))
        elif path == "/api/prefs" and method == "POST":
            try:
                d = json.loads(body or b"{}")
            except ValueError:
                d = None
            if isinstance(d, dict):
                before = current_mix()
                reply("200 OK", "application/json", json.dumps(update_prefs(d)))
                if current_mix() != before:   # (Station mix applied: those stations only, through the queue)
                    stale_mix()
            else:
                reply("400 Bad Request", "text/plain", "settings as JSON, please")
        elif path == "/api/prefs":
            reply("200 OK", "application/json", json.dumps(PREFS))
        elif path == "/api/health":   # (Docker's / a NAS's health check: answers as soon as the server runs)
            sch, now = schedules(), time.time()
            reply("200 OK", "application/json", json.dumps({
                "ok": True, "version": VERSION, "stations": len(LIB.stations),
                "ready": sum(1 for x in LIB.stations if x in sch and sch[x].ready(now)),
                "listeners": sum(LISTENERS.values()), "job": JOBS["current"]["label"] if JOBS["current"] else None}))
        elif path == "/api/report" and method == "POST":
            # ("Report a problem" on the page: the moment, the device, the station and the player's last events go
            # in the log and in cache/reports.jsonl - so "it stuttered in the car" can be found and looked at)
            try:
                d = json.loads(body or b"{}")
                assert isinstance(d, dict)
            except (ValueError, AssertionError):
                d = {}
            peer = (writer.get_extra_info("peername") or ("",))[0]
            q = {"app": "1" if d.get("app") else "", "vis": "visible"}
            when = datetime.datetime.now(TZ)
            rec = {"at": when.isoformat(timespec="seconds"), "who": who_listens(headers, q, peer),
                   "station": str(d.get("station") or "")[:60], "note": str(d.get("note") or "")[:500],
                   "player": d.get("player") if isinstance(d.get("player"), dict) else {},
                   "events": [str(e)[:120] for e in (d.get("events") or [])][-40:]}
            with open(os.path.join(CACHE, "reports.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")
            log(f"PROBLEM REPORTED - {rec['who']} - station {rec['station'] or '-'}" + (f" - \"{rec['note']}\"" if rec["note"] else ""))
            notify("report", {"station": rec["station"], "who": rec["who"], "note": rec["note"]})
            for e in rec["events"][-12:]:
                log(f"    {e}")
            reply("200 OK", "application/json", json.dumps({"ok": True, "at": when.strftime("%-I:%M %p, %a %b %-d")}))
        elif path.startswith("/preview") and not os.path.isdir(PREVIEW):
            # (the listening pages are a maintainer's tool for checking cut-up clips - made by the tools that fill
            #  cache/preview; without that folder there are none, so they don't exist)
            reply("404 Not Found", "text/plain", "not found")
        elif path in ("/preview", "/preview/"):   # (the list of listening pages)
            reply("200 OK", "text/html; charset=utf-8", preview_index())
        elif m3 := re.fullmatch(r"/preview/([a-z0-9-]+)/?", path):   # (a private listening page - only by its link)
            d = os.path.join(PREVIEW, m3.group(1))
            if os.path.isdir(d):
                reply("200 OK", "text/html; charset=utf-8", preview_page(m3.group(1), d))
            else:
                reply("404 Not Found", "text/plain", "not found")
        elif (m3 := re.fullmatch(r"/preview/([a-z0-9-]+)/note", path)) and method == "POST":
            d = os.path.join(PREVIEW, m3.group(1))
            try:
                note = json.loads(body or b"{}")
                files = set(os.listdir(d))
                if note.get("file") in files and note.get("verdict") in ("good", "cut", "two", "other", ""):
                    notes = preview_notes(d)
                    notes[note["file"]] = note["verdict"]
                    with open(os.path.join(d, "notes.json.tmp"), "w") as f:
                        json.dump(notes, f, indent=1)
                    replace_file(os.path.join(d, "notes.json.tmp"), os.path.join(d, "notes.json"))
                reply("200 OK", "application/json", json.dumps(preview_notes(d)))
            except (OSError, ValueError, AttributeError):
                reply("400 Bad Request", "text/plain", "no")
        elif (m3 := re.fullmatch(r"/preview/([a-z0-9-]+)/([^/]+\.mp3)", path)) and \
                os.path.isfile(os.path.join(PREVIEW, m3.group(1), m3.group(2))):
            await send_file(writer, method, headers, os.path.join(PREVIEW, m3.group(1), m3.group(2)))
        elif path in ("/api/rebuild", "/api/scan", "/api/meta") and method == "POST":   # (Settings: Rebuild / Scan / Look up - queued)
            enqueue({"/api/rebuild": "rebuild", "/api/scan": "scan", "/api/meta": "meta"}[path])
            reply("200 OK", "application/json", json.dumps(jobs_view()))
        elif path == "/api/jobs/cancel" and method == "POST":
            try:
                cancel_job(int(json.loads(body or b"{}").get("id")))
            except (ValueError, TypeError, AttributeError):
                pass
            reply("200 OK", "application/json", json.dumps(jobs_view()))
        elif path in ("/api/jobs", "/api/rebuild", "/api/scan"):
            reply("200 OK", "application/json", json.dumps(jobs_view()))
        elif re.fullmatch(r"/api/podcast/[a-z0-9-]+", path) and LIB.stations.get(path.rsplit("/", 1)[1], {}).get("kind") == "podcast":
            s = path.rsplit("/", 1)[1]
            reply("200 OK", "application/json", json.dumps(dict(station_summary(s, host), list=episodes(s))))
        elif path == "/api/lastfm":   # (Settings: the Last.fm key - GET says whether one is set, POST saves / removes one)
            if method == "POST":
                try:
                    key = json.loads(body or b"{}").get("key", "")
                except (ValueError, AttributeError):
                    key = None
                d = await asyncio.to_thread(lastfm_save, key) if isinstance(key, str) else dict(lastfm_status(), ok=False, error="no key sent")
            else:
                d = lastfm_status()
            reply("200 OK", "application/json", json.dumps(d))
        elif path == "/api/lyrics":   # (Now Playing's lyrics for the song on air - LRCLIB)
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(target).query)
            try:
                ln = float((q.get("length") or ["0"])[0] or 0)
                d = await asyncio.to_thread(LYRICS.get, (q.get("artist") or [""])[0][:200], (q.get("title") or [""])[0][:200], None, ln or None)
                d = {k: d.get(k) for k in ("synced", "plain", "duration")}
            except Exception as e:
                d = {"synced": None, "plain": None, "error": str(e)[:120]}
            reply("200 OK", "application/json", json.dumps(d))
        elif path == "/api/extra":   # (Now Playing's Last.fm extras for the song on air)
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(target).query)
            try:
                d = await asyncio.to_thread(song_extra, (q.get("artist") or [""])[0][:200], (q.get("title") or [""])[0][:200])
            except Exception as e:
                d = {"enabled": bool(lastfm_key()), "error": str(e)[:120]}
            reply("200 OK", "application/json", json.dumps(d))
        elif re.fullmatch(r"/api/bio/[a-z0-9-]+", path) and path.rsplit("/", 1)[1] in LIB.stations:
            reply("200 OK", "application/json", json.dumps(await asyncio.to_thread(station_bio, path.rsplit("/", 1)[1])))
        elif (m4 := re.fullmatch(r"/art/host/([0-9a-f]{16}\.jpg)", path)) and os.path.isfile(os.path.join(ART_HOSTS, m4.group(1))):
            with open(os.path.join(ART_HOSTS, m4.group(1)), "rb") as fh:   # (a photo - not send_file, which is for audio)
                reply("200 OK", "image/jpeg", fh.read())
        elif path == "/api/paused" and method == "POST":   # (a live station paused: {sid, at} - see RESUME)
            with contextlib.suppress(ValueError, TypeError, AttributeError):
                d = json.loads(body or b"{}")
                sid, at = str(d.get("sid", ""))[:40], float(d.get("at"))
                if sid and time.time() - MAX_DELAY < at <= time.time() + 5:
                    RESUME[sid] = {"at": at}
                    while len(RESUME) > 2000:
                        RESUME.pop(next(iter(RESUME)))
                    if d.get("slug") in LIB.stations:
                        asyncio.get_running_loop().run_in_executor(None, warm_at, d["slug"], at)
            reply("204 No Content", "text/plain", b"")
        elif re.fullmatch(r"/api/station/[a-z0-9-]+", path) and path.rsplit("/", 1)[1] in LIB.stations \
                and LIB.stations[path.rsplit("/", 1)[1]]["kind"] != "podcast":
            q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(target).query).items()}
            d = await asyncio.to_thread(station_detail, path.rsplit("/", 1)[1], host, delay_arg(q))  # (may need working out)
            if d.get("delay"):   # (paused, or behind live: keep that spot's audio ready in memory)
                asyncio.get_running_loop().run_in_executor(None, warm_at, path.rsplit("/", 1)[1], time.time() - d["delay"])
            reply("200 OK", "application/json", json.dumps(d))
        elif m2 := re.fullmatch(r"/art/station/([a-z0-9-]+)\.(jpg|png|webp|svg)", path):
            st = LIB.stations.get(m2.group(1))
            f = os.path.join(ART_STATIONS, f"{m2.group(1)}.{m2.group(2)}")
            if m2.group(2) == "svg" and st:
                reply("200 OK", "image/svg+xml", tile_svg(dict(st, name=shown_name(st["slug"], st))))
            elif st and os.path.exists(f):
                with open(f, "rb") as fh:
                    reply("200 OK", {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}[m2.group(2)], fh.read())
            else:
                reply("404 Not Found", "text/plain", "not found")
        elif m2 := re.fullmatch(r"/art/game/([a-z0-9-]+)\.png", path):
            f = os.path.join(ART_GAMES, f"{m2.group(1)}.png")
            if os.path.exists(f):
                with open(f, "rb") as fh:
                    reply("200 OK", "image/png", fh.read())
            else:
                reply("404 Not Found", "text/plain", "not found")
        elif m2 := re.fullmatch(r"/art/song/([0-9a-f]{16}\.jpg)", path):
            f = os.path.join(ART_SONGS, m2.group(1))
            if os.path.exists(f):
                with open(f, "rb") as fh:
                    reply("200 OK", "image/jpeg", fh.read())
            else:
                reply("404 Not Found", "text/plain", "not found")
        elif path == "/stations.m3u":   # (every live station - for VLC, radio apps, and Jellyfin / Emby's Live TV)
            reply("200 OK", "audio/x-mpegurl", stations_m3u(host))
        elif path == "/guide.xml":   # (what's on each station, as an XMLTV guide - Jellyfin / Emby's TV guide)
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(target).query)
            try:
                hours = max(1, min(48, int((q.get("hours") or ["24"])[0])))
            except ValueError:
                hours = 24
            reply("200 OK", "application/xml; charset=utf-8", await asyncio.to_thread(guide_xml, host, hours))
        else:
            reply("404 Not Found", "text/plain", "not found")
        await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        writer.close()


async def index_long(lib):
    """The frame index of each long file (a whole broadcast) made ahead, so tuning in doesn't wait for it."""
    seen = set()
    for st in list(lib.stations.values()):
        if st["kind"] == "podcast":
            continue
        for x in st["songs"]:
            if x["dur"] <= 1200:
                continue
            p = await asyncio.to_thread(playable_path, st, x)
            if p and p not in seen:
                seen.add(p)
                try:
                    await asyncio.to_thread(frame_index, p)
                except Exception as e:
                    log("couldn't index", p, str(e)[:100])
    with _FRAMES_LOCK:  # (only kept on disk: memory is for what's playing)
        _FRAMES.clear()


async def prepare():
    await asyncio.to_thread(compute_palettes)   # (new station logos' colours)
    await convert_all(LIB)
    await measure_all(LIB)
    await index_long(LIB)


async def rescan_loop():
    while True:   # (each night at SCAN_AT - a quiet time - not every 6 hours)
        now = datetime.datetime.now(TZ)
        nxt = now.replace(hour=SCAN_AT, minute=0, second=0, microsecond=0)
        if nxt <= now:
            nxt += datetime.timedelta(days=1)
        await asyncio.sleep((nxt - now).total_seconds())
        if PREFS.get("nightly_scan"):   # (only when it's switched on in Settings - off unless chosen, 2026-12-03)
            enqueue("nightly")


# ---- the job queue (Settings): Rebuild, Scan, the Station mix's Apply, the nightly and start-up scans - one at a
# time, in order, by one worker. A waiting job can be taken off; a running one stops at its next station and
# throws away what it had worked out, so every station keeps the timetable it has.
class JobCancelled(Exception):
    pass


JOB_LABELS = {"rebuild": "Rebuild schedules", "scan": "Scan for new files", "mix": "Apply station mix",
              "nightly": "Nightly scan", "startup": "Start-up scan", "meta": "Look up song info",
              "overlaps": "Get the DJ over the music ready"}
SCANS = {"scan", "nightly", "startup"}
JOBS = {"current": None, "queue": [], "last": None, "seq": 0}
_JOBS_LOCK = threading.Lock()
_JOBS_WAKE = threading.Event()
LOOP = None   # (the server's event loop - for the work after a scan)


def enqueue(kind):
    """Add a job - unless the same kind is already waiting (a second Scan while one waits adds nothing)."""
    with _JOBS_LOCK:
        for j in JOBS["queue"]:
            if j["kind"] == kind or (kind in SCANS and j["kind"] in SCANS):
                return j
        JOBS["seq"] += 1
        j = {"id": JOBS["seq"], "kind": kind, "label": JOB_LABELS[kind], "phase": "waiting", "done": 0, "total": 0,
             "added": time.time(), "started": 0, "cancel": False}
        JOBS["queue"].append(j)
    _JOBS_WAKE.set()
    return j


def cancel_job(jid):
    with _JOBS_LOCK:
        JOBS["queue"] = [j for j in JOBS["queue"] if j["id"] != jid]
        cur = JOBS["current"]
        if cur and cur["id"] == jid:
            cur["cancel"] = True
            cur["phase"] = "cancelling"


def jobs_view():
    def pub(j):
        return j and {k: j[k] for k in ("id", "kind", "label", "phase", "done", "total", "added", "started")}
    with _JOBS_LOCK:
        return {"current": pub(JOBS["current"]), "queue": [pub(j) for j in JOBS["queue"]], "last": JOBS["last"]}


def checkpoint(j):
    if j["cancel"]:
        raise JobCancelled()


def job_worker():
    while True:
        _JOBS_WAKE.wait()
        with _JOBS_LOCK:
            if not JOBS["queue"]:
                _JOBS_WAKE.clear()
                continue
            j = JOBS["queue"].pop(0)
            JOBS["current"] = j
            j.update(started=time.time(), phase="starting")
        outcome = "done"
        try:
            RUNNERS[j["kind"]](j)
        except JobCancelled:
            outcome = "cancelled"
            log(f"{j['label']}: cancelled - nothing changed")
        except Exception as e:
            outcome = "failed"
            log(f"{j['label']}: failed - {type(e).__name__}: {e}")
        finally:
            with _JOBS_LOCK:
                JOBS["current"] = None
                JOBS["last"] = {"label": j["label"], "outcome": outcome, "finished": time.time(), "stations": len(LIB.stations)}
        if outcome == "done" and j["kind"] in SCANS and LOOP:
            asyncio.run_coroutine_threadsafe(prepare(), LOOP)   # (new files: converted / measured)
        if outcome == "done" and j["kind"] in ("scan", "nightly") and INFO.todo():
            enqueue("meta")   # (new songs: their info, lyrics and side files)
        stale_mix()   # (the Station mix was changed meanwhile: its stations, once more)


def stale_mix():
    """Stations that mix station audio between songs, made with another mix than the one set: an Apply job."""
    if any(sch.st["kind"] == "gta" and sch.mix != current_mix() for sch in list(SCHED.values())):
        enqueue("mix")


def reschedule(j, which=None, from_scratch=False, why="schedules rebuilt"):
    """New timetables from the station list as it is - the NAS isn't read (Rebuild, and the Station mix's Apply).
    which(st) picks the stations (all if None); they play on their old timetables until all the new ones are
    ready, then switch over together."""
    stations = dict(LIB.stations)
    todo = {s: st for s, st in stations.items() if st["kind"] != "podcast" and (which is None or which(st))}
    j.update(phase="scheduling", done=0, total=len(todo))
    fresh = {}
    for s, st in todo.items():
        checkpoint(j)
        sch = Schedule(st, use_saved=not from_scratch)
        sch.at(time.time() + 3600)
        fresh[s] = sch
        j["done"] += 1
    checkpoint(j)
    for sch in fresh.values():
        sch.save()
    SCHED.update(fresh)
    GEN["n"] += 1
    log(f"{why}: {len(fresh)} stations")


def rescan_and_warm(j):
    """Read the library on the NAS again; changed stations' timetables are worked out here (in the background) and
    only then put in use - so no page or stream waits."""
    j.update(phase="reading")
    old = dict(SCHED)
    found = LIB.scan(apply=False, check=lambda: checkpoint(j))
    fresh = {s: Schedule(st) for s, st in found.items()}
    # (only stations whose files changed have anything to work out - the rest load their saved timetables)
    changed = [s for s, sch in fresh.items() if s not in old or old[s].sig != sch.sig]
    live = [sch for sch in fresh.values() if sch.st["kind"] != "podcast"]
    j.update(phase="scheduling", done=0, total=len(live))
    for sch in live:
        checkpoint(j)
        sch.at(time.time() + 3600)
        j["done"] += 1
    checkpoint(j)
    for sch in live:
        sch.save()
    LIB.stations = found          # (both switch over together, ready)
    SCHED.clear()
    SCHED.update(fresh)
    GEN["n"] += 1                 # (pages playing a station reconnect to it, on the new schedule)
    BAD.clear()                   # (a file that failed may be back - or is gone from the timetables now)
    enqueue("overlaps")           # (new intros / outros measured; lyrics found since looked at)
    log(f"library read: " + (f"{len(changed)} stations changed ({sum(1 for s in fresh if s not in old)} new)" if old
                             else f"{len(fresh)} stations (first read)"))


def meta_job(j):
    """Settings' "Look up song info": every song's info, lyrics and original year - each asked of a service only if
    neither the radio nor the song's side files already know it - then the side files written next to the songs."""
    INFO.busy = True
    try:
        songs = INFO.songs()
        def step(phase, items, work, gap=0.0):
            j.update(phase=phase, done=0, total=len(items))
            for n, item in enumerate(items, 1):
                checkpoint(j)
                try:
                    work(item)
                except JobCancelled:
                    raise
                except Exception as e:
                    log(f"{j['label']}: {phase} - {type(e).__name__}: {str(e)[:100]}")
                    for _ in range(20):        # (a service said no or didn't answer: a pause, still cancellable)
                        checkpoint(j); time.sleep(0.5)
                j["done"] = n
                if gap:
                    left = gap
                    while left > 0:
                        checkpoint(j); time.sleep(min(0.25, left)); left -= 0.25
        # 1. what the side files already say
        step("Reading side files", songs, lambda sx: INFO.import_side(*sx))
        INFO.save()
        # 2. Apple / Deezer / Last.fm for songs not known yet
        new = [title for title in INFO.todo()]
        def look(title):
            INFO.data[song_key(title)] = INFO.lookup(title)
            if len(INFO.data) % 20 == 0:
                INFO.save()
        step("Song info", new, look, INFO_GAP)
        INFO.save()
        # 3. lyrics (LRCLIB)
        want = [(st, x) for st, x in songs if (lambda c: not LYRICS.known(c["artist"], c["title"]))(song_card(st, x))]
        step("Lyrics", want, lambda sx: LYRICS.get(song_card(*sx)["artist"], song_card(*sx)["title"], None, sx[1]["dur"]), 1.0)
        # 4. original years (MusicBrainz: it paces itself, one every 1.5 s)
        by_key = {song_key(x["title"]): (st, x) for st, x in songs}
        mb = [k for k in INFO.mb_todo() if k in by_key]
        done_years = [0]
        def year(k):
            INFO.mb_apply(k, by_key[k][1]["title"])
            done_years[0] += 1
            if done_years[0] % 25 == 0:   # (saved as it goes: a restart part-way keeps what's been done)
                INFO.save()
        step("Original years", mb, year)
        INFO.save()
        # 5. the side files - only when chosen in Settings ("Save song info next to the songs"): writing into
        # someone's music folder isn't something to do unasked (and fails on a read-only one)
        if PREFS.get("side_files"):
            step("Writing side files", songs, lambda sx: INFO.write_side(*sx))
        log(f"{j['label']}: done - {len(new)} songs looked up, {len(want)} lyrics, {len(mb)} years checked")
    finally:
        INFO.busy = False
        INFO.save()


RUNNERS = {"rebuild": lambda j: reschedule(j, None, True, "schedules rebuilt from scratch"),
           "mix": lambda j: reschedule(j, lambda st: st["kind"] == "gta", False, "station mix applied"),
           "scan": rescan_and_warm, "nightly": rescan_and_warm, "startup": rescan_and_warm, "meta": meta_job,
           "overlaps": overlaps_job}


def warm():
    """Every station's schedule worked out up to now (and saved), so no page or stream waits for it."""
    t0 = time.time()
    # (nearly up to date first - most need only minutes of catching up - then GTA VI and V before the classics)
    todo = sorted((sch for sch in schedules().values() if sch.st["kind"] != "podcast"),
                  key=lambda sch: (t0 - sch.starts[-1] > 6 * 3600, -sch.st.get("year", 0), t0 - sch.starts[-1]))
    for n, sch in enumerate(todo, 1):
        sch.at(time.time() + 3600)
        sch.save()
        if n % 20 == 0 and time.time() - t0 > 5:
            log(f"  {n} of {len(todo)} stations ready")
    log(f"schedules ready ({time.time() - t0:.1f} s)")


async def warm_up():
    await asyncio.to_thread(warm)
    while True:  # (and kept up to date, saved now and then)
        await asyncio.sleep(1800)
        await asyncio.to_thread(warm)


async def first_scan(had_list):
    """Read the NAS for new / changed / removed files (the radio is already up, from the saved list)."""
    LIB.scanning = True
    try:
        if had_list:
            # (no scan at start-up: the saved station list is what the last scan found. The nightly scan, the Scan
            #  button, and a run of files that can't be read (mark_bad) keep it up to date - 2026-12-03)
            log("library: started from the saved list - no start-up scan")
            return
        else:
            await asyncio.to_thread(LIB.scan)
            asyncio.create_task(warm_up())
    finally:
        LIB.scanning = False
    await prepare()
    if not had_list:
        enqueue("overlaps")   # (a new radio: the DJ-over join test and measuring - once the clips are converted)


async def main():
    global LOOP
    os.makedirs(CACHE, exist_ok=True)
    LOOP = asyncio.get_running_loop()
    threading.Thread(target=job_worker, daemon=True).start()
    threading.Thread(target=song_watch, daemon=True).start()
    threading.Thread(target=ovl_warm, daemon=True).start()
    threading.Thread(target=prepare_events, daemon=True).start()
    await asyncio.to_thread(load_server_plugins)
    # (up at once from the station list saved by the last scan - reading the NAS through Docker can take
    # minutes, and the page used to wait for it - then the NAS is read in the background for changes)
    LIB.scanning = False
    saved = await asyncio.to_thread(LIB.load_list)
    if saved:
        LIB.stations = saved
        log(f"library: {len(saved)} stations, from the saved list")
    asyncio.create_task(first_scan(bool(saved)))
    asyncio.create_task(asyncio.to_thread(compute_palettes))   # (the station logos' colours - kept, so quick)
    asyncio.create_task(rescan_loop())
    asyncio.create_task(INFO.run())
    if saved:
        asyncio.create_task(warm_up())   # (with no saved list it starts once the first scan is done)
        enqueue("overlaps")              # (anything new to measure - quick when there's nothing)
    server = await asyncio.start_server(handle, "0.0.0.0", PORT)
    log(f"Wavelength {VERSION} as \"{brand()['name']}\" on port {PORT} (time zone {TZ.key})" + (" - settings need the password" if ADMIN_PASSWORD else ""))
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
