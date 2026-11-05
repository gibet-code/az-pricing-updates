"""Standard SSD Monitor batches, response parsing, and transport retries."""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from random import uniform
from time import sleep
from typing import Any, Iterable

from azure.core.credentials import TokenCredential
from azure.core.exceptions import AzureError
from azure.core.pipeline import PipelineRequest, PipelineResponse
from azure.core.pipeline.policies import RetryPolicy
from azure.core.rest import HttpRequest, HttpResponse
from azure.monitor.querymetrics import MetricAggregationType, MetricsClient, MetricsQueryResult

from pricing_updates.ssd_cap_change.impact import (
    METRIC_NAMES, READ_METRIC, WRITE_METRIC, Assessment, Disk, HourlyActivity, TimeWindow,
    estimate_impact, failed_assessment, transactions_per_io, utc_hour,
)


logger = logging.getLogger(__name__)
BATCH_SIZE = 50
DEFAULT_METRICS_READ_TIMEOUT = 120
EMBEDDED_THROTTLE_RETRIES = 4


def parse_metrics(response: MetricsQueryResult, window: TimeWindow) -> list[HourlyActivity]:
    if response.granularity != timedelta(hours=1):
        raise ValueError(f"Expected PT1H metrics, received {response.granularity!r}")
    metrics: dict[str, dict[datetime, float | None]] = {}
    for metric in response.metrics:
        name = metric.name
        if name not in METRIC_NAMES or name in metrics:
            raise ValueError(f"Unexpected or duplicate metric: {name!r}")
        if metric.unit != "CountPerSecond":
            raise ValueError(f"Unexpected unit for {name}: {metric.unit!r}")
        series = metric.timeseries or []
        if len(series) > 1:
            raise ValueError(f"Expected at most one time series for {name}")
        points: dict[datetime, float | None] = {}
        for point in series[0].data if series else ():
            timestamp = utc_hour(point.timestamp)
            if not window.start <= timestamp < window.end:
                raise ValueError(f"{name}: timestamp outside requested window: {timestamp}")
            if timestamp in points:
                raise ValueError(f"{name}: duplicate timestamp: {timestamp}")
            points[timestamp] = point.average
        metrics[name] = points
    if set(metrics) != set(METRIC_NAMES):
        raise ValueError("The response did not contain both requested disk metrics")
    timestamps = sorted(set(metrics[READ_METRIC]) | set(metrics[WRITE_METRIC]))
    return [
        HourlyActivity(
            timestamp, metrics[READ_METRIC].get(timestamp),
            metrics[WRITE_METRIC].get(timestamp),
        )
        for timestamp in timestamps
    ]


@dataclass(frozen=True)
class DiskBatch:
    subscription_id: str
    location: str
    disks: tuple[Disk, ...]


def build_batches(disks: Iterable[Disk]) -> list[DiskBatch]:
    groups: dict[tuple[str, str], list[Disk]] = defaultdict(list)
    seen: set[str] = set()
    for disk in disks:
        if disk.resource_id.lower() in seen:
            raise ValueError(f"Duplicate disk for batching: {disk.resource_id}")
        seen.add(disk.resource_id.lower())
        location = disk.location.strip().lower()
        if not location or not location.isalnum():
            raise ValueError(f"Invalid Azure region for {disk.resource_id}: {location!r}")
        groups[(disk.subscription_id.lower(), location)].append(disk)
    batches = []
    for (subscription_id, location), records in sorted(groups.items()):
        records.sort(key=lambda disk: disk.resource_id.lower())
        batches.extend(
            DiskBatch(subscription_id, location, tuple(records[index:index + BATCH_SIZE]))
            for index in range(0, len(records), BATCH_SIZE)
        )
    return batches


class _BatchRetryPolicy(RetryPolicy[HttpRequest, HttpResponse]):
    def __init__(self, batch: DiskBatch) -> None:
        super().__init__(
            retry_total=4, retry_connect=4, retry_read=4, retry_status=4,
            retry_backoff_factor=1, retry_backoff_max=60, timeout=300,
        )
        self._batch = batch

    def increment(
        self, settings: dict[str, Any],
        response: PipelineRequest[HttpRequest] | PipelineResponse[HttpRequest, HttpResponse] | None = None,
        error: Exception | None = None,
    ) -> bool:
        retry = super().increment(settings, response=response, error=error)
        if retry:
            if error is not None:
                reason = f"{type(error).__name__}: {error}"
            elif isinstance(response, PipelineResponse):
                reason = f"HTTP {response.http_response.status_code}"
            else:
                reason = "Transient request failure"
            retry_after = self.get_retry_after(response) if isinstance(response, PipelineResponse) else None
            delay = retry_after or self.get_backoff_time(settings)
            logger.warning(
                "Retrying metrics batch (%s / %s, %d disks), next attempt %d/%d "
                "after %.1fs: %s",
                self._batch.subscription_id, self._batch.location, len(self._batch.disks),
                len(settings["history"]) + 1, self.total_retries + 1, delay, reason,
            )
        return retry


def collect_batch_assessments(
    batch: DiskBatch, window: TimeWindow, credential: TokenCredential,
    metrics_read_timeout: int = DEFAULT_METRICS_READ_TIMEOUT,
    *, estimated_io_size_kib: float | None = None,
) -> list[Assessment]:
    transactions_per_io(estimated_io_size_kib)
    results: dict[str, Assessment] = {}
    pending = batch
    for attempt in range(EMBEDDED_THROTTLE_RETRIES + 1):
        try:
            assessments, throttled = _collect_batch_attempt(
                pending, window, credential, metrics_read_timeout,
                estimated_io_size_kib=estimated_io_size_kib,
            )
        except (AzureError, ValueError) as exc:
            if attempt == 0:
                raise
            logger.error(
                "Throttled metrics retry failed (%s / %s, %d disks): %s",
                pending.subscription_id, pending.location, len(pending.disks), exc,
            )
            for disk in pending.disks:
                resource_id = disk.resource_id.lower()
                previous = results[resource_id].warning
                results[resource_id] = failed_assessment(
                    disk, f"{previous}; throttling retry failed: {exc}",
                )
            break
        results.update((item.disk.resource_id.lower(), item) for item in assessments)
        if not throttled:
            break
        if attempt == EMBEDDED_THROTTLE_RETRIES:
            logger.error(
                "Embedded metrics throttling retries exhausted (%s / %s, %d disks)",
                pending.subscription_id, pending.location, len(throttled),
            )
            for resource_id in throttled:
                item = results[resource_id]
                results[resource_id] = replace(
                    item, warning=f"{item.warning}; embedded throttling retries exhausted",
                )
            break
        pending = replace(
            pending,
            disks=tuple(disk for disk in pending.disks if disk.resource_id.lower() in throttled),
        )
        backoff = min(4 * 2**attempt, 60)
        delay = uniform(backoff / 2, backoff)
        logger.warning(
            "Retrying throttled metrics (%s / %s, %d disks), next attempt %d/%d "
            "after %.1fs: embedded Throttled/TooManyRequests response",
            pending.subscription_id, pending.location, len(pending.disks),
            attempt + 2, EMBEDDED_THROTTLE_RETRIES + 1, delay,
        )
        sleep(delay)
    return list(results.values())


def _collect_batch_attempt(
    batch: DiskBatch, window: TimeWindow, credential: TokenCredential,
    metrics_read_timeout: int,
    *, estimated_io_size_kib: float | None = None,
) -> tuple[list[Assessment], set[str]]:
    if metrics_read_timeout <= 0:
        raise ValueError("metrics_read_timeout must be greater than zero")
    metadata: list[tuple[str, str, bool]] = []

    def capture_response(response: PipelineResponse[HttpRequest, HttpResponse]) -> None:
        if response.http_response.status_code != 200:
            return
        payload = json.loads(response.http_response.text())
        if not isinstance(payload, dict) or not isinstance(payload.get("values"), list):
            raise ValueError("Batch response has no resource result list")
        for resource in payload["values"]:
            if not isinstance(resource, dict) or not isinstance(resource.get("resourceid"), str):
                raise ValueError("Batch response has a missing resource ID")
            errors = []
            codes: list[str] = []
            if resource.get("error"):
                errors.append(str(resource["error"]))
                resource_error = resource["error"]
                codes.append(
                    str(resource_error.get("code", "")).casefold()
                    if isinstance(resource_error, dict) else ""
                )
            for metric in resource.get("value", []):
                code = metric.get("errorCode")
                if code and code != "Success":
                    codes.append(str(code).casefold())
                    errors.append(
                        f"{metric.get('name', {}).get('value')}: "
                        f"{code}: {metric.get('errorMessage', '')}"
                    )
            retryable = bool(codes) and all(
                code in {"throttled", "toomanyrequests"} for code in codes
            )
            metadata.append((resource["resourceid"].lower(), "; ".join(errors), retryable))

    retry_policy = _BatchRetryPolicy(batch)
    with MetricsClient(
        f"https://{batch.location}.metrics.monitor.azure.com", credential,
        retry_policy=retry_policy,
        connection_timeout=10, read_timeout=metrics_read_timeout,
    ) as client:
        responses = client.query_resources(
            resource_ids=[disk.resource_id for disk in batch.disks],
            metric_namespace="Microsoft.Compute/disks",
            metric_names=list(METRIC_NAMES),
            timespan=(window.start, window.end),
            granularity=timedelta(hours=1),
            aggregations=[MetricAggregationType.AVERAGE],
            raw_response_hook=capture_response,
            retry_on_methods=["POST"],
        )
    # The SDK omits resource IDs and metric-level errors from its public models.
    if len(metadata) != len(responses):
        raise ValueError("Batch result count does not match response metadata")
    requested = {disk.resource_id.lower(): disk for disk in batch.disks}
    returned = [resource_id for resource_id, _, _ in metadata]
    if len(set(returned)) != len(returned) or set(returned) - requested.keys():
        raise ValueError("Batch response contains duplicate or unrequested resource IDs")
    results = []
    throttled: set[str] = set()
    for (resource_id, error, retryable), response in zip(metadata, responses):
        disk = requested[resource_id]
        try:
            if error:
                if retryable:
                    throttled.add(resource_id)
                raise ValueError(error)
            if response.resource_region and response.resource_region.lower() != batch.location:
                raise ValueError(f"Unexpected batch response region: {response.resource_region}")
            results.append(estimate_impact(
                disk, window, parse_metrics(response, window),
                estimated_io_size_kib=estimated_io_size_kib,
            ))
        except ValueError as exc:
            results.append(failed_assessment(disk, str(exc)))
    results.extend(
        failed_assessment(disk, "Disk missing from batch response")
        for resource_id, disk in requested.items() if resource_id not in returned
    )
    return results, throttled
