from __future__ import annotations

import json
from typing import Any

import pytest

from grafana_mcp.exceptions import DatasourceResolutionError, InvalidArgumentError
from grafana_mcp.tools.cloudwatch import (
    MAX_DIMENSIONS,
    cloudwatch_list_accounts,
    cloudwatch_list_dimensions,
    cloudwatch_list_metrics,
    cloudwatch_list_namespaces,
    cloudwatch_list_regions,
    cloudwatch_query,
    compact_cloudwatch,
)
from tests.conftest import FIXTURES, FakeRunner

CW = "datasources cloudwatch"


@pytest.fixture(autouse=True)
def _cloudwatch_datasource(runner: FakeRunner) -> None:
    runner.responses["datasources list"]["datasources"].append(
        {"uid": "cw-uid-1", "name": "CloudWatch", "type": "cloudwatch", "default": False}
    )


def last_call(runner: FakeRunner) -> tuple[str, str, dict[str, Any]]:
    return runner.calls[-1]


def cw_calls(runner: FakeRunner) -> list[tuple[str, str, dict[str, Any]]]:
    return [c for c in runner.calls if c[1].startswith(CW)]


# --- discovery tools --------------------------------------------------------------------


async def test_list_regions(ctx: Any, runner: FakeRunner) -> None:
    runner.responses[f"{CW} list-regions"] = ["us-east-1", "eu-west-1"]
    out = await cloudwatch_list_regions(ctx, "dev")
    assert last_call(runner) == ("dev", f"{CW} list-regions", {"datasource": "cw-uid-1"})
    assert out["result"] == ["us-east-1", "eu-west-1"]


async def test_list_namespaces(ctx: Any, runner: FakeRunner) -> None:
    await cloudwatch_list_namespaces(ctx, "dev", "eu-central-1", account_id="all")
    assert last_call(runner) == (
        "dev",
        f"{CW} list-namespaces",
        {"datasource": "cw-uid-1", "region": "eu-central-1", "account-id": "all"},
    )


async def test_list_metrics(ctx: Any, runner: FakeRunner) -> None:
    await cloudwatch_list_metrics(ctx, "dev", "us-east-1", "AWS/EC2", datasource="CloudWatch")
    assert last_call(runner) == (
        "dev",
        f"{CW} list-metrics",
        {"datasource": "cw-uid-1", "region": "us-east-1", "namespace": "AWS/EC2"},
    )


async def test_list_dimensions(ctx: Any, runner: FakeRunner) -> None:
    await cloudwatch_list_dimensions(
        ctx, "dev", "us-east-1", "AWS/EC2", "CPUUtilization", account_id="123456789012"
    )
    assert last_call(runner) == (
        "dev",
        f"{CW} list-dimensions",
        {
            "datasource": "cw-uid-1",
            "region": "us-east-1",
            "namespace": "AWS/EC2",
            "metric": "CPUUtilization",
            "account-id": "123456789012",
        },
    )


async def test_list_accounts(ctx: Any, runner: FakeRunner) -> None:
    await cloudwatch_list_accounts(ctx, "dev", "default")
    assert last_call(runner) == (
        "dev",
        f"{CW} list-accounts",
        {"datasource": "cw-uid-1", "region": "default"},
    )


async def test_unknown_cloudwatch_datasource(ctx: Any, runner: FakeRunner) -> None:
    with pytest.raises(DatasourceResolutionError, match="cw-uid-1"):
        await cloudwatch_list_regions(ctx, "dev", datasource="nope")
    assert not cw_calls(runner)


# --- query ------------------------------------------------------------------------------


async def test_query_defaults(ctx: Any, runner: FakeRunner) -> None:
    await cloudwatch_query(ctx, "dev", "us-east-1", "AWS/EC2", "CPUUtilization")
    assert last_call(runner) == (
        "dev",
        f"{CW} query",
        {
            "datasource": "cw-uid-1",
            "region": "us-east-1",
            "namespace": "AWS/EC2",
            "metric": "CPUUtilization",
            "statistic": "Average",
            "period": "auto",
            "since": "1h",
        },
    )


async def test_query_dimensions_and_range(ctx: Any, runner: FakeRunner) -> None:
    await cloudwatch_query(
        ctx,
        "dev",
        "us-east-1",
        "AWS/ApplicationELB",
        "HTTPCode_Target_5XX_Count",
        statistic="Sum",
        period="300",
        dimensions={"LoadBalancer": "app/my-lb/50dc6c495c0c9188", "TargetGroup": "*"},
        account_id="all",
        from_="now-6h",
        to="now",
    )
    flags = last_call(runner)[2]
    assert flags["dimensions"] == [
        "LoadBalancer=app/my-lb/50dc6c495c0c9188",
        "TargetGroup=*",
    ]
    assert flags["from"] == "now-6h"
    assert flags["to"] == "now"
    assert "since" not in flags
    assert flags["statistic"] == "Sum"
    assert flags["period"] == "300"
    assert flags["account-id"] == "all"


@pytest.mark.parametrize("statistic", ["p99", "p99.9", "tm90", "SampleCount", "Maximum"])
async def test_query_accepts_statistics(ctx: Any, runner: FakeRunner, statistic: str) -> None:
    await cloudwatch_query(ctx, "dev", "us-east-1", "AWS/EC2", "CPU", statistic=statistic)
    assert last_call(runner)[2]["statistic"] == statistic


async def test_query_from_overrides_since(ctx: Any, runner: FakeRunner) -> None:
    await cloudwatch_query(ctx, "dev", "us-east-1", "AWS/EC2", "CPU", since="2h", from_="now-3h")
    flags = last_call(runner)[2]
    assert flags["from"] == "now-3h"
    assert "since" not in flags


async def test_query_returns_compacted(ctx: Any, runner: FakeRunner) -> None:
    runner.responses[f"{CW} query"] = json.loads((FIXTURES / "cloudwatch_query.json").read_text())
    out = await cloudwatch_query(ctx, "dev", "us-east-1", "AWS/EC2", "CPUUtilization")
    assert out["result"] == [
        {
            "name": "i-0123456789abcdef0",
            "labels": {"Series": "i-0123456789abcdef0"},
            "values": [["2024-01-01T00:00:00Z", 1.5], ["2024-01-01T00:05:00Z", 2.25]],
        }
    ]


# --- validation -------------------------------------------------------------------------

BAD_ARGS: list[dict[str, Any]] = [
    {"region": "us-east-1,eu-west-1"},
    {"region": "--open"},
    {"region": "US-EAST-1"},
    {"namespace": "AWS/EC2,AWS/RDS"},
    {"namespace": ""},
    {"namespace": "x" * 256},
    {"metric": 'CPU"Utilization'},
    {"metric": "CPU,x"},
    {"metric": "CPU\nx"},
    {"metric": ""},
    {"statistic": "Average;rm"},
    {"statistic": "p999"},
    {"period": "0"},
    {"period": "86401"},
    {"period": "5m"},
    {"account_id": "12345"},
    {"account_id": "ALL"},
    {"dimensions": {"InstanceId": "i-1,Other=x"}},
    {"dimensions": {"Instance=Id": "i-1"}},
    {"dimensions": {"InstanceId": 'i-"1'}},
    {"dimensions": {'Inst"ance': "i-1"}},
    {"dimensions": {"InstanceId": "i-1\nx"}},
    {"dimensions": {"InstanceId": "i-1\x00"}},
    {"dimensions": {"": "i-1"}},
    {"dimensions": {"InstanceId": ""}},
    {"dimensions": {"InstanceId": "x" * 1025}},
    {"dimensions": {f"k{i}": "v" for i in range(MAX_DIMENSIONS + 1)}},
]


@pytest.mark.parametrize("bad", BAD_ARGS)
async def test_query_rejects_bad_input(ctx: Any, runner: FakeRunner, bad: dict[str, Any]) -> None:
    args: dict[str, Any] = {
        "region": "us-east-1",
        "namespace": "AWS/EC2",
        "metric": "CPUUtilization",
    } | bad
    with pytest.raises(InvalidArgumentError):
        await cloudwatch_query(ctx, "dev", **args)
    assert not runner.calls  # rejected before datasource lookup or gcx


async def test_discovery_rejects_bad_region(ctx: Any, runner: FakeRunner) -> None:
    with pytest.raises(InvalidArgumentError):
        await cloudwatch_list_namespaces(ctx, "dev", "us-east-1 --open")
    with pytest.raises(InvalidArgumentError):
        await cloudwatch_list_dimensions(ctx, "dev", "us-east-1", "AWS/EC2", "CPU,x")
    assert not runner.calls


# --- compaction -------------------------------------------------------------------------


def test_compact_cloudwatch_passes_unknown_shapes() -> None:
    assert compact_cloudwatch({"foo": 1}) == {"foo": 1}
    assert compact_cloudwatch([1, 2]) == [1, 2]
    broken = {"frames": [{"name": "x", "values": [1]}]}  # no timestamps
    assert compact_cloudwatch(broken) == broken
