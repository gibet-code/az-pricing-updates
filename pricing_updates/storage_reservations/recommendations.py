"""Exact integer-block search with equal-horizon, no-renewal comparisons."""

from __future__ import annotations

import calendar
import itertools
import math
from dataclasses import dataclass
from datetime import date, timedelta

from pricing_updates.storage_reservations.catalog import Offer
from pricing_updates.storage_reservations.data import Pool, Prepared
from pricing_updates.storage_reservations.pricing import Replay


MONEY_TOLERANCE = 0.005
VIEW_NAMES = ("Before12", "Before36", "After12", "After36")


@dataclass(frozen=True)
class Strategy:
    blocks: tuple[tuple[Offer, int], ...]

    @property
    def months(self) -> int:
        return self.blocks[0][0].months

    @property
    def capacity(self) -> float:
        return math.fsum(offer.capacity * count for offer, count in self.blocks)

    @property
    def commitment(self) -> float:
        return math.fsum(offer.total_price * count for offer, count in self.blocks)

    @property
    def label(self) -> str:
        return " + ".join(f"{count} x {offer.label}" for offer, count in self.blocks)


@dataclass(frozen=True)
class HorizonCost:
    horizon: int
    baseline_before: float
    baseline_after: float
    target_before: float
    target_after: float
    savings_before: float
    savings_after: float
    increase_avoided: float


def horizon_cost(strategy: Strategy, replay: Replay, horizon: int) -> HorizonCost:
    if strategy.months > horizon:
        raise ValueError("Reservation term exceeds the requested horizon.")
    term = strategy.months
    before = horizon * replay.baseline_before
    after = horizon * replay.baseline_after
    target_before = strategy.commitment + term * replay.spill_before + (horizon - term) * replay.baseline_before
    target_after = strategy.commitment + term * replay.spill_after + (horizon - term) * replay.baseline_after
    return HorizonCost(
        horizon, before, after, target_before, target_after,
        before - target_before, after - target_after,
        (after - before) - (target_after - target_before),
    )


def protection_end(purchase: date, months: int) -> date:
    year = purchase.year + months // 12
    end = purchase.replace(year=year, day=min(purchase.day, calendar.monthrange(year, purchase.month)[1]))
    return end - timedelta(days=1)


def strategies(offers: list[Offer], peak: float, budget: float) -> list[Strategy]:
    result = []
    for _, term_offers_iterator in itertools.groupby(sorted(offers, key=lambda offer: (offer.months, -offer.capacity)), key=lambda offer: offer.months):
        term_offers = list(term_offers_iterator)
        if len(term_offers) > 2:
            raise ValueError("Supported families must have at most two validated block sizes per term.")

        def search(index: int, remaining: float, spent: float, blocks: tuple[tuple[Offer, int], ...]) -> None:
            if index == len(term_offers):
                if blocks:
                    result.append(Strategy(blocks))
                return
            offer = term_offers[index]
            maximum = math.ceil(max(0.0, remaining) / offer.capacity)
            if offer.total_price > 0:
                # Keep a single otherwise-unprofitable block for explanatory Details.
                affordable = math.floor(max(0.0, budget - spent) / offer.total_price)
                maximum = min(maximum, max(1 if not blocks else 0, affordable))
            for count in range(maximum + 1):
                search(
                    index + 1, remaining - count * offer.capacity,
                    spent + count * offer.total_price,
                    blocks + ((offer, count),) if count else blocks,
                )

        search(0, peak, 0.0, ())
    return result


@dataclass
class Evaluated:
    strategy: Strategy
    replay: Replay
    costs: dict[int, HorizonCost]
    row: dict[str, object]


@dataclass
class Results:
    details: list[dict[str, object]]
    views: dict[str, list[dict[str, object]]]
    pool_baselines: list[dict[str, object]]
    pool_ids: dict[str, str]


def _base_row(pool: Pool, number: int) -> dict[str, object]:
    key = pool.key
    return {
        "Pool": f"P{number:04d}", "Product": key.eligibility.family,
        "Scope": key.scope, "Billing account": key.account,
        "Billing profile": key.profile, "Pricing context": key.pricing_context,
        "Currency": key.currency, "Region": key.eligibility.region,
        "Tier / disk": key.eligibility.tier, "Redundancy": key.eligibility.redundancy,
        "Capacity unit": "disks" if key.eligibility.family == "Premium SSD" else "GiB",
    }


def _status(pool: Pool, candidate: Evaluated, horizon: int, after: bool, selected: Evaluated | None) -> str:
    if candidate.strategy.months > horizon:
        return "Term exceeds horizon"
    if pool.issues or any(term <= horizon for term in pool.incomplete_terms):
        return "Incomplete price / eligibility comparison"
    cost = candidate.costs[horizon]
    saving = cost.savings_after if after else cost.savings_before
    if saving <= MONEY_TOLERANCE:
        return "No savings"
    return "Recommended" if candidate is selected else "Profitable alternative"


def _select(candidates: list[Evaluated], pool: Pool, horizon: int, after: bool) -> Evaluated | None:
    if pool.issues or any(term <= horizon for term in pool.incomplete_terms):
        return None
    best: Evaluated | None = None
    for candidate in candidates:
        if horizon not in candidate.costs:
            continue
        cost = candidate.costs[horizon]
        saving = cost.savings_after if after else cost.savings_before
        if saving <= MONEY_TOLERANCE:
            continue
        total = cost.target_after if after else cost.target_before
        if best is None:
            best = candidate
            continue
        best_cost = best.costs[horizon]
        previous = best_cost.target_after if after else best_cost.target_before
        if total < previous - MONEY_TOLERANCE:
            best = candidate
        elif abs(total - previous) <= MONEY_TOLERANCE:
            preference = lambda value: (-value.strategy.months, value.strategy.commitment, value.strategy.capacity, value.strategy.label)
            if preference(candidate) < preference(best):
                best = candidate
    return best


def evaluate(prepared: Prepared, purchase_date: date) -> Results:
    details: list[dict[str, object]] = []
    views: dict[str, list[dict[str, object]]] = {name: [] for name in VIEW_NAMES}
    baselines = []
    pool_ids: dict[str, str] = {}
    for number, pool in enumerate(sorted(prepared.pools, key=lambda pool: pool.key), start=1):
        base = _base_row(pool, number)
        pool_ids[str(pool.key)] = str(base["Pool"])
        if pool.issues or not pool.streams or not pool.offers:
            status = "Pool excluded" if pool.issues else "No demand" if not pool.streams else "No reservation prices"
            row = {
                **base, "Strategy": "", "Actual term (months)": None,
                "Reason": (
                    "; ".join(sorted(set(pool.issues))[:3])
                    + f" See Diagnostics for all {len(pool.issues)} issue(s)."
                ) if pool.issues else status,
                **{f"{name} status": status for name in VIEW_NAMES},
            }
            details.append(row)
            baselines.append({**base, "Evaluated12": False, "Evaluated36": False, "Before monthly PAYG": None, "After monthly PAYG": None})
            continue
        replay_engine = pool.replay()
        peak = float(max(replay_engine.demand))
        zero = replay_engine.evaluate(0)
        baselines.append({
            **base, "Evaluated12": not any(term <= 12 for term in pool.incomplete_terms),
            "Evaluated36": not pool.incomplete_terms,
            "Before monthly PAYG": zero.baseline_before,
            "After monthly PAYG": zero.baseline_after,
        })
        budget = 36 * max(zero.baseline_before, zero.baseline_after)
        candidates = []
        replay_cache: dict[float, Replay] = {}
        for strategy in strategies(pool.offers, peak, budget):
            capacity = strategy.capacity
            if capacity not in replay_cache:
                replay_cache[capacity] = replay_engine.evaluate(capacity)
            replay = replay_cache[capacity]
            costs = {horizon: horizon_cost(strategy, replay, horizon) for horizon in (12, 36) if strategy.months <= horizon}
            monthly_commitment = strategy.commitment / strategy.months
            row: dict[str, object] = {
                **base, "Strategy": strategy.label, "Actual term (months)": strategy.months,
                "Reserved capacity": capacity, "Average demand": replay.average_demand,
                "Peak demand": peak, "Average covered": replay.average_covered,
                "Average unused": replay.average_unused,
                "Utilization": replay.average_covered / capacity,
                "Monthly RI commitment": monthly_commitment,
                "Full contractual commitment": strategy.commitment,
                "Active monthly PAYG Before": replay.spill_before,
                "Active monthly PAYG After": replay.spill_after,
                "Active monthly total Before": monthly_commitment + replay.spill_before,
                "Active monthly total After": monthly_commitment + replay.spill_after,
                "Full PAYG monthly Before": replay.baseline_before,
                "Full PAYG monthly After": replay.baseline_after,
                "Active monthly savings Before": replay.baseline_before - monthly_commitment - replay.spill_before,
                "Active monthly savings After": replay.baseline_after - monthly_commitment - replay.spill_after,
                "Active monthly increase avoided": (replay.baseline_after - replay.baseline_before) - (replay.spill_after - replay.spill_before),
                "Protection through": protection_end(purchase_date, strategy.months).isoformat(),
                "Meter IDs": "; ".join(sorted({stream.meter_id for stream in pool.streams})),
                "RI catalog references": "; ".join(sorted({ref for offer, _ in strategy.blocks for ref in offer.references})),
                "Reason": "Fixed observed cost/quantity rates; no loss of PAYG volume discounts modeled. Residual allocation is conservative within this assumption; full RI cost includes unused capacity.",
            }
            for horizon, cost in costs.items():
                for label, value in (
                    ("Baseline Before", cost.baseline_before), ("Baseline After", cost.baseline_after),
                    ("Target Before", cost.target_before), ("Target After", cost.target_after),
                    ("Savings Before", cost.savings_before), ("Savings After", cost.savings_after),
                    ("Increase avoided", cost.increase_avoided),
                    ("Horizon-average monthly cost Before", cost.target_before / horizon),
                    ("Horizon-average monthly cost After", cost.target_after / horizon),
                ):
                    row[f"{horizon}M {label}"] = value
            candidates.append(Evaluated(strategy, replay, costs, row))
        for horizon, after in itertools.product((12, 36), (False, True)):
            scenario = "After" if after else "Before"
            name = f"{scenario}{horizon}"
            selected = _select(candidates, pool, horizon, after)
            for candidate in candidates:
                candidate.row[f"{name} status"] = _status(pool, candidate, horizon, after, selected)
            if selected:
                cost = selected.costs[horizon]
                target = cost.target_after if after else cost.target_before
                baseline = cost.baseline_after if after else cost.baseline_before
                views[name].append({
                    **{key: selected.row[key] for key in base},
                    "Strategy": selected.strategy.label, "Horizon (months)": horizon,
                    "Actual term (months)": selected.strategy.months,
                    "Horizon baseline PAYG": baseline, "Horizon target cost": target,
                    "Horizon savings": cost.savings_after if after else cost.savings_before,
                    "Savings Before (same plan)": cost.savings_before,
                    "Increase avoided (same plan)": cost.increase_avoided,
                    "Savings After (same plan)": cost.savings_after,
                    "Horizon-average monthly cost": target / horizon,
                    "Monthly baseline PAYG": selected.row[f"Full PAYG monthly {scenario}"],
                    "Active monthly savings": selected.row[f"Active monthly savings {scenario}"],
                    "Monthly savings Before (same plan)": selected.row["Active monthly savings Before"],
                    "Monthly increase avoided (same plan)": selected.row["Active monthly increase avoided"],
                    "Monthly savings After (same plan)": selected.row["Active monthly savings After"],
                    "Active monthly total": selected.row[f"Active monthly total {scenario}"],
                    "Monthly RI commitment": selected.row["Monthly RI commitment"],
                    "Active monthly overflow PAYG": selected.row[f"Active monthly PAYG {scenario}"],
                    "Post-expiry full PAYG monthly": selected.row[f"Full PAYG monthly {scenario}"],
                    "Post-expiry months": horizon - selected.strategy.months,
                    "Full contractual commitment": selected.row["Full contractual commitment"],
                    "Reserved capacity": selected.row["Reserved capacity"],
                    "Average demand": selected.replay.average_demand,
                    "Average unused": selected.replay.average_unused,
                    "Utilization": selected.row["Utilization"],
                    "Protection through": selected.row["Protection through"],
                    "Meter IDs": selected.row["Meter IDs"],
                })
        if candidates:
            details.extend(candidate.row for candidate in candidates)
        else:
            details.append({
                **base, "Strategy": "", "Reason": "No positive demand or supported purchasable block.",
                **{f"{name} status": "No demand" for name in VIEW_NAMES},
            })
    for name in views:
        views[name].sort(key=lambda row: (-float(row["Active monthly savings"]), str(row["Pool"])))
    return Results(details, views, baselines, pool_ids)
