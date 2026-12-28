from decimal import Decimal

from app.services.balance_service import accounting_balance_total_usd


def test_accounting_balance_usd_uses_only_posted_ledger_balances() -> None:
    balances = [
        ("ethereum_sepolia", "ETH", Decimal("0.5")),
        ("ethereum_sepolia", "USDC", Decimal("12")),
    ]
    coingecko_ids = {
        ("ethereum_sepolia", "ETH"): "ethereum",
        ("ethereum_sepolia", "USDC"): "usd-coin",
    }

    total = accounting_balance_total_usd(
        balances,
        coingecko_ids,
        {"ethereum": Decimal("2000"), "usd-coin": Decimal("1")},
    )

    assert total == Decimal("1012")
    assert accounting_balance_total_usd(
        [],
        coingecko_ids,
        {"ethereum": Decimal("2000"), "usd-coin": Decimal("1")},
    ) == Decimal("0")
