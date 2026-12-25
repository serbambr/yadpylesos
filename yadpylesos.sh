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

# Цвета — настоящие escape-последовательности ($'…', работает и в bash 3.2): печатаются обычным echo,
# без ключа -e: тот раскрывал бы «\» в путях и именах (a\b, C:\new) и портил журналы (В8-б)
RED=$'\033[0;31m'
GREEN=$'\033[0;32m'
YELLOW=$'\033[0;33m'
CYAN=$'\033[0;36m'
NC=$'\033[0m'

bash_log() {
    local color=$1
    local msg=$2
    local ts
    ts=$(date '+%Y-%m-%d %H:%M:%S')
    echo "${color}[${ts}] [INFO]${NC} ${msg}"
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
    echo "${RED}[ОШИБКА]${NC} Docker не установлен или нет прав доступа!"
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

# Датчик температуры CPU (из .env или дефолт). Том добавляется, только если файл на хосте есть:
# иначе Docker создал бы на его месте каталог от root (тот же приём, что для direct_links.txt).
THERMAL_CPU_PATH="${THERMAL_CPU_PATH:-/sys/devices/virtual/thermal/thermal_zone0/temp}"

# Корни хоста, видимые менеджеру ссылок (Tab по путям в поле «Папка»): через пробел, допускаются шаблоны.
# Монтируются только существующие, тем же путём и только чтение (ADR-0020).
MANAGER_HOST_ROOTS="${MANAGER_HOST_ROOTS:-/share /volume* /mnt /media /run/media}"

show_help() {
    echo "${CYAN}=============================================${NC}"
    echo " Я.Д-Пылесос ${GREEN}v15.6${NC}"
    echo " Использование: ./yadpylesos '<Имя_контейнера>' '<Ссылка_на_источник>' '<Папка_назначения>' [Опции]"
    echo " Или для пакетного режима: ./yadpylesos --batch"
    echo "${CYAN}=============================================${NC}"
    echo " АРГУМЕНТЫ:"
    echo "  <Имя_контейнера>      Уникальное имя для процесса."
    echo "  <Ссылка_на_источник>  Ссылка (Яндекс.Диск / YouTube / Boosty / Google Drive / t.me/канал)."
    echo "  <Папка_назначения>    Локальный путь (должен СУЩЕСТВОВАТЬ; создаётся пользователем)."
    echo "  [Кол-во_файлов]       Ожидаемое количество файлов (для прогресс-бара)."
    echo "${CYAN}=============================================${NC}"
    echo "  --batch               Интерактивный менеджер ссылок."
    echo "  --batch-auto          Автоматический пакетный режим для cron."
    echo "                        Формат строки source_links.txt: Имя | Ссылка | Папка | Файлов | Опции"
    echo "                        (5 полей через «|», «|» в поле запрещён; имя — как у контейнера Docker:"
    echo "                        латиница или цифра, дальше латиница, цифры, «_ . -»; «#» в начале строки —"
    echo "                        выключенный источник или комментарий; опции — как в ручном режиме, кавычки можно)."
    echo "  --refresh-cache       Принудительно обновить кэш дерева."
    echo "  --build-queue         Создать список без скачивания."
    echo "${CYAN}=============================================${NC}"
    echo "  --threads=N           Потоки для одного файла (1-8)."
    echo "  --quantity-files=N    Параллельное скачивание файлов (1-8)."
    echo "  --move-extra='/путь/' Перенос осиротевших файлов. Подпапка папки скачивания = мгновенно (rename)."
    echo "  --force               Игнорировать архив."
    echo "  --md5='имя_файла'     Проверить MD5 файла."
    echo "${CYAN}=============================================${NC}"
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
    echo "${CYAN}=============================================${NC}"
    echo "  --db-stats            Статистика всех БД."
    echo "  --db-check            Целостность всех БД."
    echo "  --vacuum              VACUUM всех БД."
    echo "  --drop-failed         Удалить failed-записи из БД перед прогоном."
    echo "${CYAN}=============================================${NC}"
    echo "  -v, --verbose         Подробное логирование."
    echo "  --trace-status        Панель состояния (раз в 60 сек)."
    echo "  --trace-mem           Профилировщик RAM."
    echo "  --notify-tg           Отчёт в Telegram."
    echo "  -h, --help            Помощь."
    echo "${CYAN}=============================================${NC}"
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
            *) echo "${RED}Ошибка: yes / да или no / нет${NC}" ;;
        esac
    done
}

validate_folder() {
    # Модель «существует или отказ»: рантайм НИКОГДА не создаёт host-папки.
    # Создание — ответственность пользователя (подсказка) или install.sh.
    local folder="$1"
    if [ -d "$folder" ]; then
        if [ "$(stat -c '%u' "$folder")" != "$(id -u)" ]; then
            echo "${YELLOW}[ВНИМАНИЕ]${NC} Папка '$folder' принадлежит uid $(stat -c '%u' "$folder"), а не вам."
            echo "${YELLOW}[ИНФО]${NC} docker не запишет. Исправьте: sudo chown -R $(id -u):$(id -g) '$folder'"
            return 1
        fi
        return 0
    fi
    echo "${RED}[ОШИБКА]${NC} Папка '$folder' не существует."
    echo "${YELLOW}[ИНФО]${NC} Создайте: mkdir -p '$folder'"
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
        echo "${RED}[ОШИБКА]${NC} Не удалось записать '$sf_dst' — файл оставлен прежним." >&2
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

# Таблица опций скачивания — одна (SSOT): по ней работает parse_args, и она же уходит менеджеру ссылок
# (-e BATCH_OPTS_SPEC), чтобы поле «Опции» проверялось тем же списком, который исполняет обёртка.
# Строка: «опции=ПЕРЕМЕННАЯ:ТИП[:ПАРАМЕТР]», опции-синонимы — через «|».
#   flag          флаг без значения: ПЕРЕМЕННАЯ=1
#   int:МИН-МАКС  целое в диапазоне
#   path          путь (канонизация, №117)
#   text          текст; параметр manual — в пакете не выполняется (--md5 нужен терминал)
#   cmd           глобальная команда ./yadpylesos (--auth-enable, --auth-disable): в аргументах скачивания запрещена
BATCH_OPTS_SPEC=(
    "-v|--verbose=VERBOSE_FLAG:flag"
    "--refresh-cache=REFRESH_CACHE:flag"
    "--build-queue=BUILD_QUEUE:flag"
    "--vpn=USE_VPN:flag"
    "--drop-failed=DROP_FAILED:flag"
    "--auth-enable=AUTH_CMD:cmd"
    "--auth-disable=AUTH_CMD:cmd"
    "--homeostasis-off=HOMEOSTASIS_OFF:flag"
    "--simulate-ban=SIMULATE_BAN:flag"
    "--ssl-off=SSL_OFF:flag"
    "--notify-tg=NOTIFY_TG:flag"
    "--force=FORCE_FLAG:flag"
    "--trace-mem=TRACE_MEM:flag"
    "--trace-status=TRACE_STATUS:flag"
    "--threads=NUM_THREADS:int:1-8"
    "--quantity-files=Q_FILES:int:1-8"
    "--md5=MD5_TARGET:text:manual"
    "--move-extra=MOVE_EXTRA:path"
)

# Аргументы скачивания — по таблице BATCH_OPTS_SPEC. При ошибке: причина в PARSE_ERROR, выход 1;
# печатают вызывающие (ручной режим завершает скрипт, пакет пропускает строку).
# Число без ключа — количество файлов: только в ручном режиме (PARSE_BARE_NUMBER=1). В поле «Опций»
# строки source_links.txt оно — ошибка: там количество задаётся полем «Файлов».
parse_args() {
    local arg row names var type param name val matched
    PARSE_ERROR=""
    while [ $# -gt 0 ]; do
        arg=$1
        shift
        if [[ "$arg" =~ ^[0-9]+$ ]]; then
            if [ "$PARSE_BARE_NUMBER" == "1" ]; then
                TOTAL_FILES=$arg
                continue
            fi
            PARSE_ERROR="Неизвестный аргумент: $arg (число — количество файлов: в ручном режиме отдельным аргументом, в source_links.txt — в поле «Файлов»)."
            return 1
        fi
        matched=0
        for row in "${BATCH_OPTS_SPEC[@]}"; do
            names=${row%%=*}
            IFS=: read -r var type param <<< "${row#*=}"
            # shellcheck disable=SC2086  # синонимы опции через «|» — сплит по пробелу штатный
            for name in ${names//|/ }; do
                case $type in
                    flag|cmd) [ "$arg" == "$name" ] || continue ;;
                    *) [ "${arg#"$name="}" != "$arg" ] || continue; val=${arg#"$name="} ;;
                esac
                case $type in
                    flag) printf -v "$var" '%s' 1 ;;
                    int)
                        if ! [[ "$val" =~ ^[0-9]+$ ]] || [ "$val" -lt "${param%-*}" ] || [ "$val" -gt "${param#*-}" ]; then
                            PARSE_ERROR="$name: ожидалось целое от ${param%-*} до ${param#*-}, получено «$val»."
                            return 1
                        fi
                        printf -v "$var" '%s' "$val"
                        ;;
                    path) printf -v "$var" '%s' "$(norm_path "$val")" ;;
                    text) printf -v "$var" '%s' "$val" ;;
                    cmd)
                        PARSE_ERROR="$name — глобальная команда: ./yadpylesos $name (в аргументах скачивания и в строке source_links.txt не используется)."
                        return 1
                        ;;
                esac
                matched=1
                break 2
            done
        done
        if [ "$matched" -eq 0 ]; then
            PARSE_ERROR="Неизвестный аргумент: $arg"
            return 1
        fi
    done
    return 0
}

# Разбор поля «Опций» на слова → OPT_WORDS. Те же правила, что у оболочки для аргументов, но без eval
# (Zero Trust к файлу): слова разделены пробелами и табуляциями, '…' и "…" группируют и снимаются,
# обратный слэш — обычный символ. Незакрытая кавычка — выход 1, причина в PARSE_ERROR.
# Алгоритм один с split_options в sourcemanager.py.
split_options() {
    local text=$1 i ch quote="" cur="" started=0
    OPT_WORDS=()
    for ((i = 0; i < ${#text}; i++)); do
        ch=${text:$i:1}
        if [ -n "$quote" ]; then
            if [ "$ch" == "$quote" ]; then quote=""; else cur+=$ch; fi
        elif [ "$ch" == "'" ] || [ "$ch" == '"' ]; then
            quote=$ch
            started=1
        elif [ "$ch" == " " ] || [ "$ch" == $'\t' ] || [ "$ch" == $'\r' ]; then
            if [ "$started" -eq 1 ]; then
                OPT_WORDS+=("$cur")
                cur=""
                started=0
            fi
        else
            cur+=$ch
            started=1
        fi
    done
    if [ -n "$quote" ]; then
        PARSE_ERROR="Незакрытая кавычка $quote в опциях: $text"
        return 1
    fi
    if [ "$started" -eq 1 ]; then
        OPT_WORDS+=("$cur")
    fi
    return 0
}

# Поле строки источника без пробелов по краям
trim_field() {
    printf '%s\n' "$1" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//'
}

# Имя источника = имя контейнера Docker: латиница или цифра, дальше латиница, цифры, «_ . -»; минимум 2 знака
# (правило Docker). Одна проверка для пакета, ручного режима и менеджера ссылок (В6).
valid_container_name() {
    [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]+$ ]]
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
    if [ -z "${DNS_SERVERS:-}" ]; then
        echo "${RED}[КРИТИЧНО]${NC} DNS_SERVERS не задан в .env. Запуск невозможен." >&2
        return 1
    fi
    for ip in $DNS_SERVERS; do
        DNS_ARGS+=("--dns" "$ip")
    done
}

resolve_name_collision() {
    while $DOCKER_CMD ps -a --format '{{.Names}}' | grep -qw "$CONTAINER_NAME"; do
        echo "${YELLOW}[ВНИМАНИЕ]${NC} Контейнер '$CONTAINER_NAME' уже существует!"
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
            echo "${GREEN}[INFO]${NC} Старый контейнер удален."
            break
        else
            read -r -p "Новое имя (Enter = отмена): " NEW_NAME
            if [ -z "$NEW_NAME" ]; then echo "${RED}[ОТМЕНА]${NC} Остановлено."; exit 1; fi
            CONTAINER_NAME="$NEW_NAME"
        fi
    done
}

show_run_summary() {
    local cname=$1 dl_link=$2 dest=$3 t_files=$4
    local str_vpn str_tg str_verbose str_ssl str_homeo str_sim_ban str_move str_md5 str_files str_auth
    str_vpn=$([ "$USE_VPN" == "1" ] && echo "${GREEN}Вкл${NC}" || echo "Выкл")
    str_auth="Анонимный"
    if [ -f "$AUTH_DIR/.status" ]; then
        str_auth=$(cat "$AUTH_DIR/.status")
    fi
    str_tg=$([ "$NOTIFY_TG" == "1" ] && echo "${GREEN}Вкл${NC}" || echo "Выкл")
    str_verbose=$([ "$VERBOSE_FLAG" == "1" ] && echo "${GREEN}Вкл${NC}" || echo "Выкл")
    str_ssl=$([ "$SSL_OFF" == "1" ] && echo "${RED}Выкл${NC}" || echo "${GREEN}Вкл${NC}")
    str_homeo=$([ "$HOMEOSTASIS_OFF" == "1" ] && echo "Выкл" || echo "${GREEN}Вкл${NC}")
    str_sim_ban=$([ "$SIMULATE_BAN" == "1" ] && echo "${RED}Вкл${NC}" || echo "Выкл")
    str_move=$([ -n "$MOVE_EXTRA" ] && echo "$MOVE_EXTRA" || echo "Нет")
    str_md5=$([ -n "$MD5_TARGET" ] && echo "$MD5_TARGET" || echo "Нет")
    if [ "$t_files" -gt 0 ] 2>/dev/null; then
        str_files="$t_files файлов"
    else
        str_files="Авто"
    fi
    echo "${CYAN}============================================="
    echo " ${GREEN}🚀 Я.Д-Пылесос | Подготовка к запуску${NC}"
    echo "${CYAN}=============================================${NC}"
    echo " 📦 Контейнер:   ${YELLOW}$cname${NC}"
    echo " 🔗 Ссылка:      $dl_link"
    echo " 📁 Папка:       $dest"
    echo " 📄 Ожидается:   $str_files"
    echo "${CYAN}---------------------------------------------${NC}"
    echo " ⚙️  Параметры:"
    echo "   • Потоки:              $NUM_THREADS"
    echo "   • Параллельно файлов:  $Q_FILES"
    echo "   • Гомеостаз:           $str_homeo"
    echo "   • Карантин:            $str_move"
    echo "   • MD5:                 $str_md5"
    echo "   • Обновить кэш:        $([ "$REFRESH_CACHE" == "1" ] && echo "${GREEN}Да${NC}" || echo "Нет")"
    echo "   • Только очередь:      $([ "$BUILD_QUEUE" == "1" ] && echo "${GREEN}Да${NC}" || echo "Нет")"
    echo "   • Сброс failed:        $([ "$DROP_FAILED" == "1" ] && echo "${GREEN}Да${NC}" || echo "Нет")"
    echo "${CYAN}---------------------------------------------${NC}"
    echo " 🛡️  Сеть:"
    echo "   • VPN:                 $str_vpn"
    echo "   • Авторизация:         $str_auth"
    echo "   • SSL:                 $str_ssl"
    echo "   • Симуляция бана:      $str_sim_ban"
    echo "${CYAN}---------------------------------------------${NC}"
    echo " 📲 Логи:"
    echo "   • Telegram:            $str_tg"
    echo "   • Verbose:             $str_verbose"
    echo "   • Панель статуса:      $([ "$TRACE_STATUS" == "1" ] && echo "${GREEN}Вкл${NC}" || echo "Выкл")"
    echo "   • RAM:                 $([ "$TRACE_MEM" == "1" ] && echo "${GREEN}Вкл${NC}" || echo "Выкл")"
    echo "${CYAN}=============================================${NC}"
    if ! ask_yes_no "Параметры верны? Продолжить запуск"; then
        echo "${RED}[ОТМЕНА]${NC} Запуск отменен."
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
                    echo "${RED}[ОШИБКА]${NC} Карантин '$MOVE_EXTRA' не существует."
                    echo "${YELLOW}[ИНФО]${NC} Создайте: mkdir -p '$MOVE_EXTRA'"
                    return 1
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
        *)   echo "${RED}[ОШИБКА]${NC} docker_run_service: режим '$mode'."; return 2 ;;
    esac

    # Полный набор томов проекта — всегда (модель PO)
    # shellcheck disable=SC2086,SC2068  # CODE_VOLUMES/пути: сплит штатный
    for line in ${CODE_VOLUMES[@]} \
        -v "$BASE_DIR/config":/config:ro \
        -v "$BASE_DIR/config/source_links.txt":/config/source_links.txt \
        -v "$AUTH_DIR":/auth -v "$BASE_DIR/vpn":/vpn -v "$REPORT_DIR":/report \
        -v "$DB_DIR":/db -v "$BASE_DIR/history":/history \
        -v "$BASE_DIR/cache/yt-dlp":/cache-yt \
        -v "$BASE_DIR/cache/pip-user":/pip-user; do
        MOUNTS+=("$line")
    done
    # Датчик температуры — том только если файл на хосте есть (иначе Docker создал бы каталог от root)
    if [ -f "$THERMAL_CPU_PATH" ]; then
        MOUNTS+=("-v" "$THERMAL_CPU_PATH:/sys_thermal_cpu:ro")
    fi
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
                    echo "${RED}[ОШИБКА]${NC} Карантин '$MOVE_EXTRA' не существует."
                    echo "${YELLOW}[ИНФО]${NC} Создайте: mkdir -p '$MOVE_EXTRA'"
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

# Корни хоста для менеджера ссылок (MANAGER_HOST_ROOTS: через пробел, допускаются шаблоны *?[).
# Проверка каждой записи: не абсолютный путь, «/», компонент «..» или «:» → отказ запуска менеджера
# с именем записи. Существующие каталоги собираются в MANAGER_ROOTS; отсутствующие (на QNAP — /volume*)
# пропускаются. Корень внутри уже собранного повторно не монтируется. Выход: 0 — MANAGER_ROOTS готов,
# 1 — ошибка в MANAGER_HOST_ROOTS.
manager_roots() {
    local entry path root found skipped="" listed="" count=0
    MANAGER_ROOTS=()
    for entry in $MANAGER_HOST_ROOTS; do
        case "$entry" in
            /*) ;;
            *) echo "${RED}[ОШИБКА]${NC} MANAGER_HOST_ROOTS: «$entry» — не абсолютный путь (должен начинаться с /)."; return 1 ;;
        esac
        if [ "$entry" == "/" ] || [[ "/$entry/" == *"/../"* ]] || [[ "$entry" == *:* ]]; then
            echo "${RED}[ОШИБКА]${NC} MANAGER_HOST_ROOTS: «$entry» — запрещено: корень «/», «..» в пути или «:» в пути."
            return 1
        fi
        found=0
        # shellcheck disable=SC2086  # развёртывание шаблона записи (*?[) на хосте — замысел
        for path in $entry; do
            [ -d "$path" ] || continue
            found=1
            path=${path%/}
            for root in ${MANAGER_ROOTS[@]+"${MANAGER_ROOTS[@]}"}; do
                case "$path" in "$root"|"$root"/*) continue 2 ;; esac
            done
            MANAGER_ROOTS+=("$path")
        done
        [ "$found" -eq 1 ] || skipped="${skipped:+$skipped, }$entry"
    done
    for root in ${MANAGER_ROOTS[@]+"${MANAGER_ROOTS[@]}"}; do
        listed="${listed:+$listed, }$root"
        count=$((count + 1))
    done
    if [ "$count" -eq 0 ]; then
        echo "${YELLOW}[ИНФО]${NC} Менеджер: корней хоста не найдено — Tab по путям хоста не работает. Пропущены (нет на хосте): $skipped"
    else
        echo "${YELLOW}[ИНФО]${NC} Менеджер: корни хоста — $listed${skipped:+; пропущены (нет на хосте): $skipped}"
    fi
    return 0
}

# Менеджер ссылок — лёгкий запуск (ADR-0020): отдельный набор томов, поэтому не через docker_run_service.
# Ему нужны только sourcemanager.py и source_links.txt, корни хоста для Tab — и больше ничего:
# без .env (нет --env-file), без auth/, vpn/, db/, report/, без сети. Выход — код менеджера:
# 0 = run, 1 = exit или прерывание.
# $1… — корни хоста (проверенные, существующие): тем же путём, только чтение
run_manager() {
    local -a mounts=()
    local root roots=""
    for root in "$@"; do
        mounts+=(-v "$root:$root:ro")
        roots="${roots:+$roots:}$root"
    done
    # shellcheck disable=SC2086  # LOG_OPTS: строка-флаги
    $DOCKER_CMD run --rm -it --name yadpylesos-manager --network none $LOG_OPTS \
        --user "$(id -u):$(id -g)" \
        -e "MANAGER_MOUNTED_ROOTS=$roots" \
        -e "BATCH_OPTS_SPEC=${BATCH_OPTS_SPEC[*]}" \
        -v "$BASE_DIR/sourcemanager.py:/app/sourcemanager.py:ro" \
        -v "$SOURCES_TXT:/config/source_links.txt" \
        ${mounts[@]+"${mounts[@]}"} \
        "$DOCKER_IMG" python3 -u /app/sourcemanager.py
}

run_container_detached() {
    local out
    out=$(docker_run_service "$CONTAINER_NAME" "$1" bg "${PY_ARGS[@]}" 2>&1) || true
    if ! $DOCKER_CMD ps --format '{{.Names}}' | grep -qw "$CONTAINER_NAME"; then
        echo "${RED}[ОШИБКА]${NC} Контейнер не запустился: $(echo "$out" | tail -n 3 | tr '\n' ' ')"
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
        echo "${GREEN}[INFO]${NC} Контейнер в фоне. Скачивание продолжается."
        echo "${GREEN}[INFO]${NC} Логи: $DOCKER_CMD logs --tail $TAIL_LINES -f $CONTAINER_NAME"
        echo "${YELLOW}[INFO]${NC} Стоп: $DOCKER_CMD stop $CONTAINER_NAME && $DOCKER_CMD rm -f $CONTAINER_NAME"
        exit 0
    else
        cleanup "$CONTAINER_NAME"
    fi
}

# Образ проверяется один раз — до пакета или до запуска: без него batch успевал «пропустить» каждую строку
require_image() {
    if $DOCKER_CMD image inspect "$DOCKER_IMG" > /dev/null 2>&1; then
        return 0
    fi
    echo "${RED}[КРИТИЧНО]${NC} Образ '$DOCKER_IMG' не найден!"
    echo "${YELLOW}[ИНФО]${NC} Соберите: docker build -t $DOCKER_IMG -f Dockerfile.yadpylesos-slim ."
    return 1
}

run_download() {
    local CONTAINER_NAME=$1
    local DL_LINK=$2
    local DEST=$3
    local T_FILES=$4

    # Очистка контейнера — явная (supervise_session, ветка --md5); в ручном режиме при выходе сработает
    # ловушка EXIT из конца сценария. Здесь ловушки нет: в пакете она срабатывала в конце фоновой сессии
    # и удаляла .pid всего скрипта, пока родитель ещё работал.
    # Отказы ниже — return, а не exit: в --batch строка пропускается с причиной, пакет идёт дальше;
    # в ручном режиме ненулевой возврат run_download при set -e завершает скрипт с кодом 1.
    require_image || return 1

    # Модель «существует или отказ»: проверка ДО docker
    validate_folder "$DEST" || return 1

    # Файл прямых ссылок — до запуска контейнера: без него Docker создал бы каталог с именем файла.
    # return, а не exit: в --batch строка пропускается с причиной, пакет идёт дальше;
    # в ручном режиме ненулевой возврат run_download при set -e завершает скрипт с кодом 1
    if [ "$DL_LINK" == "direct_links" ] && [ ! -f "$DIRECT_LINKS_TXT" ]; then
        echo "${RED}[ОШИБКА]${NC} Файл '$DIRECT_LINKS_TXT' не найден — прямые ссылки не запущены."
        if [ -d "$DIRECT_LINKS_TXT" ]; then
            echo "${YELLOW}[ИНФО]${NC} Это каталог: так бывает, когда файл монтировался за отсутствием. Удалите его: rmdir '$DIRECT_LINKS_TXT'"
        else
            echo "${YELLOW}[ИНФО]${NC} Создайте файл: одна ссылка на строку, '#' — комментарий."
        fi
        return 1
    fi

    # №117: карантин не может совпадать с папкой назначения
    if [ -n "$MOVE_EXTRA" ] && [ "$MOVE_EXTRA" == "$DEST" ]; then
        echo "${RED}[ОШИБКА]${NC} Карантин ('$MOVE_EXTRA') совпадает с папкой назначения ('$DEST')."
        return 1
    fi

    local DISK_INFO AVAIL SIZE MOUNT_POINT
    DISK_INFO=$(df -hP "$DEST" | tail -n 1)
    AVAIL=$(echo "$DISK_INFO" | awk '{print $4}')
    SIZE=$(echo "$DISK_INFO" | awk '{print $2}')
    MOUNT_POINT=$(echo "$DISK_INFO" | awk '{print $6}')
    if [ "$MOUNT_POINT" == "/" ]; then
        echo "${RED}[КРИТИЧНО]${NC} '$DEST' в корневой ФС! Запрещено."
        return 1
    fi
    echo "${CYAN}[ИНФО]${NC} Папка: $DEST | Свободно: ${GREEN}${AVAIL}${NC} (том: ${SIZE})"

    resolve_name_collision
    prepare_run_env || return 1

    if [ "$AUTO_MODE" == "0" ] && [ -z "$MD5_TARGET" ]; then
        show_run_summary "$CONTAINER_NAME" "$DL_LINK" "$DEST" "$T_FILES" || return 1
    fi

    build_py_args "$DL_LINK" "$T_FILES" "$CONTAINER_NAME" "$DEST" || return 1

    if [ -n "$MD5_TARGET" ]; then
        run_container_interactive_md5 "$DEST"
        cleanup "$CONTAINER_NAME"
        return
    fi

    if ! run_container_detached "$DEST"; then
        return 1
    fi
    RUN_STARTED="1"

    if [ "$AUTO_MODE" == "0" ]; then
        echo "${GREEN}[УСПЕХ]${NC} Контейнер $CONTAINER_NAME запущен."
        echo "${GREEN}[ИНФО]${NC} Логи: $DOCKER_CMD logs --tail $TAIL_LINES -f $CONTAINER_NAME"
        echo "${YELLOW}[ИНФО]${NC} Стоп: $DOCKER_CMD stop $CONTAINER_NAME && $DOCKER_CMD rm -f $CONTAINER_NAME"
        echo "${GREEN}[ИНФО]${NC} Ctrl+C = выход из логов (контейнер продолжит)."
        echo "============================================="
    fi

    supervise_session
}

CNAME=""; DOWNLOAD_LINK=""; DEST_FOLDER=""; CONTAINER_NAME=""
AUTO_MODE="0"; BATCH_AUTO="0"; REFRESH_CACHE="0"; BUILD_QUEUE="0"
USE_VPN="0"; HOMEOSTASIS_OFF="0"
SIMULATE_BAN="0"; SSL_OFF="0"; TRACE_MEM="0"; TRACE_STATUS="0"; NOTIFY_TG="0"; NUM_THREADS=1; Q_FILES=1
MD5_TARGET=""; MOVE_EXTRA=""; TOTAL_FILES=0; VERBOSE_FLAG="0"; FORCE_FLAG="0"; DROP_FAILED="0"
PARSE_ERROR=""; PARSE_BARE_NUMBER="0"; RUN_STARTED="0"; PID_OWNER=""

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

# BL-Bulkhead: защита от параллельного запуска. Пока пакет работает, .pid держит его исполнитель
# (PID и журнал пакета) и убирает файл по завершении; повторный запуск получает отказ (В7).
PID_OWNER=$$
remove_pid_file() {
    # Файл удаляет только тот, кто его записал: после передачи пакета PID_OWNER пуст, и выход
    # основного сценария файл не трогает
    if [ -n "$PID_OWNER" ] && [ "$(head -n 1 "$PID_FILE" 2>/dev/null)" == "$PID_OWNER" ]; then
        rm -f "$PID_FILE"
    fi
    return 0
}
if [ -f "$PID_FILE" ]; then
    PID=$(head -n 1 "$PID_FILE" 2>/dev/null)
    if [ -n "$PID" ] && kill -0 "$PID" 2>/dev/null; then
        PID_LOG=$(sed -n '2p' "$PID_FILE" 2>/dev/null)
        if [ -n "$PID_LOG" ]; then
            echo "${RED}[ОШИБКА]${NC} Пакет уже выполняется (PID: $PID). Лог: ${PID_LOG#batch }"
        else
            echo "${RED}[ОШИБКА]${NC} Скрипт уже запущен (PID: $PID)!"
        fi
        exit 1
    fi
    rm -f "$PID_FILE"
fi
echo $$ > "$PID_FILE"
trap 'remove_pid_file' EXIT

if [ "$1" == "--batch" ] || [ "$1" == "--batch-auto" ] || [ "$1" == "--auto" ]; then
    AUTO_MODE="1"
    [ "$1" == "--batch-auto" ] && BATCH_AUTO="1"
    shift
    if [ "$#" -gt 0 ]; then
        # Глобальные опции пакета (--batch -v --notify-tg …) — по той же таблице, что и аргументы строки
        parse_args "$@" || { echo "${RED}[ОШИБКА]${NC} $PARSE_ERROR"; exit 1; }
    fi
    GLOBAL_BATCH_OPTS=""
    [ "$VERBOSE_FLAG" == "1" ] && GLOBAL_BATCH_OPTS+=" -v"
    [ "$NOTIFY_TG" == "1" ] && GLOBAL_BATCH_OPTS+=" --notify-tg"
    [ "$TRACE_STATUS" == "1" ] && GLOBAL_BATCH_OPTS+=" --trace-status"
    [ "$TRACE_MEM" == "1" ] && GLOBAL_BATCH_OPTS+=" --trace-mem"
    [ "$USE_VPN" == "1" ] && GLOBAL_BATCH_OPTS+=" --vpn"

    if [ ! -f "$SOURCES_TXT" ]; then
        echo "# Имя | Ссылка | Папка | Файлов | Опции" > "$SOURCES_TXT"
        echo "${GREEN}[ИНФО]${NC} Создан $SOURCES_TXT"
    elif ! head -n 1 "$SOURCES_TXT" | grep -q "Имя"; then
        echo "${YELLOW}[ВНИМАНИЕ]${NC} Заголовок $SOURCES_TXT неузнан — файл НЕ перезаписан."
    fi

    if [ "$BATCH_AUTO" == "0" ]; then
        echo "${CYAN}=== Менеджер ссылок ===${NC}"
        $DOCKER_CMD rm -f yadpylesos-manager > /dev/null 2>&1
        manager_roots || exit 1
        run_rc=0
        run_manager "${MANAGER_ROOTS[@]+"${MANAGER_ROOTS[@]}"}" || run_rc=$?
        if [ "$run_rc" -ne 0 ]; then echo "Выход"; exit 0; fi
    fi

    declare -a BATCH_ARRAY
    while IFS= read -r line || [ -n "$line" ]; do BATCH_ARRAY+=("$line"); done < "$SOURCES_TXT"

    batch_ts=$(date +%Y%m%d_%H%M%S)
    # shellcheck disable=SC2034  # используется в run_batch (ниже) и ветках
    BATCH_LOG="$REPORT_DIR/batch_${batch_ts}.txt"

    # Пропуск строки пакета: событие и причина — в журнал, строка остаётся активной (правило В1)
    batch_skip() {
        batch_skip_n=$((batch_skip_n + 1))
        batch_skip_names="${batch_skip_names:+$batch_skip_names, }$2"
        echo "batch: пропуск $1 '$2'"
        echo "batch: строка $1 ($2): $3. Строка оставлена."
    }

    # .pid исполнителя пакета (метка — журнал этого пакета) убирается по завершении пакета
    remove_batch_pid() {
        if [ "$(sed -n '2p' "$PID_FILE" 2>/dev/null)" == "batch $BATCH_LOG" ]; then
            rm -f "$PID_FILE"
        fi
    }

    # Итог пакета — последняя строка журнала (В2). Код возврата: 0 — всё выполнено,
    # 1 — есть незавершённые или пропущенные
    batch_summary() {
        echo "ИТОГ: Готово $batch_done · не завершено $batch_fail${batch_fail_names:+ ($batch_fail_names)} · пропущено $batch_skip_n${batch_skip_names:+ ($batch_skip_names)}"
        [ $((batch_fail + batch_skip_n)) -eq 0 ]
    }

    # Правило пакета (В1): строка либо выполнена — комментируется, либо остаётся активной с причиной
    # в журнале. Номер строки — номер в файле: тот же, что в менеджере и в редакторе.
    run_batch() {
        local i l line lineno pipes cname link dest total opts rc self changed=0
        batch_done=0; batch_fail=0; batch_skip_n=0; batch_fail_names=""; batch_skip_names=""
        # .pid — у исполнителя пакета: его PID и журнал (В7); убирает remove_batch_pid по завершении.
        # PID субоболочки — из /proc: $$ в ней даёт PID основного сценария, а $BASHPID есть только с bash 4
        read -r self _ < /proc/self/stat
        printf '%s\nbatch %s\n' "$self" "$BATCH_LOG" > "$PID_FILE"
        if ! require_image; then
            # Итог пишется всегда (В2): каждая активная строка — пропуск с одной и той же причиной
            echo "batch: пакет остановлен — нет образа '$DOCKER_IMG'."
            for i in "${!BATCH_ARRAY[@]}"; do
                line="${BATCH_ARRAY[$i]}"
                lineno=$((i + 1))
                [ -z "${line//[[:space:]]/}" ] && continue
                [[ "$line" == \#* ]] && continue
                batch_skip "$lineno" "$(trim_field "${line%%|*}")" "пакет остановлен — нет образа '$DOCKER_IMG'"
            done
            remove_batch_pid
            batch_summary
            return 1
        fi
        for i in "${!BATCH_ARRAY[@]}"; do
            line="${BATCH_ARRAY[$i]}"
            lineno=$((i + 1))
            line=${line%$'\r'}
            [ -z "${line//[[:space:]]/}" ] && continue
            [[ "$line" == \#* ]] && continue
            pipes=${line//[^|]/}
            cname=$(trim_field "${line%%|*}")
            if [ "${#pipes}" -ne 4 ]; then
                batch_skip "$lineno" "$cname" "полей не 5 — разделителей «|» ${#pipes} вместо 4 («|» в поле или недостающие поля)"
                continue
            fi
            IFS='|' read -r cname link dest total opts <<< "$line"
            cname=$(trim_field "$cname")
            link=$(trim_field "$link")
            dest=$(norm_path "$(trim_field "$dest")")
            total=$(trim_field "$total")
            total=${total:-0}
            opts=$(trim_field "$opts")

            REFRESH_CACHE="0"; BUILD_QUEUE="0"
            USE_VPN="0"; HOMEOSTASIS_OFF="0"; SIMULATE_BAN="0"; SSL_OFF="0"
            NUM_THREADS=1; Q_FILES=1; MD5_TARGET=""; MOVE_EXTRA=""; VERBOSE_FLAG="0"
            NOTIFY_TG="0"; TRACE_MEM="0"; TRACE_STATUS="0"; DROP_FAILED="0"

            # Опции строки и общие — одним текстом без лишнего пробела в конце (он попадал в текст ошибки)
            if ! split_options "$opts${GLOBAL_BATCH_OPTS:+ $GLOBAL_BATCH_OPTS}"; then
                batch_skip "$lineno" "$cname" "$PARSE_ERROR"
                continue
            fi
            if ! parse_args ${OPT_WORDS[@]+"${OPT_WORDS[@]}"}; then
                batch_skip "$lineno" "$cname" "$PARSE_ERROR"
                continue
            fi
            if [ -n "$MD5_TARGET" ]; then
                batch_skip "$lineno" "$cname" "--md5 в пакете не выполняется (нужен терминал): запустите вручную — ./yadpylesos '$cname' '$link' '$dest' '$total' --md5='$MD5_TARGET'"
                continue
            fi
            if ! valid_container_name "$cname"; then
                batch_skip "$lineno" "$cname" "имя не подходит для контейнера Docker: латиница или цифра, дальше латиница, цифры, «_ . -»; минимум 2 знака"
                continue
            fi
            # «Существует или отказ»: причина напечатана выше (validate_folder), строка остаётся активной
            if ! validate_folder "$dest"; then
                batch_skip "$lineno" "$cname" "папка не прошла проверку — см. строки выше"
                continue
            fi

            echo "batch: старт $lineno '$cname'"
            RUN_STARTED="0"
            rc=0
            run_download "$cname" "$link" "$dest" "$total" || rc=$?
            if [ "$rc" -eq 0 ]; then
                # Комментируется исходная строка файла — с её окончанием строки (CRLF не теряется)
                BATCH_ARRAY[$i]="# ${BATCH_ARRAY[$i]}"
                changed=1
                batch_done=$((batch_done + 1))
                echo "batch: готово $lineno '$cname'"
            elif [ "$RUN_STARTED" == "1" ]; then
                # Сессия не завершилась успешно: строка остаётся активной и повторится в следующем пакете
                batch_fail=$((batch_fail + 1))
                batch_fail_names="${batch_fail_names:+$batch_fail_names, }$cname"
                echo "batch: строка $lineno ($cname): сессия не завершена (код $rc). Строка оставлена."
            else
                batch_skip "$lineno" "$cname" "запуск не состоялся (код $rc) — см. строки выше"
            fi
        done
        # К-19: атомарная перезапись — только если что-то выполнено
        if [ "$changed" -eq 1 ]; then
            for l in "${BATCH_ARRAY[@]}"; do echo "$l"; done | swap_file "$SOURCES_TXT" \
                || echo "batch: файл $SOURCES_TXT не перезаписан — выполненные строки останутся активными"
        fi
        remove_batch_pid
        batch_summary
    }

    if [ "$BATCH_AUTO" == "1" ]; then
        bash_log "${GREEN}" "Запуск в фоновом режиме (cron)..."
        # shellcheck disable=SC2188
        > "$BATCH_LOG"
        run_batch >> "$BATCH_LOG" 2>&1 &
        # .pid — у исполнителя пакета (его PID и журнал): пишет он сам в начале, убирает по завершении;
        # вышедший из сценария родитель файлом не распоряжается
        PID_OWNER=""
        echo "PID: $! | Лог: $BATCH_LOG"
        exit 0
    else
        echo "${GREEN}[ИНФО]${NC} Пакетная обработка..."
        echo "${YELLOW}[ИНФО]${NC} Ctrl+C = выход из просмотра (обработка в фоне)."

        run_batch > "$BATCH_LOG" 2>&1 &
        BATCH_PID=$!
        # .pid — у исполнителя пакета (его PID и журнал): пишет он сам в начале, убирает по завершении
        # (remove_batch_pid); основной сценарий файлом не распоряжается
        PID_OWNER=""
        # Без disown: после него wait по PID в новых версиях bash возвращается сразу с кодом 0 — пакет не ждётся
        # и код возврата теряется. Пакет и так переживает Ctrl+C: фоновая команда в неинтерактивном сценарии
        # игнорирует SIGINT, а по выходу сценария его дочерние процессы продолжают работать.

        # Останов tail -f: сигнал повторяется, пока процесс не исчезнет или не станет зомби (его заберёт wait
        # ниже). Один SIGTERM, отправленный в только что созданный дочерний процесс, bash может принять в
        # унаследованную ловушку завершения (в сценарии есть trap EXIT) и не выполнить: tail остался бы жить,
        # а wait висел бы вечно. Так бывает, когда пакет кончился раньше секундной паузы: wait по пакету
        # возвращается мгновенно, и kill попадает в первые мгновения жизни tail. Если tail всё ещё жив — SIGKILL.
        # shellcheck disable=SC2317  # вызывается из trap-обработчика
        stop_tail() {
            local tries=0 state
            while kill -0 "$TAIL_PID" 2>/dev/null && [ "$tries" -lt 50 ]; do
                state=$(sed 's/.*) //' "/proc/$TAIL_PID/stat" 2>/dev/null || true)
                state=${state:0:1}
                case "$state" in Z|X|"") break ;; esac
                kill "$TAIL_PID" 2>/dev/null || true
                tries=$((tries + 1))
            done
            kill -0 "$TAIL_PID" 2>/dev/null && kill -9 "$TAIL_PID" 2>/dev/null
            wait "$TAIL_PID" 2>/dev/null || true
        }

        # Ctrl+C в просмотре журнала: пакет продолжает работать в фоне. «Осталось / Текущий» — по факту
        # из журнала пакета (события «batch: старт|готово|пропуск N 'имя'»), а не по файлу: файл
        # перезаписывается только в конце пакета.
        # shellcheck disable=SC2317  # trap-вызов
        handle_ctrl_c() {
            local finished=" " current="" current_num="" remaining="" num name count=0
            while read -r _ ev num name _; do
                case "$ev" in
                    готово|пропуск) finished="$finished$num " ;;
                    старт) current=${name#\'}; current=${current%\'}; current_num=$num ;;
                esac
            done < <(grep -E "^batch: (старт|готово|пропуск) [0-9]+ " "$BATCH_LOG" 2>/dev/null)
            num=0
            while IFS= read -r line || [ -n "$line" ]; do
                num=$((num + 1))
                line=${line%$'\r'}
                [ -z "${line//[[:space:]]/}" ] && continue
                [[ "$line" == \#* ]] && continue
                case "$finished" in *" $num "*) continue ;; esac
                name=$(trim_field "${line%%|*}")
                remaining="${remaining:+$remaining, }${name:-?}"
                count=$((count + 1))
            done < "$SOURCES_TXT"
            echo ""
            if [ "$count" -eq 0 ]; then
                echo "${YELLOW}[ИНФО]${NC} Обработка завершена или завершается."
            else
                echo "${YELLOW}[ИНФО]${NC} Обработка продолжается в фоне."
                echo "${YELLOW}[ИНФО]${NC} Осталось: $count ($remaining)."
            fi
            if [ -n "$current" ]; then
                case "$finished" in
                    *" $current_num "*) current="— строка $current_num уже завершена, начинается следующая" ;;
                esac
                echo "${YELLOW}[ИНФО]${NC} Текущий: $current | Логи: $DOCKER_CMD logs -f $current"
            fi
            if [ -n "${TAIL_PID:-}" ]; then
                stop_tail
            fi
            exit 0
        }

        trap 'handle_ctrl_c' SIGINT
        sleep 1
        tail -f "$BATCH_LOG" &
        TAIL_PID=$!
        batch_rc=0
        wait $BATCH_PID 2>/dev/null || batch_rc=$?
        if [ -n "${TAIL_PID:-}" ]; then
            stop_tail
        fi
        trap - SIGINT
        # Итог — на терминал (в журнале он уже записан); код возврата — код пакета:
        # 0, если нет незавершённых и пропущенных строк, иначе 1 (В2)
        grep -F 'ИТОГ:' "$BATCH_LOG" | tail -n 1
        exit "$batch_rc"
    fi
fi

CNAME=$(echo "${1:-}" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
DOWNLOAD_LINK=$(echo "${2:-}" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
DEST_FOLDER=$(echo "${3:-}" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
DEST_FOLDER=$(norm_path "$DEST_FOLDER")  # №117
shift 3 2>/dev/null || shift "$#"

[ -z "$CNAME" ] && { echo "Нет имени"; exit 1; }
if ! valid_container_name "$CNAME"; then
    echo "${RED}[ОШИБКА]${NC} Имя '$CNAME' не подходит для контейнера Docker: латиница или цифра, дальше латиница, цифры, «_ . -»; минимум 2 знака."
    exit 1
fi
[ -z "$DOWNLOAD_LINK" ] && { echo "Нет ссылки"; exit 1; }
[ -z "$DEST_FOLDER" ] && { echo "Нет папки"; exit 1; }
if [ "$DOWNLOAD_LINK" != "direct_links" ] && [[ ! "$DOWNLOAD_LINK" == http* ]] && [[ ! "$DOWNLOAD_LINK" == *t.me/* ]]; then
    echo "Ссылка: http..., t.me/канал или direct_links"; exit 1
fi

PARSE_BARE_NUMBER=1
parse_args "$@" || { echo "${RED}[ОШИБКА]${NC} $PARSE_ERROR"; exit 1; }
mkdir -p "$REPORT_DIR" "$DB_DIR" "$AUTH_DIR"
chmod 700 "$AUTH_DIR" 2>/dev/null || true
validate_folder "$DEST_FOLDER" || exit 1

# При выходе из ручного режима — очистка остановленных контейнеров (раньше ловушка стояла в run_download).
# В ручном режиме run_download завершает сценарий через set -e: ненулевой возврат = код 1, как было с exit 1
trap 'remove_pid_file; cleanup "$CNAME"' EXIT

if [ "$DOWNLOAD_LINK" == "direct_links" ]; then
    run_download "$CNAME" "$DOWNLOAD_LINK" "$DEST_FOLDER" "$TOTAL_FILES"
    exit 0
fi

upsert_source "$CNAME" "$DOWNLOAD_LINK" "$DEST_FOLDER" "$TOTAL_FILES" ""

run_download "$CNAME" "$DOWNLOAD_LINK" "$DEST_FOLDER" "$TOTAL_FILES"
