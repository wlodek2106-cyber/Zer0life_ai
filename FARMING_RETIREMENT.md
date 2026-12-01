# Farming shutdown and principal returns

Merging this release into `main` starts the normal Pages/Render deployment.
**The first successful backend startup changes real game balances for all affected
players, including players who are offline.** It does not send on-chain transfers.

## What is returned

- Each active server-verified ZRL stake: its original locked principal, using the
  existing unique `farm-return` ledger event and checking the original debit.
- Each active server-verified SOL stake: its original SOL principal to the same
  player's available game SOL balance. SOL is not converted into ZRL.
- Previously owner-approved legacy farm settlements with unpaid principal:
  only the unpaid difference, checked against the original approved snapshot.
- Completed or fully returned positions: no additional payment.
- Previously paid yield and other account balances are not removed.

Unclaimed income is not minted as part of a principal refund. Its original terms
and claimed amounts remain in the accounting history. Historical recovery quotes
stop accruing at the earlier of original closure or farming shutdown; the existing
owner-approved recovery process remains available for historical income.

## Unverified historical data

Pending archives and records only saved on a player's phone are not trusted
deposits. Keep those originals. The existing authenticated owner review must
reconcile them before making them spendable. Previously approved evidence is
processed automatically; unapproved uploads cannot trigger a refund.

There is no claim that every historical deposit was refunded until this remaining
review is complete. A phone that has never uploaded its archive cannot be counted
from the server.

## Safety and failure behavior

- One `BEGIN IMMEDIATE` transaction covers all principal returns, closure records,
  receipts, and guards against reopening positions.
- A private native SQLite backup with an integrity check is created under the
  existing data directory, in `farming-retirement-backups`, before balances change.
  It contains private accounting data; do not publish or commit it.
- Backup failure, inconsistent original debit, conflicting approved archive, or
  accounting overflow aborts the refund transaction and startup. Resolve the
  accounting issue rather than reporting successful refunds.
- Repeated/concurrent startups cannot credit the same principal twice.
- Database triggers reject new active stakes from older workers as well as direct
  inserts. Old HTTP open/claim routes authenticate and return HTTP 410.
- Do not restore a whole pre-refund database over later live accounting. That can
  erase unrelated deposits and withdrawals. Use reconciliation and compensating
  entries after checking receipts.

## Verify after deployment

1. Check successful Pages and backend deployment separately.
2. An unauthenticated `POST /wallet/state` must still return 401, now with
   `X-Zer0Life-Farming: principal-refunds-1`. This marker is served only after
   startup refunds complete, but does not prove an individual account amount.
3. In Telegram, open Wallet: available balances and the farming return receipt
   must load from the same authenticated state response.
4. The configured owner's Wallet also shows all-player credited totals and the
   number of players with pending archives. These totals are not public.
5. No Farm navigation, plan, deposit or claim-yield controls should remain.

Local verification uses only synthetic accounts and temporary databases:

```sh
PYTHONPATH=tests python -m unittest discover -s tests -p 'test_*.py'
node --test tests/*.test.cjs
```
