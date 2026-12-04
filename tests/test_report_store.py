"""Synthetic offline report state; no live wallet data or Telegram sends."""

import tempfile
import unittest
from pathlib import Path

from report_store import DeliveryStateError, ReportStore, scope_key


POOL = '0x' + '22' * 20
WALLET = '0x' + '11' * 20
OTHER_POOL = '0x' + '44' * 20
OTHER_WALLET = '0x' + '33' * 20


def snapshot(block=100, *, pool=POOL, wallet=WALLET):
    return {'chain_id': 1, 'pool': pool, 'wallet': wallet, 'block': block,
            'block_hash': '0x' + f'{block:064x}',
            'synthetic_test_only': True, 'shares': 2**104 + 17}


def accounting(block=100):
    return {'synthetic_test_only': True, 'source_block': block,
            'value_usd': '123.456789', 'raw_scaled_claim': 2**104 + 23}


class ReportStoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='metric-synthetic-state-')
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'synthetic-reports.sqlite'

    def prepare(self, store, *, block=100, day='2026-01-01', run_type='daily',
                pool=POOL, wallet=WALLET, state='prepared'):
        identity = store.prepare(snapshot(block, pool=pool, wallet=wallet),
                                 accounting(block), 'SYNTHETIC TEST REPORT', day, run_type)
        if state != 'prepared':
            store.begin_delivery(identity)
        if state == 'sent':
            store.finish_delivery(identity, block + 1000)
        elif state in ('unknown', 'failed'):
            store.fail_delivery(identity, uncertain=state == 'unknown')
        return identity

    def test_no_delivery_or_prior_report_is_not_a_fabricated_zero_baseline(self):
        with ReportStore(self.path) as store:
            self.assertIsNone(store.delivery_status(scope_key(snapshot()), '2026-01-01'))
            self.assertIsNone(store.previous(scope_key(snapshot()), 100))

    def test_checkpoint_reuses_verified_evidence_even_when_telegram_failed(self):
        with ReportStore(self.path) as store:
            self.assertIsNone(store.checkpoint(scope_key(snapshot())))
            self.prepare(store, block=20, day='2026-01-01', state='sent')
            self.prepare(store, block=30, day='2026-01-02', state='failed')
            self.prepare(store, block=90, day='2026-01-02', wallet=OTHER_WALLET, state='sent')
            self.assertEqual(store.checkpoint(scope_key(snapshot()))['snapshot']['block'], 30)
            self.assertEqual(store.previous(scope_key(snapshot()), 31)['snapshot']['block'], 20)

    def test_sending_state_is_committed_before_transport_and_survives_reopen(self):
        with ReportStore(self.path) as store:
            identity = self.prepare(store)
            self.assertEqual(store.delivery_status(scope_key(snapshot()), '2026-01-01'), 'prepared')
            store.begin_delivery(identity)
        with ReportStore(self.path) as reopened:
            self.assertEqual(reopened.delivery_status(scope_key(snapshot()), '2026-01-01'), 'sending')
            with self.assertRaisesRegex(DeliveryStateError, 'uncertain'):
                self.prepare(reopened)
            with self.assertRaisesRegex(DeliveryStateError, 'changed unexpectedly'):
                reopened.begin_delivery(identity)

    def test_sent_daily_report_blocks_duplicate_after_restart(self):
        with ReportStore(self.path) as store:
            self.prepare(store, state='sent')
        with ReportStore(self.path) as reopened:
            self.assertEqual(reopened.delivery_status(scope_key(snapshot()), '2026-01-01'), 'sent')
            with self.assertRaisesRegex(DeliveryStateError, 'already delivered'):
                self.prepare(reopened)

    def test_unknown_transport_outcome_blocks_resend_after_restart(self):
        with ReportStore(self.path) as store:
            identity = self.prepare(store, state='unknown')
        with ReportStore(self.path) as reopened:
            self.assertEqual(reopened.delivery_status(scope_key(snapshot()), '2026-01-01'), 'unknown')
            with self.assertRaisesRegex(DeliveryStateError, 'manual review'):
                self.prepare(reopened)
            with self.assertRaisesRegex(DeliveryStateError, 'changed unexpectedly'):
                reopened.finish_delivery(identity, 1234)

    def test_explicit_rejection_allows_a_new_prepared_attempt(self):
        with ReportStore(self.path) as store:
            original = self.prepare(store, state='failed')
        with ReportStore(self.path) as reopened:
            retry = self.prepare(reopened)
            self.assertEqual(retry, original)
            self.assertEqual(reopened.delivery_status(scope_key(snapshot()), '2026-01-01'), 'prepared')
            reopened.begin_delivery(retry)
            reopened.finish_delivery(retry, 1234)
            self.assertEqual(reopened.delivery_status(scope_key(snapshot()), '2026-01-01'), 'sent')

    def test_setup_test_delivery_does_not_suppress_scheduled_daily(self):
        with ReportStore(self.path) as store:
            setup = self.prepare(store, run_type='setup_test', state='sent')
            self.assertIsNone(store.delivery_status(scope_key(snapshot()), '2026-01-01', 'daily'))
            daily = self.prepare(store, run_type='daily')
            self.assertNotEqual(setup, daily)
            self.assertIsNone(store.previous(scope_key(snapshot()), 101))
            store.begin_delivery(daily)
            store.finish_delivery(daily, 1234)
            self.assertEqual(store.delivery_status(scope_key(snapshot()), '2026-01-01', 'daily'), 'sent')

    def test_previous_uses_only_last_sent_daily_same_wallet_pool_and_earlier_block(self):
        with ReportStore(self.path) as store:
            self.prepare(store, block=20, day='2026-01-01', state='sent')
            self.prepare(store, block=30, day='2026-01-02', run_type='setup_test', state='sent')
            self.prepare(store, block=40, day='2026-01-03', state='failed')
            self.prepare(store, block=50, day='2026-01-04', state='prepared')
            self.prepare(store, block=60, day='2026-01-05', state='sending')
            self.prepare(store, block=70, day='2026-01-06', state='unknown')
            self.prepare(store, block=80, day='2026-01-01', wallet=OTHER_WALLET, state='sent')
            self.prepare(store, block=90, day='2026-01-01', pool=OTHER_POOL, state='sent')
            self.prepare(store, block=100, day='2026-01-07', state='sent')
            prior = store.previous(scope_key(snapshot()), 100)
            self.assertEqual(prior['snapshot']['block'], 20)
            self.assertEqual(prior['accounting']['source_block'], 20)
            self.assertEqual(prior['snapshot']['shares'], str(2**104 + 17))
            self.assertEqual(prior['accounting']['raw_scaled_claim'], str(2**104 + 23))
            latest = store.previous(scope_key(snapshot()), 101)
            self.assertEqual(latest['snapshot']['block'], 100)
            self.assertEqual(latest['accounting']['source_block'], 100)

    def test_unknown_and_setup_reports_never_become_a_prior_accounting_baseline(self):
        with ReportStore(self.path) as store:
            self.prepare(store, block=50, day='2026-01-01', state='unknown')
            self.prepare(store, block=60, day='2026-01-02', run_type='setup_test', state='sent')
            self.assertIsNone(store.previous(scope_key(snapshot()), 100))

    def test_only_one_connection_can_transition_prepared_report_to_sending(self):
        with ReportStore(self.path) as first, ReportStore(self.path) as second:
            identity = self.prepare(first)
            first.begin_delivery(identity)
            with self.assertRaisesRegex(DeliveryStateError, 'changed unexpectedly'):
                second.begin_delivery(identity)
            self.assertEqual(second.delivery_status(scope_key(snapshot()), '2026-01-01'), 'sending')
            with self.assertRaisesRegex(DeliveryStateError, 'uncertain'):
                self.prepare(second)

    def test_second_connection_cannot_replace_immutable_prepared_content(self):
        with ReportStore(self.path) as first, ReportStore(self.path) as second:
            identity = self.prepare(first)
            # Reopening or repeating exactly the same prepared operation is safe.
            self.assertEqual(self.prepare(second), identity)
            variants = [
                (snapshot(101), accounting(), 'SYNTHETIC TEST REPORT'),
                (snapshot(), {**accounting(), 'value_usd': '999'}, 'SYNTHETIC TEST REPORT'),
                (snapshot(), accounting(), 'SYNTHETIC REPLACEMENT REPORT'),
            ]
            for changed_snapshot, changed_accounting, changed_message in variants:
                with self.subTest(block=changed_snapshot['block'], message=changed_message):
                    with self.assertRaisesRegex(DeliveryStateError, 'content is immutable'):
                        second.prepare(changed_snapshot, changed_accounting, changed_message,
                                       '2026-01-01', 'daily')
            first.begin_delivery(identity)
            first.finish_delivery(identity, 1234)
            delivered = second.previous(scope_key(snapshot()), 102)
            self.assertEqual(delivered['snapshot']['block'], 100)
            self.assertEqual(delivered['accounting']['value_usd'], '123.456789')
            message, = second.connection.execute(
                'SELECT message FROM reports WHERE report_id=?', (identity,)).fetchone()
            self.assertEqual(message, 'SYNTHETIC TEST REPORT')

    def test_invalid_acknowledgement_does_not_commit_sent_status(self):
        with ReportStore(self.path) as store:
            identity = self.prepare(store, state='sending')
            for acknowledgement in (None, True, '1234'):
                with self.subTest(acknowledgement=acknowledgement):
                    with self.assertRaisesRegex(DeliveryStateError, 'acknowledgement'):
                        store.finish_delivery(identity, acknowledgement)
            self.assertEqual(store.delivery_status(scope_key(snapshot()), '2026-01-01'), 'sending')


if __name__ == '__main__':
    unittest.main()
