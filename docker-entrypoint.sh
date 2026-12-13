#!/bin/sh
# Start as root only to align the container user with the host user that owns the mounted vault
# (PUID/PGID), fix ownership of the app's own data volume, then drop privileges for good.
set -eu

if [ "$(id -u)" = "0" ]; then
  PUID="${PUID:-1000}"
  PGID="${PGID:-1000}"
  # numbers only, and never root: PUID=0 would run the whole app (and every git command) as root
  case "$PUID$PGID" in
    ""|*[!0-9]*) echo "refusing to start: PUID and PGID must be plain numbers" >&2; exit 64 ;;
  esac
  # "007" is 7, not octal and not different from "7": normalise, and read an all-zero id as root
  PUID="$(printf '%s' "$PUID" | sed 's/^0*//')"
  PGID="$(printf '%s' "$PGID" | sed 's/^0*//')"
  if [ -z "$PUID" ] || [ -z "$PGID" ]; then
    echo "refusing to start: PUID/PGID 0 would run the app as root; use the id of the user that owns the vault" >&2
    exit 64
  fi
  groupmod --non-unique --gid "$PGID" app
  usermod --non-unique --uid "$PUID" --gid "$PGID" app
  # /data belongs to the app; the vault mounts belong to the host user and are never chowned
  if [ "$(stat -c %u /data)" != "$PUID" ]; then
    chown -R "$PUID:$PGID" /data
  fi
  exec gosu app "$@"
fi
exec "$@"
