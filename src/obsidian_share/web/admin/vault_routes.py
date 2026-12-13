"""Vault list, creation, detail and every vault action."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from obsidian_share.admin.auth import SessionInfo
from obsidian_share.admin.forms import (
    FormError,
    parse_create,
    parse_git_url,
    parse_rules,
    parse_sync,
)
from obsidian_share.admin.rules_preview import preview_rules
from obsidian_share.admin.state import AdminState
from obsidian_share.admin.vault_admin import VaultAdmin
from obsidian_share.core.slug import SlugError, validate_slug
from obsidian_share.db.mapping import rules_of, sync_of
from obsidian_share.sync.repo import validate_branch
from obsidian_share.vault.profiles import PROFILES, profile_for
from obsidian_share.web.admin.deps import check_csrf, request_ip, require_roles
from obsidian_share.web.admin.pages import render

ADMIN_ONLY = require_roles("admin")
ANY_ROLE = require_roles("admin", "operator")


def _redirect(slug: str, notice: str) -> Response:
    return RedirectResponse(f"/admin/vaults/{slug}?notice={notice}", status_code=303)


async def read_form(request: Request) -> dict[str, str]:
    form = await request.form()
    return {key: value for key, value in form.items() if isinstance(value, str)}


def _lines(values: tuple[str, ...]) -> str:
    return "\n".join(values)


def build_vault_router(state: AdminState, templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()
    admin = VaultAdmin(state)
    registry = admin.registry

    def valid_slug(slug: str) -> str:
        try:
            return validate_slug(slug)
        except SlugError:
            raise HTTPException(status_code=404) from None

    async def detail(
        request: Request, session: SessionInfo, slug: str, *, status: int = 200, errors: list[str] | None = None,
        form: dict[str, str] | None = None, preview: Any = None, connection: tuple[bool, str] | None = None,
    ) -> Response:
        row = await asyncio.to_thread(admin.row, slug)
        if row is None:
            raise HTTPException(status_code=404)
        config, warnings = admin.config_of(row)
        rules, sync = rules_of(row), sync_of(row)
        values = {
            "default_policy": rules.default_policy, "frontmatter_keys": ", ".join(rules.frontmatter_keys),
            "public_tags": ", ".join(rules.public_tags), "private_tags": ", ".join(rules.private_tags),
            "include_globs": _lines(rules.include_globs), "exclude_globs": _lines(rules.exclude_globs),
            "pull_interval": f"{sync.pull_interval:g}", "push_debounce": f"{sync.push_debounce:g}",
            "auto_push": sync.auto_push, "watch_external": sync.watch_external, "sync_owner": sync.sync_owner, "max_push_attempts": sync.max_push_attempts,
            "retry_backoff": f"{sync.retry_backoff:g}", "max_delete_ratio": f"{sync.max_delete_ratio:g}",
            "min_files_for_delete_guard": sync.min_files_for_delete_guard,
            "name": row.name, "branch": row.branch, "git_url": row.git_url or "", "local_path": row.local_path or "",
        }
        if form:  # re-display what the admin typed
            values.update({k: v for k, v in form.items() if k != "csrf_token" and k not in {"credential"}})
            for box in ("auto_push", "watch_external"):  # an unchecked box is simply absent from the form
                values[box] = form.get(box) == "on" if "pull_interval" in form else values[box]
        runtime = registry.get(slug)
        return render(
            templates, state, request, "admin/vault_detail.html", session=session, status_code=status,
            row=row, v=values, errors=errors or [], preview=preview, connection=connection, profile=profile_for(row.kind),
            status=runtime.status() if runtime else None, failure=registry.failures().get(slug),
            extra_warnings=warnings, credential_source=registry.credential_source(config, row.git_url),
            has_stored_credential=bool(row.credential_enc), is_admin=session.role == "admin",
            is_default_vault=row.is_default, multi_vault=state.site_store.multi_vault(), is_site_default=slug == registry.default_slug, runtime_loaded=runtime is not None,
        )

    # ---- list / create -------------------------------------------------------------------------------
    @router.get("/admin/vaults", include_in_schema=False)
    def vault_list(request: Request, session: SessionInfo = Depends(ANY_ROLE)) -> Response:
        rows = admin.list_rows()
        statuses = {s.slug: s for s in registry.status()}
        return render(
            templates, state, request, "admin/vaults.html", session=session,
            rows=rows, statuses=statuses, failures=registry.failures(), is_admin=session.role == "admin",
        )

    @router.get("/admin/vaults/new", include_in_schema=False)
    def vault_new(request: Request, session: SessionInfo = Depends(ADMIN_ONLY)) -> Response:
        return render(templates, state, request, "admin/vault_new.html", session=session, errors=[], profiles=PROFILES.values(),
                      v={"source_type": "local", "branch": "main", "kind": "obsidian", "wiki_dir": "wiki", "private_tags": "private"})

    @router.post("/admin/vaults", include_in_schema=False)
    async def vault_create(request: Request, session: SessionInfo = Depends(ADMIN_ONLY)) -> Response:
        form = await read_form(request)
        check_csrf(session, form.get("csrf_token", ""))

        def again(errors: list[str]) -> Response:
            return render(templates, state, request, "admin/vault_new.html", session=session, status_code=400, errors=errors,
                          profiles=PROFILES.values(), v={k: v for k, v in form.items() if k not in {"csrf_token", "credential"}})

        try:
            data = parse_create(form, url_validator=registry.url_validator)
            notice = await admin.create(data, actor=session.username, ip=request_ip(request))
        except FormError as exc:
            return again(exc.errors)
        return _redirect(data.slug, notice)

    # ---- detail ----------------------------------------------------------------------------------------
    @router.get("/admin/vaults/{slug}", include_in_schema=False)
    async def vault_detail(request: Request, slug: str, session: SessionInfo = Depends(ANY_ROLE)) -> Response:
        return await detail(request, session, valid_slug(slug))

    # ---- rules -------------------------------------------------------------------------------------------
    async def rules_from_form(slug: str, form: dict[str, str], session: SessionInfo):
        row = await asyncio.to_thread(admin.row, slug)
        if row is None:
            raise HTTPException(status_code=404)
        return parse_rules(form, current=rules_of(row), is_admin=session.role == "admin")

    @router.post("/admin/vaults/{slug}/rules/preview", include_in_schema=False)
    async def rules_preview(request: Request, slug: str, session: SessionInfo = Depends(ANY_ROLE)) -> Response:
        slug = valid_slug(slug)
        form = await read_form(request)
        check_csrf(session, form.get("csrf_token", ""))
        try:
            rules = await rules_from_form(slug, form, session)
        except FormError as exc:
            return await detail(request, session, slug, status=400, errors=exc.errors, form=form)
        runtime = registry.get(slug)
        if runtime is None:
            return await detail(request, session, slug, status=400, errors=["볼트를 불러오지 못해 미리볼 수 없습니다"], form=form)
        preview = await asyncio.to_thread(preview_rules, runtime.index.snapshot(), rules)
        return await detail(request, session, slug, form=form, preview=preview)

    @router.post("/admin/vaults/{slug}/rules", include_in_schema=False)
    async def rules_save(request: Request, slug: str, session: SessionInfo = Depends(ANY_ROLE)) -> Response:
        slug = valid_slug(slug)
        form = await read_form(request)
        check_csrf(session, form.get("csrf_token", ""))
        try:
            rules = await rules_from_form(slug, form, session)
        except FormError as exc:
            return await detail(request, session, slug, status=400, errors=exc.errors, form=form)
        await asyncio.to_thread(admin.update_rules, slug, rules, actor=session.username, ip=request_ip(request))
        return _redirect(slug, "rules_saved")

    # ---- sync settings ----------------------------------------------------------------------------------------
    @router.post("/admin/vaults/{slug}/sync-settings", include_in_schema=False)
    async def sync_save(request: Request, slug: str, session: SessionInfo = Depends(ANY_ROLE)) -> Response:
        slug = valid_slug(slug)
        form = await read_form(request)
        check_csrf(session, form.get("csrf_token", ""))
        row = await asyncio.to_thread(admin.row, slug)
        if row is None:
            raise HTTPException(status_code=404)
        try:
            sync = parse_sync(form, current=sync_of(row), is_admin=session.role == "admin")
        except FormError as exc:
            return await detail(request, session, slug, status=400, errors=exc.errors, form=form)
        await asyncio.to_thread(admin.update_sync, slug, sync, actor=session.username, ip=request_ip(request))
        return _redirect(slug, "sync_saved")

    @router.post("/admin/vaults/{slug}/sync-now", include_in_schema=False)
    async def sync_now(request: Request, slug: str, session: SessionInfo = Depends(ANY_ROLE)) -> Response:
        slug = valid_slug(slug)
        form = await read_form(request)
        check_csrf(session, form.get("csrf_token", ""))
        try:
            outcome = await admin.sync_now(slug, actor=session.username, ip=request_ip(request))
        except KeyError:
            raise HTTPException(status_code=404) from None
        return _redirect(slug, outcome)

    # ---- source and lifecycle (admins only) -----------------------------------------------------------------------
    @router.post("/admin/vaults/{slug}/source", include_in_schema=False)
    async def source_save(request: Request, slug: str, session: SessionInfo = Depends(ADMIN_ONLY)) -> Response:
        slug = valid_slug(slug)
        form = await read_form(request)
        check_csrf(session, form.get("csrf_token", ""))
        errors: list[str] = []
        name = form.get("name", "").strip()
        if not name or len(name) > 100:
            errors.append("이름은 1~100자여야 합니다")
        branch = form.get("branch", "").strip() or "main"
        git_url = parse_git_url(form.get("git_url", ""), errors, registry.url_validator)
        raw_path = form.get("local_path", "").strip()
        local_path = Path(raw_path) if raw_path.startswith("/") else None
        credential = form.get("credential", "").strip() or None
        if credential is not None and len(credential) > 500:
            errors.append("접근 토큰 형식이 올바르지 않습니다")
        try:
            validate_branch(branch)
        except ValueError:
            errors.append("브랜치 이름이 올바르지 않습니다")
        if errors:
            return await detail(request, session, slug, status=400, errors=errors, form=form)
        try:
            await admin.update_source(
                slug, name=name, branch=branch, git_url=git_url, local_path=local_path, credential=credential,
                clear_credential=form.get("clear_credential") == "on", actor=session.username, ip=request_ip(request),
            )
        except KeyError:
            raise HTTPException(status_code=404) from None
        except FormError as exc:
            return await detail(request, session, slug, status=400, errors=exc.errors, form=form)
        return _redirect(slug, "source_saved")

    @router.post("/admin/vaults/{slug}/enabled", include_in_schema=False)
    async def toggle_enabled(request: Request, slug: str, session: SessionInfo = Depends(ADMIN_ONLY)) -> Response:
        slug = valid_slug(slug)
        form = await read_form(request)
        check_csrf(session, form.get("csrf_token", ""))
        enabled = form.get("enabled") == "on"
        try:
            await admin.set_enabled(slug, enabled, actor=session.username, ip=request_ip(request))
        except KeyError:
            raise HTTPException(status_code=404) from None
        return _redirect(slug, "enabled" if enabled else "disabled")

    @router.post("/admin/vaults/{slug}/default", include_in_schema=False)
    async def make_default(request: Request, slug: str, session: SessionInfo = Depends(ADMIN_ONLY)) -> Response:
        slug = valid_slug(slug)
        form = await read_form(request)
        check_csrf(session, form.get("csrf_token", ""))
        try:
            await admin.set_default(slug, actor=session.username, ip=request_ip(request))
        except KeyError:
            raise HTTPException(status_code=404) from None
        return _redirect(slug, "default_set")

    @router.post("/admin/vaults/{slug}/test-connection", include_in_schema=False)
    async def test_connection(request: Request, slug: str, session: SessionInfo = Depends(ADMIN_ONLY)) -> Response:
        slug = valid_slug(slug)
        form = await read_form(request)
        check_csrf(session, form.get("csrf_token", ""))
        try:
            result = await admin.test_connection(slug, form.get("git_url", "").strip(), actor=session.username, ip=request_ip(request))
        except KeyError:
            raise HTTPException(status_code=404) from None
        return await detail(request, session, slug, form=form, connection=result)

    @router.post("/admin/vaults/{slug}/delete", include_in_schema=False)
    async def delete_vault(request: Request, slug: str, session: SessionInfo = Depends(ADMIN_ONLY)) -> Response:
        slug = valid_slug(slug)
        form = await read_form(request)
        check_csrf(session, form.get("csrf_token", ""))
        try:
            await admin.delete(slug, form.get("confirm_slug", ""), actor=session.username, ip=request_ip(request))
        except FormError as exc:
            return await detail(request, session, slug, status=400, errors=exc.errors, form=form)
        except KeyError:
            raise HTTPException(status_code=404) from None
        return RedirectResponse("/admin/vaults?notice=deleted", status_code=303)

    return router
