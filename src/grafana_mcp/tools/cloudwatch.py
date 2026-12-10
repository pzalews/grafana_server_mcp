"""CloudWatch tools: region/namespace/metric/dimension discovery and metric queries.

gcx only supports CloudWatch *metric* queries (no Logs Insights). Every user value is validated
here before it reaches gcx. Dimension keys and values must not contain `,` or `"`: gcx parses
`--dimensions` as CSV (pflag stringToString), so those characters could inject extra filters.
"""

from __future__ import annotations

import re
from typing import Annotated, Any

from fastmcp import Context
from pydantic import Field

from grafana_mcp.exceptions import InvalidArgumentError
from grafana_mcp.gcx import GcxRunner
from grafana_mcp.logging_setup import log_tool_call

from ._common import flags_of, require_env, resolve_datasource, result, validate_time

MAX_DIMENSIONS = 30  # AWS limit per metric
MAX_PERIOD = 86_400

_REGION_RE = re.compile(r"[a-z]{2}(?:-[a-z]+)+-\d{1,2}|default")
_NAMESPACE_RE = re.compile(r"[A-Za-z0-9 ._/#:-]{1,255}")
_METRIC_RE = re.compile(r'[^\x00-\x1f\x7f,"]{1,255}')
_DIM_KEY_RE = re.compile(r'[^\x00-\x1f\x7f,"=]{1,255}')
_DIM_VALUE_RE = re.compile(r'[^\x00-\x1f\x7f,"]{1,1024}')
_STATISTICS = frozenset({"Average", "Sum", "Maximum", "Minimum", "SampleCount"})
_EXTENDED_STAT_RE = re.compile(r"(?:p|tm|wm|tc|ts)\d{1,2}(?:\.\d{1,3})?")
_ACCOUNT_RE = re.compile(r"\d{12}|all")
_PERIOD_RE = re.compile(r"\d{1,5}")


def _check(pattern: re.Pattern[str], value: str, name: str, hint: str) -> str:
    # fullmatch: unlike `$`, it never accepts a trailing newline.
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise InvalidArgumentError(f"invalid `{name}`: expected {hint}")
    return value


def _region(value: str) -> str:
    return _check(_REGION_RE, value, "region", 'an AWS region like "us-east-1" or "default"')


def _namespace(value: str) -> str:
    return _check(
        _NAMESPACE_RE, value, "namespace", 'a CloudWatch namespace like "AWS/EC2" (1-255 chars)'
    )


def _metric(value: str) -> str:
    return _check(
        _METRIC_RE, value, "metric", "a metric name (1-255 chars, no commas, quotes or newlines)"
    )


def _account(value: str | None) -> str | None:
    if value is None:
        return None
    return _check(_ACCOUNT_RE, value, "account_id", 'a 12-digit AWS account ID or "all"')


def _statistic(value: str) -> str:
    if value in _STATISTICS or _EXTENDED_STAT_RE.fullmatch(value):
        return value
    raise InvalidArgumentError(
        "invalid `statistic`: expected Average, Sum, Maximum, Minimum, SampleCount "
        'or a percentile/trimmed mean like "p99" or "tm90"'
    )


def _period(value: str) -> str:
    if value == "auto":
        return value
    if _PERIOD_RE.fullmatch(value) and 1 <= int(value) <= MAX_PERIOD:
        return value
    raise InvalidArgumentError(
        f'invalid `period`: expected "auto" or seconds between 1 and {MAX_PERIOD}, e.g. "300"'
    )


def _dimensions(dims: dict[str, str] | None) -> list[str] | None:
    if not dims:
        return None
    if len(dims) > MAX_DIMENSIONS:
        raise InvalidArgumentError(f"at most {MAX_DIMENSIONS} dimensions are allowed")
    hint = "no commas, quotes, newlines; keys without '='"
    out: list[str] = []
    for key, value in dims.items():
        _check(_DIM_KEY_RE, key, "dimensions", f"key of 1-255 chars ({hint})")
        _check(_DIM_VALUE_RE, value, "dimensions", f"value of 1-1024 chars or '*' ({hint})")
        out.append(f"{key}={value}")
    return out


def compact_cloudwatch(data: Any) -> Any:
    """Compact Grafana data frames to [{"labels", "values": [[ts, v], ...]}].

    Accepts `{"results": {ref: {"frames": [...]}}}`, `{"frames": [...]}` or a list of frames.
    Any unrecognised shape is passed through unchanged.
    """
    frames: list[Any] | None = None
    if isinstance(data, dict) and isinstance(data.get("results"), dict):
        frames = []
        for res in data["results"].values():
            if not isinstance(res, dict) or not isinstance(res.get("frames"), list):
                return data
            frames.extend(res["frames"])
    elif isinstance(data, dict) and isinstance(data.get("frames"), list):
        frames = data["frames"]
    elif (
        isinstance(data, list) and data and all(isinstance(f, dict) and "schema" in f for f in data)
    ):
        frames = data
    if frames is None:
        return data

    out: list[dict[str, Any]] = []
    for frame in frames:
        series = _frame_series(frame)
        if series is None:
            return data
        out.extend(series)
    return out


def _frame_series(frame: Any) -> list[dict[str, Any]] | None:
    if not isinstance(frame, dict):
        return None
    fields = (frame.get("schema") or {}).get("fields")
    values = (frame.get("data") or {}).get("values")
    if not isinstance(fields, list) or not isinstance(values, list):
        return None
    if len(fields) != len(values) or not all(isinstance(f, dict) for f in fields):
        return None
    time_idx = next((i for i, f in enumerate(fields) if f.get("type") == "time"), None)
    if time_idx is None or not isinstance(values[time_idx], list):
        return None
    times = values[time_idx]
    series: list[dict[str, Any]] = []
    for i, field in enumerate(fields):
        if i == time_idx:
            continue
        column = values[i]
        if not isinstance(column, list):
            return None
        points = [list(p) for p in zip(times, column, strict=False)]
        series.append({"labels": field.get("labels") or {}, "values": points})
    return series


async def cloudwatch_list_regions(
    ctx: Context, env: str, datasource: str | None = None
) -> dict[str, Any]:
    """List the AWS regions exposed by a CloudWatch datasource.

    `datasource` is a UID or exact name (optional when the environment has one CloudWatch).
    """
    async with log_tool_call("cloudwatch_list_regions", env):
        require_env(ctx, env)
        uid = await resolve_datasource(ctx, env, "cloudwatch", datasource)
        runner: GcxRunner = ctx.lifespan_context["runner"]
        data = await runner.run(env, "datasources cloudwatch list-regions", {"datasource": uid})
        return result(ctx, data)


async def cloudwatch_list_namespaces(
    ctx: Context,
    env: str,
    region: str,
    datasource: str | None = None,
    account_id: str | None = None,
) -> dict[str, Any]:
    """List CloudWatch namespaces (e.g. "AWS/EC2") visible in `region`.

    `account_id` (12 digits or "all") is for cross-account monitoring datasources.
    """
    async with log_tool_call("cloudwatch_list_namespaces", env):
        require_env(ctx, env)
        flags = flags_of(region=_region(region), **{"account-id": _account(account_id)})
        uid = await resolve_datasource(ctx, env, "cloudwatch", datasource)
        runner: GcxRunner = ctx.lifespan_context["runner"]
        data = await runner.run(
            env, "datasources cloudwatch list-namespaces", {"datasource": uid} | flags
        )
        return result(ctx, data)


async def cloudwatch_list_metrics(
    ctx: Context,
    env: str,
    region: str,
    namespace: str,
    datasource: str | None = None,
    account_id: str | None = None,
) -> dict[str, Any]:
    """List the CloudWatch metrics in `namespace` (e.g. "AWS/Lambda") and `region`."""
    async with log_tool_call("cloudwatch_list_metrics", env):
        require_env(ctx, env)
        flags = flags_of(
            region=_region(region),
            namespace=_namespace(namespace),
            **{"account-id": _account(account_id)},
        )
        uid = await resolve_datasource(ctx, env, "cloudwatch", datasource)
        runner: GcxRunner = ctx.lifespan_context["runner"]
        data = await runner.run(
            env, "datasources cloudwatch list-metrics", {"datasource": uid} | flags
        )
        return result(ctx, data)


async def cloudwatch_list_dimensions(
    ctx: Context,
    env: str,
    region: str,
    namespace: str,
    metric: str,
    datasource: str | None = None,
    account_id: str | None = None,
) -> dict[str, Any]:
    """List the dimension keys (e.g. "InstanceId") of one CloudWatch metric."""
    async with log_tool_call("cloudwatch_list_dimensions", env):
        require_env(ctx, env)
        flags = flags_of(
            region=_region(region),
            namespace=_namespace(namespace),
            metric=_metric(metric),
            **{"account-id": _account(account_id)},
        )
        uid = await resolve_datasource(ctx, env, "cloudwatch", datasource)
        runner: GcxRunner = ctx.lifespan_context["runner"]
        data = await runner.run(
            env, "datasources cloudwatch list-dimensions", {"datasource": uid} | flags
        )
        return result(ctx, data)


async def cloudwatch_list_accounts(
    ctx: Context, env: str, region: str, datasource: str | None = None
) -> dict[str, Any]:
    """List AWS accounts linked to a cross-account monitoring CloudWatch datasource.

    Other datasources return an error (404) here.
    """
    async with log_tool_call("cloudwatch_list_accounts", env):
        require_env(ctx, env)
        flags = {"region": _region(region)}
        uid = await resolve_datasource(ctx, env, "cloudwatch", datasource)
        runner: GcxRunner = ctx.lifespan_context["runner"]
        data = await runner.run(
            env, "datasources cloudwatch list-accounts", {"datasource": uid} | flags
        )
        return result(ctx, data)


async def cloudwatch_query(
    ctx: Context,
    env: str,
    region: str,
    namespace: str,
    metric: str,
    statistic: str = "Average",
    period: str = "auto",
    dimensions: dict[str, str] | None = None,
    datasource: str | None = None,
    account_id: str | None = None,
    since: str | None = "1h",
    from_: Annotated[str | None, Field(alias="from")] = None,
    to: str | None = None,
) -> dict[str, Any]:
    """Run a CloudWatch metric query; returns [{"labels", "values": [[ts_ms, v], ...]}].

    Structured, no expression language: `namespace` (e.g. "AWS/EC2"), `metric` (e.g.
    "CPUUtilization"), `statistic` (Average, Sum, Maximum, Minimum, SampleCount, or e.g. "p99"),
    `period` in seconds (e.g. "300") or "auto". `dimensions` filters, e.g.
    {"InstanceId": "i-0123456789abcdef0"}; "*" matches any value; omit to aggregate.
    Time range: `since` (default "1h") XOR `from` (e.g. "now-6h" or RFC3339) with optional
    `to`. The MCP parameter is named `from`. Discover names with cloudwatch_list_namespaces /
    cloudwatch_list_metrics / cloudwatch_list_dimensions first.
    """
    async with log_tool_call("cloudwatch_query", env):
        require_env(ctx, env)
        if from_:
            since = None
        validate_time(since, from_, to)
        flags = flags_of(
            region=_region(region),
            namespace=_namespace(namespace),
            metric=_metric(metric),
            statistic=_statistic(statistic),
            period=_period(period),
            dimensions=_dimensions(dimensions),
            since=since,
            to=to,
            **{"account-id": _account(account_id), "from": from_},
        )
        uid = await resolve_datasource(ctx, env, "cloudwatch", datasource)
        runner: GcxRunner = ctx.lifespan_context["runner"]
        data = await runner.run(env, "datasources cloudwatch query", {"datasource": uid} | flags)
        return result(ctx, compact_cloudwatch(data))
