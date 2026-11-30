import logging
import time
from web3 import Web3
from web3.exceptions import Web3Exception
from requests.exceptions import RequestException

log = logging.getLogger(__name__)


def retry(fn, attempts=4):
    for i in range(attempts):
        try:
            return fn()
        except (RequestException, Web3Exception, TimeoutError, OSError) as e:
            if i == attempts - 1:
                raise RuntimeError(f'RPC operation failed ({type(e).__name__})') from None
            time.sleep(2 ** i)


def connect(url):
    w3 = Web3(Web3.HTTPProvider(url, request_kwargs={'timeout': 35}))
    if retry(lambda: w3.eth.chain_id) != 1:
        raise RuntimeError('RPC is not Ethereum Mainnet')
    return w3


def call(w3, address, signature, input_types, args, output_types, block):
    data = w3.keccak(text=signature)[:4] + w3.codec.encode(input_types, args)
    raw = retry(lambda: w3.eth.call({'to': address, 'data': data}, block_identifier=block))
    return w3.codec.decode(output_types, raw)


def discover_deployment(w3, pool, end):
    # Assumes a directly deployed contract with no previous incarnation.
    def exists(block):
        return bool(retry(lambda: w3.eth.get_code(pool, block_identifier=block)))
    if not exists(end):
        raise RuntimeError('No pool bytecode at finalized block')
    lo, hi = 0, end
    try:
        while lo < hi:
            mid = (lo + hi) // 2
            if exists(mid):
                hi = mid
            else:
                lo = mid + 1
        if not exists(lo) or (lo and exists(lo - 1)):
            raise RuntimeError('Could not establish deployment boundary')
    except RuntimeError:
        raise RuntimeError('Deployment discovery failed; set POOL_DEPLOYMENT_BLOCK from a trusted explorer or use an archive RPC') from None
    return lo


def scan_logs(w3, pool, topics, start, end, chunk):
    cursor = start
    step = chunk
    while cursor <= end:
        last = min(cursor + step - 1, end)
        try:
            rows = retry(lambda: w3.eth.get_logs({'address': pool, 'topics': topics,
                                                  'fromBlock': cursor, 'toBlock': last}), attempts=3)
        except RuntimeError:
            if step == 1:
                raise RuntimeError(f'Log scan failed at block {cursor}; no complete result') from None
            step = max(1, step // 2)
            log.warning('Reducing log window to %s blocks', step)
            continue
        yield from rows
        cursor = last + 1
        if cursor > end or (cursor - start) % (chunk * 10) == 0:
            log.info('Scanned through block %s / %s', last, end)
