/**
 * Compare a successful Python diagnostic with Metric's official SDK at the same block.
 * Only a public client is constructed. No prices, signing, or transactions are used.
 * Run from the repository root:
 *   node --env-file=.env sdk-proof/verify.mjs data/<position-snapshot>.json
 */
import { readFile, writeFile, rename, unlink } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { dirname, join, parse, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createPublicClient, getAddress, http, keccak256 } from 'viem';
import { mainnet } from 'viem/chains';
import {
  getAddressesOrThrow,
  getBinStatesScaled,
  getPoolImmutables,
  getPositionBinSharesFromDataProvider,
  MetricOmmPoolFactoryAbi,
} from '@metric.xyz/metric-omm-sdk-v1';

const SDK_VERSION = '0.7.4';
const MAX_UINT256 = (1n << 256n) - 1n;

export class VerificationError extends Error {
  constructor(code) {
    super(code);
    this.name = 'VerificationError';
    this.code = code;
  }
}

function requireTrue(condition, code) {
  if (!condition) throw new VerificationError(code);
}

// Reject rounded JSON numbers before any comparisons. Large integers must be strings.
export function parseSnapshot(text) {
  return JSON.parse(text, (_key, value) => {
    if (typeof value === 'number') {
      requireTrue(Number.isSafeInteger(value), 'UnsafeSnapshotNumber');
    }
    return value;
  });
}

function integer(value) {
  requireTrue(
    typeof value === 'bigint'
      || (typeof value === 'number' && Number.isSafeInteger(value))
      || (typeof value === 'string' && /^-?(0|[1-9]\d*)$/.test(value)),
    'InvalidSnapshotInteger',
  );
  return BigInt(value);
}

function unsigned(value) {
  const result = integer(value);
  requireTrue(result >= 0n && result <= MAX_UINT256, 'InvalidUnsignedSnapshotInteger');
  return result;
}

function positionIdentity(row) {
  const salt = unsigned(row.salt);
  const bin = integer(row.bin);
  requireTrue(salt < (1n << 80n) && bin >= -32768n && bin <= 32767n,
              'InvalidPositionIdentity');
  return { key: `${salt}:${bin}`, salt, bin: Number(bin) };
}

function decimalNativeUnits(amount, decimals) {
  requireTrue(typeof amount === 'string' && /^(0|[1-9]\d*)(\.\d+)?$/.test(amount),
              'InvalidRemovalDecimalAmount');
  const [whole, rawFraction = ''] = amount.split('.');
  const fraction = rawFraction.replace(/0+$/, '');
  requireTrue(fraction.length <= decimals, 'RemovalDecimalPrecisionMismatch');
  return BigInt(whole) * (10n ** BigInt(decimals))
    + BigInt(fraction.padEnd(decimals, '0') || '0');
}

function verifyRemovalAmounts(snapshot, perSalt) {
  const expected = snapshot.estimated_full_removal_amounts;
  requireTrue(expected && typeof expected === 'object' && !Array.isArray(expected),
              'MissingRemovalAmounts');
  const nativeUnits = {};
  for (const index of [0, 1]) {
    const token = snapshot.pool_info?.[`token${index}`];
    requireTrue(token && typeof token.symbol === 'string' && token.symbol.length > 0
      && !Object.hasOwn(nativeUnits, token.symbol)
      && Number.isSafeInteger(token.decimals) && token.decimals >= 0 && token.decimals <= 18,
      'InvalidRemovalTokenIdentity');
    const scale = unsigned(token.scale);
    requireTrue(scale === 10n ** BigInt(18 - token.decimals), 'InvalidRemovalTokenScale');
    const total = [...perSalt.values()].reduce((sum, claims) => sum + claims[index] / scale, 0n);
    const amount = expected[token.symbol];
    requireTrue(amount && unsigned(amount.native_units) === total, 'RemovalNativeAmountMismatch');
    if (Object.hasOwn(amount, 'amount')) {
      requireTrue(decimalNativeUnits(amount.amount, token.decimals) === total,
                  'RemovalDecimalAmountMismatch');
    }
    nativeUnits[token.symbol] = total.toString();
  }
  requireTrue(Object.keys(expected).length === 2
    && Object.keys(expected).every((symbol) => Object.hasOwn(nativeUnits, symbol)),
    'UnexpectedRemovalToken');
  return nativeUnits;
}

export function replaySnapshot(snapshot) {
  requireTrue(snapshot?.chain_id === 1
    && snapshot.status === 'direct_owner_share_replay_matched'
    && Array.isArray(snapshot.event_bin_rows)
    && Array.isArray(snapshot.active_bins), 'IncompletePythonSnapshot');
  const replay = new Map();
  for (const row of snapshot.event_bin_rows) {
    const identity = positionIdentity(row);
    const delta = integer(row.shares_delta);
    requireTrue((row.event === 'LiquidityAdded' && delta >= 0n)
      || (row.event === 'LiquidityRemoved' && delta <= 0n), 'InvalidReplayEvent');
    const shares = (replay.get(identity.key)?.shares ?? 0n) + delta;
    requireTrue(shares >= 0n && shares <= MAX_UINT256, 'InvalidReplayBalance');
    replay.set(identity.key, { ...identity, shares });
  }
  requireTrue(replay.size > 0, 'NoDiscoveredPositionKeys');
  const active = new Map();
  const bins = new Map();
  const perSalt = new Map();
  for (const row of snapshot.active_bins) {
    const identity = positionIdentity(row);
    const shares = unsigned(row.shares);
    requireTrue(shares > 0n && !active.has(identity.key)
      && replay.get(identity.key)?.shares === shares, 'InvalidActivePosition');
    const state = {
      reserve0: unsigned(row.bin_reserve0_scaled),
      reserve1: unsigned(row.bin_reserve1_scaled),
      totalShares: unsigned(row.total_bin_shares),
    };
    requireTrue(state.reserve0 < (1n << 104n) && state.reserve1 < (1n << 104n)
      && state.totalShares >= shares, 'InvalidBinState');
    requireTrue(unsigned(row.claim0_scaled) === state.reserve0 * shares / state.totalShares
      && unsigned(row.claim1_scaled) === state.reserve1 * shares / state.totalShares,
      'InvalidReserveClaim');
    const saltKey = identity.salt.toString();
    const accumulated = perSalt.get(saltKey) ?? [0n, 0n];
    accumulated[0] += unsigned(row.claim0_scaled);
    accumulated[1] += unsigned(row.claim1_scaled);
    perSalt.set(saltKey, accumulated);
    const previous = bins.get(identity.bin);
    requireTrue(!previous || (previous.reserve0 === state.reserve0
      && previous.reserve1 === state.reserve1 && previous.totalShares === state.totalShares),
      'InconsistentSnapshotBin');
    bins.set(identity.bin, state);
    active.set(identity.key, shares);
  }
  for (const row of replay.values()) {
    requireTrue((row.shares > 0n) === active.has(row.key), 'MissingActivePosition');
  }
  // Match one full removal per salt: sum scaled per-bin floors, then divide
  // each salt's total by its token scale before aggregating native units.
  const removalNativeUnits = verifyRemovalAmounts(snapshot, perSalt);
  return { replay, active, bins, removalNativeUnits };
}

const sdkReads = {
  getPoolImmutables,
  getPositionBinSharesFromDataProvider,
  getBinStatesScaled,
};

export async function verifySnapshot(snapshot, client, sdk = sdkReads) {
  const { replay, active, bins, removalNativeUnits } = replaySnapshot(snapshot);
  const blockNumber = unsigned(snapshot.block);
  const pool = getAddress(snapshot.pool);
  const owner = getAddress(snapshot.wallet);
  requireTrue(/^0x[0-9a-fA-F]{64}$/.test(snapshot.block_hash), 'InvalidSnapshotBlockHash');
  const blockHash = snapshot.block_hash.toLowerCase();
  const addresses = getAddressesOrThrow(1);
  const factory = getAddress(addresses.factory);
  const lens = getAddress(addresses.dataProvider);
  requireTrue(getAddress(snapshot.pool_info.factory) === factory, 'SDKFactoryAddressMismatch');
  requireTrue(await client.getChainId() === 1, 'WrongChain');
  const finalized = await client.getBlock({ blockTag: 'finalized' });
  requireTrue(finalized.number >= blockNumber, 'SnapshotNotFinalized');
  const before = await client.getBlock({ blockNumber });
  requireTrue(before.hash?.toLowerCase() === blockHash, 'SnapshotBlockHashMismatch');

  // SDK helpers do not accept blockNumber: this adapter pins every SDK contract call.
  const pinned = {
    readContract: (parameters) => client.readContract({ ...parameters, blockNumber }),
  };
  requireTrue(await pinned.readContract({
    address: factory,
    abi: MetricOmmPoolFactoryAbi,
    functionName: 'isPool',
    args: [pool],
  }) === true, 'FactoryDoesNotRecognizePool');
  const [poolCode, lensCode] = await Promise.all([
    client.getCode({ address: pool, blockNumber }),
    client.getCode({ address: lens, blockNumber }),
  ]);
  requireTrue(poolCode && poolCode !== '0x' && lensCode && lensCode !== '0x',
              'MissingContractCode');
  const poolCodeHash = keccak256(poolCode);
  requireTrue(poolCodeHash.toLowerCase() === snapshot.pool_info.runtime_code_hash.toLowerCase(),
              'PoolCodeHashMismatch');
  const immutables = await sdk.getPoolImmutables(pinned, factory, pool);
  requireTrue(getAddress(immutables.factory) === factory
    && getAddress(immutables.token0) === getAddress(snapshot.pool_info.token0.address)
    && getAddress(immutables.token1) === getAddress(snapshot.pool_info.token1.address)
    && immutables.token0ScaleMultiplier === unsigned(snapshot.pool_info.token0.scale)
    && immutables.token1ScaleMultiplier === unsigned(snapshot.pool_info.token1.scale)
    && integer(immutables.lowestBin) === integer(snapshot.pool_info.lowest_bin)
    && integer(immutables.highestBin) === integer(snapshot.pool_info.highest_bin),
    'SDKImmutablesMismatch');

  // Use the owner/salt/bin overload; do not assume the SDK packed-key helper fits this pool.
  // Retain zero-balance keys so closed historical positions are checked as well.
  for (const row of replay.values()) {
    const shares = await sdk.getPositionBinSharesFromDataProvider(
      pinned, lens, pool, owner, row.salt, row.bin,
    );
    requireTrue(typeof shares === 'bigint' && shares === row.shares,
                'SDKPositionSharesMismatch');
  }

  const indices = [...bins.keys()].sort((a, b) => a - b);
  for (let start = 0; start < indices.length; start += 100) {
    const chunk = indices.slice(start, start + 100);
    const states = await sdk.getBinStatesScaled(pinned, lens, pool, chunk);
    requireTrue([states.token0BalancesScaled, states.token1BalancesScaled, states.totalShares]
      .every((array) => Array.isArray(array) && array.length === chunk.length),
      'SDKBinResponseLengthMismatch');
    for (let index = 0; index < chunk.length; index++) {
      const expected = bins.get(chunk[index]);
      requireTrue(states.token0BalancesScaled[index] === expected.reserve0
        && states.token1BalancesScaled[index] === expected.reserve1
        && states.totalShares[index] === expected.totalShares, 'SDKBinStateMismatch');
    }
  }
  const after = await client.getBlock({ blockNumber });
  requireTrue(after.hash?.toLowerCase() === blockHash, 'SnapshotBlockChanged');
  requireTrue(await client.getChainId() === 1, 'ChainChanged');
  return {
    status: 'official_sdk_snapshot_matched',
    sdk_package: '@metric.xyz/metric-omm-sdk-v1',
    sdk_version: SDK_VERSION,
    chain_id: 1,
    block: blockNumber.toString(),
    block_hash: blockHash,
    pool,
    wallet: owner,
    factory,
    factory_is_pool: true,
    data_provider: lens,
    data_provider_runtime_code_hash: keccak256(lensCode),
    pool_runtime_code_hash: poolCodeHash,
    discovered_position_keys_checked: replay.size,
    active_position_keys_checked: active.size,
    closed_position_keys_checked: replay.size - active.size,
    bin_states_checked: indices.length,
    full_removal_amounts_matched: true,
    estimated_full_removal_native_units: removalNativeUnits,
    position_method: 'positionBinShares(address,address,uint80,int16)',
    scope: 'Discovered direct-owner keys at the Python snapshot block; event completeness and beneficial ownership are separate checks.',
  };
}

async function main() {
  requireTrue(process.argv.length === 3, 'ExpectedSnapshotPath');
  const rpcUrl = process.env.ETHEREUM_RPC_URL;
  requireTrue(typeof rpcUrl === 'string' && /^https?:\/\//.test(rpcUrl), 'MissingRPCConfiguration');
  const sdkEntry = import.meta.resolve('@metric.xyz/metric-omm-sdk-v1');
  const metadata = JSON.parse(await readFile(new URL('../package.json', sdkEntry), 'utf8'));
  requireTrue(metadata.version === SDK_VERSION, 'InstalledSDKVersionMismatch');
  const sourcePath = resolve(process.argv[2]);
  const snapshotText = await readFile(sourcePath, 'utf8');
  const snapshot = parseSnapshot(snapshotText);
  const client = createPublicClient({
    chain: mainnet,
    transport: http(rpcUrl, { timeout: 35_000, retryCount: 2, retryDelay: 1_000 }),
  });
  const result = await verifySnapshot(snapshot, client);
  const lock = await readFile(new URL('package-lock.json', import.meta.url));
  const evidence = {
    ...result,
    snapshot_file: sourcePath,
    snapshot_sha256: createHash('sha256').update(snapshotText).digest('hex'),
    sdk_lock_sha256: createHash('sha256').update(lock).digest('hex'),
    checked_at_utc: new Date().toISOString(),
  };
  const target = join(dirname(sourcePath), `${parse(sourcePath).name}-sdk.json`);
  const temporary = `${target}.tmp-${process.pid}`;
  try {
    await writeFile(temporary, JSON.stringify(evidence, null, 2) + '\n', { flag: 'wx' });
    await rename(temporary, target);
  } catch (error) {
    await unlink(temporary).catch(() => {});
    throw error;
  }
  console.log(JSON.stringify({
    status: evidence.status,
    sdk_version: SDK_VERSION,
    block: evidence.block,
    discovered_position_keys_checked: evidence.discovered_position_keys_checked,
    bin_states_checked: evidence.bin_states_checked,
    saved: target,
  }, null, 2));
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch((error) => {
    // RPC and SDK errors can contain credential-bearing URLs. Never print their text or stack.
    const code = error instanceof VerificationError ? error.code : 'RPCSDKOrFileError';
    console.error(`SDK verification failed (${code}); no success evidence written.`);
    process.exitCode = 1;
  });
}
