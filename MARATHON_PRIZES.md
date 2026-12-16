# November 2026 marathon prizes

The approved result window is **2026-11-07 through 2026-12-06 UTC**, inclusive.
The server reads each account's saved daily distances for those dates; it does
not rank by lifetime distance or by the current rolling leaderboard.

## Allocation

- The shared pool is 2,900,000 ZRL and includes every account in the saved
  leaderboard list, including accounts with no distance in this period.
- Shared amounts are split equally to the wallet's six-decimal ZRL precision.
  Any sub-unit rounding remainder goes to ascending numeric Telegram IDs.
- The fixed place awards are 1,000,000, 500,000, 250,000, 200,000, and
  150,000 ZRL for places one through five.
- Only accounts with a positive marathon distance can receive a fixed place
  award. Equal distances share the combined awards for the places they occupy;
  the next place follows the full size of the tie group. Sub-unit remainders
  go to ascending numeric Telegram IDs.
- Distances and ties use the same 0.01 km precision shown by the marathon
  leaderboard.
- Any fixed awards left after assigning occupied places are split equally
  among all accounts with a positive marathon distance, including place-award
  winners. Sub-unit remainders go to ascending numeric Telegram IDs.
- If no account has a positive marathon distance, fixed awards remain
  unallocated and the system blocks all credits.

## Review and credit safety

Marathon distances are values submitted by signed-in clients and stored by the
server. Telegram authentication ties a submission to an account, but does not
independently prove that a run occurred.

Only the configured Telegram administrator can request a preview. The server
derives all recipients and amounts from its stored results; the client cannot
submit ranks or amounts. The preview expires after five minutes and is bound
to a digest of the exact result snapshot. The administrator must type `PAY`
after reviewing the displayed list. A changed roster invalidates the preview.

Credits are an atomic set of idempotent game-ledger entries. Existing legacy or
partial entries for this competition block payment for reconciliation. No
Solana transaction is sent by this feature.
