"""Verified daily Metric report; defaults to a local preview without Telegram."""

import argparse
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import logging
from pathlib import Path
import subprocess

from accounting import build_accounting
from blockchain import connect
from config import load_config
from main import check_snapshot, collect_snapshot, exact_json, save_snapshot
from pricing import PriceClient
from reconciliation import reconcile_history
from report_store import DeliveryStateError, ReportStore, scope_key
from telegram_bot import TelegramError, send_message
from web3 import Web3


ROOT = Path(__file__).parent
HKT = timezone(timedelta(hours=8), 'HKT')


def usd(value, signed=False):
    value = Decimal(value)
    prefix = '-' if value < 0 else ('+' if signed and value > 0 else '')
    return f'{prefix}${abs(value):,.2f}'


def render_report(snapshot, accounting, *, sample=False):
    moment = datetime.fromisoformat(snapshot['block_time_utc']).astimezone(HKT)
    lines = [
        'Metric WETH/USDC — ' + ('sample report' if sample else 'daily report'),
        f"As of {moment:%d %b %Y %H:%M} HKT | finalized block {snapshot['block']:,}",
        f"Wallet {snapshot['wallet'][:8]}…{snapshot['wallet'][-4:]}",
        '',
        f"Estimated liquidity value: {usd(accounting['liquidity_value_usd'])}",
    ]
    for symbol in ('WETH', 'USDC'):
        amount = snapshot['estimated_full_removal_amounts'][symbol]['amount']
        lines.append(f'{symbol}: {amount}')
    lines += [
        f"Active position bins: {len(snapshot['active_bins'])}",
        '',
        f"Deposits to date: {usd(accounting['deposits_usd'])}",
        f"Withdrawals to date: {usd(accounting['withdrawals_usd'])}",
        f"Net capital contributed: {usd(accounting['net_contributions_usd'])}",
    ]
    investment_price = accounting.get('eth_weighted_average_investment_price_usd')
    lines.append('ETH weighted average price at investment: ' +
                 ('N/A (no ETH/WETH deposited)' if investment_price is None else usd(investment_price)))
    lines += [
        f"Total PnL before gas: {usd(accounting['pnl_before_gas_usd'], True)}",
        f"Tracked liquidity gas: {usd(accounting['tracked_gas_usd'])}",
        f"PnL after tracked gas: {usd(accounting['pnl_after_tracked_gas_usd'], True)}",
    ]
    period = accounting.get('period')
    if period is None:
        lines += ['', 'Change since last daily report: available after the next daily snapshot.']
    else:
        opening = datetime.fromisoformat(period['from_time_utc']).astimezone(HKT)
        lines += ['', f'Change since {opening:%d %b %H:%M} HKT, adjusted for deposits/withdrawals:',
                  f"PnL after tracked gas: {usd(period['pnl_after_tracked_gas_usd'], True)}"]
    lines += [
        '',
        'Sources: Ethereum receipts, verified Metric pool storage, DeFiLlama historical USD prices.',
        'LP fees are included in reserves. Approval/failed-transaction gas is excluded.',
        'Direct-owner pool positions only; amounts are reserve estimates.',
    ]
    return '\n'.join(lines)


def verify_sdk(path):
    try:
        result = subprocess.run(['node', str(ROOT / 'sdk-proof' / 'verify.mjs'), str(path)],
                                cwd=ROOT, capture_output=True, timeout=300, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError('Official SDK cross-check could not complete; no report sent') from None
    if result.returncode:
        raise RuntimeError('Official SDK cross-check failed; no report sent')
    evidence_path = path.with_name(path.stem + '-sdk.json')
    evidence = json.loads(evidence_path.read_text(encoding='utf-8'))
    lock_hash = hashlib.sha256((ROOT / 'sdk-proof' / 'package-lock.json').read_bytes()).hexdigest()
    if (evidence.get('status') != 'official_sdk_snapshot_matched'
            or evidence.get('full_removal_amounts_matched') is not True
            or evidence.get('snapshot_sha256') != hashlib.sha256(path.read_bytes()).hexdigest()
            or evidence.get('sdk_lock_sha256') != lock_hash):
        raise RuntimeError('Official SDK evidence does not bind to this snapshot and lockfile')
    return evidence


def require_fresh(snapshot, now=None):
    now = now or datetime.now(timezone.utc)
    moment = datetime.fromisoformat(snapshot['block_time_utc'])
    age = (now - moment).total_seconds()
    if age < -60 or age > 3600:
        raise RuntimeError('Snapshot is too old or future-dated for live delivery')


def deliver(store, snapshot, accounting, message, day, *, setup_test=False):
    run_type = 'setup_test' if setup_test else 'daily'
    identity = store.prepare(snapshot, accounting, message, day, run_type)
    # Commit before the network request: an interrupted or ambiguous send must
    # never be blindly retried as though Telegram definitely received nothing.
    store.begin_delivery(identity)
    try:
        acknowledgement = send_message(message)
    except TelegramError as error:
        store.fail_delivery(identity, error.uncertain)
        raise
    store.finish_delivery(identity, acknowledgement)


def run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--send', action='store_true', help='Send the verified report to configured Telegram')
    parser.add_argument('--setup-test', action='store_true', help='Send one sample without consuming today\'s scheduled delivery')
    parser.add_argument('--snapshot', type=Path, help='Use an existing snapshot for a preview/setup test')
    parser.add_argument('--block', type=int, help='Choose an already finalized block for a local preview')
    parser.add_argument('--audit', action='store_true', help='Also run the independent official SDK cross-check (requires Node)')
    args = parser.parse_args()
    if args.setup_test and not args.send:
        parser.error('--setup-test requires --send')
    if args.send and (args.block is not None or (args.snapshot and not args.setup_test)):
        parser.error('historical inputs cannot be used for a scheduled report')
    if args.snapshot and args.block is not None:
        parser.error('choose either --snapshot or --block')
    cfg = load_config()
    day = datetime.now(HKT).date().isoformat()
    with ReportStore(ROOT / 'data' / 'metric.sqlite3') as store:
        scope = f'1:{cfg.pool.lower()}:{cfg.wallet.lower()}'
        mode = 'setup_test' if args.setup_test else 'daily'
        status = store.delivery_status(scope, day, mode)
        if args.send and status == 'sent':
            print('This report has already been delivered; no duplicate sent.')
            return
        if args.send and status in ('sending', 'unknown'):
            raise DeliveryStateError('Prior delivery is uncertain; manual review required before resend')
        checkpoint = None if args.audit or args.snapshot or args.block is not None else store.checkpoint(scope)
        w3 = connect(cfg.rpc_url)
        if args.snapshot:
            path = args.snapshot.resolve()
            snapshot = json.loads(path.read_text(encoding='utf-8-sig'))
            if (snapshot['pool'].lower() != cfg.pool.lower()
                    or snapshot['wallet'].lower() != cfg.wallet.lower()):
                raise RuntimeError('Snapshot does not match the configured pool and wallet')
        else:
            snapshot = collect_snapshot(cfg, args.block, w3=w3,
                                        checkpoint=None if checkpoint is None else checkpoint['snapshot'])
            path = save_snapshot(snapshot)
        if args.send:
            require_fresh(snapshot)
        proof = None
        if args.audit or args.snapshot:
            logging.info('Verifying snapshot with the official SDK')
            proof = verify_sdk(path)
        logging.info('Reconciling actual liquidity receipts and native refunds')
        flows = reconcile_history(w3, snapshot, checkpoint)
        previous = store.previous(scope_key(snapshot), int(snapshot['block']))
        prices = PriceClient()
        if checkpoint is not None:
            prices.seed(checkpoint['accounting']['flow_valuations'])
        accounting = build_accounting(snapshot, flows, prices, previous)
        check_snapshot(w3, int(snapshot['block']), Web3.to_bytes(hexstr=snapshot['block_hash']))
        message = render_report(snapshot, accounting, sample=args.setup_test or not args.send)
        directory = ROOT / 'data' / 'reports'
        directory.mkdir(parents=True, exist_ok=True)
        stem = f"report-{cfg.wallet.lower()}-{snapshot['block']}"
        output = {'snapshot': snapshot, 'sdk_proof': proof, 'accounting': accounting,
                  'message': message, 'generated_utc': datetime.now(timezone.utc).isoformat()}
        destination = directory / (stem + '.json')
        temporary = destination.with_suffix('.tmp')
        temporary.write_text(json.dumps(exact_json(output), indent=2), encoding='utf-8')
        temporary.replace(destination)
        (directory / (stem + '.txt')).write_text(message + '\n', encoding='utf-8')
        if args.send:
            require_fresh(snapshot)
            deliver(store, snapshot, accounting, message, day, setup_test=args.setup_test)
            print('Verified sample sent to Telegram.' if args.setup_test else 'Verified daily report sent to Telegram.')
        print(message)
        print(f'Local evidence: {destination}')


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    try:
        run()
    except Exception as error:
        # All third-party error text is suppressed: RPC and Telegram exceptions
        # may embed credential-bearing URLs, payloads or headers.
        print(f'Report failed ({type(error).__name__}); no successful delivery reported.')
        raise SystemExit(1) from None
