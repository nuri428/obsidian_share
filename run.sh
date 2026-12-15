#!/usr/bin/env bash
# obsidian-share 로컬 실행: .env를 읽고, gh 로그인 토큰을 GIT_PAT_MAIN으로 주입해 서버를 띄웁니다.
#
#   ./run.sh                 포그라운드 (Ctrl+C로 종료)
#   ./run.sh --bg            백그라운드, 로그는 data/server.log
#   ./run.sh --funnel        서버를 띄운 뒤 Tailscale Funnel을 켭니다 (아래 "Funnel")
#   ./run.sh --funnel-only   서버는 건드리지 않고 Funnel/Serve 설정만 (다시) 적용합니다 (launchd로 서버를 띄운 경우)
#   ./run.sh --funnel-off    Funnel/Serve 설정을 지우고 끝냅니다 (서버는 건드리지 않습니다)
#   ./run.sh --pull          실행 중인 서버에 GitHub pull(동기화)을 지금 하라고 요청하고 끝냅니다 (SIGUSR1)
#   ./run.sh --funnel --bg   백그라운드로 띄우고 Funnel도 켭니다
#
# 바인드 주소: .env의 BIND_HOST / BIND_PORT. 없으면 BASE_URL의 호스트/포트를 씁니다.
#
# Funnel (인터넷에서 ChatGPT 등이 /mcp에 접속):
#   https://<기기>.<tailnet>.ts.net        443   Funnel(공개)   /mcp 만 앱에 연결. 다른 경로는 404
#                                                      (OAUTH_ENABLED=1이면 OAuth 엔드포인트도: /.well-known/oauth-*, /authorize, /token, /register, /revoke)
#   https://<기기>.<tailnet>.ts.net:8443   8443  Serve(tailnet 전용)  앱 전체(콘솔 포함)
#   .env 예:  BASE_URL=https://<기기>.<tailnet>.ts.net
#             EXTRA_ORIGINS=https://<기기>.<tailnet>.ts.net:8443,http://<tailscale ip>:8000
#             BIND_HOST=<tailscale ip>   TRUSTED_PROXIES=<tailscale ip>
#   Tailscale 관리 콘솔에서 MagicDNS + HTTPS Certificates, ACL의 funnel 속성이 먼저 켜져 있어야 합니다.
set -euo pipefail
cd "$(dirname "$0")"

TS="$(command -v tailscale || echo /Applications/Tailscale.app/Contents/MacOS/Tailscale)"
FUNNEL=0; FUNNEL_OFF=0; FUNNEL_ONLY=0; BG=0; PULL=0
for arg in "$@"; do
  case "$arg" in
    --bg) BG=1 ;;
    --funnel) FUNNEL=1 ;;
    --funnel-off) FUNNEL_OFF=1 ;;
    --funnel-only) FUNNEL_ONLY=1 ;;
    --pull) PULL=1 ;;
    -h|--help) sed -n '2,21p' "$0"; exit 0 ;;
    *) echo "error: 알 수 없는 옵션 $arg (--bg, --funnel, --funnel-only, --funnel-off, --pull)" >&2; exit 2 ;;
  esac
done

if [ "$FUNNEL_OFF" = 1 ]; then
  "$TS" funnel reset && "$TS" serve reset
  echo "Funnel/Serve 설정을 지웠습니다."; exit 0
fi

if [ "$PULL" = 1 ]; then
  # 서버는 SIGUSR1을 받으면 모든 볼트의 동기화 루프를 깨웁니다 (같은 사용자만 보낼 수 있어 인증이 필요 없습니다).
  PID="$(pgrep -f 'obsidian-share run' | head -1 || true)"
  [ -n "$PID" ] || { echo "error: 실행 중인 서버가 없습니다. (./run.sh --bg)" >&2; exit 1; }
  kill -USR1 "$PID"
  echo "동기화를 요청했습니다 (pid $PID). 결과는 data/server.log 또는 obsidian_vault_status의 sync 항목에서 확인하세요."
  exit 0
fi

[ -f .env ] || { echo "error: .env가 없습니다 (SECRET_KEY, BASE_URL, DATA_DIR 등을 설정하세요)" >&2; exit 1; }
env_get() { grep -E "^$1=" .env | tail -1 | cut -d= -f2- || true; }

BASE_URL="$(env_get BASE_URL)"
HOSTPORT="${BASE_URL#*://}"; HOSTPORT="${HOSTPORT%%/*}"
HOST="$(env_get BIND_HOST)"; PORT="$(env_get BIND_PORT)"
[ -n "$HOST" ] || HOST="${HOSTPORT%%:*}"
if [ -z "$PORT" ]; then
  PORT="${HOSTPORT##*:}"; [ "$PORT" = "$HOSTPORT" ] && PORT=8000
fi
[ "$HOST" = "localhost" ] && HOST=127.0.0.1

# Tailscale 주소라면 이 맥이 실제로 그 IP를 갖고 있는지 확인합니다.
if [[ "$HOST" == 100.* ]] && ! ifconfig 2>/dev/null | grep -q "inet $HOST "; then
  echo "error: $HOST 가 이 기기에 없습니다. Tailscale이 켜져 있는지 확인하세요." >&2; exit 1
fi
# BASE_URL이 https 주소인데 바인드 주소를 못 정했다면 (호스트가 도메인) 멈춥니다.
if [[ ! "$HOST" =~ ^[0-9.]+$ ]]; then
  echo "error: 바인드 주소를 정할 수 없습니다 ('$HOST'). .env에 BIND_HOST=<IP>를 지정하세요." >&2; exit 1
fi

# --funnel-only: 서버 없이 Funnel/Serve 설정만 적용하고 끝냅니다 (함수는 아래에 정의돼 있어 호출만 뒤로 미룹니다)
# 이미 떠 있으면 중복 실행하지 않습니다.
if [ "$FUNNEL_ONLY" != 1 ] && lsof -iTCP:"$PORT" -sTCP:LISTEN -nP >/dev/null 2>&1; then
  echo "error: 포트 $PORT 가 이미 사용 중입니다. (pkill -f 'obsidian-share run' 로 종료)" >&2; exit 1
fi

# PAT: 셸에 남은 GH_TOKEN은 무시하고 gh 키체인 로그인 토큰만 씁니다. 파일이나 .env에는 쓰지 않습니다.
if TOKEN="$(env -u GH_TOKEN gh auth token 2>/dev/null)" && [ -n "$TOKEN" ]; then
  export GIT_PAT_MAIN="$TOKEN"
  export GIT_PAT_ALLOWED_HOSTS="${GIT_PAT_ALLOWED_HOSTS:-github.com}"
else
  echo "warn: gh 로그인 토큰이 없어 git 동기화가 비활성입니다. (gh auth login)" >&2
fi

enable_funnel() {
  # Funnel은 포트 단위로 공개됩니다. 443에는 /mcp 핸들러만 만들고(다른 경로 404),
  # 앱 전체(콘솔)는 Funnel이 아닌 8443 Serve(tailnet 전용)에 둡니다.
  "$TS" serve reset >/dev/null; "$TS" funnel reset >/dev/null
  "$TS" serve --bg --https=8443 "http://$HOST:$PORT"
  "$TS" funnel --bg --https=443 --set-path=/mcp "http://$HOST:$PORT/mcp"
  # OAUTH_ENABLED=1: the endpoints OpenAI's servers call (discovery, registration, authorize, token). The consent page
  # and the console stay on :8443 (tailnet only): /authorize only validates the request and redirects the browser there.
  if [[ "$(env_get OAUTH_ENABLED | tr '[:upper:]' '[:lower:]')" =~ ^(1|true|yes|on)$ ]]; then
    for path in /.well-known/oauth-protected-resource /.well-known/oauth-authorization-server /authorize /token /register /revoke; do
      "$TS" funnel --bg --https=443 --set-path="$path" "http://$HOST:$PORT$path"
    done
  fi
  "$TS" funnel status
}

if [ "$FUNNEL_ONLY" = 1 ]; then enable_funnel; exit 0; fi

echo "obsidian-share: http://$HOST:$PORT  (BASE_URL=$BASE_URL)"
if [ "$BG" = 1 ] || [ "$FUNNEL" = 1 ]; then
  mkdir -p data
  nohup uv run obsidian-share run --host "$HOST" --port "$PORT" > data/server.log 2>&1 &
  echo "백그라운드 실행 pid=$!  로그: data/server.log"
  if [ "$FUNNEL" = 1 ]; then
    for _ in $(seq 1 30); do curl -fs -o /dev/null "http://$HOST:$PORT/healthz" && break; sleep 1; done
    enable_funnel
  fi
else
  exec uv run obsidian-share run --host "$HOST" --port "$PORT"
fi
