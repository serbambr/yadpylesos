#!/bin/bash
# Единая точка проверок качества. v7 (№126): шаг 10 уводим с Fastly — резолв
# через полное зеркало (NJU; зеркало Яндекса — devpi с частичным архивом,
# curl_cffi==0.16.3 там нет), фид уязвимостей — родной -s osv (api.osv.dev,
# не Fastly; PYSEC-перечень тот же). Оба узла недоступны — честный красный.
# Остальное как в v6 (№123): таймауты внутри контейнеров, зона секрет-скана
# SCAN_FILES + .gitleaks.toml. Все шаги ДО КОНЦА; ошибки не прерывают
# конвейер — вердикт и exit-код в финале.
# Версия: 2.0

set -uo pipefail
cd "$(dirname "$0")"

LINT_IMAGE="yadpylesos-lint"
FAILED=()

# Зона секрет-скана (№122): корневые исходники/конфиги/доки + documentation/
# и testing/. Тяжёлые runtime-каталоги (db/, report/ — старые отчёты сканеров,
# build_assets/, cache/, backup/, history/, vpn/) и секретоносные зоны
# (auth/, .env, config/) не сканируем: 179 МБ мусора для сканеров, а секреты
# там лежат по назначению.
SCAN_FILES="$(find . -maxdepth 1 -type f \( -name '*.py' -o -name '*.sh' \
    -o -name '*.toml' -o -name '*.txt' -o -name '*.md' -o -name 'Dockerfile.*' \
    -o -name 'LICENSE' -o -name '.gitignore' \) | sort; \
    find documentation testing -type f 2>/dev/null | sort)"

if ! docker image inspect "$LINT_IMAGE" > /dev/null 2>&1; then
    echo "[INFO] Сборка образа линтеров..."
    sudo docker build -t "$LINT_IMAGE" -f Dockerfile.lint .
fi

echo "=== 1/11 py_compile ==="
docker run --rm --user $(id -u):$(id -g) -v "$PWD":/app -w /app yadpylesos-slim \
    python3 -m py_compile yadpylesos.py vpnmanager.py apicloudyandex.py apidirect.py apivideo.py \
    apitelegram.py apicloudegoogle.py apicloudmail.py sourcemanager.py telemetry.py tgservice.py check.py \
    || FAILED+=("py_compile")

echo "=== 2/11 ruff (ошибки) ==="
docker run --rm --user $(id -u):$(id -g) -v "$PWD":/app -w /app "$LINT_IMAGE" ruff check . \
    || FAILED+=("ruff")

echo "=== 3/11 radon (цикломатическая сложность, <=9, информационно) ==="
docker run --rm --user $(id -u):$(id -g) -v "$PWD":/app -w /app "$LINT_IMAGE" \
    radon cc -s -n C yadpylesos.py apicloudyandex.py apidirect.py apivideo.py vpnmanager.py \
    apitelegram.py apicloudegoogle.py apicloudmail.py sourcemanager.py telemetry.py tgservice.py || true

echo "=== 4/11 vulture (мёртвый код) ==="
docker run --rm --user $(id -u):$(id -g) -v "$PWD":/app -w /app "$LINT_IMAGE" \
    vulture yadpylesos.py apicloudyandex.py apidirect.py apivideo.py vpnmanager.py \
    apitelegram.py apicloudegoogle.py apicloudmail.py sourcemanager.py telemetry.py tgservice.py vulture-whitelist.txt --min-confidence 80 \
    || FAILED+=("vulture")

echo "=== 5/11 shellcheck (bash) ==="
docker run --rm --user $(id -u):$(id -g) -v "$PWD":/app -w /app "$LINT_IMAGE" \
    shellcheck yadpylesos.sh install.sh \
    || FAILED+=("shellcheck")

echo "=== 6/11 mypy (типы: Optional-дисциплина, телa без аннотаций) ==="
docker run --rm --user $(id -u):$(id -g) -v "$PWD":/app -w /app "$LINT_IMAGE" \
    mypy yadpylesos.py apicloudyandex.py apivideo.py apidirect.py apitelegram.py \
    apicloudegoogle.py apicloudmail.py vpnmanager.py sourcemanager.py telemetry.py tgservice.py \
    || FAILED+=("mypy")

echo "=== 7/11 bandit (опасные паттерны Python) ==="
# Скип-лист — принятые и разобранные паттерны (25 находок, 19.12): B103 chmod
# 0o775/0o664 (шара NAS), B105 «пароли» = пути /auth/… и пустые строки, B110
# try/except/pass в teardown, B311 random для джиттера, B404/B603/B607 subprocess
# и PATH-бинари (yt-dlp, git; аргументы внутренние), B608 f-string с именами
# таблиц из константного кортежа. Активны: B106 секрет аргументом, B113 таймауты,
# B602 shell=True, B301 pickle, B50x SSL.
docker run --rm --user $(id -u):$(id -g) -v "$PWD":/app -w /app "$LINT_IMAGE" \
    timeout 600 bandit -q --skip B103,B105,B110,B311,B404,B603,B607,B608 \
    yadpylesos.py apicloudyandex.py apidirect.py apivideo.py vpnmanager.py \
    apitelegram.py apicloudegoogle.py apicloudmail.py sourcemanager.py telemetry.py tgservice.py check.py \
    || FAILED+=("bandit")

echo "=== 8/11 detect-secrets (секреты в зоне скана, строгий) ==="
# Зона — SCAN_FILES (исходники и документация), без базлайна: любая находка =
# провал. Появится осознанный секрет: detect-secrets scan --all-files >
# .secrets.baseline и добавить --baseline .secrets.baseline в hook.
docker run --rm --user $(id -u):$(id -g) -v "$PWD":/app -w /app "$LINT_IMAGE" \
    timeout 600 detect-secrets-hook $SCAN_FILES \
    || FAILED+=("detect-secrets")

echo "=== 9/11 pylint -E (фактические ошибки кода) ==="
# Только ошибки (E); E0401 отключён: сторонние пакеты в линт-образ не ставим
# (аналог ignore_missing_imports у mypy; опечатки имён ловит ruff F821).
docker run --rm --user $(id -u):$(id -g) -v "$PWD":/app -w /app "$LINT_IMAGE" \
    timeout 600 pylint -E --disable=E0401 \
    yadpylesos.py apicloudyandex.py apidirect.py apivideo.py vpnmanager.py \
    apitelegram.py apicloudegoogle.py apicloudmail.py sourcemanager.py telemetry.py tgservice.py check.py \
    || FAILED+=("pylint")

echo "=== 10/11 pip-audit (уязвимости зависимостей; нужен api.osv.dev + зеркало) ==="
# №126 (22.12): маршрут NAS→pypi.org (Fastly) мёртв — TLS-рукопожатие не
# завершалось и за 120 с (трейс: _service/pypi.py:64, фид, не резолв).
# Резолв и фид у pip-audit независимы: --index-url задаёт только индекс
# резолва (temp-venv, pip --dry-run), фид выбирался флагом -s. Итог:
# резолв — полное зеркало NJU (зеркало задаёт только --index-url в команде
# ниже; в requirements.txt настроек зеркала нет; зеркало Яндекса devpi —
# частичный архив, curl_cffi==0.16.3 нет),
# фид — родной -s osv (api.osv.dev, Google, не Fastly; PYSEC-перечень тот
# же, что у PyPI-фида). --timeout 120 оставлен для медленного резолва.
# HOME=/tmp: без записываемого HOME у --user pip-audit падает (PermissionError).
# Оба узла недоступны → exit 1 → красный шаг: честный провал, не «зелёный
# пропуск». Выход 1 и при найденных CVE. Запасное зеркало (если NJU ляжет):
# mirrors.aliyun.com/pypi/simple/ — тоже полный архив с aarch64-wheel.
docker run --rm -e HOME=/tmp --user $(id -u):$(id -g) -v "$PWD":/app -w /app "$LINT_IMAGE" \
    timeout 600 pip-audit -s osv --timeout 120 \
    --index-url https://mirror.nju.edu.cn/pypi/web/simple/ \
    -r requirements.txt \
    || FAILED+=("pip-audit")

echo "=== 11/11 gitleaks (секреты в зоне скана, движок из исходников) ==="
# Зона — exclusion-лист .gitleaks.toml в корне репо. .gitleaksignore — для
# осознанных исключений конкретных находок.
# Отчёты шага — в report/ (каталог вне зоны скана и вне git), имена фиксированные,
# перезаписываются при каждом прогоне:
#   report/gitleaks-report.json — полный отчёт gitleaks, значения открыты:
#                                в чат НЕ выгружать, не коммитить;
#   report/gitleaks_triage.md   — разбор отчёта (check.py): классы, группировки,
#                                черновик .gitleaksignore; значения и строки
#                                исходников замаскированы — можно выгружать.
# --redact не ставим: он маскирует и JSON-отчёт, а для классификации нужны
# значения. В консоль значения и так не печатаются (без -v). Отчёт gitleaks
# пишет всегда, когда скан дошёл до конца (при нуле находок — []); при сбое
# скана не пишет, а код возврата тот же, что при находках (1), — поэтому прошлый
# отчёт убираем перед сканом: остался бы — check.py разобрал бы устаревшее.
mkdir -p report
rm -f report/gitleaks-report.json
GL_RC=0
docker run --rm --user $(id -u):$(id -g) -v "$PWD":/app -w /app "$LINT_IMAGE" \
    timeout 600 gitleaks dir . --config .gitleaks.toml --no-banner \
    --report-format json --report-path report/gitleaks-report.json \
    || GL_RC=$?
if [ ! -s report/gitleaks-report.json ]; then
    echo "[ОШИБКА] gitleaks: скан не дошёл до конца (код $GL_RC) — отчёты шага не сформированы."
    FAILED+=("gitleaks")
elif [ "$GL_RC" -ne 0 ]; then
    FAILED+=("gitleaks")
fi
if [ -s report/gitleaks-report.json ]; then
    docker run --rm --user $(id -u):$(id -g) -v "$PWD":/app -w /app "$LINT_IMAGE" \
        python3 check.py report/gitleaks-report.json report/gitleaks_triage.md \
        || FAILED+=("gitleaks-разбор")
fi

echo "============================================="
if [ ${#FAILED[@]} -eq 0 ]; then
    echo "=== ВСЕ 11 ПРОВЕРОК ПРОЙДЕНЫ ==="
    exit 0
else
    echo "=== ПРОВАЛЕНО (${#FAILED[@]}): ${FAILED[*]} ==="
    exit 1
fi
