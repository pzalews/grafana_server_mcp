"""Dashboard tools: search, get, create, update and delete (`gcx dashboards ...`).

Dashboards are read and written in the classic JSON model (`dashboard.grafana.app/v1`): the
`spec` of the Kubernetes-style resource is the familiar dashboard JSON (title, panels,
templating, ...). The dashboard UID is the resource name (`metadata.name`); the folder is the
`grafana.app/folder` annotation.

Safety rules enforced here:
- get_dashboard never truncates: a truncated dashboard written back would lose panels.
- update_dashboard requires the resourceVersion from get_dashboard (the API would otherwise
  accept a blind overwrite) and keeps the current metadata, so the folder and annotations such
  as managed-by survive unless `folder_uid` is given.
- delete_dashboard only deletes when the caller passes the dashboard's exact current title.
"""

from __future__ import annotations

import json
import re
import secrets
import string
from typing import Any

from fastmcp import Context

from grafana_mcp.config import Environment
from grafana_mcp.exceptions import GcxError, InvalidArgumentError
from grafana_mcp.gcx import GcxRunner
from grafana_mcp.logging_setup import log_tool_call

from ._common import require_env, result

API_VERSION = "dashboard.grafana.app/v1"
FOLDER_ANNOTATION = "grafana.app/folder"
MAX_SEARCH_LIMIT = 1000
MAX_TAGS = 20
MAX_FOLDERS = 20

# Grafana UIDs: letters, digits, '-', '_' (and '.' in Kubernetes names). Must not start with
# '-' so it can never look like a flag (it is also placed after `--`).
_UID_RE = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_.-]{0,252}")
_RESOURCE_VERSION_RE = re.compile(r"[0-9A-Za-z._-]{1,64}")
_TEXT_RE = re.compile(r"[^\x00-\x1f\x7f]{1,200}")
# Keys of the dashboard JSON that live in resource metadata in the v1 API.
_METADATA_KEYS = ("id", "uid", "version")
_UID_ALPHABET = string.ascii_letters + string.digits


def _uid(value: str, name: str = "uid") -> str:
    if not isinstance(value, str) or not _UID_RE.fullmatch(value):
        raise InvalidArgumentError(
            f"invalid `{name}`: expected a dashboard/folder UID (letters, digits, '-', '_', '.')"
        )
    return value


def _text(value: str, name: str) -> str:
    if not isinstance(value, str) or not _TEXT_RE.fullmatch(value):
        raise InvalidArgumentError(f"invalid `{name}`: expected 1-200 chars, no control chars")
    return value


def _runner(ctx: Context) -> GcxRunner:
    runner: GcxRunner = ctx.lifespan_context["runner"]
    return runner


def _dashboard_url(env: Environment, uid: str) -> str:
    return f"{env.url}/d/{uid}"


def _summary(env: Environment, resource: dict[str, Any]) -> dict[str, Any]:
    meta = resource.get("metadata") or {}
    spec = resource.get("spec") or {}
    annotations = meta.get("annotations") or {}
    uid = str(meta.get("name"))
    return {
        "uid": uid,
        "title": spec.get("title"),
        "folderUid": annotations.get(FOLDER_ANNOTATION),
        "resourceVersion": meta.get("resourceVersion"),
        "version": meta.get("generation"),
        "url": _dashboard_url(env, uid),
    }


def _spec_of(dashboard: dict[str, Any]) -> dict[str, Any]:
    """Validate the dashboard JSON and drop keys that belong in metadata (id, uid, version)."""
    if not isinstance(dashboard, dict):
        raise InvalidArgumentError("`dashboard` must be a JSON object (the dashboard model)")
    if "spec" in dashboard and "kind" in dashboard:
        raise InvalidArgumentError(
            "pass the dashboard JSON itself (title, panels, ...), not a Kubernetes manifest"
        )
    title = dashboard.get("title")
    if not isinstance(title, str) or not title.strip():
        raise InvalidArgumentError("`dashboard.title` is required")
    return {k: v for k, v in dashboard.items() if k not in _METADATA_KEYS}


def _encode(manifest: dict[str, Any]) -> bytes:
    return json.dumps(manifest).encode("utf-8")


async def _get(ctx: Context, env: str, uid: str) -> dict[str, Any]:
    data = await _runner(ctx).run(env, "dashboards get", {"api-version": API_VERSION}, uid)
    if not isinstance(data, dict) or not isinstance(data.get("metadata"), dict):
        raise GcxError(f"unexpected gcx output for dashboard {uid!r}")
    return data


def compact_search(data: Any) -> Any:
    """Reduce DashboardHit items to {uid, title, folderUid, tags}; pass unknown shapes through."""
    items = data.get("items") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return data
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            return data
        meta = item.get("metadata") or {}
        spec = item.get("spec") or {}
        out.append(
            {
                "uid": meta.get("name"),
                "title": spec.get("title"),
                "folderUid": spec.get("folder") or None,
                "tags": spec.get("tags") or [],
            }
        )
    return out


async def search_dashboards(
    ctx: Context,
    env: str,
    query: str | None = None,
    tags: list[str] | None = None,
    folder_uids: list[str] | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Search dashboards by title text, tags and/or folder: [{"uid", "title", "folderUid", "tags"}].

    At least one of `query`, `tags` or `folder_uids` is required. `tags` must all match;
    `folder_uids` are folder UIDs from list_folders. `limit` 1-1000 (default 50).
    """
    async with log_tool_call("search_dashboards", env):
        require_env(ctx, env)
        if not (query or tags or folder_uids):
            raise InvalidArgumentError("pass at least one of `query`, `tags` or `folder_uids`")
        if not 1 <= limit <= MAX_SEARCH_LIMIT:
            raise InvalidArgumentError(f"`limit` must be between 1 and {MAX_SEARCH_LIMIT}")
        if tags and len(tags) > MAX_TAGS:
            raise InvalidArgumentError(f"at most {MAX_TAGS} tags")
        if folder_uids and len(folder_uids) > MAX_FOLDERS:
            raise InvalidArgumentError(f"at most {MAX_FOLDERS} folder_uids")
        flags: dict[str, Any] = {"limit": limit}
        if tags:
            flags["tag"] = [_text(t, "tags") for t in tags]
        if folder_uids:
            flags["folder"] = [_uid(f, "folder_uids") for f in folder_uids]
        positional = _text(query, "query") if query else None
        data = await _runner(ctx).run(env, "dashboards search", flags, positional)
        return result(ctx, compact_search(data))


async def get_dashboard(ctx: Context, env: str, uid: str) -> dict[str, Any]:
    """Get one dashboard by UID, as the classic dashboard JSON model.

    Returns {"uid", "title", "folderUid", "resourceVersion", "version", "url", "dashboard"}.
    `dashboard` is the full JSON (panels, templating, ...), never truncated; pass it, edited,
    to update_dashboard together with `resourceVersion`.
    """
    async with log_tool_call("get_dashboard", env):
        environment = require_env(ctx, env)
        data = await _get(ctx, env, _uid(uid))
        out = {**_summary(environment, data), "dashboard": data.get("spec") or {}}
        limit: int = ctx.lifespan_context["settings"].grafana_max_dashboard_chars
        size = len(json.dumps(out))
        if size > limit:
            raise InvalidArgumentError(
                f"dashboard {uid!r} is {size} chars, over the {limit}-char limit "
                "(GRAFANA_MAX_DASHBOARD_CHARS); it is not returned truncated"
            )
        return out


async def create_dashboard(
    ctx: Context,
    env: str,
    dashboard: dict[str, Any],
    folder_uid: str | None = None,
) -> dict[str, Any]:
    """Create a new dashboard from the classic dashboard JSON model.

    `dashboard` needs at least `title`; typical keys are panels, templating, time, tags,
    schemaVersion. If it has a `uid`, that UID is used (it must not exist yet), otherwise one is
    generated. `id` and `version` are ignored. `folder_uid` (from list_folders) places the
    dashboard in a folder; omit it for the General folder.
    Returns {"uid", "title", "folderUid", "resourceVersion", "version", "url"}.
    """
    async with log_tool_call("create_dashboard", env):
        environment = require_env(ctx, env)
        spec = _spec_of(dashboard)
        given = dashboard.get("uid")
        uid = _uid(given) if given else "".join(secrets.choice(_UID_ALPHABET) for _ in range(14))
        metadata: dict[str, Any] = {"name": uid}
        if folder_uid:
            metadata["annotations"] = {FOLDER_ANNOTATION: _uid(folder_uid, "folder_uid")}
        manifest = {"apiVersion": API_VERSION, "kind": "Dashboard", "metadata": metadata}
        manifest["spec"] = spec
        await _runner(ctx).run(
            env, "dashboards create", {"api-version": API_VERSION}, stdin=_encode(manifest)
        )
        return _summary(environment, await _get(ctx, env, uid))


async def update_dashboard(
    ctx: Context,
    env: str,
    uid: str,
    dashboard: dict[str, Any],
    resource_version: str,
    folder_uid: str | None = None,
) -> dict[str, Any]:
    """Replace an existing dashboard with new dashboard JSON (the whole model, not a patch).

    Workflow: get_dashboard → edit its `dashboard` → update_dashboard with the same `uid` and
    the `resourceVersion` get_dashboard returned. If the dashboard changed in between, the update
    fails with a conflict: get it again and re-apply the edit. The dashboard stays in its folder
    unless `folder_uid` is given (moves it). Returns the new summary incl. `resourceVersion`.
    """
    async with log_tool_call("update_dashboard", env):
        environment = require_env(ctx, env)
        _uid(uid)
        if not isinstance(resource_version, str) or not _RESOURCE_VERSION_RE.fullmatch(
            resource_version
        ):
            raise InvalidArgumentError(
                "invalid `resource_version`: pass the resourceVersion from get_dashboard"
            )
        spec = _spec_of(dashboard)
        if dashboard.get("uid") not in (None, "", uid):
            raise InvalidArgumentError(
                f"`dashboard.uid` ({dashboard['uid']!r}) does not match `uid` ({uid!r}); "
                "use create_dashboard to copy a dashboard"
            )
        current = await _get(ctx, env, uid)
        cur_meta = current["metadata"]
        metadata: dict[str, Any] = {"name": uid, "resourceVersion": resource_version}
        annotations = dict(cur_meta.get("annotations") or {})
        if folder_uid:
            annotations[FOLDER_ANNOTATION] = _uid(folder_uid, "folder_uid")
        if annotations:
            metadata["annotations"] = annotations
        if cur_meta.get("labels"):
            metadata["labels"] = cur_meta["labels"]
        manifest = {"apiVersion": API_VERSION, "kind": "Dashboard", "metadata": metadata}
        manifest["spec"] = spec
        await _runner(ctx).run(
            env, "dashboards update", {"api-version": API_VERSION}, uid, stdin=_encode(manifest)
        )
        return _summary(environment, await _get(ctx, env, uid))


async def delete_dashboard(ctx: Context, env: str, uid: str, title: str) -> dict[str, Any]:
    """Delete a dashboard. `title` must equal the dashboard's current title exactly (a guard
    against deleting the wrong one; get it from search_dashboards or get_dashboard).

    Returns {"deleted": true, "uid", "title"}.
    """
    async with log_tool_call("delete_dashboard", env):
        require_env(ctx, env)
        _uid(uid)
        current = await _get(ctx, env, uid)
        actual = (current.get("spec") or {}).get("title")
        if actual != title:
            raise InvalidArgumentError(
                f"title mismatch: dashboard {uid!r} is titled {actual!r}, not {title!r}; "
                "nothing was deleted"
            )
        await _runner(ctx).run(
            env, "dashboards delete", {"api-version": API_VERSION, "force": "true"}, uid
        )
        return {"deleted": True, "uid": uid, "title": actual}
