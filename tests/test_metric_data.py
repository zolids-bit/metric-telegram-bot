"""Offline ABI/storage fixtures. Every address and amount here is synthetic test data."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from web3 import Web3

from metric_data import (
    EVENTS, bin_slot, history, position_slot, positions, read_words,
)


WALLET = Web3.to_checksum_address('0x' + '11' * 20)
POOL = Web3.to_checksum_address('0x' + '22' * 20)
OTHER_WALLET = Web3.to_checksum_address('0x' + '33' * 20)
INFO = {
    'lowest_bin': -100,
    'highest_bin': 100,
    'token0': {'symbol': 'WETH', 'decimals': 18, 'scale': 1},
    'token1': {'symbol': 'USDC', 'decimals': 6, 'scale': 10 ** 12},
}


def make_web3():
    def block(number):
        return {
            'number': number,
            'timestamp': 1_700_000_000 + number,
            'hash': Web3.keccak(text=f'synthetic-block-{number}'),
        }
    return SimpleNamespace(
        codec=Web3().codec, keccak=Web3.keccak,
        eth=SimpleNamespace(get_block=Mock(side_effect=block)),
    )


def event_log(w3, kind='LiquidityAdded', salt=7, bins=(-4,),
              deltas=((30, 40),), shares=(20,), block=100, index=0,
              owner=WALLET):
    return {
        'address': POOL,
        'topics': [
            Web3.keccak(text=EVENTS[kind]),
            w3.codec.encode(['address'], [owner]),
            salt.to_bytes(32, 'big'),
        ],
        'data': w3.codec.encode(
            ['int256[]', '(int256,int256)[]', 'uint256[]'],
            [bins, deltas, shares],
        ),
        'blockNumber': block,
        'blockHash': Web3.keccak(text=f'synthetic-block-{block}'),
        'transactionHash': Web3.keccak(text=f'synthetic-tx-{block}-{index}'),
        'transactionIndex': 0,
        'logIndex': index,
        'removed': False,
    }


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.w3 = make_web3()

    def read(self, logs):
        with patch('metric_data.scan_logs', return_value=iter(logs)):
            return history(self.w3, POOL, WALLET, 90, 110, 10, INFO)

    def test_real_abi_addition_removal_and_chronological_order(self):
        added = event_log(
            self.w3, bins=(-4, 3), deltas=((30, 40), (5, 6)), shares=(20, 10),
        )
        removed = event_log(
            self.w3, 'LiquidityRemoved', deltas=((-8, -2),), shares=(5,), block=101,
        )
        rows = self.read([removed, added])
        self.assertEqual([(r['salt'], r['bin'], r['shares_delta']) for r in rows],
                         [(7, -4, 20), (7, 3, 10), (7, -4, -5)])
        self.assertEqual(rows[-1]['delta0_scaled'], -8)
        self.assertEqual(rows[-1]['delta1_scaled'], -2)
        self.assertEqual(rows[1]['row_index'], 1)
        self.assertEqual(rows[0]['tx_hash'], Web3.to_hex(added['transactionHash']))
        self.assertEqual(self.w3.eth.get_block.call_count, 2)

    def test_owner_filter_and_exact_scan_bounds(self):
        with patch('metric_data.scan_logs', return_value=iter([])) as scan:
            self.assertEqual(history(self.w3, POOL, WALLET, 90, 110, 10, INFO), [])
        args = scan.call_args.args
        self.assertEqual(args[1], POOL)
        self.assertEqual(args[2][1], '0x' + '00' * 12 + WALLET[2:].lower())
        self.assertEqual(set(args[2][0]), {Web3.to_hex(Web3.keccak(text=s))
                                        for s in EVENTS.values()})
        self.assertEqual(args[3:], (90, 110, 10))

    def test_rejects_mismatched_arrays(self):
        entry = event_log(self.w3, bins=(-4, 3), deltas=((1, 2),), shares=(20,))
        with self.assertRaisesRegex(RuntimeError, 'Mismatched event arrays'):
            self.read([entry])

    def test_rejects_wrong_owner(self):
        with self.assertRaisesRegex(RuntimeError, 'owner'):
            self.read([event_log(self.w3, owner=OTHER_WALLET)])

    def test_rejects_duplicate_logs(self):
        entry = event_log(self.w3)
        with self.assertRaisesRegex(RuntimeError, 'Duplicate log'):
            self.read([entry, entry])

    def test_rejects_removed_log_and_invalid_salt(self):
        entry = event_log(self.w3)
        entry['removed'] = True
        with self.assertRaisesRegex(RuntimeError, 'Unexpected liquidity log'):
            self.read([entry])
        with self.assertRaisesRegex(RuntimeError, 'Invalid position salt'):
            self.read([event_log(self.w3, salt=2 ** 80)])

    def test_rejects_out_of_bounds_bins_and_incorrect_delta_signs(self):
        fixtures = [
            event_log(self.w3, bins=(101,)),
            event_log(self.w3, deltas=((-1, 0),)),
            event_log(self.w3, 'LiquidityRemoved', deltas=((1, 0),)),
        ]
        for entry in fixtures:
            with self.subTest(entry=entry['topics'][0]):
                with self.assertRaisesRegex(RuntimeError, 'Unexpected event values'):
                    self.read([entry])


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.w3 = make_web3()

    def test_nonzero_salt_negative_bin_uses_padded_signed_abi_words(self):
        # Construct the Solidity abi.encode preimage independently of the ABI codec.
        salt, negative_bin = 2 ** 79 + 17, -4
        owner_word = bytes.fromhex(WALLET[2:]).rjust(32, b'\0')
        salt_word = salt.to_bytes(32, 'big')
        signed_bin_word = (2 ** 256 + negative_bin).to_bytes(32, 'big')
        key = Web3.keccak(owner_word + salt_word + signed_bin_word)
        expected = Web3.keccak(key + (6).to_bytes(32, 'big'))
        self.assertEqual(position_slot(self.w3, WALLET, salt, negative_bin), expected)
        self.assertNotEqual(position_slot(self.w3, WALLET, salt, negative_bin),
                            position_slot(self.w3, WALLET, 0, negative_bin))
        self.assertEqual(bin_slot(self.w3, negative_bin, 4),
                         Web3.keccak(signed_bin_word + (4).to_bytes(32, 'big')))

    def test_read_words_batches_at_pinned_block(self):
        slots = [n.to_bytes(32, 'big') for n in range(151)]
        def response(w3, pool, signature, types, args, outputs, block):
            self.assertEqual((pool, signature, types, outputs, block),
                             (POOL, 'extsload(bytes32[])', ['bytes32[]'], ['bytes32[]'], 42))
            return (args[0],)
        with patch('metric_data.call', side_effect=response) as call:
            self.assertEqual(read_words(self.w3, POOL, slots, 42), list(range(151)))
        self.assertEqual([len(c.args[4][0]) for c in call.call_args_list], [150, 1])

    def test_rejects_storage_response_with_wrong_length(self):
        with patch('metric_data.call', return_value=([],)):
            with self.assertRaisesRegex(RuntimeError, 'Storage read length mismatch'):
                read_words(self.w3, POOL, [bytes(32)], 42)


class PositionTests(unittest.TestCase):
    def setUp(self):
        self.w3 = make_web3()

    def test_reconciles_replay_and_floors_each_salt_before_token_conversion(self):
        events = [
            {'salt': 7, 'bin': -4, 'shares_delta': 3},
            {'salt': 7, 'bin': -4, 'shares_delta': -1},
            {'salt': 7, 'bin': 3, 'shares_delta': 2},
            {'salt': 9, 'bin': -4, 'shares_delta': 2},
        ]
        storage = {
            position_slot(self.w3, WALLET, 7, -4): 2,
            position_slot(self.w3, WALLET, 7, 3): 2,
            position_slot(self.w3, WALLET, 9, -4): 2,
            bin_slot(self.w3, -4, 4): 101 | (1_500_000_000_001 << 104),
            bin_slot(self.w3, -4, 5): 4,
            bin_slot(self.w3, 3, 4): 9 | (750_000_000_000 << 104),
            bin_slot(self.w3, 3, 5): 2,
        }
        def response(w3, pool, signature, types, args, outputs, block):
            self.assertEqual(block, 110)
            return ([storage[slot].to_bytes(32, 'big') for slot in args[0]],)
        with patch('metric_data.call', side_effect=response):
            rows, amounts = positions(self.w3, POOL, WALLET, events, INFO, 110)
        self.assertEqual([(r['salt'], r['bin'], r['shares']) for r in rows],
                         [(7, -4, 2), (7, 3, 2), (9, -4, 2)])
        self.assertEqual([r['claim0_scaled'] for r in rows], [50, 9, 50])
        self.assertEqual(amounts['WETH']['native_units'], '109')
        # Per-bin conversion would yield zero; global conversion would yield two.
        self.assertEqual(amounts['USDC'], {'native_units': '1', 'amount': '0.000001'})

    def test_no_history_fails_before_storage_reads(self):
        with patch('metric_data.read_words') as read:
            with self.assertRaisesRegex(RuntimeError, 'No direct-owner liquidity events'):
                positions(self.w3, POOL, WALLET, [], INFO, 110)
        read.assert_not_called()

    def test_rejects_replay_storage_mismatch(self):
        events = [{'salt': 7, 'bin': -4, 'shares_delta': 20}]
        with patch('metric_data.read_words', return_value=[19]):
            with self.assertRaisesRegex(RuntimeError, 'Event replay does not match'):
                positions(self.w3, POOL, WALLET, events, INFO, 110)

    def test_rejects_total_wallet_shares_exceeding_bin_supply(self):
        events = [{'salt': salt, 'bin': -4, 'shares_delta': 6} for salt in (7, 9)]
        with patch('metric_data.read_words', side_effect=[[6, 6], [100 | (100 << 104), 10]]):
            with self.assertRaisesRegex(RuntimeError, 'Wallet shares exceed bin total'):
                positions(self.w3, POOL, WALLET, events, INFO, 110)

    def test_closed_history_can_legitimately_reconcile_to_zero(self):
        events = [{'salt': 7, 'bin': -4, 'shares_delta': delta} for delta in (20, -20)]
        with patch('metric_data.read_words', side_effect=[[0], []]):
            rows, amounts = positions(self.w3, POOL, WALLET, events, INFO, 110)
        self.assertEqual(rows, [])
        self.assertTrue(all(a['native_units'] == '0' for a in amounts.values()))


if __name__ == '__main__':
    unittest.main()
