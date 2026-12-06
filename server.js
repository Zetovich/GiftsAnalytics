'use strict';

/**
 * server.js — Node.js (Express) сервер MVP-аналитики Telegram-подарков.
 *
 * Отдаёт index.html и картинки из cache/, а API-запросы (/api/user/:query)
 * проксирует в python-воркер telethon_worker.py через child_process.execFile.
 * Воркер печатает ровно одну строку JSON в stdout — её мы и парсим.
 *
 * Запуск:            node server.js          (порт 3000, реальная сессия)
 * Демо без Telegram: MOCK=1 node server.js   (воркер вернёт тестовые данные)
 *
 * Переменные окружения:
 *   PORT=3000  HOST=0.0.0.0  PYTHON=python3  WORKER_TIMEOUT_MS=60000  MOCK=1
 */

const express = require('express');
const { execFile } = require('child_process');
const path = require('path');
const fs = require('fs');
const crypto = require('crypto');
const zlib = require('zlib');

const ROOT = __dirname;
const PORT = Number(process.env.PORT || 3000);
const HOST = process.env.HOST || '0.0.0.0';
const PYTHON = process.env.PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
const WORKER = path.join(ROOT, 'telethon_worker.py');
const WORKER_TIMEOUT_MS = Number(process.env.WORKER_TIMEOUT_MS || 60000);
const CACHE_DIR = path.join(ROOT, 'cache');
const MOCK = process.env.MOCK === '1';

/**
 * config.json рядом с server.js — основной способ задания настроек
 * (переменные окружения Render не обязательны, но имеют приоритет):
 *   { "api_id": 123456, "api_hash": "…", "session_string": "1…",
 *     "bot_token": "123:AA…", "bot_username": "my_gift_bot" }
 */
function loadConfig() {
  try {
    return JSON.parse(fs.readFileSync(path.join(ROOT, 'config.json'), 'utf8'));
  } catch (_) {
    return {};
  }
}
const CFG = loadConfig();
const BOT_TOKEN = String(process.env.BOT_TOKEN || CFG.bot_token || '');
const BOT_USERNAME = String(process.env.BOT_USERNAME || CFG.bot_username || '').replace(/^@+/, '');

/**
 * Распаковка vendor.zip (python-библиотеки для воркера: telethon, pyaes, rsa,
 * pyasn1) чистыми средствами Node — чтобы на хостинге не требовалось ни pip,
 * ни дополнительных команд. Выполняется один раз при старте, если vendor/ ещё
 * не распакован. Поддерживает stored и deflate записи.
 */
function extractVendorZip() {
  const zipPath = path.join(ROOT, 'vendor.zip');
  const marker = path.join(ROOT, 'vendor', '.extracted');
  if (!fs.existsSync(zipPath)) return;
  if (fs.existsSync(marker)) return;
  try {
    const buf = fs.readFileSync(zipPath);

    // ищем EOCD (PK\x05\x06) с конца
    let eocd = -1;
    for (let i = buf.length - 22; i >= 0 && i > buf.length - 65557; i--) {
      if (buf.readUInt32LE(i) === 0x06054b50) { eocd = i; break; }
    }
    if (eocd < 0) throw new Error('EOCD not found');
    const total = buf.readUInt16LE(eocd + 10);
    let off = buf.readUInt32LE(eocd + 16);

    const safeJoin = (name) => {
      const clean = path.normalize(name).replace(/^(\.\.[/\\])+/, '');
      const dest = path.join(ROOT, 'vendor', clean);
      if (!dest.startsWith(path.join(ROOT, 'vendor'))) throw new Error('bad zip path: ' + name);
      return dest;
    };

    for (let n = 0; n < total; n++) {
      if (buf.readUInt32LE(off) !== 0x02014b50) throw new Error('bad central dir at ' + off);
      const method = buf.readUInt16LE(off + 10);
      const compSize = buf.readUInt32LE(off + 20);
      const nameLen = buf.readUInt16LE(off + 28);
      const extraLen = buf.readUInt16LE(off + 30);
      const commLen = buf.readUInt16LE(off + 32);
      const localOff = buf.readUInt32LE(off + 42);
      const name = buf.toString('utf8', off + 46, off + 46 + nameLen);

      if (!name.endsWith('/')) {
        // размеры и смещение данных — из ЛОКАЛЬНОГО заголовка (PK\x03\x04)
        if (buf.readUInt32LE(localOff) !== 0x04034b50) throw new Error('bad local header');
        const lNameLen = buf.readUInt16LE(localOff + 26);
        const lExtraLen = buf.readUInt16LE(localOff + 28);
        const dataStart = localOff + 30 + lNameLen + lExtraLen;
        const data = buf.slice(dataStart, dataStart + compSize);
        const out = method === 0 ? data : zlib.inflateRawSync(data);

        const dest = safeJoin(name);
        fs.mkdirSync(path.dirname(dest), { recursive: true });
        fs.writeFileSync(dest, out);
      }
      off += 46 + nameLen + extraLen + commLen;
    }
    fs.writeFileSync(marker, String(Date.now()));
    console.log('[server] vendor/ распакован из vendor.zip (' + total + ' записей)');
  } catch (e) {
    console.error('[server] vendor.zip распаковка не удалась:', e.message);
  }
}

extractVendorZip();

const app = express();
app.disable('x-powered-by');
app.use(express.json({ limit: '64kb' }));

for (const dir of [CACHE_DIR, path.join(CACHE_DIR, 'gifts'), path.join(CACHE_DIR, 'avatars')]) {
  fs.mkdirSync(dir, { recursive: true });
}

/**
 * Запуск python-воркера. Аргументы передаются массивом (без shell),
 * поэтому значения из строки запроса не могут выполнить произвольный код.
 */
function callWorker(args) {
  const argv = [WORKER, ...args];
  if (MOCK) argv.push('--mock');
  return new Promise((resolve) => {
    execFile(
      PYTHON,
      argv,
      {
        timeout: WORKER_TIMEOUT_MS,
        killSignal: 'SIGKILL',
        maxBuffer: 64 * 1024 * 1024,
        windowsHide: true,
      },
      (err, stdout, stderr) => {
        if (stderr && stderr.trim()) console.error('[worker stderr]', stderr.trim().slice(-2000));
        if (err && err.killed) {
          return resolve({
            ok: false,
            error: 'timeout',
            message: `Воркер не ответил за ${Math.round(WORKER_TIMEOUT_MS / 1000)} с`,
          });
        }
        // JSON ищем с конца stdout (воркер печатает только одну JSON-строку)
        const lines = String(stdout || '').split('\n').map((s) => s.trim()).filter(Boolean);
        for (let i = lines.length - 1; i >= 0; i--) {
          try {
            return resolve(JSON.parse(lines[i]));
          } catch (_) {
            /* строка не JSON — пропускаем */
          }
        }
        resolve({
          ok: false,
          error: 'worker_failed',
          message: 'Python-воркер не вернул JSON' + (err ? ` (${err.code || err.message})` : ''),
        });
      }
    );
  });
}

app.get('/api/health', (req, res) => {
  res.json({ ok: true, mock: MOCK, uptime: process.uptime() });
});

/** Публичная информация (без секретов): имя бота для ссылок на фронте. */
app.get('/api/public', (req, res) => {
  res.json({ ok: true, bot_username: BOT_USERNAME || null });
});

/**
 * POST /api/me { initData } — данные профиля текущего пользователя.
 * Страница открыта из бота (Telegram Mini App) и присылает initData;
 * сервер проверяет подпись HMAC-SHA256(bot_token) и возвращает пользователя.
 */
function validateInitData(initData) {
  if (!BOT_TOKEN) return { ok: false, error: 'no_bot' };
  const params = new URLSearchParams(String(initData || ''));
  const hash = params.get('hash');
  if (!hash) return { ok: false, error: 'bad_data' };
  params.delete('hash');
  const dataCheckString = [...params.entries()]
    .map(([k, v]) => `${k}=${v}`)
    .sort()
    .join('\n');
  const secret = crypto.createHmac('sha256', 'WebAppData').update(BOT_TOKEN).digest();
  const computed = crypto.createHmac('sha256', secret).update(dataCheckString).digest('hex');
  if (computed !== hash) return { ok: false, error: 'bad_signature' };
  let raw = null;
  try {
    raw = JSON.parse(params.get('user') || 'null');
  } catch (_) {
    raw = null;
  }
  if (!raw || !raw.id) return { ok: false, error: 'no_user' };
  return {
    ok: true,
    user: {
      id: raw.id,
      first_name: raw.first_name || '',
      last_name: raw.last_name || '',
      name: [raw.first_name, raw.last_name].filter(Boolean).join(' ') || String(raw.id),
      username: raw.username || null,
      photo: raw.photo_url || null,
      is_premium: !!raw.is_premium,
    },
  };
}

app.post('/api/me', (req, res) => {
  const result = validateInitData((req.body || {}).initData);
  res.json(result);
});

/** Каталог NFT-коллекций (кэш 5 мин + слияние одновременных запросов). */
let collCache = null;
let collCacheAt = 0;
let collInflight = null;
app.get('/api/collections', async (req, res) => {
  if (collCache && Date.now() - collCacheAt < 5 * 60 * 1000) {
    return res.json(collCache);
  }
  if (collInflight) {
    return res.status(collInflight.ok ? 200 : 502).json(collInflight.data);
  }
  collInflight = { ok: false, data: null };
  try {
    const data = await callWorker(['collections']);
    collInflight = { ok: !!(data && data.ok), data };
    if (data && data.ok && data.collections && data.collections.length) {
      collCache = data;
      collCacheAt = Date.now();
    }
  } catch (exc) {
    collInflight = { ok: false, data: { ok: false, message: String(exc && exc.message || exc) } };
  } finally {
    setTimeout(() => { collInflight = null; }, 1500);
  }
  res.status(collInflight.ok ? 200 : 502).json(collInflight.data);
});

/** Картинка модели по doc_id (ленивая догрузка для плиток и шапки подарка). */
app.get('/api/img', async (req, res) => {
  const doc = String((req.query || {}).doc || '').trim();
  if (!/^\d{1,15}$/.test(doc)) {
    return res.status(400).json({ ok: false, error: 'bad_query', message: 'Некорректный doc' });
  }
  try {
    const data = await callWorker(['img', `--doc=${doc}`]);
    if (data && data.ok && data.url) {
      res.set('Cache-Control', 'public, max-age=86400');
      return res.redirect(302, data.url);
    }
    res.status(404).json(data);
  } catch (exc) {
    res.status(502).json({ ok: false, message: String(exc && exc.message || exc) });
  }
});

/**
 * Поиск NFT на вторичном рынке: /api/nft?gift_id=530001 (или без gift_id —
 * поиск по ВСЕМ коллекциям Telegram) &model=..&pattern=..&backdrop=..&num=1-5
 */
app.get('/api/nft', async (req, res) => {
  const q = req.query || {};
  if (!String(q.gift_id || '').trim() && !String(q.model || '').trim()
      && !String(q.pattern || '').trim() && !String(q.backdrop || '').trim()
      && !String(q.num || '').trim()) {
    return res.status(400).json({ ok: false, error: 'bad_query', message: 'Выберите коллекцию или хотя бы один фильтр' });
  }
  const args = ['nft', `--limit=${Math.min(Number(q.limit) || 30, 50)}`];
  if (q.gift_id) args.push(`--gift_id=${q.gift_id}`);
  if (q.model) args.push(`--model=${q.model}`);
  if (q.pattern) args.push(`--pattern=${q.pattern}`);
  if (q.backdrop) args.push(`--backdrop=${q.backdrop}`);
  if (q.num) args.push(`--num=${q.num}`);
  if (q.offset) args.push(`--offset=${q.offset}`);
  const data = await callWorker(args);
  res.status(data && data.ok ? 200 : 502).json(data);
});

/** Полная страница коллекционного подарка: /api/nft_info?slug=fresh-socks-63396 */
app.get('/api/nft_info', async (req, res) => {
  const slug = String((req.query || {}).slug || '').trim();
  if (!/^[A-Za-z0-9-]{3,64}$/.test(slug)) {
    return res.status(400).json({ ok: false, error: 'bad_query', message: 'Некорректный slug' });
  }
  const data = await callWorker(['nft-info', `--slug=${slug}`]);
  const code = data && data.ok ? 200 : (data && data.error === 'not_found' ? 404 : 502);
  res.status(code).json(data);
});

/**
 * GET /api/user/@username        — поиск по юзернейму
 * GET /api/user/6668784806       — поиск по telegram id
 * GET /api/user/@vk_only?hidden=1 — тумблер «Скрытые» на фронте
 */
app.get('/api/user/:query', async (req, res) => {
  const query = String(req.params.query || '').trim();
  if (!query) {
    return res.status(400).json({ ok: false, error: 'bad_query', message: 'Пустой запрос' });
  }

  const args = ['profile', `--query=${query}`];
  if (req.query.hidden === '1') args.push('--hidden');

  const data = await callWorker(args);
  if (!data || typeof data !== 'object') {
    return res.status(502).json({ ok: false, error: 'worker_failed', message: 'Некорректный ответ воркера' });
  }
  const notFound = data.error === 'not_found' || data.error === 'bad_query';
  res.status(data.ok ? 200 : notFound ? 404 : 502).json(data);
});

// Картинки подарков и аватары, скачанные воркером в cache/
app.use('/cache', express.static(CACHE_DIR, { maxAge: '7d', fallthrough: true }));

// SPA
app.get('/', (req, res) => res.sendFile(path.join(ROOT, 'index.html')));

// Неизвестные /api-* отдаём JSON-ом, а не HTML-ошибкой
app.use('/api', (req, res) => {
  res.status(404).json({ ok: false, error: 'not_found', message: 'Неизвестный эндпоинт' });
});

app.listen(PORT, HOST, () => {
  console.log(`[server] http://${HOST}:${PORT}  (mock: ${MOCK ? 'ON' : 'off'}, python: ${PYTHON})`);
});
