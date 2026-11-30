"""USD marks from reconciled pool capital flows and source-stamped prices.

Only the audited direct-owner WETH/USDC pool is supported. This is not a tax
ledger or a decomposition of earned fees: swap effects and retained LP fees are
already reflected in the reserve claim. Failed or incomplete evidence raises.
"""

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
import re

from deployment import POOL
from pricing import TOKENS, PriceQuote, usd_value


GAS_SCOPE = 'successful tracked liquidity transactions; excludes approvals and failed transactions'
STATUS = 'receipt_reconciled_historical_price_marked'
HEX32 = re.compile(r'^0x[0-9a-fA-F]{64}$')
ADDRESS = re.compile(r'^0x[0-9a-fA-F]{40}$')
DECIMAL_INTEGER = re.compile(r'^-?(0|[1-9][0-9]*)$')


class AccountingError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(f'Accounting verification failed ({code})')


def _require(condition, code):
    if not condition:
        raise AccountingError(code)


def _integer(value, code):
    if type(value) is int:
        return value
    if isinstance(value, str) and DECIMAL_INTEGER.fullmatch(value):
        return int(value)
    raise AccountingError(code)


def _decimal(value, code):
    _require(isinstance(value, (str, Decimal, int)) and not isinstance(value, bool), code)
    try:
        result = Decimal(value)
    except InvalidOperation:
        raise AccountingError(code) from None
    _require(result.is_finite(), code)
    return result


def _timestamp(value):
    _require(isinstance(value, str), 'InvalidTimestamp')
    try:
        moment = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        raise AccountingError('InvalidTimestamp') from None
    _require(moment.tzinfo is not None, 'TimestampNeedsTimezone')
    return int(moment.astimezone(timezone.utc).timestamp())


def _hash(value, code):
    _require(isinstance(value, str) and HEX32.fullmatch(value) is not None, code)
    return value.lower()


def _address(value, code):
    _require(isinstance(value, str) and ADDRESS.fullmatch(value) is not None, code)
    return value.lower()


def _json_exact(value):
    if isinstance(value, dict):
        return {k: _json_exact(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_exact(v) for v in value]
    if type(value) is int and abs(value) > 2**53 - 1:
        return str(value)
    if isinstance(value, Decimal):
        return format(value, 'f')
    return value


def _snapshot_scope(snapshot):
    _require(isinstance(snapshot, dict)
             and snapshot.get('status') == 'direct_owner_share_replay_matched'
             and snapshot.get('chain_id') == 1, 'UnverifiedMainnetSnapshot')
    pool = _address(snapshot.get('pool'), 'InvalidPool')
    wallet = _address(snapshot.get('wallet'), 'InvalidWallet')
    _require(pool == POOL.lower(), 'UnsupportedPool')
    block = _integer(snapshot.get('block'), 'InvalidSnapshotBlock')
    _require(block >= 0, 'InvalidSnapshotBlock')
    _hash(snapshot.get('block_hash'), 'InvalidSnapshotHash')
    timestamp = _timestamp(snapshot.get('block_time_utc'))
    info = snapshot.get('pool_info')
    _require(isinstance(info, dict), 'MissingTokenIdentity')
    for index, (symbol, (address, decimals)) in enumerate(TOKENS.items()):
        token = info.get(f'token{index}')
        _require(isinstance(token, dict), 'MissingTokenIdentity')
        _require(_address(token.get('address'), 'InvalidTokenIdentity') == address
                 and token.get('symbol') == symbol
                 and type(token.get('decimals')) is int and token['decimals'] == decimals
                 and _integer(token.get('scale'), 'InvalidTokenScale') == 10**(18-decimals),
                 'UnexpectedTokenIdentity')
    return pool, wallet, block, timestamp


def _event_groups(snapshot):
    rows = snapshot.get('event_bin_rows')
    _require(isinstance(rows, list) and bool(rows), 'MissingSnapshotHistory')
    grouped = {}
    identities = set()
    for row in rows:
        _require(isinstance(row, dict), 'MalformedSnapshotEvent')
        txhash = _hash(row.get('tx_hash'), 'InvalidEventTransaction')
        row_identity = (txhash, _integer(row.get('log_index'), 'InvalidEventLogIndex'),
                        _integer(row.get('row_index'), 'InvalidEventRowIndex'))
        _require(row_identity not in identities, 'DuplicateSnapshotEventRow')
        identities.add(row_identity)
        grouped.setdefault(txhash, []).append(row)
    return grouped


def _flow_core(flow):
    """Stable ledger identity shared by current flows and saved valuations."""
    _require(isinstance(flow, dict), 'MalformedFlow')
    amounts = flow.get('token_flows')
    _require(isinstance(amounts, dict) and set(amounts) == set(TOKENS), 'UnexpectedFlowTokens')
    return (_hash(flow.get('tx_hash'), 'InvalidFlowTransaction'),
            _integer(flow.get('block'), 'InvalidFlowBlock'),
            _hash(flow.get('block_hash'), 'InvalidFlowBlockHash'),
            _timestamp(flow.get('time_utc')), flow.get('kind'),
            *(_integer(amounts[symbol], 'InvalidNativeFlow') for symbol in TOKENS),
            _integer(flow.get('gas_paid_wei'), 'InvalidGasAmount'))


def _validate_flows(snapshot, flows, block, snapshot_timestamp):
    expected = _event_groups(snapshot)
    _require(isinstance(flows, list) and bool(flows), 'MissingReceiptFlows')
    verified = {}
    for flow in flows:
        core = _flow_core(flow)
        txhash, number, block_hash, timestamp, kind, weth, usdc, gas = core
        _require(txhash in expected and txhash not in verified, 'FlowHistoryCoverageMismatch')
        _require(0 <= number <= block and timestamp <= snapshot_timestamp, 'FlowOutsideSnapshot')
        _require(flow.get('verified_contract_runtime') is True
                 and flow.get('actual_token_transfers_matched') is True,
                 'UnverifiedReceiptFlow')
        _require(gas > 0 and gas < 2**256, 'InvalidGasAmount')
        _require(all(abs(amount) < 2**256 for amount in (weth, usdc)), 'InvalidNativeFlow')
        _require((kind == 'liquidity_add' and weth >= 0 and usdc >= 0)
                 or (kind == 'liquidity_remove' and weth <= 0 and usdc <= 0),
                 'UnsupportedOrMixedFlow')
        rows = expected[txhash]
        event_name = 'LiquidityAdded' if kind == 'liquidity_add' else 'LiquidityRemoved'
        _require(all(row.get('event') == event_name
                     and _integer(row.get('block'), 'InvalidEventBlock') == number
                     and _hash(row.get('block_hash'), 'InvalidEventBlockHash') == block_hash
                     and _timestamp(row.get('time_utc')) == timestamp for row in rows),
                 'FlowEventProvenanceMismatch')
        _require(_integer(flow.get('receipt_event_rows_matched'), 'InvalidReceiptRowCount') == len(rows),
                 'ReceiptRowCoverageMismatch')
        verified[txhash] = core
    _require(set(verified) == set(expected), 'FlowHistoryCoverageMismatch')
    return verified


def _quotes(price_client, timestamp):
    prices = price_client.at(timestamp)  # PriceError must prevent any success result.
    _require(isinstance(prices, dict) and set(prices) == set(TOKENS), 'IncompletePriceSet')
    for symbol, (address, decimals) in TOKENS.items():
        quote = prices[symbol]
        _require(isinstance(quote, PriceQuote) and quote.symbol == symbol
                 and quote.address.lower() == address and quote.decimals == decimals
                 and quote.requested_timestamp == timestamp, 'PriceIdentityMismatch')
        _require(quote.usd.is_finite() and quote.usd > 0, 'InvalidPrice')
    return prices


def _token_amounts(snapshot):
    amounts = snapshot.get('estimated_full_removal_amounts')
    _require(isinstance(amounts, dict) and set(amounts) == set(TOKENS), 'MissingReserveAmounts')
    result = {}
    for symbol, (_, decimals) in TOKENS.items():
        amount = amounts[symbol]
        _require(isinstance(amount, dict), 'InvalidReserveAmount')
        raw = _integer(amount.get('native_units'), 'InvalidReserveNativeUnits')
        _require(0 <= raw < 2**256, 'InvalidReserveNativeUnits')
        exact = Decimal(raw).scaleb(-decimals)
        _require(_decimal(amount.get('amount'), 'InvalidReserveDecimalAmount') == exact,
                 'ReserveDecimalAmountMismatch')
        result[symbol] = {'native_units': str(raw), 'amount': format(exact, 'f')}
    return result


def _previous_scope(previous, snapshot, current_cores):
    _require(isinstance(previous, dict) and isinstance(previous.get('accounting'), dict)
             and isinstance(previous.get('snapshot'), dict), 'InvalidPreviousReport')
    before = previous['snapshot']
    prior_pool, prior_wallet, prior_block, prior_timestamp = _snapshot_scope(before)
    pool, wallet, block, timestamp = _snapshot_scope(snapshot)
    _require((pool, wallet) == (prior_pool, prior_wallet), 'PreviousReportScopeMismatch')
    _require(prior_block < block and prior_timestamp < timestamp, 'PreviousReportMustBeEarlier')
    accounting = previous['accounting']
    _require(accounting.get('status') == STATUS, 'UnverifiedPreviousAccounting')
    old_rows = accounting.get('flow_valuations')
    _require(isinstance(old_rows, list), 'MissingPreviousFlowLedger')
    old_cores = {}
    for row in old_rows:
        core = _flow_core(row)
        _require(core[0] not in old_cores, 'DuplicatePreviousFlowLedger')
        old_cores[core[0]] = core
    prior_history = _event_groups(before)
    _require(set(old_cores) == set(prior_history), 'PreviousFlowHistoryCoverageMismatch')
    prefix = {key: core for key, core in current_cores.items() if core[1] <= prior_block}
    _require(prefix == old_cores, 'HistoricalFlowLedgerChanged')
    for key, rows in prior_history.items():
        core = old_cores[key]
        _require(all(_integer(row.get('block'), 'InvalidPreviousEventBlock') == core[1]
                     and _hash(row.get('block_hash'), 'InvalidPreviousEventHash') == core[2]
                     and _timestamp(row.get('time_utc')) == core[3] for row in rows),
                 'PreviousEventLedgerMismatch')
    old_value = _decimal(accounting.get('liquidity_value_usd'), 'InvalidPreviousValue')
    _require(old_value >= 0, 'InvalidPreviousValue')
    return prior_block, prior_timestamp, old_value


def _money(value):
    return format(value, 'f')


def build_accounting(snapshot, flows, price_client, previous=None):
    """Value verified reserve claims and all receipt-backed capital flows.

    Positive native token flows are deposits; negative flows are withdrawals.
    Lifetime PnL = closing reserve value + withdrawals - deposits. Period PnL
    additionally subtracts the prior report's opening value. A first report has
    period=None, rather than claiming a zero daily return.
    """
    with localcontext() as context:
        context.prec = 110
        pool, wallet, block, timestamp = _snapshot_scope(snapshot)
        cores = _validate_flows(snapshot, flows, block, timestamp)
        previous_values = None if previous is None else _previous_scope(previous, snapshot, cores)
        amounts = _token_amounts(snapshot)
        current_prices = _quotes(price_client, timestamp)
        value = sum((usd_value(amounts[symbol]['native_units'], current_prices[symbol])
                     for symbol in TOKENS), Decimal(0))
        deposits, withdrawals, gas_total = Decimal(0), Decimal(0), Decimal(0)
        eth_deposited_wei, eth_weighted_price_sum = 0, Decimal(0)
        valuations = []
        for flow in sorted(flows, key=lambda row: (_integer(row['block'], 'InvalidFlowBlock'),
                                                   row['tx_hash'].lower())):
            quotes = _quotes(price_client, _timestamp(flow['time_utc']))
            token_values = {symbol: usd_value(flow['token_flows'][symbol], quotes[symbol])
                            for symbol in TOKENS}
            contribution = sum(token_values.values(), Decimal(0))
            gas = usd_value(flow['gas_paid_wei'], quotes['WETH'])
            deposits += max(contribution, Decimal(0))
            withdrawals += max(-contribution, Decimal(0))
            gas_total += gas
            eth_units = _integer(flow['token_flows']['WETH'], 'InvalidNativeFlow')
            if flow['kind'] == 'liquidity_add' and eth_units > 0:
                # Native units cancel in the ratio. Only positive ETH/WETH
                # liquidity deposits weight the historical ETH price; USDC,
                # withdrawals and gas do not change this lifetime statistic.
                eth_deposited_wei += eth_units
                eth_weighted_price_sum += Decimal(eth_units) * quotes['WETH'].usd
            valuations.append({**_json_exact(flow),
                               'token_flows': {symbol: str(_integer(flow['token_flows'][symbol],
                                                                   'InvalidNativeFlow')) for symbol in TOKENS},
                               'gas_paid_wei': str(_integer(flow['gas_paid_wei'], 'InvalidGasAmount')),
                               'prices': {symbol: quote.as_dict() for symbol, quote in quotes.items()},
                               'token_values_usd': {symbol: _money(amount) for symbol, amount in token_values.items()},
                               'contribution_usd': _money(contribution), 'gas_usd': _money(gas)})
        net = deposits - withdrawals
        pnl = value - net
        eth_investment_price = (None if eth_deposited_wei == 0 else
                                _money(eth_weighted_price_sum / Decimal(eth_deposited_wei)))
        period = None
        if previous_values is not None:
            prior_block, _, prior_value = previous_values
            later = [flow for flow in valuations if _integer(flow['block'], 'InvalidFlowBlock') > prior_block]
            period_deposits = sum((max(Decimal(flow['contribution_usd']), Decimal(0)) for flow in later), Decimal(0))
            period_withdrawals = sum((max(-Decimal(flow['contribution_usd']), Decimal(0)) for flow in later), Decimal(0))
            period_net = period_deposits - period_withdrawals
            period_gas = sum((Decimal(flow['gas_usd']) for flow in later), Decimal(0))
            period_pnl = value - prior_value - period_net
            period = {'from_block': prior_block, 'to_block': block,
                      'from_time_utc': previous['snapshot']['block_time_utc'],
                      'to_time_utc': snapshot['block_time_utc'],
                      'opening_value_usd': _money(prior_value), 'closing_value_usd': _money(value),
                      'deposits_usd': _money(period_deposits), 'withdrawals_usd': _money(period_withdrawals),
                      'net_contributions_usd': _money(period_net), 'pnl_before_gas_usd': _money(period_pnl),
                      'tracked_gas_usd': _money(period_gas),
                      'pnl_after_tracked_gas_usd': _money(period_pnl - period_gas)}
        return {'status': STATUS, 'chain_id': 1, 'pool': pool, 'wallet': wallet,
                'liquidity_value_usd': _money(value), 'deposits_usd': _money(deposits),
                'withdrawals_usd': _money(withdrawals), 'net_contributions_usd': _money(net),
                'pnl_before_gas_usd': _money(pnl), 'tracked_gas_usd': _money(gas_total),
                'pnl_after_tracked_gas_usd': _money(pnl - gas_total),
                'eth_weighted_average_investment_price_usd': eth_investment_price,
                'eth_investment_total_wei': str(eth_deposited_wei),
                'eth_investment_price_basis': 'lifetime ETH/WETH deposit-amount-weighted historical USD price; excludes USDC, withdrawals and gas; not acquisition cost basis',
                'token_amounts': amounts, 'prices': {symbol: quote.as_dict() for symbol, quote in current_prices.items()},
                'flow_valuations': valuations, 'period': period, 'gas_scope': GAS_SCOPE,
                'valuation_method': 'reserve claim at nearest historical USD observations; not an execution price',
                'scope': 'audited direct-owner pool only; retained LP fees included in reserve value; no separate earned-fee calculation'}
