#!/bin/bash
# ==========================================
# Проект: Я.Д-Пылесос / YA.D-Pylesos
# Скрипт: install.sh (Автоматическая установка)
# ==========================================

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
CYAN='\033[0;36m'
NC='\033[0m'

BASE_DIR="$(cd "$(dirname "$0")" && pwd)"

echo -e "${CYAN}=== НАЧАЛО УСТАНОВКИ Я.Д-Пылесос ===${NC}"

# 1. Проверка Docker и прав доступа
echo -e "${YELLOW}[1/7]${NC} Проверка Docker..."
# Проверяем сборку, а не «docker info»: на NAS (QNAP) info отвечает и без sudo,
# а docker build без sudo падает. Проба — пустой образ из временного каталога
# (сеть не нужна); после успешной пробы образ-проба удаляется по метке.
build_probe() {
    local d rc
    d=$(mktemp -d "${TMPDIR:-/tmp}/yadpylesos-probe.XXXXXX") || return 1
    printf 'FROM scratch\nLABEL yadpylesos.probe=1\nCOPY . /probe\n' > "$d/Dockerfile"
    "$@" build -q "$d" > /dev/null 2>&1
    rc=$?
    rm -rf "$d"
    if [ "$rc" -eq 0 ]; then
        "$@" image prune -f --filter label=yadpylesos.probe=1 > /dev/null 2>&1 || true
    fi
    return "$rc"
}
if build_probe docker; then
    DOCKER_CMD="docker"
elif build_probe sudo docker; then
    DOCKER_CMD="sudo docker"
    echo -e "${YELLOW}Требуются права sudo для Docker.${NC}"
else
    echo -e "${RED}[ОШИБКА]${NC} Docker не установлен или нет прав на сборку!"
    echo -e "Установите Docker и добавьте пользователя в группу docker, либо запускайте скрипт с sudo."
    exit 1
fi
echo -e "${GREEN}Docker найден и доступен.${NC}"

# 2. Создание структуры папок
echo -e "${YELLOW}[2/7]${NC} Создание структуры папок..."
mkdir -p "$BASE_DIR/auth" "$BASE_DIR/db" "$BASE_DIR/report" "$BASE_DIR/vpn" "$BASE_DIR/config" "$BASE_DIR/history" "$BASE_DIR/backup" "$BASE_DIR/cache/yt-dlp" "$BASE_DIR/cache/pip-user"
chmod 700 "$BASE_DIR/auth"
echo -e "${GREEN}Папки (auth, cache/yt-dlp, cache/pip-user, config, db, history, backup, report, vpn) созданы.${NC}"

# 3. Создание файла конфигурации config.yaml
echo -e "${YELLOW}[3/7]${NC} Проверка config.yaml..."
if [ ! -f "$BASE_DIR/config/config.yaml" ]; then
    cat << 'CFG' > "$BASE_DIR/config/config.yaml"
paths:
  db_dir: "/db"
  report_dir: "/report"
  download_dir: "/download"
  auth_dir: "/auth"
  vpn_dir: "/vpn"
CFG
    echo -e "${GREEN}Файл config/config.yaml создан.${NC}"
else
    echo -e "${GREEN}Файл config/config.yaml уже существует.${NC}"
fi

# 4. Создание файла .env (SSOT)
echo -e "${YELLOW}[4/7]${NC} Проверка .env..."
if [ ! -f "$BASE_DIR/.env" ]; then
    cat << 'ENV' > "$BASE_DIR/.env"
TZ=Europe/Moscow
LOG_MAX_SIZE=10m
LOG_MAX_FILES=5
MAX_RETRIES=5
CHUNK_SIZE_MB=10
QUEUE_LIMIT=10000
MULTITHREAD_SIZE_MB=100
DOCKER_IMG=yadpylesos-slim
DNS_SERVERS="8.8.8.8 1.1.1.1"

# Датчик температуры CPU на хосте (том добавляется, только если файл есть; нет — в панели «Н/Д»)
THERMAL_CPU_PATH="/sys/devices/virtual/thermal/thermal_zone0/temp"
# Корни хоста, видимые менеджеру ссылок (./yadpylesos --batch: Tab по путям в поле «Папка»), через пробел, * — шаблон.
# Монтируются только существующие и только чтение (ADR-0020)
MANAGER_HOST_ROOTS="/share /volume* /mnt /media /run/media"
ENV
    echo -e "${GREEN}Файл .env создан.${NC}"
else
    echo -e "${GREEN}Файл .env уже существует.${NC}"
fi

# 5. Создание шаблона source_links.txt
echo -e "${YELLOW}[5/7]${NC} Проверка файла ссылок..."
if [ ! -f "$BASE_DIR/config/source_links.txt" ]; then
    echo "# Имя | Ссылка | Папка | Файлов | Опции" > "$BASE_DIR/config/source_links.txt"
    echo -e "${GREEN}Файл config/source_links.txt создан.${NC}"
else
    echo -e "${GREEN}Файл config/source_links.txt уже существует.${NC}"
fi

# 6. Сборка Docker-образа
echo -e "${YELLOW}[6/7]${NC} Сборка Docker-образа yadpylesos-slim..."
# Предпроверка артефактов: без них сборка падает лишь после долгих apt/Node-слоёв
case "$(uname -m)" in
    aarch64|arm64) XRAY_ARCH=arm64 ;;
    x86_64|amd64) XRAY_ARCH=amd64 ;;
    *) echo -e "${RED}[ОШИБКА]${NC} Неподдерживаемая архитектура: $(uname -m)."; exit 1 ;;
esac
MISSING=0
ls "$BASE_DIR/build_assets/xray/$XRAY_ARCH/"*.zip > /dev/null 2>&1 \
    || { echo -e "${RED}[ОШИБКА]${NC} Нет архива Xray: build_assets/xray/$XRAY_ARCH/*.zip"; MISSING=1; }
[ -f "$BASE_DIR/build_assets/bgutil-server/build/main.js" ] \
    || { echo -e "${RED}[ОШИБКА]${NC} bgutil не собран: нет build_assets/bgutil-server/build/main.js"; MISSING=1; }
[ -d "$BASE_DIR/build_assets/bgutil-server/node_modules/canvas" ] \
    || { echo -e "${RED}[ОШИБКА]${NC} bgutil без модулей: нет build_assets/bgutil-server/node_modules/canvas"; MISSING=1; }
if [ "$MISSING" -ne 0 ]; then
    echo -e "${YELLOW}[ИНФО]${NC} Артефакты готовятся по documentation/MANUAL_INSTALL.md, Шаг 2."
    exit 1
fi
if [ -f "$BASE_DIR/Dockerfile.yadpylesos-slim" ]; then
    if ! $DOCKER_CMD build -t yadpylesos-slim -f "$BASE_DIR/Dockerfile.yadpylesos-slim" "$BASE_DIR"; then
        echo -e "${RED}[ОШИБКА]${NC} Не удалось собрать Docker-образ."
        exit 1
    fi
    echo -e "${GREEN}Образ yadpylesos-slim успешно собран.${NC}"
else
    echo -e "${RED}[ОШИБКА]${NC} Файл Dockerfile.yadpylesos-slim не найден!"
    exit 1
fi

# 7. Создание алиаса (символической ссылки)
echo -e "${YELLOW}[7/7]${NC} Создание ярлыка запуска..."
if [ ! -L "$BASE_DIR/yadpylesos" ]; then
    ln -s yadpylesos.sh yadpylesos
    echo -e "${GREEN}Ярлык 'yadpylesos' создан.${NC}"
else
    echo -e "${GREEN}Ярлык 'yadpylesos' уже существует.${NC}"
fi

echo -e "${CYAN}=============================================${NC}"
echo -e "${GREEN}УСТАНОВКА ЗАВЕРШЕНА УСПЕШНО!${NC}"
echo -e "${CYAN}=============================================${NC}"
echo ""
echo "Для запуска скачивания используйте:"
echo -e "  ${GREEN}./yadpylesos 'имя' 'https://disk.yandex.ru/d/xxxx' '/share/...' 0 -v${NC}"
echo ""
echo "Для запуска пакетного режима (менеджер ссылок):"
echo -e "  ${GREEN}./yadpylesos --batch${NC}"
echo ""
echo "Для просмотра справки:"
echo -e "  ${GREEN}./yadpylesos -h${NC}"
