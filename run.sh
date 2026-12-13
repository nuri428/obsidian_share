#!/usr/bin/env bash
# obsidian-share 로컬 실행: .env를 읽고, gh 로그인 토큰을 GIT_PAT_MAIN으로 주입해 서버를 띄웁니다.
# 사용: ./run.sh            (포그라운드)   ./run.sh --bg   (백그라운드, 로그는 data/server.log)
set -euo pipefail
cd "$(dirname "$0")"

[ -f .env ] || { echo "error: .env가 없습니다 (SECRET_KEY, BASE_URL, DATA_DIR 등을 설정하세요)" >&2; exit 1; }

# BASE_URL의 호스트/포트와 같은 주소에 바인드합니다. (다른 주소로 오는 콘솔 요청은 403이므로 둘이 같아야 합니다)
BASE_URL="$(grep -E '^BASE_URL=' .env | tail -1 | cut -d= -f2-)"
HOSTPORT="${BASE_URL#*://}"; HOSTPORT="${HOSTPORT%%/*}"
HOST="${HOSTPORT%%:*}"
PORT="${HOSTPORT##*:}"; [ "$PORT" = "$HOSTPORT" ] && PORT=8000
[ "$HOST" = "localhost" ] && HOST=127.0.0.1

# Tailscale 주소라면 이 맥이 실제로 그 IP를 갖고 있는지 확인합니다.
if [[ "$HOST" == 100.* ]] && ! ifconfig 2>/dev/null | grep -q "inet $HOST "; then
  echo "error: $HOST 가 이 기기에 없습니다. Tailscale이 켜져 있는지 확인하세요." >&2; exit 1
fi

# 이미 떠 있으면 중복 실행하지 않습니다.
if lsof -iTCP:"$PORT" -sTCP:LISTEN -nP >/dev/null 2>&1; then
  echo "error: 포트 $PORT 가 이미 사용 중입니다. (pkill -f 'obsidian-share run' 로 종료)" >&2; exit 1
fi

# PAT: 셸에 남은 GH_TOKEN은 무시하고 gh 키체인 로그인 토큰만 씁니다. 파일이나 .env에는 쓰지 않습니다.
if TOKEN="$(env -u GH_TOKEN gh auth token 2>/dev/null)" && [ -n "$TOKEN" ]; then
  export GIT_PAT_MAIN="$TOKEN"
  export GIT_PAT_ALLOWED_HOSTS="${GIT_PAT_ALLOWED_HOSTS:-github.com}"
else
  echo "warn: gh 로그인 토큰이 없어 git 동기화가 비활성입니다. (gh auth login)" >&2
fi

echo "obsidian-share: http://$HOST:$PORT  (BASE_URL=$BASE_URL)"
if [ "${1:-}" = "--bg" ]; then
  mkdir -p data
  nohup uv run obsidian-share run --host "$HOST" --port "$PORT" > data/server.log 2>&1 &
  echo "백그라운드 실행 pid=$!  로그: data/server.log"
else
  exec uv run obsidian-share run --host "$HOST" --port "$PORT"
fi
