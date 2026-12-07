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
- Station changes kept apart from the music folder (`/api/overrides`: a station's name, or hidden) - the base for the
  library editor; a station's id stays the same however it's renamed, so favorites and schedules keep.
- An optional `ADMIN_PASSWORD`: with it, changing settings, favorites, jobs or the Last.fm key needs the password
  (once per device); listening stays open.
- Docker image for Intel / AMD and ARM; runs as `PUID` / `PGID` (default 1000), time zone from `TZ`, health check at
  `/api/health`.
- Troubleshooting: every listener is logged with its device and connection, reconnects say why, and
  "Report a problem" notes the moment and the player's last events.
