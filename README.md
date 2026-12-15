# obsidian-share

> **비공식 프로젝트입니다.** Obsidian, Claude, Codex, GitHub 등 이 문서에 나오는 제품 이름은 각 소유자의 것이며, 이 프로젝트는 그 어느 쪽과도 제휴·후원·승인 관계가 없습니다. "Obsidian 볼트"는 Obsidian 앱이 쓰는 Markdown 폴더 형식을 가리킬 뿐입니다.

Git으로 관리되는 **Obsidian 볼트**를 한 곳에서 공유합니다.

- **방문자**: 고정 주소의 웹사이트에서 **그래프 뷰와 Markdown 렌더링 노트**를 읽기 전용으로 봅니다. 공개로 지정한 노트만 보입니다.
- **관리자**: 로그인한 콘솔에서 Git 주소, 동기화 간격, 공개 규칙, 테마, 사용자, MCP 토큰을 관리합니다.
- **에이전트(Claude Code / Codex)**: 발급받은 access token으로 **MCP**를 통해 볼트를 조회·검색·생성·수정·이동·삭제합니다. 공개/비공개와 무관하게 전체 볼트를 다룹니다.
- 모든 변경은 **git commit**으로 남고, Obsidian 앱에서 한 변경은 주기적 pull로 반영됩니다. 단일 원천은 git입니다.

```
방문자 ──▶ /            공개 웹 (그래프, 노트, 검색)        ┐
관리자 ──▶ /admin       관리 콘솔 (세션 + CSRF)              ├─ FastAPI 프로세스 1개
에이전트 ─▶ /mcp        MCP (Bearer 토큰, 요청마다 검증)      ┘     │
                                                          SQLite(app.db)   볼트 작업 트리(git)
```

## 빠른 시작 (로컬)

```bash
uv sync
export SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
export SETUP_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
export VAULT_PATH=~/Obsidian/MyVault          # 이미 clone된 볼트: 다시 clone하지 않고 그대로 씁니다
export VAULTS_ROOT=~/Obsidian                 # 콘솔에서 고를 수 있는 볼트의 허용 루트 (계속 설정해 두세요: 지우면 그 경로의 볼트를 못 불러옵니다)
export BASE_URL=http://localhost:8000          # 브라우저에 입력하는 주소와 같아야 합니다 (localhost와 127.0.0.1은 둘 다 됩니다)
uv run obsidian-share run                      # http://localhost:8000
```

1. `http://localhost:8000/admin/setup`에서 `SETUP_TOKEN`과 함께 **첫 관리자**를 만듭니다. 이후 `SETUP_TOKEN`은 지워도 됩니다.
2. 콘솔에서 볼트, 공개 규칙, 테마를 확인합니다. **기본 정책은 opt-in**이라, 노트에 `publish: true`(또는 `#public`)를 써야 공개됩니다.
3. **MCP 토큰** 메뉴에서 토큰을 만들면 Claude/Codex 설정이 채워진 상태로 한 번만 표시됩니다.

## 서버 배포 (Docker + Caddy)

```bash
cp .env.example .env        # SECRET_KEY, BASE_URL, SETUP_TOKEN, DOMAIN, HOST_VAULT_DIR, PUID/PGID 를 채웁니다
docker compose up -d --build
```

- **Caddy**가 80/443에서 HTTPS 인증서를 자동 발급하고 앱으로 프록시합니다. 앱 포트는 밖으로 열리지 않습니다.
- 이미 clone된 볼트는 `HOST_VAULT_DIR`로 마운트됩니다(`/vaults/main`, 첫 실행에 기본 볼트로 자동 등록). `PUID/PGID`를 그 폴더 소유자와 맞추면 git의 `dubious ownership` 오류가 없습니다.
- 앱 컨테이너는 root로 시작해 uid만 맞춘 뒤 **권한을 내립니다**(`gosu`). `cap_drop: ALL`(필요한 3개만 추가), `no-new-privileges`가 적용됩니다.
- **Git 원격은 `https://` 주소만 지원합니다**(접근 토큰 PAT 사용). `git@github.com:...` 같은 ssh 주소는 서버에 키와 known_hosts를 줄 방법이 아직 없어서 인증할 수 없습니다. 이미 ssh로 clone한 폴더를 마운트했다면 `git remote set-url origin https://github.com/OWNER/REPO.git`로 바꿔 주세요. 콘솔은 ssh 주소를 입력 단계에서 거절합니다.
- **PAT**: 콘솔에 입력하면 암호화되어 DB에 저장됩니다. Docker secret으로 주려면 `secrets/git_pat_main.txt`(볼트 slug가 `main`일 때. 다른 slug는 `docker-compose.pat.yml`을 복사해 파일 이름을 바꾸세요)를 만들고
  `docker compose -f docker-compose.yml -f docker-compose.pat.yml up -d` 로 실행하세요. 우선순위는 **secret 파일 > 환경변수(`GIT_PAT_<SLUG>`) > 콘솔 값**이며, PAT는 URL이나 `.git/config`에 저장되지 않습니다. **secret 파일과 환경변수 토큰은 호스트 정보가 없어서, `GIT_PAT_ALLOWED_HOSTS`(예: `github.com`)에 적은 호스트로만 전달됩니다. 목록이 없으면 쓰이지 않습니다.** 콘솔에 입력한 값은 입력할 때의 호스트와 함께 저장되어 그 호스트로만 전달되고, 호스트(또는 로컬 볼트의 폴더)를 바꾸면 지워집니다.
- `BASE_URL`은 compose가 `https://${DOMAIN}`으로 정해 줍니다(`.env`에는 `DOMAIN`만 맞으면 됩니다). 앱 컨테이너는 `init`과 `stop_grace_period: 30s`로 종료 신호를 받아, 진행 중인 git 명령을 약 12초 안에 멈추고 끝납니다.
- `/admin`을 사내망으로만 열고 싶으면 `Caddyfile`의 주석 처리된 `@console`/`@outsiders` 블록을 켜세요.

## Tailscale Funnel로 /mcp만 공개 (ChatGPT 등 외부 클라이언트)

Tailscale 주소(`100.x`)는 tailnet 밖에서 닿지 않으므로, 인터넷의 MCP 클라이언트를 붙이려면 `/mcp`만 Funnel로 공개합니다. 관리 콘솔에서 **MagicDNS + HTTPS Certificates**를 켜고 ACL에 `funnel` 속성(`nodeAttrs`)을 주어야 합니다.

```
BASE_URL=https://box.your-tailnet.ts.net
EXTRA_ORIGINS=https://box.your-tailnet.ts.net:8443,http://100.64.0.1:8000
BIND_HOST=100.64.0.1
TRUSTED_PROXIES=100.64.0.1
```

```bash
./run.sh --funnel        # 서버 + Funnel(443, /mcp만) + Serve(8443, tailnet 전용 콘솔)
./run.sh --funnel-off    # 설정 해제
```

- **Funnel은 포트 단위로 공개됩니다.** 443에는 `/mcp` 핸들러만 만들어 다른 경로는 404이고, 콘솔은 Funnel이 아닌 `:8443`(tailnet 전용)으로만 엽니다.
- 세션 쿠키는 `BASE_URL`이 `https://`일 때 Secure라서, 콘솔도 https 주소(`:8443`)로 열어야 로그인됩니다. `http://100.x:8000`은 MCP 용도로만 쓰세요.
- `/mcp`는 `osk_` 토큰 하나로 보호되니, 인터넷에 열 때는 읽기 전용 토큰이나 범위를 좁힌 토큰을 쓰세요. 클라이언트가 Bearer 헤더 방식을 지원하는지 확인하세요(OAuth만 받는 클라이언트도 있습니다).

## ChatGPT 연결 (OAuth)

ChatGPT의 커스텀 MCP 커넥터는 OAuth만 지원하고 고정 `Authorization: Bearer` 헤더를 보낼 수 없습니다([OpenAI 문서](https://developers.openai.com/plugins/build/auth.md)). `OAUTH_ENABLED=1`을 켜면 서버가 OAuth 2.1 인가 서버가 되어(동적 클라이언트 등록, PKCE `S256`, 리프레시 토큰), ChatGPT가 로그인·승인 절차로 토큰을 받습니다. 기본은 **꺼져 있습니다**(켜지 않으면 OAuth 경로가 아예 없습니다). ChatGPT에 커스텀 MCP 서버를 추가할 수 있는 플랜인지는 OpenAI 도움말([Connectors in ChatGPT](https://help.openai.com/en/articles/12584461-connectors-in-chatgpt))을 확인하세요.

```
OAUTH_ENABLED=1
BASE_URL=https://box.your-tailnet.ts.net
EXTRA_ORIGINS=https://box.your-tailnet.ts.net:8443
OAUTH_CONSENT_ORIGIN=https://box.your-tailnet.ts.net:8443
```

```bash
./run.sh --funnel    # /mcp 와 OAuth 엔드포인트(/.well-known/oauth-*, /authorize, /token, /register, /revoke)를 Funnel로 공개
```

ChatGPT에서 `chatgpt.com/plugins` → **Add custom MCP server** → Server URL `https://box.your-tailnet.ts.net/mcp`, 인증 **OAuth**(등록 방식은 DCR)를 고릅니다. 연결하면 브라우저에 **승인 화면**이 열립니다.

- **승인 화면은 콘솔과 같은 로그인이 필요합니다.** `OAUTH_CONSENT_ORIGIN`을 tailnet 전용 주소(`:8443`)로 두면 로그인 화면이 인터넷에 열리지 않습니다. 승인하는 브라우저는 tailnet에 연결돼 있어야 합니다.
- 승인할 때 **권한(읽기/쓰기)과 볼트를 직접 고릅니다.** 쓰기는 관리자만 줄 수 있습니다. 기본은 읽기만 체크되어 있습니다.
- 발급되는 것은 **일반 MCP 토큰**(`osk_…`, 1시간)과 리프레시 토큰(30일, 사용할 때마다 교체)입니다. **MCP 토큰** 메뉴에 `OAuth · <클라이언트 이름>`으로 보이고, 거기서 폐기하면 갱신도 멈춥니다. 교체된 리프레시 토큰이 다시 쓰이면 그 승인 전체가 폐기됩니다.
- 클라이언트 등록은 **리디렉션 URI 허용 목록**(ChatGPT의 두 주소, 그리고 `OAUTH_EXTRA_REDIRECT_URIS`)에 있는 것만 받습니다. 아무 주소나 등록되면 승인 화면이 토큰 탈취 통로가 되기 때문입니다.
- 기존의 고정 Bearer 토큰(Claude Code 등)은 그대로 동작합니다.
- 진행 중인 승인 요청과 인가 코드는 **프로세스 메모리**에 있습니다(서버는 항상 워커 1개). 연결하는 도중에 서버를 재시작하면 ChatGPT에서 연결을 다시 시도하면 됩니다. 워커를 여러 개로 늘리면 승인이 깨집니다.

## macOS에서 로그인 시 자동 실행 (launchd)

맥에서 서버를 계속 띄워 두려면 LaunchAgent로 등록합니다. 로그인하면 `run.sh`가 서버를 시작하고, 죽으면 15초 뒤 다시 살립니다. `deploy/launchd/`의 예시 파일을 복사해 경로를 채웁니다.

```bash
sed "s|__PROJECT_DIR__|$PWD|g" deploy/launchd/com.example.obsidian-share.plist.example \
  > ~/Library/LaunchAgents/com.example.obsidian-share.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.obsidian-share.plist
```

```bash
launchctl print gui/$(id -u)/com.example.obsidian-share | head   # 상태
launchctl kickstart -k gui/$(id -u)/com.example.obsidian-share   # 재시작 (코드나 .env를 고친 뒤)
launchctl bootout gui/$(id -u)/com.example.obsidian-share        # 끄기 (자동 복구도 멈춤)
```

- 포트를 이미 쓰는 서버가 있으면 `run.sh`가 거절합니다. 수동으로 띄운 서버(`./run.sh --bg`)는 먼저 `pkill -f 'obsidian-share run'`으로 내리세요.
- **로그인한 사용자 세션**에서 실행되므로, 재부팅 후 로그인해야 시작합니다(자동 로그인을 켜 두면 재부팅만으로 올라옵니다). 키체인의 `gh` 토큰을 읽어 Git PAT로 쓰기 때문에 LaunchDaemon(로그인 전 실행)으로는 동기화가 되지 않습니다.
- 로그는 `data/server.log`입니다. Tailscale Funnel/Serve 설정은 Tailscale 데몬이 보관하므로 재부팅해도 유지됩니다.
- 처음 한 번은 `obsidian_vault_status`의 `sync.state`가 `ok`인지 확인하세요(키체인 접근 확인).

## 설정 (환경변수)

| 변수 | 필수 | 설명 |
|---|---|---|
| `SECRET_KEY` | ✅ | 32자 이상 무작위. 로그인 토큰 서명과 저장된 git 자격증명 암호화에 쓰입니다. 바꾸면 저장된 자격증명을 못 읽으니 `SECRET_KEY_PREVIOUS`(JSON 목록)로 교체하세요 |
| `BASE_URL` | | 공개 주소(기본 `http://localhost:8000`). **브라우저에 입력하는 주소와 같아야 합니다**: 다른 주소에서 오는 콘솔 요청은 403입니다(`localhost`이면 `127.0.0.1`도 허용). `https://`이면 Secure 쿠키(`__Host-`)가 켜지고, MCP의 Host/Origin 검증 기준이 됩니다. compose에서는 `DOMAIN`으로 자동 설정됩니다 |
| `SETUP_TOKEN` | 첫 실행 | 16자 이상. `/admin/setup`을 열어 첫 관리자를 만듭니다. 비어 있으면 설정은 닫혀 있습니다 |
| `DATA_DIR` | | `app.db`, 키, git 홈, 콘솔에서 clone한 볼트 (기본 `./data`) |
| `VAULTS_ROOT` | | 콘솔에서 기존 경로를 고를 수 있는 허용 루트 |
| `VAULT_PATH` | | 첫 실행에 `main` 볼트로 자동 등록할 경로 |
| `TRUSTED_PROXIES` | | 쉼표로 구분한 **IP 또는 CIDR**(호스트 이름은 거절됩니다). 여기에 속한 프록시가 보낸 `X-Forwarded-For`만 믿습니다. uvicorn 자체의 프록시 헤더 처리는 꺼져 있습니다 |
| `EXTRA_ORIGINS` | | `BASE_URL` 외에 같은 신뢰를 주는 출처(쉼표 구분, `https://host[:port]` 형태, 경로 없음). 공개 주소(Funnel)를 `BASE_URL`로 두고 콘솔은 tailnet 전용 주소로 열 때 씁니다. 쿠키의 Secure 여부는 계속 `BASE_URL`을 따릅니다. 직접 관리하는 주소만 적으세요 |
| `OAUTH_ENABLED` | | `1`이면 OAuth 2.1 인가 서버를 켭니다(ChatGPT 연결용, 위 "ChatGPT 연결 (OAuth)" 참고). 기본은 꺼짐: 꺼져 있으면 OAuth 경로가 없습니다 |
| `OAUTH_CONSENT_ORIGIN` | | 승인 화면(콘솔 로그인 필요)을 여는 주소. `BASE_URL` 또는 `EXTRA_ORIGINS` 중 하나여야 합니다. 비우면 `BASE_URL`. Funnel을 쓰면 tailnet 전용 주소(`:8443`)로 두세요 |
| `OAUTH_EXTRA_REDIRECT_URIS` | | ChatGPT 외에 등록을 허용할 리디렉션 URI(쉼표 구분, 정확히 일치, `https://` 또는 `http://localhost`) |
| `LOG_LEVEL` | | `DEBUG` / `INFO`(기본) / `WARNING` / `ERROR`. 모든 줄에 시각, 수준, 로거 이름이 붙습니다 |
| `HTTPS_PROXY`, `NO_PROXY`, `SSL_CERT_FILE`, `SSL_CERT_DIR` | | git에 그대로 전달됩니다(사내 프록시, 사설 인증서) |
| `GIT_PAT`, `GIT_PAT_ALLOWED_HOSTS` | | 모든 볼트에 쓰는 토큰. 목록에 있는 호스트로만 전달되고, 목록이 없으면 쓰지 않습니다 |
| `RATE_LIMIT_PUBLIC_PER_MINUTE` | | 공개 사이트 페이지·그래프 API, **클라이언트 주소당** 분당 요청 수 (기본 240) |
| `RATE_LIMIT_SEARCH_PER_MINUTE` | | `/api/search`, 클라이언트 주소당 (기본 30) |
| `RATE_LIMIT_MCP_READ_PER_MINUTE` | | MCP 읽기 툴, **토큰당** (기본 120) |
| `RATE_LIMIT_MCP_WRITE_PER_MINUTE` | | MCP 쓰기 툴, 토큰당 (기본 30, 쓰기는 git 커밋이라 더 낮습니다) |
| `RATE_LIMIT_MCP_IP_PER_MINUTE` | | `/mcp` 전체 요청, 주소당 (기본 600). 토큰 조회 **전에** 적용되어 잘못된 토큰 폭주를 막습니다 |

## 관리 콘솔

| 메뉴 | 역할 | 내용 |
|---|---|---|
| 볼트 | admin / operator | 기존 경로 사용 또는 Git URL로 clone, 브랜치, 동기화 간격, push 지연, 연결 테스트, 지금 동기화. **Git 주소·경로·자격증명·삭제는 admin 전용** |
| 공개 규칙 | admin / operator | 기본 정책, frontmatter 키, 공개/비공개 태그, include/exclude glob, 판정 사유가 보이는 미리보기 |
| 테마 | admin / operator | 프리셋 4종, 라이트/다크, 강조색, 사이트명, 푸터 |
| MCP 토큰 | admin / operator | 범위(read/write), 볼트 범위, 만료. 평문은 **한 번만** 표시. **write 토큰은 admin만 발급** |
| 사용자 | admin | 생성, 역할 변경, 비활성화, 비밀번호 재설정(임시), 삭제. 마지막 관리자는 보호됩니다 |
| 감사 로그 | admin | 로그인, 설정 변경, 토큰, MCP 쓰기 기록 (비밀값은 기록하지 않습니다) |

### 공개 규칙 (opt-in 기본)
충돌하면 **비공개가 이깁니다**. 우선순위: `publish: false` → 비공개 태그(`#private`, `#draft`) → exclude glob → `publish: true` → 공개 태그(`#public`, `#publish`) → include glob → 기본 정책. 비공개 노트는 웹, 그래프, 검색, 첨부에서 모두 404이고, 공개 노트 안의 비공개 링크는 일반 텍스트로 보입니다. **MCP는 이 규칙의 영향을 받지 않습니다.**

알아 둘 점:
- **읽을 수 없는 frontmatter는 비공개로 처리합니다.** YAML 오류, 닫히지 않은 `---`, 64KB 초과, 매핑이 아닌 값, 별칭(`*anchor`) 사용이 해당합니다. `publish` 키는 대소문자를 구분하지 않고, 명확한 `true`가 아닌 값(`0`, `[false]` 등)은 비공개입니다. 이런 노트는 공개 규칙 미리보기에서 사유와 함께 표시됩니다.
- **`%%Obsidian 주석%%`과 `<!-- HTML 주석 -->`은 웹, 검색, 스니펫에 나오지 않습니다**(코드 블록 안은 제외). MCP의 `read_note`는 원문 그대로 돌려줍니다.
  - 주석 안에 둔 **비공개 태그(`#private`)는 계속 효력이 있고**, 주석 안의 공개 태그(`#public`)는 효력이 없습니다. 주석과 코드 블록이 얽혀 해석이 갈리면 비공개 쪽으로 판정합니다(공개 태그는 모든 해석에서 보여야 인정).
  - frontmatter 형식이 불분명한 노트(`----`, 전각 공백이 붙은 `---`, JSON 형식 `{ ... }`, 블록 안의 `---`류 줄, 16KB 초과, 중첩이 64단계 초과)도 비공개입니다. `---`로 시작하지만 frontmatter가 아닌 노트(수평선으로 시작)는 `opt_out` 정책에서 비공개가 됩니다.
- **operator는 공개 범위를 넓히는 규칙 변경을 저장할 수 없습니다**(공개 경로·공개 태그 추가, 비공개 태그·제외 패턴 제거, frontmatter 키 변경, 기본 공개). 더 엄격하게 하는 변경은 가능합니다. 대량 삭제 가드 수치도 admin 전용입니다.
- **첨부 파일은 공개 노트가 임베드(`![[...]]`)하면 공개됩니다.** 볼트 안 어느 폴더의 이미지든 마찬가지입니다. 공개하고 싶지 않은 이미지를 공개 노트에서 참조하지 마세요.
- 노트 이미지는 `https://` 원격 주소도 허용합니다. 독자의 브라우저가 그 서버에 접속하므로, 협업자를 신뢰하지 못하면 CSP의 `img-src`에서 `https:`를 빼세요(`app.py`).

### 요청 수 제한 (rate limit)
프로세스가 하나라서 메모리 안의 토큰 버킷으로 정확하게 제한합니다(재시작하면 초기화). 버스트는 분당 한도의 1/4(최소 3)입니다. 값이 `0`이면 해당 제한이 꺼집니다.
- **공개 사이트**: 클라이언트 주소별. 정적 파일, `/healthz`, `/admin`(자체 로그인 잠금이 있음), `/mcp`(아래)는 세지 않습니다. 초과하면 `429`와 `Retry-After`를 돌려줍니다.
- **클라이언트 주소**는 `TRUSTED_PROXIES`에 속한 프록시가 보낸 `X-Forwarded-For`만 믿습니다. 신뢰하지 않는 곳에서 헤더를 위조해도 새 한도를 얻지 못합니다. 프록시 뒤에서 `TRUSTED_PROXIES`를 비워 두면 모든 방문자가 프록시 주소 하나로 보여 한도를 함께 씁니다.
- **MCP**: 도구 호출은 **토큰별**로 읽기/쓰기 버킷을 따로 씁니다. 초과하면 에이전트에게 "몇 초 기다려라"는 오류가 도구 결과로 전달되고, 그 호출은 아무것도 바꾸지 않습니다. 별도로 `/mcp` 요청 전체를 **주소별**로 제한해, 존재하지 않는 토큰을 퍼붓는 요청이 DB 조회까지 가지 못하게 합니다.

### 볼트 종류: Obsidian / LLM 위키
볼트를 만들 때 종류를 고릅니다(만든 뒤에는 바꾸지 않습니다). 코어(파일, git 동기화, 인덱스, 검색, 토큰, MCP, 공개 규칙 엔진)는 같고, 종류는 **기본값과 시작 템플릿만** 정합니다. 공개 규칙의 "비공개 우선", `confirm_public` 쓰기 가드, operator 제한은 종류와 무관하게 그대로입니다.

| | Obsidian 볼트 | LLM 위키 |
|---|---|---|
| 공개 기본값 | 기본 비공개, 노트마다 `publish: true` 또는 공개 태그 | 기본 비공개, **위키 폴더(`wiki/**`)만 공개** |
| 공개 태그 | `public`, `publish` | 없음 (폴더 안에 있다는 것이 공개 조건) |
| 비공개 태그 | `private`, `draft` | **생성 시 직접 정함** (기본 `private`) |
| 시작 템플릿 | 없음 | 선택: `wiki/index.md`, `wiki/log.md`, `SCHEMA.md`, `raw/README.md` |

LLM 위키 옵션:
- **위키 폴더**(기본 `wiki`): 이 폴더 안의 페이지만 공개됩니다. 폴더 밖(`raw/`, `SCHEMA.md` 등)은 frontmatter `publish: true`나 공개 태그가 있어도 **항상 비공개**이고, 위키 페이지가 폴더 밖 이미지를 임베드해도 그 이미지는 서빙되지 않습니다. 이 경계는 규칙 화면에서 바꿀 수 없고(위키 폴더 자체가 경계), `raw`나 `SCHEMA.md` 같은 이름은 위키 폴더로 쓸 수 없습니다.
- **비공개 태그**: 이 태그(frontmatter `tags:` 또는 본문 `#태그`)가 붙은 페이지는 **위키 폴더 안에서도 비공개**입니다. 여러 개를 쉼표로 줄 수 있고, 비공개 규칙은 항상 공개 규칙보다 우선합니다. 주석(`%% %%`) 속의 비공개 태그도 효력이 있습니다. 규칙 화면에서 나중에 바꿀 수 있습니다.
- **시작 템플릿**은 **노트가 하나도 없는, 서버가 쓸 수 있는 볼트에만** 만듭니다(기존 볼트를 덮어쓰지 않습니다). `SCHEMA.md`는 에이전트가 가장 먼저 읽을 규약 문서입니다.
- **주의**: 위키 폴더 아래에 쓰는 것은 곧 공개입니다. 쓰기 가드가 있어서 에이전트가 그 아래에 새 노트를 만들 때마다 `confirm_public=true`를 명시해야 합니다. `SCHEMA.md`가 에이전트에게 이를 안내합니다.
- MCP의 `obsidian_list_vaults`/`obsidian_vault_status`가 볼트의 `kind`와 `wiki_dir`를 알려 줍니다.

**공개 검색**은 페이지가 렌더링한 텍스트(링크 글자, 별칭, 이미지 대체 텍스트의 보이는 글자, 각주, 코드, 표)만 대상으로 하고, 링크 대상 경로·참조 정의·위키링크의 대상 이름은 찾지도 인용하지도 않습니다. 파서로 읽기에 너무 큰 노트(30만 자 초과 또는 `[` 2만 개 초과)는 공개 검색에서 제목·경로·태그로만 찾습니다(소유자의 MCP 검색은 전체 본문).

LLM 위키의 **웹 첫 화면**은 `wiki/index.md`의 내용과 "최근 업데이트"(공개 페이지만, 파일 수정 시각 최신순 10개. 새로 clone하면 모든 파일의 시각이 같아져 이름순에 가깝게 보일 수 있습니다)를 그래프 위에 보여 줍니다. 인덱스 페이지가 비공개 태그로 가려져 있으면 소개글은 표시하지 않습니다.

**위키 유지보수용 MCP 도구** (모든 볼트 종류에서 읽기 권한으로 사용 가능):
- `obsidian_recent_changes(limit, folder)`: 노트를 바꾼 최근 git 커밋(작성자, 시각, 파일별 A/M/D와 공개 여부).
- `obsidian_note_history(path)`: 한 노트의 커밋 이력(이름 변경 추적, 삭제된 노트도 가능). git 저장소가 아닌 볼트는 "no git history" 오류.
- `obsidian_vault_status`의 `publication`은 웹이 무엇을 공개하는지(공개 폴더, 비공개/공개 태그)를 알려 줍니다. 에이전트는 가장 먼저 읽어야 합니다.
- `move_note`는 다른 노트의 `[글](경로.md)` 링크를 함께 고칩니다. 링크를 고칠 때는 렌더러와 같은 파서로 **결과를 검증**해서, 링크가 아닌 텍스트(코드, 수식, 주석, 이스케이프, 참조되지 않는 정의)는 절대 수정하지 않고, 파서가 읽기에 너무 큰 노트(30만 자 초과)는 건드리지 않고 보고만 합니다. 이동 경로의 폴더 이름에 `|`는 쓸 수 없고(표 셀이 깨집니다), 대소문자만 다른 기존 노트가 있으면 이동을 거부합니다. 자동으로 고칠 수 없는 형태(예: 이름이 같은 다른 노트가 생겨 `[[위키링크]]`가 모호해지는 경우)는, 이동한 노트 자신의 링크까지 포함해 `links_not_updated`로 알려 주니 직접 수정해야 합니다. 다른 파일을 가리키던 링크가 이동한 노트로 바뀌는 경우(이동 후 링크하는 쪽 폴더에 같은 이름이 생기는 경우)도 알려 줍니다. 링크의 의미를 이동 전과 후로 비교해 판단하므로, 고쳐지지 않았지만 여전히 같은 파일을 가리키는 링크는 보고하지 않습니다.
- `obsidian_lint(limit)`: 고아 페이지(LLM 위키에서는 웹 방문자 기준: 비공개 노트의 링크로만 닿는 페이지도 고아), 깨진 링크, 공개 페이지가 임베드했지만 웹이 서빙하지 않는 이미지(`unserved_assets`), `sources` 없는 페이지(LLM 위키), 폴더 안에서 비공개 태그로 가려진 페이지, 공개 페이지가 비공개 페이지로 거는 링크, 중복 제목. LLM 위키는 위키 폴더만, Obsidian 볼트는 전체를 점검합니다. 개수(`counts`)는 정확하고 목록은 `limit`으로 잘립니다.
- 에이전트용 스킬은 `plugin/skills/llm-wiki/SKILL.md`입니다.

**태그는 페이지에 보이는 글자에서 읽습니다**(렌더러와 같은 파서): 코드 블록·코드 span·수식 안의 `#태그`는 태그가 아니고(문서 속 예시가 노트를 숨기거나 공개하지 않습니다), 링크 대상·제목이나 위키링크 대상, 참조되지 않는 각주 안의 `#태그`는 페이지의 태그로 보이지 않지만 비공개 신호로는 계속 작용합니다. **비공개 태그는 여러 모양으로 인식합니다**: 본문 `#태그`(제목 줄 포함), frontmatter `tags:`(키의 대소문자 무관, 목록·쉼표·공백 구분·따옴표·중첩 목록), 주석 속 태그, 링크 제목이나 위키링크 대상 안의 `#태그`, NFC/NFD로 쓴 한글 태그. 인식이 모호한 모양은 비공개 쪽으로만 작용하고, 공개 태그로는 절대 쓰이지 않습니다. 노트 제목과 목차, 이미지 대체 텍스트도 링크 원문이 아니라 화면에 보이는 글자입니다.

### 링크 규칙
- **`[[위키링크]]`**는 이름으로 찾습니다(경로 → 파일 이름 → 별칭, 얕은 경로 우선).
- **표준 마크다운 링크 `[텍스트](경로.md#제목)`와 이미지 `![설명](그림.png)`**도 같은 링크로 취급해 그래프, 백링크, 검색 결과의 연결, 웹 렌더링에 반영합니다. LLM이 쓴 위키처럼 위키링크를 쓰지 않는 볼트를 위한 규칙입니다.
  - 경로는 **링크가 들어 있는 노트의 폴더 기준**으로 먼저 찾고, 없으면 **볼트 루트 기준**으로 찾습니다. 맨 앞 `/`는 볼트 루트만 뜻합니다.
  - **파일 이름만으로 찾지 않습니다**(그건 위키링크의 일). 퍼센트 인코딩(`%20`, `%ED...`)과 `<공백 있는 경로.md>` 형태, `#제목` 조각을 이해합니다.
  - 볼트 밖으로 나가는 경로(`../../x.md`), 외부 URL, `.md`가 아닌 파일 링크는 노트 링크가 아닙니다.
  - 공개 사이트에서 비공개이거나 없는 노트로 가는 링크는 **둘 다 똑같이** 링크 텍스트만 남깁니다. 공개 노트가 이미지를 가리키면 그 이미지는 공개됩니다.
- **`move_note`**는 두 종류의 링크를 모두 고칩니다. 다른 노트에서 이 노트를 가리키는 링크는 물론, 이동하는 노트가 가진 **상대 링크도 새 폴더 기준으로 다시 계산**합니다. 원래 깨져 있던 링크는 건드리지 않습니다.

### 웹 렌더링 한도
악의적이거나 실수로 거대한 노트가 서버를 멈추지 않도록 웹 표시에는 상한이 있습니다. **100,000자를 넘는 노트는 웹에서 "너무 커서 표시하지 않습니다"로 대체**됩니다(MCP로는 그대로 읽힙니다). 한 페이지에 임베드하는 글자 수는 합계 200,000자, 코드 하이라이트는 블록당 2,000자·페이지당 8,000자까지입니다. 사이드바는 폴더 32단계까지만 나열합니다(더 깊은 노트도 URL·검색·링크로는 열립니다).

## MCP로 쓰기

토큰을 만들면 설정이 채워진 화면이 나옵니다. 직접 하려면:

```bash
claude mcp add --transport http obsidian https://vault.example.com/mcp \
  --header "Authorization: Bearer osk_..."
```
Codex는 `~/.codex/config.toml`에 `[mcp_servers.obsidian]`, `url`, `bearer_token_env_var = "OBSIDIAN_SHARE_TOKEN"`를 넣습니다. Skill까지 한 번에 쓰려면 [`plugin/`](plugin/README.md)을 사용하세요(Claude Code 플러그인 + Codex 설정/AGENTS 스니펫).

| 툴 | scope | 설명 |
|---|---|---|
| `obsidian_list_vaults` | read | 토큰이 쓸 수 있는 볼트 |
| `obsidian_list_notes` | read | 폴더/태그/공개 여부 필터, 페이지네이션 |
| `obsidian_read_note` | read | 본문, frontmatter, `sha`, 공개 판정, 링크/백링크 |
| `obsidian_search_notes` | read | 공개/비공개 **전체** 검색 |
| `obsidian_get_links` | read | 링크 그래프 |
| `obsidian_vault_status` | read | 동기화 상태, 볼트 종류, **쓰기가 거절될 상태인지(`writable`)**, `publication`(웹이 공개하는 범위) |
| `obsidian_sync` | read | **지금 GitHub에서 pull**(그리고 밀리지 않은 커밋 push). 서버는 1분마다 알아서 하지만, Obsidian이나 GitHub에서 방금 바꾼 걸 바로 보려면 에이전트가 호출합니다. fast-forward만 하므로 로컬 작업을 버리지 않습니다 |
| `obsidian_recent_changes` | read | 노트를 바꾼 최근 git 커밋과 파일별 공개 여부 |
| `obsidian_note_history` | read | 한 노트의 커밋 이력(이름 변경 추적) |
| `obsidian_lint` | read | 고아·깨진 링크·`sources` 누락·공개/비공개 경계 점검 |
| `obsidian_create_note` | write | 새 노트 (덮어쓰지 않음) |
| `obsidian_update_note` | write | `expected_sha`로 낙관적 동시성 제어 |
| `obsidian_append_to_note` | write | 끝 또는 헤딩 아래에 추가 |
| `obsidian_set_visibility` | write | frontmatter 공개 플래그 |
| `obsidian_move_note` | write | 이동 + 위키링크 갱신, 커밋 1개 |
| `obsidian_delete_note` | write | 삭제 (git으로 복구 가능) |

- 토큰은 **명시한 볼트에만** 접근합니다("모든 볼트" 토큰은 없습니다). 폐기, 만료, 소유자 비활성화, 관리자 강등은 **다음 호출에 바로** 반영됩니다.
- 비공개 노트를 공개로 바꾸는 쓰기는 `confirm_public=true` 없이는 거부됩니다.
- 커밋 작성자는 `<토큰 이름> via MCP`이고, 서버는 **자기가 건드린 경로만** 커밋합니다(사용자가 스테이징한 변경은 건드리지 않습니다).

## Git 동기화
- **지금 바로 pull** 하려면 세 가지 방법이 있습니다(주기는 기본 60초). 콘솔의 볼트 화면 **"지금 동기화"** 버튼, 에이전트가 MCP **`obsidian_sync`** 호출, 터미널에서 **`./run.sh --pull`**(서버 프로세스에 `SIGUSR1`을 보내 모든 볼트의 동기화 루프를 깨웁니다. 같은 사용자만 보낼 수 있어 인증이 필요 없습니다). 셋 다 같은 동기화 로직이고 fast-forward만 합니다.
- 쓰기는 즉시 commit하고 push는 잠시 모아서 합니다. pull은 **fast-forward만** 하며 autostash는 쓰지 않습니다(열려 있는 파일을 덮어쓰지 않기 위해).
- 호스트의 Obsidian Git 플러그인이 같은 폴더를 관리한다면 볼트의 `sync_owner`를 `external`로 두세요. 서버는 pull/push를 하지 않고 따라가기만 합니다.
- git 2.39 미만이면 경고합니다. 배포 이미지는 2.39를 씁니다.
- **외부 편집 즉시 반영 (`watch_external`)**: 볼트 설정에서 켜면, 호스트의 Obsidian 앱에서 저장한 변경(새 노트, 수정, 삭제, 폴더 이동, 첨부 파일)을 가져오기 주기(기본 60초)를 기다리지 않고 **약 1초 안에** 웹과 MCP 인덱스에 반영합니다. 공개 노트를 비공개로 바꾼 경우에도 마찬가지입니다. 감시자는 인덱스만 갱신하고 **git 작업(commit, push)은 하지 않습니다.** `.git`, `.obsidian`, 편집기 임시 파일은 무시하며, 감시가 멈춰도 주기적 동기화가 같은 변경을 나중에 반영합니다.
  - Docker Desktop(macOS/Windows)의 바인드 마운트는 호스트의 파일 변경 이벤트를 전달하지 않는 경우가 있습니다. 그때는 앱 컨테이너에 `WATCHFILES_FORCE_POLLING=true`를 설정하면 폴링으로 감시합니다.
  - Linux에서 "inotify watch limit reached"가 나오면 호스트의 `fs.inotify.max_user_watches`를 늘리세요. 어느 쪽이든 서버는 계속 동작하고 주기적 동기화로 따라갑니다.

## 운영
- **프로세스는 하나**여야 합니다(`workers=1`). 인덱스, 동기화 루프, push 지연이 프로세스 안에 있습니다.
- **백업**: 세 가지입니다.
  1. **`.env`**(특히 `SECRET_KEY`). 저장된 접근 토큰의 암호화 키가 여기서 나옵니다. 잃으면 저장된 PAT는 복구할 수 없고 다시 입력해야 합니다.
  2. **`app.db`**. 실행 중에 파일을 그냥 복사하면 WAL의 최근 쓰기를 놓칠 수 있으니 `sqlite3 data/app.db ".backup app.db.copy"`를 쓰거나 서버를 멈춘 뒤 복사하세요.
  3. **콘솔에서 clone한 볼트**(`DATA_DIR/vaults/<slug>`). 원격에서 다시 받을 수 있지만 아직 push하지 않은 커밋은 여기에만 있습니다. `HOST_VAULT_DIR`로 마운트한 볼트는 호스트의 폴더가 원본입니다.
  - **복원**: 서버를 멈추고 같은 `SECRET_KEY`로 `app.db`를 되돌린 뒤 시작합니다.
  - **업그레이드와 되돌리기**: 스키마 마이그레이션은 시작할 때 자동 실행되고, 리비전이 바뀌면 `app.db.bak-<리비전>-<시각>`을 **한 번** 만듭니다(최근 5개만 유지). 새 버전을 실행한 DB에 **옛 버전**을 시작하면 "NEWER release"라는 메시지로 멈춥니다. 이때는 새 버전으로 돌아가거나, 업그레이드 전 백업(`app.db.bak-*`)을 `app.db`로 복원하세요.
- **충돌 복구**: 같은 노트를 원격과 MCP가 동시에 고치면 동기화가 `attention`("git에서 직접 해결")이 됩니다. 서버의 clone(`DATA_DIR/vaults/<slug>` 또는 마운트한 폴더)에서 `git pull --rebase`로 합치고 해결한 뒤 `git rebase --continue`를 하면, **다음 동기화(또는 "지금 동기화")에서 서버가 새 HEAD를 색인**해 사이트와 MCP가 해결된 내용을 보여 줍니다. 재시작은 필요 없습니다.
- **다중 볼트**: 사이트는 기본적으로 **기본 볼트 하나만** 보여 줍니다. 두 번째 볼트는 관리 → 테마에서 **"다중 볼트 모드"**를 켜면 `/v/<slug>/` 주소로 보입니다(볼트 상세 화면에 안내가 나옵니다).
- **종료**: SIGTERM을 받으면 진행 중인 git 명령을 약 5초 기다린 뒤 멈추고(미완료 push는 다음 시작에 다시 시도) 끝납니다. 컨테이너 종료 대기(`stop_grace_period`)는 30초입니다.
- **볼트를 불러오지 못했을 때**: 경로가 사라졌거나 원격에 닿지 않아 시작할 때 못 불러온 볼트는 볼트 상세의 **"지금 동기화"**를 누르면 다시 불러옵니다(원인을 고친 뒤). 재시작은 필요 없습니다.
- **새 볼트의 이름**: Windows와 Obsidian이 거부하는 이름(`: ? * < > " |`, 끝의 공백·점, `CON` 같은 예약어)은 MCP가 만들기·이동 단계에서 거절합니다.
- **보안 모델**: 관리자 계정만 존재하고 웹 열람은 항상 익명입니다. 로그인은 사용자명+IP로 지수 백오프, 세션은 서버 측에서 즉시 무효화할 수 있고, 모든 POST에 CSRF 토큰과 Origin 검사가 적용됩니다. MCP에는 CORS가 없고 Host/Origin을 `BASE_URL`과 대조합니다.

## 개발

```bash
uv sync
uv run pytest --cov          # 단위 + 통합(실제 git, 실제 HTTP, 실제 MCP 호출)
uv run ruff check src tests
uv run pyright               # 타입 검사 (standard 모드, 설정은 pyproject.toml의 [tool.pyright]). pytest도 같은 검사를 돌립니다
```
타입 검사가 잡는 대표적인 실수는 `float`로 선언된 시각을 `datetime`처럼 쓰는 것입니다(MCP `vault_status`가 실제로 그랬습니다). 외부 라이브러리의 스텁이 부정확한 곳(예: SQLAlchemy `Result.rowcount`, markdown-it의 `renderer.rules`)은 코드에 이유와 함께 한 곳으로 모아 처리했습니다. 신뢰할 수 없는 입력의 경계에서 하는 방어적 검사(`isinstance`, `None` 비교)는 일부러 남겼습니다.
`evals/`에는 MCP용 평가 세트(픽스처 볼트 + 질문 10개)가 있고, 정답은 테스트가 읽기 툴만으로 다시 계산해 검증합니다.

## 라이선스

[MIT License](LICENSE). 저장소에 포함된 서드파티 코드(그래프 라이브러리 `force-graph`와 그 구성요소)의 고지는 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)에 있습니다. 의존하는 Python 패키지는 모두 허용적 라이선스(MIT, BSD, Apache-2.0, ISC 등)이며 GPL 계열은 없습니다.
