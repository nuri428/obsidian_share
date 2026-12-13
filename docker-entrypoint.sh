#!/bin/sh
# Start as root only to align the container user with the host user that owns the mounted vault
# (PUID/PGID), fix ownership of the app's own data volume, then drop privileges for good.
set -eu

if [ "$(id -u)" = "0" ]; then
  PUID="${PUID:-1000}"
  PGID="${PGID:-1000}"
  groupmod --non-unique --gid "$PGID" app
  usermod --non-unique --uid "$PUID" --gid "$PGID" app
  # /data belongs to the app; the vault mounts belong to the host user and are never chowned
  if [ "$(stat -c %u /data)" != "$PUID" ]; then
    chown -R "$PUID:$PGID" /data
  fi
  exec gosu app "$@"
fi
exec "$@"
