from collections import defaultdict
from datetime import datetime, timezone
from web3 import Web3
from blockchain import call, retry, scan_logs
from arithmetic import replay, unpack_bin, claim_scaled, format_units
from deployment import (FACTORY, POOL, RUNTIME_CODE_HASH, SOURCE_URL,
                        LIQUIDITY_LIBRARY, LIQUIDITY_LIBRARY_CODE_HASH)

TOKENS = {'0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2': ('WETH',18),
          '0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48': ('USDC',6)}
IMM_TYPES = ['address'] * 3 + ['uint256'] * 5 + ['address','int256','int256'] + ['address'] * 7 + ['uint256'] * 6
EVENTS = {name: f'{name}(address,uint80,int256[],(int256,int256)[],uint256[])'
          for name in ('LiquidityAdded','LiquidityRemoved')}


def pool_info(w3, pool, block):
    if pool.lower() != POOL.lower():
        raise RuntimeError('Pool has no audited deployment evidence; validate its exact source and runtime first')
    code = retry(lambda: w3.eth.get_code(pool, block_identifier=block))
    if not code:
        raise RuntimeError('No bytecode at pool')
    code_hash = Web3.to_hex(w3.keccak(code))
    if code_hash != RUNTIME_CODE_HASH:
        raise RuntimeError('Pool runtime differs from the independently verified deployment')
    library_code = retry(lambda: w3.eth.get_code(LIQUIDITY_LIBRARY, block_identifier=block))
    if Web3.to_hex(w3.keccak(library_code)) != LIQUIDITY_LIBRARY_CODE_HASH:
        raise RuntimeError('Linked LiquidityLib runtime differs from the independently verified deployment')
    registered, = call(w3, Web3.to_checksum_address(FACTORY), 'isPool(address)',
                       ['address'], [pool], ['bool'], block)
    if not registered:
        raise RuntimeError('Pool is not registered by the official Metric factory')
    # Static tuple return encodes as its 24 individual words.
    imm = call(w3, pool, 'getImmutables()', [], [], IMM_TYPES, block)
    if imm[0].lower() != FACTORY or {imm[1].lower(),imm[2].lower()} != set(TOKENS):
        raise RuntimeError('Unexpected Metric factory or token pair')
    info = {'factory': imm[0], 'factory_registered': True,
            'lowest_bin': imm[9], 'highest_bin': imm[10],
            'runtime_code_hash': code_hash, 'runtime_matches_verified_source': True,
            'verified_source': SOURCE_URL,
            'liquidity_library': {'address': LIQUIDITY_LIBRARY,
                                  'runtime_code_hash': LIQUIDITY_LIBRARY_CODE_HASH,
                                  'runtime_matches_verified_source': True},
            'extensions': list(imm[11:18]),
            'extension_orders': dict(zip(('before_add', 'after_add', 'before_remove',
                                         'after_remove', 'before_swap', 'after_swap'), imm[18:24]))}
    if not -32768 <= imm[9] <= imm[10] <= 32767:
        raise RuntimeError('Unexpected bin bounds')
    for i in (0,1):
        address = Web3.to_checksum_address(imm[i+1])
        symbol, expected = TOKENS[address.lower()]
        decimals, = call(w3, address, 'decimals()', [], [], ['uint8'], block)
        scale = imm[i+3]
        if decimals != expected or scale != 10**(18-decimals):
            raise RuntimeError('Unexpected token precision')
        info[f'token{i}'] = {'address': address, 'symbol': symbol, 'decimals': decimals, 'scale': scale}
    return info


def history(w3, pool, wallet, start, end, chunk, info):
    topics = {bytes(w3.keccak(text=sig)): name for name,sig in EVENTS.items()}
    owner_topic = '0x' + wallet[2:].lower().zfill(64)
    logs = list(scan_logs(w3,pool,[[Web3.to_hex(x) for x in topics],owner_topic],start,end,chunk))
    logs.sort(key=lambda x: (x['blockNumber'],x['transactionIndex'],x['logIndex']))
    out, blocks, seen = [], {}, set()
    for entry in logs:
        if len(entry['topics']) != 3 or entry.get('removed',False):
            raise RuntimeError('Unexpected liquidity log')
        if entry['address'].lower() != pool.lower() or not start <= entry['blockNumber'] <= end:
            raise RuntimeError('Liquidity log outside requested pool or block range')
        if bytes(entry['topics'][0]) not in topics:
            raise RuntimeError('Unexpected liquidity event signature')
        if bytes(entry['topics'][1]).hex() != owner_topic[2:]:
            raise RuntimeError('Unexpected event owner')
        kind = topics[bytes(entry['topics'][0])]
        salt = int.from_bytes(entry['topics'][2], 'big')
        if salt >= 2**80:
            raise RuntimeError('Invalid position salt')
        bins, deltas, amounts = w3.codec.decode(['int256[]','(int256,int256)[]','uint256[]'],bytes(entry['data']))
        if not len(bins) == len(deltas) == len(amounts):
            raise RuntimeError('Mismatched event arrays')
        block = entry['blockNumber']
        txhash = Web3.to_hex(entry['transactionHash'])
        unique = (txhash, entry['logIndex'])
        if unique in seen:
            raise RuntimeError('Duplicate log')
        seen.add(unique)
        if block not in blocks:
            header = retry(lambda: w3.eth.get_block(block))
            blocks[block] = (header['hash'], datetime.fromtimestamp(header['timestamp'], timezone.utc).isoformat())
        block_hash, timestamp = blocks[block]
        if entry['blockHash'] != block_hash:
            raise RuntimeError('Liquidity event block hash disagrees with canonical block')
        sign = 1 if kind == 'LiquidityAdded' else -1
        for idx,(bin_id,(d0,d1),amount) in enumerate(zip(bins,deltas,amounts)):
            if not info['lowest_bin'] <= bin_id <= info['highest_bin'] or d0*sign < 0 or d1*sign < 0:
                raise RuntimeError('Unexpected event values')
            out.append({'event':kind,'block':block,'block_hash':Web3.to_hex(block_hash),
                        'time_utc':timestamp, 'tx_hash':txhash,
                        'log_index':entry['logIndex'],'row_index':idx,'salt':salt,'bin':bin_id,
                        'shares_delta':sign*amount,'delta0_scaled':d0,'delta1_scaled':d1})
    return out


def position_slot(w3, wallet, salt, bin_id):
    key = w3.keccak(w3.codec.encode(['address','uint80','int16'],[wallet,salt,bin_id]))
    return w3.keccak(w3.codec.encode(['bytes32','uint256'],[key,6]))


def bin_slot(w3, bin_id, mapping):
    return w3.keccak(w3.codec.encode(['int256','uint256'],[bin_id,mapping]))


def read_words(w3, pool, slots, block):
    words = []
    for start in range(0,len(slots),150):
        part = slots[start:start+150]
        result, = call(w3,pool,'extsload(bytes32[])',['bytes32[]'],[part],['bytes32[]'],block)
        if len(result) != len(part):
            raise RuntimeError('Storage read length mismatch')
        words.extend(int.from_bytes(x,'big') for x in result)
    return words


def positions(w3, pool, wallet, events, info, block):
    expected = replay(events)
    keys = sorted(expected)
    if not keys:
        raise RuntimeError('No direct-owner liquidity events; cannot establish wallet positions. Check history coverage and possible intermediary ownership.')
    shares = read_words(w3,pool,[position_slot(w3,wallet,s,b) for s,b in keys],block)
    if any(expected[k] != x for k,x in zip(keys,shares)):
        raise RuntimeError('Event replay does not match on-chain position shares')
    bins = sorted({b for (s,b),x in zip(keys,shares) if x})
    words = read_words(w3,pool,[slot for b in bins for slot in (bin_slot(w3,b,4),bin_slot(w3,b,5))],block)
    state = {b:(*unpack_bin(words[2*i]),words[2*i+1]) for i,b in enumerate(bins)}
    rows, per_salt, aggregate_shares = [], defaultdict(lambda:[0,0]), defaultdict(int)
    for (salt,b),share in zip(keys,shares):
        if not share:
            continue
        r0,r1,total = state[b]
        aggregate_shares[b] += share
        if aggregate_shares[b] > total:
            raise RuntimeError('Wallet shares exceed bin total')
        a0,a1 = claim_scaled(r0,share,total),claim_scaled(r1,share,total)
        per_salt[salt][0] += a0
        per_salt[salt][1] += a1
        rows.append({'salt':salt,'bin':b,'shares':share,'total_bin_shares':total,
                     'bin_reserve0_scaled':r0,'bin_reserve1_scaled':r1,'claim0_scaled':a0,'claim1_scaled':a1})
    # One full removal per salt: floor each bin share first, then aggregate and floor scale conversion.
    amounts = {}
    for i in (0,1):
        t = info[f'token{i}']
        raw = sum(a[i] // t['scale'] for a in per_salt.values())
        amounts[t['symbol']] = {'native_units':str(raw),'amount':format_units(raw,t['decimals'])}
    return rows, amounts
