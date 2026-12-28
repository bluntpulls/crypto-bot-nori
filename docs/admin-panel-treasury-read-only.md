# Admin Panel Treasury view

The authenticated Admin Panel exposes Treasury data through
`GET /panel/api/treasury`. The view is read-only: it has no approval, rejection, payout,
transfer, broadcast, settlement, or reconciliation controls. It does not expose signed
transaction bytes, keys, credentials, or raw audit details.

## Displayed values and sources

- **Verified and reserved balances:** the API reads `TreasuryLiquidityPosition` and sums only
  `TreasuryLiquidityReservation` rows with status `reserved`, grouped by Treasury account.
  Amounts are persisted as integer base units and formatted with the token's configured decimal
  precision using `Decimal`.
- **Available balance:** supplied by `TreasuryLiquidityService.available_base_units(lock=False)`,
  which validates fresh evidence, account/network/asset identity, and reservation arithmetic.
  The panel does not derive availability from transaction history. If the service rejects the
  evidence or account state, verified and available balances display as unavailable; the active
  reservation total remains separately identified.
- **Payout intents:** amounts are converted from stored base units with the configured asset
  decimals. Intent state comes from `TreasurySettlementIntent.status`; approval records come
  from persisted `TreasurySettlementApproval` rows. The estimated fee is shown as unavailable
  because the intent model does not persist its fee-asset identity.
- **Executions:** state, broadcast outcome, transaction ID, and confirmation time come from
  persisted Treasury payout executions.
- **Settlements:** expected, reconciled, evidence, and item amounts use the settlement's
  persisted network/asset identity; expected USD is shown separately.
- **Clearings:** source and destination values are shown explicitly in base units with their
  persisted network and asset IDs. They are not converted without resolved token precision.
- **Audit:** the view projects state transitions, actor identities, event types, timestamps, and
  evidence hashes from Treasury audit tables; it omits raw event details.

The endpoint requires the signed Admin Panel session and returns an explicit unavailable response
for schemas below the Treasury migration. Failed or malformed responses are shown as errors, not
as empty Treasury data. A failed view request can be retried; expired sessions clear the displayed
panel data and require login again.

## Verification limits

Unit and mocked tests do not establish PostgreSQL persistence. PostgreSQL-backed verification
remains blocked by the documented sandbox restriction. The read-only view intentionally does not
enable financial execution; the application execution gate remains disabled.
