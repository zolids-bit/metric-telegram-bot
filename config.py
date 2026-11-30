import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

@dataclass(frozen=True)
class Config:
    rpc_url: str
    pool: str
    wallet: str
    deployment_block: int | None
    chunk_size: int


def load_config():
    from web3 import Web3
    load_dotenv(Path(__file__).parent / '.env')
    url = os.environ.get('ETHEREUM_RPC_URL', '').strip()
    if not url.startswith(('https://', 'http://')):
        raise ValueError('Set ETHEREUM_RPC_URL in .env')
    start = os.getenv('POOL_DEPLOYMENT_BLOCK', '').strip()
    chunk = int(os.getenv('LOG_CHUNK_SIZE', '2000'))
    if chunk < 1 or (start and int(start) < 0):
        raise ValueError('Invalid block configuration')
    return Config(url, Web3.to_checksum_address(os.environ['POOL_ADDRESS']),
                  Web3.to_checksum_address(os.environ['WALLET_ADDRESS']),
                  int(start) if start else None, chunk)
