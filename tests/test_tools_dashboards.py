from __future__ import annotations

import json
from typing import Any

import pytest

from grafana_mcp.exceptions import GcxError, InvalidArgumentError, UnknownEnvironmentError
from grafana_mcp.tools.dashboards import (
    API_VERSION,
    compact_search,
    create_dashboard,
    delete_dashboard,
    get_dashboard,
    search_dashboards,
    update_dashboard,
)
from tests.conftest import FIXTURES, FakeRunner

MUTATION = {"type": "gcx.mutation", "action": "ok", "target": {"kind": "Dashboard"}}


@pytest.fixture
def dash() -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FIXTURES / "dashboard_get.json").read_text())
    return data


@pytest.fixture
def dash_runner(runner: FakeRunner, dash: dict[str, Any]) -> FakeRunner:
    runner.responses["dashboards get"] = dash
    runner.responses["dashboards search"] = json.loads(
        (FIXTURES / "dashboard_search.json").read_text()
    )
    for cmd in ("create", "update", "delete"):
        runner.responses[f"dashboards {cmd}"] = MUTATION
    return runner


def _manifest(stdin: bytes | None) -> dict[str, Any]:
    assert stdin is not None
    data: dict[str, Any] = json.loads(stdin)
    return data


# --- search -----------------------------------------------------------------------------


async def test_search(ctx: Any, dash_runner: FakeRunner) -> None:
    out = await search_dashboards(ctx, "dev", query="api", tags=["prod"], folder_uids=["f1"])
    assert dash_runner.full_calls == [
        ("dev", "dashboards search", {"limit": 50, "tag": ["prod"], "folder": ["f1"]}, "api", None)
    ]
    assert out["result"] == [
        {"uid": "dash-uid-1", "title": "Service overview", "folderUid": "folder-uid-1", "tags": []},
        {
            "uid": "dash-uid-2",
            "title": "Queue depth",
            "folderUid": None,
            "tags": ["cloudwatch"],
        },
    ]


async def test_search_needs_a_filter(ctx: Any) -> None:
    with pytest.raises(InvalidArgumentError, match="at least one"):
        await search_dashboards(ctx, "dev")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"query": "x", "limit": 0},
        {"query": "x", "limit": 1001},
        {"query": "a\nb"},
        {"tags": ["ok", "bad\x00"]},
        {"folder_uids": ["-x"]},
    ],
)
async def test_search_rejects_bad_input(ctx: Any, kwargs: dict[str, Any]) -> None:
    with pytest.raises(InvalidArgumentError):
        await search_dashboards(ctx, "dev", **kwargs)


def test_compact_search_unknown_shape() -> None:
    assert compact_search({"other": 1}) == {"other": 1}


# --- get --------------------------------------------------------------------------------


async def test_get(ctx: Any, dash_runner: FakeRunner, dash: dict[str, Any]) -> None:
    out = await get_dashboard(ctx, "prod", "abc123")
    assert dash_runner.full_calls == [
        ("prod", "dashboards get", {"api-version": API_VERSION}, "abc123", None)
    ]
    assert out == {
        "uid": "abc123",
        "title": "Service overview",
        "folderUid": "fold1",
        "resourceVersion": "1000000000000001",
        "version": 3,
        "url": "https://grafana.example.com/d/abc123",
        "dashboard": dash["spec"],
    }


async def test_get_too_big_is_an_error_not_truncated(ctx: Any, dash_runner: FakeRunner) -> None:
    ctx.lifespan_context["settings"].grafana_max_dashboard_chars = 1000
    dash_runner.responses["dashboards get"]["spec"]["panels"] *= 100
    with pytest.raises(InvalidArgumentError, match="not returned truncated"):
        await get_dashboard(ctx, "prod", "abc123")


@pytest.mark.parametrize("uid", ["", "-rf", "a b", "a/b", "x" * 254, "a\n"])
async def test_get_rejects_bad_uid(ctx: Any, uid: str) -> None:
    with pytest.raises(InvalidArgumentError):
        await get_dashboard(ctx, "prod", uid)


async def test_get_unknown_env(ctx: Any) -> None:
    with pytest.raises(UnknownEnvironmentError):
        await get_dashboard(ctx, "nope", "abc")


async def test_get_unexpected_output(ctx: Any, runner: FakeRunner) -> None:
    runner.responses["dashboards get"] = [1, 2]
    with pytest.raises(GcxError):
        await get_dashboard(ctx, "prod", "abc")


# --- create -----------------------------------------------------------------------------


async def test_create_with_uid_and_folder(ctx: Any, dash_runner: FakeRunner) -> None:
    out = await create_dashboard(
        ctx,
        "dev",
        {"uid": "abc123", "id": 7, "version": 2, "title": "New", "panels": []},
        folder_uid="fold1",
    )
    env, command, flags, positional, stdin = dash_runner.full_calls[0]
    assert (env, command, flags, positional) == (
        "dev",
        "dashboards create",
        {"api-version": API_VERSION},
        None,
    )
    assert _manifest(stdin) == {
        "apiVersion": API_VERSION,
        "kind": "Dashboard",
        "metadata": {"name": "abc123", "annotations": {"grafana.app/folder": "fold1"}},
        "spec": {"title": "New", "panels": []},
    }
    assert dash_runner.full_calls[1][1:4] == (
        "dashboards get",
        {"api-version": API_VERSION},
        "abc123",
    )
    assert out["uid"] == "abc123"
    assert out["resourceVersion"] == "1000000000000001"
    assert "dashboard" not in out


async def test_create_generates_uid(ctx: Any, dash_runner: FakeRunner) -> None:
    await create_dashboard(ctx, "dev", {"title": "New"})
    manifest = _manifest(dash_runner.full_calls[0][4])
    uid = manifest["metadata"]["name"]
    assert len(uid) == 14 and uid.isalnum()
    assert "annotations" not in manifest["metadata"]
    assert dash_runner.full_calls[1][3] == uid


@pytest.mark.parametrize(
    "dashboard",
    [
        {},
        {"title": "  "},
        {"title": 5},
        {"kind": "Dashboard", "spec": {"title": "x"}},
        {"title": "x", "uid": "bad uid"},
    ],
)
async def test_create_rejects_bad_dashboard(
    ctx: Any, dash_runner: FakeRunner, dashboard: dict[str, Any]
) -> None:
    with pytest.raises(InvalidArgumentError):
        await create_dashboard(ctx, "dev", dashboard)
    assert dash_runner.full_calls == []


# --- update -----------------------------------------------------------------------------


async def test_update_keeps_metadata_and_folder(ctx: Any, dash_runner: FakeRunner) -> None:
    out = await update_dashboard(
        ctx, "prod", "abc123", {"uid": "abc123", "title": "Renamed", "panels": []}, "17"
    )
    calls = [(c[1], c[3]) for c in dash_runner.full_calls]
    assert calls == [
        ("dashboards get", "abc123"),
        ("dashboards update", "abc123"),
        ("dashboards get", "abc123"),
    ]
    assert _manifest(dash_runner.full_calls[1][4]) == {
        "apiVersion": API_VERSION,
        "kind": "Dashboard",
        "metadata": {
            "name": "abc123",
            "resourceVersion": "17",
            "annotations": {
                "grafana.app/folder": "fold1",
                "grafana.app/managed-by": "terraform",
                "grafana.app/updatedTimestamp": "2026-12-01T10:00:00Z",
            },
            "labels": {"grafana.app/deprecatedInternalID": "42"},
        },
        "spec": {"title": "Renamed", "panels": []},
    }
    assert out["uid"] == "abc123"


async def test_update_moves_folder(ctx: Any, dash_runner: FakeRunner) -> None:
    await update_dashboard(ctx, "prod", "abc123", {"title": "x"}, "17", folder_uid="other")
    manifest = _manifest(dash_runner.full_calls[1][4])
    assert manifest["metadata"]["annotations"]["grafana.app/folder"] == "other"


@pytest.mark.parametrize("rv", ["", "1 2", "x" * 65])
async def test_update_requires_resource_version(ctx: Any, dash_runner: FakeRunner, rv: str) -> None:
    with pytest.raises(InvalidArgumentError, match="resource_version"):
        await update_dashboard(ctx, "prod", "abc123", {"title": "x"}, rv)
    assert dash_runner.full_calls == []


async def test_update_rejects_uid_mismatch(ctx: Any, dash_runner: FakeRunner) -> None:
    with pytest.raises(InvalidArgumentError, match="does not match"):
        await update_dashboard(ctx, "prod", "abc123", {"uid": "other", "title": "x"}, "17")
    assert dash_runner.full_calls == []


async def test_update_conflict_propagates(ctx: Any, dash_runner: FakeRunner) -> None:
    dash_runner.responses["dashboards update"] = GcxError("409 Conflict")
    with pytest.raises(GcxError, match="Conflict"):
        await update_dashboard(ctx, "prod", "abc123", {"title": "x"}, "17")


# --- delete -----------------------------------------------------------------------------


async def test_delete(ctx: Any, dash_runner: FakeRunner) -> None:
    out = await delete_dashboard(ctx, "dev", "abc123", "Service overview")
    assert dash_runner.full_calls == [
        ("dev", "dashboards get", {"api-version": API_VERSION}, "abc123", None),
        ("dev", "dashboards delete", {"api-version": API_VERSION, "force": "true"}, "abc123", None),
    ]
    assert out == {"deleted": True, "uid": "abc123", "title": "Service overview"}


async def test_delete_title_mismatch_deletes_nothing(ctx: Any, dash_runner: FakeRunner) -> None:
    with pytest.raises(InvalidArgumentError, match="nothing was deleted"):
        await delete_dashboard(ctx, "dev", "abc123", "api activity")
    assert [c[1] for c in dash_runner.full_calls] == ["dashboards get"]
