#!/bin/sh
# Runs the radio as the PUID / PGID user (default 1000:1000), so what it writes - its cache, and song side files
# if they're switched on - belongs to that user, not root (the usual way on a NAS). PUID=0 keeps it root.
set -e
PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
if [ "$(id -u)" != "0" ] || [ "$PUID" = "0" ]; then
  exec "$@"   # (already a normal user - e.g. docker run --user - or asked to stay root)
fi
group="$(getent group "$PGID" | cut -d: -f1)"
if [ -z "$group" ]; then
  addgroup -g "$PGID" radio
  group=radio
fi
if ! getent passwd "$PUID" >/dev/null; then
  adduser -D -H -h /cache -s /sbin/nologin -u "$PUID" -G "$group" radio
fi
mkdir -p "$CACHE"
# (the cache is the radio's: anything in it not yet theirs is handed over - quick after the first start)
find "$CACHE" \( ! -user "$PUID" -o ! -group "$PGID" \) -exec chown "$PUID:$PGID" {} + 2>/dev/null || true
exec su-exec "$PUID:$PGID" "$@"
