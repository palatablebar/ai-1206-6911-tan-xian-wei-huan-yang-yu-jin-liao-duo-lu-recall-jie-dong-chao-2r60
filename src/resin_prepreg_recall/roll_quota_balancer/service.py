"""Decimal largest-remainder prepreg roll allocation guaranteeing strict conservation."""

from __future__ import annotations

from decimal import Decimal, ROUND_FLOOR, localcontext

from .contracts import (
    QuotaBalanceSummary,
    QuotaConservationError,
    RollAllocationLine,
    StationLotDemand,
)


class RollQuotaBalancerService:
    """Allocates integer prepreg rolls across layup stations using exact Decimal arithmetic."""

    def __init__(self, precision: int = 28) -> None:
        self.precision = precision

    def allocate(
        self, total_requested_rolls: int, demands: list[StationLotDemand]
    ) -> QuotaBalanceSummary:
        if total_requested_rolls < 0:
            raise ValueError("total_requested_rolls must be non-negative")
        if not demands or total_requested_rolls == 0:
            return QuotaBalanceSummary(
                total_requested_rolls=total_requested_rolls,
                effective_target_rolls=0,
                total_allocated_rolls=0,
                conservation_verified=True,
                allocations=(),
                status_code="EMPTY_QUOTA_REQUEST",
            )

        with localcontext() as ctx:
            ctx.prec = self.precision

            lot_stock: dict[str, int] = {}
            for d in demands:
                stock = max(0, int(d.available_lot_rolls))
                if d.lot_code not in lot_stock:
                    lot_stock[d.lot_code] = stock
                else:
                    lot_stock[d.lot_code] = min(lot_stock[d.lot_code], stock)

            # Determine per-demand upper caps and initial min floors.
            n = len(demands)
            caps: list[int] = [max(0, min(int(d.max_rolls), lot_stock[d.lot_code])) for d in demands]
            mins: list[int] = [max(0, min(int(d.min_rolls), caps[i])) for i, d in enumerate(demands)]

            # If sum of mins exceeds total_requested_rolls or lot stocks, scale mins down deterministically.
            allocs = [0] * n
            lot_used: dict[str, int] = {code: 0 for code in lot_stock}
            remaining_target = total_requested_rolls

            # Phase 1: allocate floor guarantees respecting total_requested_rolls and lot stock.
            for idx in sorted(
                range(n),
                key=lambda i: (-Decimal(demands[i].priority_weight), demands[i].station_code, demands[i].lot_code),
            ):
                if remaining_target <= 0:
                    break
                lot_rem = lot_stock[demands[idx].lot_code] - lot_used[demands[idx].lot_code]
                grant = min(mins[idx], caps[idx], lot_rem, remaining_target)
                allocs[idx] = grant
                lot_used[demands[idx].lot_code] += grant
                remaining_target -= grant

            # Phase 2: iterative water-filling with Decimal largest remainder over residual quota.
            exact_shares: list[Decimal] = [Decimal(allocs[i]) for i in range(n)]
            remainders: list[Decimal] = [Decimal("0") for _ in range(n)]

            weights = [
                max(Decimal("0"), Decimal(str(d.priority_weight)))
                * max(Decimal("0.000001"), Decimal(str(d.calibrated_score)))
                for d in demands
            ]

            while remaining_target > 0:
                eligible = [
                    i
                    for i in range(n)
                    if allocs[i] < caps[i] and lot_used[demands[i].lot_code] < lot_stock[demands[i].lot_code]
                ]
                if not eligible:
                    break

                total_w = sum(weights[i] for i in eligible)
                if total_w <= Decimal("0"):
                    # Equal positive fallback weights when all eligible weights are zero.
                    eff_weights = {i: Decimal("1") for i in eligible}
                    total_w = Decimal(len(eligible))
                else:
                    eff_weights = {i: weights[i] for i in eligible}

                target_dec = Decimal(remaining_target)
                floor_grants: dict[int, int] = {}
                frac_parts: dict[int, Decimal] = {}
                for i in eligible:
                    raw_share = (target_dec * eff_weights[i]) / total_w
                    lot_rem = lot_stock[demands[i].lot_code] - lot_used[demands[i].lot_code]
                    headroom = min(caps[i] - allocs[i], lot_rem)
                    capped_share = min(raw_share, Decimal(headroom))
                    exact_shares[i] = Decimal(allocs[i]) + capped_share
                    floored = int(capped_share.to_integral_value(rounding=ROUND_FLOOR))
                    floor_grants[i] = floored
                    frac_parts[i] = capped_share - Decimal(floored)
                    remainders[i] = frac_parts[i]

                applied_in_round = 0
                for i in eligible:
                    if remaining_target <= 0:
                        break
                    lot_rem = lot_stock[demands[i].lot_code] - lot_used[demands[i].lot_code]
                    add = min(floor_grants[i], caps[i] - allocs[i], lot_rem, remaining_target)
                    if add > 0:
                        allocs[i] += add
                        lot_used[demands[i].lot_code] += add
                        remaining_target -= add
                        applied_in_round += add

                if remaining_target > 0:
                    # Distribute integer remainders by largest Decimal remainder, then priority, then deterministic code.
                    rem_order = sorted(
                        eligible,
                        key=lambda i: (
                            -frac_parts[i],
                            -Decimal(str(demands[i].priority_weight)),
                            -Decimal(str(demands[i].calibrated_score)),
                            demands[i].station_code,
                            demands[i].lot_code,
                        ),
                    )
                    for i in rem_order:
                        if remaining_target <= 0:
                            break
                        lot_rem = lot_stock[demands[i].lot_code] - lot_used[demands[i].lot_code]
                        if allocs[i] < caps[i] and lot_rem > 0:
                            allocs[i] += 1
                            lot_used[demands[i].lot_code] += 1
                            remaining_target -= 1
                            applied_in_round += 1

                if applied_in_round == 0:
                    break

            total_allocated = sum(allocs)
            # Compute theoretical maximum absorbable quota under station caps and per-lot stock.
            max_absorbable_by_lot = 0
            for lot_code, stock in lot_stock.items():
                station_cap_sum = sum(
                    caps[i] for i, d in enumerate(demands) if d.lot_code == lot_code
                )
                max_absorbable_by_lot += min(stock, station_cap_sum)
            expected_target = min(total_requested_rolls, max_absorbable_by_lot)

            if total_allocated != expected_target:
                raise QuotaConservationError(
                    f"Quota conservation violated: allocated={total_allocated}, expected={expected_target}"
                )
            for lot_code, used in lot_used.items():
                if used > lot_stock[lot_code]:
                    raise QuotaConservationError(
                        f"Lot {lot_code} oversubscribed: used={used}, stock={lot_stock[lot_code]}"
                    )

            lines = tuple(
                RollAllocationLine(
                    station_code=demands[i].station_code,
                    lot_code=demands[i].lot_code,
                    exact_share=str(exact_shares[i].quantize(Decimal("0.0001"))),
                    allocated_rolls=allocs[i],
                    remainder_fraction=str(remainders[i].quantize(Decimal("0.0001"))),
                    effective_cap=caps[i],
                    min_applied=min(mins[i], allocs[i]),
                )
                for i in range(n)
            )

            status = "QUOTA_CONSERVED" if total_allocated == total_requested_rolls else "CONSERVED_AT_SUPPLY_CAP"
            return QuotaBalanceSummary(
                total_requested_rolls=total_requested_rolls,
                effective_target_rolls=expected_target,
                total_allocated_rolls=total_allocated,
                conservation_verified=True,
                allocations=lines,
                status_code=status,
            )
