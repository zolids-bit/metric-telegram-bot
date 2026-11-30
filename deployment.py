"""Public, source-backed evidence for the one pool this diagnostic supports.

The hash is derived from Sourcify's independently stored onchainBytecode, then
compared with live RPC code. It is not learned from the RPC being checked.
"""

POOL = '0xE9c19e5Bd10E5096519fe1D2a9D783F79B8211Da'
FACTORY = '0x2a53833cc95548cf52c7b159110e22d3a9018f32'
DATA_PROVIDER = '0x9BB15FE2B214E37d19A6c59eE7B132e787FdfB2a'
DEPLOYMENT_BLOCK = 26197892
DEPLOYMENT_TX = '0x3a271ea21a2616491a50c22b21a3a2819445aaca51cd1389283b7958a6aa60a0'
RUNTIME_CODE_HASH = '0x1300c46127d3579e077836f83ff5935fe2550e1a79ff2567ad6b610d9d21db7c'
LIQUIDITY_LIBRARY = '0xe0b1576ac63a582E6740a7e1dCfBBEf730539CD4'
LIQUIDITY_LIBRARY_CODE_HASH = '0x11b5f5a0ca47a5649216a19ce5b7485da3d715a5d7c48c46155b44a3096ce683'
SOURCE_URL = f'https://sourcify.dev/server/v2/contract/1/{POOL}?fields=all'
SDK_VERSION = '0.7.4'
SDK_COMMIT = '3e8af026c822966af8c50e528ac603d312005412'
