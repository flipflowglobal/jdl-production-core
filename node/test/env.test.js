// Tests for the dependency-free .env loader used by every Node entrypoint.
// Run: cd node && npm test
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';

import {
  isPlaceholder,
  loadEnvFiles,
  loadRuntimeEnv,
  parseEnv,
} from '../src/env.js';

test('parseEnv handles plain, exported, quoted and commented lines', () => {
  const parsed = parseEnv([
    '# comment',
    'PLAIN=value',
    'export EXPORTED=value2',
    'SINGLE=\'single value\'',
    'DOUBLE="line\\nbreak"',
    'INLINE=abc # trailing comment',
    'HASH_IN_URL=https://example.test/rpc#fragment',
    'INVALID LINE',
  ].join('\n'));

  assert.equal(parsed.PLAIN, 'value');
  assert.equal(parsed.EXPORTED, 'value2');
  assert.equal(parsed.SINGLE, 'single value');
  assert.equal(parsed.DOUBLE, 'line\nbreak');
  assert.equal(parsed.INLINE, 'abc');
  assert.equal(parsed.HASH_IN_URL, 'https://example.test/rpc#fragment');
  assert.equal(parsed['INVALID LINE'], undefined);
});

test('loadEnvFiles: first file wins and exported variables are never overridden', (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'jdl-env-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const first = join(dir, 'first.env');
  const second = join(dir, 'second.env');
  writeFileSync(first, 'JDL_TEST_A=first\nJDL_TEST_B=first\n');
  writeFileSync(second, 'JDL_TEST_A=second\nJDL_TEST_C=second\n');

  const previous = {
    JDL_TEST_A: process.env.JDL_TEST_A,
    JDL_TEST_B: process.env.JDL_TEST_B,
    JDL_TEST_C: process.env.JDL_TEST_C,
  };
  t.after(() => {
    for (const [key, value] of Object.entries(previous)) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
  });
  delete process.env.JDL_TEST_A;
  delete process.env.JDL_TEST_B;
  delete process.env.JDL_TEST_C;
  process.env.JDL_TEST_A = 'exported';

  const loaded = loadEnvFiles([first, second]);
  assert.deepEqual(loaded, [first, second]);
  assert.equal(process.env.JDL_TEST_A, 'exported');
  assert.equal(process.env.JDL_TEST_B, 'first');
  assert.equal(process.env.JDL_TEST_C, 'second');
});

test('loadRuntimeEnv refuses a missing explicit JDL_ENV_FILE', (t) => {
  const previous = process.env.JDL_ENV_FILE;
  t.after(() => {
    if (previous === undefined) delete process.env.JDL_ENV_FILE;
    else process.env.JDL_ENV_FILE = previous;
  });
  process.env.JDL_ENV_FILE = join(tmpdir(), 'jdl-definitely-missing.env');
  assert.throws(() => loadRuntimeEnv(), /JDL_ENV_FILE=.*does not exist/);
});

test('isPlaceholder rejects template values but accepts real addresses/keys', () => {
  for (const value of [
    '',
    '0x',
    `0x${'0'.repeat(40)}`,
    '<set-me>',
    'your-wallet-address',
    'change-me-in-production',
    'YOUR_ALCHEMY_KEY_HERE',
  ]) {
    assert.equal(isPlaceholder(value), true, `expected placeholder: ${value}`);
  }
  assert.equal(isPlaceholder('0x49Bd5CacB8402DA3Bf30EC9F21500846B6a8E8aE'), false);
  assert.equal(isPlaceholder('https://arb1.arbitrum.io/rpc'), false);
});
