"""Colorway completion report and pickup-slot planning.

The workshop reports one completion receipt per finished jacket.  Versions run
different opening-direction mixes (old: mostly left, new: mostly right), so a
pooled completion rate moves with the mix even when every opening direction is
finished at exactly the same rate.  That is Simpson's paradox: the pooled change
can point one way while each stratum is unchanged.

The colorway effect is therefore computed by direct standardization over the two
opening directions, using the combined order volume of both versions as the
standard population.  Identical per-hand rates always standardize to a zero
change, regardless of how the two versions split their volume between hands.
"""
from fractions import Fraction

HANDS = ("left", "right")
COLORWAYS = ("old", "new")


def number(value):
    """Render a Fraction (or None) as a finite JSON number."""
    if value is None:
        return None
    return round(float(value), 6)


def rate(completed, quantity):
    return None if not quantity else Fraction(completed, quantity)


def empty_cell():
    return {"orders": 0, "quantity": 0, "completed": 0}


def build_report(cells):
    """Build the standardized colorway report from per-(version, hand) cells.

    ``cells`` maps ``(colorway, hand)`` to ``{"orders", "quantity",
    "completed"}``.  Only receipts that have actually been registered are
    included, so the reported piece counts always agree with the workshop
    receipts.
    """
    versions = {}
    for colorway in COLORWAYS:
        hands = {}
        total = empty_cell()
        for hand in HANDS:
            cell = {**empty_cell(), **cells.get((colorway, hand), {})}
            hands[hand] = {
                "orders": cell["orders"],
                "quantity": cell["quantity"],
                "completed": cell["completed"],
                "completion_rate": number(rate(cell["completed"], cell["quantity"])),
            }
            for key in total:
                total[key] += cell[key]
        versions[colorway] = {
            "orders": total["orders"],
            "quantity": total["quantity"],
            "completed": total["completed"],
            # Pooled rate is factual but confounded by the hand mix; never use
            # it to compare versions.
            "pooled_completion_rate": number(rate(total["completed"], total["quantity"])),
            "hands": hands,
        }

    weights = {hand: (cells.get(("old", hand), {}).get("quantity", 0)
                      + cells.get(("new", hand), {}).get("quantity", 0))
               for hand in HANDS}
    standard_total = sum(weights.values())
    per_hand_change, standardized = {}, Fraction(0)
    for hand in HANDS:
        old = rate(cells.get(("old", hand), {}).get("completed", 0),
                   cells.get(("old", hand), {}).get("quantity", 0))
        new = rate(cells.get(("new", hand), {}).get("completed", 0),
                   cells.get(("new", hand), {}).get("quantity", 0))
        if old is None or new is None or weights[hand] == 0 or standard_total == 0:
            per_hand_change[hand] = None
            continue
        change = new - old
        per_hand_change[hand] = number(change)
        standardized += Fraction(weights[hand], standard_total) * change

    return {
        "versions": versions,
        "colorway_effect": {
            "method": "direct_standardization",
            "change": number(standardized),
            "change_pp": number(standardized * 100),
            "standard_weights": {hand: number(Fraction(weights[hand], standard_total))
                                 if standard_total else 0.0 for hand in HANDS},
            "per_hand_change": per_hand_change,
        },
    }


def expected_completion(batch, rates):
    """Expected finished pieces for a batch under one version's hand rates."""
    total = Fraction(0)
    for hand in HANDS:
        hand_rate = rates.get(hand)
        if hand_rate is None:
            continue
        total += Fraction(int(batch.get(hand, 0))) * hand_rate
    return total


def plan_pickup(stores, version_rates):
    """Recommend one colorway version and the store that keeps the express slot.

    Only one express slot exists, so exactly one store is served on the spot and
    the other is rescheduled.  The workshop can run just one colorway version
    tomorrow, and the supervisor may prioritize either confirmed order, so both
    priority policies are evaluated and reported:

    * ``honor_reservation`` -- keep store A's standing slot.  A version qualifies
      when store A can expect to finish at least A's pickup line.  The best such
      version is the one leaving rescheduled store B closest to B's own line.
    * ``dispatch_truck`` -- make store B's dedicated same-day round trip.  A
      version qualifies when store B clears B's line; the best such version
      leaves rescheduled store A closest to A's line.

    The recommendation follows the reservation first, and falls back to the truck
    only when no version lets A clear its line.  Ties prefer the incumbent
    ``old`` version.  ``stores`` is an ordered list of ``{"id", "batch":
    {"left", "right"}, "line"}`` with A at index 0 and B at index 1.
    """
    if len(stores) != 2:
        raise ValueError("pickup planning expects exactly two stores")
    primary, secondary = stores

    def expected(store, colorway):
        rates = version_rates.get(colorway)
        return None if rates is None else expected_completion(store["batch"], rates)

    def evaluated(store):
        report = {}
        for colorway in COLORWAYS:
            value = expected(store, colorway)
            if value is None:
                continue
            report[colorway] = {
                "expected": number(value),
                "line": store["line"],
                "meets_line": value >= store["line"],
                "shortfall": number(max(Fraction(0), store["line"] - value)),
            }
        return report

    def best_version(served, other):
        choice = None
        for colorway in COLORWAYS:
            served_value, other_value = expected(served, colorway), expected(other, colorway)
            if served_value is None or other_value is None or served_value < served["line"]:
                continue
            # Least harm to the rescheduled store, then largest surplus, then old.
            rank = (max(Fraction(0), other["line"] - other_value),
                    -(served_value - served["line"]),
                    0 if colorway == "old" else 1)
            if choice is None or rank < choice[0]:
                choice = (rank, colorway)
        if choice is None:
            return None
        colorway = choice[1]
        return {"version": colorway, "slot_store": served["id"], "other_store": other["id"],
                "other_shortfall": number(max(Fraction(0),
                                              other["line"] - expected(other, colorway)))}

    honor = best_version(primary, secondary)
    dispatch = best_version(secondary, primary)
    recommended = honor or dispatch

    return {
        "recommended_version": recommended["version"] if recommended else None,
        "slot_store": recommended["slot_store"] if recommended else None,
        "other_store": recommended["other_store"] if recommended else None,
        "other_shortfall": recommended["other_shortfall"] if recommended else None,
        "recommended_priority": ("honor_reservation" if honor else
                                 "dispatch_truck" if dispatch else None),
        "options": {"honor_reservation": honor, "dispatch_truck": dispatch},
        "stores": {store["id"]: evaluated(store) for store in stores},
    }
