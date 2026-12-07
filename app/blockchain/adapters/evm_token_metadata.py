from __future__ import annotations

import re

_HEX_DATA = re.compile(r"[0-9a-fA-F]*\Z")


def decode_erc20_symbol(data: object) -> str:
    if isinstance(data, bytes):
        raw = data
    elif (
        isinstance(data, str)
        and data.startswith("0x")
        and len(data[2:]) % 2 == 0
        and _HEX_DATA.fullmatch(data[2:])
    ):
        raw = bytes.fromhex(data[2:])
    else:
        raise ValueError("EVM token returned malformed symbol metadata")

    if not raw or len(raw) % 32:
        raise ValueError("EVM token returned malformed symbol metadata")

    if len(raw) == 32:
        symbol_bytes = raw.rstrip(b"\x00")
    else:
        offset = int.from_bytes(raw[:32], "big")
        if offset != 32 or len(raw) < 64:
            raise ValueError("EVM token returned malformed symbol metadata")
        length = int.from_bytes(raw[32:64], "big")
        padded_length = (length + 31) // 32 * 32
        if (
            length == 0
            or length > 128
            or len(raw) != 64 + padded_length
        ):
            raise ValueError("EVM token returned malformed symbol metadata")
        symbol_bytes = raw[64 : 64 + length]

    try:
        symbol = symbol_bytes.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ValueError("EVM token returned malformed symbol metadata") from exc
    if not symbol or not symbol.isprintable() or symbol != symbol.strip():
        raise ValueError("EVM token returned malformed symbol metadata")
    return symbol
