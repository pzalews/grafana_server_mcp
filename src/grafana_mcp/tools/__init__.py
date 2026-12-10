from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastmcp import FastMCP

from .cloudwatch import (
    cloudwatch_list_accounts,
    cloudwatch_list_dimensions,
    cloudwatch_list_metrics,
    cloudwatch_list_namespaces,
    cloudwatch_list_regions,
    cloudwatch_query,
)
from .dashboards import (
    create_dashboard,
    delete_dashboard,
    get_dashboard,
    search_dashboards,
    update_dashboard,
)
from .datasources import list_datasources
from .environments import list_environments
from .folders import list_folders
from .logs import logs_labels, logs_metrics, logs_query
from .metrics import metrics_labels, metrics_list_names, metrics_query


def register_all_tools(mcp: FastMCP) -> None:
    tools: list[Callable[..., Any]] = [
        list_environments,
        list_datasources,
        list_folders,
        search_dashboards,
        get_dashboard,
        create_dashboard,
        update_dashboard,
        delete_dashboard,
        metrics_list_names,
        metrics_labels,
        metrics_query,
        logs_labels,
        logs_query,
        logs_metrics,
        cloudwatch_list_regions,
        cloudwatch_list_namespaces,
        cloudwatch_list_metrics,
        cloudwatch_list_dimensions,
        cloudwatch_list_accounts,
        cloudwatch_query,
    ]
    for fn in tools:
        mcp.add_tool(fn)
