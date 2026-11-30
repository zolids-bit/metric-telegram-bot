"""Offline RPC failure and history-window tests; no network requests occur."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from requests.exceptions import RequestException
from web3 import Web3

from blockchain import call, discover_deployment, retry, scan_logs


class RetryTests(unittest.TestCase):
    @patch('blockchain.time.sleep')
    def test_recovers_transient_failure(self, sleep):
        operation = Mock(side_effect=[TimeoutError('synthetic timeout'), 'ok'])
        self.assertEqual(retry(operation), 'ok')
        self.assertEqual(operation.call_count, 2)
        sleep.assert_called_once_with(1)

    @patch('blockchain.time.sleep')
    def test_exhaustion_does_not_expose_request_secrets(self, sleep):
        operation = Mock(side_effect=RequestException('https://example.invalid/SECRET_TEST_KEY'))
        with self.assertRaises(RuntimeError) as error:
            retry(operation, attempts=2)
        self.assertEqual(str(error.exception), 'RPC operation failed (RequestException)')
        self.assertNotIn('SECRET_TEST_KEY', str(error.exception))


class ScanTests(unittest.TestCase):
    @patch('blockchain.time.sleep')
    def test_shrinks_failed_ranges_and_covers_every_block_once(self, sleep):
        requested = []
        successful = []
        def get_logs(query):
            first, last = query['fromBlock'], query['toBlock']
            requested.append((first, last))
            self.assertEqual(query['address'], 'synthetic-pool')
            self.assertEqual(query['topics'], ['synthetic-topic'])
            if last - first + 1 > 2:
                raise RequestException('synthetic provider range limit')
            successful.append((first, last))
            return list(range(first, last + 1))
        w3 = SimpleNamespace(eth=SimpleNamespace(get_logs=get_logs))
        rows = list(scan_logs(w3, 'synthetic-pool', ['synthetic-topic'], 10, 16, 4))
        self.assertEqual(rows, list(range(10, 17)))
        self.assertEqual(requested[:3], [(10, 13)] * 3)
        self.assertEqual(successful, [(10, 11), (12, 13), (14, 15), (16, 16)])

    @patch('blockchain.time.sleep')
    def test_single_block_failure_never_reports_complete_scan(self, sleep):
        w3 = SimpleNamespace(eth=SimpleNamespace(
            get_logs=Mock(side_effect=RequestException('synthetic failure')),
        ))
        with self.assertRaisesRegex(RuntimeError, 'Log scan failed at block 10; no complete result'):
            list(scan_logs(w3, 'synthetic-pool', [], 10, 12, 2))
        self.assertEqual(w3.eth.get_logs.call_count, 6)

    def test_empty_interval_needs_no_rpc(self):
        w3 = SimpleNamespace(eth=SimpleNamespace(get_logs=Mock()))
        self.assertEqual(list(scan_logs(w3, 'synthetic-pool', [], 11, 10, 2)), [])
        w3.eth.get_logs.assert_not_called()


class DeploymentAndCallTests(unittest.TestCase):
    def test_discovers_exact_code_boundary(self):
        get_code = Mock(side_effect=lambda pool, block_identifier:
                        b'\x60\x00' if block_identifier >= 37 else b'')
        w3 = SimpleNamespace(eth=SimpleNamespace(get_code=get_code))
        self.assertEqual(discover_deployment(w3, 'synthetic-pool', 100), 37)
        self.assertIn(36, [c.kwargs['block_identifier'] for c in get_code.call_args_list])

    def test_missing_finalized_code_fails(self):
        w3 = SimpleNamespace(eth=SimpleNamespace(get_code=Mock(return_value=b'')))
        with self.assertRaisesRegex(RuntimeError, 'No pool bytecode at finalized block'):
            discover_deployment(w3, 'synthetic-pool', 100)

    def test_call_uses_selector_and_pinned_block(self):
        w3 = SimpleNamespace(codec=Web3().codec, keccak=Web3.keccak)
        eth_call = Mock(return_value=w3.codec.encode(['uint256'], [19]))
        w3.eth = SimpleNamespace(call=eth_call)
        self.assertEqual(call(w3, 'synthetic-pool', 'balanceOf(address)', ['address'],
                              ['0x' + '11' * 20], ['uint256'], 100), (19,))
        transaction = eth_call.call_args.args[0]
        self.assertEqual(transaction['to'], 'synthetic-pool')
        self.assertEqual(transaction['data'][:4], bytes.fromhex('70a08231'))
        self.assertEqual(eth_call.call_args.kwargs, {'block_identifier': 100})


if __name__ == '__main__':
    unittest.main()
