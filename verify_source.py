"""Reproduce public source, storage-layout and deployed-runtime evidence.

Read-only: downloads Sourcify evidence and queries Mainnet; never signs anything.
"""

import json
from pathlib import Path

import requests
from eth_utils.abi import abi_to_signature
from web3 import Web3

from blockchain import connect, retry
from config import load_config
from deployment import (POOL, SOURCE_URL, RUNTIME_CODE_HASH, DEPLOYMENT_BLOCK,
                        DEPLOYMENT_TX, LIQUIDITY_LIBRARY, LIQUIDITY_LIBRARY_CODE_HASH,
                        SDK_COMMIT, SDK_VERSION)
from main import check_snapshot
from metric_data import EVENTS, IMM_TYPES, pool_info


def verified_contract(w3, address, url, expected_hash, block):
    response = requests.get(url, timeout=45)
    response.raise_for_status()
    evidence = response.json()
    if (evidence['address'].lower() != address.lower() or str(evidence['chainId']) != '1'
            or evidence['runtimeMatch'] not in ('match', 'exact_match')):
        raise RuntimeError('Sourcify identity or source match failed')
    recorded = bytes.fromhex(evidence['runtimeBytecode']['onchainBytecode'][2:])
    live = bytes(retry(lambda: w3.eth.get_code(address, block_identifier=block)))
    if recorded != live or Web3.to_hex(Web3.keccak(recorded)) != expected_hash:
        raise RuntimeError('Live runtime, Sourcify runtime and pinned hash disagree')
    return evidence, {'address': address, 'runtime_code_hash': expected_hash,
                      'runtime_bytes': len(live), 'sourcify_runtime_equal': True,
                      'sourcify_match': evidence['runtimeMatch'],
                      'source_verified_at': evidence['verifiedAt'], 'source_url': url}


def run():
    cfg = load_config()
    if cfg.pool.lower() != POOL.lower():
        raise RuntimeError('No source evidence for configured pool')
    w3 = connect(cfg.rpc_url)
    head = retry(lambda: w3.eth.get_block('finalized'))
    block = head['number']
    pool, pool_evidence = verified_contract(w3, POOL, SOURCE_URL, RUNTIME_CODE_HASH, block)
    library_url = f'https://sourcify.dev/server/v2/contract/1/{LIQUIDITY_LIBRARY}?fields=all'
    _, library_evidence = verified_contract(w3, LIQUIDITY_LIBRARY, library_url,
                                           LIQUIDITY_LIBRARY_CODE_HASH, block)
    storage = {x['label']: int(x['slot']) for x in pool['storageLayout']['storage']}
    expected_slots = {'_binStates': 4, '_binTotalShares': 5, '_positionBinShares': 6}
    if any(storage.get(k) != v for k, v in expected_slots.items()):
        raise RuntimeError('Compiler storage layout disagrees with reader')
    events = {x['name']: x for x in pool['abi'] if x['type'] == 'event'}
    for name, signature in EVENTS.items():
        event = events[name]
        if (abi_to_signature(event) != signature
                or [x['indexed'] for x in event['inputs']] != [True, True, False, False, False]):
            raise RuntimeError('Verified liquidity event ABI disagrees with reader')
    imm = next(x for x in pool['abi'] if x.get('name') == 'getImmutables')
    if [x['type'] for x in imm['outputs'][0]['components']] != IMM_TYPES:
        raise RuntimeError('Verified immutables ABI disagrees with reader')
    linked = pool['runtimeBytecode']['transformationValues']['libraries']
    if linked.get('contracts/libraries/LiquidityLib.sol:LiquidityLib', '').lower() != LIQUIDITY_LIBRARY.lower():
        raise RuntimeError('Verified pool links an unexpected liquidity library')
    deployment = pool['deployment']
    if (int(deployment['blockNumber']) != DEPLOYMENT_BLOCK
            or deployment['transactionHash'].lower() != DEPLOYMENT_TX.lower()):
        raise RuntimeError('Sourcify deployment differs from pinned evidence')
    receipt = retry(lambda: w3.eth.get_transaction_receipt(DEPLOYMENT_TX))
    if receipt['status'] != 1 or receipt['blockNumber'] != DEPLOYMENT_BLOCK:
        raise RuntimeError('Deployment transaction is not successful at the expected block')
    if (not retry(lambda: w3.eth.get_code(POOL, block_identifier=DEPLOYMENT_BLOCK))
            or retry(lambda: w3.eth.get_code(POOL, block_identifier=DEPLOYMENT_BLOCK - 1))):
        raise RuntimeError('Historical bytecode disagrees with deployment boundary')
    identity = pool_info(w3, POOL, block)
    check_snapshot(w3, block, head['hash'])
    result = {'status': 'verified_source_and_deployed_runtime_matched', 'chain_id': 1,
              'block': block, 'block_hash': Web3.to_hex(head['hash']),
              'pool': pool_evidence, 'liquidity_library': library_evidence,
              'storage_mappings': expected_slots, 'liquidity_event_abi_matched': True,
              'immutables_abi_matched': True, 'factory_registered': identity['factory_registered'],
              'deployment_block': DEPLOYMENT_BLOCK, 'deployment_transaction': DEPLOYMENT_TX,
              'compiler': pool['compilation']['compilerVersion'],
              'sdk': {'version': SDK_VERSION, 'commit': SDK_COMMIT},
              'scope': 'pool and linked liquidity library; lens behavior verified separately; not a security audit'}
    path = Path(__file__).parent / 'data' / f'source-proof-{block}.json'
    path.parent.mkdir(exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(result, indent=2), encoding='utf-8')
    temp.replace(path)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    try:
        run()
    except Exception as error:
        # Provider URLs and exception payloads can contain credentials.
        print(f'Source verification failed ({type(error).__name__}); no successful proof written')
        raise SystemExit(1) from None
