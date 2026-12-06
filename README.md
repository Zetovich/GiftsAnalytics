# tg-gift-analytics — аналитика Telegram-подарков

Сервис в духе app.see.tg: **Поиск NFT** по коллекциям (модель/узор/фон/номер),
**владельцы** по @username/ID, профили с вкладками «Подарки»/«История», чипсы
«Улучшенные / Не улучшенные / Обычные» + тумблер «Скрытые», сетка подарков,
страница NFT-подарка (id гифта, модель/узор/фон с %, наличие, владелец,
оценка в TON) и модалка обычного подарка.

Стек: Node.js (Express) + Python (Telethon). **Команды на хостинге не нужны** —
python-библиотеки лежат в `vendor.zip` и распаковываются при первом запуске.

## Состав (плоский — всё в одной папке)

```
tg-gift-analytics/
├── server.js            # Node.js: статика + /api/* (+ авто-распаковка vendor.zip)
├── telethon_worker.py   # Telethon: подарки профиля + каталог + поиск NFT
├── index.html           # весь фронтенд (SPA одним файлом)
├── vendor.zip           # python-библиотеки (telethon, pyaes, rsa, pyasn1)
├── package.json         # express + postinstall-автоустановка
├── package-lock.json
├── render.yaml          # конфиг Render (Runtime: Node)
├── Dockerfile           # запасной вариант (Runtime: Docker, если нет python3)
├── requirements.txt
├── config.json          # ← ВСЕ НАСТРОЙКИ СЮДА
├── README.md
└── PUT_SESSION_HERE.txt # шпаргалка (удалите после заполнения config.json)
```

## config.json — единственное место настроек

```json
{
  "api_id": 1234567,
  "api_hash": "0123456789abcdef0123456789abcdef",
  "session_string": "1AbC...",
  "bot_token": "123456789:AA...",
  "bot_username": "my_gift_bot"
}
```

- `api_id` / `api_hash` — my.telegram.org → API development tools;
- `session_string` — из APK «TG Session Maker» («Скопировать session.string»);
- `bot_token` / `bot_username` — бот от @BotFather (для вкладки «Профиль»).

⚠️ Репозиторий — только **Private** (сессия = доступ к аккаунту).
Отзыв сессии: Telegram → Настройки → Устройства.

## Деплой с телефона: GitHub → Render

1. Заполните `config.json`, удалите `PUT_SESSION_HERE.txt`.
2. GitHub → New repository (**Private**) → «uploading an existing file» →
   выделите **все файлы разом** (папок нет, всё одним уровнем) → Commit.
3. Render → New → Web Service → репозиторий → Deploy (Runtime Node).
   В логах: `vendor/ распакован из vendor.zip` — Python-часть готова.
4. @BotFather → /setmenubutton → `https://ваш-проект.onrender.com`
   — вкладка «Профиль» покажет ваши Telegram-данные.

Если в логах «python3: не найден» — смените Runtime на Docker и Deploy
(Dockerfile уже в проекте).

## Откуда берутся данные

| Раздел | Источник |
|---|---|
| Профили, подарки, скрытые | `payments.getSavedStarGifts` (ваш аккаунт сессии) |
| Каталог NFT-коллекций | `payments.getStarGifts` (каталог Telegram) |
| Поиск NFT по фильтрам | `payments.getResaleStarGifts` (вторичный рынок Telegram) |
| Страница NFT, атрибуты, % редкости | данные `starGiftUnique` |
| Оценка/флор в TON | `payments.getUniqueStarGiftValueInfo` |
| История продаж, похожие продажи | **недоступно** (см. вкладка «История» на NFT) |
| Реакции/комментарии/блокировка | не входят в MVP |

Ограничение Telegram: скрытые (не закреплённые) подарки выдаются только для
собственного аккаунта сессии — у чужих профилей тумблер «Скрытые» вернёт пусто.

## API

| Эндпоинт | Описание |
|---|---|
| `GET /api/user/@username` | профиль + подарки (`?hidden=1` — с скрытыми) |
| `GET /api/collections` | каталог NFT-коллекций |
| `GET /api/nft?gift_id=&model=&pattern=&backdrop=&num=1-5` | поиск на вторичном рынке |
| `GET /api/nft_info?slug=` | страница NFT-подарка + оценка |
| `POST /api/me {initData}` | профиль текущего пользователя из бота |
| `GET /api/public`, `/api/health` | служебные |
| `GET /cache/…` | картинки подарков/аватары |

## Локальный запуск

```bash
npm install          # express (+ попытка pip-установки в vendor/ — необязательно)
node server.js       # настройки из config.json
MOCK=1 node server.js  # демо без Telegram
```
