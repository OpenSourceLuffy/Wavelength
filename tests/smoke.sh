#!/bin/sh
# Smoke test: starts the image with a small made-up library (test tones) and checks that the radio comes up and
# its main addresses work - the page, the API, a live stream, the playlist, the TV guide, and the DJ-over join test.
# Run by the workflow before an image is published; also by hand: sh tests/smoke.sh <image>
set -eu
IMG="${1:-wavelength:test}"
PORT="${PORT:-18781}"
NAME="wavelength-smoke-$$"
DIR="$(mktemp -d)"
B="http://127.0.0.1:$PORT"
fail() { echo "FAIL: $*"; echo "--- the radio's log:"; docker logs "$NAME" 2>&1 | tail -40; exit 1; }
cleanup() { docker rm -f "$NAME" >/dev/null 2>&1 || true; rm -rf "$DIR" 2>/dev/null || true; }
trap cleanup EXIT

ST="Test Collection (2024)/Test FM"
mkdir -p "$DIR/music/$ST/Station Audio & Extras/Idents" "$DIR/music/$ST/Station Audio & Extras/Song Intros & Outros" "$DIR/cache"
tone() {   # frequency, seconds, file (inside the music folder) - made with the image's own ffmpeg
  docker run --rm --entrypoint ffmpeg -v "$DIR/music:/m" "$IMG" -v error -y -f lavfi -i "sine=f=$1:d=$2" \
    -ar 48000 -ac 2 -c:a libmp3lame -b:a 192k "/m/$3"
}
for i in 1 2 3 4 5 6; do tone $((300 + i * 40)) 60 "$ST/Artist $i - Song $i.mp3"; done
tone 900 3 "$ST/Station Audio & Extras/Idents/Test FM - Ident 01.mp3"
tone 700 4 "$ST/Station Audio & Extras/Song Intros & Outros/Test FM - DJ Intro - Artist 1 - Song 1 01.mp3"
echo "library made"

docker run -d --name "$NAME" -p "$PORT:8781" -e PUID=0 -v "$DIR/music:/music" -v "$DIR/cache:/cache" "$IMG" >/dev/null
wait_for() {   # seconds, description, shell test
  n=0
  until sh -c "$3" >/dev/null 2>&1; do
    n=$((n + 1)); [ "$n" -gt "$1" ] && fail "$2"; sleep 1
  done
  echo "ok: $2"
}
wait_for 90 "the radio answers /api/health" "curl -sf $B/api/health"
wait_for 180 "the station is ready" "curl -sf $B/api/stations | grep -q '\"pending\": 0' && curl -sf $B/api/stations | grep -q 'test-collection-test-fm'"
curl -sf "$B/" | grep -q "<title" || fail "the page doesn't load"; echo "ok: the page loads"
curl -sf "$B/stations.m3u" | grep -q 'tvg-id="test-collection-test-fm"' || fail "the playlist"; echo "ok: the playlist"
curl -sf "$B/guide.xml" | grep -q "<programme" || fail "the TV guide"; echo "ok: the TV guide"
bytes="$(curl -s -m 6 "$B/listen/test-collection-test-fm.mp3" | wc -c | tr -d ' ')"
[ "$bytes" -gt 50000 ] || fail "the stream sent only $bytes bytes"; echo "ok: the stream ($bytes bytes in 6 s)"
wait_for 180 "the DJ-over join test passes" "docker logs $NAME 2>&1 | grep -q 'join test with .* passed'"
if docker logs "$NAME" 2>&1 | grep -q "Traceback"; then fail "an error in the log"; fi
echo "ok: no errors in the log"
echo "smoke test passed"
