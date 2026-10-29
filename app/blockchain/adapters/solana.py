"""Solana mainnet/devnet adapter (SOL + SPL tokens like USDT)."""

from __future__ import annotations

import base64
from decimal import Decimal
from typing import Any

import base58
import httpx
from solders.hash import Hash
from solders.keypair import Keypair
from solders.message import Message
from solders.pubkey import Pubkey
from solders.system_program import TransferParams, transfer
from solders.transaction import Transaction
from spl.token.instructions import (
    TransferCheckedParams,
    create_associated_token_account,
    get_associated_token_address,
    transfer_checked,
)

from app.blockchain.adapters.base import BroadcastResult, FeeEstimate, TxInfo

TOKEN_PROGRAM = Pubkey.from_string("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")


class SolanaAdapter:
    network_key = "solana"
    chain_id = 101
    native_symbol = "SOL"

    def __init__(self, rpc_url: str, chain_id: int | None = None, native_symbol: str | None = None) -> None:
        self.rpc_url = rpc_url
        if chain_id is not None:
            self.chain_id = chain_id
        if native_symbol is not None:
            self.native_symbol = native_symbol

    def validate_address(self, address: str) -> str:
        try:
            return str(Pubkey.from_string(address.strip()))
        except Exception as exc:
            raise ValueError("Invalid Solana address") from exc

    async def _rpc(self, method: str, params: list[Any] | None = None) -> Any:
        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or []}
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(self.rpc_url, json=payload)
            response.raise_for_status()
            data = response.json()
        if "error" in data:
            raise RuntimeError(str(data["error"]))
        return data.get("result")

    async def get_balance(self, address: str) -> Decimal:
        owner = self.validate_address(address)
        result = await self._rpc("getBalance", [owner])
        lamports = int(result["value"])
        return Decimal(lamports) / Decimal(10**9)

    async def get_token_balance(self, address: str, contract: str, decimals: int) -> Decimal:
        owner = self.validate_address(address)
        mint = self.validate_address(contract)
        result = await self._rpc(
            "getTokenAccountsByOwner",
            [owner, {"mint": mint}, {"encoding": "jsonParsed"}],
        )
        total = 0
        for item in result.get("value") or []:
            amount = item["account"]["data"]["parsed"]["info"]["tokenAmount"]["amount"]
            total += int(amount)
        return Decimal(total) / Decimal(10**decimals)

    async def estimate_fee(
        self,
        *,
        from_address: str,
        to_address: str,
        value: Decimal,
        token_contract: str | None = None,
        token_decimals: int = 9,
    ) -> FeeEstimate:
        del from_address, to_address, value, token_decimals
        fee = Decimal("0.003") if token_contract else Decimal("0.000005")
        return FeeEstimate(
            gas_limit=1,
            max_fee_per_gas_wei=0,
            max_priority_fee_per_gas_wei=0,
            estimated_fee_native=fee,
            native_symbol=self.native_symbol,
        )

    def _keypair(self, private_key: str) -> Keypair:
        raw = private_key.strip()
        if raw.startswith("["):
            import json

            secret = bytes(json.loads(raw))
        else:
            secret = base58.b58decode(raw)
        if len(secret) == 64:
            return Keypair.from_bytes(secret)
        if len(secret) == 32:
            return Keypair.from_seed(secret)
        raise RuntimeError("Invalid Solana private key")

    async def send_transaction(
        self,
        *,
        private_key: str,
        to_address: str,
        value: Decimal,
        token_contract: str | None = None,
        token_decimals: int = 9,
    ) -> BroadcastResult:
        keypair = self._keypair(private_key)
        destination = Pubkey.from_string(self.validate_address(to_address))
        latest = await self._rpc("getLatestBlockhash", [{"commitment": "confirmed"}])
        blockhash = Hash.from_string(latest["value"]["blockhash"])

        if token_contract:
            mint = Pubkey.from_string(self.validate_address(token_contract))
            source_ata = get_associated_token_address(keypair.pubkey(), mint)
            dest_ata = get_associated_token_address(destination, mint)
            amount = int(value * (10**token_decimals))
            ixs = []
            info = await self._rpc("getAccountInfo", [str(dest_ata), {"encoding": "base64"}])
            if not info or not info.get("value"):
                ixs.append(
                    create_associated_token_account(
                        payer=keypair.pubkey(),
                        owner=destination,
                        mint=mint,
                    )
                )
            ixs.append(
                transfer_checked(
                    TransferCheckedParams(
                        program_id=TOKEN_PROGRAM,
                        source=source_ata,
                        mint=mint,
                        dest=dest_ata,
                        owner=keypair.pubkey(),
                        amount=amount,
                        decimals=token_decimals,
                    )
                )
            )
        else:
            lamports = int(value * Decimal(10**9))
            ixs = [
                transfer(
                    TransferParams(
                        from_pubkey=keypair.pubkey(),
                        to_pubkey=destination,
                        lamports=lamports,
                    )
                )
            ]

        message = Message.new_with_blockhash(ixs, keypair.pubkey(), blockhash)
        tx = Transaction.new_unsigned(message)
        tx.sign([keypair], blockhash)
        raw = base64.b64encode(bytes(tx)).decode()
        txid = await self._rpc(
            "sendTransaction",
            [raw, {"encoding": "base64", "preflightCommitment": "confirmed"}],
        )
        return BroadcastResult(tx_hash=str(txid))

    async def get_transaction(self, tx_hash: str) -> TxInfo | None:
        result = await self._rpc(
            "getTransaction",
            [tx_hash, {"encoding": "json", "maxSupportedTransactionVersion": 0}],
        )
        if result is None:
            return TxInfo(
                tx_hash=tx_hash,
                status="pending",
                block_number=None,
                confirmations=0,
                from_address=None,
                to_address=None,
                value_wei=0,
            )
        err = result.get("meta", {}).get("err")
        slot = result.get("slot")
        latest = await self.get_latest_block()
        confirmations = (latest - int(slot) + 1) if slot is not None else 0
        return TxInfo(
            tx_hash=tx_hash,
            status="failed" if err else "success",
            block_number=slot,
            confirmations=confirmations,
            from_address=None,
            to_address=None,
            value_wei=0,
        )

    async def get_transaction_status(self, tx_hash: str) -> str:
        info = await self.get_transaction(tx_hash)
        return info.status if info else "pending"

    async def get_latest_block(self) -> int:
        return int(await self._rpc("getSlot", []))

    async def get_native_incoming(self, address: str, from_block: int, to_block: int) -> list[dict]:
        del from_block, to_block
        owner = self.validate_address(address)
        sigs = await self._rpc("getSignaturesForAddress", [owner, {"limit": 20}])
        found: list[dict] = []
        for item in sigs or []:
            if item.get("err"):
                continue
            txid = item["signature"]
            parsed = await self._rpc(
                "getTransaction",
                [txid, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}],
            )
            if not parsed:
                continue
            meta = parsed.get("meta") or {}
            if meta.get("err"):
                continue
            account_keys = parsed["transaction"]["message"]["accountKeys"]
            keys = []
            for key in account_keys:
                if isinstance(key, str):
                    keys.append(key)
                else:
                    keys.append(key.get("pubkey"))
            if owner not in keys:
                continue
            idx = keys.index(owner)
            pre = (meta.get("preBalances") or [0])[idx]
            post = (meta.get("postBalances") or [0])[idx]
            delta = int(post) - int(pre)
            if delta <= 0:
                continue
            found.append(
                {
                    "tx_hash": txid,
                    "from": keys[0] if keys else None,
                    "to": owner,
                    "value_wei": delta,
                    "block_number": parsed.get("slot") or 0,
                }
            )
        return found

    async def get_token_transfers(
        self, address: str, contract: str, from_block: int, to_block: int
    ) -> list[dict]:
        del from_block, to_block
        owner = self.validate_address(address)
        mint = self.validate_address(contract)
        ata = str(get_associated_token_address(Pubkey.from_string(owner), Pubkey.from_string(mint)))
        info = await self._rpc("getAccountInfo", [ata, {"encoding": "base64"}])
        if not info or not info.get("value"):
            return []
        sigs = await self._rpc("getSignaturesForAddress", [ata, {"limit": 20}])
        found: list[dict] = []
        for item in sigs or []:
            if item.get("err"):
                continue
            txid = item["signature"]
            parsed = await self._rpc(
                "getTransaction",
                [txid, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}],
            )
            if not parsed or (parsed.get("meta") or {}).get("err"):
                continue
            meta = parsed["meta"]
            pre_map = {
                (x.get("mint"), x.get("owner")): int(x["uiTokenAmount"]["amount"])
                for x in (meta.get("preTokenBalances") or [])
                if x.get("mint") == mint
            }
            post_map = {
                (x.get("mint"), x.get("owner")): int(x["uiTokenAmount"]["amount"])
                for x in (meta.get("postTokenBalances") or [])
                if x.get("mint") == mint
            }
            delta = post_map.get((mint, owner), 0) - pre_map.get((mint, owner), 0)
            if delta <= 0:
                continue
            found.append(
                {
                    "tx_hash": txid,
                    "from": None,
                    "to": owner,
                    "value": delta,
                    "block_number": parsed.get("slot") or 0,
                }
            )
        return found
