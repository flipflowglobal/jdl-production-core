// load-env.js — dependency-free .env loading for the Hardhat config.
//
// Same order as python/jdl_flash/env_loader.py and node/src/env.js:
// JDL_ENV_FILE, then ~/jdl/.env, then <repo>/.env. process.env always wins.
'use strict';

const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const REPO_ROOT = path.resolve(__dirname, '..');

function parseEnv(text) {
  const values = Object.create(null);
  for (const rawLine of text.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith('#')) continue;
    const withoutExport = line.startsWith('export ') ? line.slice(7).trim() : line;
    const eq = withoutExport.indexOf('=');
    if (eq <= 0) continue;
    const key = withoutExport.slice(0, eq).trim();
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(key)) continue;

    let value = withoutExport.slice(eq + 1).trim();
    if (value.startsWith('"') && value.endsWith('"') && value.length >= 2) {
      value = value.slice(1, -1)
        .replace(/\\n/g, '\n')
        .replace(/\\r/g, '\r')
        .replace(/\\t/g, '\t')
        .replace(/\\"/g, '"')
        .replace(/\\\\/g, '\\');
    } else if (value.startsWith("'") && value.endsWith("'") && value.length >= 2) {
      value = value.slice(1, -1);
    } else {
      const hash = value.search(/\s#/);
      if (hash !== -1) value = value.slice(0, hash).trim();
    }
    values[key] = value;
  }
  return values;
}

function runtimeEnvFiles() {
  const explicit = (process.env.JDL_ENV_FILE || '').trim();
  if (explicit) return [path.resolve(explicit)];
  return [path.join(os.homedir(), 'jdl', '.env'), path.join(REPO_ROOT, '.env')];
}

function loadEnvFiles(paths) {
  const loaded = [];
  for (const candidate of paths) {
    const file = path.resolve(candidate);
    if (!fs.existsSync(file)) continue;
    if (!fs.statSync(file).isFile()) {
      throw new Error(`env path is not a regular file: ${file}`);
    }
    const values = parseEnv(fs.readFileSync(file, 'utf8'));
    for (const [key, value] of Object.entries(values)) {
      if (process.env[key] === undefined) process.env[key] = value;
    }
    loaded.push(file);
  }
  return loaded;
}

function loadRuntimeEnv() {
  const candidates = runtimeEnvFiles();
  const explicit = (process.env.JDL_ENV_FILE || '').trim();
  if (explicit && !fs.existsSync(candidates[0])) {
    throw new Error(`JDL_ENV_FILE=${explicit} does not exist — refusing to fall back`);
  }
  return loadEnvFiles(candidates);
}

function isPlaceholder(value) {
  if (!value) return true;
  const v = String(value).trim();
  return (
    v === '' ||
    v === '0x' ||
    /^0x0{40}$/.test(v) ||
    /^0x0{64}$/.test(v) ||
    /^<.*>$/.test(v) ||
    /^(your|change|demo|example|placeholder|set-via)[-_ ]/i.test(v) ||
    /your_alchemy|your_key|your-wallet|change-me/i.test(v)
  );
}

module.exports = { parseEnv, runtimeEnvFiles, loadEnvFiles, loadRuntimeEnv, isPlaceholder };
