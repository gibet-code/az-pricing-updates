"""Shared argument types for the published pricing tools."""

from __future__ import annotations

import argparse
from datetime import date
from pathlib import Path
from uuid import UUID


BUSINESS_ENTITY_METHODS = {
    "ea_department_name": "use_ea_department_name_from_billing_api",
    **{
        f"management_group_hierarchy_level_{level}": f"use_management_group_hierarchy_level_{level}"
        for level in range(7)
    },
}
BUSINESS_ENTITY_HELP = (
    "Methods: ea_department_name or management_group_hierarchy_level_0 through "
    "management_group_hierarchy_level_6. Level 0 is the tenant root."
)


def nonempty_source(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("Supply a nonempty file, directory or glob path.")
    return value


def path_argument(value: str) -> Path:
    return Path(nonempty_source(value))


def _directory_parent(path: Path) -> None:
    parent = path.parent
    while not parent.exists():
        ancestor = parent.parent
        if ancestor == parent:
            raise ValueError(f"Parent directory does not exist: {parent}")
        parent = ancestor
    if not parent.is_dir():
        raise ValueError(f"Parent must be a directory: {parent}")


def xlsx_output(value: str) -> Path:
    path = path_argument(value)
    try:
        if path.suffix.casefold() != ".xlsx":
            raise ValueError("Output must have an .xlsx extension.")
        if path.exists() and not path.is_file():
            raise ValueError("Output must be a file, not a directory.")
        _directory_parent(path)
    except (OSError, ValueError) as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    return path


def cache_directory(value: str) -> Path:
    path = path_argument(value)
    try:
        if path.exists() and not path.is_dir():
            raise ValueError("Cache path must be a directory.")
        _directory_parent(path)
    except (OSError, ValueError) as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    return path


def calendar_date(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() != value:
            raise ValueError("use YYYY-MM-DD")
        return parsed
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Supply a date in YYYY-MM-DD format, without a time: {exc}"
        ) from exc


def subscription_ids(value: str) -> list[str]:
    result: list[str] = []
    for item in value.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            subscription_id = str(UUID(item))
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"Invalid subscription ID: {item!r}") from exc
        if subscription_id not in result:
            result.append(subscription_id)
    if not result:
        raise argparse.ArgumentTypeError("Supply at least one subscription ID.")
    return result
