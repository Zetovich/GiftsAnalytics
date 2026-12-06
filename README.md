# tg-gift-analytics — MVP аналитики Telegram-подарков

Минималистичный сервис в духе app.see.tg: поиск по @username/ID, профиль,
вкладки «Подарки»/«История», фильтры «Обычные/Улучшенные» + тумблер «Скрытые»,
сетка подарков, модалка. Вкладка «Профиль» показывает ваши данные из Telegram
(приложение открывается из бота).

Стек: Node.js (Express) + Python (Telethon). **Никаких команд на хостинге
вводить не нужно** — Python-библиотеки лежат в проекте (`vendor.zip`) и
распаковываются сами при первом запуске.

## Состав (плоский — всё в одной папке)

```
tg-gift-analytics/
├── server.js            # Node.js: статика + /api/* (+ авто-распаковка vendor.zip)
├── telethon_worker.py   # Telethon: payments.getSavedStarGifts -> JSON в stdout
├── index.html           # весь фронтенд (SPA одним файлом)
├── vendor.zip           # python-библиотеки (telethon, pyaes, rsa, pyasn1) — 1 файл
├── package.json         # express + авто-установка при билде (postinstall)
├── package-lock.json
├── render.yaml          # конфиг Render
├── Dockerfile           # запасной вариант деплоя (если у Node-образа нет python3)
├── requirements.txt     # используется автo-установкой на билде
├── config.json          # ← ВСЕ НАСТРОЙКИ СЮДА (текстовый файл)
├── README.md
└── PUT_SESSION_HERE.txt # шпаргалка (удалите после заполнения config.json)
```

## Что сделать (всё с телефона, без единой команды)

1. **Заполните `config.json`** (откройте любым редактором):
   - `api_id`, `api_hash` — my.telegram.org → API development tools;
   - `session_string` — из APK TG Session Maker, кнопка «Скопировать session.string»;
   - `bot_token` — токен от @BotFather;
   - `bot_username` — имя того бота без @.
   Удалите `PUT_SESSION_HERE.txt`.

2. **GitHub**: New repository → **Private** → «uploading an existing file» →
   выделите **все файлы из папки сразу** (долгое нажатие → выбрать все / в
   панели «Загрузка» отметьте каждый файл) → Commit.
   Папок в проекте нет — все файлы лежат одним уровнем, загружаются разом.

3. **Render**: New → Web Service → ваш репозиторий. Runtime **Node** —
   конфиг подхватится сам (`npm install` + `node server.js`). Никаких команд
   и переменных вводить не надо.
   В логах билда/старта вы увидите:
   `vendor/ распакован из vendor.zip (217 записей)` — значит Python-часть готова.

4. **Бот**: @BotFather → /setmenubutton → URL `https://ваш-проект.onrender.com`
   — кнопка «Меню» у бота откроет приложение, вкладка «Профиль» покажет ваши
   Telegram-данные (подпись initData сервер проверяет вашим bot_token).

### Если в логах Render ошибка «python3: not found»

Редкий случай (в Node-образе нет Python). Тогда без всяких команд:
Render → Settings → **Runtime: Docker** → Save. Dockerfile уже в проекте —
он сам поставит python3 и соберёт всё нужное.

## Как устроена авто-установка библиотек

1. При билде Render выполняет `npm install` → его `postinstall`-скрипт
   пытается `pip install` в `vendor/` (если pip есть).
2. При запуске `server.js` распаковывает `vendor.zip` в `vendor/`, если та
   пуста (чистый JS-распаковщик, без pip).
3. `telethon_worker.py` добавляет `vendor/` в sys.path и работает с любым
   из вариантов. Всё это не требует вашего участия.

## API

| Эндпоинт | Описание |
|---|---|
| `GET /api/user/@username` | профиль + подарки (закреплённые) |
| `GET /api/user/6668784806` | поиск по telegram id / ссылке t.me |
| `GET /api/user/@vk_only?hidden=1` | тумблер «Скрытые»: getSavedStarGifts без exclude-флагов |
| `POST /api/me` | профиль текущего пользователя из initData бота |
| `GET /api/public` | имя бота для фронтенда |
| `GET /api/health` | статус сервера |
| `GET /cache/…` | картинки подарков/аватары |

## Безопасность

`config.json` содержит секреты (сессия = доступ к аккаунту). Репозиторий —
только **Private**. Отзыв сессии: Telegram → Настройки → Устройства.
Токен бота перевыпускается у @BotFather (/revoke).
