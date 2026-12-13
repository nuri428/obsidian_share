"""Parsing and validation of admin form input.

Every value here comes from a browser and is untrusted: it is bounded, pattern-checked and turned
into a domain object only if ALL fields are valid (errors are collected and shown together).
Messages are Korean because they are shown to the admin as is.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from obsidian_share.core.slug import SlugError, validate_slug
from obsidian_share.sync.gitcmd import validate_remote_url
from obsidian_share.sync.repo import validate_branch
from obsidian_share.sync.settings import SYNC_OWNERS, SyncSettings
from obsidian_share.vault.parser import tag_is_recognised
from obsidian_share.vault.profiles import (
    DEFAULT_PRIVATE_TAGS,
    DEFAULT_WIKI_DIR,
    KINDS,
    ProfileError,
    validate_wiki_dir,
)
from obsidian_share.vault.visibility import PublishRules
from obsidian_share.web.site import THEME_PRESETS

Form = Mapping[str, object]
_TAG = re.compile(r"[\w/-]{1,50}")
_KEY = re.compile(r"[A-Za-z0-9_-]{1,40}")
_HEX = re.compile(r"#[0-9a-fA-F]{6}")
_LOGO = re.compile(r"/static/[\w./-]+|https://[^\s\"'<>\\]+")
_MODES = ("system", "light", "dark")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
MAX_GLOBS = 50
MAX_GLOB_LEN = 200
MAX_TAGS = 30


class FormError(ValueError):
    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


def _text(form: Form, key: str) -> str:
    value = form.get(key, "")
    return unicodedata.normalize("NFC", value if isinstance(value, str) else "")


def _checked(form: Form, key: str) -> bool:
    return _text(form, key).lower() in {"on", "true", "1", "yes"}


def parse_list(text: str, *, limit: int, max_len: int, label: str, lower: bool = False) -> list[str]:
    if len(text) > (limit + 1) * (max_len + 1):  # cannot be a valid list: do not even split it
        raise FormError([f"{label}이(가) 너무 깁니다 (최대 {limit}개, 항목당 {max_len}자)"])
    if _CONTROL.search(text):
        raise FormError([f"{label}에 허용되지 않는 문자가 있습니다"])
    items: list[str] = []
    seen: set[str] = set()
    for raw in re.split(r"[,\n]", text):
        item = raw.strip()
        if lower:
            item = item.lower()
        if item and item not in seen:
            seen.add(item)
            items.append(item)
    if len(items) > limit:
        raise FormError([f"{label}은(는) 최대 {limit}개까지 가능합니다"])
    if any(len(item) > max_len for item in items):
        raise FormError([f"{label}의 각 항목은 {max_len}자 이하여야 합니다"])
    return items


def _collect(errors: list[str], action: Callable[[], object], default: object = None) -> object:
    try:
        return action()
    except FormError as exc:
        errors.extend(exc.errors)
        return default


def _glob_errors(items: list[str], label: str) -> list[str]:
    bad = [g for g in items if g.startswith("/") or ".." in g.split("/")]
    return [f"{label}: '{g[:40]}' 은(는) 볼트 기준 상대 경로여야 합니다 (절대 경로, '..' 불가)" for g in bad]


def parse_tags(text: str, label: str) -> list[str]:
    raw = parse_list(text.replace("#", ""), limit=MAX_TAGS, max_len=50, label=label)
    if any(not _TAG.fullmatch(t) for t in raw):
        raise FormError([f"{label}에는 글자, 숫자, '_', '-', '/'만 쓸 수 있습니다"])
    if unreadable := [t for t in raw if not tag_is_recognised(t)]:
        # a tag the body parser cannot find would protect (or publish) nothing, silently
        raise FormError([f"{label}: 본문에서 #태그로 인식되지 않는 값입니다(숫자로만 된 태그이거나 너무 깊게 중첩된 태그): {', '.join(unreadable)}"])
    return raw


# ---- publish rules -------------------------------------------------------------------------------
def widening(old: PublishRules, new: PublishRules) -> list[str]:
    """What ``new`` publishes beyond ``old`` (now or for future notes). Only administrators may do this:
    an operator who could add ``include_globs=**`` or drop the private tags could publish the whole vault."""
    found: list[str] = []
    if set(new.include_globs) - set(old.include_globs):
        found.append("공개 경로 패턴 추가")
    if set(new.public_tags) - set(old.public_tags):
        found.append("공개 태그 추가")
    if set(old.private_tags) - set(new.private_tags):
        found.append("비공개 태그 제거")
    if set(old.exclude_globs) - set(new.exclude_globs):
        found.append("제외 경로 패턴 제거")
    if new.frontmatter_keys != old.frontmatter_keys:
        found.append("frontmatter 키 변경")
    return found


def parse_rules(form: Form, *, current: PublishRules, is_admin: bool) -> PublishRules:
    errors: list[str] = []
    policy = _text(form, "default_policy")
    if policy not in {"opt_in", "opt_out"}:
        errors.append("기본 정책 값이 올바르지 않습니다")
    elif policy == "opt_out" and current.default_policy != "opt_out":
        if not is_admin:
            errors.append("'기본 공개' 정책은 관리자만 설정할 수 있습니다")
        elif not _checked(form, "confirm_opt_out"):
            errors.append("'기본 공개'는 규칙이 없는 모든 노트를 공개합니다. 이해했다는 확인란을 체크하세요")

    keys = _collect(errors, lambda: parse_list(_text(form, "frontmatter_keys"), limit=10, max_len=40, label="frontmatter 키"), [])
    if isinstance(keys, list) and (not keys or any(not _KEY.fullmatch(k) for k in keys)):
        errors.append("frontmatter 키는 영문, 숫자, '_', '-'로 된 1개 이상의 이름이어야 합니다")

    public_tags = _collect(errors, lambda: parse_tags(_text(form, "public_tags"), "공개 태그"), [])
    private_tags = _collect(errors, lambda: parse_tags(_text(form, "private_tags"), "비공개 태그"), [])
    include = _collect(errors, lambda: parse_list(_text(form, "include_globs"), limit=MAX_GLOBS, max_len=MAX_GLOB_LEN, label="공개 경로 패턴"), [])
    exclude = _collect(errors, lambda: parse_list(_text(form, "exclude_globs"), limit=MAX_GLOBS, max_len=MAX_GLOB_LEN, label="제외 경로 패턴"), [])
    if isinstance(include, list):
        errors += _glob_errors(include, "공개 경로 패턴")
    if isinstance(exclude, list):
        errors += _glob_errors(exclude, "제외 경로 패턴")
    if errors:
        raise FormError(errors)
    rules = PublishRules(
        default_policy=policy,  # type: ignore[arg-type]
        frontmatter_keys=tuple(keys),  # type: ignore[arg-type]
        public_tags=tuple(public_tags),  # type: ignore[arg-type]
        private_tags=tuple(private_tags),  # type: ignore[arg-type]
        include_globs=tuple(include),  # type: ignore[arg-type]
        exclude_globs=tuple(exclude),  # type: ignore[arg-type]
        scope=current.scope,  # follows from the vault kind and folder: not editable here
    )
    if not is_admin and (wider := widening(current, rules)):
        raise FormError([f"공개 범위를 넓힐 수 있는 변경은 관리자만 저장할 수 있습니다: {', '.join(wider)}"])
    return rules


# ---- sync settings -----------------------------------------------------------------------------------
def _number(form: Form, key: str, label: str, low: float, high: float, errors: list[str], *, integer: bool = False) -> float:
    raw = _text(form, key).strip()
    try:
        value = float(raw)
        if not math.isfinite(value) or (integer and value != int(value)):
            raise ValueError
    except ValueError:
        errors.append(f"{label}: 올바른 {'정수' if integer else '숫자'}를 입력하세요")
        return low
    if not low <= value <= high:
        errors.append(f"{label}: {low:g} ~ {high:g} 사이여야 합니다")
    return value


def parse_sync(form: Form, *, current: SyncSettings, is_admin: bool) -> SyncSettings:
    errors: list[str] = []
    pull = _number(form, "pull_interval", "가져오기 주기(초)", 5, 86400, errors)
    debounce = _number(form, "push_debounce", "push 지연(초)", 0, 300, errors)
    attempts = _number(form, "max_push_attempts", "push 최대 시도", 1, 10, errors, integer=True)
    backoff = _number(form, "retry_backoff", "재시도 대기 기준(초)", 0.5, 60, errors)
    ratio = _number(form, "max_delete_ratio", "삭제 허용 비율", 0.1, 1.0, errors)
    guard = _number(form, "min_files_for_delete_guard", "삭제 가드 최소 파일 수", 1, 10000, errors, integer=True)
    if not is_admin and not errors and (ratio != current.max_delete_ratio or int(guard) != current.min_files_for_delete_guard):
        errors.append("대량 삭제 가드 설정(삭제 허용 비율, 최소 파일 수)은 관리자만 변경할 수 있습니다")
    owner = _text(form, "sync_owner")
    if owner not in SYNC_OWNERS:
        errors.append("동기화 주체 값이 올바르지 않습니다")
    if errors:
        raise FormError(errors)
    return SyncSettings(
        pull_interval=pull, push_debounce=debounce, auto_push=_checked(form, "auto_push"), sync_owner=owner,
        max_push_attempts=int(attempts), retry_backoff=backoff, max_delete_ratio=ratio,
        min_files_for_delete_guard=int(guard), watch_external=_checked(form, "watch_external"),
    )


# ---- theme -------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class ThemeInput:
    site_title: str
    preset: str
    accent_color: str
    default_mode: str
    footer_text: str
    logo_url: str
    multi_vault: bool | None  # None: the submitter may not change it


def parse_theme(form: Form, *, allow_multi_vault: bool) -> ThemeInput:
    errors: list[str] = []
    title = _text(form, "site_title").strip()
    if not title or len(title) > 100 or _CONTROL.search(title):
        errors.append("사이트 이름은 1~100자여야 합니다")
    preset = _text(form, "preset")
    if preset not in THEME_PRESETS:
        errors.append("테마 프리셋이 올바르지 않습니다")
    accent = _text(form, "accent_color")
    if not _HEX.fullmatch(accent):
        errors.append("강조색은 #rrggbb 형식이어야 합니다")
    mode = _text(form, "default_mode")
    if mode not in _MODES:
        errors.append("기본 모드 값이 올바르지 않습니다")
    footer = _text(form, "footer_text").strip()
    if len(footer) > 300 or _CONTROL.search(footer):
        errors.append("푸터 문구는 300자 이하여야 합니다")
    logo = _text(form, "logo_url").strip()
    if logo and not _LOGO.fullmatch(logo):
        errors.append("로고 주소는 /static/... 또는 https:// 주소여야 합니다")
    if errors:
        raise FormError(errors)
    return ThemeInput(title, preset, accent, mode, footer, logo, _checked(form, "multi_vault") if allow_multi_vault else None)


# ---- vault creation / source ------------------------------------------------------------------------------------
@dataclass(frozen=True)
class CreateInput:
    slug: str
    name: str
    source_type: str
    local_path: Path | None
    git_url: str | None
    branch: str
    credential: str | None
    is_default: bool
    kind: str = "obsidian"
    wiki_dir: str = DEFAULT_WIKI_DIR
    private_tags: tuple[str, ...] = DEFAULT_PRIVATE_TAGS
    scaffold: bool = False


def parse_git_url(raw: str, errors: list[str], validator: Callable[[str], str]) -> str | None:
    value = raw.strip()
    if not value:
        return None
    if re.search(r"://[^/@\s]*@", value):
        errors.append("저장소 주소에 사용자명이나 토큰을 넣지 마세요. 접근 토큰은 별도 칸에 입력합니다")
        return None
    try:
        return validator(value)
    except ValueError as exc:
        errors.append(f"저장소 주소를 사용할 수 없습니다: {exc}")
        return None


def parse_create(form: Form, *, url_validator: Callable[[str], str] = validate_remote_url) -> CreateInput:
    errors: list[str] = []
    slug = _text(form, "slug").strip()
    try:
        validate_slug(slug)
    except SlugError as exc:
        errors.append(f"슬러그: {exc}")
    name = _text(form, "name").strip()
    if not name or len(name) > 100 or _CONTROL.search(name):
        errors.append("이름은 1~100자여야 합니다")
    source_type = _text(form, "source_type")
    if source_type not in {"local", "clone"}:
        errors.append("소스 종류가 올바르지 않습니다")
    branch = _text(form, "branch").strip() or "main"
    try:
        validate_branch(branch)
    except ValueError:
        errors.append("브랜치 이름이 올바르지 않습니다")
    git_url = parse_git_url(_text(form, "git_url"), errors, url_validator)

    local_path: Path | None = None
    raw_path = _text(form, "local_path").strip()
    if source_type == "local":
        if not raw_path or _CONTROL.search(raw_path) or not raw_path.startswith("/"):
            errors.append("로컬 경로는 절대 경로여야 합니다")
        else:
            local_path = Path(raw_path)
    if source_type == "clone" and git_url is None and not any("저장소 주소" in e for e in errors):
        errors.append("복제할 저장소 주소가 필요합니다")
    credential = _text(form, "credential").strip() or None
    if credential is not None and (len(credential) > 500 or _CONTROL.search(credential)):
        errors.append("접근 토큰 형식이 올바르지 않습니다")
    kind = _text(form, "kind").strip() or "obsidian"
    wiki_dir, private_tags = DEFAULT_WIKI_DIR, DEFAULT_PRIVATE_TAGS
    if kind not in KINDS:
        errors.append("볼트 종류가 올바르지 않습니다")
    elif kind == "llm_wiki":
        try:
            wiki_dir = validate_wiki_dir(_text(form, "wiki_dir") or DEFAULT_WIKI_DIR)
        except ProfileError as exc:
            errors.append(str(exc))
        raw_tags = ",".join(DEFAULT_PRIVATE_TAGS) if "private_tags" not in form else _text(form, "private_tags")
        tags = _collect(errors, lambda: parse_tags(raw_tags, "비공개 태그"), [])
        if isinstance(tags, list):
            if not tags:
                errors.append("비공개 태그는 하나 이상 필요합니다 (위키 폴더 안에서 비공개로 남길 페이지를 표시하는 데 씁니다)")
            private_tags = tuple(tags)
    if errors:
        raise FormError(errors)
    return CreateInput(
        slug, name, source_type, local_path, git_url, branch, credential, _checked(form, "is_default"),
        kind=kind, wiki_dir=wiki_dir, private_tags=private_tags, scaffold=kind == "llm_wiki" and _checked(form, "scaffold"),
    )
