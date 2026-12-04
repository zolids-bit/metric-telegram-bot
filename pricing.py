"""Source-stamped USD quotes for the two audited Ethereum pool tokens.

The free, read-only historical endpoint is documented at
https://api-docs.defillama.com/llms-free.txt . Quotes are nearest historical
observations, not executed trade prices. USDC is priced rather than assumed $1.
Missing, stale or malformed observations fail closed; no current-price fallback
is substituted for a historical quote.
"""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext
import json

import requests


TOKENS = {
    'WETH': ('0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2', 18),
    'USDC': ('0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48', 6),
}
PRICE_HOST = 'https://coins.llama.fi'


class PriceError(RuntimeError):
    """A controlled, credential-free error suitable for report status output."""

    def __init__(self, code):
        self.code = code
        super().__init__(f'Price verification failed ({code})')


@dataclass(frozen=True)
class PriceQuote:
    symbol: str
    address: str
    decimals: int
    usd: Decimal
    requested_timestamp: int
    quote_timestamp: int
    confidence: Decimal | None
    source_url: str

    def as_dict(self):
        return {
            'symbol': self.symbol,
            'chain': 'ethereum',
            'address': self.address,
            'decimals': self.decimals,
            'price_usd': format(self.usd, 'f'),
            'requested_timestamp': self.requested_timestamp,
            'quote_timestamp': self.quote_timestamp,
            'distance_seconds': abs(self.requested_timestamp - self.quote_timestamp),
            'confidence': None if self.confidence is None else format(self.confidence, 'f'),
            'source': 'DefiLlama',
            'source_url': self.source_url,
            'method': 'nearest historical observation; not an execution price',
        }


def _decimal(value, code):
    # json.loads(parse_float=Decimal) avoids ever passing through binary float.
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise PriceError(code)
    try:
        result = Decimal(value)
        if not result.is_finite():
            raise PriceError(code)
        return result
    except InvalidOperation:
        raise PriceError(code) from None


def _integer(value, code):
    if type(value) is not int or value < 1:
        raise PriceError(code)
    return value


def _invalid_json_constant(_value):
    raise PriceError('NonfiniteJSONNumber')


class PriceClient:
    """Fetch each timestamp once per run and validate every requested token.

    max_age_seconds bounds the absolute distance on either side of the requested
    time. A later nearest observation is explicitly stamped in the result.
    """

    def __init__(self, *, max_age_seconds=900, min_confidence=Decimal('0.9'),
                 session=None, timeout=30):
        if type(max_age_seconds) is not int or max_age_seconds < 0:
            raise PriceError('InvalidMaxAge')
        minimum = _decimal(min_confidence, 'InvalidMinimumConfidence')
        if not 0 <= minimum <= 1:
            raise PriceError('InvalidMinimumConfidence')
        self.max_age_seconds = max_age_seconds
        self.min_confidence = minimum
        self.session = session if session is not None else requests.Session()
        self.timeout = timeout
        self._cache = {}

    def at(self, timestamp):
        """Return {'WETH': PriceQuote, 'USDC': PriceQuote}, or raise PriceError."""
        timestamp = _integer(timestamp, 'InvalidRequestedTimestamp')
        if timestamp > 253402300799:  # Last second of year 9999; no path input.
            raise PriceError('InvalidRequestedTimestamp')
        if timestamp in self._cache:
            return dict(self._cache[timestamp])
        coin_ids = ','.join(f'ethereum:{address}' for address, _ in TOKENS.values())
        url = f'{PRICE_HOST}/prices/historical/{timestamp}/{coin_ids}'
        try:
            response = self.session.get(url, timeout=self.timeout)
            response.raise_for_status()
            payload = json.loads(response.text, parse_float=Decimal,
                                 parse_constant=_invalid_json_constant)
        except PriceError:
            raise
        except (requests.RequestException, ValueError, TypeError):
            # Do not expose exception text, request headers or response bodies.
            raise PriceError('SourceUnavailableOrInvalidJSON') from None
        return self._validate(payload, timestamp, url)

    def seed(self, flow_valuations):
        """Reuse saved historical observations, with the same quote validation."""
        for flow in flow_valuations:
            coins, requested = {}, set()
            try:
                saved = flow['prices']
                if set(saved) != set(TOKENS):
                    raise PriceError('InvalidSavedQuoteIdentity')
                for symbol, (address, _) in TOKENS.items():
                    quote = saved[symbol]
                    if (quote['address'].lower() != address or quote['symbol'] != symbol
                            or quote['source'] != 'DefiLlama' or quote['chain'] != 'ethereum'):
                        raise PriceError('InvalidSavedQuoteIdentity')
                    if (not isinstance(quote['price_usd'], str)
                            or (quote['confidence'] is not None and not isinstance(quote['confidence'], str))):
                        raise PriceError('InvalidSavedQuotes')
                    requested.add(_integer(quote['requested_timestamp'], 'InvalidSavedTimestamp'))
                    coin = {'symbol': symbol, 'decimals': quote['decimals'],
                            'price': Decimal(quote['price_usd']), 'timestamp': quote['quote_timestamp']}
                    if quote['confidence'] is not None:
                        coin['confidence'] = Decimal(quote['confidence'])
                    coins[f'ethereum:{address}'] = coin
                if len(requested) != 1:
                    raise PriceError('ConflictingSavedTimestamps')
                timestamp = requested.pop()
                coin_ids = ','.join(f'ethereum:{address}' for address, _ in TOKENS.values())
                url = f'{PRICE_HOST}/prices/historical/{timestamp}/{coin_ids}'
                if any(quote['source_url'] != url for quote in saved.values()):
                    raise PriceError('InvalidSavedQuoteSource')
                self._validate({'coins': coins}, timestamp, url)
            except (KeyError, TypeError, ValueError, InvalidOperation, AttributeError):
                raise PriceError('InvalidSavedQuotes') from None

    def _validate(self, payload, timestamp, url):
        if not isinstance(payload, dict) or not isinstance(payload.get('coins'), dict):
            raise PriceError('MissingCoinResponse')
        quotes = {}
        for symbol, (address, decimals) in TOKENS.items():
            coin = payload['coins'].get(f'ethereum:{address}')
            if not isinstance(coin, dict):
                raise PriceError(f'Missing{symbol}Quote')
            if (type(coin.get('decimals')) is not int or coin['decimals'] != decimals
                    or coin.get('symbol') != symbol):
                raise PriceError(f'Unexpected{symbol}Identity')
            price = _decimal(coin.get('price'), f'Invalid{symbol}Price')
            if price <= 0:
                raise PriceError(f'Invalid{symbol}Price')
            observed = _integer(coin.get('timestamp'), f'Invalid{symbol}Timestamp')
            if abs(timestamp - observed) > self.max_age_seconds:
                raise PriceError(f'Stale{symbol}Quote')
            confidence = None
            if 'confidence' in coin:
                confidence = _decimal(coin['confidence'], f'Invalid{symbol}Confidence')
                if not self.min_confidence <= confidence <= 1:
                    raise PriceError(f'LowOrInvalid{symbol}Confidence')
            quotes[symbol] = PriceQuote(symbol, address, decimals, price, timestamp,
                                        observed, confidence, url)
        # No partial response is cached if either token fails verification.
        self._cache[timestamp] = quotes
        return dict(quotes)


def prices_at(timestamp, **client_options):
    """Convenience wrapper. Reuse PriceClient when valuing multiple flows."""
    return PriceClient(**client_options).at(timestamp)


def usd_value(native_units, quote):
    """Value signed native token units without rounding to cents or using floats."""
    if isinstance(native_units, bool):
        raise PriceError('InvalidTokenAmount')
    if isinstance(native_units, str):
        if not native_units or native_units.strip() != native_units:
            raise PriceError('InvalidTokenAmount')
        try:
            native_units = int(native_units)
        except ValueError:
            raise PriceError('InvalidTokenAmount') from None
    if type(native_units) is not int or abs(native_units) >= 2**256:
        raise PriceError('InvalidTokenAmount')
    if not isinstance(quote, PriceQuote) or not quote.usd.is_finite() or quote.usd <= 0:
        raise PriceError('InvalidValuationQuote')
    with localcontext() as context:
        context.prec = 110
        return Decimal(native_units).scaleb(-quote.decimals) * quote.usd
