"""Generate a closed warehouse exercise. All paths are inside a new run directory."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3

LAST = 60
SLOTS = (0, 24, 48)
STOCK = {f"BIN-{n:02}": 900 for n in range(1, 21)}
SCHEMA = """
CREATE TABLE stock(sku TEXT PRIMARY KEY, units INTEGER NOT NULL CHECK(units >= 0));
CREATE TABLE orders(id INTEGER PRIMARY KEY, batch INTEGER NOT NULL,
                    sku TEXT NOT NULL REFERENCES stock, qty INTEGER NOT NULL CHECK(qty > 0),
                    cents INTEGER NOT NULL CHECK(cents > 0));
CREATE TABLE cursor(singleton INTEGER PRIMARY KEY CHECK(singleton=1), batch INTEGER NOT NULL);
INSERT INTO cursor VALUES(1,0);
"""


def connect(path, mode):
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=" + mode, uri=True)
    db.execute("PRAGMA foreign_keys=ON")
    return db


def make_batch(seq):
    # Variable batch sizes make a missing minute different from a missing order.
    return {"seq": seq, "orders": [
        [seq * 100 + i, f"BIN-{(seq * 7 + i * 3) % 20 + 1:02}",
         1 + (seq + i) % 5, 125 + (seq * 37 + i * 19) % 1700]
        for i in range(14 + seq % 13)
    ]}


def apply(db, event):
    """Apply one entire minute or roll it back, including the checkpoint."""
    seq = event["seq"]
    with db:
        changed = db.execute("UPDATE cursor SET batch=? WHERE batch=?", (seq, seq - 1))
        if changed.rowcount != 1:
            raise ValueError(f"Out-of-sequence batch {seq}")
        for key, sku, qty, price in event["orders"]:
            db.execute("INSERT INTO orders VALUES(?,?,?,?,?)", (key, seq, sku, qty, price))
            db.execute("UPDATE stock SET units=units-? WHERE sku=?", (qty, sku))


def copy_database(source, destination):
    with closing(connect(source, "ro")) as src, closing(connect(destination, "rwc")) as dst:
        src.backup(dst)


def save(path, data):
    path.write_text(json.dumps(data, separators=(",", ":")) + "\n", encoding="utf-8")


def generate(root, scenario):
    root.mkdir(parents=True, exist_ok=False)
    live = root / "warehouse.db"
    receipts = []
    with closing(connect(live, "rwc")) as db:
        db.executescript(SCHEMA)
        with db:
            db.executemany("INSERT INTO stock VALUES(?,?)", STOCK.items())
        copy_database(live, root / "snapshot-0.db")
        for seq in range(1, LAST + 1):
            event = make_batch(seq)
            apply(db, event)
            receipts.append(event)
            if seq in SLOTS:
                copy_database(live, root / f"snapshot-{seq}.db")
        # A simulated bad import affects only this freshly created exercise database.
        with db:
            db.execute("UPDATE orders SET cents=1 WHERE batch>=55")

    # The receipt register is the test oracle. It is never a replay source.
    save(root / "receipts.json", receipts)
    if scenario != "clean":
        with closing(connect(root / "snapshot-48.db", "rw")) as db, db:
            db.execute("UPDATE stock SET units=units+1 WHERE sku='BIN-03'")
    with (root / "journal.jsonl").open("w", encoding="utf-8") as out:
        for event in receipts:
            if scenario != "gap" or event["seq"] != 56:
                print(json.dumps(event), file=out)
        print(json.dumps({"seq": LAST + 1, "operation": "bad price import"}), file=out)


def expected(receipts, target):
    """Reconstruct expected rows and stock in Python, independently of SQL updates."""
    units = STOCK.copy()
    rows = []
    for number, receipt in enumerate(receipts[:target], 1):
        if receipt["seq"] != number:
            raise ValueError("Invalid receipt sequence")
        for key, sku, qty, price in receipt["orders"]:
            units[sku] -= qty
            rows.append((key, number, sku, qty, price))
    return sorted(rows), units


def verify(db, receipts, target):
    if not 0 <= target <= len(receipts):
        raise ValueError("Missing receipt history")
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("SQLite integrity check failed")
    if db.execute("PRAGMA foreign_key_check").fetchall():
        raise ValueError("Broken reference")
    if db.execute("SELECT batch FROM cursor").fetchall() != [(target,)]:
        raise ValueError("Checkpoint mismatch")
    rows, units = expected(receipts, target)
    actual = db.execute("SELECT id,batch,sku,qty,cents FROM orders ORDER BY id").fetchall()
    if rows != actual:
        raise ValueError("Order rows differ from receipts")
    if dict(db.execute("SELECT sku,units FROM stock")) != units:
        raise ValueError("Stock balance differs from receipts")
    return {"orders": len(rows), "units": sum(r[3] for r in rows),
            "cents": sum(r[3] * r[4] for r in rows)}
