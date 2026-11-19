// env.js — load runtime configuration from .env files without an npm dependency.
//
// The order matches python/jdl_flash/env_loader.py so every language sees the
// same configuration:
//   1. JDL_ENV_FILE, when set (authoritative; a missing file is an error).
//   2. ~/jdl/.env — the engine's canonical runtime config.
//   3. <repo>/.env — the repository-local config.
//
// Variables already present in process.env always win. Files never override
// each other's keys, so importing several entrypoints in one process is safe.
import { existsSync, readFileSync, statSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = resolve(__dirname, '..', '..');

/** Parse KEY=VALUE lines. Supports `export`, comments, and single/double quotes. */
export function parseEnv(text) {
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
      // Inline comment: only when preceded by whitespace, so URLs and secrets
      // containing '#' are preserved.
      const hash = value.search(/\s#/);
      if (hash !== -1) value = value.slice(0, hash).trim();
    }
    values[key] = value;
  }
  return values;
}

/** Files in priority order, including ones that do not exist yet. */
export function runtimeEnvFiles() {
  const explicit = (process.env.JDL_ENV_FILE || '').trim();
  if (explicit) return [resolve(explicit)];
  return [join(homedir(), 'jdl', '.env'), join(REPO_ROOT, '.env')];
}

/**
 * Load existing files into process.env with first-definition-wins semantics.
 * @returns {string[]} absolute paths actually loaded
 */
export function loadEnvFiles(paths) {
  const loaded = [];
  for (const candidate of paths) {
    const path = resolve(candidate);
    if (!existsSync(path)) continue;
    if (!statSync(path).isFile()) throw new Error(`env path is not a regular file: ${path}`);
    const values = parseEnv(readFileSync(path, 'utf8'));
    for (const [key, value] of Object.entries(values)) {
      if (process.env[key] === undefined) process.env[key] = value;
    }
    loaded.push(path);
  }
  return loaded;
}

/** Apply the canonical order; throws if JDL_ENV_FILE points at a missing file. */
export function loadRuntimeEnv() {
  const candidates = runtimeEnvFiles();
  const explicit = (process.env.JDL_ENV_FILE || '').trim();
  if (explicit && !existsSync(candidates[0])) {
    throw new Error(`JDL_ENV_FILE=${explicit} does not exist — refusing to fall back`);
  }
  return loadEnvFiles(candidates);
}

/** True for template values that are not real configuration. */
export function isPlaceholder(value) {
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
