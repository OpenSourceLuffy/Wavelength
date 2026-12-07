# Wavelength: your own radio stations, live, from your music folder - streamed only while someone listens (see README.md)
FROM python:3.12-alpine
RUN apk add --no-cache ffmpeg tzdata su-exec
COPY app /app
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh
# PUID / PGID: the user the radio runs as - its cache (and song side files, if switched on) belong to them.
# TZ: the radio's time zone (schedules, night-time DJ lines, the log).
# MEDIA_ROOTS: where more music can come from (the editor's Music folders and hand-made stations) - mount folders
# under /media, e.g. -v "/nas/More Music:/media/more"
ENV MUSIC=/music MEDIA_ROOTS=/media CACHE=/cache PORT=8781 PUID=1000 PGID=1000 TZ=UTC PYTHONDONTWRITEBYTECODE=1
EXPOSE 8781
# (answers as soon as the server is up - the first read of a big library takes minutes, but it's healthy meanwhile)
HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --retries=3 \
  CMD wget -qO- "http://127.0.0.1:${PORT}/api/health" >/dev/null || exit 1
LABEL org.opencontainers.image.title="Wavelength" \
      org.opencontainers.image.description="Your own radio stations, always on air, from your music folder" \
      org.opencontainers.image.source="https://github.com/OpenSourceLuffy/Wavelength" \
      org.opencontainers.image.licenses="MIT"
ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["python", "-u", "/app/server.py"]
