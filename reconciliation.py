"""Receipt-backed capital flows for the audited direct-owner Metric pool.

Supported paths are intentionally narrow: owner-funded official-adder deposits
and direct owner withdrawals. Unknown routers, mixed operations, swaps, sponsors
and unproven native refunds fail closed rather than producing PnL inputs.
"""

from collections import defaultdict
from datetime import datetime, timezone

from web3 import Web3

from blockchain import retry
from deployment import (POOL, RUNTIME_CODE_HASH, LIQUIDITY_LIBRARY,
                        LIQUIDITY_LIBRARY_CODE_HASH)
from metric_data import EVENTS


LIQUIDITY_ADDER = '0xfFc65b3bef0544B2dbFa40dEea02C61F60397958'
ADDER_CODE_HASH = '0xd27c6ec1e8dc018344417ce6859f3451001ffe33223c5fe88d3fe6303b541fef'
ADDER_SOURCE_URL = f'https://sourcify.dev/server/v2/contract/1/{LIQUIDITY_ADDER}?fields=all'
WETH = '0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2'
USDC = '0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48'
TRANSFER = Web3.keccak(text='Transfer(address,address,uint256)')
DEPOSIT = Web3.keccak(text='Deposit(address,uint256)')
WITHDRAWAL = Web3.keccak(text='Withdrawal(address,uint256)')
MULTICALL = Web3.keccak(text='multicall(bytes[])')[:4]
REFUND = Web3.keccak(text='refundETH()')[:4]
LIQUIDITY_DELTA = '(int256[],uint256[])'
BOUNDS = '(int16,uint104,int16,uint104)'
ADDER_FUNCTIONS = {}
for _function in ('addLiquidityWeighted', 'addLiquidityExactShares'):
    for _owner in (False, True):
        _types = ['address'] + (['address'] if _owner else []) + [
            'uint80', LIQUIDITY_DELTA, 'uint256', 'uint256', BOUNDS, 'bytes']
        _signature = f'{_function}({",".join(_types)})'
        ADDER_FUNCTIONS[bytes(Web3.keccak(text=_signature)[:4])] = (_types, _owner, _function)
REMOVE_TYPES = ['address', 'uint80', LIQUIDITY_DELTA, 'bytes']
REMOVE_SELECTOR = Web3.keccak(text=f'removeLiquidity({",".join(REMOVE_TYPES)})')[:4]


def _int(value):
    return int(value, 16) if isinstance(value, str) and value.startswith('0x') else int(value)


def _bytes(value):
    return bytes.fromhex(value[2:]) if isinstance(value, str) else bytes(value)


def _hex(value):
    return Web3.to_hex(_bytes(value)).lower()


def _address(topic):
    word = _bytes(topic)
    if len(word) != 32 or any(word[:12]):
        raise RuntimeError('Noncanonical address in receipt topic')
    return '0x' + word[-20:].hex()


def _runtime(w3, address, expected, block):
    code = retry(lambda: w3.eth.get_code(Web3.to_checksum_address(address), block_identifier=block))
    if Web3.to_hex(Web3.keccak(code)) != expected:
        raise RuntimeError('Historical contract runtime does not match verified source')


def _event_from_receipt(w3, log, wallet):
    topics = log['topics']
    signatures = {bytes(Web3.keccak(text=s)): name for name, s in EVENTS.items()}
    if len(topics) != 3 or _address(topics[1]) != wallet:
        raise RuntimeError('Unexpected receipt liquidity owner or topics')
    kind = signatures.get(_bytes(topics[0]))
    if kind is None:
        raise RuntimeError('Unexpected receipt liquidity signature')
    salt = int.from_bytes(_bytes(topics[2]), 'big')
    if salt >= 2**80:
        raise RuntimeError('Receipt position salt exceeds uint80')
    bins, deltas, shares = w3.codec.decode(
        ['int256[]', '(int256,int256)[]', 'uint256[]'], _bytes(log['data']))
    if not len(bins) == len(deltas) == len(shares):
        raise RuntimeError('Receipt liquidity array length mismatch')
    sign = 1 if kind == 'LiquidityAdded' else -1
    return [
        {'event': kind, 'log_index': _int(log['logIndex']), 'row_index': i,
         'salt': salt, 'bin': b, 'shares_delta': sign * s,
         'delta0_scaled': delta[0], 'delta1_scaled': delta[1]}
        for i, (b, delta, s) in enumerate(zip(bins, deltas, shares))
    ]


def _same_event(row):
    return (row['event'], *(_int(row[k]) for k in (
        'log_index', 'row_index', 'salt', 'bin', 'shares_delta',
        'delta0_scaled', 'delta1_scaled')))


def _decode_calldata(w3, tx, pool, wallet, rows, kind):
    data = _bytes(tx['input'])
    target = tx['to'].lower() if tx.get('to') else ''
    refund = False
    event_salt = _int(rows[0]['salt'])
    event_bins = [_int(row['bin']) for row in rows]
    if kind == 'LiquidityRemoved':
        if target != pool or data[:4] != REMOVE_SELECTOR or _int(tx['value']):
            raise RuntimeError('Unsupported withdrawal route or native value')
        owner, salt, delta, _ = w3.codec.decode(REMOVE_TYPES, data[4:])
        if (owner.lower() != wallet or salt != event_salt or list(delta[0]) != event_bins
                or list(delta[1]) != [-_int(row['shares_delta']) for row in rows]):
            raise RuntimeError('Withdrawal calldata disagrees with receipt events')
        return target, refund, 'removeLiquidity'
    if target != LIQUIDITY_ADDER.lower():
        raise RuntimeError('Unsupported deposit route; official liquidity adder required')
    if data[:4] == MULTICALL:
        calls, = w3.codec.decode(['bytes[]'], data[4:])
        if len(calls) != 2 or calls[1] != REFUND:
            raise RuntimeError('Unsupported liquidity multicall; only add followed by refund is supported')
        data, refund = calls[0], True
    specification = ADDER_FUNCTIONS.get(bytes(data[:4]))
    if specification is None:
        raise RuntimeError('Unsupported liquidity-adder function')
    types, explicit_owner, function = specification
    args = list(w3.codec.decode(types, data[4:]))
    calldata_pool = args.pop(0).lower()
    owner = args.pop(0).lower() if explicit_owner else wallet
    salt, delta, *_ = args
    if calldata_pool != pool or owner != wallet or salt != event_salt or list(delta[0]) != event_bins:
        raise RuntimeError('Deposit calldata disagrees with receipt owner, salt or bins')
    if function == 'addLiquidityExactShares' and list(delta[1]) != [_int(row['shares_delta']) for row in rows]:
        raise RuntimeError('Exact-share calldata disagrees with receipt shares')
    return target, refund, function


def _native_evidence(w3, tx, receipt, wallet, header, wrapped, gas, refund):
    value = _int(tx['value'])
    if value < wrapped or (value > wrapped and not refund):
        raise RuntimeError('Native funding or refund is not fully explained')
    if not value and not wrapped:
        return None
    number = _int(receipt['blockNumber'])
    # A receipt does not contain native transfers. Verify the block-wide ETH
    # change and require only this wallet transaction in that block.
    full = retry(lambda: w3.eth.get_block(number, full_transactions=True))
    if _bytes(full['hash']) != _bytes(header['hash']):
        raise RuntimeError('Native evidence block hash changed')
    sent = [t for t in full['transactions'] if t['from'].lower() == wallet]
    if len(sent) != 1 or _hex(sent[0]['hash']) != _hex(tx['hash']):
        raise RuntimeError('Native transaction needs transaction-level tracing; multiple wallet transactions in block')
    address = Web3.to_checksum_address(wallet)
    before = retry(lambda: w3.eth.get_balance(address, block_identifier=number - 1))
    after = retry(lambda: w3.eth.get_balance(address, block_identifier=number))
    adder_before = retry(lambda: w3.eth.get_balance(LIQUIDITY_ADDER, block_identifier=number - 1))
    if adder_before != 0 or before - after != wrapped + gas:
        raise RuntimeError('Native wallet balance change does not reconcile wrapping, refund and gas')
    return {'method': 'verified_adder_calldata_and_block_native_balance_change',
            'wallet_native_decrease_wei': before - after, 'wrapped_wei': wrapped,
            'refunded_wei': value - wrapped, 'wallet_transactions_in_block': 1,
            'adder_previous_block_native_balance_wei': 0}


def reconcile_transactions(w3, pool, wallet, events, info, block):
    """Return verified transaction flows; positive token native units are deposits.

    `gas_paid_wei` covers successful liquidity transactions discovered through
    the pool, and deliberately does not claim approval/failed transaction costs.
    Every unsupported or unreconciled transaction raises a controlled error.
    """
    pool, wallet = pool.lower(), wallet.lower()
    if pool != POOL.lower() or _int(w3.eth.chain_id) != 1:
        raise RuntimeError('Reconciliation supports only the audited Mainnet pool')
    tokens = {info[f'token{i}']['address'].lower(): (i, info[f'token{i}']) for i in (0, 1)}
    if set(tokens) != {WETH, USDC}:
        raise RuntimeError('Reconciliation requires canonical WETH and USDC')
    grouped = defaultdict(list)
    for row in events:
        grouped[row['tx_hash'].lower()].append(row)
    if not grouped:
        raise RuntimeError('No liquidity transactions to reconcile')
    results = []
    signatures = {bytes(Web3.keccak(text=s)) for s in EVENTS.values()}
    for txhash, rows in sorted(grouped.items(), key=lambda item: (
            _int(item[1][0]['block']), _int(item[1][0]['log_index']))):
        rows = sorted(rows, key=lambda row: (_int(row['log_index']), _int(row['row_index'])))
        if len({row['event'] for row in rows}) != 1 or len({_int(row['log_index']) for row in rows}) != 1:
            raise RuntimeError('Mixed or multiple liquidity operations require separate reconciliation')
        kind = rows[0]['event']
        if kind not in EVENTS:
            raise RuntimeError('Unknown liquidity event kind')
        tx = retry(lambda: w3.eth.get_transaction(txhash))
        receipt = retry(lambda: w3.eth.get_transaction_receipt(txhash))
        number = _int(receipt['blockNumber'])
        header = retry(lambda: w3.eth.get_block(number))
        if (number > block or _int(receipt['status']) != 1
                or _hex(tx['hash']) != txhash or _hex(receipt['transactionHash']) != txhash
                or tx['from'].lower() != wallet or receipt['from'].lower() != wallet
                or _int(tx.get('type', 0)) not in (0, 1, 2)):
            raise RuntimeError('Liquidity transaction is unsuccessful, unfinalized or not a supported owner transaction')
        if (_int(tx['blockNumber']) != number
                or _bytes(receipt['blockHash']) != _bytes(header['hash'])
                or _bytes(tx['blockHash']) != _bytes(header['hash'])
                or any(_int(row['block']) != number
                       or _hex(row['block_hash']) != _hex(header['hash']) for row in rows)):
            raise RuntimeError('Liquidity receipt does not match canonical snapshot history')
        _runtime(w3, pool, RUNTIME_CODE_HASH, number)
        _runtime(w3, LIQUIDITY_LIBRARY, LIQUIDITY_LIBRARY_CODE_HASH, number)
        received_rows, transfers, wraps = [], [], []
        for entry in receipt['logs']:
            if entry.get('removed', False) or not entry['topics']:
                raise RuntimeError('Malformed or removed receipt log')
            if (_int(entry['blockNumber']) != number
                    or _hex(entry['blockHash']) != _hex(header['hash'])
                    or _hex(entry['transactionHash']) != txhash):
                raise RuntimeError('Receipt log provenance disagrees with transaction')
            topic = _bytes(entry['topics'][0])
            address = entry['address'].lower()
            if topic in signatures:
                if address != pool:
                    raise RuntimeError('Other-pool liquidity in the same transaction is unsupported')
                received_rows.extend(_event_from_receipt(w3, entry, wallet))
            if address not in tokens:
                continue
            if topic == TRANSFER:
                if len(entry['topics']) != 3 or len(_bytes(entry['data'])) != 32:
                    raise RuntimeError('Malformed token Transfer event')
                transfers.append((address, _address(entry['topics'][1]), _address(entry['topics'][2]),
                                  int.from_bytes(_bytes(entry['data']), 'big')))
            elif address == WETH and topic in (DEPOSIT, WITHDRAWAL):
                if topic != DEPOSIT or len(entry['topics']) != 2 or len(_bytes(entry['data'])) != 32:
                    raise RuntimeError('Unsupported native unwrap or malformed wrapping event')
                wraps.append((_address(entry['topics'][1]), int.from_bytes(_bytes(entry['data']), 'big')))
        if sorted(map(_same_event, received_rows)) != sorted(map(_same_event, rows)):
            raise RuntimeError('Snapshot liquidity events disagree with the actual receipt')
        target, refund, function = _decode_calldata(w3, tx, pool, wallet, rows, kind)
        if kind == 'LiquidityAdded':
            _runtime(w3, LIQUIDITY_ADDER, ADDER_CODE_HASH, number)
        if kind == 'LiquidityRemoved' and wraps:
            raise RuntimeError('Unexpected native wrapping during direct withdrawal')
        wrapped = sum(amount for owner, amount in wraps)
        if any(owner != LIQUIDITY_ADDER.lower() for owner, _ in wraps):
            raise RuntimeError('Native wrapping belongs to an unsupported payer')
        received = defaultdict(int)
        for token, sender, recipient, amount in transfers:
            if kind == 'LiquidityAdded':
                allowed_sender = sender == wallet or (token == WETH and sender == LIQUIDITY_ADDER.lower())
                if recipient != pool or not allowed_sender:
                    raise RuntimeError('Token transfer path contains an unsupported swap, payer or recipient')
            elif sender != pool or recipient != wallet:
                raise RuntimeError('Withdrawal token transfer did not reach the owner directly')
            received[token] += amount
        wrapped_transferred = sum(amount for token, sender, _, amount in transfers
                                  if token == WETH and sender == LIQUIDITY_ADDER.lower())
        if wrapped_transferred != wrapped:
            raise RuntimeError('Native wrapping does not match pool WETH funding')
        sign = 1 if kind == 'LiquidityAdded' else -1
        flows = {}
        for token, (index, details) in tokens.items():
            scaled = sign * sum(_int(row[f'delta{index}_scaled']) for row in rows)
            if scaled < 0:
                raise RuntimeError('Unexpected signed liquidity reserve changes')
            scale = _int(details['scale'])
            expected = ((scaled + scale - 1) // scale if kind == 'LiquidityAdded' else scaled // scale)
            if received[token] != expected:
                raise RuntimeError('Actual pool token transfers disagree with source-rounded event amounts')
            flows[details['symbol']] = sign * received[token]
        gas_used, effective_price = _int(receipt['gasUsed']), _int(receipt['effectiveGasPrice'])
        if gas_used <= 0 or effective_price <= 0:
            raise RuntimeError('Missing actual liquidity transaction gas costs')
        gas = gas_used * effective_price
        native = _native_evidence(w3, tx, receipt, wallet, header, wrapped, gas, refund)
        results.append({
            'tx_hash': txhash, 'block': number, 'block_hash': _hex(header['hash']),
            'time_utc': datetime.fromtimestamp(_int(header['timestamp']), timezone.utc).isoformat(),
            'kind': 'liquidity_add' if kind == 'LiquidityAdded' else 'liquidity_remove',
            'token_flows': flows, 'gas_paid_wei': gas,
            'gas_scope': 'successful tracked liquidity transactions; excludes approvals and failed transactions',
            'native_eth_wrapped_wei': wrapped, 'native_evidence': native,
            'calldata_function': function, 'receipt_event_rows_matched': len(rows),
            'verified_contract_runtime': True, 'actual_token_transfers_matched': True,
            'liquidity_adder_source': ADDER_SOURCE_URL if target == LIQUIDITY_ADDER.lower() else None,
        })
    return results


def reconcile_history(w3, snapshot, checkpoint=None):
    """Convenience adapter for persisted exact-integer JSON position snapshots."""
    if snapshot.get('status') != 'direct_owner_share_replay_matched':
        raise RuntimeError('A successfully reconciled position snapshot is required')
    cached, pending = [], snapshot['event_bin_rows']
    if checkpoint is not None and _int(checkpoint['snapshot']['block']) <= _int(snapshot['block']):
        before = checkpoint['snapshot']
        if (before['pool'].lower() != snapshot['pool'].lower()
                or before['wallet'].lower() != snapshot['wallet'].lower()
                or before.get('status') != 'direct_owner_share_replay_matched'):
            raise RuntimeError('Saved receipt evidence belongs to another wallet or pool')
        old_rows, current_rows = defaultdict(list), defaultdict(list)
        for row in before['event_bin_rows']:
            old_rows[row['tx_hash'].lower()].append(row)
        for row in pending:
            current_rows[row['tx_hash'].lower()].append(row)
        flows = {flow['tx_hash'].lower(): flow for flow in checkpoint['accounting']['flow_valuations']}
        if len(flows) != len(checkpoint['accounting']['flow_valuations']) or set(flows) != set(old_rows):
            raise RuntimeError('Saved receipt evidence is incomplete or duplicated')
        for txhash, rows in old_rows.items():
            now = current_rows.get(txhash, [])
            if (sorted(map(_same_event, rows)) != sorted(map(_same_event, now))
                    or sorted((_int(r['block']), r['block_hash'], r['time_utc']) for r in rows)
                    != sorted((_int(r['block']), r['block_hash'], r['time_utc']) for r in now)):
                raise RuntimeError('Previously verified transaction history changed')
            flow = flows[txhash]
            if (flow.get('verified_contract_runtime') is not True
                    or flow.get('actual_token_transfers_matched') is not True
                    or _int(flow['block']) != _int(rows[0]['block'])
                    or flow['block_hash'] != rows[0]['block_hash']
                    or flow['time_utc'] != rows[0]['time_utc']
                    or flow['receipt_event_rows_matched'] != len(rows)):
                raise RuntimeError('Saved receipt evidence is not verified')
            cached.append(flow)
        pending = [row for row in pending if row['tx_hash'].lower() not in old_rows]
    fresh = (reconcile_transactions(w3, snapshot['pool'], snapshot['wallet'], pending,
                                   snapshot['pool_info'], _int(snapshot['block'])) if pending else [])
    if not cached and not fresh:
        raise RuntimeError('No liquidity transactions to reconcile')
    return sorted(cached + fresh, key=lambda row: (_int(row['block']), row['tx_hash']))
