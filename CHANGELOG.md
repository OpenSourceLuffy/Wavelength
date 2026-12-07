# Changelog

Newest first. Each version is a `vX.Y.Z` tag and a Docker image `ghcr.io/opensourceluffy/wavelength:X.Y.Z`.

## 1.0.0 (2026-12-07)

The first release - as **Wavelength**: any music, your own name and logo; **GTA mode** brings the GTA touches.

- Live radio stations from your own music folder: every station follows its own schedule from 1 January 2026,
  streams only while someone listens, and sends MP3 frames as they are (no transcoding).
- Station audio between songs - idents, DJ chatter, each song's own DJ intro and outro, ad breaks with commercials
  and news, talk segments, time-of-day and night-time lines - with Off / Less / Normal / More in Settings.
- Talk stations, full looping broadcasts for the older games, and podcasts on demand.
- An Apple Music-style page: shelves per game, Now Playing with cover, album, year, lyrics, Up Next and Recently
  Played, lock-screen and CarPlay controls, favorites, game and station themes. Add it to an iPhone's Home Screen.
- Song info, covers and lyrics from Apple, Deezer, MusicBrainz, LRCLIB and (with a key) Last.fm, kept in the cache;
  "Save song info next to the songs" (off by default) also writes them beside each MP3.
- Settings → Your radio: the radio's name and logo (an uploaded picture becomes the app's icon in every size), and
  GTA mode - the GTA games' themes, GTA VI / GTA V first with the older games under Classics, GTA wording, the GTA
  icon and name. Off, each collection gets its own shelf.
- The library editor (Settings → Library): rename collections and stations, give them logos, set a collection's year,
  a station's type (Full station, Shuffle, Talk, Podcast, In order, Looping broadcast - a new type gets a new timetable
  within seconds) and genre, reorder a collection's stations, hide either. Kept apart from the music folder, which is
  never touched; a station keeps its favorites and schedule however it's renamed.
- More music: add more music folders, and make stations of your own from any folders (with their subfolders - an
  Artist / Album / tracks tree works, songs named from the folders) and `.m3u` playlists, with optional folders of
  station audio (idents, DJ talk, ads...). Only the music folder and `MEDIA_ROOTS` (`/media` in Docker) can be used.
- Your own themes (Settings → More themes): pick four colours - background, surface, text, accent - with a live
  preview; the rest of the palette is worked out from them. Export one as a small file to share; import others'.
- Settings → Advanced: your own CSS and JavaScript, added to the page on every device (`/?safe=1` leaves them out),
  and webhooks - JSON (Home Assistant, Node-RED, scripts) or Discord messages for a new song on a station someone's
  listening to, a listener tuning in or out, and a problem reported, with a **Send a test** button.
- Plugins (Settings → Plugins), like Stash's and Jellyfin's: Installed / Available / Sources. A plugin can have a
  page part (JavaScript and CSS in the browser, with a `window.wavelength` API) and a server part (Python loaded at
  start, with events, its own API routes and settings). The radio can restart itself from the page.
  The official source is [Wavelength-plugins](https://github.com/OpenSourceLuffy/Wavelength-plugins).
- An optional `ADMIN_PASSWORD`: with it, changing settings, favorites, jobs or the Last.fm key needs the password
  (once per device); listening stays open.
- Docker image for Intel / AMD and ARM; runs as `PUID` / `PGID` (default 1000), time zone from `TZ`, health check at
  `/api/health`.
- Troubleshooting: every listener is logged with its device and connection, reconnects say why, and
  "Report a problem" notes the moment and the player's last events.
