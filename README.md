# Metric Mainnet Telegram reports

Read-only retrieval and receipt-backed USD reporting for direct-owner WETH/USDC positions on Ethereum Mainnet. Live chain retrieval and an independent official SDK cross-check passed before accounting was implemented. The first real-data sample was successfully delivered to the configured private Telegram chat on **30 November 2026, Hong Kong time**. The approved private GitHub cloud configuration schedules reports for **08:00 HKT / 00:00 UTC** in [zolids-bit/metric-telegram-bot](https://github.com/zolids-bit/metric-telegram-bot). No signing or private wallet keys are used.

**Cloud deployment is enabled and verified.** The [end-to-end cloud test](https://github.com/zolids-bit/metric-telegram-bot/actions/runs/46337817572) passed on 30 November 2026, including live Mainnet/SDK checks, Telegram delivery and private SQLite history backup. The next scheduled report is **1 December 2026 at 08:00 HKT**. The user's PC does not need to stay on; GitHub may delay scheduled starts.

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

## Run step by step in Windows PowerShell

1. Open this repository in VS Code. Use Python 3.12+ and Node.js 22+. Create the virtual environment and install dependencies:

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   npm.cmd ci --prefix sdk-proof --ignore-scripts --no-audit --no-fund
   ```

   The validated environment used Python 3.12.10, web3.py 7.16.0 and Node.js 25.7.0. The `py` launcher selected an inaccessible Windows Store installation; calling `python` directly worked. Explicit virtual-environment paths avoid activation. `npm.cmd` avoids the local PowerShell policy restriction on `npm.ps1`.

2. Create local configuration only if it does not already exist:

   ```powershell
   if (!(Test-Path .env)) { Copy-Item .env.example .env }
   ```

   The example contains public addresses and a public RPC. Keep any provider credentials inside local `.env`; no wallet key or seed phrase is required. The deployment block is **26,197,892**. A blank `POOL_DEPLOYMENT_BLOCK` uses the same pinned value.

3. Run offline tests and check installed dependencies:

   ```powershell
   .\.venv\Scripts\python.exe -m unittest discover -s tests -v
   .\.venv\Scripts\python.exe -m pip check
   npm.cmd test --prefix sdk-proof
   ```

   The original validation passed **43 Python tests and 5 SDK proof tests**; receipt, price, accounting, persistence and delivery tests have since been added, with no broken Python requirements. Offline financial fixtures are explicitly synthetic test data and never become wallet results.

4. Verify pool identity and reproduce the independent source evidence:

   ```powershell
   .\.venv\Scripts\python.exe main.py --pool-only
   .\.venv\Scripts\python.exe verify_source.py
   ```

   Pool verification checks chain ID, pinned pool and linked-library runtime hashes, official factory registration, tokens, scales and finalized block consistency. Source verification downloads Sourcify evidence, compares recorded bytecode with live code, checks compiler storage layout and ABIs, and validates the deployment receipt and historical bytecode boundary. It writes `data/source-proof-<block>.json` after success.

5. Retrieve the wallet positions and check that exact file with the official SDK:

   ```powershell
   .\.venv\Scripts\python.exe main.py
   $snapshot = Get-ChildItem data/position-*.json |
       Where-Object { $_.BaseName -notlike '*-sdk' } |
       Sort-Object LastWriteTime -Descending |
       Select-Object -First 1
   node --env-file=.env sdk-proof/verify.mjs $snapshot.FullName
   ```

   Python prints its saved snapshot path. The SDK command writes a sibling `*-sdk.json` only after agreement, recording the snapshot SHA-256, dependency-lock SHA-256 and observed lens runtime hash. Rerun the SDK check after replacing its Python snapshot. To compare another provider at the audited block:

   ```powershell
   .\.venv\Scripts\python.exe main.py --block 26521987
   ```

   Large integers outside JavaScript's safe range are decimal strings in JSON. This preserves exact salts, shares and scaled amounts. Snapshot filenames include pool, wallet and block. Results are written atomically; `.env`, dependency directories and local data are ignored by version control.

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

## Repository map

- `config.py`: environment configuration and address validation.
- `deployment.py`: public pinned deployment/SDK evidence; only this exact pool is supported.
- `blockchain.py`: Mainnet connection, sanitized retries, pinned calls, deployment discovery utility and adaptive log scanning.
- `metric_data.py`: identity checks, event decoding, storage keys and reserve claims.
- `arithmetic.py`: integer replay, reserve unpacking, flooring and decimal formatting.
- `main.py`: finalized snapshots, reconciliation, exact JSON and atomic writes.
- `verify_source.py`: reproducible compiler-layout, ABI, runtime and deployment validation.
- `sdk-proof/`: pinned official SDK dependencies, independent cross-check and 9 offline tests.
- `tests/`: 127 Python tests covering arithmetic, ABI, keys, identity, receipts, pricing, accounting, persistence and delivery.
- `pricing.py` and `accounting.py`: validated historical USD marks, receipt-backed contributions, lifetime PnL and changes since the previous daily report.
- `reconciliation.py`: verified receipts, calldata, actual token transfers, native wrapping/refunds and tracked liquidity gas.
- `report.py` and `report_store.py`: report generation and private SQLite snapshots/delivery state.
- `telegram_bot.py`: sanitized Telegram destination validation and acknowledged delivery.
- `cloud_state.py`: private Git state-branch SQLite restore and backup.
- `.github/workflows/daily-report.yml`: prepared 08:00 HKT cloud schedule, manual preview and setup-test options.
- `data/`: ignored local proof artifacts and downloaded public source evidence.

## Scope and next gate

This verifies discovered **direct-owner** positions in this pool at the recorded block. Vaults, wrappers and other pools need separate discovery. Replay matching cannot prove completeness if a provider omits an entire position history. A second independent full-history source and dashboard comparison remain production checks. This is an integration/source-compatibility audit, not a comprehensive contract security audit.

Public RPC capabilities vary. PublicNode served finalized reads but rejected historical code/log queries. dRPC served historical code but rejected the tested log query. `https://rpc.mevblocker.io` supported the full run with 5,000-block log windows; its reported range limit was 10,000. The scanner shrinks failed windows, but persistent authentication/unsupported-method failures require changing provider. A failed scan or missing direct-owner history is never a zero balance.

Live retrieval and the SDK comparison passed first. The user then authorized receipt reconciliation, pricing, USD reporting, Telegram delivery and private cloud preparation. Actual receipts now reconcile all three known liquidity transactions, including the native deposit's refund. Unknown routers, mixed liquidity operations, sponsored transactions, swaps and ambiguous native flows stop reporting instead of being guessed. Dashboard comparison and independent event-history completeness remain production checks.

## Generate a report

```powershell
# Local preview: collect fresh finalized positions, verify SDK, reconcile receipts and fetch prices.
.\.venv\Scripts\python.exe report.py
# One acknowledged Telegram sample without consuming the same date's scheduled delivery.
.\.venv\Scripts\python.exe report.py --send --setup-test
# Scheduled daily mode; duplicate acknowledged reports for the same HKT date are suppressed.
.\.venv\Scripts\python.exe report.py --send
```

Each report uses historical DeFiLlama quotes for both WETH and USDC at the snapshot and transaction timestamps. USDC is priced explicitly. Missing, stale, malformed or low-confidence quotes stop the report; there is no invented price or peg fallback. [Official historical pricing API](https://api-docs.defillama.com/llms-free.txt).

Lifetime PnL equals estimated liquidity value plus historical USD withdrawals minus historical USD deposits. Liquidity transaction gas is shown separately and valued at the transaction's WETH price. The after-gas figure excludes approval and failed-transaction gas, which are outside the discovered liquidity-event scope. LP fees remain included in reserves and are not attributed as a separate earned-fee number.

The report also shows **ETH weighted average price at investment**: the sum of each positive ETH/WETH deposit amount multiplied by its historical ETH USD price, divided by total ETH/WETH deposited. This lifetime statistic includes deposits to subsequently closed positions. USDC contributions, withdrawals and gas are excluded from its weighting. It describes ETH prices when liquidity was invested, not the wallet's ETH acquisition or tax cost basis. No ETH/WETH deposits produces `N/A`, never an invented price.

The first daily report has no previous daily baseline, so daily change is unavailable until a second successful daily snapshot. Later changes subtract net deposits/withdrawals since the previous report. The period is labelled with its actual opening timestamp rather than calling a missing or multi-day interval a 24-hour return. Setup samples do not become daily baselines.

Financial evidence is saved under ignored `data/reports/`. SQLite state is `data/metric.sqlite3`; it stores exact snapshots, accounting and delivery status, never RPC or Telegram credentials. The cloud helper persists only that database on a private `metric-state` branch. It does not use expiring workflow artifacts as the historical database.

Before a send, the report commits `sending` state. A confirmed Telegram acknowledgement becomes `sent`; a definite rejection becomes `failed`. A timeout or malformed acknowledgement becomes `unknown` and is not automatically resent. GitHub serializes jobs and attempts to persist state even after failures. Telegram delivery and a Git push cannot be atomic; a runner termination or failed state push needs review before manually rerunning a send.

The prepared workflow runs on a private repository's default branch only. GitHub secrets provide the RPC URL, wallet/pool addresses and Telegram token/chat ID. Local `.env` is never uploaded. Manual runs default to a dry preview; a manual send defaults to a setup test. Scheduled runs request 08:00 HKT, although GitHub may delay their start. The approved schedule is `0 0 * * *` (00:00 UTC / 08:00 HKT) on the default branch. Your PC can be off. [View workflow runs](https://github.com/zolids-bit/metric-telegram-bot/actions/workflows/daily-report.yml).


## Cloud operations

The private source repository holds application code and public deployment evidence. Repository secrets hold `ETHEREUM_RPC_URL`, `POOL_ADDRESS`, `WALLET_ADDRESS`, `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`; `.env` remains local. Financial snapshots persist privately on the separate `metric-state` branch.

To check delivery, open the workflow runs link above. Manual workflow runs default to a preview without sending; set `send=true` and leave `setup_test=true` for a separate test message. Scheduled daily sends use their own HKT-date delivery key. An uncertain Telegram acknowledgement is never blindly retried. A failed state push or interrupted send needs review before a manual rerun.

GitHub schedules request an 08:00 HKT start and may be delayed; the message records the finalized snapshot's actual as-of time. Standard Ubuntu GitHub-hosted runners are used, with a 30-minute job timeout and no paid runner or billing setting changes.
