"""Offline identity and snapshot checks. Bytecode and event amounts are synthetic.

Runtime pins are replaced with hashes of explicit test fixtures for control-flow
tests; these fixtures are never presented as deployed code or wallet balances.
"""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from web3 import Web3

import deployment
import metric_data
from main import check_snapshot, exact_json


POOL_CODE = b'synthetic pool runtime for offline tests'
LIBRARY_CODE = b'synthetic linked library runtime for offline tests'
OTHER_ADDRESS = Web3.to_checksum_address('0x' + '11' * 20)
WETH = Web3.to_checksum_address('0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2')
USDC = Web3.to_checksum_address('0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48')
ZERO_ADDRESS = '0x' + '00' * 20
BLOCK = 123


class PoolIdentityTests(unittest.TestCase):
    def setUp(self):
        self.immutables = [
            Web3.to_checksum_address(deployment.FACTORY), WETH, USDC,
            1, 10 ** 12, 1, 1, 1, ZERO_ADDRESS, -20, 19,
            *([ZERO_ADDRESS] * 7), *([0] * 6),
        ]
        self.registered = True
        self.decimals = {WETH.lower(): 18, USDC.lower(): 6}
        self.code = {
            deployment.POOL.lower(): POOL_CODE,
            deployment.LIQUIDITY_LIBRARY.lower(): LIBRARY_CODE,
        }
        self.w3 = SimpleNamespace(
            keccak=Web3.keccak,
            eth=SimpleNamespace(get_code=Mock(side_effect=self.get_code)),
        )
        for name, value in (
            ('RUNTIME_CODE_HASH', Web3.to_hex(Web3.keccak(POOL_CODE))),
            ('LIQUIDITY_LIBRARY_CODE_HASH', Web3.to_hex(Web3.keccak(LIBRARY_CODE))),
        ):
            patcher = patch.object(metric_data, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.call_patcher = patch('metric_data.call', side_effect=self.call)
        self.mock_call = self.call_patcher.start()
        self.addCleanup(self.call_patcher.stop)

    def get_code(self, address, block_identifier):
        self.assertEqual(block_identifier, BLOCK)
        return self.code.get(address.lower(), b'')

    def call(self, w3, address, signature, inputs, args, outputs, block):
        self.assertIs(w3, self.w3)
        self.assertEqual(block, BLOCK)
        if signature == 'isPool(address)':
            self.assertEqual(address.lower(), deployment.FACTORY)
            self.assertEqual((inputs, args, outputs),
                             (['address'], [deployment.POOL], ['bool']))
            return (self.registered,)
        if signature == 'getImmutables()':
            self.assertEqual(address, deployment.POOL)
            return tuple(self.immutables)
        if signature == 'decimals()':
            return (self.decimals[address.lower()],)
        raise AssertionError(f'Unexpected test call: {signature}')

    def read(self):
        return metric_data.pool_info(self.w3, deployment.POOL, BLOCK)

    def test_success_verifies_both_runtimes_factory_and_native_scales(self):
        info = self.read()
        self.assertTrue(info['factory_registered'])
        self.assertTrue(info['runtime_matches_verified_source'])
        self.assertEqual(info['verified_source'], deployment.SOURCE_URL)
        self.assertEqual((info['lowest_bin'], info['highest_bin']), (-20, 19))
        self.assertEqual(info['token0'], {
            'address': WETH, 'symbol': 'WETH', 'decimals': 18, 'scale': 1,
        })
        self.assertEqual(info['token1'], {
            'address': USDC, 'symbol': 'USDC', 'decimals': 6, 'scale': 10 ** 12,
        })
        self.assertEqual(info['extensions'], [ZERO_ADDRESS] * 7)
        self.assertEqual(info['extension_orders']['before_remove'], 0)
        self.assertEqual(info['liquidity_library'], {
            'address': deployment.LIQUIDITY_LIBRARY,
            'runtime_code_hash': Web3.to_hex(Web3.keccak(LIBRARY_CODE)),
            'runtime_matches_verified_source': True,
        })
        read_addresses = {c.args[0].lower() for c in self.w3.eth.get_code.call_args_list}
        self.assertIn(deployment.LIQUIDITY_LIBRARY.lower(), read_addresses)

    def test_unaudited_pool_fails_before_rpc(self):
        with self.assertRaisesRegex(RuntimeError, 'audited deployment evidence'):
            metric_data.pool_info(self.w3, OTHER_ADDRESS, BLOCK)
        self.w3.eth.get_code.assert_not_called()
        self.mock_call.assert_not_called()

    def test_missing_or_changed_pool_runtime_fails_before_factory(self):
        for code in (b'', b'synthetic altered pool runtime'):
            with self.subTest(code=code):
                self.code[deployment.POOL.lower()] = code
                with self.assertRaisesRegex(RuntimeError, 'bytecode|runtime'):
                    self.read()
        self.mock_call.assert_not_called()

    def test_missing_or_changed_linked_library_rejected(self):
        for code in (b'', b'synthetic altered linked-library runtime'):
            with self.subTest(code=code):
                self.code[deployment.LIQUIDITY_LIBRARY.lower()] = code
                with self.assertRaisesRegex(RuntimeError, 'LiquidityLib|[Ll]ibrary'):
                    self.read()

    def test_factory_membership_rejected_before_immutables(self):
        self.registered = False
        with self.assertRaisesRegex(RuntimeError, 'not registered'):
            self.read()
        self.assertEqual([c.args[2] for c in self.mock_call.call_args_list],
                         ['isPool(address)'])

    def test_spoofed_factory_or_wrong_token_pair_rejected(self):
        original = self.immutables.copy()
        for index, address in ((0, OTHER_ADDRESS), (1, OTHER_ADDRESS), (2, WETH)):
            with self.subTest(index=index):
                self.immutables = original.copy()
                self.immutables[index] = address
                with self.assertRaisesRegex(RuntimeError, 'factory or token pair'):
                    self.read()

    def test_signed_bin_bounds_rejected(self):
        for low, high in ((-32769, 0), (0, 32768), (20, 19)):
            with self.subTest(bounds=(low, high)):
                self.immutables[9:11] = [low, high]
                with self.assertRaisesRegex(RuntimeError, 'bin bounds'):
                    self.read()

    def test_wrong_token_decimals_and_scale_rejected(self):
        original = self.immutables.copy()
        for token, decimals, scale_index, scale in (
            (WETH, 17, 3, 1), (USDC, 18, 4, 10 ** 12),
            (WETH, 18, 3, 10), (USDC, 6, 4, 1),
        ):
            with self.subTest(token=token, decimals=decimals, scale=scale):
                self.immutables = original.copy()
                self.decimals = {WETH.lower(): 18, USDC.lower(): 6}
                self.decimals[token.lower()] = decimals
                self.immutables[scale_index] = scale
                with self.assertRaisesRegex(RuntimeError, 'token precision'):
                    self.read()


class SnapshotAndSerializationTests(unittest.TestCase):
    def test_snapshot_hash_mismatch_rejected(self):
        original = Web3.keccak(text='synthetic original block')
        changed = Web3.keccak(text='synthetic changed block')
        w3 = SimpleNamespace(eth=SimpleNamespace(get_block=Mock(return_value={'hash': changed})))
        with self.assertRaisesRegex(RuntimeError, 'Snapshot block changed'):
            check_snapshot(w3, BLOCK, original)
        w3.eth.get_block.assert_called_once_with(BLOCK)

    def test_snapshot_same_hash_accepted(self):
        block_hash = Web3.keccak(text='synthetic stable block')
        w3 = SimpleNamespace(eth=SimpleNamespace(get_block=Mock(return_value={'hash': block_hash})))
        check_snapshot(w3, BLOCK, block_hash)

    def test_large_signed_integers_remain_exact_after_json_round_trip(self):
        maximum_safe = 2 ** 53 - 1
        value = {
            'positive_scaled_delta': 2 ** 104 - 1,
            'negative_scaled_delta': -(2 ** 104 - 1),
            'nested': [{'shares': 2 ** 192 - 1}],
            'boundary': (maximum_safe, -maximum_safe, 2 ** 53, -(2 ** 53)),
            'confirmed': True, 'closed': False, 'optional': None,
        }
        converted = json.loads(json.dumps(exact_json(value)))
        self.assertEqual(converted['positive_scaled_delta'], str(2 ** 104 - 1))
        self.assertEqual(converted['negative_scaled_delta'], str(-(2 ** 104 - 1)))
        self.assertEqual(converted['nested'][0]['shares'], str(2 ** 192 - 1))
        self.assertEqual(converted['boundary'],
                         [maximum_safe, -maximum_safe, str(2 ** 53), str(-(2 ** 53))])
        self.assertIs(converted['confirmed'], True)
        self.assertIs(converted['closed'], False)
        self.assertIsNone(converted['optional'])
        self.assertIsInstance(value['nested'][0]['shares'], int)


class CanonicalHistoryTests(unittest.TestCase):
    def setUp(self):
        self.block_hash = Web3.keccak(text='synthetic canonical block')
        self.w3 = SimpleNamespace(
            codec=Web3().codec, keccak=Web3.keccak,
            eth=SimpleNamespace(get_block=Mock(return_value={
                'hash': self.block_hash, 'timestamp': 1_700_000_000,
            })),
        )
        self.entry = {
            'address': deployment.POOL,
            'topics': [
                Web3.keccak(text=metric_data.EVENTS['LiquidityAdded']),
                self.w3.codec.encode(['address'], [OTHER_ADDRESS]),
                (7).to_bytes(32, 'big'),
            ],
            'data': self.w3.codec.encode(
                ['int256[]', '(int256,int256)[]', 'uint256[]'],
                [[-4], [(30, 40)], [20]],
            ),
            'blockNumber': BLOCK, 'blockHash': self.block_hash,
            'transactionHash': Web3.keccak(text='synthetic transaction'),
            'transactionIndex': 0, 'logIndex': 0, 'removed': False,
        }

    def read(self, entry):
        with patch('metric_data.scan_logs', return_value=iter([entry])):
            return metric_data.history(
                self.w3, deployment.POOL, OTHER_ADDRESS, BLOCK-1, BLOCK+1, 2,
                {'lowest_bin': -20, 'highest_bin': 19},
            )

    def test_wrong_emitter_and_out_of_requested_range_rejected(self):
        for field, value in (('address', OTHER_ADDRESS),
                             ('blockNumber', BLOCK-2), ('blockNumber', BLOCK+2)):
            with self.subTest(field=field, value=value):
                entry = {**self.entry, field: value}
                with self.assertRaisesRegex(RuntimeError, 'outside requested pool or block range'):
                    self.read(entry)
        self.w3.eth.get_block.assert_not_called()

    def test_log_block_hash_mismatch_rejected(self):
        entry = {**self.entry, 'blockHash': Web3.keccak(text='synthetic orphaned block')}
        with self.assertRaisesRegex(RuntimeError, 'canonical block'):
            self.read(entry)

    def test_unknown_signature_and_noncanonical_owner_padding_rejected(self):
        topics = self.entry['topics'].copy()
        topics[0] = Web3.keccak(text='synthetic unrelated event')
        with self.assertRaisesRegex(RuntimeError, 'event signature'):
            self.read({**self.entry, 'topics': topics})
        topics = self.entry['topics'].copy()
        topics[1] = b'\x01' + topics[1][1:]
        with self.assertRaisesRegex(RuntimeError, 'event owner'):
            self.read({**self.entry, 'topics': topics})

    def test_valid_history_retains_canonical_block_hash(self):
        rows = self.read(self.entry)
        self.assertEqual(rows[0]['block_hash'], Web3.to_hex(self.block_hash))
        self.assertEqual((rows[0]['salt'], rows[0]['bin'], rows[0]['shares_delta']),
                         (7, -4, 20))


if __name__ == '__main__':
    unittest.main()
