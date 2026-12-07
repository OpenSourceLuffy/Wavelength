# Wavelength

Your own radio stations, live, from your own music folder - always on air, like a real station, and the way
[ErsatzTV](https://ersatztv.org) runs TV channels. It started as a way to listen to the GTA games' radio stations,
and still does that best (see [GTA mode](#gta-mode)), but any music works: a station per folder, a collection of
stations per folder above them.

- **Every station is always "on".** Each one follows a schedule worked out from a fixed start (1 January 2026), so
  it always knows where it would be. Tune in and you join mid-song, like switching on the radio.
- **Nothing plays while nobody listens.** A stream only exists while a player is connected - idle, the server uses
  no CPU.
- **No transcoding.** MP3 frames are sent as they are, paced to the clock. (Clips in a different format from their
  station's songs - mono DJ lines - are converted once, in the background, into the cache.)
- **Station audio between songs**, like the real thing: idents, DJ chatter, a song's own DJ intro right before it
  and outro after it, lines into the ad break, commercials and news, talk segments, and night-time versions at
  night - if you give a station them.
- **An Apple Music-style page** for phone and desktop: shelves of stations per collection, a mini player, Now
  Playing with the song's cover, album, year, lyrics, Up Next and Recently Played, lock-screen / CarPlay info,
  favorites, themes, and podcasts on demand. Add it to your iPhone's Home Screen and it runs as an app.
- **Make it yours:** its name and logo are yours to set (Settings → Your radio).

No music, logos or game audio come with this project - you bring your own (see
[Your music library](#your-music-library)).

## Installing

Wavelength is published as a ready-made Docker image, `ghcr.io/opensourceluffy/wavelength`, for Intel / AMD and ARM
(Apple silicon Macs, Raspberry Pi, most NAS boxes). Pick whichever way suits you - they all run the same radio:

| | Needs | Good for |
|---|---|---|
| [Docker Compose](#1-docker-compose-recommended) (recommended) | Docker | most setups: a Mac, PC or server that's always on |
| [Docker without Compose](#2-docker-without-compose) | Docker | a single `docker run` command |
| [A NAS's container app](#3-on-a-nas-synology-unraid-truenas-portainer) | a NAS with Docker | running it right next to the music |
| [Built from the source](#4-built-from-the-source) | Docker, git | running your own changes to the code |
| [Python, no Docker](#5-python-without-docker) | Python 3.9+ and ffmpeg | a quick try, or a machine without Docker |

Whichever you choose, you need your music laid out as in [Your music library](#your-music-library). Then open
`http://<this computer>:8781`.

**The first start** reads the whole music folder and works out every station's schedule - a few minutes for a big
library on a NAS. After that it starts in about a second from its saved list. (Schedules are worked out from
1 January 2026 one pass through the station at a time, so a station with only a few minutes of music takes longer the
first time than one with an hour or more.)

### 1. Docker Compose (recommended)

Install [Docker Desktop](https://www.docker.com/products/docker-desktop/) (Mac / Windows) or Docker Engine with the
Compose plugin (Linux). Make a folder for the radio with a file called `docker-compose.yml` in it:

```yaml
services:
  wavelength:
    image: ghcr.io/opensourceluffy/wavelength:latest
    container_name: wavelength
    environment:
      - TZ=America/New_York        # your time zone
      - PUID=1000                  # the user the radio runs as (see Settings below)
      - PGID=1000
    ports:
      - "8781:8781"
    volumes:
      - /path/to/Music:/music  # your music
      - ./cache:/cache             # the radio's working data
      # - /path/to/More Music:/media/more   # more music, for the library editor (optional)
    restart: unless-stopped
```

Then, in that folder:

```sh
docker compose up -d
```

On Windows, write the music folder with forward slashes (`D:/Music:/music`). A folder on a NAS works too:
mount the share on the computer first (e.g. `/Volumes/Music` on a Mac). (The repository's own
`docker-compose.yml` is the same, reading these from a `.env` file - see `.env.example`.)

Everyday commands, from that folder:

| | |
|---|---|
| `docker compose logs -f` | watch the log |
| `docker compose restart` | restart it |
| `docker compose down` | stop it |
| `docker compose pull && docker compose up -d` | update to the latest version |

Already have a `docker-compose.yml` for your other services? Add the `wavelength` service to it.

### 2. Docker without Compose

```sh
docker run -d --name wavelength --restart unless-stopped -p 8781:8781 \
  -e TZ=America/New_York -e PUID=1000 -e PGID=1000 \
  -v "/path/to/Music:/music" \
  -v "$PWD/wavelength-cache:/cache" \
  ghcr.io/opensourceluffy/wavelength:latest
```

To update: `docker pull ghcr.io/opensourceluffy/wavelength:latest`, then `docker rm -f wavelength` and the same
`docker run` line again (the cache folder keeps everything).

### 3. On a NAS (Synology, Unraid, TrueNAS, Portainer...)

Use the NAS's Docker app with the image `ghcr.io/opensourceluffy/wavelength:latest` - as a Compose project / stack
(paste the Compose file from option 1: "Project" in Synology Container Manager, "Stacks" in Portainer, Compose on
Unraid / TrueNAS) or as a single container with:

- **Port** 8781 → 8781
- **Folders:** your music folder → `/music`; a folder for the radio's data (e.g. `/volume1/docker/wavelength`) → `/cache`
- **Environment:** `TZ` (e.g. `America/New_York`), and `PUID` / `PGID` = **your own account's** ids on the NAS
  (run `id` in its terminal - often `1026` / `100` on Synology, `99` / `100` on Unraid), so the radio can read your
  music and its files belong to you.

Then open `http://<the NAS>:8781`. The radio is light - idle it uses no CPU and about 40 MB of memory - but the first
start reads every file once, which takes longer on a slow NAS.

### 4. Built from the source

To run your own changes to the code:

```sh
git clone https://github.com/OpenSourceLuffy/Wavelength.git
cd Wavelength
cp .env.example .env          # then edit .env: MUSIC_DIR = your music folder, TZ, PUID / PGID
docker compose up -d --build
```

`--build` builds the image from this folder instead of pulling it; run it again after every change (the app is built
into the image). `git pull && docker compose up -d --build` updates it.

### 5. Python, without Docker

You need **Python 3.9 or newer** (no packages beyond the standard library) and **ffmpeg** (with ffprobe, which
comes with it) on the PATH.

macOS / Linux:

```sh
brew install ffmpeg            # macOS (Homebrew) - or: sudo apt install ffmpeg python3   (Debian / Ubuntu)
git clone https://github.com/OpenSourceLuffy/Wavelength.git
cd Wavelength
MUSIC="/path/to/Music" CACHE="$PWD/cache" TZ=America/New_York python3 app/server.py
```

Windows (PowerShell):

```powershell
winget install Python.Python.3.12
winget install Gyan.FFmpeg       # then open a new PowerShell window
git clone https://github.com/OpenSourceLuffy/Wavelength.git
cd Wavelength
py -m pip install tzdata                           # Windows has no time-zone database of its own
$env:MUSIC = "D:\Music"; $env:CACHE = "$PWD\cache"; $env:TZ = "America/New_York"
py app\server.py
```

It runs until you close the window (Ctrl+C stops it), as your own user. The settings below are environment variables
here, plus `MUSIC` (the music folder) and `CACHE` (where its working data goes - any folder).

**Keep it running (Linux, systemd):** save as `/etc/systemd/system/wavelength.service`, adjusting the paths and user,
then `sudo systemctl enable --now wavelength`:

```ini
[Unit]
Description=Wavelength
After=network-online.target

[Service]
User=radio
WorkingDirectory=/opt/Wavelength
Environment=MUSIC=/srv/music
Environment=CACHE=/opt/Wavelength/cache
Environment=TZ=America/New_York
ExecStart=/usr/bin/python3 -u /opt/Wavelength/app/server.py
Restart=always

[Install]
WantedBy=multi-user.target
```

On a Mac or Windows, Docker (option 1) is the easiest way to have it start by itself.

### Listening

- **On your phone:** open the page and use Share → **Add to Home Screen** - it then runs as an app, with lock-screen
  and CarPlay controls.
- **Other players:** `http://<this computer>:8781/stations.m3u` is a playlist of every live station for VLC or any
  internet-radio app; each station is also at `/listen/<station>.mp3` (with song titles for players that ask).
- **Away from home:** put the computer and your phone on [Tailscale](https://tailscale.com) (or any VPN) and open
  the page at the computer's Tailscale address. Don't open the port to the whole internet: anyone who can reach the
  page can listen, and - unless you set `ADMIN_PASSWORD` - change its settings too.

### Your radio: name, logo and GTA mode

In the page's **Settings → Your radio**:

- **Name** - shown at the top, on the lock screen and as the Home Screen app's name. Empty: the default
  ("Wavelength", or "GTA Radio" in GTA mode).
- **Logo** - upload any picture (PNG, JPG or WebP; it's cropped to a square) and it becomes the app's icon in every
  size. **Use the default** goes back. On an iPhone, add the app to the Home Screen again to see a new icon.
- **GTA mode** - see below.

All three are saved on the radio, so every device sees them, and need the password if you've set `ADMIN_PASSWORD`.

### Editing your library

**Settings → Library → Edit** lists your collections; tap one, then any of its stations.

- **A collection:** its name, its year (which sorts the collections, newest first), a logo, and Hide (all its stations
  leave the page).
- **Its stations:** in the order they're shown - **Move up** / **Move down** to change it, **Back to A-Z order** to
  undo.
- **A station:** its name, a logo, its **type**, its genre (for the Genres tab) and Hide. The type is detected from
  its files - songs with station audio between them make a *Full station*, mostly songs *Shuffle*, and so on - and
  you can choose another: Full station, Shuffle, Talk, Podcast, In order, or Looping broadcast. A new type gets a new
  timetable within seconds, while the station keeps playing.

Changes are kept on the radio (`cache/overrides.json`, uploaded logos in `cache/art/custom/`), apart from your music
folder - its files and folder names are never touched, and each change can be put back. A station keeps its
favorites and schedule however it's renamed. A hidden station leaves the page and the playlist, but a link to it keeps
working. Editing needs the password if `ADMIN_PASSWORD` is set.

### More music: other folders and stations of your own

In the library editor (**Settings → Library → Edit**):

- **Music folders** - add more folders to read the same way as the main one (a folder per collection, a folder per
  station inside). **Remove** stops reading one (its files aren't touched).
- **New station** - a station made from any folders and/or `.m3u` playlists, all shuffled together. Folders count
  with their subfolders, so an `Artist / Album / 01 Track.mp3` tree works: its songs are named "Artist - Track" from
  the folders. Give it a name and a collection (an existing one or a new one), and optionally a folder of clips for
  each kind of station audio - idents, DJ talk, ads and so on - to play between songs like the GTA stations do. A
  playlist's entries can be relative to it or full paths; ones that aren't there (or are web links) are skipped, and
  the station shows how many were found. A hand-made station can be changed or deleted later; its music never is.

After either, the library is read again (a minute or two on a big one); the page shows what's being added.

**Which folders can be used:** the main music folder, and the folders listed in `MEDIA_ROOTS` - nothing else on the
computer can be browsed or read. In Docker it's `/media`: mount what you want under it, e.g. add
`- "/nas/More Music:/media/more"` to the Compose file's `volumes` (or `-v "/nas/More Music:/media/more"` to
`docker run`). Without Docker, set `MEDIA_ROOTS` to the folders (separated by `:`, or `;` on Windows).

### Themes, custom code and webhooks

- **Your own themes** - **Settings → More themes → New theme**: a name and four colours (background, surface,
  text, accent); the page changes as you pick them, and the rest of the colours are worked out from those four.
  **Export** saves a theme as a small `.json` file (and copies it) for someone else to **Import**.
- **Custom CSS & JavaScript** - **Settings → Advanced**: added to the page on every device, served as `/custom.css`
  and `/custom.js` (the JavaScript runs after the page has loaded). If it ever breaks the page, open
  `http://<radio>/?safe=1` - both are left out - and fix it there.
- **Webhooks** - **Settings → Advanced → Webhooks**: the radio POSTs to an address when something happens:
  - **New song** on a station someone's listening to (title, artist, album, year, cover, station),
  - **Listener in / out** (station, how many now, the device),
  - **Problem reported**.

  Format **JSON** sends `{"event": "song" | "listener" | "report" | "test", "radio": ..., "time": ..., ...}` - for
  Home Assistant (a webhook trigger), Node-RED or your own scripts. **Discord** sends a message: paste a channel's
  webhook address (Channel settings → Integrations → Webhooks). **Send a test** shows whether it got through.
  Addresses are only shown to someone who can change the radio (they can hold secrets).

### Plugins

**Settings → Plugins** works like Stash's or Jellyfin's:

- **Installed**: switch a plugin on or off, change its **Settings**, **Update** it, or **Uninstall** it.
- **Available**: what your sources offer, with **Install**.
- **Sources**: addresses of plugin lists. The official one,
  [Wavelength-plugins](https://github.com/OpenSourceLuffy/Wavelength-plugins), is there to start with.

There are two kinds of plugin part:

- **Page plugins** run in the listener's browser and show up when the page is reloaded.
- **Server plugins** run on the radio, as Python with the same access the radio has. Only install them from authors
  you trust. They start and stop when the radio restarts, and the Plugins screen has a **Restart now** button for
  that.

`/?safe=1` leaves plugins out as well as custom code. Plugins are kept in `cache/plugins/`, and their data in
`cache/plugin-data/`. To write your own, see the
[Wavelength-plugins README](https://github.com/OpenSourceLuffy/Wavelength-plugins#writing-a-plugin).

#### GTA mode

For a library of GTA radio stations: the GTA games' own themes (and "Match the Game"), GTA VI and GTA V first with
the older games under **Classics**, GTA wording, and the GTA icon and name unless you've set your own. Off, every
collection gets its own shelf, newest first.

### Settings

| Setting | What it does |
|---|---|
| `TZ` | The radio's time zone, e.g. `America/New_York` - schedules, night-time DJ lines and the log use it. Default `UTC`. (`RADIO_TZ` also works and wins over `TZ`.) |
| `PUID` / `PGID` | Docker only: the user and group the radio runs as, default `1000` / `1000`. It needs to be able to read your music; its cache (and song side files, if switched on) belong to this user. `PUID=0` runs it as root. |
| `LASTFM_API_KEY` | Optional. A free [Last.fm API key](https://www.last.fm/api/account/create) for artist bios, genre tags and similar artists. Can also be pasted into the page's Settings. |
| `ADMIN_PASSWORD` | Optional. When set, changing the radio - settings, favorites, theme, scans and other jobs, the Last.fm key, custom code, webhooks, plugins - needs this password, asked for once on each device (Settings shows **Unlock** / **Lock**). Listening and "Report a problem" never need it. Unset: anyone who can open the page can change things. |
| `MEDIA_ROOTS` | Where more music can come from - the library editor's Music folders and hand-made stations. In Docker `/media` (mount folders under it); without Docker, folders separated by `:` (`;` on Windows). |
| `PORT` | The port inside the container / on this computer. Default `8781`. |

Everything else - theme, favorites, how often ads / idents / DJs come up (Settings → Station mix), the nightly scan,
saving song info next to the songs - is set on the page and saved in `cache/prefs.json`, shared by every device. The
version is at the bottom of Settings, and at `/api/health`.

## Your music library

```
MUSIC_DIR/
├── Ads/                                   commercials for any collection's ad breaks (optional)
├── GTA V (2013)/                          a collection - a game, a decade, a mood: "<Name> (<Year>)" (the year is optional and sorts them)
│   ├── Ads/                               this collection's own commercials (used before the shared ones)
│   ├── News/                              news bulletins, played in some ad breaks
│   ├── 01. Los Santos Rock Radio/         a station: "NN. Name" - the number only sorts them
│   │   ├── Artist - Title.mp3             the songs
│   │   ├── ...
│   │   └── Station Audio & Extras/        optional - makes it a full station with audio between songs
│   │       ├── Idents/
│   │       ├── DJ Talk/
│   │       ├── Song Intros & Outros/      "<anything> DJ Intro - Artist - Title.mp3" / "... DJ Outro - ..."
│   │       ├── Ads & News Intros/         the DJ's lines into the ad break
│   │       ├── Talk & Segments/
│   │       └── Time of Day/               "... (Morning).mp3", "(Afternoon)", "(Evening)", "(Night)"
│   └── ...
└── GTA III (2001)/
    └── 01. Flashback 95.6/
        └── Flashback 95.6.mp3             one long broadcast: looped on the clock
```

Each station is played according to what's in its folder:

| A station with... | plays like... |
|---|---|
| songs and any of Idents / DJ Talk / Song Intros & Outros | a full GTA station: idents every few songs, DJ chatter, each song's own intro / outro, ad breaks with the game's (or shared) ads and news, talk segments. |
| mostly songs (6 or more) | songs in a shuffled order, a new order each time round. |
| Talk & Segments and shows | a talk station: its shows in order, with talk clips between them. |
| files all named "`<Station> - ...`" | a **podcast**: not live - the page lists its episodes, played from the start (or where you stopped), with seeking. |
| one file | a full broadcast (the older games' stations), looped on the clock. |
| anything else | its files in order. |

- **Night versions:** any clip with `(Night)` in its name plays only from 20:00 to 06:00; the others by day.
- **Silence** at the start or end of a rip is measured once and skipped, so there's no dead air between tracks.
- **Mixes:** files named `... [stem N].mp3` are skipped; the full mix plays.
- **New or changed files:** Settings → **Scan for new files** (or the nightly scan, if switched on). Only stations
  that changed get new schedules.

### Song info, covers and lyrics

Settings → **Look up song info** finds each song's album, year, cover and lyrics, from Apple's iTunes Search,
Deezer, MusicBrainz and [LRCLIB](https://lrclib.net) (and Last.fm, with a key) - each asked once, slowly, in the
background, and kept in the cache. Switch on **Save song info next to the songs** to also write them beside each
song as `Artist - Title.json`, `.jpg` and `.lrc` - so they stay with your music and other players can use them. That's
the only thing the radio ever writes to your music folder (it's off unless you switch it on, and an MP3 is never
changed).

### Artwork

Drop a logo per station into `cache/art/stations/<station-id>.jpg` (or `.png` / `.webp`) and a logo per game into
`cache/art/games/<game-id>.png`; the station id is in each station's link (`/listen/<station-id>.mp3`). Stations
without one get a drawn title tile.

## Troubleshooting

- **The log:** `docker logs wavelength`. Each player that tunes in is logged with its device and connection
  (`iPhone (iOS 18.2, Home Screen app), via Tailscale, screen locked`), and a player that reconnects says why
  (`drift`, `waited 6 s`, `error`...). Times are in the radio's time zone.
- **Report a problem:** the button at the bottom of Now Playing (and in Settings → Problems) writes the moment, the
  device, the station and the player's last events (waits, stalls, reconnects, how much it had buffered) to the
  log and to `cache/reports.jsonl` - tap it right when the sound stutters or stops.
- **"Behind the clock" / "slow read" in the log:** the music folder (often a NAS) was slow to hand over a file.
- **A station is missing:** it's still being worked out after a scan (the page shows the rest meanwhile), or its
  folder has no MP3s.
- **`RADIO_DEBUG=1`** in the environment logs every track change with its timing.

## How it works

`app/server.py` is a single Python file using only the standard library (plus `ffmpeg` in the image, for the one-time
clip conversion and silence measuring). It:

1. reads the music folder into a library (saved to `cache/library.json`, so a restart doesn't read it again);
2. works out each station's timeline from 1 January 2026 in cycles - each cycle is the station's songs in a
   seeded random order with its station audio between them - so the same moment always plays the same thing;
   timelines are saved in `cache/schedules/` and only redone when a station's files or the schedule code change;
3. streams a station by finding what's on at "now" and sending MP3 frames from that point, 15 seconds ahead of the
   clock, then in step with it.

`app/static/index.html` is the whole page - no build step.

The page and API:

| Path | |
|---|---|
| `/` | the page |
| `/listen/<station>.mp3` | a live station (add `Icy-MetaData: 1` for song titles in the stream) |
| `/stations.m3u` | playlist of every live station |
| `/api/stations` | every station with what's on now |
| `/api/podcast/<station>`, `/episode/<station>/<n>.mp3` | a podcast's episodes |
| `/api/prefs` | the page's settings (GET / POST) |
| `/api/scan`, `/api/rebuild`, `/api/jobs` | Settings' jobs (POST to start; GET for progress) |
| `/api/report` | "Report a problem" (POST) |
| `/api/health` | the version and whether it's up - Docker's health check uses it |
| `/api/brand/logo` | a new logo (POST `{"image": "<data URL>"}`, or `{"reset": true}`) |
| `/api/library` | the library editor's view: every collection and station, hidden ones too, with what's been changed |
| `/api/overrides` | the editor's changes, kept apart from the music folder (GET / POST): `{"stations": {"<id>": {"name", "kind", "genre", "order", "hidden"}}, "collections": {"<folder name>": {"name", "year", "hidden"}}}` - `""` / `null` / `false` puts one back. A station's id is in its link |
| `/api/art/station`, `/api/art/collection` | a logo from the editor (POST `{"id"` or `"collection", "image": "<data URL>"}`, or `"reset": true`) |
| `/api/plugins` | installed plugins; `/api/plugins/available` lists what the sources offer; POST `/api/plugins/install`, `uninstall`, `enable`, `settings` and `sources` change them; POST `/api/restart` restarts the radio |
| `/api/plugin/<id>/…` | a server plugin's own routes |
| `/custom.css`, `/custom.js` | your own CSS / JavaScript; `/api/custom` reads and saves them (GET / POST `{"css", "js"}`) |
| `/api/webhooks` | the webhooks (GET / POST `{"hooks": [{"url", "format": "json" \| "discord", "events": [...], "enabled"}]}`); `/api/webhooks/test` sends a test (POST `{"id"}`) |

## Releasing (for the maintainer)

Each release is a Docker image built by GitHub Actions (`.github/workflows/docker-publish.yml`) for Intel / AMD and ARM:

1. Set `VERSION` at the top of `app/server.py` (e.g. `1.1.0`) and add the changes to `CHANGELOG.md`.
2. Commit and push, then tag and push the tag:
   ```sh
   git tag v1.1.0
   git push origin v1.1.0
   ```
3. The workflow checks the tag matches `VERSION`, then publishes `ghcr.io/opensourceluffy/wavelength` as `1.1.0`,
   `1.1`, `1` and `latest` (Actions tab → "Publish the Docker image" shows progress).

The first time: on GitHub, open your profile → **Packages** → `wavelength` → Package settings, and set its visibility to
**Public** so people can pull it without signing in (a package from a private repository starts private). "Run
workflow" on the Actions page publishes the current code as `edge`, for testing.

## License

The code is [MIT](LICENSE)-licensed.

## Not included

GTA and its radio stations, music, DJ lines and logos belong to Rockstar Games and the music's owners. This project
is only the player: it contains no audio, logos or game files, and doesn't download any.
