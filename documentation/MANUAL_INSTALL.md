# Ручная установка Я.Д-Пылесос (YA.D-Pylesos)

Инструкция для тех, кто хочет пройти процесс установки пошагово, либо не может воспользоваться скриптом автоматической установки (`./install.sh`).

## Шаг 1. Требования к системе

1. Linux ARM64 (QNAP, Synology, Raspberry Pi) или Linux x86-64 (Ubuntu, Fedora, Debian).
2. Docker. На QNAP — приложение Container Station; на обычном Linux — Docker Engine.
3. Доступ к терминалу (SSH) с правами администратора (`sudo`).
4. Доступ в интернет для Docker (базовые образы и зависимости ставятся через зеркала; критичные бинарники поставляются в комплекте — см. Шаг 6).

## Шаг 2. Файлы проекта и артефакты сборки

Клонируйте репозиторий и перейдите в каталог проекта:

```bash
git clone <URL-репозитория> && cd yadpylesos
```

**Артефакты сборки.** Каталог `build_assets/` содержит крупные бинарники и поставляется отдельно (не входит в репозиторий). Скачайте и разложите:

```bash
mkdir -p build_assets/xray/arm64
# Xray-core — в подкаталог своей архитектуры (arm64 для aarch64: QNAP, Synology, Raspberry Pi; amd64 для x86-64):
wget https://github.com/XTLS/Xray-core/releases/download/v26.7.28/Xray-linux-arm64-v8a.zip -O build_assets/xray/arm64/Xray-linux-arm64-v8a.zip
# bgutil PO-провайдер (исходники сервера; каталог создаётся копированием — без mkdir):
curl -sL -o /tmp/bgutil-src.tar.gz "https://github.com/Brainicism/bgutil-ytdlp-pot-provider/archive/refs/tags/1.3.2.tar.gz"
tar -xzf /tmp/bgutil-src.tar.gz -C /tmp/
cp -r /tmp/bgutil-ytdlp-pot-provider-1.3.2/server build_assets/bgutil-server
```

Затем собрать серверные зависимости (Node-модули) во временном контейнере. Реестр — по двойной ссылке: основной npmmirror, при его отказе — registry.npmjs.org (в выводе пишется, какой сработал):

```bash
docker run --rm -v "$PWD/build_assets/bgutil-server":/build -w /build node:22-slim \
  sh -c 'npm ci --registry https://registry.npmmirror.com || { echo ">>> npm: npmmirror недоступен — перехожу на registry.npmjs.org"; npm ci --registry https://registry.npmjs.org; } && npx tsc'
```

После этого в `build_assets/bgutil-server/build/main.js` должен существовать собранный сервер — ровно этот путь ждут Dockerfile и код (`/opt/bgutil/build/main.js`). В `build_assets/xray/<архитектура>/` должен лежать ровно один `*.zip`: сборка это проверяет и заодно запускает `xray` и загружает `canvas` bgutil — чужая архитектура или несобранные модули дают отказ при сборке.

> Версии Xray и bgutil должны совпадать с указанными в Dockerfile (комментарий над `COPY` xray, пин провайдера).

Для x86-64-хостов — `Xray-linux-64.zip` в `build_assets/xray/amd64/` (см. `MANUAL_INSTALL_FEDORA44WS.md`).

## Шаг 3. Структура каталогов

```bash
mkdir -p auth db report vpn config history backup build_assets cache/yt-dlp cache/pip-user
chmod 700 auth
```

Назначение: `auth/` — секреты (700), `db/` — базы ссылок и телеметрия, `report/` — логи и отчёты, `vpn/` — пул серверов, `config/` — конфигурация, `history/` — архив скачанного YouTube и Boosty, `cache/yt-dlp/` — persistent-кэш решателя JS-челленджей, `cache/pip-user/` — пакеты, которые контейнер ставит себе через `pip --user` (обновлённый yt-dlp живёт здесь между сессиями), `build_assets/` — поставляемые бинарники/артефакты.

## Шаг 4. Файл конфигурации config/config.yaml

Файл создаётся **в каталоге config/** (монтируется в контейнер как /config):

```bash
cat << 'CFG' > config/config.yaml
paths:
  db_dir: "/db"
  report_dir: "/report"
  download_dir: "/download"
  auth_dir: "/auth"
  vpn_dir: "/vpn"
CFG

Пути в файле — внутри контейнера: обёрточный скрипт подключает в них каталоги проекта (`db/` → `/db`, `report/` → `/report`, `auth/` → `/auth`, `vpn/` → `/vpn`, `config/` → `/config`, только чтение; папка приёма → `/download`). Неизвестный ключ в секции `paths` останавливает запуск — с перечислением допустимых.
```

## Шаг 5. Файл переменных окружения (.env)

```bash
cat << 'ENV' > .env
TZ=Europe/Moscow
DNS_SERVERS="8.8.8.8 1.1.1.1"
DOCKER_IMG=yadpylesos-slim
THERMAL_CPU_PATH="/sys/devices/virtual/thermal/thermal_zone0/temp"
MANAGER_HOST_ROOTS="/share /volume* /mnt /media /run/media"

# Журналы
LOG_MAX_SIZE=10m
LOG_MAX_FILES=5
LOG_RETENTION_DAYS=14

# Скачивание
CHUNK_SIZE_MB=10
MULTITHREAD_SIZE_MB=100
MAX_RETRIES=5
DOWNLOAD_ATTEMPTS=2
BROWSER_CHOICE=1
CACHE_SAVE_INTERVAL=300
STATUS_LOG_INTERVAL=300
TRACE_INTERVAL=60

# Антибан
INITIAL_BAN_WAIT=30
MAX_BAN_WAIT=300
ANTIBAN_429_SERIES=5
ANTIBAN_PAUSE_SEC=60
ANTIBAN_PAUSES_LIMIT=3

# Видео (yt-dlp)
VIDEO_ENGINE_UPDATE_DAYS=1
VIDEO_DOWNLOAD_TIMEOUT=300
POT_START_TIMEOUT=60
XDG_CACHE_HOME=/cache-yt

# Кэш, базы, телеметрия
CACHE_TTL_DAYS=7
TELEMETRY_RETENTION_DAYS=30
DB_STATS_LIMIT=10

# Гомеостаз
TEMP_CPU_HIGH=75
TEMP_CPU_LOW=60
LOAD_HIGH=4.0
LOAD_LOW=2.0
IO_LATENCY_THRESHOLD_MS=2000

# VPN, Telegram, Google Drive
PROXY_PORT=10808
VPN_SCAN_TIMEOUT=20
VPN_ROTATE_AFTER=5
TG_HISTORY_LIMIT=0
TG_MSG_PAUSE_SEC=2
GOOGLE_EXPORT_DOCS=1
ENV
```

Все переменные валидируются при старте: ошибка формата даёт человекочитаемое сообщение, а не traceback.

Значения в образце — по умолчанию, кроме `LOG_MAX_SIZE=10m` и `DB_STATS_LIMIT=10` (в коде 5m и 20). В образец не включены три рабочие настройки таблицы: `DIRECT_LINKS_FILE`, `TAIL_LINES` и `CONTAINER_POLL_INTERVAL` — значения по умолчанию подходят; ещё две строки таблицы в конце — про настройки, которые роли не играют, в образце их тоже нет. Таблица настроек — что читает код:

| Переменная | По умолчанию | Что делает |
|---|---|---|
| `TZ` | Europe/Moscow | Часовой пояс контейнера |
| `DNS_SERVERS` | нет — обязательна | Адреса DNS контейнера через пробел; без переменной обёртка останавливается до запуска контейнера |
| `DOCKER_IMG` | yadpylesos-slim | Имя образа Docker |
| `THERMAL_CPU_PATH` | /sys/devices/virtual/thermal/thermal_zone0/temp | Файл датчика температуры CPU хоста. Без строки — значение по умолчанию; том подключается (только для чтения), только если файл на хосте существует — иначе Docker создал бы на его месте каталог; файла нет — в панели `--trace-status` температура «Н/Д» |
| `MANAGER_HOST_ROOTS` | /share /volume* /mnt /media /run/media | Корни хоста, видимые менеджеру ссылок (`--batch`): по ним работает Tab в поле «Папка назначения». Через пробел, допускается шаблон `*`. В контейнер менеджера подключаются только существующие каталоги, тем же путём и только для чтения; несуществующие пропускаются. На скачивание не влияет |
| `LOG_MAX_SIZE` | приложение: 5m; обёртка: 10m | Одно имя — два журнала: приложение вращает журнал сессии в `report/`, обёртка задаёт лимит журнала контейнера (`docker logs`). Без строки каждый берёт своё значение. Число байтов или число с суффиксом `m`/`k` (примеры: 5m, 512k, 1048576) |
| `LOG_MAX_FILES` | приложение: 5; обёртка: 3 | Сколько файлов журнала хранится при ротации: у приложения и у контейнера свои значения по умолчанию |
| `LOG_RETENTION_DAYS` | 14 | Сколько дней хранятся журналы сессий в `report/` |
| `CHUNK_SIZE_MB` | 10 | Размер блока данных при скачивании, МБ |
| `MULTITHREAD_SIZE_MB` | 100 | Файл крупнее этого значения (МБ) качается несколькими потоками |
| `MAX_RETRIES` | 5 | Повторов запроса к API Яндекса и повторов блока данных при сбое сети |
| `DOWNLOAD_ATTEMPTS` | 2 | Попыток скачивания одного файла |
| `BROWSER_CHOICE` | 1 | Начальный профиль браузера (User-Agent) сессии Яндекса, 1–3 |
| `CACHE_SAVE_INTERVAL` | 300 | Период автоматического сохранения кэша дерева, с |
| `STATUS_LOG_INTERVAL` | 300 | Период строки состояния в журнал, с |
| `TRACE_INTERVAL` | 60 | Период панели `--trace-status`, с |
| `XDG_CACHE_HOME` | — (оставляйте /cache-yt) | Каталог кэша yt-dlp внутри контейнера; наш код его не читает — оставляйте `/cache-yt`, туда подключён `cache/yt-dlp/` |
| `INITIAL_BAN_WAIT` | 30 | Начальная пауза при бане API Яндекса, с |
| `MAX_BAN_WAIT` | 300 | Потолок паузы при бане API Яндекса: каждая следующая вдвое дольше, но не дольше этого значения, с |
| `ANTIBAN_429_SERIES` | 5 | Сколько ответов 429 подряд включают паузу антибана YouTube |
| `ANTIBAN_PAUSE_SEC` | 60 | Длительность этой паузы, с |
| `ANTIBAN_PAUSES_LIMIT` | 3 | Сколько пауз подряд без единого успеха между сериями выдерживает сессия, прежде чем остановиться |
| `VIDEO_ENGINE_UPDATE_DAYS` | 1 | Как часто проверять обновление yt-dlp, дней; отрицательное значение отключает проверку |
| `VIDEO_DOWNLOAD_TIMEOUT` | 300 | Сколько секунд yt-dlp может не печатать ничего, прежде чем запуск остановится как зависший; тихим фазам даётся втрое больше |
| `POT_START_TIMEOUT` | 60 | Сколько секунд ждать готовности PO-провайдера (bgutil) после его запуска |
| `CACHE_TTL_DAYS` | 7 | Срок жизни кэша дерева (Яндекс, Google Drive), дней |
| `TELEMETRY_RETENTION_DAYS` | 30 | Срок хранения записей телеметрии, дней |
| `DB_STATS_LIMIT` | 20 | Сколько последних сессий на провайдера показывает `--db-stats` |
| `TEMP_CPU_HIGH` | 75 | Температура CPU, °C, выше которой потоки снижаются |
| `TEMP_CPU_LOW` | 60 | Температура CPU, °C, ниже которой потоки возвращаются |
| `LOAD_HIGH` | 4.0 | Load Average, выше которого потоки снижаются |
| `LOAD_LOW` | 2.0 | Load Average, ниже которого потоки возвращаются |
| `IO_LATENCY_THRESHOLD_MS` | 2000 | Задержка записи на диск, мс, выше которой потоки снижаются |
| `PROXY_PORT` | 10808 | Порт SOCKS туннеля; HTTP-порт — следующий за ним |
| `VPN_SCAN_TIMEOUT` | 20 | Сколько секунд ждать открытия порта туннеля после запуска сервера; не открылся — берётся следующий сервер |
| `VPN_ROTATE_AFTER` | 5 | Сколько ответов 429 подряд от Яндекса выдерживает сессия, прежде чем сменить туннель: под туннелем — ротация сервера, без туннеля — подъём туннеля; сменить не удалось — остановка с сохранением кэша и состояния. Порог слежки за туннелем (5 неудачных проверок подряд, проверка раз в минуту) задан в коде числом и этой настройкой не меняется |
| `TG_HISTORY_LIMIT` | 0 | Сколько сообщений канала обработать за запуск, от новых к старым; 0 — вся история |
| `TG_MSG_PAUSE_SEC` | 2 | Пауза после сообщения Telegram, за которым обращались за медиа, с |
| `GOOGLE_EXPORT_DOCS` | 1 | Выгружать Google Docs, Таблицы и Презентации файлами; `0`, `off` или `false` выключает |
| `DIRECT_LINKS_FILE` | /config/direct_links.txt | Путь к списку прямых ссылок внутри контейнера |
| `TAIL_LINES` | 50 | Сколько последних строк журнала контейнера показывать при запуске (обёртка) |
| `CONTAINER_POLL_INTERVAL` | 10 | Период опроса состояния контейнера в `--batch-auto`, с (обёртка) |
| `QUEUE_LIMIT` | 10000 — код не использует | Читается при старте, но очередь берётся из БД по одному файлу — значение не использует ни один модуль. В образце её нет; строка осталась в шаблоне `install.sh` |
| `FAILED_REPORT_INTERVAL` | — | Никто не читает; в образце её нет |

Последние две строки — про настройки, которые роли не играют: `QUEUE_LIMIT` читается при старте, но ни один модуль её значение не использует, а `FAILED_REPORT_INTERVAL` не читает никто.

## Шаг 6. Сборка Docker-образа

```bash
sudo docker build -t yadpylesos-slim -f Dockerfile.yadpylesos-slim .
```

Сборка включает: Python 3.12-slim, Node.js 24 (через NodeSource), Xray-core и bgutil-провайдер из `build_assets/` (получены в Шаге 2), Python-зависимости из requirements.txt (yt-dlp, mutagen, curl_cffi, bgutil-плагин, tgcrypto). Внешние источники идут по двойным ссылкам: apt — зеркало Яндекса, при отказе `ftp.ru.debian.org`; pip — зеркало NJU, при отказе aliyun. Отказ основного источника виден в логе сборки строкой `>>>`. NodeSource остаётся без запасного зеркала: его доступность проверяется до установки, при отказе сборка честно падает за 30 секунд. В контекст сборки попадает только то, что разрешено в `.dockerignore` (артефакты и requirements.txt) — секреты в него не уходят.

Проверка сборки:

```bash
docker run --rm yadpylesos-slim sh -c 'node --version && xray version | head -n 1 && ls /opt/bgutil/build/main.js'
```

## Шаг 7. Ярлык запуска

```bash
ln -s yadpylesos.sh yadpylesos
```

## Шаг 8. Авторизация

### Яндекс (OAuth — рекомендуется)
1. Получите OAuth-токен на `https://oauth.yandex.ru/` (права: «Чтение всего Диска», «Доступ к информации о Диске»).
2. Сохраните токен в `auth/.yad_token`.
3. Включите: `./yadpylesos --auth-enable`.
Альтернатива — куки Яндекс: экспортируйте плагином «Get cookies.txt-Locally» с сайта disk.yandex.ru в файл `auth/ya.ru.txt`.

### YouTube (cookies — обязательны для 18+ и приватного контента)
1. Откройте **инкогнито-вкладку**, войдите в аккаунт YouTube (аккаунт должен иметь подтверждённый возраст).
2. На открытой вкладке экспортируйте куки плагином «Get cookies locally».
3. **Сразу закройте инкогнито-вкладку** и больше этой сессией не пользуйтесь.
4. Положите файл как `auth/youtube.com.txt`.
5. Проверка: `./yadpylesos --auth-status '<youtube-ссылка>'`.

Дальше файл куки самообслуживается (yt-dlp обновляет его). Признак протухания — Telegram-уведомление «Куки ротированы» или недоступность 18+ → повторить экспорт.

### Telegram (для скачивания каналов)

1. Получите `api_id` и `api_hash` на my.telegram.org.
2. Создайте `auth/tg_api.json`:
   ```json
   {"api_id": 123456, "api_hash": "ВАШ_API_HASH"}
   ```
3. Войдите: `./yadpylesos --tg-login --vpn` — номер телефона, код из Telegram, при необходимости пароль 2FA. Сессия — `auth/tg_session.session`.
4. Проверка: `./yadpylesos --auth-status 't.me/<канал>'`.

### Google Drive (ключ API или OAuth)

1. **Ключ API:** положите ключ в файл `auth/g_api_key` — годится для публичных папок и файлов.
2. **OAuth:** положите в `auth/` файлы `g_client_id` и `g_client_secret`, затем `./yadpylesos --g-login` — откройте напечатанную ссылку, разрешите доступ и вставьте код из адресной строки; токен — `auth/g_token.json`. OAuth приоритетнее ключа.
3. Проверка: `./yadpylesos --auth-status '<ссылка Google Drive>'`.

## Шаг 9. VPN (необязательно)

1. Создайте в каталоге `vpn/` файлы `link*.txt` (например, `link1.txt`) — по ссылке `vless://`, `trojan://` или JSON Xray (включая hysteria) на строку/файл.
2. Файлы с префиксом `_` (например, `_link_old.txt`) исключаются из пула — способ «выключить» сервер.
3. Туннель Xray запускается автоматически при банах/блокировках или принудительно с флагом `--vpn`. Порты: SOCKS=`PROXY_PORT`, HTTP=`PROXY_PORT+1` (по умолчанию 10808/10809).
4. Проверка пула: `./yadpylesos --vpn-test` (таблица серверов с IP).

## Готово!

Быстрый тест:

```bash
./yadpylesos 'my_folder' 'https://disk.yandex.ru/d/XXXX' '/share/...' 0 -v
```

Дальше — см. `USAGE.md` (полное руководство) и `README.md` (обзор возможностей). Для проверки качества кода — `./check.sh`.
