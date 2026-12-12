# obsidian-share

Git 기반 Obsidian 볼트를 공개 읽기 전용 웹(그래프 + Markdown 렌더링)으로 서빙하고,
access token 기반 MCP 서버로 Claude / Codex 등에서 조회·CRUD 할 수 있게 하는 프로젝트입니다.

## 현재 상태 (1차)

- 볼트 코어: 경로 안전성(`vault/paths.py`), 노트 파서(`vault/parser.py`),
  공개 규칙 평가(`vault/visibility.py`), 링크/그래프/검색 인덱스(`vault/index.py`)
- 렌더링, 공개 웹, Git 동기화, 관리 콘솔, MCP 서버는 순차 구현 예정

## 개발

```bash
uv sync
uv run pytest --cov
uv run ruff check src tests
```
