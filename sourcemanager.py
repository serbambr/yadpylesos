#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Интерактивный менеджер ссылок (source_links.txt) — самостоятельная точка входа.

Обёртка запускает его лёгким контейнером (ADR-0020): `python3 -u /app/sourcemanager.py`. Ему нужны
только этот файл и /config/source_links.txt; ядро не импортируется, сторонних пакетов нет.
Контракт с обёрткой: run → SystemExit(0); exit, прерывание (Ctrl+C) или конец ввода (Ctrl+D) → SystemExit(1).

Переменные окружения от обёртки (могут отсутствовать — тогда соответствующие проверки выключены):
  BATCH_OPTS_SPEC       — таблица опций обёртки, строки «опции=ПЕРЕМЕННАЯ:ТИП[:ПАРАМЕТР]» через пробел;
                          по ней проверяется поле «Опции» — своего списка менеджер не держит
  MANAGER_MOUNTED_ROOTS — корни хоста, смонтированные в контейнер, через «:»; по ним работает Tab

Файл читается построчно и пишется обратно только там, где пользователь что-то изменил: заголовок,
комментарии и пустые строки сохраняются дословно. Номер в списке и в подсказках — номер строки
в файле (1, 2, 3 …), а не номер в списке источников; сами заголовок, комментарии и пустые строки
в списке не показываются — над списком одна строка, сколько их.
"""
import os
import re
import shutil
import textwrap
from dataclasses import dataclass, field

import readline

SOURCES_FILE = '/config/source_links.txt'
HEADER = '# Имя | Ссылка | Папка | Файлов | Опции'
FIELDS = 5

RED = '\033[0;31m'
YELLOW = '\033[0;33m'
NC = '\033[0m'

# Имя источника = имя контейнера Docker (правило Docker: [a-zA-Z0-9][a-zA-Z0-9_.-]+)
NAME_RE = r'[A-Za-z0-9][A-Za-z0-9_.-]+'
NAME_HINT = 'латиница или цифра, дальше латиница, цифры, «_ . -»; минимум 2 знака'

ACTIONS = ('run', 'edit', 'add', 'del', 'toggle', 'exit', 'запустить', 'редактировать', 'добавить',
           'удалить', 'переключить', 'выход')


def split_options(text):
    """Слова поля «Опции» — тот же алгоритм, что split_options в yadpylesos.sh (без eval и shlex).

    Слова разделены пробелами и табуляциями; '…' и "…" группируют и снимаются; обратный слэш — обычный
    символ. Незакрытая кавычка — ValueError. Пустые кавычки дают пустое слово, как в оболочке.
    """
    words, cur, quote, started = [], '', '', False
    for ch in text:
        if quote:
            if ch == quote:
                quote = ''
            else:
                cur += ch
        elif ch in '\'"':
            quote, started = ch, True
        elif ch in ' \t\r':
            if started:
                words.append(cur)
                cur, started = '', False
        else:
            cur += ch
            started = True
    if quote:
        raise ValueError(f'незакрытая кавычка {quote} в опциях: {text}')
    if started:
        words.append(cur)
    return words


def load_opts_spec(text):
    """BATCH_OPTS_SPEC → [OptSpec]. Пусто — имена опций не проверяются (запуск без обёртки)."""
    specs = []
    for row in text.split():
        names, action = row.split('=', 1)
        _var, kind, param = (action.split(':') + ['', ''])[:3]
        specs.append(OptSpec(tuple(names.split('|')), kind, param))
    return specs


def link_is_valid(link):
    """Правило обёртки (ручной режим): http(s)-ссылка, t.me/<канал> или direct_links."""
    return link == 'direct_links' or link.startswith(('http://', 'https://')) or 't.me/' in link


def int_in_range(value, bounds):
    """Целое значение в диапазоне «MIN-MAX» из таблицы опций."""
    if not re.fullmatch(r'\d+', value):
        return False
    low, high = bounds.split('-')
    return int(low) <= int(value) <= int(high)


def range_text(bounds):
    """«MIN-MAX» → «от MIN до MAX»."""
    low, high = bounds.split('-')
    return f'от {low} до {high}'


def plural(n, one, few, many):
    """Число с русским словом: 1 комментарий, 2 комментария, 5 комментариев, 11 комментариев, 21 комментарий.
    Для 1 — слово без числа («заголовок», «комментарий»)."""
    if n % 10 == 1 and n % 100 != 11:
        word = one
    elif n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        word = few
    else:
        word = many
    return word if n == 1 else f'{n} {word}'


@dataclass(frozen=True)
class OptSpec:
    """Одна строка таблицы опций: синонимы, тип (flag, int, path, text, cmd) и параметр (диапазон или «manual»)."""
    names: tuple
    kind: str
    param: str


@dataclass
class Line:
    """Одна строка файла. kind: blank | header | comment | source | broken.

    text — строка без окончания строки, как в файле; fields — поля источника (имя, ссылка, папка,
    файлов, опции); dirty — строка изменена в менеджере, при записи собирается из полей.
    """
    kind: str
    text: str
    active: bool = True
    fields: list = field(default_factory=list)
    dirty: bool = False


def classify(text):
    """Строка файла → Line. То же правило, что в run_batch обёртки: активная строка с пятью полями —
    источник; «#» + пять полей с именем — выключенный источник; остальное под «#» — комментарий
    (первое поле «Имя» — заголовок); активная строка без пяти полей — неразобранная."""
    stripped = text.strip(' \t\r')
    if not stripped:
        return Line('blank', text)
    if stripped.startswith('#'):
        return _classify_disabled(stripped, text)
    fields = [f.strip(' \t\r') for f in text.split('|')]
    if len(fields) == FIELDS:
        return Line('source', text, fields=fields)
    return Line('broken', text)


def _classify_disabled(stripped, text):
    """Строка под «#»: пять полей с именем — выключенный источник; «Имя» в первом поле — заголовок;
    иначе — комментарий."""
    fields = [f.strip(' \t\r') for f in stripped.lstrip('#').split('|')]
    if len(fields) != FIELDS or not fields[0]:
        return Line('comment', text)
    if fields[0].lower() == 'имя':
        return Line('header', text)
    return Line('source', text, active=False, fields=fields)


class SourceManager:
    """Интерактивный менеджер ссылок (source_links.txt).
    Контракт с .sh: run → SystemExit(0), exit/прерывание → SystemExit(1)."""

    def __init__(self, app=None):
        """app — объект ядра (путь --manage из yadpylesos.py); менеджеру не нужен, оставлен для совместимости вызова."""
        self.app = app
        self.specs = load_opts_spec(os.environ.get('BATCH_OPTS_SPEC', ''))
        # Хвостовой «/» у корня убирается: сравнение путей «равен или внутри корня» иначе не срабатывает
        self.roots = [r.rstrip('/') for r in os.environ.get('MANAGER_MOUNTED_ROOTS', '').split(':') if r.strip('/')]
        self._bodies: list[str] = []
        self._eol = '\n'
        self._trailing = True
        readline.parse_and_bind('tab: complete')

    def run_cli(self):
        """Главный цикл: список → действие → сохранение; run и exit завершают процесс."""
        path = SOURCES_FILE
        self._ensure_file(path)
        lines = self._load(path)
        try:
            while True:
                self._print_sources(lines)
                print("\nДействия: run, edit, add, del, toggle, exit")
                readline.set_completer(self._command_completer)
                readline.set_completer_delims('\t\n')
                self._execute(input("Выберите действие: ").lower().strip(), lines, path)
        except (KeyboardInterrupt, EOFError):
            self._interrupt(lines, path)

    def _execute(self, action, lines, path):
        """Одно действие. run и exit — через проверку и сохранение; прочие меняют список и сохраняют файл."""
        if action in ('exit', 'выход'):
            self._finish(lines, path, 'Изменения сохранены. Выход без запуска.', 1)
            return
        if action in ('run', 'запустить'):
            self._finish(lines, path, 'Запуск пакетной обработки...', 0)
            return
        handlers = {'add': self._add, 'добавить': self._add, 'del': self._del, 'удалить': self._del, 'delete': self._del,
                    'toggle': self._toggle, 'переключить': self._toggle, 'edit': self._edit, 'редактировать': self._edit}
        handler = handlers.get(action)
        if handler is None:
            print("Неизвестная команда.")
            return
        handler(lines)
        self._save(lines, path)

    def _finish(self, lines, path, message, code):
        """run/exit: ошибки в списке — отказ; иначе сохранение и выход с кодом контракта."""
        if self._errors(lines):
            print(f"{YELLOW}[ВНИМАНИЕ] В списке есть ошибки формата (строки перечислены под списком). Сначала исправьте их — "
                  f"либо выйдите через Ctrl+C: изменения сохранятся, пакет не запустится.{NC}")
            return
        if self._save(lines, path):
            print(message)
            raise SystemExit(code)

    def _interrupt(self, lines, path):
        """Ctrl+C или Ctrl+D: изменения сохраняются, обёртке — код 1."""
        state = 'Изменения сохранены.' if self._save(lines, path) else 'Изменения НЕ сохранены — файл остался прежним.'
        print(f"\n{YELLOW}[ВНИМАНИЕ]{NC} Прервано пользователем. {state} Выход.")
        raise SystemExit(1)

    # --- Файл ---

    def _load(self, path):
        """Читает файл построчно. Окончание строк и наличие перевода в конце запоминаются, чтобы
        записать файл в том же виде; файл меняется только там, где были правки."""
        try:
            with open(path, encoding='utf-8', errors='surrogateescape', newline='') as f:
                text = f.read()
        except OSError as e:
            print(f"{RED}[КРИТИЧНО] Ошибка чтения source_links.txt: {e}{NC}")
            raise SystemExit(1)
        if not text:
            self._bodies, self._trailing = [], False
            return []
        first_end = text.find('\n')
        self._eol = '\r\n' if first_end > 0 and text[first_end - 1] == '\r' else '\n'
        self._trailing = text.endswith('\n')
        raw = text.split('\n')
        if self._trailing:
            raw.pop()
        self._bodies = [r[:-1] if r.endswith('\r') else r for r in raw]
        return [classify(body) for body in self._bodies]

    def _save(self, lines, path):
        """Пишет файл, только если текст изменился. False — записать не удалось, файл оставлен прежним."""
        bodies = self._render(lines)
        if bodies == self._bodies:
            return True
        text = self._eol.join(bodies) + (self._eol if self._trailing else '')
        try:
            with open(path, 'w', encoding='utf-8', errors='surrogateescape', newline='') as f:
                f.write(text)
        except OSError as e:
            print(f"{RED}[КРИТИЧНО] Ошибка сохранения source_links.txt: {e}{NC}")
            return False
        self._bodies = bodies
        return True

    @staticmethod
    def _render(lines):
        """Текст строк файла: изменённые собираются из полей, прочие — дословно."""
        out = []
        for ln in lines:
            body = ln.text
            if ln.dirty and ln.kind == 'source':
                fields = list(ln.fields)
                fields[3] = fields[3] or '0'
                body = ' | '.join(fields)
                if not ln.active:
                    body = '# ' + body
            out.append(body)
        return out

    def _ensure_file(self, path):
        if os.path.exists(path):
            return
        try:
            with open(path, 'w', encoding='utf-8') as f:
                f.write(HEADER + '\n')
        except OSError as e:
            print(f"{RED}[КРИТИЧНО] Не удалось создать файл source_links.txt: {e}{NC}")
            raise SystemExit(1)

    # --- Список ---

    def _print_sources(self, lines):
        """Список источников и неразобранных строк; № = номер строки в файле. Заголовок, комментарии и пустые
        строки не показываются — над списком одна строка, сколько их; под списком — ошибки активных строк."""
        cols = shutil.get_terminal_size().columns
        print(f"\n=== Текущий список ссылок (№ = номер строки в {os.path.basename(SOURCES_FILE)}) ===")
        if self.roots:
            print(f"Видны корни хоста: {', '.join(self.roots)} (MANAGER_HOST_ROOTS в .env)")
        hidden = self._hidden(lines)
        if hidden:
            print(f"Не показаны: {hidden}")
        width = len(str(len(lines)))
        for num, ln in enumerate(lines, 1):
            if ln.kind in ('source', 'broken'):
                print(textwrap.fill(self._format(ln, num, width), width=cols, subsequent_indent=' ' * (width + 3)))
        if not any(ln.kind == 'source' for ln in lines):
            print("Источников нет. Используйте 'add' для добавления.")
        for num, err in self._errors(lines):
            print(f"{RED}[ОШИБКА] Строка {num}: {err}{NC}")

    @staticmethod
    def _hidden(lines):
        """Строка о скрытых строках файла: «заголовок, 2 комментария, 2 пустые строки»; пусто — скрытых нет."""
        kinds = (('header', 'заголовок', 'заголовка', 'заголовков'),
                 ('comment', 'комментарий', 'комментария', 'комментариев'),
                 ('blank', 'пустая строка', 'пустые строки', 'пустых строк'))
        counts = {kind: sum(1 for ln in lines if ln.kind == kind) for kind in ('header', 'comment', 'blank')}
        return ', '.join(plural(counts[kind], one, few, many) for kind, one, few, many in kinds if counts[kind])

    @staticmethod
    def _format(ln, num, width):
        """Одна строка списка: источник — со статусом, неразобранная — с «!»."""
        if ln.kind == 'broken':
            return f"{RED}[{num:>{width}}] [!] {ln.text}{NC}"
        mark = '✓' if ln.active else '✗'
        return f"[{num:>{width}}] [{mark}] " + ' | '.join(ln.fields[:3] + ln.fields[4:])

    def _errors(self, lines):
        """Ошибки активных строк: (номер строки в файле, текст). Выключенные строки пакет не читает — не проверяются."""
        found = []
        for num, ln in enumerate(lines, 1):
            if ln.kind == 'broken':
                found.append((num, f'полей не {FIELDS} — в поле есть «|»? Исправьте (edit {num}), '
                                   f'выключите (toggle {num}) или удалите (del {num}).'))
            elif ln.kind == 'source' and ln.active:
                found += [(num, err) for err in self._validate(ln)[0]]
        return found

    # --- Проверка строки ---

    def _validate(self, ln):
        """Источник по правилам обёртки → (ошибки, предупреждения)."""
        errors, warnings = [], []
        name, link, dest, total, opts = ln.fields
        if not name:
            errors.append('Имя контейнера не может быть пустым.')
        elif not re.fullmatch(NAME_RE, name):
            errors.append(f'Имя «{name}» не подходит для контейнера Docker: {NAME_HINT}.')
        if not link_is_valid(link):
            errors.append('Ссылка должна начинаться с http://, https://, содержать t.me/<канал> или быть direct_links.')
        if not dest.startswith('/'):
            errors.append('Путь должен быть абсолютным (начинаться с /).')
        else:
            warnings += self._dest_warnings(dest)
        if total and not re.fullmatch(r'\d+', total):
            errors.append(f'«Файлов» — целое число от 0, пусто = 0 (сейчас «{total}»).')
        opts_errors, opts_warnings = self._check_opts(opts)
        return errors + opts_errors, warnings + opts_warnings

    def _dest_warnings(self, dest):
        """Папка вне видимых корней и отсутствующая папка под корнем — предупреждения, не ошибки:
        менеджер не запускает проверку «существует или отказ» за пакет."""
        dest = re.sub(r'/{2,}', '/', dest).rstrip('/') or '/'
        root = next((r for r in self.roots if dest == r or dest.startswith(r + '/')), None)
        if root is None:
            return [f'Папка «{dest}» вне корней, видимых менеджеру: существование не проверяется '
                    f'(добавьте корень в MANAGER_HOST_ROOTS в .env).'] if self.roots else []
        if not os.path.isdir(dest):
            return [f'Папки «{dest}» на хосте нет — пакет строку пропустит. Создайте её или исправьте путь.']
        return []

    def _check_opts(self, opts):
        """Поле «Опции» по таблице BATCH_OPTS_SPEC → (ошибки, предупреждения)."""
        try:
            words = split_options(opts)
        except ValueError:
            return [f'Незакрытая кавычка в опциях: {opts}.'], []
        errors, warnings = [], []
        for word in words:
            err, warn = self._check_opt(word)
            if err:
                errors.append(err)
            if warn:
                warnings.append(warn)
        return errors, warnings

    def _check_opt(self, word):
        """Одно слово поля «Опции» → (ошибка, предупреждение)."""
        if re.fullmatch(r'\d+', word):
            return f'«{word}» в поле «Опции» — количество файлов задаётся полем «Файлов».', None
        spec, value = self._lookup(word)
        if spec is None:
            return (f'Неизвестная опция: {word}', None) if self.specs else (None, None)
        return self._spec_error(spec, value, word), self._spec_warning(spec, word)

    @staticmethod
    def _spec_error(spec, value, word):
        if spec.kind == 'cmd':
            return f'{word} — глобальная команда: ./yadpylesos {word}; в строке source_links.txt не используется.'
        if spec.kind == 'int' and not int_in_range(value, spec.param):
            return f'{word.split("=")[0]}: ожидалось целое {range_text(spec.param)}, получено «{value}».'
        return None

    @staticmethod
    def _spec_warning(spec, word):
        if spec.kind == 'text' and spec.param == 'manual':
            return f'«{word}» в пакете не выполняется (проверка MD5 идёт с терминалом) — строка будет пропущена, запустите вручную.'
        return None

    def _lookup(self, word):
        """Слово против таблицы → (строка таблицы, значение); (None, '') — опция не найдена.
        Флаги и команды совпадают целиком, опции со значением — по префиксу «имя=»."""
        for spec in self.specs:
            for name in spec.names:
                if spec.kind in ('flag', 'cmd'):
                    if word == name:
                        return spec, ''
                elif word.startswith(name + '='):
                    return spec, word[len(name) + 1:]
        return None, ''

    # --- Tab по путям хоста ---

    def _path_completer(self, text, state):
        """Tab по путям хоста: слово = весь путь (разделители — только табуляция и перевод строки).
        На «/» — только имена видимых корней; скрытые имена — лишь когда ввод начинается с точки."""
        if not text.startswith('/'):
            return None
        full = self._candidates(text)
        return full[state] if state < len(full) else None

    def _candidates(self, text):
        """Варианты дополнения для введённого пути: имя без учёта регистра начинается с ввода,
        у каталогов — завершающий «/»; скрытые имена — лишь когда ввод начинается с точки."""
        head, tail = os.path.split(text)
        names = self._listdir(head)
        if not tail.startswith('.'):
            names = [n for n in names if not n.startswith('.')]
        matches = sorted((n for n in names if n.lower().startswith(tail.lower())), key=str.lower)
        return [self._with_slash(head, n) for n in matches]

    @staticmethod
    def _with_slash(head, name):
        """Путь варианта; каталогу добавляется «/»."""
        path = os.path.join(head, name)
        return path.rstrip('/') + '/' if name.endswith('/') or os.path.isdir(path) else path

    def _listdir(self, path):
        """Запись в path — только под смонтированными корнями; в «/» и на пути к корню — только следующие
        компоненты корней (корень «/share/Фото» достижим по Tab от «/»); прочее — пусто."""
        try:
            if any(path == r or path.startswith(r + '/') for r in self.roots):
                return [n for n in os.listdir(path) if os.path.exists(os.path.join(path, n))]
            return self._toward_roots(path)
        except OSError:
            return []

    def _toward_roots(self, path):
        """Компоненты корней после path: для «/share/Ф» — «Фото/», для «/» — первые компоненты корней."""
        rel = path.strip('/')
        prefix = rel + '/' if rel else ''
        names = {r[len(prefix):].split('/')[0] for r in (x.strip('/') for x in self.roots) if r.startswith(prefix)}
        return sorted(n + '/' for n in names if n)

    def _ask_dest(self, default):
        """Вопрос о папке с Tab-подсказкой по путям хоста."""
        readline.set_completer(self._path_completer)
        readline.set_completer_delims('\t\n')
        try:
            shown = f" [{default}]" if default else ''
            return input(f"Папка назначения (путь от корня /, Tab — подсказка){shown}: ").strip() or default
        finally:
            readline.set_completer(None)

    @staticmethod
    def _command_completer(text, state):
        matches = [c for c in ACTIONS if c.startswith(text.lower())]
        return matches[state] if state < len(matches) else None

    # --- Действия ---

    def _add(self, lines):
        print("--- Добавление ссылки ---")
        name = input("Имя контейнера: ").strip()
        link = input("Ссылка на источник: ").strip()
        dest = self._ask_dest('')
        total = input("Кол-во файлов (или 0): ").strip()
        opts = input("Опции (напр. -v --threads=4): ").strip()
        ln = Line('source', '', True, [name, link, dest, total, opts], dirty=True)
        if not self._accept(ln, 'Строка не добавлена.'):
            return
        lines.append(ln)
        print("[УСПЕХ] Добавлено.")

    def _edit(self, lines):
        num = self._ask_num("Номер строки для редактирования: ")
        if num is None:
            return
        ln = self._pick(lines, num, ('source', 'broken'))
        if ln is None:
            return
        if ln.kind == 'broken':
            self._repair(lines, num, ln)
            return
        print(f"--- Редактирование строки {num} (Enter = оставить как есть) ---")
        name, link, dest, total, opts = ln.fields
        new = Line('source', ln.text, ln.active, [
            input(f"Имя [{name}]: ").strip() or name,
            input(f"Ссылка [{link}]: ").strip() or link,
            self._ask_dest(dest),
            input(f"Файлов [{total}]: ").strip() or total,
            input(f"Опции [{opts}]: ").strip() or opts], dirty=True)
        if new.fields == ln.fields:
            print("Изменений нет.")
            return
        if not self._accept(new, 'Изменения отклонены — строка осталась прежней.'):
            return
        lines[num - 1] = new
        print("[УСПЕХ] Обновлено.")

    def _repair(self, lines, num, ln):
        """Неразобранная строка правится целиком — до состояния источника."""
        new = input(f"Строка {num} не разобрана (полей не {FIELDS}) — введите её целиком [{ln.text}]: ").strip()
        if not new:
            return
        fixed = classify(new)
        if fixed.kind != 'source':
            print(f"{RED}[ОШИБКА] Строка всё ещё не разбирается в {FIELDS} полей — правка не принята.{NC}")
            return
        fixed.dirty = True
        if not self._accept(fixed, 'Правка не принята.'):
            return
        lines[num - 1] = fixed
        print("[УСПЕХ] Обновлено.")

    def _accept(self, ln, rejected):
        """Введённая строка проходит проверку целиком: ошибки и предупреждения печатаются,
        при любой ошибке строка не меняется (все поля или ничего)."""
        if any('|' in f for f in ln.fields):
            print(f"{RED}[ОШИБКА] Символ '|' запрещён в полях (разделитель формата списка).{NC}")
            print(f"{RED}[ОШИБКА] {rejected}{NC}")
            return False
        errors, warnings = self._validate(ln)
        for msg in warnings:
            print(f"{YELLOW}[ВНИМАНИЕ] {msg}{NC}")
        for msg in errors:
            print(f"{RED}[ОШИБКА] {msg}{NC}")
        if errors:
            print(f"{RED}[ОШИБКА] {rejected}{NC}")
            return False
        return True

    def _del(self, lines):
        num = self._ask_num("Номер строки для удаления: ")
        if num is None:
            return
        # Заголовок и комментарии в списке не показываются и по номеру не берутся — их правят в редакторе файла
        if self._pick(lines, num, ('source', 'broken')) is None:
            return
        del lines[num - 1]
        print("[УСПЕХ] Удалено.")

    def _toggle(self, lines):
        num = self._ask_num("Номер строки для переключения: ")
        if num is None:
            return
        ln = self._pick(lines, num, ('source', 'broken'))
        if ln is None:
            return
        if ln.kind == 'broken':
            lines[num - 1] = Line('comment', '# ' + ln.text, dirty=True)
            print("[УСПЕХ] Строка закомментирована.")
            return
        ln.active = not ln.active
        ln.dirty = True
        print("[УСПЕХ] Включено." if ln.active else "[УСПЕХ] Выключено (в пакете не читается).")

    @staticmethod
    def _ask_num(prompt):
        try:
            return int(input(prompt))
        except ValueError:
            print(f"{RED}[ОШИБКА] Введите число.{NC}")
            return None

    @staticmethod
    def _pick(lines, num, kinds):
        """Строка по номеру: вне файла или не того вида — сообщение и None."""
        if not 1 <= num <= len(lines):
            print(f"{RED}[ОШИБКА] Неверный номер: в файле {len(lines)} строк(и).{NC}")
            return None
        ln = lines[num - 1]
        if ln.kind not in kinds:
            what = {'blank': 'пустая', 'header': 'заголовок списка', 'comment': 'комментарий'}.get(ln.kind, 'не источник')
            print(f"{RED}[ОШИБКА] Строка {num} — {what}, не источник.{NC}")
            return None
        return ln


if __name__ == '__main__':
    SourceManager().run_cli()
