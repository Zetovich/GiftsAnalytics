# Запасной вариант деплоя Render (если у Node-окружения нет python3).
# Render → New → Web Service → Runtime: Docker → тот же репозиторий.
FROM node:20-bookworm-slim

RUN apt-get update && apt-get install -y --no-install-recommends python3 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY package*.json ./
RUN npm install --omit=dev
COPY . .

# vendor/ распакуется из vendor.zip при первом запуске (server.js)
ENV NODE_ENV=production
EXPOSE 3000
CMD ["node", "server.js"]
