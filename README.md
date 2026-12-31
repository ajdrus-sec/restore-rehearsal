# Restore rehearsal

A price import changes every order from minute 55 onward to one cent per unit. The last good minute was 60, just before the import. The newest backup opens normally and passes SQLite's integrity check. Would you use it?

This exercise restores a simulated warehouse to a separate file and checks every order and stock balance against a receipt register. The default run catches a one-unit discrepancy in bin 03, falls back to minute 24 and replays 36 batches.

[View the Windows and Linux test runs](https://github.com/ajdrus-sec/restore-rehearsal/actions) · [Read the recovery code](restore.py) · [Inspect the failure tests](test_restore.py)

## Run both outcomes

Extract the repository and open a terminal in its root. Use Python 3.10+ with SQLite. The drill and unit tests need no packages. Each command requires a fresh directory name.

```sh
python restore.py first-run
python restore.py broken-log --scenario gap
```

Open **first-run/output/report.html** and **broken-log/output/report.html** in a browser. The second command deliberately exits with code 3. Both reports work offline and can be printed. The template at the repository root has no run data.

| Exercise | Selected snapshot | Last verified minute | Orders restored | Missing |
| --- | ---: | ---: | ---: | ---: |
| `--scenario clean` | 48 | 60 | 1,188 | 0 |
| `--scenario fallback` (default) | 24 | 60 | 1,188 | 0 |
| `--scenario gap` | 24 | 55 | 1,088 | 100 |

### Why stop at minute 55?

The gap exercise omits batch 56. Batches 57–60 are present, but replaying them would create a history with a hole. The program stops at the last contiguous batch. The partial copy remains available for inspection in its own output directory.

```mermaid
flowchart LR
    A["Snapshot 48"] -->|Stock mismatch| B["Snapshot 24"]
    B --> C["Replay 25–55"]
    C -->|56 exists| D["Replay 56–60"]
    C -->|56 missing| E["Hold at 55"]
    D --> F["Verify 1,188 orders"]
    E --> G["Verify 1,088 orders"]
```

Move the **RPO** slider on the partial report from two minutes to five. The five-minute gap now meets that hypothetical limit. The count of missing orders stays at 100. A change to a policy cannot recover data.

## What gets checked

1. **Selection.** Open snapshots read-only, newest first. Check SQLite structure, foreign keys, checkpoint, all order fields and stock balances. A database can satisfy every SQL constraint while containing wrong quantities.
2. **Replay.** Copy the selected snapshot into staging. Apply one batch per transaction. A rejected row rolls back the checkpoint, orders and inventory changes together. Stop before the bad import at batch 61.
3. **Verification.** Close the writer and reopen the staged copy read-only. Recompute inventory from the receipts in Python. Only a verified prefix is renamed to `recovered.db`. Review the completeness flag before using it.
4. **Evidence.** The output directory contains the recovered database, a self-contained HTML report and `result.json` with snapshot decisions, missing orders, elapsed time and the recovery point.

The simulated primary stays damaged for comparison. No source database is replaced. Run this query against both `warehouse.db` and `output/recovered.db` in a SQLite viewer:

```sql
SELECT batch, COUNT(*) AS affected_orders
FROM orders
WHERE cents = 1
GROUP BY batch
ORDER BY batch;
```

The damaged primary has affected rows in six batches. A complete recovery has none. A clean price check alone cannot prove completeness, which is why the receipt comparison also checks every order ID.

## Operational limits

```sh
python restore.py earlier --target 31 --rpo 0 --rto 5
python -m unittest -v
```

The target is a whole minute from 0 to 60. The recovery point objective (RPO) defaults to two minutes of tolerable loss relative to that target. The recovery time objective (RTO) defaults to five seconds. The timer covers reading receipts through promoting the verified file. It excludes generating data, writing the report, operator response and restarting services.

| Exit | Meaning |
| ---: | --- |
| 0 | Complete and within the configured limits |
| 2 | Invalid input, existing directory or failed verification |
| 3 | Partial recovery, even when within the loss budget |
| 4 | Complete but exceeded the time budget |

This is a deterministic application-journal exercise, with one simulated minute per batch. The fixture creates both the receipts and journal from the same generated transactions. The verifier uses a separate calculation and assumes the receipt file is trustworthy. A shared error before those records split could escape detection. Native database log recovery, live failover and production-scale timing are outside the exercise.

### Example shift handover

> Senaste kopian avvek med en enhet i BIN-03. Kopian från minut 24 gick att verifiera. Journalen saknar minut 56 och därför stannade återställningen vid 55. Vi har verifierat 1 088 order. Håll kopian isolerad tills de 100 saknade orderna har stämts av.
