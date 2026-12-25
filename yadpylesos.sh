#!/bin/bash
# shellcheck disable=SC2001,SC2015,SC2004  # осознанные идиомы
# ==========================================
# Проект: Я.Д-Пылесос / YA.D-Pylesos
# Скрипт: yadpylesos.sh
# Версия: 15.6
# ==========================================

set -euo pipefail
cd "$(dirname "$0")" || exit 1

# Безопасное расширение PATH для cron
export PATH=$PATH:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
CYAN='\033[0;36m'
NC='\033[0m'

bash_log() {
    local color=$1
    local msg=$2
    local ts
    ts=$(date '+%Y-%m-%d %H:%M:%S')
    echo -e "${color}[${ts}] [INFO]${NC} ${msg}"
}

# №117: канонизация пути — защита от «//» и хвостовых слэшей.
# Первопричина инцидента 19.12: dest «…/aske/» + шаблон «$dest/*» → «…/aske//*»
# → карантин принят «вне dest» → вложенный bind → EXDEV → копирование и самоперенос.
norm_path() {
    local p="$1"
    while [[ "$p" == *//* ]]; do p="${p//\/\//\/}"; done
    while [[ "$p" == */ && "$p" != "/" ]]; do p="${p%/}"; done
    printf '%s\n' "$p"
}

if docker info > /dev/null 2>&1; then
    DOCKER_CMD="docker"
elif sudo docker info > /dev/null 2>&1; then
    DOCKER_CMD="sudo docker"
else
    echo -e "${RED}[ОШИБКА]${NC} Docker не установлен или нет прав доступа!"
    exit 1
fi

DOCKER_IMG="${DOCKER_IMG:-yadpylesos-slim}"

SCRIPT_RESOLVED="$(readlink -f "$0" 2>/dev/null || echo "$0")"
BASE_DIR="$(cd "$(dirname "$SCRIPT_RESOLVED")" && pwd)"
SCRIPT_PATH="$BASE_DIR/yadpylesos.py"
PID_FILE="$BASE_DIR/.pid"

REPORT_DIR="$BASE_DIR/report"
DB_DIR="$BASE_DIR/db"
AUTH_DIR="$BASE_DIR/auth"
SOURCES_TXT="$BASE_DIR/config/source_links.txt"
DIRECT_LINKS_TXT="$BASE_DIR/config/direct_links.txt"
ENV_FILE="$BASE_DIR/.env"
ENV_ARGS=()
DNS_ARGS=()
if [ -f "$ENV_FILE" ]; then
    set -a
    # shellcheck disable=SC1090  # динамический source .env — замысел
    . "$ENV_FILE"
    set +a
    export TZ="${TZ:-Europe/Moscow}"
    ENV_ARGS=(--env-file "$ENV_FILE")
fi

# Лимиты логов Docker (из .env или дефолты)
LOG_MAX_SIZE="${LOG_MAX_SIZE:-10m}"
LOG_MAX_FILES="${LOG_MAX_FILES:-3}"
LOG_OPTS="--log-opt max-size=${LOG_MAX_SIZE} --log-opt max-file=${LOG_MAX_FILES}"

show_help() {
    echo -e "${CYAN}=============================================${NC}"
    echo -e " Я.Д-Пылесос ${GREEN}v15.5${NC}"
    echo -e " Использование: ./yadpylesos '<Имя_контейнера>' '<Ссылка_на_источник>' '<Папка_назначения>' [Опции]"
    echo -e " Или для пакетного режима: ./yadpylesos --batch"
    echo -e "${CYAN}=============================================${NC}"
    echo " АРГУМЕНТЫ:"
    echo "  <Имя_контейнера>      Уникальное имя для процесса."
    echo "  <Ссылка_на_источник>  Ссылка (Яндекс.Диск / YouTube / Boosty / Google Drive / t.me/канал)."
    echo "  <Папка_назначения>    Локальный путь (должен СУЩЕСТВОВАТЬ; создаётся пользователем)."
    echo "  [Кол-во_файлов]       Ожидаемое количество файлов (для прогресс-бара)."
    echo -e "${CYAN}=============================================${NC}"
    echo "  --batch               Интерактивный менеджер ссылок."
    echo "  --batch-auto          Автоматический пакетный режим для cron."
    echo "  --refresh-cache       Принудительно обновить кэш дерева."
    echo "  --build-queue         Создать список без скачивания."
    echo -e "${CYAN}=============================================${NC}"
    echo "  --threads=N           Потоки для одного файла (1-8)."
    echo "  --quantity-files=N    Параллельное скачивание файлов (1-8)."
    echo "  --move-extra='/путь/' Перенос осиротевших файлов. Подпапка папки скачивания = мгновенно (rename)."
    echo "  --force               Игнорировать архив."
    echo "  --md5='имя_файла'     Проверить MD5 файла."
    echo -e "${CYAN}=============================================${NC}"
    echo "  --vpn                 Принудительный VPN при старте."
    echo "  --vpn-test            Тест всех VPN-серверов."
    echo "  --auth-enable         Включить OAuth 2.0."
    echo "  --auth-disable        Отключить OAuth 2.0."
    echo "  --auth-status         Проверка авторизации."
    echo "  --tg-login            Telegram: вход."
    echo "  --tg-logout           Telegram: выход."
    echo "  --g-login             Google: OAuth-вход."
    echo "  --ssl-off             Отключить проверку SSL."
    echo "  --homeostasis-off     Отключить гомеостаз."
    echo "  --simulate-ban        Симуляция бана (тест VPN)."
    echo -e "${CYAN}=============================================${NC}"
    echo "  --db-stats            Статистика всех БД."
    echo "  --db-check            Целостность всех БД."
    echo "  --vacuum              VACUUM всех БД."
    echo "  --drop-failed         Удалить failed-записи из БД перед прогоном."
    echo -e "${CYAN}=============================================${NC}"
    echo "  -v, --verbose         Подробное логирование."
    echo "  --trace-status        Панель состояния (раз в 60 сек)."
    echo "  --trace-mem           Профилировщик RAM."
    echo "  --notify-tg           Отчёт в Telegram."
    echo "  -h, --help            Помощь."
    echo -e "${CYAN}=============================================${NC}"
}

ask_yes_no() {
    local prompt="$1"
    local response
    while true; do
        read -r -p "$prompt (yes/no): " response
        response=$(echo "$response" | tr '[:upper:]' '[:lower:]')
        case "$response" in
            y|yes|д|да) return 0 ;;
            n|no|н|нет) return 1 ;;
            *) echo -e "${RED}Ошибка: yes / да или no / нет${NC}" ;;
        esac
    done
}

validate_folder() {
    # Модель «существует или отказ»: рантайм НИКОГДА не создаёт host-папки.
    # Создание — ответственность пользователя (подсказка) или install.sh.
    local folder="$1"
    if [ -d "$folder" ]; then
        if [ "$(stat -c '%u' "$folder")" != "$(id -u)" ]; then
            echo -e "${YELLOW}[ВНИМАНИЕ]${NC} Папка '$folder' принадлежит uid $(stat -c '%u' "$folder"), а не вам."
            echo -e "${YELLOW}[ИНФО]${NC} docker не запишет. Исправьте: sudo chown -R $(id -u):$(id -g) '$folder'"
            return 1
        fi
        return 0
    fi
    echo -e "${RED}[ОШИБКА]${NC} Папка '$folder' не существует."
    echo -e "${YELLOW}[ИНФО]${NC} Создайте: mkdir -p '$folder'"
    return 1
}

# Атомарная замена файла: новое содержимое приходит на стандартный ввод.
# Временный файл создаётся в том же каталоге, что и заменяемый, — тогда mv это rename(2)
# на любой файловой системе, и читатель не видит наполовину записанный файл.
# Права переносятся с оригинала (mktemp даёт 600). Не записалось — временный файл
# удалён, оригинал прежний. Выход: 0 — заменён, 1 — оригинал не тронут.
swap_file() {
    local sf_dst="$1" sf_tmp sf_rc=0
    sf_tmp=$(mktemp "$sf_dst.XXXXXX") || return 1
    chmod "$(stat -c '%a' "$sf_dst")" "$sf_tmp" || sf_rc=$?
    [ "$sf_rc" -ne 0 ] || cat > "$sf_tmp" || sf_rc=$?
    if [ "$sf_rc" -ne 0 ]; then
        rm -f "$sf_tmp"
        echo -e "${RED}[ОШИБКА]${NC} Не удалось записать '$sf_dst' — файл оставлен прежним." >&2
        return 1
    fi
    mv -f "$sf_tmp" "$sf_dst"
}

upsert_source() {
    [ ! -f "$SOURCES_TXT" ] && echo "# Имя | Ссылка | Папка | Файлов | Опции" > "$SOURCES_TXT"
    local u_cname="$1" u_link="$2" u_dest="$3" u_total="$4" u_opts="${5:-}"
    local found=0
    {
        while IFS= read -r line || [ -n "$line" ]; do
            local clean_line
            clean_line=$(echo "$line" | sed 's/^#//')
            local line_cname
            line_cname=$(echo "$clean_line" | cut -d'|' -f1 | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
            if [ "$line_cname" == "$u_cname" ]; then
                local old_opts
                old_opts=$(echo "$clean_line" | cut -d'|' -f5 | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
                echo "# $u_cname | $u_link | $u_dest | $u_total | $old_opts"
                found=1
            else
                echo "$line"
            fi
        done < "$SOURCES_TXT"
        if [ "$found" -eq 0 ]; then
            echo "# $u_cname | $u_link | $u_dest | $u_total | $u_opts"
        fi
    } | swap_file "$SOURCES_TXT"
}

parse_args() {
    while [[ "$#" -gt 0 ]]; do
        case $1 in
            -v|--verbose) VERBOSE_FLAG="1" ;;
            --refresh-cache) REFRESH_CACHE="1" ;;
            --build-queue) BUILD_QUEUE="1" ;;
            --vpn) USE_VPN="1" ;;
            --drop-failed) DROP_FAILED="1" ;;
            --auth-enable) ;;
            --auth-disable) ;;
            --homeostasis-off) HOMEOSTASIS_OFF="1" ;;
            --simulate-ban) SIMULATE_BAN="1" ;;
            --ssl-off) SSL_OFF="1" ;;
            --notify-tg) NOTIFY_TG="1" ;;
            --force) FORCE_FLAG="1" ;;
            --trace-mem) TRACE_MEM="1" ;;
            --trace-status) TRACE_STATUS="1" ;;
            --threads=*)
                NUM_THREADS="${1#*=}"
                if ! [[ "$NUM_THREADS" =~ ^[0-9]+$ ]] || [ "$NUM_THREADS" -lt 1 ] || [ "$NUM_THREADS" -gt 8 ]; then
                    echo -e "${RED}[ОШИБКА]${NC} --threads от 1 до 8."; exit 1
                fi ;;
            --quantity-files=*)
                Q_FILES="${1#*=}"
                if ! [[ "$Q_FILES" =~ ^[0-9]+$ ]] || [ "$Q_FILES" -lt 1 ] || [ "$Q_FILES" -gt 8 ]; then
                    echo -e "${RED}[ОШИБКА]${NC} --quantity-files от 1 до 8."; exit 1
                fi ;;
            --md5=*) MD5_TARGET="${1#*=}" ;;
            --move-extra=*) MOVE_EXTRA="$(norm_path "${1#*=}")" ;;  # №117
            *) [[ "$1" =~ ^[0-9]+$ ]] && TOTAL_FILES=$1 || { echo -e "${RED}[ОШИБКА]${NC} Неизвестный аргумент: $1"; exit 1; } ;;
        esac
        shift
    done
}

cleanup() {
    local CNAME=$1
    if [ -z "$CNAME" ]; then return; fi
    if $DOCKER_CMD inspect -f '{{.State.Status}}' "$CNAME" 2>/dev/null | grep -qw "exited"; then
        $DOCKER_CMD rm "$CNAME" > /dev/null 2>&1
        bash_log "${GREEN}" "Контейнер $CNAME удален."
    fi
    if [ -z "${DOCKER_IMG:-}" ]; then return; fi
    local stale_ids
    stale_ids=$($DOCKER_CMD ps -aq --filter "ancestor=$DOCKER_IMG" --filter "status=exited" 2>/dev/null || true)
    if [ -n "$stale_ids" ]; then
        # shellcheck disable=SC2086  # word-splitting: список ID
        $DOCKER_CMD rm $stale_ids > /dev/null 2>&1 || true
        bash_log "${GREEN}" "Очистка: удалены остановленные контейнеры."
    fi
}

# --- Функции запуска ---

prepare_run_env() {
    BROWSER_CHOICE="${BROWSER_CHOICE:-1}"
    TAIL_LINES="${TAIL_LINES:-50}"
    THERMAL_CPU_PATH="${THERMAL_CPU_PATH:-/sys/devices/virtual/thermal/thermal_zone0/temp}"
    if [ -z "${DNS_SERVERS:-}" ]; then
        echo -e "${RED}[КРИТИЧНО]${NC} DNS_SERVERS не задан в .env. Запуск невозможен." >&2
        exit 1
    fi
    for ip in $DNS_SERVERS; do
        DNS_ARGS+=("--dns" "$ip")
    done
}

resolve_name_collision() {
    while $DOCKER_CMD ps -a --format '{{.Names}}' | grep -qw "$CONTAINER_NAME"; do
        echo -e "${YELLOW}[ВНИМАНИЕ]${NC} Контейнер '$CONTAINER_NAME' уже существует!"
        if [ "$AUTO_MODE" == "1" ]; then
            $DOCKER_CMD stop "$CONTAINER_NAME" > /dev/null 2>&1 || true
            $DOCKER_CMD rm -f "$CONTAINER_NAME" > /dev/null 2>&1 || true
            break
        fi
        if ask_yes_no "Остановить и удалить старый контейнер?"; then
            local i=1
            while [ -f "$REPORT_DIR/docker_log_${CONTAINER_NAME}_$(printf "%02d" $i).txt" ]; do
                i=$((i+1))
            done
            local LOG_NUM
            LOG_NUM=$(printf "%02d" $i)
            $DOCKER_CMD logs "$CONTAINER_NAME" > "$REPORT_DIR/docker_log_${CONTAINER_NAME}_${LOG_NUM}.txt" 2>&1
            $DOCKER_CMD stop "$CONTAINER_NAME" > /dev/null 2>&1 || true
            $DOCKER_CMD rm "$CONTAINER_NAME" > /dev/null 2>&1 || true
            echo -e "${GREEN}[INFO]${NC} Старый контейнер удален."
            break
        else
            read -r -p "Новое имя (Enter = отмена): " NEW_NAME
            if [ -z "$NEW_NAME" ]; then echo -e "${RED}[ОТМЕНА]${NC} Остановлено."; exit 1; fi
            CONTAINER_NAME="$NEW_NAME"
        fi
    done
}

show_run_summary() {
    local cname=$1 dl_link=$2 dest=$3 t_files=$4
    local str_vpn str_tg str_verbose str_ssl str_homeo str_sim_ban str_move str_md5 str_files str_auth
    str_vpn=$([ "$USE_VPN" == "1" ] && echo -e "${GREEN}Вкл${NC}" || echo "Выкл")
    str_auth="Анонимный"
    if [ -f "$AUTH_DIR/.status" ]; then
        str_auth=$(cat "$AUTH_DIR/.status")
    fi
    str_tg=$([ "$NOTIFY_TG" == "1" ] && echo -e "${GREEN}Вкл${NC}" || echo "Выкл")
    str_verbose=$([ "$VERBOSE_FLAG" == "1" ] && echo -e "${GREEN}Вкл${NC}" || echo "Выкл")
    str_ssl=$([ "$SSL_OFF" == "1" ] && echo -e "${RED}Выкл${NC}" || echo -e "${GREEN}Вкл${NC}")
    str_homeo=$([ "$HOMEOSTASIS_OFF" == "1" ] && echo "Выкл" || echo -e "${GREEN}Вкл${NC}")
    str_sim_ban=$([ "$SIMULATE_BAN" == "1" ] && echo -e "${RED}Вкл${NC}" || echo "Выкл")
    str_move=$([ -n "$MOVE_EXTRA" ] && echo "$MOVE_EXTRA" || echo "Нет")
    str_md5=$([ -n "$MD5_TARGET" ] && echo "$MD5_TARGET" || echo "Нет")
    if [ "$t_files" -gt 0 ] 2>/dev/null; then
        str_files="$t_files файлов"
    else
        str_files="Авто"
    fi
    echo -e "${CYAN}============================================="
    echo -e " ${GREEN}🚀 Я.Д-Пылесос | Подготовка к запуску${NC}"
    echo -e "${CYAN}=============================================${NC}"
    echo -e " 📦 Контейнер:   ${YELLOW}$cname${NC}"
    echo -e " 🔗 Ссылка:      $dl_link"
    echo -e " 📁 Папка:       $dest"
    echo -e " 📄 Ожидается:   $str_files"
    echo -e "${CYAN}---------------------------------------------${NC}"
    echo -e " ⚙️  Параметры:"
    echo -e "   • Потоки:              $NUM_THREADS"
    echo -e "   • Параллельно файлов:  $Q_FILES"
    echo -e "   • Гомеостаз:           $str_homeo"
    echo -e "   • Карантин:            $str_move"
    echo -e "   • MD5:                 $str_md5"
    echo -e "   • Обновить кэш:        $([ "$REFRESH_CACHE" == "1" ] && echo -e "${GREEN}Да${NC}" || echo "Нет")"
    echo -e "   • Только очередь:      $([ "$BUILD_QUEUE" == "1" ] && echo -e "${GREEN}Да${NC}" || echo "Нет")"
    echo -e "   • Сброс failed:        $([ "$DROP_FAILED" == "1" ] && echo -e "${GREEN}Да${NC}" || echo "Нет")"
    echo -e "${CYAN}---------------------------------------------${NC}"
    echo -e " 🛡️  Сеть:"
    echo -e "   • VPN:                 $str_vpn"
    echo -e "   • Авторизация:         $str_auth"
    echo -e "   • SSL:                 $str_ssl"
    echo -e "   • Симуляция бана:      $str_sim_ban"
    echo -e "${CYAN}---------------------------------------------${NC}"
    echo -e " 📲 Логи:"
    echo -e "   • Telegram:            $str_tg"
    echo -e "   • Verbose:             $str_verbose"
    echo -e "   • Панель статуса:      $([ "$TRACE_STATUS" == "1" ] && echo -e "${GREEN}Вкл${NC}" || echo "Выкл")"
    echo -e "   • RAM:                 $([ "$TRACE_MEM" == "1" ] && echo -e "${GREEN}Вкл${NC}" || echo "Выкл")"
    echo -e "${CYAN}=============================================${NC}"
    if ! ask_yes_no "Параметры верны? Продолжить запуск"; then
        echo -e "${RED}[ОТМЕНА]${NC} Запуск отменен."
        return 1
    fi
    return 0
}

build_py_args() {
    local dl_link=$1 t_files=$2 cname=$3 dest=$4
    PY_ARGS=("$dl_link" "$t_files" "$BROWSER_CHOICE" "$cname" "$VERBOSE_FLAG")
    [ "$REFRESH_CACHE" == "1" ] && PY_ARGS+=("--refresh-cache")
    [ "$BUILD_QUEUE" == "1" ] && PY_ARGS+=("--build-queue")
    [ "$USE_VPN" == "1" ] && PY_ARGS+=("--force-vpn")
    [ "$HOMEOSTASIS_OFF" == "1" ] && PY_ARGS+=("--homeostasis-off")
    [ "$SIMULATE_BAN" == "1" ] && PY_ARGS+=("--simulate-ban")
    [ "$SSL_OFF" == "1" ] && PY_ARGS+=("--ssl-off")
    [ "$NOTIFY_TG" == "1" ] && PY_ARGS+=("--notify-tg")
    [ "$FORCE_FLAG" == "1" ] && PY_ARGS+=("--force")
    [ "$DROP_FAILED" == "1" ] && PY_ARGS+=("--drop-failed")
    [ "$TRACE_MEM" == "1" ] && PY_ARGS+=("--trace-mem")
    [ "$TRACE_STATUS" == "1" ] && PY_ARGS+=("--trace-status")
    [ -n "$NUM_THREADS" ] && PY_ARGS+=("--num-threads=$NUM_THREADS")
    [ -n "$Q_FILES" ] && PY_ARGS+=("--quantity-files=$Q_FILES")
    [ -n "$MD5_TARGET" ] && PY_ARGS+=("--md5-target=$MD5_TARGET")
    # №110: подпапка dest → container-путь /download/<относительный>; иначе — как есть
    if [ -n "$MOVE_EXTRA" ]; then
        case "$MOVE_EXTRA" in
            "$dest"/*)
                local rel_part="${MOVE_EXTRA#"$dest"/}"
                if [ ! -d "$MOVE_EXTRA" ]; then
                    echo -e "${RED}[ОШИБКА]${NC} Карантин '$MOVE_EXTRA' не существует."
                    echo -e "${YELLOW}[ИНФО]${NC} Создайте: mkdir -p '$MOVE_EXTRA'"
                    exit 1
                fi
                PY_ARGS+=("--move-extra-path=/download/$rel_part")
                ;;
            *)
                PY_ARGS+=("--move-extra-path=$MOVE_EXTRA")
                ;;
        esac
    fi
    # №116: имя образа — в первый блок лога python
    PY_ARGS+=("--docker-img=$DOCKER_IMG")
    PY_ARGS+=("--host-dest=$dest")
}

# SSOT: единый список Python-модулей (новый модуль — ТОЛЬКО сюда)
CODE_VOLUMES=(
    "-v $SCRIPT_PATH:/app/yadpylesos.py"
    "-v $BASE_DIR/apicloudyandex.py:/app/apicloudyandex.py"
    "-v $BASE_DIR/apicloudegoogle.py:/app/apicloudegoogle.py"
    "-v $BASE_DIR/apidirect.py:/app/apidirect.py"
    "-v $BASE_DIR/apivideo.py:/app/apivideo.py"
    "-v $BASE_DIR/apitelegram.py:/app/apitelegram.py"
    "-v $BASE_DIR/vpnmanager.py:/app/vpnmanager.py"
    "-v $BASE_DIR/sourcemanager.py:/app/sourcemanager.py"
    "-v $BASE_DIR/telemetry.py:/app/telemetry.py"
    "-v $BASE_DIR/tgservice.py:/app/tgservice.py"
)

docker_run_service() {
    # Единый строитель docker-запусков. Ноль глобалов-передачи; полный набор томов.
    # $1 = имя контейнера ('' = без --name)
    # $2 = dest ('' = без /download; иначе — СУЩЕСТВУЮЩИЙ путь с любыми символами)
    # $3 = режим: 'bg' (-d) | 'it' (--rm -it) | 'svc' (--rm -it -e SERVICE_MODE=1)
    # $4+ = аргументы Python
    local name="$1" dest="$2" mode="$3"
    shift 3

    local -a MOUNTS=()
    local -a NAME_ARGS=()
    local -a MODE_ARGS=()
    local line

    [ -n "$name" ] && NAME_ARGS=(--name "$name")

    case "$mode" in
        bg)  MODE_ARGS=(-d) ;;
        it)  MODE_ARGS=(--rm -it) ;;
        svc) MODE_ARGS=(--rm -it -e SERVICE_MODE=1) ;;
        *)   echo -e "${RED}[ОШИБКА]${NC} docker_run_service: режим '$mode'."; return 2 ;;
    esac

    # Полный набор томов проекта — всегда (модель PO)
    # shellcheck disable=SC2086,SC2068  # CODE_VOLUMES/пути: сплит штатный
    for line in ${CODE_VOLUMES[@]} \
        -v "$BASE_DIR/config":/config:ro \
        -v "$BASE_DIR/config/source_links.txt":/config/source_links.txt \
        -v "$AUTH_DIR":/auth -v "$BASE_DIR/vpn":/vpn -v "$REPORT_DIR":/report \
        -v "$DB_DIR":/db -v "$BASE_DIR/history":/history \
        -v "$BASE_DIR/cache/yt-dlp":/cache-yt \
        -v "$BASE_DIR/cache/pip-user":/pip-user \
        -v "$THERMAL_CPU_PATH":/sys_thermal_cpu:ro; do
        MOUNTS+=("$line")
    done
    # direct_links.txt — том только если файл есть на хосте: иначе Docker создал бы от root
    # каталог с именем файла. Отказ по отсутствию файла — в run_download, до запуска контейнера.
    if [ -f "$DIRECT_LINKS_TXT" ]; then
        MOUNTS+=(-v "$DIRECT_LINKS_TXT":/config/direct_links.txt)
    fi

    # DEST-ветка: только при непустом dest (существование проверено вызывающим)
    if [ -n "$dest" ]; then
        MOUNTS+=("-v" "$dest:/download")
    fi

    # №110: карантин ВНУТРИ $dest → rename внутри одной bind-точки (мгновенно):
    # второй -v НЕ добавляем; PY_ARGS получит container-путь /download/<отн> (блок А2).
    # Карантин вне $dest — как при №103: отдельный bind, host-путь=container-путь.
    if [ -n "$MOVE_EXTRA" ]; then
        case "$MOVE_EXTRA" in
            "$dest"/*)
                # подпапка dest: существование проверит build_py_args (блок А2)
                ;;
            *)
                if [ -d "$MOVE_EXTRA" ]; then
                    MOUNTS+=("-v" "$MOVE_EXTRA:$MOVE_EXTRA")
                else
                    echo -e "${RED}[ОШИБКА]${NC} Карантин '$MOVE_EXTRA' не существует."
                    echo -e "${YELLOW}[ИНФО]${NC} Создайте: mkdir -p '$MOVE_EXTRA'"
                    return 2
                fi
                ;;
        esac
    fi

    # shellcheck disable=SC2046,SC2086  # id: число; LOG_OPTS: строка-флаги
    $DOCKER_CMD run "${MODE_ARGS[@]}" ${NAME_ARGS[@]+"${NAME_ARGS[@]}"} ${ENV_ARGS[@]+"${ENV_ARGS[@]}"} $LOG_OPTS \
        --user $(id -u):$(id -g) \
        ${DNS_ARGS[@]+"${DNS_ARGS[@]}"} \
        "${MOUNTS[@]}" \
        "$DOCKER_IMG" python3 -u /app/yadpylesos.py "$@"
    return $?
}

run_container_detached() {
    docker_run_service "$CONTAINER_NAME" "$1" bg "${PY_ARGS[@]}" > /dev/null 2>&1
    if ! $DOCKER_CMD ps --format '{{.Names}}' | grep -qw "$CONTAINER_NAME"; then
        echo -e "${RED}[ОШИБКА]${NC} Контейнер не запустился."
        return 1
    fi
    return 0
}

run_container_interactive_md5() {
    docker_run_service "$CONTAINER_NAME" "$1" it "${PY_ARGS[@]}"
    return $?
}

supervise_session() {
    if [ "$AUTO_MODE" == "1" ]; then
        if [ "$BATCH_AUTO" == "1" ]; then
            local poll_int="${CONTAINER_POLL_INTERVAL:-10}"
            while $DOCKER_CMD inspect -f '{{.State.Running}}' "$CONTAINER_NAME" 2>/dev/null | grep -qw "true"; do
                sleep "$poll_int"
            done
            $DOCKER_CMD logs "$CONTAINER_NAME"
        else
            $DOCKER_CMD logs -f "$CONTAINER_NAME"
        fi
        # Код завершения контейнера читается до cleanup: тот удаляет контейнер, и узнать код будет уже нельзя.
        # Код не прочитался — сессия считается неуспешной (код 1)
        local session_rc
        session_rc=$($DOCKER_CMD inspect -f '{{.State.ExitCode}}' "$CONTAINER_NAME" 2>/dev/null) || session_rc=""
        case "$session_rc" in ''|*[!0-9]*) session_rc=1 ;; esac
        cleanup "$CONTAINER_NAME"
        return "$session_rc"
    fi
    $DOCKER_CMD logs --tail "$TAIL_LINES" -f "$CONTAINER_NAME" &
    local logs_pid=$!
    trap 'kill $logs_pid 2>/dev/null' SIGINT
    wait $logs_pid 2>/dev/null || true
    trap - SIGINT
    local status
    status=$($DOCKER_CMD inspect -f '{{.State.Status}}' "$CONTAINER_NAME" 2>/dev/null)
    if [ "$status" == "running" ]; then
        echo -e "${GREEN}[INFO]${NC} Контейнер в фоне. Скачивание продолжается."
        echo -e "${GREEN}[INFO]${NC} Логи: $DOCKER_CMD logs --tail $TAIL_LINES -f $CONTAINER_NAME"
        echo -e "${YELLOW}[INFO]${NC} Стоп: $DOCKER_CMD stop $CONTAINER_NAME && $DOCKER_CMD rm -f $CONTAINER_NAME"
        exit 0
    else
        cleanup "$CONTAINER_NAME"
    fi
}

run_download() {
    local CONTAINER_NAME=$1
    local DL_LINK=$2
    local DEST=$3
    local T_FILES=$4

    trap 'cleanup "$CONTAINER_NAME"; rm -f "$PID_FILE"' EXIT

    if ! $DOCKER_CMD image inspect "$DOCKER_IMG" > /dev/null 2>&1; then
        echo -e "${RED}[КРИТИЧНО]${NC} Образ '$DOCKER_IMG' не найден!"
        echo -e "${YELLOW}[ИНФО]${NC} Соберите: docker build -t $DOCKER_IMG -f Dockerfile.yadpylesos-slim ."
        exit 1
    fi

    # Модель «существует или отказ»: проверка ДО docker
    validate_folder "$DEST" || exit 1

    # Файл прямых ссылок — до запуска контейнера: без него Docker создал бы каталог с именем файла.
    # return, а не exit: в --batch строка пропускается с причиной, пакет идёт дальше;
    # в ручном режиме ненулевой возврат run_download при set -e завершает скрипт с кодом 1
    if [ "$DL_LINK" == "direct_links" ] && [ ! -f "$DIRECT_LINKS_TXT" ]; then
        echo -e "${RED}[ОШИБКА]${NC} Файл '$DIRECT_LINKS_TXT' не найден — прямые ссылки не запущены."
        if [ -d "$DIRECT_LINKS_TXT" ]; then
            echo -e "${YELLOW}[ИНФО]${NC} Это каталог: так бывает, когда файл монтировался за отсутствием. Удалите его: rmdir '$DIRECT_LINKS_TXT'"
        else
            echo -e "${YELLOW}[ИНФО]${NC} Создайте файл: одна ссылка на строку, '#' — комментарий."
        fi
        return 1
    fi

    # №117: карантин не может совпадать с папкой назначения
    if [ -n "$MOVE_EXTRA" ] && [ "$MOVE_EXTRA" == "$DEST" ]; then
        echo -e "${RED}[ОШИБКА]${NC} Карантин ('$MOVE_EXTRA') совпадает с папкой назначения ('$DEST')."
        exit 1
    fi

    local DISK_INFO AVAIL SIZE MOUNT_POINT
    DISK_INFO=$(df -hP "$DEST" | tail -n 1)
    AVAIL=$(echo "$DISK_INFO" | awk '{print $4}')
    SIZE=$(echo "$DISK_INFO" | awk '{print $2}')
    MOUNT_POINT=$(echo "$DISK_INFO" | awk '{print $6}')
    if [ "$MOUNT_POINT" == "/" ]; then
        echo -e "${RED}[КРИТИЧНО]${NC} '$DEST' в корневой ФС! Запрещено."
        exit 1
    fi
    echo -e "${CYAN}[ИНФО]${NC} Папка: $DEST | Свободно: ${GREEN}${AVAIL}${NC} (том: ${SIZE})"

    resolve_name_collision
    prepare_run_env

    if [ "$AUTO_MODE" == "0" ] && [ -z "$MD5_TARGET" ]; then
        show_run_summary "$CONTAINER_NAME" "$DL_LINK" "$DEST" "$T_FILES" || exit 1
    fi

    build_py_args "$DL_LINK" "$T_FILES" "$CONTAINER_NAME" "$DEST"

    if [ -n "$MD5_TARGET" ]; then
        run_container_interactive_md5 "$DEST"
        cleanup "$CONTAINER_NAME"
        return
    fi

    if ! run_container_detached "$DEST"; then
        return 1
    fi

    if [ "$AUTO_MODE" == "0" ]; then
        echo -e "${GREEN}[УСПЕХ]${NC} Контейнер $CONTAINER_NAME запущен."
        echo -e "${GREEN}[ИНФО]${NC} Логи: $DOCKER_CMD logs --tail $TAIL_LINES -f $CONTAINER_NAME"
        echo -e "${YELLOW}[ИНФО]${NC} Стоп: $DOCKER_CMD stop $CONTAINER_NAME && $DOCKER_CMD rm -f $CONTAINER_NAME"
        echo -e "${GREEN}[ИНФО]${NC} Ctrl+C = выход из логов (контейнер продолжит)."
        echo -e "============================================="
    fi

    supervise_session
}

CNAME=""; DOWNLOAD_LINK=""; DEST_FOLDER=""; CONTAINER_NAME=""
AUTO_MODE="0"; BATCH_AUTO="0"; REFRESH_CACHE="0"; BUILD_QUEUE="0"
USE_VPN="0"; HOMEOSTASIS_OFF="0"
SIMULATE_BAN="0"; SSL_OFF="0"; TRACE_MEM="0"; TRACE_STATUS="0"; NOTIFY_TG="0"; NUM_THREADS=1; Q_FILES=1
MD5_TARGET=""; MOVE_EXTRA=""; TOTAL_FILES=0; VERBOSE_FLAG="0"; FORCE_FLAG="0"; DROP_FAILED="0"

if [ "$#" -eq 0 ] || [ "$1" == "-h" ] || [ "$1" == "--help" ]; then show_help; exit 0; fi

if [ "$1" == "--auth-enable" ]; then
    mkdir -p "$AUTH_DIR"
    touch "$AUTH_DIR/.auth_enabled"
    echo "OAuth 2.0" > "$AUTH_DIR/.status"
    echo "Auth ON"
    exit 0
fi
if [ "$1" == "--auth-disable" ]; then
    rm -f "$AUTH_DIR/.auth_enabled"
    echo "Анонимный" > "$AUTH_DIR/.status"
    echo "Auth OFF"
    exit 0
fi

if [ "$1" == "--tg-login" ] || [ "$1" == "--tg-logout" ]; then
    mkdir -p "$REPORT_DIR" "$AUTH_DIR" "$BASE_DIR/vpn"
    docker_run_service "" "" it "$@"
    exit $?
fi

# Служебные команды
if [ "$1" == "--db-stats" ] || [ "$1" == "--db-check" ] || [ "$1" == "--vacuum" ] || [ "$1" == "--auth-status" ] || [ "$1" == "--vpn-test" ] || [ "$1" == "--g-login" ]; then
    mkdir -p "$REPORT_DIR" "$DB_DIR" "$BASE_DIR/vpn"
    docker_run_service "" "" svc "$@"
    exit $?
fi

# BL-Bulkhead: защита от параллельного запуска
if [ -f "$PID_FILE" ]; then
    PID=$(cat "$PID_FILE" 2>/dev/null)
    if [ -n "$PID" ] && kill -0 "$PID" 2>/dev/null; then
        echo -e "${RED}[ОШИБКА]${NC} Скрипт уже запущен (PID: $PID)!"
        exit 1
    else
        rm -f "$PID_FILE"
    fi
fi
echo $$ > "$PID_FILE"
trap 'rm -f "$PID_FILE"' EXIT

if [ "$1" == "--batch" ] || [ "$1" == "--batch-auto" ] || [ "$1" == "--auto" ]; then
    AUTO_MODE="1"
    [ "$1" == "--batch-auto" ] && BATCH_AUTO="1"
    shift
    if [ "$#" -gt 0 ]; then
        parse_args "$@"
    fi
    GLOBAL_BATCH_OPTS=""
    [ "$VERBOSE_FLAG" == "1" ] && GLOBAL_BATCH_OPTS+=" -v"
    [ "$NOTIFY_TG" == "1" ] && GLOBAL_BATCH_OPTS+=" --notify-tg"
    [ "$TRACE_STATUS" == "1" ] && GLOBAL_BATCH_OPTS+=" --trace-status"
    [ "$TRACE_MEM" == "1" ] && GLOBAL_BATCH_OPTS+=" --trace-mem"
    [ "$USE_VPN" == "1" ] && GLOBAL_BATCH_OPTS+=" --vpn"

    if [ ! -f "$SOURCES_TXT" ]; then
        echo "# Имя | Ссылка | Папка | Файлов | Опции" > "$SOURCES_TXT"
        echo -e "${GREEN}[ИНФО]${NC} Создан $SOURCES_TXT"
    elif ! head -n 1 "$SOURCES_TXT" | grep -q "Имя"; then
        echo -e "${YELLOW}[ВНИМАНИЕ]${NC} Заголовок $SOURCES_TXT неузнан — файл НЕ перезаписан."
    fi

    if [ "$BATCH_AUTO" == "0" ]; then
        echo -e "${CYAN}=== Менеджер ссылок ===${NC}"
        $DOCKER_CMD rm -f yadpylesos-manager > /dev/null 2>&1
        docker_run_service "yadpylesos-manager" "" svc --manage
        run_rc=$?
        if [ "$run_rc" -ne 0 ]; then echo "Выход"; exit 0; fi
    fi

    declare -a BATCH_ARRAY
    while IFS= read -r line || [ -n "$line" ]; do BATCH_ARRAY+=("$line"); done < "$SOURCES_TXT"

    batch_ts=$(date +%Y%m%d_%H%M%S)
    # shellcheck disable=SC2034  # используется в run_batch (ниже) и ветках
    BATCH_LOG="$REPORT_DIR/batch_${batch_ts}.txt"

    run_batch() {
        for i in "${!BATCH_ARRAY[@]}"; do
            line="${BATCH_ARRAY[$i]}"
            clean_check=$(echo "$line" | sed 's/^[# ]*//')
            [ -z "$clean_check" ] || [ "$clean_check" == "Имя" ] && continue
            [[ "$line" == \#* ]] && continue

            cname=$(echo "$line" | cut -d'|' -f1 | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
            link=$(echo "$line" | cut -d'|' -f2 | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
            dest=$(echo "$line" | cut -d'|' -f3 | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
            dest=$(norm_path "$dest")  # №117
            total=$(echo "$line" | cut -d'|' -f4 | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
            opts=$(echo "$line" | cut -d'|' -f5 | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')

            REFRESH_CACHE="0"; BUILD_QUEUE="0"
            USE_VPN="0"; HOMEOSTASIS_OFF="0"; SIMULATE_BAN="0"; SSL_OFF="0"
            NUM_THREADS=1; Q_FILES=1; MD5_TARGET=""; MOVE_EXTRA=""; VERBOSE_FLAG="0"
            NOTIFY_TG="0"; TRACE_MEM="0"; TRACE_STATUS="0"; DROP_FAILED="0"

            if [ -n "$opts" ] || [ -n "$GLOBAL_BATCH_OPTS" ]; then
                read -ra _OPTS_ARRAY <<< "$opts $GLOBAL_BATCH_OPTS"
                parse_args "${_OPTS_ARRAY[@]}"
            fi

            # «Существует или отказ»: скип + причина + mkdir-подсказка
            if ! validate_folder "$dest"; then
                echo "[ОШИБКА] batch: строка '$cname' пропущена (см. выше). Исправьте source_links.txt."
                BATCH_ARRAY[$i]="# $line"
                continue
            fi

            if run_download "$cname" "$link" "$dest" "$total"; then
                BATCH_ARRAY[$i]="# $line"
            else
                # Сессия не завершилась успешно: строка остаётся активной и повторится в следующем пакете
                echo -e "${RED}[ОШИБКА]${NC} batch: сессия '$cname' не завершена (код $?). Строка оставлена в $SOURCES_TXT."
            fi
        done
        # К-19: атомарная перезапись
        for l in "${BATCH_ARRAY[@]}"; do echo "$l"; done | swap_file "$SOURCES_TXT"
        bash_log "${GREEN}" "Пакетная выгрузка завершена."
    }

    if [ "$BATCH_AUTO" == "1" ]; then
        bash_log "${GREEN}" "Запуск в фоновом режиме (cron)..."
        # shellcheck disable=SC2188
        > "$BATCH_LOG"
        run_batch >> "$BATCH_LOG" 2>&1 &
        echo "PID: $! | Лог: $BATCH_LOG"
        exit 0
    else
        echo -e "${GREEN}[ИНФО]${NC} Пакетная обработка..."
        echo -e "${YELLOW}[ИНФО]${NC} Ctrl+C = выход из просмотра (обработка в фоне)."

        run_batch > "$BATCH_LOG" 2>&1 &
        BATCH_PID=$!
        disown $BATCH_PID 2>/dev/null || true

        # shellcheck disable=SC2317  # trap-вызов
        handle_ctrl_c() {
            local remaining_names=""
            local remaining_count=0
            local current_cname=""
            while IFS= read -r line || [ -n "$line" ]; do
                clean_check=$(echo "$line" | sed 's/^[# ]*//')
                [ -z "$clean_check" ] || [ "$clean_check" == "Имя" ] && continue
                if [[ "$line" != \#* ]]; then
                    cname=$(echo "$line" | cut -d'|' -f1 | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
                    if [ -z "$current_cname" ]; then
                        current_cname="$cname"
                    fi
                    remaining_names="$remaining_names $cname"
                    remaining_count=$((remaining_count + 1))
                fi
            done < "$SOURCES_TXT"
            if [ -n "$current_cname" ]; then
                echo -e "\n${YELLOW}[ИНФО]${NC} Обработка продолжается в фоне."
                echo -e "${YELLOW}[ИНФО]${NC} Осталось: $remaining_count ($remaining_names)."
                echo -e "${YELLOW}[ИНФО]${NC} Текущий: $current_cname | Логи: $DOCKER_CMD logs -f $current_cname"
            else
                echo -e "\n${YELLOW}[ИНФО]${NC} Обработка завершена."
            fi
            if [ -n "${TAIL_PID:-}" ]; then
                kill "$TAIL_PID" 2>/dev/null || true
            fi
            exit 0
        }

        trap 'handle_ctrl_c' SIGINT
        sleep 1
        tail -f "$BATCH_LOG" &
        TAIL_PID=$!
        wait $BATCH_PID 2>/dev/null || true
        if [ -n "${TAIL_PID:-}" ]; then
            kill $TAIL_PID 2>/dev/null || true
            wait $TAIL_PID 2>/dev/null || true
        fi
        trap - SIGINT
        echo -e "${GREEN}[ИНФО]${NC} === Обработка завершена ==="
        exit 0
    fi
fi

CNAME=$(echo "${1:-}" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
DOWNLOAD_LINK=$(echo "${2:-}" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
DEST_FOLDER=$(echo "${3:-}" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
DEST_FOLDER=$(norm_path "$DEST_FOLDER")  # №117
shift 3 2>/dev/null || shift "$#"

[ -z "$CNAME" ] && { echo "Нет имени"; exit 1; }
[ -z "$DOWNLOAD_LINK" ] && { echo "Нет ссылки"; exit 1; }
[ -z "$DEST_FOLDER" ] && { echo "Нет папки"; exit 1; }
if [ "$DOWNLOAD_LINK" != "direct_links" ] && [[ ! "$DOWNLOAD_LINK" == http* ]] && [[ ! "$DOWNLOAD_LINK" == *t.me/* ]]; then
    echo "Ссылка: http..., t.me/канал или direct_links"; exit 1
fi

parse_args "$@"
mkdir -p "$REPORT_DIR" "$DB_DIR" "$AUTH_DIR"
chmod 700 "$AUTH_DIR" 2>/dev/null || true
validate_folder "$DEST_FOLDER" || exit 1

if [ "$DOWNLOAD_LINK" == "direct_links" ]; then
    run_download "$CNAME" "$DOWNLOAD_LINK" "$DEST_FOLDER" "$TOTAL_FILES"
    exit 0
fi

upsert_source "$CNAME" "$DOWNLOAD_LINK" "$DEST_FOLDER" "$TOTAL_FILES" ""

run_download "$CNAME" "$DOWNLOAD_LINK" "$DEST_FOLDER" "$TOTAL_FILES"
