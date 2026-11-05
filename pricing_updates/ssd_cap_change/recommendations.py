"""Pure eligibility, provisioned sizing, and financial Premium comparisons."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal, TypeGuard

from pricing_updates.ssd_cap_change.impact import Assessment, TIERS, TimeWindow, get_tier


MONTHLY_HOURS = 730
Family = Literal["Standard", "v1", "v2"]
PriceKey = tuple[str, Family, str, str]
PREMIUM_TIERS = tuple(tier.name.replace("E", "P") for tier in TIERS)
COMPONENTS = ("capacity", "iops", "throughput")
OWNER = re.compile(
    r"^/subscriptions/[^/]+/resourcegroups/[^/]+/providers/microsoft\.compute/"
    r"(?:virtualmachines/[^/]+|virtualmachinescalesets/[^/]+/virtualmachines/[^/]+)$",
    re.IGNORECASE,
)

CAVEATS = (
    "Financial candidates only, not migration approval. Same region/redundancy and "
    "baseline provisioned performance; burst equivalence is not guaranteed.",
    "Verify Premium-compatible VM, uncached/aggregate VM limits, performance tier, "
    "zone/nonzonal deployment, quota and current capacity before migration. "
    "Resource SKU capabilities/restrictions are sampled from one subscription "
    "and assumed identical elsewhere; validate target-subscription availability.",
    "v2: Data/LRS only; host caching must be None. Validate 512-sector conversion, "
    "encryption, Gallery origin, Azure Backup Enhanced policy and Site Recovery. "
    "Detailed VM/protection/quota prerequisites were not queried.",
    "Migration can require downtime and degrade performance temporarily. Savings "
    "exclude snapshots, Backup transitions, temporary resources and migration costs.",
    "Current provisioned Standard SSD size is held constant over the period. "
    "Monthly equivalents use 730 hours, not exact invoice/calendar-month proration.",
)


class RecommendationError(ValueError):
    def __init__(self, code: str, message: str, meter_id: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.meter_id = meter_id


def finite_number(value: object, *, positive: bool = False) -> TypeGuard[int | float]:
    return (
        not isinstance(value, bool) and isinstance(value, (int, float))
        and math.isfinite(value) and (value > 0 if positive else value >= 0)
    )


@dataclass(frozen=True)
class Diagnostic:
    resource_id: str
    family: str
    code: str
    reason: str
    outcome: str = "Excluded"
    evidence_source: str = ""
    observed_at: str = ""
    meter_ids: str = ""


@dataclass(frozen=True)
class DiskSnapshot:
    resource_id: str
    sku: str
    region: str
    capacity_gib: float | None
    created_at: datetime | None
    observed_at: datetime
    state: str = ""
    provisioning_state: str = ""
    owners: tuple[str, ...] = ()
    role: str = "Unknown"
    caching: str = "Unknown"
    zones: tuple[str, ...] = ()
    vm_zones: tuple[str, ...] = ()
    vm_size: str = ""
    premium_io: bool | None = None
    configured_iops: float | None = None
    configured_throughput: float | None = None
    performance_plus: bool | None = None
    max_shares: int = 1
    encryption_type: str = ""
    gallery_origin: bool = False
    guest_encryption: bool = False
    security_type: str = ""
    bursting_enabled: bool = False
    last_ownership_update: datetime | None = None
    warning: str = ""

    @property
    def redundancy(self) -> str:
        return self.sku.rsplit("_", 1)[-1].upper()


@dataclass(frozen=True)
class DiskSku:
    name: str
    tier: str
    family: Family
    region: str
    redundancy: str
    max_gib: float | None
    iops: float | None
    throughput: float | None
    min_gib: float | None = 1
    min_iops: float | None = 3000
    min_throughput: float | None = 125
    iops_per_gib: float | None = None
    throughput_per_iops: float = 0.25
    plus_iops: float | None = None
    plus_throughput: float | None = None
    zones: tuple[str, ...] = ()
    restricted: bool = False
    restricted_zones: tuple[str, ...] = ()
    restriction_reason: str = ""

    def available(self, disk: DiskSnapshot) -> bool:
        return (
            self.region == disk.region and self.redundancy == disk.redundancy
            and not self.restricted
            and not set(disk.zones).intersection(self.restricted_zones)
            and (not disk.zones or not self.zones or set(disk.zones).issubset(self.zones))
        )


@dataclass(frozen=True)
class PriceBand:
    minimum: float
    rate: float


@dataclass(frozen=True)
class DiskPrice:
    key: PriceKey
    meter_id: str
    currency: str
    unit: str
    bands: tuple[PriceBand, ...]
    source: str
    effective_start: str = ""
    effective_end: str = ""
    source_units: str = ""
    discount: float | None = None

    def __post_init__(self) -> None:
        if not self.bands or any(
            not finite_number(value) for band in self.bands for value in (band.minimum, band.rate)
        ):
            raise RecommendationError("InvalidPrice", "Price bands must be finite and nonnegative.", self.meter_id)
        minimums = tuple(band.minimum for band in self.bands)
        if minimums[0] != 0 or tuple(sorted(set(minimums))) != minimums:
            raise RecommendationError("UnsupportedSchedule", "Price bands must start at zero and increase.", self.meter_id)
        component = self.key[3]
        included = {"iops": 3000, "throughput": 125}.get(component)
        if included is not None:
            if (
                len(self.bands) != 2 or self.bands[0].rate != 0
                or not math.isclose(self.bands[1].minimum, included, rel_tol=0, abs_tol=1e-9)
            ):
                raise RecommendationError(
                    "UnsupportedSchedule", f"Cannot establish the included {included} {component} allowance.",
                    self.meter_id,
                )
        elif len(self.bands) != 1:
            raise RecommendationError("UnsupportedSchedule", "Unsupported capacity pricing bands.", self.meter_id)
        expected = "1/Month" if self.key[1] != "v2" else (
            "1 GiB/Hour" if component == "capacity" else "1/Hour"
        )
        if self.unit != expected:
            raise RecommendationError("InvalidPriceUnit", f"Expected normalized unit {expected}.", self.meter_id)

    @property
    def reference(self) -> str:
        return f"{self.source}:{self.meter_id}:{self.currency}:{':'.join(self.key)}"

    def cost(self, quantity: float, hours: int) -> float:
        if not finite_number(quantity) or not finite_number(hours, positive=True):
            raise ValueError("Cost requires nonnegative quantity and positive hours.")
        values = []
        for index, band in enumerate(self.bands):
            upper = self.bands[index + 1].minimum if index + 1 < len(self.bands) else quantity
            values.append(max(0, min(quantity, upper) - band.minimum) * band.rate)
        amount = math.fsum(values) * hours / (MONTHLY_HOURS if self.unit == "1/Month" else 1)
        if not math.isfinite(amount):
            raise RecommendationError("InvalidPrice", "Provisioned cost overflowed.", self.meter_id)
        return amount


@dataclass(frozen=True)
class PriceProblem:
    code: str
    reason: str
    meter_id: str = ""


@dataclass
class PriceBook:
    currency: str
    customer_only: bool = False
    prices: dict[PriceKey, DiskPrice] = field(default_factory=dict)
    problems: dict[PriceKey, PriceProblem] = field(default_factory=dict)

    def get(self, key: PriceKey) -> DiskPrice:
        problem = self.problems.get(key)
        if problem is not None:
            raise RecommendationError(problem.code, problem.reason, problem.meter_id)
        price = self.prices.get(key)
        if price is None:
            raise RecommendationError(
                "MissingCustomerRate" if self.customer_only else "MissingRetailRate",
                f"No {'customer' if self.customer_only else 'retail'} price for {key}.",
            )
        if price.currency != self.currency or (self.customer_only and price.source != "Customer"):
            raise RecommendationError("PricingSourceMismatch", f"Incompatible price source/currency for {key}.")
        return price


@dataclass(frozen=True)
class Configuration:
    family: Literal["v1", "v2"]
    sku: str
    region: str
    redundancy: str
    capacity_gib: int
    tier: str
    iops: float
    throughput: float
    performance_plus: bool = False
    caching: str = "None"
    caveats: str = "Manual deployment/migration validation required."


@dataclass(frozen=True)
class PricedComponent:
    price: DiskPrice
    quantity: float
    cost: float


@dataclass(frozen=True)
class Candidate:
    configuration: Configuration
    components: tuple[PricedComponent, ...]

    @property
    def cost(self) -> float:
        try:
            cost = math.fsum(component.cost for component in self.components)
        except OverflowError as exc:
            raise RecommendationError("InvalidPrice", "Total Premium component cost overflowed.") from exc
        if not math.isfinite(cost):
            raise RecommendationError("InvalidPrice", "Total Premium component cost is not finite.")
        return cost

    @property
    def reference(self) -> str:
        return "; ".join(component.price.reference for component in self.components)


@dataclass(frozen=True)
class DiskRecommendation:
    assessment: Assessment
    current: DiskSnapshot
    required_iops: float
    required_throughput: float
    standard_capacity: PricedComponent
    transaction_references: tuple[str, ...]
    v1: Candidate | None
    v2: Candidate | None
    warnings: str

    @property
    def standard_before(self) -> float:
        before = self.assessment.estimated_cost_before
        if before is None:
            raise ValueError("A recommendation requires a priced transaction estimate.")
        return self.standard_capacity.cost + before

    @property
    def standard_after(self) -> float:
        after = self.assessment.estimated_cost_after
        if after is None:
            raise ValueError("A recommendation requires a priced transaction estimate.")
        return self.standard_capacity.cost + after

    @property
    def best(self) -> Candidate:
        candidates = [candidate for candidate in (self.v1, self.v2) if candidate is not None]
        if not candidates:
            raise ValueError("A recommendation requires at least one saving family.")
        return min(candidates, key=lambda candidate: (candidate.cost, candidate.configuration.family))


@dataclass
class RecommendationReport:
    window: TimeWindow
    currency: str
    customer_only: bool = False
    rows: list[DiskRecommendation] = field(default_factory=list)
    diagnostics: list[Diagnostic] = field(default_factory=list)
    operational_failure: bool = False
    pricing_metadata: tuple[tuple[str, str], ...] = ()

    @property
    def monthly_v1_saving(self) -> float:
        return math.fsum(
            row.standard_after - row.v1.cost for row in self.rows if row.v1 is not None
        ) * MONTHLY_HOURS / self.window.expected_hours

    @property
    def monthly_best_saving(self) -> float:
        return math.fsum(
            row.standard_after - row.best.cost for row in self.rows
        ) * MONTHLY_HOURS / self.window.expected_hours

    @property
    def used_prices(self) -> tuple[DiskPrice, ...]:
        prices = {}
        for row in self.rows:
            for component in (
                row.standard_capacity,
                *(row.v1.components if row.v1 is not None else ()),
                *(row.v2.components if row.v2 is not None else ()),
            ):
                prices[component.price.reference] = component.price
        return tuple(prices[key] for key in sorted(prices))


def assessment_eligibility(result: Assessment, window: TimeWindow) -> None:
    if not finite_number(result.cost_difference, positive=True):
        raise RecommendationError("NotPositivelyImpacted", "No positive available transaction-cost impact.")
    if result.status != "Complete":
        raise RecommendationError("IncompleteAssessment", "Partial/failed assessments cannot be extrapolated.")
    if not all(finite_number(value) for value in (result.estimated_cost_before, result.estimated_cost_after)):
        raise RecommendationError("MissingTransactionCost", "Transaction costs are unavailable or invalid.")
    if result.expected_hours is not None and result.expected_hours != window.expected_hours:
        raise RecommendationError(
            "IncompletePeriod",
            f"The validated assessment scope is {result.expected_hours}/{window.expected_hours} requested hours. "
            "Complete within historical Standard SSD days does not establish full-period coverage.",
        )
    if result.observed_hours != window.expected_hours:
        raise RecommendationError(
            "IncompletePeriod",
            f"Only {result.observed_hours}/{window.expected_hours} paired observed hours are available; "
            "full-period coverage is required without extrapolation.",
        )
    if result.disk.history:
        expected = {
            (window.start + timedelta(hours=hour)).date() for hour in range(window.expected_hours)
        }
        history = result.disk.history
        if {day.day for day in history} != expected or any(
            day.tier is None or day.redundancy is None or day.warning for day in history
        ):
            raise RecommendationError("HistoricalCoverage", "Known Standard SSD configuration is required for every day.")
        if any(day.has_other_disk_type for day in history):
            raise RecommendationError("MixedDiskType", "Historical mixed disk-type days are excluded.")
        redundancies = {
            red for day in history for _, red in (
                day.capacity_configurations or ((day.tier.name, day.redundancy),)
                if day.tier is not None and day.redundancy is not None else ()
            )
        }
        if len(redundancies) != 1:
            raise RecommendationError("RedundancyChange", "Historical redundancy changes are excluded.")


def current_eligibility(result: Assessment, disk: DiskSnapshot, window: TimeWindow) -> None:
    if disk.resource_id.lower() != result.disk.resource_id.lower():
        raise RecommendationError("IdentityConflict", "Current disk identity does not match the assessment.")
    if disk.sku.lower() not in ("standardssd_lrs", "standardssd_zrs"):
        raise RecommendationError("AlreadyConverted", f"Current disk SKU is {disk.sku}, not Standard SSD.")
    if disk.region != result.disk.location.strip().lower():
        raise RecommendationError("RegionConflict", "Current and assessed regions differ.")
    if disk.observed_at.tzinfo is None or disk.observed_at.utcoffset() is None:
        raise RecommendationError("ExistenceUnavailable", "Current existence timestamp must include a UTC offset.")
    if disk.created_at is None or disk.created_at.tzinfo is None or disk.created_at.utcoffset() is None:
        raise RecommendationError("CreationUnknown", "Creation date is missing, malformed, or lacks a timezone.")
    if disk.created_at > window.start:
        raise RecommendationError("CreatedAfterStart", "Disk was created after the assessment began.")
    if disk.role not in ("OS", "Data"):
        raise RecommendationError("RoleUnknown", "Current attachment role is unknown or conflicting.")
    if disk.premium_io is False:
        raise RecommendationError("VmIncompatible", "The current VM SKU explicitly lacks PremiumIO support.")
    if disk.vm_zones and disk.zones and set(disk.vm_zones) != set(disk.zones):
        raise RecommendationError("ZoneIncompatible", "Known VM and disk zones differ.")
    if (
        disk.state.lower() not in ("attached", "reserved") or disk.provisioning_state.lower() != "succeeded"
        or len(disk.owners) != 1 or not OWNER.fullmatch(disk.owners[0])
        or disk.max_shares > 1
    ):
        raise RecommendationError("UnsupportedAttachment", "A succeeded, Attached/Reserved, single-owner VM disk is required.")
    if disk.state.lower() == "reserved":
        changed = disk.last_ownership_update
        if changed is None or changed.tzinfo is None or changed.utcoffset() is None:
            raise RecommendationError(
                "ReservedTimingUnknown", "Reserved disk requires a known, timezone-aware last ownership/state update.",
            )
        if changed <= window.start:
            raise RecommendationError(
                "ReservedThroughoutPeriod",
                "Current Reserved state and last ownership/state update at or before period start "
                "indicate inactivity throughout the assessment window.",
            )
    if not finite_number(disk.capacity_gib, positive=True):
        raise RecommendationError("CapacityUnknown", "Actual provisioned capacity is unavailable.")
    try:
        get_tier(disk.capacity_gib)
    except ValueError as exc:
        raise RecommendationError("CapacityUnknown", str(exc)) from exc
    if result.disk.history:
        reds = {day.redundancy for day in result.disk.history}
        if reds != {disk.redundancy}:
            raise RecommendationError("RedundancyChange", "Current redundancy differs from historical configuration.")


def performance_requirements(disk: DiskSnapshot, skus: tuple[DiskSku, ...]) -> tuple[float, float]:
    tier = get_tier(disk.capacity_gib).name
    source = [
        sku for sku in skus if sku.family == "Standard" and sku.tier == tier
        and sku.region == disk.region and sku.redundancy == disk.redundancy
    ]
    if len(source) != 1:
        raise RecommendationError("PerformanceUnknown", f"Expected one current SKU capability record for {tier}.")
    sku = source[0]
    if disk.performance_plus is None and (disk.capacity_gib or 0) >= 513:
        raise RecommendationError(
            "PerformanceUnknown",
            "Current disk evidence does not establish the performance-plus setting. "
            f"Reported IOPS={disk.configured_iops}, MB/s={disk.configured_throughput}; "
            "a missing flag is not treated as disabled.",
        )
    iops = sku.plus_iops if disk.performance_plus else sku.iops
    throughput = sku.plus_throughput if disk.performance_plus else sku.throughput
    if not finite_number(iops, positive=True) or not finite_number(throughput, positive=True):
        raise RecommendationError("PerformanceUnknown", "Current baseline IOPS/throughput capabilities are unavailable.")
    if iops is None or throughput is None:
        raise RecommendationError("PerformanceUnknown", "Current performance limits are missing.")
    for configured in (disk.configured_iops, disk.configured_throughput):
        if configured is not None and not finite_number(configured, positive=True):
            raise RecommendationError("PerformanceUnknown", "Configured performance is invalid.")
    return max(iops, disk.configured_iops or iops), max(throughput, disk.configured_throughput or throughput)


def v1_configurations(
    disk: DiskSnapshot, skus: tuple[DiskSku, ...], iops: float, throughput: float,
) -> tuple[Configuration, ...]:
    if disk.capacity_gib is None:
        raise RecommendationError("CapacityUnknown", "Current capacity is required.")
    configurations = []
    for sku in skus:
        if sku.family != "v1" or not sku.available(disk) or sku.tier not in PREMIUM_TIERS:
            continue
        index = PREMIUM_TIERS.index(sku.tier)
        if not finite_number(sku.min_gib, positive=True):
            continue
        capacity = math.ceil(max(disk.capacity_gib, sku.min_gib, 4097 if index >= 11 else 1))
        if not finite_number(sku.max_gib, positive=True) or sku.max_gib is None or capacity > sku.max_gib:
            continue
        baseline = PREMIUM_TIERS.index(get_tier(capacity).name.replace("E", "P"))
        if index < baseline or (capacity <= 4096 and index > 10):
            continue
        if disk.role == "OS" and capacity > 4095:
            continue
        if disk.caching not in ("None", "Unknown") and capacity > 4095:
            continue
        target_iops = sku.plus_iops if disk.performance_plus else sku.iops
        target_throughput = sku.plus_throughput if disk.performance_plus else sku.throughput
        if (
            not finite_number(target_iops, positive=True) or not finite_number(target_throughput, positive=True)
            or target_iops is None or target_throughput is None
            or target_iops < iops or target_throughput < throughput
        ):
            continue
        configurations.append(Configuration(
            "v1", sku.name, disk.region, disk.redundancy, capacity, sku.tier,
            target_iops, target_throughput, bool(disk.performance_plus), disk.caching,
        ))
    return tuple(configurations)


def v2_configuration(
    disk: DiskSnapshot, sku: DiskSku, iops: float, throughput: float,
) -> Configuration:
    if disk.role != "Data" or disk.redundancy != "LRS":
        raise RecommendationError("FamilyNotApplicable", "v2 requires a Data disk with LRS redundancy.")
    if not sku.available(disk):
        raise RecommendationError("SkuUnavailable", "v2 is unavailable or restricted for this region/zone/subscription.")
    if disk.caching not in ("None", "ReadOnly", "ReadWrite"):
        raise RecommendationError("CachingUnknown", "v2 requires known host-caching evidence.")
    if (
        disk.gallery_origin or disk.guest_encryption or disk.security_type
        or disk.encryption_type.lower() == "encryptionatrestwithplatformandcustomerkeys"
    ):
        raise RecommendationError("UnsupportedConfiguration", "Known encryption/Gallery/security configuration prevents this v2 proposal.")
    if disk.vm_zones and disk.zones and set(disk.vm_zones) != set(disk.zones):
        raise RecommendationError("ZoneIncompatible", "Known VM and disk zones differ.")
    limits = (sku.max_gib, sku.iops, sku.throughput, sku.iops_per_gib,
              sku.min_gib, sku.min_iops, sku.min_throughput, sku.throughput_per_iops)
    if any(not finite_number(value, positive=True) for value in limits):
        raise RecommendationError("PerformanceUnknown", "v2 capacity/performance constraints are incomplete.")
    if (
        sku.max_gib is None or sku.iops is None or sku.throughput is None or sku.iops_per_gib is None
        or sku.min_gib is None or sku.min_iops is None or sku.min_throughput is None
    ):
        raise RecommendationError("PerformanceUnknown", "v2 limits are missing.")
    target_throughput = math.ceil(max(throughput, sku.min_throughput))
    target_iops = math.ceil(max(iops, sku.min_iops, target_throughput / sku.throughput_per_iops))
    capacity_for_iops = 0 if target_iops <= 3000 else math.ceil(target_iops / sku.iops_per_gib)
    capacity = math.ceil(max(disk.capacity_gib or 0, sku.min_gib, capacity_for_iops))
    if capacity > sku.max_gib or target_iops > sku.iops or target_throughput > sku.throughput:
        raise RecommendationError("NoFeasibleConfiguration", "Required v2 capacity/performance exceeds product limits.")
    caveats = "Manual deployment/migration validation required; 512-sector direct-conversion target."
    if disk.caching != "None":
        caveats += " Conditional - disable host caching and validate workload."
    if disk.bursting_enabled:
        caveats += " Disable bursting before conversion."
    return Configuration(
        "v2", sku.name, disk.region, "LRS", capacity, "P", target_iops,
        target_throughput, caching="None", caveats=caveats,
    )


def price_candidate(configuration: Configuration, book: PriceBook, hours: int) -> Candidate:
    quantities = (
        ((configuration.tier, 1.0),) if configuration.family == "v1" else (
            ("capacity", configuration.capacity_gib),
            ("iops", configuration.iops), ("throughput", configuration.throughput),
        )
    )
    components = []
    for component, quantity in quantities:
        key: PriceKey = (configuration.region, configuration.family, configuration.redundancy, component)
        price = book.get(key)
        components.append(PricedComponent(price, quantity, price.cost(quantity, hours)))
    candidate = Candidate(configuration, tuple(components))
    _ = candidate.cost
    return candidate


def recommend_disk(
    result: Assessment, disk: DiskSnapshot, skus: tuple[DiskSku, ...],
    book: PriceBook, window: TimeWindow, *,
    transaction_references: tuple[str, ...] = (), transaction_customer_complete: bool = True,
) -> tuple[DiskRecommendation | None, list[Diagnostic]]:
    diagnostics: list[Diagnostic] = []

    def diagnostic(family: str, exc: RecommendationError) -> None:
        diagnostics.append(Diagnostic(
            result.disk.resource_id, family, exc.code, str(exc),
            evidence_source="Current inventory / Resource SKUs / selected price snapshot",
            observed_at=disk.observed_at.isoformat(), meter_ids=exc.meter_id,
        ))

    try:
        assessment_eligibility(result, window)
        current_eligibility(result, disk, window)
        if book.customer_only and not transaction_customer_complete:
            raise RecommendationError("CustomerTransactionFallback", "Reused transaction costs contain public fallback; no mixed comparison.")
        required_iops, required_throughput = performance_requirements(disk, skus)
        standard = book.get((disk.region, "Standard", disk.redundancy, get_tier(disk.capacity_gib).name))
        standard_component = PricedComponent(standard, 1, standard.cost(1, window.expected_hours))
        if any(
            not math.isfinite(standard_component.cost + amount)
            for amount in (result.estimated_cost_before, result.estimated_cost_after) if amount is not None
        ):
            raise RecommendationError("InvalidPrice", "Standard total cost overflowed.", standard.meter_id)
    except RecommendationError as exc:
        diagnostic("All", exc)
        return None, diagnostics
    after = result.estimated_cost_after
    if after is None:
        raise ValueError("Eligibility must establish transaction pricing.")
    total_after = standard_component.cost + after
    selected: dict[str, Candidate] = {}
    for family in ("v1", "v2"):
        try:
            if family == "v1":
                configs = v1_configurations(disk, skus, required_iops, required_throughput)
            else:
                v2_skus = [sku for sku in skus if sku.family == "v2" and sku.redundancy == "LRS"]
                if len(v2_skus) != 1:
                    raise RecommendationError("SkuUnavailable", "Expected one regional v2 SKU capability record.")
                configs = (v2_configuration(disk, v2_skus[0], required_iops, required_throughput),)
            if not configs:
                raise RecommendationError("NoFeasibleConfiguration", "No available capacity/performance configuration meets the baseline.")
            priced = []
            seen_errors = set()
            for config in configs:
                try:
                    priced.append(price_candidate(config, book, window.expected_hours))
                except RecommendationError as exc:
                    if (exc.code, str(exc)) not in seen_errors:
                        diagnostic(family, exc)
                        seen_errors.add((exc.code, str(exc)))
            saving = [candidate for candidate in priced if candidate.cost < total_after]
            if saving:
                selected[family] = min(saving, key=lambda candidate: (
                    candidate.cost, candidate.configuration.capacity_gib != disk.capacity_gib,
                    candidate.configuration.capacity_gib, candidate.configuration.iops,
                    candidate.configuration.throughput, candidate.configuration.tier,
                ))
            elif priced:
                raise RecommendationError("NotCheaperAfter", "No feasible priced candidate is strictly cheaper after the cap change.")
        except RecommendationError as exc:
            diagnostic(family, exc)
    if not selected:
        return None, diagnostics
    warnings = ["Baseline performance preserved; burst equivalence and migration prerequisites remain unverified."]
    if result.disk.history:
        configs = {
            config for day in result.disk.history
            for config in (day.capacity_configurations or ((day.tier.name, day.redundancy),)
                           if day.tier is not None else ())
        }
        if len(configs) > 1 or any(config[0] != get_tier(disk.capacity_gib).name for config in configs):
            warnings.append("Historical size/tier changes: today's capacity cost held constant; historical transaction costs retained.")
        else:
            warnings.append("Historical billing tiers do not prove exact historical provisioned capacity.")
    else:
        warnings.append("No historical configuration proof; current size/configuration assumption.")
    if disk.state.lower() == "reserved":
        warnings.append(
            "Currently Reserved; latest ownership/state update is after period start. "
            "Comparison replays the assessed workload; realizing these savings assumes the workload will resume."
        )
    elif disk.last_ownership_update is not None and disk.last_ownership_update > window.start:
        warnings.append("Ownership changed after assessment start; no fixed ownership-age gate applied.")
    if disk.warning:
        warnings.append(disk.warning)
    return DiskRecommendation(
        result, disk, required_iops, required_throughput, standard_component,
        transaction_references, selected.get("v1"), selected.get("v2"), " ".join(warnings),
    ), diagnostics
