# Metric Telegram reports

A read-only bot that checks your Metric WETH/USDC liquidity, calculates USD performance, and sends a Telegram report. It cannot trade or move funds and needs no wallet private key.

## Daily operation

The private [GitHub workflow](https://github.com/zolids-bit/metric-telegram-bot/actions/workflows/daily-report.yml) requests **08:00 HKT** each day. Your PC can be off. GitHub's scheduled triggers have been arriving late; reducing API calls shortens the job but does not fix GitHub's scheduling delays.

Each run:

1. Loads the last verified history from the existing private SQLite database.
2. Fetches only new liquidity events and reconciles only new transactions.
3. Reads current finalized pool shares/reserves and fetches one current-time WETH/USDC price response.
4. Reuses verified historical transaction prices, calculates the report, sends it and saves its delivery status.

The first run performs a full history scan. Cached history is checked against its canonical block hash; current shares must still match the full event replay. Pool/library code hashes, token identity, exact integer arithmetic, price validation and duplicate-send protection remain enforced. Unknown transaction routes or inconsistent data stop the report instead of producing estimates from missing data.

The normal daily job uses **Python only**. Node and the official SDK are optional audit tools. Tests and SDK installation run in CI when source changes, rather than every morning.

## Run locally

Windows PowerShell, from this folder:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (!(Test-Path .env)) { Copy-Item .env.example .env }
.\.venv\Scripts\python.exe report.py
```

This produces a local preview without sending. To send one setup sample:

```powershell
.\.venv\Scripts\python.exe report.py --send --setup-test
```

Daily sends use `report.py --send`. Confirmed sends are limited to once per HKT date; setup samples have a separate daily key. Missing or uncertain Telegram acknowledgements are not blindly resent. The normal report stops before RPC/pricing/Telegram calls when that day's delivery is already recorded.

Reports are saved under ignored `data/reports/`; SQLite history is `data/metric.sqlite3`. In the cloud, `cloud_state.py` restores and saves only this database on the private `metric-state` branch. No new storage service or cache database is required.

## Configure

- **Local runs:** edit `.env` using `.env.example` as the guide. Never paste credentials into chat or commit `.env`.
- **Cloud runs:** update repository **Settings ? Secrets and variables ? Actions**. Settings are `ETHEREUM_RPC_URL`, `WALLET_ADDRESS`, `POOL_ADDRESS`, `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`. Editing local `.env` does not update cloud secrets.
- **Time:** `.github/workflows/daily-report.yml` uses UTC; `0 0 * * *` requests 08:00 HKT.
- **Report wording:** `render_report()` in `report.py`.
- **Calculations:** `accounting.py`. Push source changes to `main` to update the cloud.
- **Manual cloud preview:** open the workflow link and choose **Run workflow**, leaving `send` off. For a sample message enable `send` and leave `setup_test` on.

Only the audited WETH/USDC pool is supported; changing pools requires source validation.

## What the numbers mean

PnL = estimated liquidity value + historical USD withdrawals ? historical USD deposits. The report also subtracts tracked successful liquidity-transaction gas separately; approval and failed-transaction gas are excluded. LP fees are included in reserves, without an invented separate fee total. USDC has an observed price rather than an assumed $1 peg.

The ETH investment price is weighted by the ETH/WETH amount deposited across all recorded investments, including closed positions. Withdrawals, USDC and gas do not weight this statistic; it is not the wallet's acquisition cost or tax basis. Daily change starts after two successful daily reports and uses the actual interval between snapshots.

## Audit and tests

The initial live integration and official SDK cross-check were verified before accounting was enabled. Public source/hash evidence is in [docs/CONTRACT_AUDIT.md](docs/CONTRACT_AUDIT.md).

For a fresh full-history scan and independent SDK cross-check (requires Node 22+):

```powershell
npm.cmd ci --prefix sdk-proof --ignore-scripts --no-audit --no-fund
.\.venv\Scripts\python.exe report.py --audit
```

`--audit` bypasses saved history and historical-price reuse. Existing snapshot previews also use the SDK to validate the file. `verify_source.py` independently checks Sourcify source/runtime evidence when needed.

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
npm.cmd test --prefix sdk-proof
```

The `Tests` workflow runs these checks on pushes to `main` and pull requests. All offline financial fixtures are explicitly synthetic. Live report values come from Mainnet and source-stamped historical quotes.
