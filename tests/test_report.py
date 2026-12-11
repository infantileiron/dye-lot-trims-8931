from concurrent.futures import ThreadPoolExecutor
from statistics import quantiles
from threading import Barrier
from time import perf_counter
from fractions import Fraction

from app.errors import BusinessError, Conflict, Missing
from tests.support import CatalogCase, EDITOR, VIEWER

TRIAL = {"old": {"left": 0.8, "right": 0.2}, "new": {"left": 0.9, "right": 0.1}}
STORES = [{"id": "A", "batch": {"left": 80, "right": 20}, "line": 70},
          {"id": "B", "batch": {"left": 20, "right": 80}, "line": 30}]


def day_one_orders():
    orders = []
    for colorway, left, right in (("old", 80, 20), ("new", 20, 80)):
        orders += [{"id": f"{colorway}-L{index}", "colorway": colorway, "hand": "left", "quantity": 1}
                   for index in range(left)]
        orders += [{"id": f"{colorway}-R{index}", "colorway": colorway, "hand": "right", "quantity": 1}
                   for index in range(right)]
    return orders


def recomputed_effect(report):
    """Direct standardization recomputed straight from one report snapshot."""
    weights = {hand: (report["versions"]["old"]["hands"][hand]["quantity"]
                      + report["versions"]["new"]["hands"][hand]["quantity"])
               for hand in ("left", "right")}
    total = Fraction(sum(weights.values()))
    change = Fraction(0)
    for hand, weight in weights.items():
        old = report["versions"]["old"]["hands"][hand]["completion_rate"]
        new = report["versions"]["new"]["hands"][hand]["completion_rate"]
        if old is None or new is None:
            continue
        change += Fraction(weight, total) * (Fraction(str(new)) - Fraction(str(old)))
    return round(float(change), 6)


class ColorwayReportTests(CatalogCase):
    def setUp(self):
        super().setUp()
        self.seed()
        self.catalog.seed_orders(EDITOR, {"orders": day_one_orders()})

    def complete(self, order, quantity=1):
        return self.catalog.register_receipt(VIEWER, {"order_id": order, "completed": quantity})

    def fill_day_one(self, skip=()):
        # Every opening direction finishes at the described share inside each version.
        for index in range(64):
            if f"old-L{index}" not in skip:
                self.complete(f"old-L{index}")
        for index in range(4):
            self.complete(f"old-R{index}")
        for index in range(16):
            self.complete(f"new-L{index}")
        for index in range(16):
            self.complete(f"new-R{index}")

    def test_identical_hand_rates_standardize_to_zero_not_pooled_drop(self):
        self.fill_day_one()
        report = self.catalog.colorway_report(VIEWER)
        old, new = report["versions"]["old"], report["versions"]["new"]
        # Reported piece counts agree with the workshop receipts.
        self.assertEqual((old["completed"], new["completed"]), (68, 32))
        # The pooled rates are what produced the bogus "-36 points" reading.
        self.assertEqual(old["pooled_completion_rate"], 0.68)
        self.assertEqual(new["pooled_completion_rate"], 0.32)
        # Per-hand rates are untouched, so the standardized change is exactly zero.
        self.assertEqual(old["hands"]["left"]["completion_rate"], 0.8)
        self.assertEqual(old["hands"]["right"]["completion_rate"], 0.2)
        self.assertEqual(new["hands"]["left"]["completion_rate"], 0.8)
        self.assertEqual(new["hands"]["right"]["completion_rate"], 0.2)
        self.assertEqual(report["colorway_effect"]["change"], 0.0)
        self.assertEqual(report["colorway_effect"]["change_pp"], 0.0)
        self.assertEqual(report["colorway_effect"]["per_hand_change"], {"left": 0.0, "right": 0.0})

    def test_effect_tracks_a_real_per_hand_change(self):
        self.fill_day_one()
        # Finish two more new-left orders so the new version runs at 90% left / 20% right.
        for index in range(16, 18):
            self.complete(f"new-L{index}")
        report = self.catalog.colorway_report(VIEWER)
        self.assertEqual(report["versions"]["new"]["hands"]["left"]["completion_rate"], 0.9)
        change = report["colorway_effect"]["change"]
        self.assertGreater(change, 0.0)
        self.assertEqual(change, recomputed_effect(report))

    def test_receipt_retry_is_idempotent_and_conflicting_amount_is_rejected(self):
        self.catalog.seed_orders(EDITOR, {"orders": [{"id": "bulk", "colorway": "old", "hand": "left", "quantity": 5}]})
        first = self.complete("bulk", 3)
        retry = self.complete("bulk", 3)
        self.assertTrue(first["recorded"])
        self.assertFalse(retry["recorded"])
        self.assertEqual(self.catalog.colorway_report(VIEWER)["versions"]["old"]["completed"], 3)
        with self.assertRaises(Conflict):
            self.complete("bulk", 4)
        self.assertEqual(self.catalog.colorway_report(VIEWER)["versions"]["old"]["completed"], 3)

    def test_late_receipt_reconciles_old_version_and_keeps_effect_zero(self):
        self.fill_day_one(skip={"old-L63"})
        before = self.catalog.colorway_report(VIEWER)
        self.assertEqual(before["versions"]["old"]["completed"], 67)
        self.assertNotEqual(before["colorway_effect"]["change"], 0.0)
        # The late old-left completion is attributed to the old version.
        late = self.complete("old-L63")
        self.assertEqual((late["colorway"], late["hand"]), ("old", "left"))
        after = self.catalog.colorway_report(VIEWER)
        self.assertEqual(after["versions"]["old"]["completed"], 68)
        self.assertEqual(after["versions"]["new"]["completed"], 32)
        self.assertEqual(after["colorway_effect"]["change"], 0.0)

    def test_unknown_order_and_over_reported_pieces_are_rejected(self):
        with self.assertRaises(Missing):
            self.complete("no-such-order")
        with self.assertRaises(BusinessError):
            self.complete("old-L0", 2)

    def test_concurrent_reads_stay_internally_consistent_under_peak_volume(self):
        self.catalog.seed_orders(EDITOR, {"orders": [
            {"id": f"bulk-{index}", "colorway": "old", "hand": "left", "quantity": 1}
            for index in range(40)]})
        worker_count, reads = 4, 20
        gate = Barrier(worker_count)

        def reader(_):
            gate.wait(timeout=5)
            return [self.catalog.colorway_report(VIEWER) for _ in range(reads)]

        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = [pool.submit(reader, index) for index in range(worker_count)]
            for index in range(0, 40, 2):
                self.complete(f"bulk-{index}")
            snapshots = [report for future in futures for report in future.result()]

        for snapshot in snapshots:
            # Every read is one instant: effect equals a recomputation from its own counts.
            self.assertEqual(snapshot["colorway_effect"]["change"], recomputed_effect(snapshot))

    def test_peak_volume_reads_stay_within_p95_budget(self):
        # Two thousand orders per version, same hand mix and completion shares as day one.
        peak = []
        for colorway, left, right in (("old", 1600, 400), ("new", 400, 1600)):
            peak += [{"id": f"{colorway}-pL{index}", "colorway": colorway, "hand": "left", "quantity": 1}
                     for index in range(left)]
            peak += [{"id": f"{colorway}-pR{index}", "colorway": colorway, "hand": "right", "quantity": 1}
                     for index in range(right)]
        self.catalog.seed_orders(EDITOR, {"orders": peak})
        from app import workshop
        with self.catalog.store.transaction(write=True) as db:
            for colorway, left, right in (("old", 1280, 80), ("new", 320, 320)):
                for index in range(left):
                    workshop.register_receipt(db, {"order_id": f"{colorway}-pL{index}", "completed": 1})
                for index in range(right):
                    workshop.register_receipt(db, {"order_id": f"{colorway}-pR{index}", "completed": 1})

        worker_count, reads = 4, 20
        gate = Barrier(worker_count)

        def timed_reader(_):
            gate.wait(timeout=5)
            durations = []
            for _ in range(reads):
                start = perf_counter()
                self.catalog.colorway_report(VIEWER)
                durations.append((perf_counter() - start) * 1000)
            return durations

        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            durations = sorted(value for batch in pool.map(timed_reader, range(worker_count))
                               for value in batch)
        p95 = quantiles(durations, n=20)[18]
        self.assertLessEqual(p95, 60.0, f"p95 read {p95:.2f} ms exceeds 60 ms")


class PickupPlanTests(CatalogCase):
    def setUp(self):
        super().setUp()
        self.seed()
        self.catalog.seed_orders(EDITOR, {"orders": day_one_orders()})
        for index in range(64):
            self.catalog.register_receipt(VIEWER, {"order_id": f"old-L{index}", "completed": 1})
        for index in range(4):
            self.catalog.register_receipt(VIEWER, {"order_id": f"old-R{index}", "completed": 1})
        for index in range(16):
            self.catalog.register_receipt(VIEWER, {"order_id": f"new-L{index}", "completed": 1})
        for index in range(16):
            self.catalog.register_receipt(VIEWER, {"order_id": f"new-R{index}", "completed": 1})

    def test_equal_rates_make_versions_equivalent_and_dispatch_second_store(self):
        plan = self.catalog.pickup_plan(VIEWER, {"stores": STORES})
        # No version reaches store A's 70-piece line (68 expected), but store B clears 30.
        self.assertEqual(plan["recommended_priority"], "dispatch_truck")
        self.assertEqual(plan["slot_store"], "B")
        self.assertEqual(plan["other_store"], "A")
        self.assertEqual(plan["other_shortfall"], 2.0)
        self.assertIsNone(plan["options"]["honor_reservation"])

    def test_trial_rates_prefer_the_version_that_honors_the_reservation(self):
        plan = self.catalog.pickup_plan(VIEWER, {"stores": STORES, "rates": TRIAL})
        self.assertEqual(plan["recommended_priority"], "honor_reservation")
        self.assertEqual(plan["recommended_version"], "new")
        self.assertEqual(plan["slot_store"], "A")
        self.assertEqual(plan["other_store"], "B")
        self.assertEqual(plan["other_shortfall"], 4.0)
        # The alternative truck-first reading is still available for the supervisor.
        self.assertEqual(plan["options"]["dispatch_truck"]["version"], "old")
        self.assertEqual(plan["options"]["dispatch_truck"]["other_shortfall"], 2.0)

    def test_plan_is_snapshot_consistent_with_report(self):
        report = self.catalog.colorway_report(VIEWER)
        plan = self.catalog.pickup_plan(VIEWER, {"stores": STORES})
        for colorway in ("old", "new"):
            hands = report["versions"][colorway]["hands"]
            expected = 80 * hands["left"]["completion_rate"] + 20 * hands["right"]["completion_rate"]
            self.assertEqual(plan["stores"]["A"][colorway]["expected"], round(expected, 6))

    def test_invalid_plan_requests_are_rejected(self):
        with self.assertRaises(BusinessError):
            self.catalog.pickup_plan(VIEWER, {"stores": STORES[:1]})
        with self.assertRaises(BusinessError):
            self.catalog.pickup_plan(VIEWER, {"stores": [STORES[0], dict(STORES[0])]})
