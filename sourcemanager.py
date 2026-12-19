import csv
import os
import readline
import shlex
import shutil
import textwrap

from yadpylesos import Colors


class SourceManager:
    """Интерактивный менеджер ссылок (source_links.txt).
    Контракт с .sh: run → SystemExit(0), exit/прерывание → SystemExit(1)."""

    def __init__(self, app):
        self.app = app

    def run_cli(self):
        """Главный цикл менеджера (бывший manage_sources_cli)"""
        sources_file = '/config/source_links.txt'
        self._ensure_sources_file(sources_file)
        sources = self._load_sources(sources_file)
        try:
            while True:
                self._print_sources(sources)
                print("\nДействия: run, edit, add, del, toggle, exit")
                self._enable_command_completion()
                action = input("Выберите действие: ").lower().strip()
                self._execute_manage_action(action, sources, sources_file)
        except KeyboardInterrupt:
            self._save_sources(sources, sources_file)
            print("\n[ВНИМАНИЕ] Прервано пользователем. Изменения сохранены. Выход.")
            raise SystemExit(1)

    def _path_completer(self, text, state):
        if not text.startswith('/'): text = './' + text
        import glob
        matches = glob.glob(text + '*')
        matches = [m + '/' if os.path.isdir(m) else m for m in matches]
        if state < len(matches): return matches[state]
        return None

    def _enable_tab_completion(self):
        readline.set_completer(self._path_completer)
        readline.parse_and_bind('tab: complete')

    def _disable_tab_completion(self):
        readline.set_completer(None)

    def _command_completer(self, text, state):
        cli_commands = ['run', 'edit', 'add', 'del', 'toggle', 'exit', 'запустить', 'редактировать', 'добавить', 'удалить', 'переключить', 'выход']
        matches = [c for c in cli_commands if c.startswith(text.lower())]
        if state < len(matches): return matches[state]
        return None

    def _enable_command_completion(self):
        readline.set_completer(self._command_completer)
        readline.parse_and_bind('tab: complete')

    def _print_sources(self, sources):
        cols = shutil.get_terminal_size().columns
        print("\n=== Текущий список ссылок ===")
        if not sources:
            print("Список пуст. Используйте 'add' для добавления.")
            return
        for i, s in enumerate(sources):
            status = "✓" if s['active'] else "✗"
            line = f"[{i+1}] [{status}] {s['name']} | {s['link']} | {s['dest']} | {s['opts']}"
            print(textwrap.fill(line, width=cols, subsequent_indent="    "))

    def _add_source_cli(self, sources):
        print("--- Добавление ссылки ---")
        name = input("Имя контейнера: ").strip()
        link = input("Ссылка на источник: ").strip()
        self._enable_tab_completion()
        dest = input("Папка назначения (нажмите Tab для подсказок): ").strip()
        self._disable_tab_completion()
        total = input("Кол-во файлов (или 0): ").strip() or "0"
        opts = input("Опции (напр. -v --threads=4): ").strip()
        if not name:
            print("[ОШИБКА] Имя контейнера не может быть пустым.")
            return
        if '|' in name or '|' in link or '|' in dest:
            print("[ОШИБКА] Символ '|' запрещён в полях (разделитель формата списка).")
            return
        if not (link.startswith(('http://', 'https://')) or 't.me/' in link):
            print("[ОШИБКА] Ссылка должна начинаться с http://, https:// или содержать t.me/<канал>")
            return
        if not dest.startswith('/'):
            print("[ОШИБКА] Путь должен быть абсолютным (начинаться с /).")
            return
        sources.append({'active': True, 'name': name, 'link': link, 'dest': dest, 'total': total, 'opts': opts})
        print("[УСПЕХ] Добавлено.")

    def _del_source_cli(self, sources):
        try:
            idx = int(input("Номер строки для удаления: ")) - 1
            if 0 <= idx < len(sources):
                sources.pop(idx)
                print("[УСПЕХ] Удалено.")
            else: print("[ОШИБКА] Неверный номер.")
        except ValueError: print("[ОШИБКА] Введите число.")

    def _toggle_source_cli(self, sources):
        try:
            idx = int(input("Номер строки для переключения: ")) - 1
            if 0 <= idx < len(sources):
                sources[idx]['active'] = not sources[idx]['active']
                print("[УСПЕХ] Переключено.")
            else: print("[ОШИБКА] Неверный номер.")
        except ValueError: print("[ОШИБКА] Введите число.")

    def _apply_edits_to_source(self, s):
        print("--- Редактирование (Enter = оставить как есть) ---")
        s['name'] = input(f"Имя [{s['name']}]: ").strip() or s['name']
        new_link = input(f"Ссылка [{s['link']}]: ").strip() or s['link']
        if not (new_link.startswith(('http://', 'https://')) or 't.me/' in new_link):
            print("[ОШИБКА] Ссылка должна начинаться с http://, https:// или содержать t.me/<канал>. Изменения отклонены.")
        else:
            s['link'] = new_link
        self._enable_tab_completion()
        new_dest = input(f"Папка [{s['dest']}]: ").strip() or s['dest']
        self._disable_tab_completion()
        if not new_dest.startswith('/'):
            print("[ОШИБКА] Путь должен быть абсолютным. Изменения отклонены.")
        else:
            s['dest'] = new_dest
        s['total'] = input(f"Файлов [{s['total']}]: ").strip() or s['total']
        s['opts'] = input(f"Опции [{s['opts']}]: ").strip() or s['opts']
        print("[УСПЕХ] Обновлено.")

    def _edit_source_cli(self, sources):
        try:
            idx = int(input("Номер строки для редактирования: ")) - 1
        except ValueError:
            print("[ОШИБКА] Введите число.")
            return
        if not (0 <= idx < len(sources)):
            print("[ОШИБКА] Неверный номер.")
            return
        self._apply_edits_to_source(sources[idx])

    def _validate_sources_format(self, sources):
        has_errors = False
        valid_flags = ['-v', '--verbose', '--refresh-cache', '--build-queue', '--vpn', '--force-vpn',
                       '--auth-disable', '--homeostasis-off', '--simulate-ban', '--ssl-off', '--notify-tg', '--force']
        valid_prefixes = ['--threads=', '--multithread-size=', '--quantity-files=', '--md5=', '--move-extra=',
                          '--trace-status', '--trace-mem']
        for i, s in enumerate(sources):
            err_msg = self._validate_single_source(s, valid_flags, valid_prefixes)
            if err_msg:
                print(f"{Colors.RED}[ОШИБКА] Строка {i+1}: {err_msg}{Colors.NC}")
                has_errors = True
        return has_errors

    def _validate_single_source(self, s, valid_flags, valid_prefixes):
        if not s['name']: return "Имя контейнера не может быть пустым."
        if not (s['link'].startswith(('http://', 'https://')) or 't.me/' in s['link']): return "Ссылка должна начинаться с http://, https:// или содержать t.me/<канал>."
        if not s['dest'].startswith('/'): return "Путь должен быть абсолютным (начинаться с /)."
        try:
            tokens = shlex.split(s['opts'])
            for token in tokens:
                if token in valid_flags: continue
                if any(token.startswith(p) for p in valid_prefixes): continue
                return f"Неизвестная или некорректная опция: {token}"
        except ValueError:
            return "Синтаксическая ошибка в опциях (проверьте кавычки)."
        return ""

    def _ensure_sources_file(self, sources_file):
        if os.path.exists(sources_file):
            return
        try:
            with open(sources_file, 'w', encoding='utf-8') as f:
                f.write("# Имя | Ссылка | Папка | Файлов | Опции\n")
        except OSError as e:
            print(f"{Colors.RED}[КРИТИЧНО] Не удалось создать файл source_links.txt: {e}{Colors.NC}")
            raise SystemExit(1)

    def _load_sources(self, sources_file):
        sources = []
        try:
            with open(sources_file, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if not line: continue
                    is_active = not line.startswith('#')
                    clean_line = line.lstrip('#').strip()
                    parts = next(csv.reader([clean_line], delimiter='|'))
                    parts = [p.strip() for p in parts]
                    if not parts or parts[0].lower() == 'имя': continue
                    while len(parts) < 5: parts.append('')
                    sources.append({
                        'active': is_active, 'name': parts[0], 'link': parts[1], 'dest': parts[2],
                        'total': parts[3], 'opts': parts[4]
                    })
        except OSError as e:
            print(f"{Colors.RED}[КРИТИЧНО] Ошибка чтения source_links.txt: {e}{Colors.NC}")
        return sources

    def _save_sources(self, sources, sources_file):
        try:
            with open(sources_file, 'w', encoding='utf-8') as f:
                f.write("# Имя | Ссылка | Папка | Файлов | Опции\n")
                for s in sources:
                    total = s['total'] if s['total'] else '0'
                    line = f"{s['name']} | {s['link']} | {s['dest']} | {total} | {s['opts']}"
                    if not s['active']: line = f"# {line}"
                    f.write(line + "\n")
        except OSError as e:
            print(f"{Colors.RED}[КРИТИЧНО] Ошибка сохранения source_links.txt: {e}{Colors.NC}")

    def _execute_manage_action(self, action, sources, sources_file):
        if action in ('exit', 'выход'):
            if self._validate_sources_format(sources):
                print("[ВНИМАНИЕ] В списке есть ошибки формата. Сначала исправьте их.")
                return
            self._save_sources(sources, sources_file)
            print("Изменения сохранены. Выход без запуска.")
            raise SystemExit(1)
        if action in ('run', 'запустить'):
            if self._validate_sources_format(sources):
                print("[ВНИМАНИЕ] В списке есть ошибки формата. Сначала исправьте их.")
                return
            self._save_sources(sources, sources_file)
            print("Запуск пакетной обработки...")
            raise SystemExit(0)
        if action in ('add', 'добавить'):
            self._add_source_cli(sources)
        elif action in ('del', 'удалить', 'delete'):
            self._del_source_cli(sources)
        elif action in ('toggle', 'переключить'):
            self._toggle_source_cli(sources)
        elif action in ('edit', 'редактировать'):
            self._edit_source_cli(sources)
        else:
            print("Неизвестная команда.")
            return
        self._save_sources(sources, sources_file)
