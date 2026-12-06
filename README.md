# tg-gift-analytics — MVP аналитики Telegram-подарков

Минималистичный сервис в духе app.see.tg: поиск пользователя по @username/ID,
профиль, вкладки «Подарки»/«История», фильтры «Обычные/Улучшенные» + тумблер
«Скрытые», сетка подарков и модалка с деталями. Вкладка «Профиль» показывает
данные текущего пользователя Telegram (приложение открывается из бота).

Стек: Node.js (Express) + Python (Telethon) — Python запускается дочерним
процессом, обмен через JSON в stdout. Готово к деплою на Render.

## Состав проекта

```
tg-gift-analytics/
├── server.js            # Node.js: статика + /api/* (+ проверка подписи бота)
├── telethon_worker.py   # Telethon: payments.getSavedStarGifts -> JSON в stdout
├── index.html           # весь фронтенд (SPA одним файлом)
├── package.json / package-lock.json
├── render.yaml          # конфиг Render (Node web service)
├── config.json          # ← ВСЕ НАСТРОЙКИ ВВОДЯТСЯ СЮДА (текстовый файл)
└── PUT_SESSION_HERE.txt # инструкция-напоминание (удалите после заполнения)
```

## config.json — единственное место настроек

Переменные окружения Render НЕ обязательны. Откройте `config.json` любым
текстовым редактором и заполните:

```json
{
  "api_id": 1234567,
  "api_hash": "0123456789abcdef0123456789abcdef",
  "session_string": "1AbC...",
  "bot_token": "123456789:AA...-...",
  "bot_username": "my_gift_bot"
}
```

| Поле | Откуда взять |
|---|---|
| `api_id`, `api_hash` | my.telegram.org → API development tools (те же, что в APK) |
| `session_string` | Приложение TG Session Maker → кнопка **«Скопировать session.string»** |
| `bot_token` | @BotFather → /newbot (или /token у существующего бота) |
| `bot_username` | имя того бота без @ — показывается на вкладке «Профиль» |

Вместо `session_string` можно положить файл `session.session` в корень
(приоритет: файл → строка из config.json → TG_SESSION_STRING из окружения).

⚠️ `config.json` содержит секреты (токен бота и сессию = доступ к аккаунту).
Репозиторий на GitHub держите **Private**. Отозвать сессию: Telegram →
Настройки → Устройства. Перевыпустить токен: @BotFather → /revoke.

## Деплой с телефона: GitHub → Render

1. Заполните `config.json` (см. таблицу выше), удалите `PUT_SESSION_HERE.txt`.
2. github.com → New repository → **Private** → «uploading an existing file» →
   загрузите все файлы этой папки → Commit.
3. render.com → New → Web Service → подключите репозиторий —
   Render сам применит `render.yaml` (Build `npm install`, Start `node server.js`).
4. Получите адрес `https://ваш-проект.onrender.com`.
5. **Подключите бота** (для вкладки «Профиль»): @BotFather → /setmenubutton →
   выберите бота → введите `https://ваш-проект.onrender.com` → имя кнопки
   (например «Аналитика»). Теперь кнопка «Меню» у бота открывает приложение,
   и на вкладке «Профиль» видны ваши Telegram-данные (имя, @username, ID) —
   подпись `initData` сервер проверяет вашим `bot_token`, подделать нельзя.

## Вкладка «Профиль» — как работает

Бот запускает страницу как Telegram Mini App и передаёт `initData`,
подписанный HMAC-SHA256 вашим `bot_token`. Сервер (`POST /api/me`) проверяет
подпись и возвращает имя/@username/ID/фото. Кнопка **«Мои подарки»** открывает
ваш профиль в разделе «Подарки» — а для владельца сессии там работают и
скрытые подарки (тумблер «Скрытые»).

## API

| Эндпоинт | Описание |
|---|---|
| `GET /api/user/@username` | профиль + подарки (закреплённые) |
| `GET /api/user/6668784806` | поиск по telegram id / ссылке t.me |
| `GET /api/user/@vk_only?hidden=1` | тумблер «Скрытые»: getSavedStarGifts без exclude-флагов |
| `POST /api/me` | профиль текущего пользователя из initData бота |
| `GET /api/public` | имя бота для фронтенда (без секретов) |
| `GET /api/health` | статус сервера |
| `GET /cache/gifts/…`, `/cache/avatars/…` | картинки, скачанные воркером |

## Локальный запуск

```bash
npm install                 # express
pip install -U telethon
node server.js              # настройки берутся из config.json
MOCK=1 node server.js       # демо без Telegram
```

## Важное ограничение Telegram API

Скрытые (не закреплённые) подарки Telegram выдаёт **только для собственного
аккаунта сессии** — у чужих профилей тумблер «Скрытые» вернёт пустой список
(приватность API; пояснение есть в интерфейсе под тумблером). Всё остальное —
поиск, профиль, сетка, фильтры, модалка — работает на любом пользователе.
