"""Synthetic offline report previews and mocked delivery; no live messages."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from contextlib import redirect_stdout
from io import StringIO

import report
from report_store import DeliveryStateError, ReportStore, scope_key
from telegram_bot import TelegramError


POOL = '0x' + '22' * 20
WALLET = '0x' + '11' * 20
DAY = '2026-01-02'
SECRET = 'SYNTHETIC_TEST_ONLY_SECRET'


def snapshot():
    return {'chain_id': 1, 'pool': POOL, 'wallet': WALLET,
            'block': 1234, 'block_hash': '0x' + 'ab' * 32,
            'block_time_utc': '2026-01-01T16:20:00+00:00',
            'active_bins': [{'synthetic': True}, {'synthetic': True}],
            'estimated_full_removal_amounts': {
                'WETH': {'amount': '0.123456789012345678'},
                'USDC': {'amount': '123.456789'},
            }}


def accounting():
    return {'synthetic_test_only': True, 'liquidity_value_usd': '1234.56789',
            'deposits_usd': '1500.00', 'withdrawals_usd': '250.00',
            'net_contributions_usd': '1250.00', 'pnl_before_gas_usd': '-15.43211',
            'tracked_gas_usd': '1.23', 'pnl_after_tracked_gas_usd': '-16.66211',
            'period': None}


class RenderAndFreshnessTests(unittest.TestCase):
    def test_monetary_formatting_preserves_sign_and_rounds_only_for_display(self):
        self.assertEqual(report.usd('1234.56789'), '$1,234.57')
        self.assertEqual(report.usd('-15.43211', True), '-$15.43')
        self.assertEqual(report.usd('15.43211', True), '+$15.43')
        self.assertEqual(report.usd('0', True), '$0.00')

    def test_sample_reports_real_asof_timezone_exact_tokens_and_no_fake_daily_baseline(self):
        text = report.render_report(snapshot(), accounting(), sample=True)
        self.assertIn('sample report', text)
        self.assertIn('02 Jan 2026 00:20 HKT | finalized block 1,234', text)
        self.assertIn('WETH: 0.123456789012345678', text)
        self.assertIn('USDC: 123.456789', text)
        self.assertIn('Active position bins: 2', text)
        self.assertIn('Total PnL before gas: -$15.43', text)
        self.assertIn('PnL after tracked gas: -$16.66', text)
        self.assertIn('available after the next daily snapshot', text)
        self.assertIn('Approval/failed-transaction gas is excluded', text)
        self.assertIn('Direct-owner pool positions only', text)
        self.assertLessEqual(len(text), 4096)

    def test_period_is_labelled_since_actual_previous_timestamp_not_assumed_24_hours(self):
        values = accounting()
        values['period'] = {'from_time_utc': '2025-12-30T22:45:00+00:00',
                            'pnl_after_tracked_gas_usd': '3.14159'}
        text = report.render_report(snapshot(), values)
        self.assertIn('daily report', text)
        self.assertIn('Change since 31 Dec 06:45 HKT, adjusted for deposits/withdrawals:', text)
        self.assertIn('PnL after tracked gas: +$3.14', text)
        self.assertNotIn('available after the next daily snapshot', text)
        self.assertNotIn('24-hour', text)

    def test_eth_investment_price_line_formats_the_calculated_value_to_cents(self):
        values = accounting()
        values['eth_weighted_average_investment_price_usd'] = '1808.304001'
        text = report.render_report(snapshot(), values, sample=True)
        self.assertIn('ETH weighted average price at investment: $1,808.30', text)
        self.assertLess(text.index('Net capital contributed:'),
                        text.index('ETH weighted average price at investment:'))
        self.assertLess(text.index('ETH weighted average price at investment:'),
                        text.index('Total PnL before gas:'))

    def test_eth_investment_price_without_deposits_is_explicitly_unavailable(self):
        values = accounting()
        values['eth_weighted_average_investment_price_usd'] = None
        text = report.render_report(snapshot(), values)
        self.assertIn('ETH weighted average price at investment: N/A (no ETH/WETH deposited)',
                      text)
        self.assertNotIn('ETH weighted average price at investment: $0.00', text)

    def test_live_freshness_accepts_only_bounded_age(self):
        moment = datetime.fromisoformat(snapshot()['block_time_utc'])
        report.require_fresh(snapshot(), moment + timedelta(seconds=3600))
        report.require_fresh(snapshot(), moment - timedelta(seconds=60))
        for now in (moment + timedelta(seconds=3601), moment - timedelta(seconds=61)):
            with self.assertRaisesRegex(RuntimeError, 'too old or future-dated'):
                report.require_fresh(snapshot(), now)


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory(prefix='metric-synthetic-delivery-')
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'synthetic-state.sqlite'

    def test_state_is_persisted_before_send_and_ack_commits_sent_without_duplicates(self):
        with ReportStore(self.path) as store:
            def acknowledge(message):
                self.assertEqual(message, 'SYNTHETIC TEST REPORT')
                with ReportStore(self.path) as observer:
                    self.assertEqual(observer.delivery_status(scope_key(snapshot()), DAY), 'sending')
                return 1234
            with patch('report.send_message', side_effect=acknowledge) as send:
                report.deliver(store, snapshot(), accounting(), 'SYNTHETIC TEST REPORT', DAY)
                self.assertEqual(store.delivery_status(scope_key(snapshot()), DAY), 'sent')
                with self.assertRaisesRegex(DeliveryStateError, 'already delivered'):
                    report.deliver(store, snapshot(), accounting(), 'SYNTHETIC TEST REPORT', DAY)
                self.assertEqual(send.call_count, 1)

    def test_timeout_unknown_cannot_be_resent_after_reopening_database(self):
        with ReportStore(self.path) as store, patch('report.send_message',
                side_effect=TelegramError('SyntheticTimeout', uncertain=True)) as send:
            with self.assertRaises(TelegramError):
                report.deliver(store, snapshot(), accounting(), 'SYNTHETIC TEST REPORT', DAY)
            self.assertEqual(send.call_count, 1)
        with ReportStore(self.path) as reopened, patch('report.send_message') as send:
            self.assertEqual(reopened.delivery_status(scope_key(snapshot()), DAY), 'unknown')
            with self.assertRaisesRegex(DeliveryStateError, 'manual review'):
                report.deliver(reopened, snapshot(), accounting(), 'SYNTHETIC TEST REPORT', DAY)
            send.assert_not_called()

    def test_known_rejection_allows_one_explicit_later_attempt(self):
        with ReportStore(self.path) as store, patch('report.send_message',
                side_effect=[TelegramError('HTTP400'), 1234]) as send:
            with self.assertRaises(TelegramError):
                report.deliver(store, snapshot(), accounting(), 'SYNTHETIC TEST REPORT', DAY)
            self.assertEqual(store.delivery_status(scope_key(snapshot()), DAY), 'failed')
            report.deliver(store, snapshot(), accounting(), 'SYNTHETIC TEST REPORT', DAY)
            self.assertEqual(store.delivery_status(scope_key(snapshot()), DAY), 'sent')
            self.assertEqual(send.call_count, 2)

    def test_unexpected_transport_failure_remains_conservatively_sending(self):
        with ReportStore(self.path) as store, patch('report.send_message',
                side_effect=OSError('synthetic interruption')):
            with self.assertRaises(OSError):
                report.deliver(store, snapshot(), accounting(), 'SYNTHETIC TEST REPORT', DAY)
            self.assertEqual(store.delivery_status(scope_key(snapshot()), DAY), 'sending')
        with ReportStore(self.path) as reopened, patch('report.send_message') as send:
            with self.assertRaisesRegex(DeliveryStateError, 'uncertain'):
                report.deliver(reopened, snapshot(), accounting(), 'SYNTHETIC TEST REPORT', DAY)
            send.assert_not_called()

    def test_sample_delivery_does_not_consume_daily_delivery_or_create_daily_baseline(self):
        with ReportStore(self.path) as store, patch('report.send_message', return_value=1234):
            report.deliver(store, snapshot(), accounting(), 'SYNTHETIC SAMPLE', DAY, setup_test=True)
            self.assertEqual(store.delivery_status(scope_key(snapshot()), DAY, 'setup_test'), 'sent')
            self.assertIsNone(store.delivery_status(scope_key(snapshot()), DAY, 'daily'))
            self.assertIsNone(store.previous(scope_key(snapshot()), 1235))


class SDKBindingTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory(prefix='metric-synthetic-sdk-binding-')
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        (self.root / 'sdk-proof').mkdir()
        self.lock = self.root / 'sdk-proof' / 'package-lock.json'
        self.lock.write_text('SYNTHETIC LOCKFILE FIXTURE', encoding='utf-8')
        self.path = self.root / 'synthetic-position.json'
        self.path.write_text(json.dumps(snapshot()), encoding='utf-8')
        self.evidence_path = self.path.with_name(self.path.stem + '-sdk.json')
        self.evidence = {'status': 'official_sdk_snapshot_matched',
                         'full_removal_amounts_matched': True,
                         'snapshot_sha256': hashlib.sha256(self.path.read_bytes()).hexdigest(),
                         'sdk_lock_sha256': hashlib.sha256(self.lock.read_bytes()).hexdigest()}
        self.evidence_path.write_text(json.dumps(self.evidence), encoding='utf-8')
        root = patch.object(report, 'ROOT', self.root)
        root.start()
        self.addCleanup(root.stop)
        operation = patch('report.subprocess.run', return_value=SimpleNamespace(
            returncode=0, stdout=b'synthetic captured output', stderr=b''))
        self.operation = operation.start()
        self.addCleanup(operation.stop)

    def test_success_requires_bound_snapshot_and_dependency_lock(self):
        self.assertEqual(report.verify_sdk(self.path), self.evidence)
        self.assertTrue(self.operation.call_args.kwargs['capture_output'])

    def test_altered_snapshot_lock_or_evidence_status_prevents_success(self):
        variants = [{'snapshot_sha256': '00' * 32}, {'sdk_lock_sha256': '00' * 32},
                    {'status': 'synthetic_unverified'}, {'full_removal_amounts_matched': False}]
        for change in variants:
            with self.subTest(change=change):
                self.evidence_path.write_text(json.dumps({**self.evidence, **change}), encoding='utf-8')
                with self.assertRaisesRegex(RuntimeError, 'does not bind'):
                    report.verify_sdk(self.path)

    def test_failed_sdk_subprocess_never_echoes_captured_credentials(self):
        self.operation.return_value = SimpleNamespace(returncode=1, stdout=SECRET.encode(),
                                                       stderr=SECRET.encode())
        with self.assertRaises(RuntimeError) as error:
            report.verify_sdk(self.path)
        self.assertNotIn(SECRET, str(error.exception))
        self.assertIn('no report sent', str(error.exception))
        self.operation.side_effect = OSError(SECRET)
        with self.assertRaises(RuntimeError) as error:
            report.verify_sdk(self.path)
        self.assertNotIn(SECRET, str(error.exception))


class ReportExecutionTests(unittest.TestCase):
    def test_normal_preview_reuses_saved_history_and_one_client_without_sdk(self):
        with TemporaryDirectory(prefix='metric-synthetic-preview-') as directory:
            root = Path(directory)
            saved_accounting = {**accounting(), 'flow_valuations': []}
            with ReportStore(root / 'data' / 'metric.sqlite3') as store:
                store.prepare(snapshot(), saved_accounting, 'SYNTHETIC', DAY)
            current = {**snapshot(), 'block': 1235}
            cfg = SimpleNamespace(rpc_url='https://example.invalid', pool=POOL, wallet=WALLET)
            with patch.object(report, 'ROOT', root), \
                    patch('sys.argv', ['report.py']), \
                    patch('report.load_config', return_value=cfg), \
                    patch('report.connect') as connect, \
                    patch('report.collect_snapshot', return_value=current) as collect, \
                    patch('report.save_snapshot', return_value=root / 'position.json'), \
                    patch('report.verify_sdk') as audit, \
                    patch('report.reconcile_history', return_value=[]) as reconcile, \
                    patch('report.PriceClient') as prices, \
                    patch('report.build_accounting', return_value=accounting()), \
                    patch('report.check_snapshot'), redirect_stdout(StringIO()):
                report.run()
                connect.assert_called_once_with(cfg.rpc_url)
                self.assertIs(collect.call_args.kwargs['w3'], connect.return_value)
                self.assertEqual(collect.call_args.kwargs['checkpoint'], snapshot())
                self.assertIsNotNone(reconcile.call_args.args[2])
                prices.return_value.seed.assert_called_once_with([])
                audit.assert_not_called()

    def test_already_delivered_daily_needs_no_rpc_price_or_telegram_calls(self):
        with TemporaryDirectory(prefix='metric-synthetic-duplicate-') as directory:
            root = Path(directory)
            day = datetime.now(report.HKT).date().isoformat()
            with ReportStore(root / 'data' / 'metric.sqlite3') as store:
                identity = store.prepare(snapshot(), accounting(), 'SYNTHETIC', day)
                store.begin_delivery(identity)
                store.finish_delivery(identity, 1234)
            cfg = SimpleNamespace(pool=POOL, wallet=WALLET)
            with patch.object(report, 'ROOT', root), \
                    patch('sys.argv', ['report.py', '--send']), \
                    patch('report.load_config', return_value=cfg), \
                    patch('report.connect') as connect, \
                    patch('report.PriceClient') as prices, \
                    patch('report.send_message') as send, \
                    patch('report.verify_sdk') as audit, redirect_stdout(StringIO()):
                report.run()
                for operation in (connect, prices, send, audit):
                    operation.assert_not_called()


if __name__ == '__main__':
    unittest.main()
