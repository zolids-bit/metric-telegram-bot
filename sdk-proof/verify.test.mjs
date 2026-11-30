/** All fixtures are synthetic and offline; no financial proof artifacts are written. */
import assert from 'node:assert/strict';
import test from 'node:test';
import { keccak256 } from 'viem';
import { getAddressesOrThrow } from '@metric.xyz/metric-omm-sdk-v1';
import { parseSnapshot, replaySnapshot, verifySnapshot } from './verify.mjs';

const addresses = getAddressesOrThrow(1);
const HASH = '0x' + 'ab'.repeat(32);
const POOL = '0x' + '11'.repeat(20);
const OWNER = '0x' + '22'.repeat(20);
const TOKEN0 = '0x' + '33'.repeat(20);
const TOKEN1 = '0x' + '44'.repeat(20);
const CODE = '0x6000';
const SHARES = 9007199254740993n;
const SALT = (1n << 79n) + 17n;

function fixture() {
  const snapshot = {
    chain_id: 1, status: 'direct_owner_share_replay_matched',
    pool: POOL, wallet: OWNER, block: 100, block_hash: HASH,
    pool_info: {
      factory: addresses.factory, runtime_code_hash: keccak256(CODE),
      lowest_bin: -10, highest_bin: 10,
      token0: { address: TOKEN0, symbol: 'WETH', decimals: 18, scale: '1' },
      token1: { address: TOKEN1, symbol: 'USDC', decimals: 6, scale: '1000000000000' },
    },
    event_bin_rows: [
      { event: 'LiquidityAdded', salt: SALT.toString(), bin: -4, shares_delta: SHARES.toString() },
      { event: 'LiquidityAdded', salt: 9, bin: 2, shares_delta: '4' },
      { event: 'LiquidityRemoved', salt: 9, bin: 2, shares_delta: '-4' },
    ],
    active_bins: [{
      salt: SALT.toString(), bin: -4, shares: SHARES.toString(),
      total_bin_shares: SHARES.toString(),
      bin_reserve0_scaled: '101', bin_reserve1_scaled: '202',
      claim0_scaled: '101', claim1_scaled: '202',
    }],
    estimated_full_removal_amounts: {
      WETH: { native_units: '101', amount: '0.000000000000000101' },
      USDC: { native_units: '0', amount: '0' },
    },
  };
  const contractReads = [];
  let snapshotReads = 0;
  const client = {
    getChainId: async () => 1,
    getBlock: async (parameters) => {
      if (parameters.blockTag === 'finalized') return { number: 110n, hash: HASH };
      assert.equal(parameters.blockNumber, 100n);
      snapshotReads++;
      return { number: 100n, hash: HASH };
    },
    getCode: async (parameters) => {
      assert.equal(parameters.blockNumber, 100n);
      return CODE;
    },
    readContract: async (parameters) => {
      assert.equal(parameters.blockNumber, 100n, 'Every SDK read must use the snapshot block');
      contractReads.push(parameters);
      switch (parameters.functionName) {
        case 'isPool': return true;
        case 'getImmutables': return {
          factory: addresses.factory, token0: TOKEN0, token1: TOKEN1,
          token0ScaleMultiplier: 1n, token1ScaleMultiplier: 1000000000000n,
          lowestBin: -10n, highestBin: 10n,
        };
        case 'positionBinShares': {
          assert.equal(parameters.args.length, 4, 'The owner overload is required');
          const [, owner, salt, bin] = parameters.args;
          assert.equal(owner.toLowerCase(), OWNER);
          if (salt === SALT && bin === -4) return SHARES;
          assert.equal(salt, 9n);
          assert.equal(bin, 2);
          return 0n;
        }
        case 'binStates':
          return ['0x' + (101n | (202n << 104n)).toString(16).padStart(64, '0')];
        case 'binTotalShares':
          return ['0x' + SHARES.toString(16).padStart(64, '0')];
        default: assert.fail('Unexpected SDK contract read');
      }
    },
  };
  return { snapshot, client, contractReads, snapshotReads: () => snapshotReads };
}

test('official SDK compares exact large integers, negative bins, and closed keys at one block', async () => {
  const { snapshot, client, contractReads, snapshotReads } = fixture();
  const parsed = parseSnapshot(JSON.stringify(snapshot));
  const evidence = await verifySnapshot(parsed, client);
  assert.equal(evidence.status, 'official_sdk_snapshot_matched');
  assert.equal(evidence.discovered_position_keys_checked, 2);
  assert.equal(evidence.active_position_keys_checked, 1);
  assert.equal(evidence.closed_position_keys_checked, 1);
  assert.equal(evidence.bin_states_checked, 1);
  assert.equal(evidence.full_removal_amounts_matched, true);
  assert.deepEqual(evidence.estimated_full_removal_native_units, { WETH: '101', USDC: '0' });
  assert.equal(snapshotReads(), 2);
  assert.equal(contractReads.filter((read) => read.functionName === 'positionBinShares').length, 2);
});

test('unsafe JSON numeric integers fail instead of silently rounding', () => {
  assert.throws(() => parseSnapshot('{"shares":9007199254740993}'),
                { code: 'UnsafeSnapshotNumber' });
  assert.equal(parseSnapshot('{"shares":"9007199254740993"}').shares, '9007199254740993');
});

test('incompatible lens position reads cannot report success', async () => {
  const { snapshot, client } = fixture();
  const original = client.readContract;
  client.readContract = async (parameters) => parameters.functionName === 'positionBinShares'
    ? 0n : original(parameters);
  await assert.rejects(verifySnapshot(snapshot, client), { code: 'SDKPositionSharesMismatch' });
});

test('a mismatched SDK bin reserve cannot report success', async () => {
  const { snapshot, client } = fixture();
  const original = client.readContract;
  client.readContract = async (parameters) => parameters.functionName === 'binStates'
    ? ['0x' + (102n | (202n << 104n)).toString(16).padStart(64, '0')]
    : original(parameters);
  await assert.rejects(verifySnapshot(snapshot, client), { code: 'SDKBinStateMismatch' });
});

test('block hash must still match after all SDK reads', async () => {
  const { snapshot, client } = fixture();
  const original = client.getBlock;
  let reads = 0;
  client.getBlock = async (parameters) => {
    const result = await original(parameters);
    if (parameters.blockNumber !== undefined && ++reads === 2) {
      return { ...result, hash: '0x' + 'cd'.repeat(32) };
    }
    return result;
  };
  await assert.rejects(verifySnapshot(snapshot, client), { code: 'SnapshotBlockChanged' });
});

test('altered aggregate native totals cannot report SDK success', async () => {
  const { snapshot, client, contractReads } = fixture();
  snapshot.estimated_full_removal_amounts.WETH.native_units = '102';
  await assert.rejects(verifySnapshot(snapshot, client), { code: 'RemovalNativeAmountMismatch' });
  assert.equal(contractReads.length, 0, 'Tampered totals fail before any RPC read');
});

test('altered decimal amount text cannot report SDK success', async () => {
  const { snapshot, client } = fixture();
  snapshot.estimated_full_removal_amounts.WETH.amount = '1.000000000000000101';
  await assert.rejects(verifySnapshot(snapshot, client), { code: 'RemovalDecimalAmountMismatch' });
  snapshot.estimated_full_removal_amounts.WETH.amount = '1e-18';
  await assert.rejects(verifySnapshot(snapshot, client), { code: 'InvalidRemovalDecimalAmount' });
});

test('full removal floors scaled totals per salt instead of per bin or globally', () => {
  const { snapshot } = fixture();
  snapshot.event_bin_rows = [
    { event: 'LiquidityAdded', salt: 7, bin: -4, shares_delta: '2' },
    { event: 'LiquidityAdded', salt: 7, bin: 3, shares_delta: '2' },
    { event: 'LiquidityAdded', salt: 9, bin: -4, shares_delta: '2' },
  ];
  snapshot.active_bins = [
    { salt: 7, bin: -4, shares: '2', total_bin_shares: '4',
      bin_reserve0_scaled: '101', bin_reserve1_scaled: '1500000000001',
      claim0_scaled: '50', claim1_scaled: '750000000000' },
    { salt: 7, bin: 3, shares: '2', total_bin_shares: '2',
      bin_reserve0_scaled: '9', bin_reserve1_scaled: '750000000000',
      claim0_scaled: '9', claim1_scaled: '750000000000' },
    { salt: 9, bin: -4, shares: '2', total_bin_shares: '4',
      bin_reserve0_scaled: '101', bin_reserve1_scaled: '1500000000001',
      claim0_scaled: '50', claim1_scaled: '750000000000' },
  ];
  snapshot.estimated_full_removal_amounts = {
    WETH: { native_units: '109', amount: '0.000000000000000109' },
    USDC: { native_units: '1', amount: '0.000001' },
  };
  assert.deepEqual(replaySnapshot(snapshot).removalNativeUnits, { WETH: '109', USDC: '1' });
  // Per-bin conversion would return zero; global conversion would return two.
  snapshot.estimated_full_removal_amounts.USDC.native_units = '0';
  assert.throws(() => replaySnapshot(snapshot), { code: 'RemovalNativeAmountMismatch' });
  snapshot.estimated_full_removal_amounts.USDC.native_units = '2';
  assert.throws(() => replaySnapshot(snapshot), { code: 'RemovalNativeAmountMismatch' });
});

test('decimal amount comparison preserves integers above the JavaScript safe range', () => {
  const { snapshot } = fixture();
  const raw = 9007199254740993n;
  snapshot.active_bins[0].bin_reserve0_scaled = raw.toString();
  snapshot.active_bins[0].claim0_scaled = raw.toString();
  snapshot.estimated_full_removal_amounts.WETH = {
    native_units: raw.toString(), amount: '0.009007199254740993',
  };
  assert.equal(replaySnapshot(snapshot).removalNativeUnits.WETH, raw.toString());
  snapshot.estimated_full_removal_amounts.WETH.amount = '0.009007199254740992';
  assert.throws(() => replaySnapshot(snapshot), { code: 'RemovalDecimalAmountMismatch' });
});
