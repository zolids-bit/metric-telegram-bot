"""Synthetic receipt and price fixtures; no live wallet report is generated."""

from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal, localcontext
import json
import unittest

from accounting import AccountingError, build_accounting
from deployment import POOL
from pricing import TOKENS, PriceError, PriceQuote


OWNER = '0x' + '11' * 20
ZERO_HASH = '0x' + '00' * 32
T0 = 1_700_000_000


def utc(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def hash_for(number):
    return '0x' + format(number, '064x')


def flow(number, kind='liquidity_add', weth=10**18, usdc=100 * 10**6, gas=10**15):
    return {'tx_hash': hash_for(number), 'block': number, 'block_hash': hash_for(number + 1000),
            'time_utc': utc(T0 + number), 'kind': kind,
            'token_flows': {'WETH': weth, 'USDC': usdc}, 'gas_paid_wei': gas,
            'verified_contract_runtime': True, 'actual_token_transfers_matched': True,
            'receipt_event_rows_matched': 1}


def snapshot(flows, block=100, weth=2 * 10**18, usdc=200 * 10**6):
    return {'chain_id': 1, 'pool': POOL, 'wallet': OWNER, 'block': block,
            'block_hash': hash_for(block + 1000), 'block_time_utc': utc(T0 + block),
            'status': 'direct_owner_share_replay_matched',
            'pool_info': {f'token{i}': {'address': address, 'symbol': symbol,
                                      'decimals': decimals, 'scale': 10**(18-decimals)}
                          for i, (symbol, (address, decimals)) in enumerate(TOKENS.items())},
            'event_bin_rows': [{'event': 'LiquidityAdded' if f['kind'] == 'liquidity_add' else 'LiquidityRemoved',
                                'tx_hash': f['tx_hash'], 'block': f['block'], 'block_hash': f['block_hash'],
                                'time_utc': f['time_utc'], 'log_index': 0, 'row_index': 0}
                               for f in flows],
            'estimated_full_removal_amounts': {
                'WETH': {'native_units': str(weth), 'amount': format(Decimal(weth).scaleb(-18), 'f')},
                'USDC': {'native_units': str(usdc), 'amount': format(Decimal(usdc).scaleb(-6), 'f')},
            }}


class Prices:
    def __init__(self, weth='1000', usdc='0.99'):
        self.weth, self.usdc = Decimal(weth), Decimal(usdc)

    def at(self, timestamp):
        return {symbol: PriceQuote(symbol, address, decimals,
                                   self.weth if symbol == 'WETH' else self.usdc,
                                   timestamp, timestamp - 1, Decimal('0.99'),
                                   'https://example.invalid/synthetic-price')
                for symbol, (address, decimals) in TOKENS.items()}


class AccountingTests(unittest.TestCase):
    def test_lifetime_pnl_uses_reconciled_flows_observed_usdc_price_and_tracked_gas(self):
        flows = [flow(10), flow(20, 'liquidity_remove', -10**17, -10 * 10**6)]
        result = build_accounting(snapshot(flows), flows, Prices())
        self.assertEqual(Decimal(result['liquidity_value_usd']), Decimal('2198'))
        self.assertEqual(Decimal(result['deposits_usd']), Decimal('1099'))
        self.assertEqual(Decimal(result['withdrawals_usd']), Decimal('109.9'))
        self.assertEqual(Decimal(result['net_contributions_usd']), Decimal('989.1'))
        self.assertEqual(Decimal(result['pnl_before_gas_usd']), Decimal('1208.9'))
        self.assertEqual(Decimal(result['tracked_gas_usd']), Decimal('2'))
        self.assertEqual(Decimal(result['pnl_after_tracked_gas_usd']), Decimal('1206.9'))
        self.assertIsNone(result['period'])
        self.assertIn('excludes approvals and failed', result['gas_scope'])
        self.assertIsInstance(result['flow_valuations'][0]['token_flows']['WETH'], str)
        json.dumps(result)

    def test_period_adjusts_for_new_deposits_and_withdrawals_instead_of_claiming_balance_growth(self):
        old_flows = [flow(10)]
        old_snapshot = snapshot(old_flows, block=40, weth=10**18, usdc=100 * 10**6)
        old_accounting = build_accounting(old_snapshot, old_flows, Prices())
        flows = old_flows + [flow(50, weth=10**18, usdc=0),
                            flow(60, 'liquidity_remove', -10**17, -10 * 10**6)]
        result = build_accounting(snapshot(flows), flows, Prices(),
                                  {'snapshot': old_snapshot, 'accounting': old_accounting})
        period = result['period']
        self.assertEqual(Decimal(period['opening_value_usd']), Decimal('1099'))
        self.assertEqual(Decimal(period['net_contributions_usd']), Decimal('890.1'))
        self.assertEqual(Decimal(period['pnl_before_gas_usd']), Decimal('208.9'))
        self.assertEqual(Decimal(period['tracked_gas_usd']), Decimal('2'))
        self.assertEqual(Decimal(period['pnl_after_tracked_gas_usd']), Decimal('206.9'))

    def test_no_new_flows_period_uses_only_value_change_and_no_new_gas(self):
        flows = [flow(10)]
        before = snapshot(flows, block=40)
        old = build_accounting(before, flows, Prices())
        result = build_accounting(snapshot(flows), flows, Prices(weth='1001'),
                                  {'snapshot': before, 'accounting': old})
        self.assertEqual(Decimal(result['period']['pnl_before_gas_usd']), Decimal('2'))
        self.assertEqual(Decimal(result['period']['tracked_gas_usd']), 0)

    def test_missing_duplicate_or_foreign_transaction_never_produces_pnl(self):
        flows = [flow(10), flow(20)]
        current = snapshot(flows)
        for wrong in ([flows[0]], flows + [flows[0]], flows + [flow(30)]):
            with self.subTest(wrong=wrong):
                with self.assertRaisesRegex(AccountingError, 'CoverageMismatch'):
                    build_accounting(current, wrong, Prices())

    def test_changed_previous_flow_ledger_fails_before_prices(self):
        flows = [flow(10)]
        before = snapshot(flows, block=40)
        old = build_accounting(before, flows, Prices())
        old['flow_valuations'][0]['token_flows']['WETH'] = '999'
        with self.assertRaisesRegex(AccountingError, 'HistoricalFlowLedgerChanged'):
            build_accounting(snapshot(flows), flows, Prices(), {'snapshot': before, 'accounting': old})

    def test_missing_previous_flow_ledger_and_other_wallet_or_newer_baseline_fail(self):
        flows = [flow(10)]
        before = snapshot(flows, block=40)
        old = build_accounting(before, flows, Prices())
        variants = []
        wrong = {'snapshot': deepcopy(before), 'accounting': deepcopy(old)}
        wrong['accounting']['flow_valuations'] = []
        variants.append(wrong)
        wrong = {'snapshot': deepcopy(before), 'accounting': deepcopy(old)}
        wrong['snapshot']['wallet'] = '0x' + '22' * 20
        variants.append(wrong)
        variants.append({'snapshot': snapshot(flows), 'accounting': old})
        for previous in variants:
            with self.assertRaises(AccountingError):
                build_accounting(snapshot(flows), flows, Prices(), previous)

    def test_unverified_or_mixed_or_out_of_scope_flow_fails(self):
        original = flow(10)
        current = snapshot([original])
        for field, value in [('actual_token_transfers_matched', False), ('verified_contract_runtime', False),
                             ('gas_paid_wei', 0), ('block_hash', ZERO_HASH),
                             ('time_utc', utc(T0 + 200)), ('kind', 'swap'),
                             ('token_flows', {'WETH': -1, 'USDC': 1}),
                             ('receipt_event_rows_matched', 2)]:
            wrong = {**original, field: value}
            with self.subTest(field=field):
                with self.assertRaises(AccountingError):
                    build_accounting(current, [wrong], Prices())

    def test_snapshot_chain_pool_token_identity_and_native_amount_consistency_fail(self):
        flows = [flow(10)]
        original = snapshot(flows)
        variants = []
        for field, value in [('chain_id', 2), ('status', 'pending'), ('pool', OWNER)]:
            variants.append({**original, field: value})
        wrong = deepcopy(original)
        wrong['pool_info']['token1']['decimals'] = 18
        variants.append(wrong)
        wrong = deepcopy(original)
        wrong['estimated_full_removal_amounts']['WETH']['amount'] = '999'
        variants.append(wrong)
        for current in variants:
            with self.assertRaises(AccountingError):
                build_accounting(current, flows, Prices())

    def test_historical_price_failure_prevents_any_result(self):
        class FailingPrices:
            def at(self, timestamp):
                raise PriceError('SyntheticMissingHistoricalQuote')
        flows = [flow(10)]
        with self.assertRaises(PriceError):
            build_accounting(snapshot(flows), flows, FailingPrices())

    def test_distinct_transaction_and_current_prices_are_used(self):
        class ChangingPrices(Prices):
            def at(self, timestamp):
                return Prices(weth='1000' if timestamp == T0 + 10 else '2000').at(timestamp)
        flows = [flow(10)]
        result = build_accounting(snapshot(flows), flows, ChangingPrices())
        self.assertEqual(Decimal(result['deposits_usd']), Decimal('1099'))
        self.assertEqual(Decimal(result['liquidity_value_usd']), Decimal('4198'))
        self.assertEqual(Decimal(result['tracked_gas_usd']), Decimal('1'))

    def test_more_than_default_decimal_precision_is_preserved_in_aggregation(self):
        flows = [flow(10, weth=1, usdc=0, gas=1)]
        current = snapshot(flows, weth=123456789012345678901234567890, usdc=0)
        # Fixture construction above uses the process default Decimal precision;
        # supply the exact string explicitly to test the production context.
        current['estimated_full_removal_amounts']['WETH']['amount'] = '123456789012.345678901234567890'
        price = '1234.5678901234567890123456789'
        result = build_accounting(current, flows, Prices(weth=price))
        with localcontext() as ctx:
            ctx.prec = 110
            expected = Decimal('123456789012.345678901234567890') * Decimal(price)
            deposit = Decimal('0.000000000000000001') * Decimal(price)
            pnl = expected - deposit
        self.assertEqual(Decimal(result['liquidity_value_usd']), expected)
        self.assertEqual(Decimal(result['pnl_before_gas_usd']), pnl)

    def test_eth_investment_price_is_weighted_by_deposited_eth_not_deposit_count(self):
        class InvestmentPrices(Prices):
            def at(self, timestamp):
                prices = {T0 + 10: '1000', T0 + 20: '2000'}
                return Prices(weth=prices.get(timestamp, '5000')).at(timestamp)
        flows = [flow(10, weth=10**18), flow(20, weth=3 * 10**18)]
        result = build_accounting(snapshot(flows), flows, InvestmentPrices())
        self.assertEqual(Decimal(result['eth_weighted_average_investment_price_usd']),
                         Decimal('1750'))
        self.assertNotEqual(Decimal(result['eth_weighted_average_investment_price_usd']),
                            Decimal('1500'))

    def test_eth_investment_price_retains_gross_history_excluding_withdrawals_usdc_and_gas(self):
        class InvestmentPrices(Prices):
            def at(self, timestamp):
                prices = {T0 + 10: '1000', T0 + 20: '2000'}
                return Prices(weth=prices.get(timestamp, '9000'), usdc='0.97').at(timestamp)
        flows = [
            flow(10, weth=10**18, usdc=10**6, gas=10**16),
            # Removing the first allocation does not reset a lifetime gross-deposit mark.
            flow(15, 'liquidity_remove', weth=-10**18, usdc=-10**6, gas=10**17),
            flow(20, weth=3 * 10**18, usdc=900 * 10**6, gas=10**18),
            flow(30, weth=0, usdc=9999 * 10**6, gas=10**19),
        ]
        result = build_accounting(snapshot(flows), flows, InvestmentPrices())
        self.assertEqual(Decimal(result['eth_weighted_average_investment_price_usd']),
                         Decimal('1750'))

    def test_no_positive_eth_deposit_has_no_invented_average_investment_price(self):
        flows = [flow(10, weth=0, usdc=100 * 10**6)]
        result = build_accounting(snapshot(flows, weth=0), flows, Prices())
        self.assertIsNone(result['eth_weighted_average_investment_price_usd'])

    def test_eth_investment_price_keeps_decimal_precision_and_serializes_exactly(self):
        first = '1234.56789012345678901234567890123'
        second = '2345.67890123456789012345678901234'
        class PrecisePrices(Prices):
            def at(self, timestamp):
                return Prices(weth=first if timestamp == T0 + 10 else second).at(timestamp)
        flows = [flow(10, weth=1, usdc=0), flow(20, weth=2, usdc=0)]
        result = build_accounting(snapshot(flows, weth=3, usdc=0), flows, PrecisePrices())
        with localcontext() as ctx:
            ctx.prec = 110
            expected = (Decimal(first) + 2 * Decimal(second)) / 3
        value = result['eth_weighted_average_investment_price_usd']
        self.assertIsInstance(value, str)
        self.assertEqual(Decimal(value), expected)
        self.assertEqual(json.loads(json.dumps(result))['eth_weighted_average_investment_price_usd'],
                         value)


if __name__ == '__main__':
    unittest.main()
