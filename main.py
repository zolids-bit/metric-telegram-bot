import argparse
import json
import logging
from pathlib import Path
from datetime import datetime, timezone
from config import load_config
from blockchain import connect, retry
from metric_data import pool_info, history, positions
from deployment import DEPLOYMENT_BLOCK, DEPLOYMENT_TX, SDK_COMMIT, SDK_VERSION


def exact_json(value):
    """Keep large Ethereum integers exact for JavaScript/SDK consumers."""
    if isinstance(value, dict):
        return {k: exact_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [exact_json(v) for v in value]
    if type(value) is int and abs(value) > 2**53 - 1:
        return str(value)
    return value


def check_snapshot(w3, number, block_hash):
    if retry(lambda: w3.eth.get_block(number))['hash'] != block_hash:
        raise RuntimeError('Snapshot block changed during scan')


def collect_snapshot(cfg, requested_block=None, pool_only=False):
    """Collect a reconciled snapshot; callers decide whether/how to persist it."""
    w3 = connect(cfg.rpc_url)
    finalized = retry(lambda: w3.eth.get_block('finalized'))
    if requested_block is not None and not 0 <= requested_block <= finalized['number']:
        raise RuntimeError('Requested block must already be finalized')
    head = finalized if requested_block is None else retry(lambda: w3.eth.get_block(requested_block))
    block = head['number']
    info = pool_info(w3,cfg.pool,block)
    base = {'chain_id':1,'pool':cfg.pool,'wallet':cfg.wallet,'block':block,
            'block_hash':w3.to_hex(head['hash']), 'block_time_utc':datetime.fromtimestamp(head['timestamp'],timezone.utc).isoformat(),
            'pool_info':info}
    logging.info('Pinned snapshot to finalized block %s', block)
    if pool_only:
        check_snapshot(w3, block, head['hash'])
        return base
    start = cfg.deployment_block
    if start is None:
        start = DEPLOYMENT_BLOCK
    if start != DEPLOYMENT_BLOCK:
        raise RuntimeError('Configured deployment block disagrees with verified deployment evidence')
    if start > block or not retry(lambda: w3.eth.get_code(cfg.pool,block_identifier=start)):
        raise RuntimeError('Invalid deployment block')
    if start and retry(lambda: w3.eth.get_code(cfg.pool,block_identifier=start-1)):
        raise RuntimeError('Configured start is after deployment; history incomplete')
    logging.info('Scanning liquidity logs from deployment block %s',start)
    events = history(w3,cfg.pool,cfg.wallet,start,block,cfg.chunk_size,info)
    bins, amounts = positions(w3,cfg.pool,cfg.wallet,events,info,block)
    check_snapshot(w3, block, head['hash'])
    return {**base,'deployment_block':start,'status':'direct_owner_share_replay_matched',
              'event_bin_rows':events,'active_bins':bins,'estimated_full_removal_amounts':amounts,
              'deployment_transaction':DEPLOYMENT_TX,
              'official_sdk_reference':{'version':SDK_VERSION,'commit':SDK_COMMIT},
              'sdk_crosscheck':'pending; run sdk-proof/verify.mjs against this snapshot',
              'scope':'direct owner only; not USD accounting or proof of beneficial ownership'}


def save_snapshot(result):
    path = Path(__file__).parent/'data'/f"position-{result['pool'].lower()}-{result['wallet'].lower()}-{result['block']}.json"
    path.parent.mkdir(exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(exact_json(result),indent=2),encoding='utf-8')
    temp.replace(path)
    return path


def run():
    parser = argparse.ArgumentParser()
    parser.add_argument('--pool-only', action='store_true', help='Verify RPC and pool identity without scanning history')
    parser.add_argument('--block', type=int, help='Read a specific already-finalized block for provider cross-checks')
    args = parser.parse_args()
    result = collect_snapshot(load_config(), args.block, args.pool_only)
    if args.pool_only:
        print(json.dumps(exact_json(result), indent=2), flush=True)
        return
    path = save_snapshot(result)
    print(json.dumps({'block':result['block'], 'block_hash':result['block_hash'],
                      'event_bin_rows':len(result['event_bin_rows']),
                      'active_position_bins':len(result['active_bins']),
                      'estimated_full_removal_amounts':result['estimated_full_removal_amounts'],
                      'saved':str(path)},indent=2))

if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO,format='%(levelname)s %(message)s')
    try:
        run()
    except (RuntimeError, ValueError, KeyError) as e:
        # Only print controlled RuntimeErrors; config/decode exceptions may carry URLs.
        logging.error('%s',str(e) if isinstance(e,RuntimeError) else f'{type(e).__name__}: check configuration or ABI')
        raise SystemExit(1) from None
    except Exception as e:
        logging.error('Diagnostic failed (%s); no successful result reported',type(e).__name__)
        raise SystemExit(1) from None
