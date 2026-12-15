/**
 * Generic sandboxed Node.js host for standard LX Music (lx-music-desktop)
 * custom source scripts (`globalThis.lx` API).
 *
 * Protocol (newline-delimited JSON over stdin / stdout):
 *   Startup -> stdout: {"type":"ready","sources":{...},"meta":{...}}
 *   Request <- stdin : {"id":1,"source":"kw","action":"musicUrl","type":"128k","musicInfo":{...}}
 *   Reply   -> stdout: {"id":1,"ok":true,"url":"https://..."}
 *   Exit    <- stdin EOF or {"id":0,"cmd":"shutdown"}
 */

import fs from 'node:fs';
import vm from 'node:vm';
import crypto from 'node:crypto';
import zlib from 'node:zlib';
import readline from 'node:readline';
import { promisify } from 'node:util';

const inflateAsync = promisify(zlib.inflate);
const deflateAsync = promisify(zlib.deflate);

const scriptPath = process.argv[2];
if (!scriptPath || !fs.existsSync(scriptPath)) {
  process.stdout.write(JSON.stringify({ type: 'error', error: `script_not_found: ${scriptPath || ''}` }) + '\n');
  process.exit(1);
}

const rawScript = fs.readFileSync(scriptPath, 'utf8');

function emit(obj) {
  process.stdout.write(JSON.stringify(obj) + '\n');
}

function parseScriptInfo(raw) {
  const info = { name: '', description: '', version: '', author: '', homepage: '', rawScript: raw };
  const m = raw.match(/\/\*[\s\S]*?\*\//);
  if (m) {
    for (const key of ['name', 'description', 'version', 'author', 'homepage']) {
      const km = m[0].match(new RegExp(`@${key}\\s+(.+)`));
      if (km) info[key] = km[1].trim();
    }
  }
  return info;
}

const scriptMeta = parseScriptInfo(rawScript);
const EVENT_NAMES = {
  request: 'request',
  inited: 'inited',
  updateAlert: 'updateAlert',
};

const handlers = new Map();
let resolveInit;
const initPromise = new Promise((resolve) => {
  resolveInit = resolve;
});

function lxRequest(url, options, callback) {
  if (typeof options === 'function') {
    callback = options;
    options = {};
  }
  options = options || {};
  const controller = new AbortController();
  const timeoutMs = Math.min(Math.max(Number(options.timeout) || 12000, 1500), 25000);
  const timer = setTimeout(() => controller.abort(), timeoutMs);

  const method = (options.method || 'GET').toUpperCase();
  const headers = Object.assign({ 'User-Agent': 'lx-music-request/2.0.0' }, options.headers || {});
  let body = undefined;

  if (options.body !== undefined) {
    if (
      typeof options.body === 'object' &&
      !(options.body instanceof Uint8Array) &&
      !Buffer.isBuffer(options.body)
    ) {
      body = JSON.stringify(options.body);
      if (!Object.keys(headers).some((k) => k.toLowerCase() === 'content-type')) {
        headers['Content-Type'] = 'application/json';
      }
    } else {
      body = options.body;
    }
  } else if (options.form && typeof options.form === 'object') {
    body = new URLSearchParams(options.form).toString();
    if (!Object.keys(headers).some((k) => k.toLowerCase() === 'content-type')) {
      headers['Content-Type'] = 'application/x-www-form-urlencoded';
    }
  }

  fetch(url, {
    method,
    headers,
    body: ['GET', 'HEAD'].includes(method) ? undefined : body,
    signal: controller.signal,
    redirect: 'follow',
  })
    .then(async (res) => {
      clearTimeout(timer);
      const ab = await res.arrayBuffer();
      const buf = Buffer.from(ab);
      const text = buf.toString('utf8');
      let parsedBody = text;
      const trimmed = text.trim();
      if (
        (res.headers.get('content-type') || '').includes('json') ||
        (trimmed.startsWith('{') && trimmed.endsWith('}')) ||
        (trimmed.startsWith('[') && trimmed.endsWith(']'))
      ) {
        try {
          parsedBody = JSON.parse(trimmed);
        } catch {}
      }
      const respHeaders = {};
      res.headers.forEach((v, k) => {
        respHeaders[k] = v;
      });
      const resp = {
        statusCode: res.status,
        statusMessage: res.statusText,
        headers: respHeaders,
        body: parsedBody,
        raw: buf,
        bytes: buf.length,
      };
      callback(null, resp, parsedBody);
    })
    .catch((err) => {
      clearTimeout(timer);
      callback(err, null, null);
    });

  return () => {
    clearTimeout(timer);
    controller.abort();
  };
}

const lx = {
  EVENT_NAMES,
  env: 'desktop',
  version: '2.0.0',
  currentScriptInfo: scriptMeta,
  request: lxRequest,
  on(eventName, handler) {
    handlers.set(eventName, handler);
  },
  send(eventName, data) {
    if (eventName === EVENT_NAMES.inited) {
      resolveInit(data || {});
    } else if (eventName === EVENT_NAMES.updateAlert) {
      process.stderr.write(`[lx-host] updateAlert ignored\n`);
    }
    return Promise.resolve();
  },
  utils: {
    buffer: {
      from(...args) {
        return Buffer.from(...args);
      },
      bufToString(buf, format) {
        return Buffer.from(buf).toString(format);
      },
    },
    crypto: {
      aesEncrypt(buffer, mode, key, iv) {
        const cipher = crypto.createCipheriv(mode, key, iv);
        return Buffer.concat([cipher.update(buffer), cipher.final()]);
      },
      rsaEncrypt(buffer, key) {
        buffer = Buffer.concat([Buffer.alloc(128 - buffer.length), buffer]);
        return crypto.publicEncrypt({ key, padding: crypto.constants.RSA_NO_PADDING }, buffer);
      },
      randomBytes(size) {
        return crypto.randomBytes(size);
      },
      md5(str) {
        return crypto.createHash('md5').update(str).digest('hex');
      },
    },
    zlib: {
      inflate(buf) {
        return inflateAsync(buf);
      },
      deflate(buf) {
        return deflateAsync(buf);
      },
    },
  },
};

// Redirect all plugin console output to stderr so stdout remains strict JSON-RPC
const sandboxConsole = {
  log: (...args) => process.stderr.write(`[lx-src] ${args.join(' ')}\n`),
  info: (...args) => process.stderr.write(`[lx-src] ${args.join(' ')}\n`),
  warn: (...args) => process.stderr.write(`[lx-src:warn] ${args.join(' ')}\n`),
  error: (...args) => process.stderr.write(`[lx-src:err] ${args.join(' ')}\n`),
};

const sandbox = {
  console: sandboxConsole,
  setTimeout,
  clearTimeout,
  setInterval,
  clearInterval,
  URL,
  URLSearchParams,
  TextEncoder,
  TextDecoder,
  atob,
  btoa,
  Buffer,
  lx,
};
sandbox.globalThis = sandbox;
sandbox.window = sandbox;
sandbox.self = sandbox;

try {
  const ctx = vm.createContext(sandbox);
  vm.runInContext(rawScript, ctx, { filename: 'lx-source.js', timeout: 10000 });
} catch (err) {
  emit({ type: 'error', error: `vm_load_failed: ${err?.message || String(err)}` });
  process.exit(1);
}

let initData;
try {
  initData = await Promise.race([
    initPromise,
    new Promise((_, rej) => setTimeout(() => rej(new Error('inited timeout 15s')), 15000)),
  ]);
} catch (err) {
  emit({ type: 'error', error: `init_failed: ${err?.message || String(err)}` });
  process.exit(1);
}

if (!handlers.has(EVENT_NAMES.request)) {
  emit({ type: 'error', error: 'no_request_handler_registered' });
  process.exit(1);
}

emit({
  type: 'ready',
  sources: initData?.sources || {},
  meta: {
    name: scriptMeta.name,
    version: scriptMeta.version,
    author: scriptMeta.author,
  },
});

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });

rl.on('line', async (line) => {
  const trimmed = (line || '').trim();
  if (!trimmed) return;
  let req;
  try {
    req = JSON.parse(trimmed);
  } catch {
    return;
  }
  if (req.cmd === 'shutdown') {
    process.exit(0);
  }
  const id = req.id;
  const reqHandler = handlers.get(EVENT_NAMES.request);
  const timeoutMs = Math.min(Math.max(Number(req.timeoutMs) || 8000, 1500), 20000);
  try {
    const res = await Promise.race([
      Promise.resolve(
        reqHandler({
          source: req.source,
          action: req.action || 'musicUrl',
          info: {
            type: req.type || '128k',
            musicInfo: req.musicInfo || {},
          },
        })
      ),
      new Promise((_, rej) => setTimeout(() => rej(new Error(`musicUrl timeout ${timeoutMs}ms`)), timeoutMs)),
    ]);
    if (typeof res === 'string' && /^https?:\/\//i.test(res.trim())) {
      emit({ id, ok: true, url: res.trim() });
    } else if (res && typeof res === 'object' && typeof res.url === 'string' && /^https?:\/\//i.test(res.url.trim())) {
      emit({ id, ok: true, url: res.url.trim() });
    } else {
      emit({ id, ok: false, error: `invalid_url_response: ${String(res).slice(0, 120)}` });
    }
  } catch (err) {
    emit({ id, ok: false, error: err?.message || String(err) });
  }
});

rl.on('close', () => {
  process.exit(0);
});
