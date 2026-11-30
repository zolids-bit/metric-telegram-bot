"""Synthetic offline price fixtures only; no test data becomes financial output."""

from copy import deepcopy
from decimal import Decimal
import json
import unittest
from unittest.mock import Mock

import requests

from pricing import PriceClient, PriceError, TOKENS, usd_value


TIMESTAMP = 1_700_000_000


def payload():
    return {'coins': {
        'ethereum:' + TOKENS['WETH'][0]: {
            'symbol': 'WETH', 'decimals': 18, 'price': 1658.6566097355774,
            'timestamp': TIMESTAMP - 32, 'confidence': 0.99,
        },
        'ethereum:' + TOKENS['USDC'][0]: {
            'symbol': 'USDC', 'decimals': 6, 'price': 0.9999091464000001,
            'timestamp': TIMESTAMP + 4, 'confidence': 0.999,
        },
    }}


def client_for(data):
    response = Mock(text=json.dumps(data))
    session = Mock()
    session.get.return_value = response
    return PriceClient(session=session), session


class PricingTests(unittest.TestCase):
    def test_preserves_quote_decimals_and_provenance_without_assuming_usdc_peg(self):
        client, session = client_for(payload())
        quotes = client.at(TIMESTAMP)
        self.assertEqual(quotes['WETH'].usd, Decimal('1658.6566097355774'))
        self.assertEqual(quotes['USDC'].usd, Decimal('0.9999091464000001'))
        self.assertNotEqual(quotes['USDC'].usd, Decimal('1'))
        evidence = quotes['WETH'].as_dict()
        self.assertEqual(evidence['distance_seconds'], 32)
        self.assertEqual(evidence['requested_timestamp'], TIMESTAMP)
        self.assertEqual(evidence['quote_timestamp'], TIMESTAMP - 32)
        self.assertEqual(evidence['confidence'], '0.99')
        self.assertEqual(evidence['price_usd'], '1658.6566097355774')
        self.assertIn('/prices/historical/1700000000/', evidence['source_url'])
        session.get.assert_called_once_with(evidence['source_url'], timeout=30)

    def test_cache_returns_independent_dict_and_does_not_repeat_requests(self):
        client, session = client_for(payload())
        first = client.at(TIMESTAMP)
        del first['WETH']
        self.assertIn('WETH', client.at(TIMESTAMP))
        self.assertEqual(session.get.call_count, 1)

    def test_missing_wrong_address_or_partial_data_never_falls_back(self):
        original = payload()
        usdc = 'ethereum:' + TOKENS['USDC'][0]
        fixtures = [{}, {'coins': []}, {'coins': {}}, {'coins': {
            'ethereum:0x' + '11' * 20: original['coins'][usdc],
        }}]
        missing = deepcopy(original)
        del missing['coins'][usdc]
        fixtures.append(missing)
        for data in fixtures:
            with self.subTest(data=data):
                client, session = client_for(data)
                with self.assertRaises(PriceError):
                    client.at(TIMESTAMP)
                self.assertEqual(client._cache, {})
                self.assertEqual(session.get.call_count, 1)

    def test_wrong_token_decimals_and_symbol_fail(self):
        for symbol, field, value in [('USDC', 'decimals', 18), ('WETH', 'symbol', 'ETH'),
                                     ('WETH', 'decimals', True)]:
            data = payload()
            data['coins']['ethereum:' + TOKENS[symbol][0]][field] = value
            client, _ = client_for(data)
            with self.assertRaisesRegex(PriceError, 'Identity'):
                client.at(TIMESTAMP)

    def test_missing_negative_zero_bool_nonfinite_and_string_prices_fail(self):
        for value in (None, -1, 0, True, float('nan'), float('inf'), '1658.6'):
            data = payload()
            data['coins']['ethereum:' + TOKENS['WETH'][0]]['price'] = value
            client, _ = client_for(data)
            with self.subTest(value=value):
                with self.assertRaises(PriceError):
                    client.at(TIMESTAMP)

    def test_stale_past_and_future_observations_fail(self):
        for timestamp in (TIMESTAMP - 901, TIMESTAMP + 901):
            data = payload()
            data['coins']['ethereum:' + TOKENS['USDC'][0]]['timestamp'] = timestamp
            client, _ = client_for(data)
            with self.assertRaisesRegex(PriceError, 'StaleUSDCQuote'):
                client.at(TIMESTAMP)

    def test_exact_age_boundary_is_accepted_and_recorded(self):
        data = payload()
        data['coins']['ethereum:' + TOKENS['USDC'][0]]['timestamp'] = TIMESTAMP - 900
        client, _ = client_for(data)
        self.assertEqual(client.at(TIMESTAMP)['USDC'].as_dict()['distance_seconds'], 900)

    def test_invalid_timestamp_types_fail(self):
        for value in (TIMESTAMP + 0.5, str(TIMESTAMP), None, True, 0):
            data = payload()
            data['coins']['ethereum:' + TOKENS['USDC'][0]]['timestamp'] = value
            client, _ = client_for(data)
            with self.subTest(value=value):
                with self.assertRaisesRegex(PriceError, 'Timestamp'):
                    client.at(TIMESTAMP)

    def test_low_or_invalid_confidence_fails_and_missing_confidence_is_explicit(self):
        for value in (0.89, -1, 2, True, None, float('nan')):
            data = payload()
            data['coins']['ethereum:' + TOKENS['WETH'][0]]['confidence'] = value
            client, _ = client_for(data)
            with self.subTest(value=value):
                with self.assertRaises(PriceError):
                    client.at(TIMESTAMP)
        data = payload()
        del data['coins']['ethereum:' + TOKENS['WETH'][0]]['confidence']
        client, _ = client_for(data)
        self.assertIsNone(client.at(TIMESTAMP)['WETH'].confidence)

    def test_http_or_json_failures_suppress_exception_payloads(self):
        session = Mock()
        session.get.side_effect = requests.RequestException('SECRET_TEST_ONLY_CREDENTIAL')
        client = PriceClient(session=session)
        with self.assertRaises(PriceError) as error:
            client.at(TIMESTAMP)
        self.assertNotIn('SECRET_TEST_ONLY_CREDENTIAL', str(error.exception))
        session.get.side_effect = None
        session.get.return_value = Mock(text='malformed JSON')
        with self.assertRaises(PriceError):
            client.at(TIMESTAMP)

    def test_invalid_configuration_or_requested_time_does_not_send_request(self):
        for option in ({'max_age_seconds': -1}, {'max_age_seconds': True},
                       {'min_confidence': Decimal('1.1')}):
            with self.assertRaises(PriceError):
                PriceClient(**option)
        client, session = client_for(payload())
        for timestamp in (True, 0, -1, '1700000000', 253402300800):
            with self.assertRaises(PriceError):
                client.at(timestamp)
        session.get.assert_not_called()

    def test_signed_native_units_and_uint256_amounts_remain_exact(self):
        client, _ = client_for(payload())
        quote = client.at(TIMESTAMP)['WETH']
        self.assertEqual(usd_value(1, quote), Decimal('0.0000000000000016586566097355774'))
        self.assertEqual(usd_value('-1', quote), -usd_value(1, quote))
        self.assertIsInstance(usd_value(2**256 - 1, quote), Decimal)
        for amount in (True, 0.5, 'nan', ' 1', 2**256):
            with self.assertRaises(PriceError):
                usd_value(amount, quote)


if __name__ == '__main__':
    unittest.main()
