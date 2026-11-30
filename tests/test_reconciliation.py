"""Synthetic offline receipts only; none of these amounts are live wallet data."""

import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock, patch

from web3 import Web3

import reconciliation as rec


WALLET = Web3.to_checksum_address('0x' + '11' * 20)
OTHER = Web3.to_checksum_address('0x' + '22' * 20)
BLOCK = 100
HASH = Web3.keccak(text='synthetic canonical block')
TXHASH = Web3.keccak(text='synthetic transaction')
POOL_CODE = b'synthetic pool code'
LIBRARY_CODE = b'synthetic liquidity library code'
ADDER_CODE = b'synthetic official adder code'


class ReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.codec = Web3().codec
        for name, code in (('RUNTIME_CODE_HASH', POOL_CODE),
                           ('LIQUIDITY_LIBRARY_CODE_HASH', LIBRARY_CODE),
                           ('ADDER_CODE_HASH', ADDER_CODE)):
            test_patch = patch.object(rec, name, Web3.to_hex(Web3.keccak(code)))
            test_patch.start()
            self.addCleanup(test_patch.stop)

    def fixture(self, removed=False, native=False):
        kind = 'LiquidityRemoved' if removed else 'LiquidityAdded'
        sign = -1 if removed else 1
        scaled_usdc = 3_999_999_999_999 if removed else 3_000_000_000_001
        usdc = 3 if removed else 4
        rows = [{'event': kind, 'block': BLOCK, 'block_hash': Web3.to_hex(HASH),
                 'time_utc': '2023-11-14T22:13:20+00:00', 'tx_hash': Web3.to_hex(TXHASH),
                 'log_index': 4, 'row_index': 0, 'salt': str(2**79 + 7),
                 'bin': -3, 'shares_delta': str(sign * 10),
                 'delta0_scaled': str(sign * 1000),
                 'delta1_scaled': str(sign * scaled_usdc)}]
        salt = int(rows[0]['salt'])
        base_log = {'blockNumber': BLOCK, 'blockHash': HASH, 'transactionHash': TXHASH,
                    'removed': False}

        def log(address, topics, data, index):
            return {**base_log, 'address': address, 'topics': topics, 'data': data, 'logIndex': index}

        def transfer(token, sender, recipient, amount, index):
            return log(token, [rec.TRANSFER, self.codec.encode(['address'], [sender]),
                               self.codec.encode(['address'], [recipient])],
                       self.codec.encode(['uint256'], [amount]), index)

        pool_event = log(rec.POOL, [Web3.keccak(text=rec.EVENTS[kind]),
                                   self.codec.encode(['address'], [WALLET]),
                                   salt.to_bytes(32, 'big')],
                         self.codec.encode(['int256[]', '(int256,int256)[]', 'uint256[]'],
                                           [[-3], [(sign*1000, sign*scaled_usdc)], [10]]), 4)
        payer = rec.LIQUIDITY_ADDER if native else WALLET
        logs = [transfer(rec.WETH, rec.POOL if removed else payer,
                         WALLET if removed else rec.POOL, 1000, 2),
                transfer(rec.USDC, rec.POOL if removed else WALLET,
                         WALLET if removed else rec.POOL, usdc, 3), pool_event]
        if native:
            logs.insert(0, log(rec.WETH, [rec.DEPOSIT,
                               self.codec.encode(['address'], [rec.LIQUIDITY_ADDER])],
                               self.codec.encode(['uint256'], [1000]), 1))
        if removed:
            data = rec.REMOVE_SELECTOR + self.codec.encode(rec.REMOVE_TYPES,
                        [WALLET, salt, ([-3], [10]), b''])
        else:
            signature = 'addLiquidityWeighted(address,uint80,(int256[],uint256[]),uint256,uint256,(int16,uint104,int16,uint104),bytes)'
            selector = Web3.keccak(text=signature)[:4]
            types = rec.ADDER_FUNCTIONS[bytes(selector)][0]
            data = selector + self.codec.encode(types,
                    [rec.POOL, salt, ([-3], [8]), 1011, 5, (-20, 0, 19, 2**104-1), b''])
            if native:
                data = rec.MULTICALL + self.codec.encode(['bytes[]'], [[data, rec.REFUND]])
        tx = {'hash': TXHASH, 'blockNumber': BLOCK, 'blockHash': HASH, 'from': WALLET,
              'to': rec.POOL if removed else rec.LIQUIDITY_ADDER,
              'value': 1011 if native else 0, 'input': data, 'type': 2}
        receipt = {'transactionHash': TXHASH, 'blockNumber': BLOCK, 'blockHash': HASH,
                   'from': WALLET, 'status': 1, 'gasUsed': 100, 'effectiveGasPrice': 2,
                   'logs': logs}
        header = {'number': BLOCK, 'hash': HASH, 'timestamp': 1_700_000_000}
        full = {**header, 'transactions': [tx]}
        balances = {(WALLET.lower(), BLOCK-1): 1_000_000,
                    (WALLET.lower(), BLOCK): 998_800,
                    (rec.LIQUIDITY_ADDER.lower(), BLOCK-1): 0}
        codes = {rec.POOL.lower(): POOL_CODE,
                 rec.LIQUIDITY_LIBRARY.lower(): LIBRARY_CODE,
                 rec.LIQUIDITY_ADDER.lower(): ADDER_CODE}
        eth = SimpleNamespace(
            chain_id=1,
            get_transaction=Mock(return_value=tx), get_transaction_receipt=Mock(return_value=receipt),
            get_block=Mock(side_effect=lambda n, full_transactions=False: full if full_transactions else header),
            get_code=Mock(side_effect=lambda address, block_identifier: codes[address.lower()]),
            get_balance=Mock(side_effect=lambda address, block_identifier: balances[(address.lower(), block_identifier)]),
        )
        w3 = SimpleNamespace(codec=self.codec, eth=eth)
        info = {'token0': {'address': rec.WETH, 'symbol': 'WETH', 'scale': 1},
                'token1': {'address': rec.USDC, 'symbol': 'USDC', 'scale': 10**12}}
        return SimpleNamespace(w3=w3, rows=rows, info=info, tx=tx, receipt=receipt,
                               header=header, full=full, balances=balances, codes=codes)

    def run_case(self, case):
        return rec.reconcile_transactions(case.w3, rec.POOL, WALLET, case.rows, case.info, BLOCK)

    def test_native_deposit_matches_receipts_rounding_refund_and_wallet_balance(self):
        case = self.fixture(native=True)
        result, = self.run_case(case)
        self.assertEqual(result['token_flows'], {'WETH': 1000, 'USDC': 4})
        self.assertEqual(result['kind'], 'liquidity_add')
        self.assertEqual(result['gas_paid_wei'], 200)
        self.assertEqual(result['native_eth_wrapped_wei'], 1000)
        self.assertEqual(result['native_evidence']['refunded_wei'], 11)
        self.assertEqual(result['native_evidence']['wallet_native_decrease_wei'], 1200)
        self.assertIn('excludes approvals', result['gas_scope'])
        self.assertTrue(all(c.kwargs['block_identifier'] == BLOCK
                            for c in case.w3.eth.get_code.call_args_list))

    def test_direct_token_deposit_and_withdrawal_use_actual_source_rounding(self):
        deposit, = self.run_case(self.fixture())
        withdrawal, = self.run_case(self.fixture(removed=True))
        self.assertEqual(deposit['token_flows'], {'WETH': 1000, 'USDC': 4})
        self.assertEqual(withdrawal['token_flows'], {'WETH': -1000, 'USDC': -3})
        self.assertEqual(withdrawal['kind'], 'liquidity_remove')
        self.assertIsNone(withdrawal['native_evidence'])

    def test_receipt_cannot_be_replaced_with_fabricated_scaled_event_amount(self):
        case = self.fixture()
        case.rows[0]['delta0_scaled'] = 999
        with self.assertRaisesRegex(RuntimeError, 'actual receipt'):
            self.run_case(case)

    def test_actual_token_amount_must_match_source_ceil(self):
        case = self.fixture()
        case.receipt['logs'][1]['data'] = self.codec.encode(['uint256'], [3])
        with self.assertRaisesRegex(RuntimeError, 'source-rounded'):
            self.run_case(case)

    def test_withdrawal_must_reach_owner_and_deposit_must_be_owner_funded(self):
        for removed, topic_index in ((False, 1), (True, 2)):
            case = self.fixture(removed=removed)
            case.receipt['logs'][0]['topics'][topic_index] = self.codec.encode(['address'], [OTHER])
            with self.assertRaisesRegex(RuntimeError, 'payer|recipient|owner directly'):
                self.run_case(case)

    def test_native_refund_balance_mismatch_and_preexisting_adder_funds_fail(self):
        for balance_key, amount in (((WALLET.lower(), BLOCK), 998_799),
                                    ((rec.LIQUIDITY_ADDER.lower(), BLOCK-1), 1)):
            case = self.fixture(native=True)
            case.balances[balance_key] = amount
            with self.assertRaisesRegex(RuntimeError, 'Native wallet balance change'):
                self.run_case(case)

    def test_multiple_wallet_transactions_require_tracing(self):
        case = self.fixture(native=True)
        case.full['transactions'].append({**case.tx, 'hash': Web3.keccak(text='synthetic second tx')})
        with self.assertRaisesRegex(RuntimeError, 'transaction-level tracing'):
            self.run_case(case)

    def test_surplus_native_value_without_refund_fails(self):
        case = self.fixture(native=True)
        calls, = self.codec.decode(['bytes[]'], bytes(case.tx['input'][4:]))
        case.tx['input'] = calls[0]
        with self.assertRaisesRegex(RuntimeError, 'Native funding or refund'):
            self.run_case(case)

    def test_wrapped_amount_must_match_adder_transfer(self):
        case = self.fixture(native=True)
        case.receipt['logs'][0]['data'] = self.codec.encode(['uint256'], [999])
        with self.assertRaisesRegex(RuntimeError, 'Native wrapping does not match'):
            self.run_case(case)

    def test_canonical_receipt_and_every_log_provenance_are_required(self):
        changed = Web3.keccak(text='synthetic changed hash')
        for mutate in (lambda c: c.receipt.update(blockHash=changed),
                       lambda c: c.receipt['logs'][0].update(blockHash=changed)):
            case = self.fixture()
            mutate(case)
            with self.assertRaisesRegex(RuntimeError, 'canonical snapshot|provenance'):
                self.run_case(case)

    def test_sponsored_failed_or_unfinalized_transaction_is_rejected(self):
        for mutate in (lambda c: c.tx.update({'from': OTHER}),
                       lambda c: c.receipt.update(status=0),
                       lambda c: c.tx.update(type=4)):
            case = self.fixture()
            mutate(case)
            with self.assertRaisesRegex(RuntimeError, 'supported owner transaction'):
                self.run_case(case)
        case = self.fixture()
        with self.assertRaisesRegex(RuntimeError, 'unfinalized'):
            rec.reconcile_transactions(case.w3, rec.POOL, WALLET, case.rows, case.info, BLOCK-1)

    def test_changed_adder_runtime_fails_before_financial_results(self):
        case = self.fixture()
        case.codes[rec.LIQUIDITY_ADDER.lower()] = b'synthetic altered adder'
        with self.assertRaisesRegex(RuntimeError, 'runtime'):
            self.run_case(case)

    def test_swaps_and_multiple_liquidity_operations_are_not_guessed(self):
        case = self.fixture()
        case.tx['input'] = b'\x00\x00\x00\x00'
        with self.assertRaisesRegex(RuntimeError, 'Unsupported liquidity-adder'):
            self.run_case(case)
        case = self.fixture()
        case.rows.append({**deepcopy(case.rows[0]), 'event': 'LiquidityRemoved', 'log_index': 5})
        with self.assertRaisesRegex(RuntimeError, 'Mixed or multiple'):
            self.run_case(case)

    def test_noncanonical_owner_topic_and_bad_gas_are_rejected(self):
        case = self.fixture()
        topics = case.receipt['logs'][-1]['topics']
        topics[1] = b'\x01' + topics[1][1:]
        with self.assertRaisesRegex(RuntimeError, 'Noncanonical address'):
            self.run_case(case)
        case = self.fixture()
        case.receipt['effectiveGasPrice'] = 0
        with self.assertRaisesRegex(RuntimeError, 'actual liquidity transaction gas'):
            self.run_case(case)


if __name__ == '__main__':
    unittest.main()
