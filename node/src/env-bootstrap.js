// env-bootstrap.js — side-effect module imported first by src/index.js.
//
// ES module dependencies are evaluated in import order, so importing this
// before ./hotpath.js guarantees HOTPATH_BIN and every other module that reads
// process.env at import time sees the .env values.
import { loadRuntimeEnv } from './env.js';

export const ENV_FILES = loadRuntimeEnv();
