"""Durable workshop orders and completion receipts.

Each order is one confirmed jacket ticket carrying a colorway version and an
opening direction.  A completion receipt reports how many pieces of that order
actually finished on the line, so the reported piece counts are always the
sum of what the workshop registered -- never an estimate.

Receipts are one-per-order (a UNIQUE index enforces it).  Registering the same
receipt again is therefore a harmless replay: the retry reads back the saved
outcome instead of counting the pieces twice.  Re-registering a *different*
amount for the same order is a real conflict and is rejected.
"""
from app.domain import report
from app.errors import BusinessError, Conflict, Missing
from app.jsoncodec import integer, text
from fractions import Fraction

COLORWAYS = report.COLORWAYS
HANDS = report.HANDS


def _order(value):
    if not isinstance(value, dict):
        raise BusinessError("Each workshop order must be an object")
    key = text(value.get("id"), "order id", 80)
    colorway = value.get("colorway")
    hand = value.get("hand")
    if colorway not in COLORWAYS:
        raise BusinessError("colorway must be 'old' or 'new'")
    if hand not in HANDS:
        raise BusinessError("hand must be 'left' or 'right'")
    quantity = integer(value.get("quantity", 1), "quantity", 1)
    return {"id": key, "colorway": colorway, "hand": hand, "quantity": quantity}


def seed_orders(db, orders):
    if not isinstance(orders, list) or not 1 <= len(orders) <= 4000:
        raise BusinessError("Supply between 1 and 4000 workshop orders")
    parsed = [_order(value) for value in orders]
    for row in parsed:
        saved = db.execute("SELECT colorway,hand,quantity FROM workshop_orders WHERE id=?",
                           (row["id"],)).fetchone()
        if saved is not None:
            if tuple(saved) != (row["colorway"], row["hand"], row["quantity"]):
                raise Conflict("Order ID already describes different content",
                               details={"id": row["id"]})
            continue
        db.execute("INSERT INTO workshop_orders(id,colorway,hand,quantity) VALUES (?,?,?,?)",
                   (row["id"], row["colorway"], row["hand"], row["quantity"]))
    return {"accepted": len(parsed)}


def register_receipt(db, payload):
    if not isinstance(payload, dict):
        raise BusinessError("Receipt must be an object")
    order_id = text(payload.get("order_id"), "order_id", 80)
    order = db.execute("SELECT id,colorway,hand,quantity FROM workshop_orders WHERE id=?",
                       (order_id,)).fetchone()
    if order is None:
        raise Missing("Workshop order does not exist")
    completed = integer(payload.get("completed"), "completed", 1, order["quantity"])
    saved = db.execute("SELECT completed FROM workshop_receipts WHERE order_id=?",
                       (order_id,)).fetchone()
    if saved is not None:
        if saved["completed"] != completed:
            raise Conflict("Order already reported a different completed quantity",
                           details={"order_id": order_id, "completed": saved["completed"]})
        recorded = False
    else:
        db.execute("INSERT INTO workshop_receipts(order_id,completed) VALUES (?,?)",
                   (order_id, completed))
        recorded = True
    return {"order_id": order_id, "colorway": order["colorway"], "hand": order["hand"],
            "completed": completed, "recorded": recorded}


def cells(db):
    """Aggregate orders and registered receipts per (colorway, hand) in one read."""
    table = {colorway: {hand: dict(report.empty_cell()) for hand in HANDS} for colorway in COLORWAYS}
    rows = db.execute(
        "SELECT o.colorway AS colorway, o.hand AS hand, COUNT(*) AS orders, "
        "COALESCE(SUM(o.quantity),0) AS quantity, COALESCE(SUM(r.completed),0) AS completed "
        "FROM workshop_orders AS o LEFT JOIN workshop_receipts AS r ON r.order_id=o.id "
        "GROUP BY o.colorway, o.hand")
    for row in rows:
        table[row["colorway"]][row["hand"]] = {
            "orders": row["orders"], "quantity": row["quantity"], "completed": row["completed"]}
    return {(colorway, hand): cell for colorway in COLORWAYS
            for hand, cell in table[colorway].items()}


def version_rates(db_cells):
    rates = {}
    for colorway in COLORWAYS:
        rates[colorway] = {
            hand: report.rate(db_cells[(colorway, hand)]["completed"],
                              db_cells[(colorway, hand)]["quantity"])
            for hand in HANDS}
    return rates


def colorway_report(db):
    aggregated = cells(db)
    return report.build_report(aggregated)


def _store(value):
    if not isinstance(value, dict):
        raise BusinessError("Each pickup store must be an object")
    store_id = text(value.get("id"), "store id", 80)
    batch = value.get("batch")
    if not isinstance(batch, dict):
        raise BusinessError("Store batch must carry left and right quantities")
    left = integer(batch.get("left", 0), "batch.left", 0)
    right = integer(batch.get("right", 0), "batch.right", 0)
    line = integer(value.get("line"), "line", 0)
    return {"id": store_id, "batch": {"left": left, "right": right}, "line": line}


def _stores(stores):
    if not isinstance(stores, list) or len(stores) != 2:
        raise BusinessError("Pickup planning needs exactly two stores")
    parsed = [_store(value) for value in stores]
    if parsed[0]["id"] == parsed[1]["id"]:
        raise BusinessError("Store IDs must be distinct")
    return parsed


def plan_pickup(db, stores):
    return report.plan_pickup(_stores(stores), version_rates(cells(db)))


def pickup_plan(db, stores, rates):
    """Plan with explicit completion rates (used for what-if trials)."""
    parsed = _stores(stores)
    try:
        normalized = {colorway: {hand: None if rates[colorway][hand] is None
                                 else Fraction(str(rates[colorway][hand]))
                                 for hand in HANDS}
                      for colorway in COLORWAYS}
    except (KeyError, TypeError, ValueError) as error:
        raise BusinessError("Completion rates must name both versions and hands") from error
    return report.plan_pickup(parsed, normalized)
