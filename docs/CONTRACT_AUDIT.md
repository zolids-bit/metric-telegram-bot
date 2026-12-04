# Metric contract audit evidence

Historical source and SDK validation for the supported WETH/USDC pool. See the [README](../README.md) for the current daily workflow.

## Original verified position snapshot

Wallet: `0x5a6f9509F1c977BcBAC2F4329745783B3DBDa1E3`.

Pool: `0xE9c19e5Bd10E5096519fe1D2a9D783F79B8211Da`.

The wallet snapshot is pinned to finalized Ethereum block **26,521,987**, hash `0xe32cf1f9b0347e34b39c1b7f9d8b266ddbccaceed786ad12f3f4bbcbe830401f`, timestamp **2026-11-29 16:03:35 UTC / 2026-11-30 00:03:35 Hong Kong**.

- Three liquidity events across three transactions produced 18 event-bin rows.
- Two nonzero salts identify 12 historical `(owner, salt, bin)` keys. Six keys are closed; six remain active.
- Active salt: `176895806403896331040575`; active bins: **-3, -2, -1, 0, 1, 2**.
- Estimated full-removal reserve claim: **0.176378640808894744 WETH** (`176378640808894744` wei) and **277.052621 USDC** (`277052621` native units).
- Every discovered key's replayed shares matched direct pool storage. Official SDK **0.7.4** independently matched all 12 keys, including the six closed keys, and all six active bin reserve/total-share states at the same block.

These amounts use that block's scaled reserves and the pool's removal rounding. They are not a current quote, executed withdrawal, cash-flow ledger or investment return. The JSON artifacts contain exact shares, reserves, events and provenance.

## Architecture and decisions

This is a directly deployed bin-based AMM. Positions are shares partitioned by **owner, uint80 salt and signed bin**. Events discover salts and historical bins; assuming salt zero would miss this wallet's positions.

The audited [official SDK commit](https://github.com/Metricxyz/sdk/tree/3e8af026c822966af8c50e528ac603d312005412) is `3e8af026c822966af8c50e528ac603d312005412`, package `@metric.xyz/metric-omm-sdk-v1` version `0.7.4`. Its factory is `0x2a53833cc95548cf52c7b159110e22D3a9018f32` and DataProvider is `0x9BB15FE2B214E37d19A6c59eE7B132e787FdfB2a`. `factory.isPool(pool)` returned true on Mainnet.

**SDK compatibility finding:** 0.7.4's `toPositionBinKey` packs owner/salt/bin into one word, while this pool uses `keccak256(abi.encode(owner, salt, int16(bin)))`. Python correctly retains the hashed key. The independent proof uses SDK `positionBinShares(pool, owner, salt, bin)`, which succeeded against the deployed lens. SDK helpers ordinarily read the latest block, so their client is wrapped to pin every contract call to the snapshot block.

The [pool's Sourcify evidence](https://sourcify.dev/server/v2/contract/1/0xE9c19e5Bd10E5096519fe1D2a9D783F79B8211Da?fields=all) includes source, compiler output, storage layout and recorded runtime. Deployment transaction: `0x3a271ea21a2616491a50c22b21a3a2819445aaca51cd1389283b7958a6aa60a0`; compiler: `0.8.35+commit.47b9dedd`. Mappings `_binStates`, `_binTotalShares`, `_positionBinShares` are at slots **4, 5, 6**. Reserves occupy uint104 fields at bit offsets 0 and 104. Liquidity events index owner and salt, with `int256[]` bins, signed scaled reserve deltas and `uint256[]` share amounts.

Pool runtime keccak256, pinned against independently stored on-chain bytecode:

```text
0x1300c46127d3579e077836f83ff5935fe2550e1a79ff2567ad6b610d9d21db7c
```

Liquidity changes execute through linked `LiquidityLib` at `0xe0b1576ac63a582E6740a7e1dCfBBEf730539CD4`. Its [separate source and runtime evidence](https://sourcify.dev/server/v2/contract/1/0xe0b1576ac63a582E6740a7e1dCfBBEf730539CD4?fields=all) matched live code. This library is also pinned because the pool runtime embeds its address, rather than its code:

```text
0x11b5f5a0ca47a5649216a19ce5b7485da3d715a5d7c48c46155b44a3096ce683
```

Sourcify reports `match` rather than `exact_match`; recorded on-chain bytecode nevertheless equals live bytecode byte for byte. The deployed DataProvider's source was unavailable for independent verification. Its observed runtime hash was `0x79d580eec7f65f2bf1b1e4c5ab7a38868074851ba5405aff3c102c58667d116e`. The SDK proof establishes behavioral agreement for this snapshot, not lens source verification.

Removal floors `reserve_scaled * shares / total_shares` per bin, sums scaled claims within each salt, then floors conversion to native units. This models one complete removal per salt. LP fees retained in reserves are included; platform fees are excluded from those reserves. Adding another LP fee balance would double-count it. Before/after removal extension order words are zero for this pool; no withdrawal transaction was executed.

