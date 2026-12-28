# SECURITY_AUDIT — NØRI / NoriX

## Private keys

- Custodial keys are generated server-side and stored with Fernet (`ENCRYPTION_KEY`).
- Plaintext keys are not sent to Telegram in normal wallet screens.
- Import accepts a private key, deletes the Telegram message, encrypts immediately, and never echoes the key.
- Admin Telegram screens and the operator panel do not export key material.
- `ENCRYPTION_KEY_PREVIOUS` allows decrypting ciphertext written with the previous Fernet key. New writes use the current key.
- Remaining gap: ciphertext is not bound to `wallet_id`/`user_id` with AAD. Database writers who also hold `ENCRYPTION_KEY` could swap blobs.

## PIN

- Personal PIN is exactly 4 ASCII digits.
- Stored as PBKDF2-HMAC-SHA256, 600k iterations, 16-byte salt.
- Plaintext verifier fallback was removed.
- Failed attempts lock for 15 minutes after 5 failures.
- Verify/set take a row lock on the user.
- Setup and change require confirmation.
- PIN messages are deleted from the chat.
- Reset authorization expires after 5 minutes.
- TRON withdrawal confirmation requires PIN. Reviewed EVM withdrawals and internal transfers now also require a verified PIN before the second confirm tap.
- PIN is bound to the saved quote id in FSM state. Amount, network, and recipient stay on the persisted quote.

## Authentication and access

- Non-admin users need approval.
- `/revoke` and `/block` record the acting admin Telegram ID.
- API operator routes require `OPERATOR_API_TOKEN`.
- Panel sessions use signed cookies; local login is loopback-only, development+testnet only, and now rejects forwarded-client headers.

## API exposure

- Production disables `/docs`, `/redoc`, and `/openapi.json`.
- Compose publishes the API on `127.0.0.1:8000`.
- Unauthenticated `/webhooks/{network}` now returns 404.
- Mini App static serving uses `Path.relative_to` instead of string prefix matching.

## Logging

- Structured logs redact PIN, password, token, authorization, initData, seed, and private-key fields.
- Wallet import audit records network and mode only.

## Mainnet

- `FINANCIAL_EXECUTION_ENABLED` remains hard-coded `False`.
- Mainnet deposit/withdrawal flags default to false.
- Testnet execution is a separate explicit development gate.

## Remaining security gaps

- No HSM requirement for the first private launch; Fernet key must stay off the database host if possible.
- Testnet EVM nonce allocation still relies on RPC pending nonce rather than a dedicated DB nonce lock.
- Checks/invoices/Mini App code remains in the tree even though the private-wallet menu no longer promotes it.
