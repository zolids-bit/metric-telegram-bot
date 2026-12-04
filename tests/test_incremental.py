"""Synthetic offline histories: cache correctness and avoided network calls."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock, patch
import unittest

from web3 import Web3

from deployment import DEPLOYMENT_BLOCK, POOL
from main import collect_snapshot
from pricing import PriceClient, PriceError
from reconciliation import reconcile_history
from test_pricing import payload, client_for, TIMESTAMP


WALLET = '0x' + '11' * 20
OLD = DEPLOYMENT_BLOCK + 10
NEW = OLD + 5
OLD_HASH = Web3.keccak(text='synthetic old block')
NEW_HASH = Web3.keccak(text='synthetic new block')


def event(number=OLD, identity=1):
    return {'event': 'LiquidityAdded', 'block': number,
            'block_hash': Web3.to_hex(OLD_HASH if number == OLD else NEW_HASH),
            'time_utc': '2026-01-01T00:00:00+00:00',
            'tx_hash': '0x' + f'{identity:064x}', 'log_index': 0,
            'row_index': 0, 'salt': 9, 'bin': -1, 'shares_delta': 10,
            'delta0_scaled': 20, 'delta1_scaled': 30}


def prior():
    row = event()
    flow = {'tx_hash': row['tx_hash'], 'block': OLD, 'block_hash': row['block_hash'],
            'time_utc': row['time_utc'], 'receipt_event_rows_matched': 1,
            'verified_contract_runtime': True, 'actual_token_transfers_matched': True}
    return {'snapshot': {'chain_id': 1, 'pool': POOL, 'wallet': WALLET, 'block': OLD,
                         'block_hash': Web3.to_hex(OLD_HASH), 'deployment_block': DEPLOYMENT_BLOCK,
                         'status': 'direct_owner_share_replay_matched', 'event_bin_rows': [row]},
            'accounting': {'flow_valuations': [flow]}}


class IncrementalHistoryTests(unittest.TestCase):
    def setUp(self):
        self.cfg = SimpleNamespace(rpc_url='https://example.invalid', pool=POOL, wallet=WALLET,
                                   deployment_block=None, chunk_size=5000)
        def header(number):
            return {'number': OLD if number == OLD else NEW,
                    'hash': OLD_HASH if number == OLD else NEW_HASH, 'timestamp': 1700000000}
        self.w3 = SimpleNamespace(to_hex=Web3.to_hex,
                                  eth=SimpleNamespace(get_block=Mock(side_effect=header),
                                                      get_code=Mock(return_value=b'')))

    def collect(self, checkpoint, new_events):
        with patch('main.pool_info', return_value={}), \
                patch('main.history', return_value=new_events) as history, \
                patch('main.positions', return_value=([], {})) as positions, \
                patch('main.connect') as connect:
            result = collect_snapshot(self.cfg, w3=self.w3, checkpoint=checkpoint)
        return result, history, positions, connect

    def test_scans_only_new_blocks_and_replays_complete_history_with_same_client(self):
        saved = prior()['snapshot']
        added = event(NEW, 2)
        result, history, positions, connect = self.collect(saved, [added])
        self.assertEqual(history.call_args.args[3:5], (OLD + 1, NEW))
        self.assertEqual(positions.call_args.args[3], [event(), added])
        self.assertEqual(result['event_bin_rows'], [event(), added])
        self.assertEqual(result['deployment_block'], DEPLOYMENT_BLOCK)
        connect.assert_not_called()
        self.w3.eth.get_code.assert_not_called()

    def test_no_new_activity_keeps_old_positions_instead_of_zero_history(self):
        result, _, positions, _ = self.collect(prior()['snapshot'], [])
        self.assertEqual(result['event_bin_rows'], [event()])
        self.assertEqual(positions.call_args.args[3], [event()])

    def test_json_large_integer_strings_are_restored_before_share_replay(self):
        saved = prior()['snapshot']
        for key in ('salt', 'shares_delta', 'delta0_scaled', 'delta1_scaled'):
            saved['event_bin_rows'][0][key] = str(2**80 + 17)
        _, _, positions, _ = self.collect(saved, [])
        row = positions.call_args.args[3][0]
        self.assertEqual(row['shares_delta'], 2**80 + 17)
        self.assertIsInstance(row['salt'], int)

    def test_foreign_checkpoint_fails_before_new_log_queries(self):
        for key, value in (('wallet', '0x' + '22' * 20), ('pool', '0x' + '33' * 20),
                           ('status', 'unverified'), ('deployment_block', OLD)):
            with self.subTest(key=key):
                saved = prior()['snapshot']; saved[key] = value
                with self.assertRaisesRegex(RuntimeError, 'Saved history'):
                    self.collect(saved, [])

    def test_changed_checkpoint_block_hash_stops_cache_reuse(self):
        saved = prior()['snapshot']; saved['block_hash'] = Web3.to_hex(NEW_HASH)
        with self.assertRaisesRegex(RuntimeError, 'Snapshot block changed'):
            self.collect(saved, [])


class CachedReceiptTests(unittest.TestCase):
    def current(self):
        return {**prior()['snapshot'], 'block': NEW, 'pool_info': {}}

    def test_unchanged_receipts_need_no_rpc_requests(self):
        w3 = Mock()
        saved = prior()
        with patch('reconciliation.reconcile_transactions') as reconcile:
            result = reconcile_history(w3, self.current(), saved)
        self.assertEqual(result, saved['accounting']['flow_valuations'])
        reconcile.assert_not_called()
        self.assertEqual(w3.mock_calls, [])

    def test_only_new_transaction_is_reconciled(self):
        current = self.current(); added = event(NEW, 2)
        current['event_bin_rows'] = current['event_bin_rows'] + [added]
        fresh = {'tx_hash': added['tx_hash'], 'block': NEW}
        with patch('reconciliation.reconcile_transactions', return_value=[fresh]) as reconcile:
            result = reconcile_history(Mock(), current, prior())
        self.assertEqual(reconcile.call_args.args[3], [added])
        self.assertEqual(len(result), 2)

    def test_changed_removed_or_unverified_cached_evidence_is_rejected(self):
        variants = []
        saved = prior(); saved['snapshot']['event_bin_rows'][0]['shares_delta'] += 1
        variants.append(saved)
        saved = prior(); saved['accounting']['flow_valuations'] = []
        variants.append(saved)
        saved = prior(); saved['accounting']['flow_valuations'][0]['actual_token_transfers_matched'] = False
        variants.append(saved)
        for saved in variants:
            with self.assertRaises(RuntimeError):
                reconcile_history(Mock(), self.current(), saved)


class SavedPriceTests(unittest.TestCase):
    def observations(self):
        original, _ = client_for(payload())
        return {symbol: quote.as_dict() for symbol, quote in original.at(TIMESTAMP).items()}

    def test_saved_historical_prices_reused_without_http_and_new_mark_still_fetched(self):
        saved = self.observations()
        client, session = client_for(payload())
        client.seed([{'prices': saved}])
        self.assertEqual(client.at(TIMESTAMP)['WETH'].as_dict(), saved['WETH'])
        session.get.assert_not_called()
        client.at(TIMESTAMP + 10)
        self.assertEqual(session.get.call_count, 1)

    def test_saved_quotes_still_require_identity_precision_freshness_and_source(self):
        for key, value in (('price_usd', 'NaN'), ('price_usd', 1658.6),
                           ('quote_timestamp', TIMESTAMP - 901), ('confidence', '0.1'),
                           ('source_url', 'https://example.invalid/fake'), ('address', WALLET)):
            with self.subTest(key=key):
                saved = self.observations(); saved['WETH'][key] = value
                client = PriceClient(session=Mock())
                with self.assertRaises(PriceError):
                    client.seed([{'prices': saved}])
                client.session.get.assert_not_called()


if __name__ == '__main__':
    unittest.main()
