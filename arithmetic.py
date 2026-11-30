from collections import defaultdict
from decimal import Decimal, localcontext


def replay(events):
    shares = defaultdict(int)
    for e in events:
        key = (e['salt'], e['bin'])
        shares[key] += e['shares_delta']
        if shares[key] < 0:
            raise ValueError('Negative share balance: missing or incorrect history')
    return dict(shares)


def unpack_bin(word):
    mask = (1 << 104) - 1
    return word & mask, (word >> 104) & mask


def claim_scaled(reserve, shares, total):
    if total <= 0 or not 0 <= shares <= total or reserve < 0:
        raise ValueError('Invalid reserve or share state')
    return reserve * shares // total


def format_units(raw, decimals):
    with localcontext() as ctx:
        ctx.prec = 100
        return format(Decimal(raw) / Decimal(10 ** decimals), 'f')
