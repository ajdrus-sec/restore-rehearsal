"""Rehearse recovery into a new directory without writing to the source files."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import time

from warehouse import LAST, SLOTS, apply, connect, copy_database, generate, save, verify


def select_snapshot(root, receipts, target, audit):
    for seq in reversed(SLOTS):
        if seq > target:
            continue
        path = root / f"snapshot-{seq}.db"
        try:
            with closing(connect(path, "ro")) as db:
                verify(db, receipts, seq)
        except (sqlite3.Error, ValueError) as err:
            audit.append({"batch": seq, "accepted": False, "reason": str(err)})
        else:
            audit.append({"batch": seq, "accepted": True, "reason": "Verified against receipts"})
            return path, seq
    raise ValueError("No verifiable snapshot at or before target")


def journal(path, start, target):
    if start == target:
        return
    next_seq = start + 1
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            event = json.loads(line)
            seq = event["seq"]
            if seq <= start:
                continue
            if seq > next_seq:
                return
            if seq != next_seq:
                raise ValueError(f"Duplicate or reordered journal entry {seq}")
            yield event
            if seq == target:
                return
            next_seq += 1


def recover(root, output, target=LAST, rpo=2, rto=5):
    if not 0 <= target <= LAST or rpo < 0 or rto <= 0:
        raise ValueError("Check the recovery target and time budgets")
    output.mkdir(parents=True, exist_ok=False)
    started = time.perf_counter()
    receipts = json.loads((root / "receipts.json").read_text(encoding="utf-8"))
    audit = []
    path, start = select_snapshot(root, receipts, target, audit)
    stage = output / "staging.db"
    try:
        copy_database(path, stage)
        reached = start
        with closing(connect(stage, "rw")) as db:
            verify(db, receipts, start)
            for event in journal(root / "journal.jsonl", start, target):
                apply(db, event)
                reached = event["seq"]
        # Reopen the persisted file. A successful write alone is insufficient.
        with closing(connect(stage, "ro")) as db:
            totals = verify(db, receipts, reached)
        stage.rename(output / "recovered.db")
    finally:
        stage.unlink(missing_ok=True)

    elapsed = time.perf_counter() - started
    lag = target - reached
    missing = sum(len(r["orders"]) for r in receipts[reached:target])
    result = dict(target=target, snapshot=start, reached=reached, audit=audit,
                  gap=lag, missing=missing, replayed=reached - start,
                  rpo=rpo, rto=rto, seconds=elapsed, totals=totals,
                  complete=lag == 0, within_budget=lag <= rpo and elapsed <= rto)
    save(output / "result.json", result)
    template = Path(__file__).with_name("report.html").read_text(encoding="utf-8")
    payload = json.dumps(result).replace("<", "\\u003c")
    (output / "report.html").write_text(template.replace("/*RESULT*/null", payload), encoding="utf-8")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="a NEW directory for this drill")
    parser.add_argument("--scenario", choices=["clean", "fallback", "gap"], default="fallback")
    parser.add_argument("--target", type=int, default=LAST, help="last safe minute, from 0 to 60")
    parser.add_argument("--rpo", type=int, default=2, help="allowed missing minutes")
    parser.add_argument("--rto", type=int, default=5, help="allowed recovery seconds")
    args = parser.parse_args()
    if not 0 <= args.target <= LAST or args.rpo < 0 or args.rto <= 0:
        parser.error("Use a target of 0..60, nonnegative RPO and positive RTO")
    root = args.directory
    try:
        generate(root, args.scenario)
        result = recover(root, root / "output", args.target, args.rpo, args.rto)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as err:
        print(f"Drill stopped: {err}", file=sys.stderr)
        return 2
    for copy in result["audit"]:
        print(f"Snapshot {copy['batch']:02}: {copy['reason']}")
    print(f"Verified minute {result['reached']} of {result['target']}. "
          f"{result['totals']['orders']} orders restored, {result['missing']} missing.")
    print("Report:", root / "output" / "report.html")
    if not result["complete"]:
        return 3
    return 0 if result["within_budget"] else 4


if __name__ == "__main__":
    sys.exit(main())
