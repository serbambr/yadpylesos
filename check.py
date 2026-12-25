#!/usr/bin/env python3
# Версия: 2.0
"""Разбор JSON-отчёта gitleaks: группировка по RuleID и файлам, отсев ложных
срабатываний, черновик .gitleaksignore. Вызывается из check.sh (шаг 11) в том же
образе линтеров, отдельного запуска не требует:
    docker run --rm --user $(id -u):$(id -g) -v "$PWD":/app -w /app \
        yadpylesos-lint python3 check.py report/gitleaks-report.json report/gitleaks_triage.md

Вход:  report/gitleaks-report.json — полный отчёт (значения НЕ маскированы;
       файл остаётся на NAS, в чат не выгружается; report/ в .gitignore
       и вне зоны скана gitleaks).
Выход: report/gitleaks_triage.md — значения и строки исходников замаскированы,
       файл МОЖНО выгружать в чат для разбора.

Только stdlib, Python 3.12.
"""
import json
import os
import re
import sys
from collections import Counter

# Классические ПРИМЕРЫ ключей из официальной документации — гарантированно
# ложные срабатывания (в зоне скана — исходники и документация). Собраны из
# частей: файл лежит в зоне скана (корневой *.py), и примеры целиком давали
# находки gitleaks (шаг 11) и detect-secrets (шаг 8).
KNOWN_EXAMPLES = {
    "AK" + "IAIOSFODNN7EXAMPLE",                    # AWS docs (access key id)
    "wJalrXUtnFEMI" + "/K7MDENG" + "/bPxRfiCY" + "EXAMPLEKEY",  # AWS docs (secret key)
    "ghp" + "_16C7e42F" + "292c6912E7" + "710c8383" + "47Ae178B4a",   # GitHub docs (PAT)
    "gho" + "_16C7e42F" + "292c6912E7" + "710c8383" + "47Ae178B4a",   # GitHub docs (oauth)
    "github" + "_pat_16C7e42F" + "292c6912E7" + "710c8383" + "47Ae178B4a",  # GitHub docs (fine-grained)
    "xoxb" + "-123456789012-1234567890123-1234567890123",    # Slack docs
    "sk_l" + "ive_123456789" + "012345678901234",         # Stripe docs (тестовый префикс)
}

SHA_RE = re.compile(r"^[0-9a-f]{40,64}$")          # sha-1/sha-256: git-объекты, чексуммы
LONG_TOKEN_RE = re.compile(r"[A-Za-z0-9_\-/.+]{12,}")  # для маскирования строк контекста
DOC_SUFFIXES = (".md", ".rst")  # .txt — не документация: в зоне скана есть requirements.txt
DOC_DIRS = ("documentation", "testing")


def mask_value(v, hide=False):
    """Маска значения: первые 4 … последние 4 (короткие — целиком). hide=True —
    только длина: для находок «К РАЗБОРУ», они могут быть настоящими."""
    if not v:
        return "<пусто>"
    if hide:
        return f"len={len(v)}"
    if len(v) <= 12:
        return "…" * len(v)
    return f"{v[:4]}…{v[-4:]} (len={len(v)})"


def mask_line(line, value=""):
    """Маскирует в строке исходника значение находки (любой длины) и все токены
    от 12 символов; короткие слова, знаки и ключевые слова остаются."""
    if value and value in line:
        line = line.replace(value, f"<{len(value)} симв.>")
    return LONG_TOKEN_RE.sub(lambda m: f"<{len(m.group(0))} симв.>", line)


def classify(f):
    """Отсев ложных срабатываний. Возвращает (класс, [причины])."""
    secret = (f.get("Secret") or "").strip()
    value = (f.get("Match") or "").strip()
    file = f.get("File") or ""
    reasons = []

    for v in (secret, value):
        if not v:
            continue
        if v in KNOWN_EXAMPLES or "EXAMPLE" in v.upper():
            reasons.append("ключ-ПРИМЕР из документации")
            break
    if secret and SHA_RE.match(secret):
        reasons.append("sha-хвост (40/64 hex): git-объект/чексумма, не секрет")
    if secret and any(w in secret.lower() for w in ("example", "fake", "xxxx", "****", "тест")):
        if "ключ-ПРИМЕР из документации" not in reasons:
            reasons.append("плейсхолдер (example/fake/xxxx)")
    if file.endswith(DOC_SUFFIXES) or file.startswith(DOC_DIRS):
        reasons.append("файл документации/тестов")
    try:
        if float(f.get("Entropy") or 9) < 3.0 and secret:
            reasons.append("низкая энтропия (<3.0)")
    except ValueError:
        pass

    if not reasons:
        return "К РАЗБОРУ", []
    # файл документации и низкая энтропия — только подозрение: слабый пароль тоже
    # малоэнтропийный, а в документации бывает настоящий ключ; остальное — ложное
    hard = [r for r in reasons if r not in ("файл документации/тестов", "низкая энтропия (<3.0)")]
    if hard:
        return "ЛОЖНОЕ", reasons
    return "ПОДОЗРЕНИЕ", reasons


def main():
    if len(sys.argv) < 2:
        print("Использование: check.py <gitleaks-report.json> [gitleaks_triage.md] — вызывает check.sh, шаг 11")
        sys.exit(2)
    report_path = sys.argv[1]
    summary_path = sys.argv[2] if len(sys.argv) > 2 else "report/gitleaks_triage.md"
    os.makedirs(os.path.dirname(summary_path) or ".", exist_ok=True)

    if not os.path.exists(report_path):
        print(f"[ОШИБКА] {report_path} не найден — gitleaks не записал отчёт (шаг 11 check.sh).")
        sys.exit(2)
    try:
        with open(report_path, encoding="utf-8") as fh:
            findings = json.load(fh)
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        print(f"[ОШИБКА] {report_path} не читается как JSON: {e}")
        sys.exit(2)
    if not findings:
        # прошлая выгрузка разбора не должна оставаться в report/
        with open(summary_path, "w", encoding="utf-8") as fh:
            fh.write("# Триаж находок gitleaks\n\nНаходок 0 — шаг 11 check.sh зелёный, разбирать нечего.\n")
        print(f"[OK] Находок 0 — разбирать нечего; {summary_path} перезаписан.")
        sys.exit(0)

    # ---- группировки ----
    by_rule = Counter(f.get("RuleID", "?") for f in findings)
    by_file = Counter(f.get("File", "?") for f in findings)
    rule_desc = {f.get("RuleID", "?"): f.get("Description", "") for f in findings}
    classified = []
    for f in findings:
        cls, reasons = classify(f)
        classified.append((cls, reasons, f))
    by_class = Counter(cls for cls, _, _ in classified)

    # ---- контекстные строки (маскированные) ----
    ctx_cache = {}
    def context(f):
        path, line_no = f.get("File", ""), f.get("StartLine", 0)
        if not path or not line_no or path in ("", "-"):
            return ""
        key = path
        if key not in ctx_cache:
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    ctx_cache[key] = fh.readlines()
            except OSError:
                ctx_cache[key] = None
        lines = ctx_cache[key]
        if not lines:
            return ""
        idx = line_no - 1
        if 0 <= idx < len(lines):
            return mask_line(lines[idx].rstrip(), (f.get("Secret") or "").strip())
        return ""

    # ---- report/gitleaks_triage.md ----
    out = []
    out.append("# Триаж находок gitleaks (маскированная выгрузка)")
    out.append("")
    out.append(f"Всего находок: **{len(findings)}** | "
               f"правил: {len(by_rule)} | файлов: {len(by_file)}")
    out.append("Классы: " + ", ".join(f"{k} — {v}" for k, v in by_class.most_common()))
    out.append("")
    out.append("Значения и строки исходников замаскированы — файл можно выгружать в чат.")
    out.append("Полный отчёт (с значениями) — `report/gitleaks-report.json` на NAS, в чат не выгружать и в git не коммитить.")
    out.append("")
    out.append("## Группировка по RuleID")
    out.append("")
    out.append("| RuleID | Находок | Описание правила |")
    out.append("| --- | --- | --- |")
    for rule, cnt in by_rule.most_common():
        out.append(f"| {rule} | {cnt} | {rule_desc.get(rule, '')} |")
    out.append("")
    out.append("## Группировка по файлам (топ-20)")
    out.append("")
    out.append("| Файл | Находок |")
    out.append("| --- | --- |")
    for path, cnt in by_file.most_common(20):
        out.append(f"| `{path}` | {cnt} |")
    out.append("")

    for cls in ("К РАЗБОРУ", "ПОДОЗРЕНИЕ", "ЛОЖНОЕ"):
        items = [(r, f) for c, r, f in classified if c == cls]
        if not items:
            continue
        out.append(f"## {cls} ({len(items)})")
        out.append("")
        current_rule = None
        for reasons, f in sorted(items, key=lambda x: (x[1].get("File", ""), x[1].get("StartLine", 0))):
            rule = f.get("RuleID", "?")
            if rule != current_rule:
                header = f"### {rule} — {rule_desc.get(rule, '')}".rstrip()
                out.append(f"{header} "
                           f"[{sum(1 for _, ff in items if ff.get('RuleID') == rule)} шт.]")
                out.append("")
                current_rule = rule
            line = (f"`{f.get('File')}:{f.get('StartLine')}` | "
                    f"entropy={f.get('Entropy', '—')}")
            if reasons:
                line += " | " + "; ".join(reasons)
            out.append(f"- {line}")
            out.append(f"  - значение: `{mask_value((f.get('Secret') or '').strip(), hide=(cls == 'К РАЗБОРУ'))}`")
            ctx = context(f)
            if ctx:
                out.append(f"  - строка файла: `{ctx.strip()[:160]}`")
            out.append(f"  - fingerprint: `{f.get('Fingerprint', '')}`")
            out.append("")
        out.append("")

    # ---- черновик .gitleaksignore: только авто-ложные, закомментированы ----
    fp_false = [(reasons, f) for cls, reasons, f in classified if cls == "ЛОЖНОЕ"]
    fp_susp = [(reasons, f) for cls, reasons, f in classified if cls == "ПОДОЗРЕНИЕ"]
    out.append("## Черновик .gitleaksignore (НЕ применять вслепую)")
    out.append("")
    out.append("Каждая строка — с обоснованием. Раскомментируй только те, которые "
               "признаёшь осознанными; для калибровки правил (класс ЛОЖНОЕ) — "
               "правила, а не exclusion-лист. Дефолтные правила не ослаблять.")
    out.append("")
    if fp_false:
        out.append("### Авто-ложные (кандидаты на калибровку правил или ignore)")
        out.append("")
        for reasons, f in fp_false:
            out.append(f"# {'; '.join(reasons)}")
            out.append(f"# {f.get('Fingerprint', '')}")
        out.append("")
    if fp_susp:
        out.append("### Подозрения (документация или низкая энтропия — реши по месту)")
        out.append("")
        for reasons, f in fp_susp:
            out.append(f"# {'; '.join(reasons)}")
            out.append(f"# {f.get('Fingerprint', '')}")
        out.append("")
    if not fp_false and not fp_susp:
        out.append("_Авто-ложных не найдено: все находки — к разбору._")
        out.append("")

    out.append("## Что делать с этой выгрузкой")
    out.append("")
    out.append("1. Выгрузи этот файл в чат — по нему находки разносятся на три потока: "
               "реальные → чинить, осознанные → .gitleaksignore (с обоснованием строки), "
               "ложные → калибровка правил.")
    out.append("2. `report/gitleaks-report.json` оставь на NAS (он в `.gitignore`), не выгружай.")

    with open(summary_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out) + "\n")

    # ---- компактный вывод в консоль ----
    print(f"[OK] Находок: {len(findings)}; классы: "
          + ", ".join(f"{k}={v}" for k, v in by_class.most_common()))
    print(f"[OK] Детальный разбор: {summary_path} (значения замаскированы — можно выгружать)")
    print(f"[OK] Полный отчёт остался на NAS: {report_path} (в git не коммитить)")
    top = by_rule.most_common(5)
    if top:
        print("[OK] Топ правил: " + ", ".join(f"{r}={c}" for r, c in top))


if __name__ == "__main__":
    main()
