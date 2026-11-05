"""Console progress for Standard SSD assessments."""

from __future__ import annotations

from collections import Counter
from types import TracebackType
from typing import Iterable

from rich.console import Console, Group
from rich.live import Live
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn
from rich.text import Text

from pricing_updates.ssd_cap_change.impact import STATUSES, Assessment


class AssessmentProgress:
    def __init__(
        self, total_disks: int, total_batches: int, *,
        initial_results: Iterable[Assessment] = (),
        retail_currency: str | None = None, console: Console | None = None,
    ) -> None:
        self._console = console or Console(stderr=True)
        self._total_batches = total_batches
        self._retail_currency = retail_currency
        self._counts: Counter[str] = Counter()
        self._affected = self._above_old = self._above_new = self._usage_completed = 0
        self._additional = 0.0
        self._cost_impact = 0.0
        self._progress = Progress(
            TextColumn("SSD assessments"), BarColumn(), MofNCompleteColumn(),
            TimeElapsedColumn(), TextColumn("Batches {task.fields[batches]}"),
            console=self._console, auto_refresh=False,
        )
        self._task = self._progress.add_task("", total=total_disks, batches=f"0/{total_batches}")
        self._live = Live(
            self._update(initial_results, 0), console=self._console, refresh_per_second=4,
        )

    def __enter__(self) -> AssessmentProgress:
        self._live.__enter__()
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None,
        exc_value: BaseException | None, traceback: TracebackType | None,
    ) -> None:
        try:
            if exc_type is None:
                self._progress.stop_task(self._task)
                self.update((), self._total_batches)
        finally:
            self._live.__exit__(exc_type, exc_value, traceback)
        if exc_type is None:
            self._console.print()

    def update(self, results: Iterable[Assessment], completed_batches: int) -> None:
        self._live.update(self._update(results, completed_batches))

    def _update(self, results: Iterable[Assessment], completed_batches: int) -> Group:
        items = list(results)
        self._counts.update(result.status for result in items)
        self._usage_completed += sum(result.quantity_source == "Usage details" for result in items)
        self._affected += sum(
            (result.cost_difference or 0) > 0 if self._retail_currency is not None
            else (result.additional or 0) > 0
            for result in items
        )
        self._above_old += sum((result.hours_above_old_cap or 0) > 0 for result in items)
        self._above_new += sum((result.hours_above_new_cap or 0) > 0 for result in items)
        self._additional += sum(result.additional or 0 for result in items)
        self._cost_impact += sum(
            result.cost_difference for result in items if result.cost_difference is not None
        )
        self._progress.update(
            self._task, advance=len(items), batches=f"{completed_batches}/{self._total_batches}",
        )
        return Group(
            self._progress.get_renderable(),
            Text(" | ".join(f"{status}: {self._counts[status]}" for status in STATUSES)),
            Text(
                f"Completed from usage: {self._usage_completed} | "
                f"{'Impacted disks' if self._retail_currency is not None else 'Disks with additional operations'}: "
                f"{self._affected} | Above old cap: {self._above_old} | "
                f"Above new cap: {self._above_new} | Additional operations: {self._additional:,.0f}"
                + (
                    f" | Estimated cost impact: {self._retail_currency} {self._cost_impact:,.2f}"
                    if self._retail_currency is not None else ""
                )
            ),
        )
