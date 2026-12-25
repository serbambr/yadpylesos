# Установка на Fedora WS (и аналогичные десктопные Linux)

Инструкция для установки и использования Я.Д-Пылесос на десктопных Linux (Fedora, Ubuntu, Debian). Пошаговые пояснения — в `MANUAL_INSTALL.md` (NAS-версия); этот документ — краткий маршрут с десктопной спецификой.

## Шаг 1. Требования

1. Linux x86-64 (Fedora, Ubuntu, Debian и т.д.).
2. Docker Engine:
```bash
sudo dnf install docker-ce docker-ce-cli containerd.io
sudo systemctl enable --now docker
sudo usermod -aG docker $USER   # перелогиниться после этого
```

## Шаг 2. Файлы проекта

Клонируйте репозиторий и перейдите в каталог проекта:

```bash
git clone <URL-репозитория> && cd yadpylesos
```

**Артефакты сборки.** Каталог `build_assets/` содержит крупные бинарники и поставляется отдельно (не входит в репозиторий). Скачайте и разложите:

```bash
mkdir -p build_assets/xray/amd64
# Xray-core — в подкаталог своей архитектуры (amd64 для x86-64):
wget https://github.com/XTLS/Xray-core/releases/download/v26.7.28/Xray-linux-64.zip -O build_assets/xray/amd64/Xray-linux-64.zip
# bgutil PO-провайдер (исходники сервера; каталог создаётся копированием — без mkdir):
curl -sL -o /tmp/bgutil-src.tar.gz "https://github.com/Brainicism/bgutil-ytdlp-pot-provider/archive/refs/tags/1.3.2.tar.gz"
tar -xzf /tmp/bgutil-src.tar.gz -C /tmp/
cp -r /tmp/bgutil-ytdlp-pot-provider-1.3.2/server build_assets/bgutil-server
```

Затем собрать серверные зависимости (Node-модули) внутри временного контейнера. Реестр — по двойной ссылке: основной npmmirror, при его отказе — registry.npmjs.org (в выводе пишется, какой сработал):

```bash
docker run --rm -v "$PWD/build_assets/bgutil-server":/build -w /build node:22-slim \
  sh -c 'npm ci --registry https://registry.npmmirror.com || { echo ">>> npm: npmmirror недоступен — перехожу на registry.npmjs.org"; npm ci --registry https://registry.npmjs.org; } && npx tsc'
```

После этого в `build_assets/bgutil-server/build/main.js` должен существовать собранный сервер — ровно этот путь ждут Dockerfile и код (`/opt/bgutil/build/main.js`). В `build_assets/xray/amd64/` должен лежать ровно один `*.zip`: сборка это проверяет и заодно запускает `xray` и загружает `canvas` bgutil — на x86-64 артефакты собираются заново на самом хосте (bgutil с `node_modules` чужой архитектуры не загрузится).

> Версии Xray и bgutil должны совпадать с указанными в Dockerfile (комментарий над `COPY` xray, пин провайдера).

## Шаг 3. Структура каталогов

```bash
mkdir -p auth db report vpn config history backup cache/yt-dlp cache/pip-user
chmod 700 auth
```

## Шаг 4. Конфигурация

```bash
cat << 'CFG' > config/config.yaml
paths:
  db_dir: "/db"
  report_dir: "/report"
  download_dir: "/download"
  auth_dir: "/auth"
  vpn_dir: "/vpn"
CFG
```

## Шаг 5. Переменные окружения (.env)

Проще всего — сгенерировать шаблон автоматическим установщиком (не собирая образ):

```bash
./install.sh   # создаст .env и структуру каталогов; сборку можно прервать/повторить отдельно
```
Затем отредактируйте `.env` (минимум — `DNS_SERVERS`). Полный образец с таблицей настроек — в `MANUAL_INSTALL.md` (Шаг 5): шаблон установщика краткий, только обязательный минимум. Все переменные валидируются при старте.

## Шаг 6. Сборка образа

```bash
docker build -t yadpylesos-slim -f Dockerfile.yadpylesos-slim .
```

Xray берётся из `build_assets/xray/amd64/`. Внешние источники идут по двойным ссылкам (apt: зеркало Яндекса → `ftp.ru.debian.org`; pip: NJU → aliyun), отказ основного виден в логе строкой `>>>`; NodeSource без запасного зеркала проверяется до установки.

Проверка:

```bash
docker run --rm yadpylesos-slim sh -c 'node --version && xray version | head -n 1 && ls /opt/bgutil/build/main.js'
```

## Шаг 7. Ярлык

```bash
sudo ln -sf $(pwd)/yadpylesos.sh /usr/local/bin/yadpylesos
```

## Шаг 8. Авторизация

*   **Яндекс:** OAuth-токен в `auth/.yad_token` + `./yadpylesos --auth-enable`; либо куки `auth/ya.ru.txt`.
*   **YouTube (для 18+ и приватного):** куки из **инкогнито-вкладки** (плагин «Get cookies locally») → `auth/youtube.com.txt`, вкладку закрыть сразу после экспорта. Протокол и признаки протухания — в `USAGE.md`.
*   **Telegram (каналы):** `auth/tg_api.json` с `api_id` и `api_hash`, затем `./yadpylesos --tg-login --vpn`. Протокол — в `USAGE.md`.
*   **Google Drive:** ключ API в `auth/g_api_key` либо OAuth: `auth/g_client_id`, `auth/g_client_secret` и `./yadpylesos --g-login`. Протокол — в `USAGE.md`.
*   Статус: `./yadpylesos --auth-status '<ссылка>'`.

## Шаг 9. VPN (необязательно)

Пул серверов — файлы `vpn/link*.txt` (`vless://`, `trojan://`, JSON Xray, включая hysteria). Файлы с префиксом `_` — вне пула. Туннель поднимается автоматически при банах или с флагом `--vpn`. Проверка: `./yadpylesos --vpn-test`.

## Шаг 10. Запуск

```bash
yadpylesos 'my_folder' 'https://disk.yandex.ru/d/XXXX' '/home/ваш_пользователь/Downloads' 0 -v
yadpylesos 'mychannel' 'https://www.youtube.com/@name/videos' '/home/ваш_пользователь/Downloads/yt' 0 -v --notify-tg
```

Скачанные файлы принадлежат вашему пользователю (UID/GID пробрасывается в контейнер автоматически).

## Шаг 11. Обслуживание

*   Логи сессий — `report/<имя>_<дата>.txt`; консольные — `docker logs -f <имя>`.
*   Статистика БД и телеметрия — `yadpylesos --db-stats`; целостность — `--db-check`; сжатие — `--vacuum`.
*   Качество кода — `./check.sh`.

Дальнейшее — в `USAGE.md` (полное руководство: флаги, куки-модель YouTube, VPN, Telegram, антибан).
