# TRON Mainnet deposit finality

The inactive `tron_mainnet` network is provisioned with a required confirmation
count of 19. A deposit remains pending until its containing block is at or below
the independently verified solidified head and the full-node head reports at
least 19 confirmations. The block, transaction receipt, and relevant transfer
must agree across the configured independent providers before confirmation.
Provider disagreement or unavailable data does not advance confirmation or
credit the deposit.

The confirmation count is stored in `supported_networks.confirmations`; it is
the policy source used by the observer, credit dispatcher, ledger, and database
guard. The TRON provider responses are corroborating observations, not
cryptographic proofs of provider honesty.

Reorganizations freeze the affected address cursor and mark only observations
at or after the affected block. Previously credited deposits can be reversed
only with matching two-provider reorganization evidence. If customer funds are
no longer available, the deposit stays in `REORG_DETECTED` for recovery review;
the ledger never permits a negative customer balance. Financial execution
remains disabled until separately authorized.
