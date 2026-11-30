"""Synthetic transport fixtures only. Credentials are mocked; no .env is read."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from requests.exceptions import Timeout

from telegram_bot import TelegramError, send_message, validate_destination


TOKEN = 'SYNTHETIC_TEST_ONLY_TOKEN'
CHAT = 'SYNTHETIC_TEST_ONLY_CHAT'
MESSAGE = 'SYNTHETIC TEST REPORT; not financial data'


def response(status, body):
    return SimpleNamespace(ok=200 <= status < 400, status_code=status,
                           json=Mock(return_value=body))


class TelegramTests(unittest.TestCase):
    def setUp(self):
        credentials = patch('telegram_bot._credentials', return_value=(TOKEN, CHAT))
        self.credentials = credentials.start()
        self.addCleanup(credentials.stop)
        transport = patch('telegram_bot.requests.post')
        self.post = transport.start()
        self.addCleanup(transport.stop)

    def test_valid_acknowledgement_returns_real_integer_message_id(self):
        self.post.return_value = response(200, {'ok': True, 'result': {'message_id': 1234}})
        self.assertEqual(send_message(MESSAGE), 1234)
        self.assertEqual(self.post.call_count, 1)
        self.assertTrue(self.post.call_args.args[0].endswith('/sendMessage'))
        self.assertEqual(self.post.call_args.kwargs['json'], {'chat_id': CHAT, 'text': MESSAGE})
        self.assertEqual(self.post.call_args.kwargs['timeout'], 20)

    def test_explicit_client_error_is_a_known_rejection_and_never_retried(self):
        self.post.return_value = response(400, {'ok': False, 'description': TOKEN})
        with self.assertRaises(TelegramError) as error:
            send_message(MESSAGE)
        self.assertEqual(error.exception.code, 'HTTP400')
        self.assertFalse(error.exception.uncertain)
        self.assertNotIn(TOKEN, str(error.exception))
        self.assertNotIn(CHAT, str(error.exception))
        self.assertEqual(self.post.call_count, 1)

    def test_server_error_is_uncertain_and_never_retried(self):
        self.post.return_value = response(500, {'description': TOKEN})
        with self.assertRaises(TelegramError) as error:
            send_message(MESSAGE)
        self.assertTrue(error.exception.uncertain)
        self.assertEqual(error.exception.code, 'HTTP500')
        self.assertNotIn(TOKEN, str(error.exception))
        self.assertEqual(self.post.call_count, 1)

    def test_timeout_is_uncertain_without_echoing_credentials_or_retrying(self):
        self.post.side_effect = Timeout(f'https://example.invalid/bot{TOKEN}/sendMessage {CHAT}')
        with self.assertRaises(TelegramError) as error:
            send_message(MESSAGE)
        self.assertEqual(error.exception.code, 'ResponseUnavailable')
        self.assertTrue(error.exception.uncertain)
        self.assertNotIn(TOKEN, str(error.exception))
        self.assertNotIn(CHAT, str(error.exception))
        self.assertEqual(self.post.call_count, 1)

    def test_explicit_api_rejection_is_safe_to_retry_later(self):
        self.post.return_value = response(200, {'ok': False, 'description': TOKEN})
        with self.assertRaises(TelegramError) as error:
            send_message(MESSAGE)
        self.assertFalse(error.exception.uncertain)
        self.assertEqual(error.exception.code, 'Rejected')
        self.assertNotIn(TOKEN, str(error.exception))

    def test_invalid_200_acknowledgements_are_all_uncertain(self):
        cases = ({}, [], 'synthetic malformed body',
                 {'ok': True}, {'ok': True, 'result': []},
                 {'ok': True, 'result': None},
                 {'ok': True, 'result': {'message_id': True}},
                 {'ok': True, 'result': {'message_id': '1234'}},
                 {'ok': 'synthetic non-boolean flag', 'result': {'message_id': 1234}})
        for body in cases:
            with self.subTest(body=body):
                self.post.return_value = response(200, body)
                with self.assertRaises(TelegramError) as error:
                    send_message(MESSAGE)
                self.assertTrue(error.exception.uncertain)
                self.assertNotIn(TOKEN, str(error.exception))

    def test_invalid_json_acknowledgement_is_uncertain_and_sanitized(self):
        self.post.return_value = response(200, None)
        self.post.return_value.json.side_effect = ValueError(TOKEN)
        with self.assertRaises(TelegramError) as error:
            send_message(MESSAGE)
        self.assertTrue(error.exception.uncertain)
        self.assertEqual(error.exception.code, 'ResponseUnavailable')
        self.assertNotIn(TOKEN, str(error.exception))

    def test_invalid_message_is_rejected_before_network_send(self):
        for message in ('', None, ['synthetic'], 'x' * 4097):
            with self.subTest(message_type=type(message).__name__):
                with self.assertRaises(TelegramError) as error:
                    send_message(message)
                self.assertEqual(error.exception.code, 'InvalidMessage')
                self.assertFalse(error.exception.uncertain)
        self.post.assert_not_called()

    def test_destination_validation_uses_get_chat_without_sending_a_message(self):
        self.post.return_value = response(200, {'ok': True, 'result': {'id': 1234}})
        self.assertIsNone(validate_destination())
        self.assertEqual(self.post.call_count, 1)
        self.assertTrue(self.post.call_args.args[0].endswith('/getChat'))
        self.assertEqual(self.post.call_args.kwargs['json'], {'chat_id': CHAT})
        self.assertNotIn('text', self.post.call_args.kwargs['json'])

    def test_destination_rejection_and_unavailable_responses_are_sanitized(self):
        self.post.return_value = response(400, {'ok': False, 'description': TOKEN})
        with self.assertRaises(TelegramError) as error:
            validate_destination()
        self.assertEqual(error.exception.code, 'DestinationRejected')
        self.assertNotIn(TOKEN, str(error.exception))
        self.post.side_effect = Timeout(TOKEN)
        with self.assertRaises(TelegramError) as error:
            validate_destination()
        self.assertEqual(error.exception.code, 'DestinationUnavailable')
        self.assertNotIn(TOKEN, str(error.exception))

    def test_destination_malformed_json_is_controlled_and_never_sends(self):
        self.post.return_value = response(200, [])
        with self.assertRaises(TelegramError) as error:
            validate_destination()
        self.assertIn(error.exception.code, ('DestinationUnavailable', 'DestinationRejected'))
        self.assertNotIn(TOKEN, str(error.exception))
        self.assertEqual(self.post.call_count, 1)
        self.assertTrue(self.post.call_args.args[0].endswith('/getChat'))


if __name__ == '__main__':
    unittest.main()
