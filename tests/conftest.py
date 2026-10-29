import os

# Ensure settings can load during unit tests without a full .env
os.environ.setdefault("BOT_TOKEN", "123456789:TEST")
os.environ.setdefault("NETWORK_MODE", "testnet")
os.environ.setdefault("CUSTODIAL_ENABLED", "true")
os.environ.setdefault("ENCRYPTION_KEY", "aiAyYpkEyHCmMEpktHgQ289AAq6jyClZGqEY2sb7VmE=")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://wallet:wallet@localhost:5432/wallet_bot")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("RPC_ETHEREUM", "https://ethereum-sepolia-rpc.publicnode.com")
os.environ.setdefault("RPC_BSC", "https://bsc-testnet-rpc.publicnode.com")
os.environ.setdefault("RPC_POLYGON", "https://polygon-amoy-bor-rpc.publicnode.com")
os.environ.setdefault("RPC_ARBITRUM", "https://arbitrum-sepolia-rpc.publicnode.com")
os.environ.setdefault("RPC_BASE", "https://base-sepolia-rpc.publicnode.com")
