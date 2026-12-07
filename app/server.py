#!/usr/bin/env python3
"""Wavelength: your own radio stations, live, from a music folder - the way ErsatzTV runs TV channels.
(It began as GTA Radio - the GTA games' radio rips as live stations - which GTA mode still does best.)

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
import json
import os
import random
import re
import shutil
import subprocess
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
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


def read_range(path, a, b):
    with open(path, "rb") as f:
        f.seek(a)
        return f.read(b - a)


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
                log("couldn't read", os.path.relpath(path, MUSIC), "-", e.strerror)
                return None
        key = f"{os.path.relpath(path, MUSIC)}|{st.st_size}|{int(st.st_mtime)}"  # (the same inside and outside Docker)
        if key not in self.info:
            try:
                self.info[key] = probe(path)
            except OSError:
                self.info[key] = None
        return self.info[key]

    def scan(self, apply=True, check=None):
        """Every station in MUSIC (put in use now, or - apply=False - only returned)."""
        found = {}
        # ("Ads" at the top: commercials for every game's ad breaks - a game's own "Ads" folder comes first)
        shared_ads = []
        for name in listdir(MUSIC):
            if name.lower() in AD_FOLDERS and os.path.isdir(os.path.join(MUSIC, name)):
                shared_ads += [self.item(os.path.join(MUSIC, name, f), "Ads")
                               for f in listdir(os.path.join(MUSIC, name)) if f.lower().endswith(".mp3")]
        shared_ads = [x for x in shared_ads if x]
        for game in listdir(MUSIC):
            gdir = os.path.join(MUSIC, game)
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
                if not st["songs"] and not any(st["extras"].values()):
                    continue
                every = st["songs"] + [x for v in st["extras"].values() for x in v]
                st["format"] = max(((x["sr"], x["ch"]) for x in (st["songs"] or every)),
                                   key=lambda f: sum(1 for x in (st["songs"] or every) if (x["sr"], x["ch"]) == f))
                st["kind"] = station_kind(st)
                # (the older games: one long recording of the station, played round and round)
                st["loop"] = st["kind"] == "sequence" and len(st["songs"]) == 1 and not any(st["extras"].values())
                if st["kind"] != "podcast":  # (the measured start / end of each file, where known)
                    for x in st["songs"] + [y for v in st["extras"].values() for y in v]:
                        p = playable_path(st, x)
                        e = EDGES.get(edge_key(p)) if p else None
                        if e:
                            x["lead"], x["dur"] = e["lead"], round(e["tail"] - e["lead"], 3)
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
    root = CACHE if os.path.abspath(path).startswith(os.path.abspath(CACHE) + os.sep) else MUSIC
    return f"{'c' if root == CACHE else 'm'}:{os.path.relpath(path, root)}|{st.st_size}|{int(st.st_mtime)}"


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
    rel = os.path.relpath(item["path"], MUSIC)
    return os.path.join(CACHE, "converted", rel)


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
def is_night(t):
    h = datetime.datetime.fromtimestamp(t, TZ).hour
    return h >= NIGHT[0] or h < NIGHT[1]


_SPLIT = {}


def pick(rng, pool, t):
    """A clip for the time of day: the night ones at night, the others by day (any if there are none)."""
    if not pool:
        return None
    key = (id(pool), len(pool))
    if key not in _SPLIT:  # (split once per pool, not on every pick)
        _SPLIT[key] = ([x for x in pool if x["pod"] == "night"], [x for x in pool if x["pod"] != "night"])
    night, day = _SPLIT[key]
    return rng.choice((night if is_night(t) else day) or pool)


def for_the_hour(pool, t):
    """Time-of-day lines for the hour at t: morning 5-12, afternoon 12-17, evening 17-21, night 21-5 (radio time)."""
    if not pool:
        return []
    h = datetime.datetime.fromtimestamp(t, TZ).hour
    part = "morning" if 5 <= h < 12 else "afternoon" if h < 17 and h >= 12 else "evening" if 17 <= h < 21 else "night"
    return [x for x in pool if x["pod"] == part]


def song_key(title):
    return norm(re.sub(r"\s+\d+$", "", title))


# How often the station's own audio is mixed in between songs (Settings - Station mix). NORMAL is the rules as
# they always were, so the same timelines; 0 = never. Each schedule keeps the mix it was made with.
MIX_NORMAL = {"ads_every": 12, "ident_every": 3, "dj_every": 5, "talk_every": 15, "intro_pct": 35, "outro_pct": 20}
MIX_LIMITS = {"ads_every": (3, 100), "ident_every": (1, 50), "dj_every": (2, 100), "talk_every": (2, 100),
              "intro_pct": (0, 100), "outro_pct": (0, 100)}


def build_cycle(st, k, t0, mix=None):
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
            m = re.search(r"DJ (Intro|Outro) - (.+)$", x["title"])
            if m:
                st["_io"][0 if m.group(1) == "Intro" else 1].setdefault(song_key(m.group(2)), []).append(x)
    intros, outros = st["_io"]
    for n, song in enumerate(songs, 1):
        key = song_key(song["title"])
        ident_done = False
        na = k * len(songs) + n  # (ad breaks count on from the last pass: a station with fewer songs than "ads every" still gets them)
        if talk and n % talk == 0 and ex.get("Talk & Segments"):
            add(pick(rng, ex["Talk & Segments"], t))
        elif ads and na % ads == 0 and dj and ex.get("Ads & News Intros"):   # (DJs off: no "into the ads" line either)
            add(pick(rng, ex["Ads & News Intros"], t))
            if ex.get("News") and rng.random() < 0.3:   # (now and then the news instead of the ads, as in the game)
                add(rng.choice(ex["News"]))
            elif ex.get("Ads"):  # (an ad break, when there are ads - "Ads" in a game's or station's folder)
                for ad in rng.sample(ex["Ads"], min(len(ex["Ads"]), rng.choice((1, 2)))):
                    add(ad)
            if idents:
                add(pick(rng, ex.get("Idents", []), t))
                ident_done = True  # (12 is also a multiple of 3: not a second ident - seen as "ident + ident")
        elif ads and na % ads == 0 and ex.get("Ads"):  # (ads but no "into the ads" lines - GTA V's rips: a plain break)
            for ad in rng.sample(ex["Ads"], min(len(ex["Ads"]), rng.choice((1, 2)))):
                add(ad)
            if idents and ex.get("Idents"):
                add(pick(rng, ex["Idents"], t))
                ident_done = True
        elif dj and n % dj == 0 and (ex.get("DJ Talk") or ex.get("Time of Day")):
            # (a station with time-of-day lines - "Good morning Los Santos" - plays one now and then, at the right
            # hour; stations without them draw nothing extra, so their timelines don't change)
            tod = for_the_hour(ex.get("Time of Day"), t)
            if tod and (rng.random() < 0.35 or not ex.get("DJ Talk")):
                add(rng.choice(tod))
            elif ex.get("DJ Talk"):
                add(pick(rng, ex["DJ Talk"], t))
        if idents and n % idents == 0 and ex.get("Idents") and not ident_done:
            add(pick(rng, ex["Idents"], t))
        if intros.get(key) and rng.random() < mix["intro_pct"] / 100:
            add(rng.choice(intros[key]))
        add(song)
        if outros.get(key) and rng.random() < mix["outro_pct"] / 100:
            add(rng.choice(outros[key]))
    return items, t


def schedule_code():
    """The code that decides a station's timeline (its cycles' order and lengths)."""
    return "".join(inspect.getsource(f) for f in (build_cycle, pick, is_night, song_key, norm, part_of_day, for_the_hour))


class Schedule:
    """Where each station is at any moment: its cycles laid end to end from EPOCH (lengths remembered)."""

    def __init__(self, st, use_saved=True):
        self.st = st
        # (the mix it's made with - kept, so a change doesn't upset it midway. Only stations that mix station audio
        # between songs use it: for the rest it's left at Normal, so a mix change doesn't touch them)
        self.mix = dict(current_mix()) if st["kind"] == "gta" else dict(MIX_NORMAL)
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
        self.sig = hashlib.sha1((sig + json.dumps(self.mix, sort_keys=True) + schedule_code()).encode()).hexdigest()
        self.saved_path = os.path.join(CACHE, "schedules", st["slug"] + ".json")
        self.saved = 1
        # (a full broadcast - the same recording(s) in the same order, round and round: every cycle is as long as
        # the last, so where it is now is arithmetic. Worked out cycle by cycle from 1 Jan it took ~2 minutes for
        # the older games - GTA II's 90-second loops came round 422,000 times; this takes a millisecond)
        self.period = None
        if st["kind"] == "sequence":
            items, end = build_cycle(st, 0, EPOCH, self.mix)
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
                self.cache[k] = build_cycle(self.st, k, EPOCH + k * self.period, self.mix)[0]
            return self.cache[k]
        with self.lock:
            while len(self.starts) <= k:
                _, end = build_cycle(self.st, len(self.starts) - 1, self.starts[-1], self.mix)
                self.starts.append(end)
                if len(self.starts) - self.saved >= 200:
                    self._save()
            if k not in self.cache:
                if len(self.cache) > 8:
                    self.cache.clear()
                self.cache[k] = build_cycle(self.st, k, self.starts[k], self.mix)[0]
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
        for key, d in (("stations", ART_STATIONS), ("games", ART_GAMES)):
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
    have = art_files()["stations"]
    for ext in ("jpg", "png", "webp"):
        if f"{st['slug']}.{ext}" in have:
            return f"/art/station/{st['slug']}.{ext}"
    return f"/art/station/{st['slug']}.svg"  # (a drawn tile)


def game_logo(game):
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
font-size="26" font-weight="600">{html.escape(st['game'])} · {'Podcast' if st['kind'] == 'podcast' else 'Radio' if st.get('loop') else 'Talk'}</text></svg>"""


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
            "start": start, "length": round(x["dur"])}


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
    return {"slug": s, "name": shown_name(s, st), "game": st["game"], "year": st.get("year", 0), "art": station_art(st),
            "game_logo": game_logo(st["game"]), "kind": st["kind"], "loop": bool(st.get("loop")),
            "genre": b.get("genre") or "", "hosts": [{"name": h, "image": host_image(h)} for h in (b.get("hosts") or [])],
            "description": b.get("description") or "",
            "songs": songs, "shows": shows}


# --- the web server -------------------------------------------------------------------------
LIB = Library()

# ---- settings shared by every device (favorites, theme, endless rows) - kept in CACHE/prefs.json
PREFS_PATH = os.path.join(CACHE, "prefs.json")
THEMES = ("system", "light", "dark", "match",   # (match: "Match the Game" - the selected station's game's theme)
          "station",                            # ("Match the Station" - colours from the selected station's logo)
          "gta1", "gta2", "gta3", "vc", "sa", "lcs", "vcs", "gta4", "eflc", "gta5", "gta6")


def load_prefs():
    p = {"favorites": [], "theme": "system", "endless": True, "shuffle": False, "np_next": False, "np_recent": False, "np_station": True, "np_artist": False, "nightly_scan": False, "side_files": False, "brand_name": "", "preset": "none", "mix": dict(MIX_NORMAL)}
    try:
        with open(PREFS_PATH) as f:
            p.update(json.load(f))
    except (OSError, ValueError):
        pass
    return p


PREFS = load_prefs()


# ---- the radio's name and logo, and presets ----------------------------------------------------------------------
# "none" is the neutral radio (Wavelength); "gta" adds the GTA touches - the GTA game themes, GTA VI / GTA V shelves
# first and the older games under "Classics", GTA wording, and the GTA icon and name unless your own are set.
PRESETS = {"none": "Wavelength", "gta": "GTA Radio"}
BRAND_DIR = os.path.join(CACHE, "brand")          # (an uploaded logo, as the app's icon sizes)
ICON_SIZES = {"icon-512.png": 512, "icon-192.png": 192, "apple-touch-icon.png": 180}
STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


def brand():
    """The radio's name and logo for the page: {"name", "custom_logo", "v" (changes with the logo), "preset"}."""
    preset = PREFS.get("preset") if PREFS.get("preset") in PRESETS else "none"
    logo = os.path.join(BRAND_DIR, "icon-512.png")
    custom = os.path.isfile(logo)
    return {"name": PREFS.get("brand_name") or PRESETS[preset], "custom_logo": custom, "preset": preset,
            "v": int(os.path.getmtime(logo)) if custom else preset}


def icon_file(name):
    """An app icon: the uploaded logo, else the preset's own, else the default."""
    for d in (BRAND_DIR, os.path.join(STATIC, "presets", brand()["preset"]), STATIC):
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


# ---- your changes to stations (the library editor): kept apart from what's found in the music folder ------------
# A station's id is its slug, made from its game / collection folder and its own folder's name - it stays the same
# however it's renamed here, so favorites and schedules keep. {"stations": {id: {"name": "...", "hidden": true}}}.
OVERRIDES_PATH = os.path.join(CACHE, "overrides.json")


def load_overrides():
    try:
        with open(OVERRIDES_PATH) as f:
            d = json.load(f)
        return d if isinstance(d.get("stations"), dict) else {"stations": {}}
    except (OSError, ValueError, AttributeError):
        return {"stations": {}}


OVERRIDES = load_overrides()


def ovr(s):
    return OVERRIDES["stations"].get(s) or {}


def shown_name(s, st):
    return ovr(s).get("name") or st["name"]


def update_overrides(d):
    """Changes from the editor: {"stations": {id: {"name": "..." ("" = back to the folder's), "hidden": bool}}}."""
    for s, ch in ((d or {}).get("stations") or {}).items():
        if not isinstance(ch, dict) or not re.fullmatch(r"[a-z0-9-]{1,120}", str(s)):
            continue
        cur = dict(OVERRIDES["stations"].get(s) or {})
        if isinstance(ch.get("name"), str):
            name = " ".join(ch["name"].split())[:80]
            cur.pop("name", None) if not name else cur.update(name=name)
        if isinstance(ch.get("hidden"), bool):
            cur.pop("hidden", None) if not ch["hidden"] else cur.update(hidden=True)
        if cur:
            OVERRIDES["stations"][s] = cur
        else:
            OVERRIDES["stations"].pop(s, None)
    os.makedirs(CACHE, exist_ok=True)
    with open(tmp_for(OVERRIDES_PATH), "w") as f:
        json.dump(OVERRIDES, f, indent=1)
    replace_file(tmp_for(OVERRIDES_PATH), OVERRIDES_PATH)
    return OVERRIDES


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
    if d.get("theme") in THEMES:
        PREFS["theme"] = d["theme"]
    if isinstance(d.get("endless"), bool):
        PREFS["endless"] = d["endless"]
    if isinstance(d.get("brand_name"), str):   # (the radio's name: "" = the default for the preset)
        PREFS["brand_name"] = " ".join(d["brand_name"].split())[:40]
    if d.get("preset") in PRESETS:
        PREFS["preset"] = d["preset"]
    for k in ("shuffle", "np_next", "np_recent", "np_station", "np_artist", "np_lyrics", "nightly_scan", "side_files"):   # (Now Playing: shuffle stations; Up Next / Recently Played open)
        if isinstance(d.get(k), bool):
            PREFS[k] = d[k]
    if isinstance(d.get("mix"), dict):   # (each number checked; 0 = never)
        mix = dict(MIX_NORMAL)
        mix.update({k: v for k, v in PREFS.get("mix", {}).items() if k in MIX_NORMAL})
        for k, (lo, hi) in MIX_LIMITS.items():
            v = d["mix"].get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                v = int(v)
                mix[k] = 0 if v <= 0 and not k.endswith("_pct") else max(lo, min(hi, v))
        PREFS["mix"] = mix
    os.makedirs(CACHE, exist_ok=True)
    with open(tmp_for(PREFS_PATH), "w") as f:
        json.dump(PREFS, f)
    replace_file(tmp_for(PREFS_PATH), PREFS_PATH)
    return PREFS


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
    return x["title"] if x["kind"] == "song" else f"{st['name']}"


LABELS = {"Idents": "Station ident", "DJ Talk": "DJ", "Song Intros & Outros": "DJ", "Ads": "Advert", "News": "News", "Time of Day": "DJ",
          "Ads & News Intros": "DJ", "Talk & Segments": "Talk"}


def now_playing(s, t=None):
    """What's on air: the song (with Apple's info and artwork), or the station's own audio between songs."""
    t = t or time.time()
    found = schedules()[s].at(t)
    if not found:
        return None
    start, x = found
    st = LIB.stations[s]
    plan = _PLANS.get((s, round(start, 3)))   # (its file failed: what's really playing is a stand-in)
    if plan and plan[0][0] is not x:
        for y, _, seg_from, seg_len in plan:
            if seg_from <= t < seg_from + seg_len:
                start, x = seg_from, dict(y, dur=seg_len)
                break
    if x["kind"] == "song" and not st.get("loop"):
        card = song_card(st, x, start)
        # (lead: the silence skipped at the song's start - lyrics are timed from the track's very beginning)
        card.update(is_song=st["kind"] in ("gta", "shuffle"), elapsed=round(t - start), lead=round(x.get("lead", 0.0), 2))
        return card
    # (an advert shows its own name - "Pisswasser", "Up 'n' Atom" - with "Advert" under it)
    return {"is_song": False, "title": x["title"] if x["kind"] == "Ads" else st["name"],
            "artist": "Full broadcast" if st.get("loop") else LABELS.get(x["kind"], "On air"), "album": None, "year": None,
            "genre": None, "art": station_art(st), "start": start, "length": round(x["dur"]), "elapsed": round(t - start)}


def station_summary(s, host):
    st = LIB.stations[s]
    if st["kind"] == "podcast":
        return {"slug": s, "name": shown_name(s, st), "game": st["game"], "kind": "podcast", "art": station_art(st),
                "game_logo": game_logo(st["game"]), "colors": PAL_BY_SLUG.get(s), "genre": bios().get(s, {}).get("genre") or "",
                "episodes": len(st["songs"]), "now": None}
    return {"slug": s, "name": shown_name(s, st), "game": st["game"], "kind": st["kind"], "loop": bool(st.get("loop")), "year": st.get("year", 0), "game_logo": game_logo(st["game"]),
            "colors": PAL_BY_SLUG.get(s), "genre": bios().get(s, {}).get("genre") or "",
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


def station_detail(s, host):
    st = LIB.stations[s]
    t = time.time()
    past, future = schedules()[s].songs_around(t) if st["kind"] in ("gta", "shuffle") else ([], [])
    return dict(station_summary(s, host), server_time=t,
                recent=[song_card(st, x, s0) for s0, x in past], next=[song_card(st, x, s0) for s0, x in future])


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
    key = (st["slug"], round(start, 3))
    if key in _PLANS:
        return _PLANS[key]
    p = usable(st, x)
    if p:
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


async def stream(writer, s, icy, why="", who=""):
    st = LIB.stations[s]
    sch = schedules()[s]
    LISTENERS[s] = LISTENERS.get(s, 0) + 1
    INFO.wanted.add(s)  # (its songs' info is looked up first)
    # (why: the page says why it reconnected - "drift 0.93", "waited 6 s", "error"... - so a stutter can be traced)
    log(f"{st['name']}: listener joined ({LISTENERS[s]} now)" + (f" - {who}" if who else "") + (f" - reconnected: {why[:40]}" if why else ""))
    meta_every, since_meta, last_title = 16000, 0, None
    behind_said = 0.0
    pos = time.time()  # the schedule time of the audio sent so far
    try:
        while True:
            st, sch = LIB.stations[s], schedules()[s]  # (a rescan may have changed the schedule)
            found = sch.at(pos) if sch.ready(pos) else await asyncio.to_thread(sch.at, pos)  # (not worked out yet: aside)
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
                  log(f"DEBUG {s} item={item['title'][:30]!r} kind={item['kind']} start-now={start - time.time():.1f} "
                      f"pos-now={pos - time.time():.1f} want={want:.1f} lead={lead:.2f} dur={item['dur']:.1f} stop_at={stop_at:.1f} "
                      f"real={times[-1] if n else 0:.1f} frames={n} from={i} path={os.path.basename(path)[:30]!r}")
              title = display(st, item) if item["kind"] == "song" else last_title or st["name"]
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
                  ahead = pos - time.time() - BUFFER
                  if pos < time.time() - 1 and time.time() - behind_said > 30:   # (the listener's head start is gone)
                      behind_said = time.time()
                      log(f"{st['name']}: stream behind the clock by {time.time() - pos:.1f} s")
                  if ahead > 0.25:
                      await asyncio.wait_for(writer.drain(), 30)   # (a player that stops reading for 30 s has gone)
                      await asyncio.sleep(ahead)
              await asyncio.wait_for(writer.drain(), 30)
              if os.environ.get("RADIO_DEBUG"):
                  log(f"DEBUG {s} done item={item['title'][:30]!r} pos-end={pos - end:.2f} pos-now={pos - time.time():.1f}")
              pos = max(pos, seg_from + seg_len + 1e-6)   # (on to the next part at its own time - see below)
            # On to the next track at the schedule's own time for it. (The position counted from the frames can
            # land a hair before `end` - rounding - and asking the schedule for that moment gave the same track
            # again: its silent last frame was then sent over and over. Seen as long silences at song changes,
            # 2026-12-01.) Also keeps to the schedule when a file's real length differs.
            pos = end + 1e-6
    except (ConnectionError, asyncio.CancelledError, asyncio.TimeoutError, OSError):
        pass
    finally:
        LISTENERS[s] -= 1
        log(f"{st['name']}: listener left ({LISTENERS[s]} now)")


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
    body = b""
    if method == "POST":  # (a settings change: small JSON)
        try:
            n = min(int(headers.get("content-length", "0")), 65536)
            body = await asyncio.wait_for(reader.readexactly(n), 15) if n else b""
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
                await stream(writer, s, icy, re.sub(r"[^\w .:-]", "", q.get("why", "")), who_listens(headers, q, peer))
        elif path in ("/", "/index.html"):
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "index.html"), "rb") as f:
                reply("200 OK", "text/html; charset=utf-8", f.read())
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
            ready = [s for s in LIB.stations if sch[s].ready(now) and (show_all or not ovr(s).get("hidden"))]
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
                         "/api/brand/logo", "/api/overrides")
                or path.startswith("/preview/")):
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
        elif re.fullmatch(r"/api/station/[a-z0-9-]+", path) and path.rsplit("/", 1)[1] in LIB.stations \
                and LIB.stations[path.rsplit("/", 1)[1]]["kind"] != "podcast":
            d = await asyncio.to_thread(station_detail, path.rsplit("/", 1)[1], host)  # (may need working out)
            reply("200 OK", "application/json", json.dumps(d))
        elif m2 := re.fullmatch(r"/art/station/([a-z0-9-]+)\.(jpg|png|webp|svg)", path):
            st = LIB.stations.get(m2.group(1))
            f = os.path.join(ART_STATIONS, f"{m2.group(1)}.{m2.group(2)}")
            if m2.group(2) == "svg" and st:
                reply("200 OK", "image/svg+xml", tile_svg(st))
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
        elif path == "/stations.m3u":
            body = "#EXTM3U\n" + "".join(f"#EXTINF:-1,{shown_name(s, st)} ({st['game']})\nhttp://{host}/listen/{s}.mp3\n"
                                         for s, st in sorted(LIB.stations.items(), key=lambda kv: (kv[1]["game"], shown_name(*kv)))
                                         if st["kind"] != "podcast" and not ovr(s).get("hidden"))
            reply("200 OK", "audio/x-mpegurl", body)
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
              "nightly": "Nightly scan", "startup": "Start-up scan", "meta": "Look up song info"}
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
           "scan": rescan_and_warm, "nightly": rescan_and_warm, "startup": rescan_and_warm, "meta": meta_job}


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


async def main():
    global LOOP
    os.makedirs(CACHE, exist_ok=True)
    LOOP = asyncio.get_running_loop()
    threading.Thread(target=job_worker, daemon=True).start()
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
    server = await asyncio.start_server(handle, "0.0.0.0", PORT)
    log(f"Wavelength {VERSION} as \"{brand()['name']}\" on port {PORT} (time zone {TZ.key})" + (" - settings need the password" if ADMIN_PASSWORD else ""))
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
