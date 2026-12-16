# SHELIKI Control v2

Production-ready контроллер для роботов-пылесосов на платформе Tuya (`SHELIKI D60S MAX`, `S1`, `N5`):
- Управление с телефона и ПК (адаптивный WebSocket UI + опциональный `APP_PIN`).
- Надёжный планировщик уборки (APScheduler, 3 ретрая с проверкой старта + очередь дозапуска 2 часа при офлайне).
- Сброс LiDAR-карты (`reset_map`) после переноса зарядной станции + расшифровка ошибок (`wheel_sus`, `anti_falling`, `no_find_charger` и др.).
- Каноничные звуки **R2-D2** (старт, завершение, ошибка) + **американский рок** во время уборки:
  - **Spotify Web API OAuth2 + Spotify Connect** (работает 24/7 с любого сервера без включённого ПК),
  - либо **локальные MP3/WAV треки** (через динамик сервера или напрямую в браузере).
- Два транспорта (`TRANSPORT_MODE`): `lan` (прямо по TCP `6668` без облака), `cloud` (Tuya Cloud OpenAPI для внешнего VPS), `hybrid`.

## Локальный запуск

```bash
cp .env.example .env
./start.sh
```
Открой `http://localhost:8799` (или `http://<IP_сервера>:8799` с телефона).

## Подключение Spotify (OAuth2 + Spotify Connect)

1. Открой https://developer.spotify.com/dashboard → **Create App**.
2. В **Redirect URIs** добавь:
   - локально: `http://127.0.0.1:8799/api/spotify/callback`
   - на сервере: `https://your-domain.com/api/spotify/callback`
3. Пропиши `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET`, `SPOTIFY_REDIRECT_URI` в `.env`.
4. Перезапусти сервер → вкладка **🎸 R2-D2 & Рок** → **Войти в Spotify** → выбери устройство Spotify Connect и плейлист рока.

## Деплой на сервер 24/7 (Docker)

### Вариант 1: Домашний сервер / Raspberry Pi (лучший вариант — локальный LAN без облака)
```bash
cp .env.example .env
# Задай APP_PIN, TRANSPORT_MODE=lan, SPOTIFY_*
docker compose up -d --build
```
Для доступа с телефона вне дома — подними Tailscale / Cloudflare Tunnel / reverse proxy на порт `8799`.

### Вариант 2: Внешний VPS (без домашнего железа)
1. В `.env` поставь `TRANSPORT_MODE=cloud`, задай `TUYA_CLOUD_REGION`, `TUYA_CLOUD_CLIENT_ID`, `TUYA_CLOUD_SECRET` и `APP_PIN`.
2. В `docker-compose.yml` закомментируй `network_mode: host` и раскомментируй `ports: - "8799:8799"`.
3. `docker compose up -d --build` (за nginx/Caddy с HTTPS).

## Тесты

```bash
./.venv/bin/pytest -v
```
