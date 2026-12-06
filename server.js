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
