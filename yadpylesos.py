# ==========================================
# Проект: Я.Д-Пылесос / YA.D-Pylesos
# Скрипт: yadpylesos.py (ядро-оркестратор)
# Версия: 15.6
# ==========================================

import argparse
import concurrent.futures
import errno
import glob
import hashlib
import http.cookiejar
import json
import logging
import math
import os
import random
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import unicodedata
from collections import deque
from datetime import datetime
from logging.handlers import RotatingFileHandler

import requests
import yaml

# Двойной импорт: контейнер запускает этот файл как скрипт (python3 /app/yadpylesos.py), то есть
# модуль называется __main__. Когда провайдер делает `from yadpylesos import ...`, Python не находит
# модуль с таким именем и исполняет файл ещё раз: второй CONFIG, вторые классы (isinstance по ним
# ломается), лишнее предупреждение о config.yaml в журнале. Имя yadpylesos указывает на уже
# исполненный модуль — повторного исполнения нет. При обычном import yadpylesos строка молчит.
if __name__ == '__main__':
    sys.modules['yadpylesos'] = sys.modules['__main__']


# --- ЗАГРУЗКА КОНФИГУРАЦИИ ---
# Логгер объявлен здесь, а не ниже по файлу: config.yaml читается на импорте,
# и предупреждение о нём пишется до настройки логгера.
logger = logging.getLogger("YaD-Pylesos")
# config.yaml не разобран: текст печатается сразу и хранится здесь,
# чтобы попасть в журнал сессии (конец _init_logging).
CONFIG_WARNING = ''

def _refuse_unknown_paths(paths, known):
    """§5: неизвестный ключ в секции paths — отказ на старте, а не молчаливое игнорирование.
    Раньше такая строка уходила в конфиг незаметно, а путь оставался стандартным: опечатка
    в имени ключа (db_di, download-dir) выглядела как «конфиг не работает»."""
    unknown = sorted(str(key) for key in paths if key not in known)
    if not unknown:
        return
    label = "неизвестный ключ" if len(unknown) == 1 else "неизвестные ключи"
    raise SystemExit(f"[КРИТИЧНО] config.yaml, секция paths: {label} — "
                     + ", ".join(f"'{key}'" for key in unknown)
                     + ". Допустимы: " + ", ".join(known)
                     + ". Исправьте config/config.yaml.")


def load_app_config():
    default_config = {'db_dir': '/db', 'report_dir': '/report', 'download_dir': '/download', 'auth_dir': '/auth', 'vpn_dir': '/vpn'}
    try:
        with open('/config/config.yaml', 'r', encoding='utf-8') as f:
            file_cfg = yaml.safe_load(f)
        if file_cfg is None:
            return default_config  # пустой файл — легитимно
        if not isinstance(file_cfg, dict):
            raise ValueError(f"ожидался словарь с секцией paths, получено: {file_cfg!r}")
        paths = file_cfg.get('paths', {})
        if not isinstance(paths, dict):
            raise ValueError(f"секция paths — не словарь: {paths!r}")
        _refuse_unknown_paths(paths, default_config)
        for key, value in paths.items():
            # Известный путь — только непустая строка: иначе сессия падала бы позже, на первом использовании пути
            if not (isinstance(value, str) and value.strip()):
                raise ValueError(f"путь {key} — не непустая строка: {value!r}")
        default_config.update(paths)
    except FileNotFoundError:
        pass  # свежая установка/модуль вне контейнера - легитимно
    except (OSError, yaml.YAMLError, ValueError, TypeError) as e:
        global CONFIG_WARNING
        # К-23: сломанный или нечитаемый конфиг не глотается молча — пути остаются дефолтные
        CONFIG_WARNING = f"[ВНИМАНИЕ] config.yaml не разобран ({' '.join(str(e).split())}); пути = дефолтные: {default_config}"
        if logger.hasHandlers():
            logger.warning(CONFIG_WARNING)  # логгер уже настроен (модуль импортирован в работающем процессе)
        else:
            print(CONFIG_WARNING, flush=True)  # журнал ещё не открыт — запись добавит _init_logging
    return default_config

def _int_env(name, default):
    raw = os.environ.get(name, str(default))
    try:
        return int(str(raw).strip().rstrip('kKmM'))
    except ValueError:
        raise SystemExit(f"[КРИТИЧНО] Переменная {name}='{raw}' не является числом. Проверьте .env.")

def _float_env(name, default):
    raw = os.environ.get(name, str(default))
    try:
        return float(str(raw).strip())
    except ValueError:
        raise SystemExit(f"[КРИТИЧНО] Переменная {name}='{raw}' не является числом. Проверьте .env.")

APP_CONFIG = load_app_config()

_log_size_str = str(os.environ.get('LOG_MAX_SIZE', '5m')).lower().strip()
_log_multiplier = 1024 * 1024 if _log_size_str.endswith('m') else 1024 if _log_size_str.endswith('k') else 1
try:
    _log_size_bytes = int(_log_size_str.rstrip('km')) * _log_multiplier
except ValueError:
    raise SystemExit(f"[КРИТИЧНО] LOG_MAX_SIZE='{_log_size_str}' — формат: число + суффикс m/k (примеры: 5m, 512k, 1048576). Проверьте .env.")

CONFIG = {
    "CACHE_SAVE_INTERVAL": _int_env('CACHE_SAVE_INTERVAL', 300),
    "STATUS_LOG_INTERVAL": _int_env('STATUS_LOG_INTERVAL', 300),
    "CHUNK_SIZE": _int_env('CHUNK_SIZE_MB', 10) * 1024 * 1024, "API_TIMEOUT": (10, 30), "CDN_TIMEOUT": (15, 60),
    "MAX_RETRIES": _int_env('MAX_RETRIES', 5), "DOWNLOAD_ATTEMPTS": _int_env('DOWNLOAD_ATTEMPTS', 2), "MAX_BAN_WAIT": _int_env('MAX_BAN_WAIT', 300), "INITIAL_BAN_WAIT": _int_env('INITIAL_BAN_WAIT', 30),
    "MAX_LOG_SIZE": _log_size_bytes,
    "MAX_LOG_FILES": _int_env('LOG_MAX_FILES', 5),
    "PART_EXT": ".part", "QUEUE_LIMIT": _int_env('QUEUE_LIMIT', 10000),
    "TRACE_INTERVAL": _int_env('TRACE_INTERVAL', 60),
    "VIDEO_DOWNLOAD_TIMEOUT": _int_env('VIDEO_DOWNLOAD_TIMEOUT', 300),
    "POT_START_TIMEOUT": _int_env('POT_START_TIMEOUT', 60),
    "MULTITHREAD_SIZE_MB": _int_env('MULTITHREAD_SIZE_MB', 100),
    "TELEMETRY_RETENTION_DAYS": _int_env('TELEMETRY_RETENTION_DAYS', 30),
    "TEMP_CPU_HIGH": _int_env('TEMP_CPU_HIGH', 75),
    "TEMP_CPU_LOW": _int_env('TEMP_CPU_LOW', 60),
    "LOAD_HIGH": _float_env('LOAD_HIGH', 4.0),
    "LOAD_LOW": _float_env('LOAD_LOW', 2.0),
    "IO_LATENCY_THRESHOLD_MS": _int_env('IO_LATENCY_THRESHOLD_MS', 2000),
    "LOG_RETENTION_DAYS": _int_env('LOG_RETENTION_DAYS', 14),
    "VIDEO_ENGINE_UPDATE_DAYS": _int_env('VIDEO_ENGINE_UPDATE_DAYS', 1),
    "CACHE_TTL_DAYS": _int_env('CACHE_TTL_DAYS', 7),
    "DB_STATS_LIMIT": _int_env('DB_STATS_LIMIT', 20),
    "TG_HISTORY_LIMIT": _int_env('TG_HISTORY_LIMIT', 0), "TG_MSG_PAUSE_SEC": _int_env('TG_MSG_PAUSE_SEC', 2),
    "ANTIBAN_429_SERIES": _int_env('ANTIBAN_429_SERIES', 5),
    "ANTIBAN_PAUSE_SEC": _int_env('ANTIBAN_PAUSE_SEC', 60),
    "ANTIBAN_PAUSES_LIMIT": _int_env('ANTIBAN_PAUSES_LIMIT', 3),
    "DIRECT_LINKS_FILE": os.environ.get('DIRECT_LINKS_FILE', '/config/direct_links.txt'),
    "GOOGLE_EXPORT_DOCS": str(os.environ.get('GOOGLE_EXPORT_DOCS', '1')).strip() not in ('0', 'off', 'false'),
}

DB_DIR = APP_CONFIG['db_dir']
REPORT_DIR = APP_CONFIG['report_dir']
DOWNLOAD_DIR = APP_CONFIG['download_dir']
AUTH_DIR = APP_CONFIG['auth_dir']
VPN_DIR = APP_CONFIG['vpn_dir']

IGNORE_FILES = [".ds_store", "thumbs.db", "desktop.ini"]

class DiskFullError(Exception):
    """Кастомное исключение для мягкой остановки при нехватке места на диске."""

class DownloadStatus:
    """Статусы файлов в очереди скачивания (State-Transition)"""
    PENDING = 'pending'
    DOWNLOADING = 'downloading'
    DOWNLOADED = 'downloaded'
    FAILED = 'failed'

class Colors:
    GREEN = '\033[0;32m'
    RED = '\033[0;31m'
    YELLOW = '\033[0;33m'
    CYAN = '\033[0;36m'
    NC = '\033[0m'

class ColorFormatter(logging.Formatter):
    def format(self, record):
        msg = super().format(record)
        if record.levelno >= logging.ERROR:
            return f"{Colors.RED}{msg}{Colors.NC}"
        elif record.levelno >= logging.WARNING:
            return f"{Colors.YELLOW}{msg}{Colors.NC}"
        elif record.levelno >= logging.INFO:
            if any(x in msg for x in ["[КЭШ", "[ПРОВЕРЯЕМ", "[ПРИМЕНЕН"]):
                return f"{Colors.CYAN}{msg}{Colors.NC}"
            return f"{Colors.GREEN}{msg}{Colors.NC}"
        return msg

PROFILES = {
    '1': {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36','Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8','Accept-Language': 'ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7','sec-ch-ua': '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"','sec-ch-ua-mobile': '?0','sec-ch-ua-platform': '"Windows"'},
    '2': {'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64; rv:125.0) Gecko/20100101 Firefox/125.0','Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8','Accept-Language': 'ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7'},
    '3': {'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15','Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8','Accept-Language': 'ru-RU,ru;q=0.9'}
}

_SECRET_RE = re.compile(r'(token|access_token|oauth_token|client_secret)=[^\s&]+')
# Секреты в другом синтаксисе: ключ Google API в URL запроса (key=…, от 20 символов — SQL-«key=?»
# не задевает) и токен бота в пути Telegram (/bot<токен>/…). Оба попадают в журнал текстом
# сетевых ошибок SDK и requests
_GD_KEY_RE = re.compile(r'\bkey=[A-Za-z0-9_-]{20,}')
_BOT_TOKEN_RE = re.compile(r'(?<=/bot)\d+:[A-Za-z0-9_-]{10,}')

def mask_secrets(text):
    """К-25б: маскировка секретов в любом тексте. Одно правило для журнала (SecretFilter)
    и для исходящих уведомлений Telegram (tgservice): наружу уходит то же, что пишется в журнал."""
    text = _SECRET_RE.sub(r'\1=[СЕКРЕТ]', text)
    text = _GD_KEY_RE.sub('key=[СЕКРЕТ]', text)
    return _BOT_TOKEN_RE.sub('[СЕКРЕТ]', text)

# №125.П8: единый предикат Яндекс-ссылки: disk.yandex.<любой домен> + yadi.sk + yandex.<домен>/i/
# (пользователь писал ссылку disk.yandex.ru; точечные подстроки ломаются на yadi.sk и иных TLD)
_YANDEX_LINK_RE = re.compile(r'(?:^|/)(?:disk\.yandex\.[a-z]+|yadi\.sk)(?:/|$)|yandex\.[a-z]+/i/')

class SecretFilter(logging.Filter):
    """К-25б: маскировка секретов в msg И в args ( %-форматирование)"""
    def filter(self, record):
        record.msg = mask_secrets(str(record.msg))
        if record.args:
            record.args = tuple(
                mask_secrets(a) if isinstance(a, str) else a
                for a in record.args)
        return True


_ANSI_RE = re.compile(r'\x1b\[[0-9;]*m')


class AnsiStripFilter(logging.Filter):
    """№125.П6: файловый лог — чистый текст; ESC-коды Colors.* вычищаются на выходе.
    Консоль не затрагивается (цвета остаются)."""
    def filter(self, record):
        record.msg = _ANSI_RE.sub('', str(record.msg))
        return True

class BaseCloudProvider:
    """Базовый абстрактный класс для облачных провайдеров"""
    def __init__(self, app):
        self.app = app

# ==========================================
# КЛАСС: DatabaseManager
# ==========================================
class DatabaseManager:
    def __init__(self, db_file):
        self.db_file = db_file
        self.conn: sqlite3.Connection | None = None
        self._in_quarantine = False

    def _execute(self, query, params=(), fetch=False, commit=False):
        try:
            c = self.conn.cursor()  # type: ignore[union-attr]
            c.execute(query, params)
            if fetch: return c.fetchall()
            if commit: self.conn.commit()  # type: ignore[union-attr]
        except sqlite3.OperationalError as e:
            err = str(e).lower()
            if "locked" in err or "busy" in err:
                logger.warning(f"[ВНИМАНИЕ] БД занята другим процессом (запрос отложен/проигран): {e}")
                return None
            if "readonly" in err:
                logger.error(f"[БД] Запись в базу недоступна (read-only). Проверьте права на {DB_DIR}: {e}")
                return None
            logger.error(f"[ОШИБКА БД] {e}. Запрос: {query} | Параметры: {params}")
            return None
        except sqlite3.DatabaseError as e:
            if isinstance(e, (sqlite3.IntegrityError, sqlite3.DataError)):
                logger.error(f"[ОШИБКА БД] Нарушение ограничений: {e}. Запрос: {query} | Параметры: {params}")
                return None
            logger.error(f"[КРИТИЧНО] БД повреждена на лету: {e}. Запрос: {query} | Параметры: {params}")
            self._quarantine_db()

    def _quarantine_db(self):
        """Карантин повреждённой БД. К-28: гвард от рекурсии (init внутри карантина)"""
        if self._in_quarantine:
            logger.error("[АПОПТОЗ] Повторный сбой при пересоздании БД. Завершение без повторного карантина.")
            raise SystemExit(1)
        self._in_quarantine = True
        try:
            os.makedirs(os.path.join(DB_DIR, 'quarantine'), exist_ok=True)
            stamp = datetime.now().astimezone().strftime('%Y%m%d_%H%M%S')
            base = os.path.basename(self.db_file)
            for suffix in ('', '-wal', '-shm'):
                src = self.db_file + suffix
                if os.path.exists(src):
                    os.replace(src, os.path.join(DB_DIR, 'quarantine', f"{base}{suffix}.corrupt_{stamp}"))
            logger.warning(f"[ВНИМАНИЕ] БД перемещена в карантин: quarantine/{base}.corrupt_{stamp}")
            self.init_db()
            logger.info("[УСПЕХ] БД пересоздана (пустая). Завершение работы.")
            raise SystemExit(1)
        except OSError as ex:
            logger.error(f"[АПОПТОЗ] Не удалось поместить БД в карантин: {ex}")
            raise SystemExit(1)

    def _create_schema(self, c):
        """№125-R1: DDL-скелет (все CREATE/ALTER в одном месте; init_db — только connect/PRAGMA)."""
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("CREATE TABLE IF NOT EXISTS local_files (path TEXT PRIMARY KEY, size INTEGER, md5_local TEXT, seen_on_yandex INTEGER DEFAULT 0, mtime INTEGER DEFAULT 0, scanned INTEGER DEFAULT 0)")
        c.execute("CREATE TABLE IF NOT EXISTS download_queue (api_path TEXT PRIMARY KEY, local_path TEXT, yandex_size INTEGER, status TEXT, attempts INTEGER DEFAULT 0, last_tried INTEGER DEFAULT 0)")
        # №105: миграция существующей БД — добавить историю попыток failed-записей
        _q_cols = [r[1] for r in c.execute("PRAGMA table_info(download_queue)")]
        if "attempts" not in _q_cols: c.execute("ALTER TABLE download_queue ADD COLUMN attempts INTEGER DEFAULT 0")
        if "last_tried" not in _q_cols: c.execute("ALTER TABLE download_queue ADD COLUMN last_tried INTEGER DEFAULT 0")
        c.execute("CREATE INDEX IF NOT EXISTS idx_local_path ON local_files(path)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_queue_status ON download_queue(status)")
        c.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS yandex_tree (public_key TEXT, path TEXT, revision TEXT, items TEXT, host_dest TEXT, cached_at INTEGER, PRIMARY KEY (public_key, path))")
        c.execute("CREATE INDEX IF NOT EXISTS idx_tree_path ON yandex_tree(path)")
        c.execute("CREATE TABLE IF NOT EXISTS google_tree ("
                  "public_key TEXT, gpath TEXT, gid TEXT, name TEXT, size INTEGER, "
                  "md5 TEXT, mime TEXT, is_folder INTEGER, cached_at INTEGER, "
                  "PRIMARY KEY (public_key, gpath))")
        c.execute("CREATE TABLE IF NOT EXISTS mail_tree ("
                  "public_key TEXT, mpath TEXT, item_id TEXT, name TEXT, size INTEGER, "
                  "md5 TEXT, is_folder INTEGER, cached_at INTEGER, "
                  "PRIMARY KEY (public_key, mpath))")
        c.execute("DROP TABLE IF EXISTS tg_history")

    def _compact_wal_if_large(self, c):
        """№125-R1: слияние WAL >100 МБ (редкий случай, отдельной проверкой)."""
        wal_file = self.db_file + "-wal"
        if os.path.exists(wal_file) and os.path.getsize(wal_file) > 100 * 1024 * 1024:
            logger.warning("[ВНИМАНИЕ] Обнаружен большой WAL-файл. Слияние...")
            c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            logger.info("[УСПЕХ] WAL слит.")

    def init_db(self, read_only=False):
        """Скелет БД: базовые таблицы + деревья провайдеров (модель «без миграций»)."""
        try:
            if read_only:
                self.conn = sqlite3.connect(f"file:{self.db_file}?mode=ro", uri=True)
            else:
                self.conn = sqlite3.connect(self.db_file, check_same_thread=False)

            c = self.conn.cursor()
            c.execute("PRAGMA busy_timeout = 30000")

            if not read_only:
                self._create_schema(c)
                self._compact_wal_if_large(c)
                self.conn.commit()
        except sqlite3.OperationalError as e:
            if "locked" in str(e) or "busy" in str(e):
                print(f"{Colors.RED}[КРИТИЧНО] БД занята другим процессом yadpylesos.{Colors.NC}")
                raise SystemExit(1)
            else:
                print(f"{Colors.RED}[КРИТИЧНО] Ошибка БД: {e}{Colors.NC}")
                raise SystemExit(1)
        except sqlite3.DatabaseError as e:
            logger.error(f"[КРИТИЧНО] БД повреждена: {e}")
            self._quarantine_db()

    def upsert_local_file(self, path, size, md5_local=None, seen=0, mtime=0):
        self._execute(
            "INSERT INTO local_files (path, size, md5_local, seen_on_yandex, mtime, scanned) VALUES (?, ?, ?, ?, ?, 1) "
            "ON CONFLICT(path) DO UPDATE SET size=excluded.size, md5_local=COALESCE(excluded.md5_local, md5_local), seen_on_yandex=excluded.seen_on_yandex, mtime=excluded.mtime, scanned=1",
            (path, size, md5_local, seen, mtime), commit=True
        )
    def delete_local_file(self, path, commit=True): self._execute("DELETE FROM local_files WHERE path=?", (path,), commit=commit)
    def add_to_queue(self, api_path, local_path, yandex_size): self._execute("INSERT OR REPLACE INTO download_queue (api_path, local_path, yandex_size, status) VALUES (?, ?, ?, ?)", (api_path, local_path, yandex_size, DownloadStatus.PENDING), commit=True)
    def mark_as_downloading(self, api_path): self._execute("UPDATE download_queue SET status=? WHERE api_path=?", (DownloadStatus.DOWNLOADING, api_path))
    def mark_as_downloaded(self, api_path): self._execute("UPDATE download_queue SET status=? WHERE api_path=?", (DownloadStatus.DOWNLOADED, api_path))
    def mark_as_failed(self, api_path): self._execute("UPDATE download_queue SET status=?, attempts=COALESCE(attempts, 0) + 1, last_tried=? WHERE api_path=?", (DownloadStatus.FAILED, int(time.time()), api_path), commit=True)
    def get_failed_records(self): return self._execute("SELECT api_path, local_path, yandex_size, attempts, last_tried FROM download_queue WHERE status=?", (DownloadStatus.FAILED,), fetch=True) or []
    def remove_from_queue(self, api_path): self._execute("DELETE FROM download_queue WHERE api_path=?", (api_path,), commit=True)
    def commit(self):
        if self.conn is None:
            return
        try: self.conn.commit()
        except sqlite3.DatabaseError: pass
    def set_md5(self, path, md5): self._execute("UPDATE local_files SET md5_local=? WHERE path=?", (md5, path), commit=True)
    def mark_as_seen(self, path): self._execute("UPDATE local_files SET seen_on_yandex=1 WHERE path=?", (path,))
    def get_file_size(self, path):
        res = self._execute("SELECT size FROM local_files WHERE path=?", (path,), fetch=True)
        return res[0][0] if res else None
    def get_file_info(self, path):
        res = self._execute("SELECT size, mtime FROM local_files WHERE path=?", (path,), fetch=True)
        return res[0] if res else None
    def get_md5(self, path):
        res = self._execute("SELECT md5_local FROM local_files WHERE path=?", (path,), fetch=True)
        return res[0][0] if res else None
    def get_pending_item(self):
        res = self._execute("SELECT api_path, local_path, yandex_size FROM download_queue WHERE status=? LIMIT 1", (DownloadStatus.PENDING,), fetch=True)
        return res[0] if res else None
    def get_queue_count(self, status):
        res = self._execute("SELECT count(*) FROM download_queue WHERE status=?", (status,), fetch=True)
        return res[0][0] if res else 0
    def get_queue_total_size(self):
        res = self._execute("SELECT SUM(yandex_size) FROM download_queue WHERE status=?", (DownloadStatus.PENDING,), fetch=True)
        return res[0][0] if res and res[0][0] else 0
    def get_orphan_files(self): return self._execute("SELECT path, size FROM local_files WHERE seen_on_yandex=0", fetch=True)
    def get_all_local_sizes(self):
        """№118: RAM-индекс диска (path→size) — сверка листинга без построчных SELECT."""
        return {row[0]: row[1] for row in self._execute("SELECT path, size FROM local_files", fetch=True)}
    def get_downloading_files(self): return self._execute("SELECT local_path FROM download_queue WHERE status=?", (DownloadStatus.DOWNLOADING,), fetch=True)
    def reset_downloading(self): self._execute("UPDATE download_queue SET status=? WHERE status=?", (DownloadStatus.PENDING, DownloadStatus.DOWNLOADING), commit=True)
    def mark_all_unscanned(self): self._execute("UPDATE local_files SET scanned=0", commit=True)
    def delete_unscanned(self): self._execute("DELETE FROM local_files WHERE scanned=0", commit=True)
    def mark_scanned(self, path): self._execute("UPDATE local_files SET scanned=1 WHERE path=?", (path,))

    def load_global_state(self, app):
        """«Опыт» антихрупкости; свежая БД — наследованные дефолты"""
        defaults = {'optimal_api_pause': '1.0', 'best_user_agent': '1', 'optimal_cdn_pause': '1.0'}
        try:
            c = self.conn.cursor()  # type: ignore[union-attr]
            values = {}
            for key in defaults:
                c.execute("SELECT value FROM meta WHERE key=?", (key,))
                row = c.fetchone()
                values[key] = row[0] if row and row[0] else defaults[key]
            app.api.current_api_pause = float(values['optimal_api_pause'])
            if values['best_user_agent'] in ('1', '2', '3'):
                app.browser_choice = values['best_user_agent']
            app.engine.current_cdn_pause = float(values['optimal_cdn_pause'])
            logger.info(f"[INFO] Антихрупкость: Загружен опыт (API: {app.api.current_api_pause:.1f}с, CDN: {app.engine.current_cdn_pause:.1f}с, Профиль: {app.browser_choice}).")
        except (sqlite3.DatabaseError, ValueError) as e:
            logger.warning(f"[ВНИМАНИЕ] Опыт антибрана не загружен, работаем с дефолтами: {e}")

    def save_global_state(self, app):
        if self.conn is None:
            return
        try:
            c = self.conn.cursor()
            c.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('optimal_api_pause', ?)", (str(app.api.current_api_pause),))
            c.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('best_user_agent', ?)", (app.browser_choice,))
            c.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('optimal_cdn_pause', ?)", (str(app.engine.current_cdn_pause),))
            self.conn.commit()
        except sqlite3.DatabaseError as e:
            logger.warning(f"[ВНИМАНИЕ] Опыт антибрана не сохранён (сессия не повлияла на адаптацию): {e}")

# ==========================================
# КЛАСС: ScannerAgent
# ==========================================
class ScannerAgent:
    def __init__(self, app):
        self.app = app
        # №118: RAM-индекс диска (path→size) и нормализованный корень скана; заполняются в СТУПЕНЬ 2
        self._local_index = {}
        self._scan_dest_norm = ''

    def _scan_file_entry(self, entry):
        try:
            stat = entry.stat()
            sz = stat.st_size
            mtime = stat.st_mtime_ns
            file_info = self.app.db.get_file_info(entry.path)
            if file_info and file_info[0] == sz and file_info[1] == mtime:
                self.app.db.mark_scanned(entry.path)
            else:
                self.app.db.upsert_local_file(entry.path, sz, mtime=mtime)
            if entry.name.endswith(CONFIG["PART_EXT"]): return 1, 0
            return 0, sz
        except OSError as e:
            logger.warning(f"[ВНИМАНИЕ] Нет прав на чтение или битый симлинк: {entry.path} ({e})")
            return 0, 0

    def pre_scan(self, dest):
        logger.info("=== ПРЕДВАРИТЕЛЬНОЕ СКАНИРОВАНИЕ ДИСКА (ИНКРЕМЕНТАЛЬНОЕ) ===")
        local_files, local_dirs, local_size, part_files = 0, 0, 0, 0

        self.app.db.mark_all_unscanned()

        if os.path.exists(dest):
            dirs_to_scan = [dest]
            while dirs_to_scan:
                current_dir = dirs_to_scan.pop()
                local_dirs += 1
                try:
                    with os.scandir(current_dir) as it:
                        for entry in it:
                            if entry.is_dir(follow_symlinks=False):
                                if os.path.normpath(entry.path) != os.path.normpath(self.app.move_extra_path or ""):
                                    dirs_to_scan.append(entry.path)
                            elif entry.is_file(follow_symlinks=False):
                                local_files += 1
                                p_add, sz_add = self._scan_file_entry(entry)
                                part_files += p_add
                                local_size += sz_add
                except OSError: pass

        self.app.db.delete_unscanned()
        self.app.db.commit()

        # №106-4: знаменатель индикатора — только аргумент total_files при запуске;
        # локальное число файлов больше не подставляется (шкала «застревала» на 55%)
        logger.info(f"Локальных папок: {local_dirs}")
        logger.info(f"Локальных файлов: {local_files} (включая {part_files} *.part)")
        logger.info(f"Локальный объем: {self.app.human_readable_size(local_size)}")
        logger.info("========================================")

    def _handle_zero_byte_file(self, p, local_size, safe_name):
        if local_size > 0:
            prev_size = self.app.db.get_file_size(p)
            if prev_size != local_size:
                logger.warning(f"[ВНИМАНИЕ] 📄 '{safe_name}' на диске {local_size}Б, а на Яндексе 0Б. Сохраняем локальный.")
            try: mtime = os.path.getmtime(p)
            except OSError: mtime = 0
            self.app.db.upsert_local_file(p, local_size, seen=1, mtime=mtime)
            return
        if local_size == 0:
            try: mtime = os.path.getmtime(p)
            except OSError: mtime = 0
            self.app.db.upsert_local_file(p, 0, seen=1, mtime=mtime)
            self.app.verbose_log(f"[ПУСТОЙ ФАЙЛ] 📄 '{safe_name}' (0Б на диске и на Яндексе)", show_progress=False)
            return
        try:
            with open(p, 'w'): pass
            self.app.chown_file(p)
            try: mtime = os.path.getmtime(p)
            except OSError: mtime = 0
            self.app.db.upsert_local_file(p, 0, seen=1, mtime=mtime)
            self.app.verbose_log(f"[СОЗДАН ПУСТОЙ ФАЙЛ] 📄 '{safe_name}'", show_progress=False)
            with self.app.stats_lock: self.app.stats['zero_byte_created'] += 1
        except OSError as e:
            logger.error(f"[ОШИБКА] Создание пустого файла '{safe_name}': {e}")
            self.app.check_apoptosis(e)
            with self.app.stats_lock: self.app.stats['errors'] += 1

    def process_item(self, item, public_key, local_dest):
        try:
            mapped = self.app.api.map_yandex_item(item)
            safe_name = self.app.sanitize_filename(mapped['name'])
            if not safe_name:
                logger.warning(f"[ПРОПУСК] Пустое имя после санитизации: {mapped.get('api_path', '?')}")
                with self.app.stats_lock: self.app.stats['errors'] += 1
                return None
            p = os.path.join(local_dest, safe_name)
            self._track_listing_root(local_dest, safe_name)  # №118
            if mapped['type'] == 'file':
                with self.app.stats_lock: self.app.stats['files_seen'] += 1
                self.app.db.mark_as_seen(p)
                sz = mapped['size']
                # №105: failed-запись помечается как живая в листинге (для сверки после обхода)
                rec = self.app.failed_records.get(mapped['api_path'])
                if rec is not None:
                    rec['in_listing'] = True
                    rec['listing_size'] = sz
                if sz == 0:
                    try:
                        local_size = os.path.getsize(p)
                    except OSError:
                        local_size = -1
                    self._handle_zero_byte_file(p, local_size, safe_name)
                    return None
                if self._match_local_file(p, sz) == 'skip':  # №118
                    with self.app.stats_lock: self.app.stats['skipped'] += 1
                    self.app.verbose_log(f"[ПРОПУСК] 📄 '{safe_name}' (уже скачан)", show_progress=True)
                    return None
                self._add_file_to_queue(mapped, p, sz, safe_name)
            elif mapped['type'] == 'dir':
                with self.app.stats_lock: self.app.stats['dirs_seen'] += 1
                self.app.verbose_log(f"[ОБХОД] 📁 {safe_name}", show_progress=True)
                return (public_key, mapped['api_path'], p)
        except (ValueError, KeyError, OSError) as e:
            logger.warning(f"[ОШИБКА] process_item: {type(e).__name__}: {e}")
            with self.app.stats_lock: self.app.stats['errors'] += 1
        return None

    def _add_file_to_queue(self, mapped, p, sz, safe_name):
        # №105: failed-записи не перезаписываются в pending при обходе —
        # их судьбу решает сверка после обхода (ретрай — в самом конце очереди)
        if mapped['api_path'] in self.app.failed_records:
            return
        with self.app.stats_lock: self.app.stats['queued_bytes'] += sz
        self.app.verbose_log(f"[В ОЧЕРЕДЬ] 📄 '{safe_name}' [{self.app.human_readable_size(sz)}]", show_progress=True)
        self.app.db.add_to_queue(mapped['api_path'], p, sz)

    def _match_local_file(self, p, sz):
        """№118: решение по файлу листинга: 'skip' — на диске и размер совпал;
        'mismatch' — на диске, но размер другой; 'missing' — нет на диске.
        Сверка по RAM-индексу; счётчики раскрывают состав очереди в [БД]-строке."""
        local_sz = self._local_index.get(p)
        if local_sz is None:
            with self.app.stats_lock: self.app.stats['queued_missing'] += 1
            return 'missing'
        if local_sz != sz:
            with self.app.stats_lock: self.app.stats['queued_size_mismatch'] += 1
            return 'mismatch'
        return 'skip'

    def _track_listing_root(self, local_dest, safe_name):
        """№118: верхний уровень листинга задаёт поддеревья, внутри которых ищутся сироты."""
        if os.path.normpath(local_dest) == self._scan_dest_norm:
            self.app.listing_roots.add(safe_name)

    def _load_failed_records(self):
        """№105: загрузка failed-записей до обхода листинга (сверка + ретраи)."""
        self.app.failed_records = {}
        for api_path, local_path, yandex_size, attempts, last_tried in self.app.db.get_failed_records():
            self.app.failed_records[api_path] = {
                'api_path': api_path, 'local_path': local_path, 'yandex_size': yandex_size,
                'attempts': attempts or 0, 'last_tried': last_tried or 0,
                'in_listing': False, 'listing_size': 0,
            }
    def _reconcile_failed_records(self):
        """№105: сверка failed-записей после обхода листинга. Есть на Яндексе и на диске
        (размер совпал) -> done; есть на Яндексе, нет на диске -> ретрай в самом конце
        очереди (сначала у записей с меньшим числом попыток); исчез из листинга ->
        запись удаляется из БД. Плюс сводка при старте (№105.5)."""
        retry_recs = []
        closed = gone = 0
        gone_names = []
        for rec in self.app.failed_records.values():
            if not rec['in_listing']:
                self.app.db.remove_from_queue(rec['api_path'])
                gone += 1
                gone_names.append(os.path.basename(rec['local_path']) or rec['api_path'])
            elif self.app.db.get_file_size(rec['local_path']) == rec['listing_size']:
                self.app.db.mark_as_downloaded(rec['api_path'])
                closed += 1
            else:
                retry_recs.append(rec)
        retry_recs.sort(key=lambda r: (r['attempts'], r['last_tried']))
        self.app.failed_retry_list = [(r['api_path'], r['local_path'], r['listing_size']) for r in retry_recs]
        n = self.app.stats['files_seen']
        k = self.app.stats['skipped']
        to_download = max(n - k - len(self.app.failed_retry_list), 0)
        breakdown = f" (нет на диске {self.app.stats['queued_missing']}, размер не совпал {self.app.stats['queued_size_mismatch']})"  # №118
        # №125.П4: k — это пропущенные («уже на диске»), а не скачанные за сессию
        self.app.log(f"[БД] failed {len(self.app.failed_records)}; закрыто {closed} → done; исчезли {gone}; остались {len(self.app.failed_retry_list)} → ретрай в конце; листинг {n}, уже на диске {k}, к скачиванию {to_download}{breakdown}")
        if 0 < gone <= 10:
            for name in gone_names:
                self.app.log(f"[БД] Исчез из листинга: {name}")

    def _process_single_orphan(self, path, size, dest, counts):
        """№2: None — файл обработан (запись из БД удаляется), 'skip' — пропущен без
        операции, строка-сигнатура — отказ (запись в БД сохраняется для повторной попытки)."""
        if self.app.move_extra_path:
            rel = os.path.relpath(path, dest)
            if rel.startswith('..'):
                logger.warning(f"  -> [ПРОПУСК КАРАНТИНА] 📄 '{os.path.basename(path)}': путь вне каталога назначения")
                return 'outside-dest'
            try:
                target_path = os.path.join(self.app.move_extra_path, rel)
                os.makedirs(os.path.dirname(target_path), exist_ok=True)
                if os.path.exists(target_path):
                    base, ext = os.path.splitext(target_path)
                    counter = 1
                    while os.path.exists(f"{base}_{counter}{ext}"): counter += 1
                    target_path = f"{base}_{counter}{ext}"
                    logger.warning(f"  -> [ВНИМАНИЕ] Файл в карантине уже существует. Переименован в: {os.path.basename(target_path)}")
                shutil.move(path, target_path)
                counts['moved'] += 1
                counts['moved_size'] += size
                with self.app.stats_lock: self.app.stats['moved_extra'] = counts['moved']
            except (OSError, shutil.Error) as e:
                logger.error(f"  -> [ОШИБКА ПЕРЕНОСА] 📄 '{os.path.basename(path)}': {e}")
                with self.app.stats_lock: self.app.stats['transfer_errors'] += 1
                return f"{type(e).__name__}({getattr(e, 'errno', '-')})"
        elif size == 0:
            try:
                os.remove(path)
                counts['deleted'] += 1
                with self.app.stats_lock: self.app.stats['zero_byte_deleted'] = counts['deleted']
            except OSError as e:
                logger.error(f"  -> [ОШИБКА УДАЛЕНИЯ] 🗑 '{os.path.basename(path)}': {e}")
                with self.app.stats_lock: self.app.stats['transfer_errors'] += 1
                return f"{type(e).__name__}({getattr(e, 'errno', '-')})"
        else:
            return 'skip'
        self.app.db.delete_local_file(path, commit=False)
        return None

    def _quarantine_path_ready(self, dest):
        """№40: fail-fast — доступность карантина проверяется до цикла, а не на каждом файле.
        №106: проба-переименование определяет режим переноса: rename (одна точка
        монтирования — мгновенно, меняется только таблица файлов) или copy (EXDEV,
        отдельная точка — медленное копирование, предупреждаем)."""
        if not self.app.move_extra_path:
            return True
        # №117: карантин, совпадающий с папкой назначения, — отказ (перенос в себя)
        if os.path.normpath(self.app.move_extra_path) == os.path.normpath(dest):
            logger.error(f"[ОШИБКА] №117: карантин ({self.app.move_extra_path}) совпадает с папкой назначения ({dest}) — проверка осиротевших пропущена.")
            return False
        try:
            os.makedirs(self.app.move_extra_path, exist_ok=True)
            src_probe = os.path.join(dest, '.quarantine_probe_src')
            dst_probe = os.path.join(self.app.move_extra_path, '.quarantine_probe')
            with open(src_probe, 'w') as f: f.write('ok')
            try:
                os.rename(src_probe, dst_probe)
                os.remove(dst_probe)
                logger.info("[INFO] Карантин: режим мгновенных переименований (одна точка монтирования).")
            except OSError as e:
                try:
                    if os.path.exists(src_probe): os.remove(src_probe)
                except OSError: pass
                if e.errno == errno.EXDEV:
                    logger.warning("[ВНИМАНИЕ] Карантин смонтирован отдельной точкой: файлы будут КОПИРОВАТЬСЯ, а не переименовываться (медленно). Для мгновенного переноса размести карантин обычной подпапкой внутри /download, без отдельного -v.")
                else:
                    logger.warning(f"[ВНИМАНИЕ] Карантин: проба переноса не удалась ({e}); продолжаем в штатном режиме.")
            return True
        except OSError as e:
            logger.error(f"[ОШИБКА] Карантин недоступен: {self.app.move_extra_path} ({e}). Проверка осиротевших файлов пропущена.")
            return False

    def _update_fail_streak(self, result, sig, streak):
        """№3: серия подряд идущих отказов с одинаковой сигнатурой; успех сбрасывает, 'skip' нейтрален."""
        if result is None:
            return None, 0
        if result == 'skip':
            return sig, streak
        if result == sig:
            return sig, streak + 1
        return result, 1

    def _report_orphans_left(self, dest):
        """№115: осиротевшие без карантина — датированный отчёт с перечнем (host-пути)."""
        rows = [(p, s) for p, s in self.app.db.get_orphan_files()
                if CONFIG["PART_EXT"] not in os.path.basename(p)
                and os.path.basename(p).lower() not in IGNORE_FILES]
        if not rows:
            return
        ts = datetime.now().astimezone().strftime('%Y%m%d_%H%M%S')
        fname = f"orphans_{self.app.container_name}_{ts}.txt"
        report_path = os.path.join(REPORT_DIR, fname)
        total_size_h = self.app.human_readable_size(sum(s for _, s in rows))
        try:
            with open(report_path, 'w', encoding='utf-8') as f:
                f.write("=== ОСИРОТЕВШИЕ ФАЙЛЫ (в БД есть, по ссылкам Яндекса отсутствуют) ===\n")
                f.write(f"Прогон: {ts} | Контейнер: {self.app.container_name} | Назначение (хост): {self.app.host_dest}\n")
                f.write(f"Всего: {len(rows)} файлов, {total_size_h}\n")
                f.write("Карантин не задан: файлы не переносились и не удалялись.\n")
                f.write("-" * 72 + "\n")
                for path, size in sorted(rows):
                    rel = os.path.relpath(path, dest)
                    if rel.startswith('..'):
                        host_path = path
                    else:
                        host_path = os.path.join(self.app.host_dest, rel)
                    f.write(f"{host_path}\t{self.app.human_readable_size(size)}\n")
            self.app.chown_file(report_path)
            with self.app.stats_lock:
                self.app.stats['orphan_report'] = report_path
            logger.warning(f"[ВНИМАНИЕ] Осиротевшие: {len(rows)} шт ({total_size_h}), карантин не задан.")
            logger.warning(f"[ВНИМАНИЕ] Перечень: {report_path}")
        except OSError as e:
            logger.error(f"[ОШИБКА] Отчёт осиротевших не записан: {e}")

    def _under_quarantine_root(self, path):
        """№117: глубинная защита — файлы внутри корня карантина никогда не считаются
        сиротами и не переносятся (исключает самоперенос при любой конфигурации путей)."""
        if not self.app.move_extra_path:
            return False
        qroot = os.path.normpath(self.app.move_extra_path)
        norm = os.path.normpath(path)
        return norm == qroot or norm.startswith(qroot + os.sep)

    def _collect_orphans(self):
        """№117: сбор сирот с фильтрами (.part, служебные, корень карантина)."""
        orphans = []
        for path, size in self.app.db.get_orphan_files():
            base_name = os.path.basename(path)
            if CONFIG["PART_EXT"] in base_name or base_name.lower() in IGNORE_FILES:
                continue
            if self._under_quarantine_root(path):
                continue
            orphans.append((path, size))
        return orphans

    def _in_listing_scope(self, path):
        """№118: файл внутри поддерева листинга (dest/<корень>)? Вне поддерева — не сирота
        этого источника (рабочие папки пользователя не трогаем)."""
        if not self.app.listing_roots or not self._scan_dest_norm:
            return False
        norm = os.path.normpath(path)
        prefix = self._scan_dest_norm + os.sep
        if not norm.startswith(prefix):
            return False
        top = norm[len(prefix):].split(os.sep, 1)[0]
        return top in self.app.listing_roots

    def _scope_orphans_to_listing(self, orphan_files):
        """№118: фильтр сирот по поддеревьям листинга + счётчик вне-скоупа."""
        in_scope = [entry for entry in orphan_files if self._in_listing_scope(entry[0])]
        out_of_scope = len(orphan_files) - len(in_scope)
        if out_of_scope > 0:
            logger.info(f"[INFO] №118: вне поддерева листинга {out_of_scope} файлов — не трогаем (не сироты этого источника).")
        with self.app.stats_lock: self.app.stats['orphans_out_of_scope'] = out_of_scope
        return in_scope

    def process_orphan_files(self, dest):
        # №125.П6: дословный заголовок из разбора лога (что именно значит «осиротевший»)
        logger.info("=== Проверка осиротевших файлов (есть на диске, но нет по ссылке) ===")
        orphan_files = self._collect_orphans()  # №117
        orphan_files = self._scope_orphans_to_listing(orphan_files)  # №118
        total_orphan_count = len(orphan_files)
        total_orphan_size = sum(s for p, s in orphan_files)
        with self.app.stats_lock: self.app.stats['orphan_total'] = total_orphan_count
        if total_orphan_count == 0:
            logger.info("[INFO] Осиротевших файлов не найдено.")
            return
        if not self._quarantine_path_ready(dest):
            return
        counts = {'moved': 0, 'moved_size': 0, 'deleted': 0}
        fail_sig = None
        fail_cnt = 0
        next_report = time.time() + 60  # №113: каденс Прогресса карантина 60 с (было 300)
        for path, size in orphan_files:
            result = self._process_single_orphan(path, size, dest, counts)
            fail_sig, fail_cnt = self._update_fail_streak(result, fail_sig, fail_cnt)
            if fail_cnt >= 100:
                logger.error(f"[ОШИБКА] Карантин: 100 отказов подряд ({fail_sig}). Проверка осиротевших файлов прервана, оставшиеся файлы остались на месте и в БД.")
                break
            if time.time() >= next_report:
                next_report = time.time() + 60  # №113
                logger.info(f"[КАРАНТИН] Прогресс: перенесено {counts['moved']} из {total_orphan_count} ({self.app.human_readable_size(counts['moved_size'])}), отказов: {self.app.stats['transfer_errors']}")
        self.app.db.commit()
        if self.app.move_extra_path:
            logger.info(f"[INFO] Карантин: всего {total_orphan_count} файлов ({self.app.human_readable_size(total_orphan_size)}). Успешно перенесено: {counts['moved']} ({self.app.human_readable_size(counts['moved_size'])}).")
        else:
            skipped = total_orphan_count - counts['deleted']
            logger.info(f"[INFO] Нулевые файлы: всего {total_orphan_count}. Удалено: {counts['deleted']}. Пропущено ненулевых: {skipped}.")
            self._report_orphans_left(dest)  # №115: датированный отчёт; пустой остаток — метод ничего не пишет

    def orbital_garbage_collector(self, dest):
        self.app.log("=== Орбитальная очистка (Удаление блуждающих .part) ===")
        cleaned_count = 0
        c = self.app.db.conn.cursor()  # type: ignore[union-attr]
        c.execute("SELECT local_path FROM download_queue WHERE status='downloading'")
        active_downloads = {row[0] for row in c.fetchall()}

        def scan_for_junk(path):
            nonlocal cleaned_count
            try:
                with os.scandir(path) as it:
                    for entry in it:
                        if entry.is_dir(follow_symlinks=False): scan_for_junk(entry.path)
                        elif entry.is_file(follow_symlinks=False) and entry.name.endswith(CONFIG["PART_EXT"]):
                            base_path = entry.path[:-len(CONFIG["PART_EXT"])]
                            if base_path not in active_downloads:
                                os.remove(entry.path)
                                cleaned_count += 1
            except OSError: pass
        if os.path.exists(dest): scan_for_junk(dest)
        # №125.П3: ноль — тоже результат (сейчас тишина выглядела как «не проверяли»)
        if cleaned_count > 0:
            self.app.log(f"[УСПЕХ] Удалено блуждающих .part файлов: {cleaned_count}")
        else:
            self.app.log("[INFO] Орбитальная очистка: блуждающих .part не найдено.")

    def _cleanup_interrupted_row(self, row):
        """№125-R4: хвосты одного прерванного файла (.part.N, .part, .gluing)."""
        p_path = row[0] + CONFIG["PART_EXT"] if not row[0].endswith(CONFIG["PART_EXT"]) else row[0]
        cleaned_mt = False
        for i in range(self.app.num_threads):
            if os.path.exists(f"{p_path}.{i}"): os.remove(f"{p_path}.{i}"); cleaned_mt = True
        if cleaned_mt and os.path.exists(p_path): os.remove(p_path)
        if os.path.exists(p_path + '.gluing'):
            logger.warning(f"  -> [ВНИМАНИЕ] Найден прерванный маркер склейки. Удаляем {p_path}")
            os.remove(p_path + '.gluing')
            if os.path.exists(p_path): os.remove(p_path)

    def cleanup_interrupted_files(self):
        interrupted = self.app.db.get_downloading_files()
        if not interrupted: return
        logger.warning(f"[ВНИМАНИЕ] Обнаружено {len(interrupted)} прерванных файлов. Проверка...")
        for row in interrupted:
            self._cleanup_interrupted_row(row)
        self.app.db.reset_downloading()
        logger.info("[УСПЕХ] Статусы сброшены.")

    def _is_cache_fresh(self, row, public_key, cp, api_url):
        """К-34: свежесть = TTL (запросы не тратим)"""
        if not row: return False
        rev, items_str, cached_at = row
        if (time.time() - (cached_at or 0)) >= CONFIG["CACHE_TTL_DAYS"] * 86400:
            return False
        try:
            return json.loads(items_str)
        except json.JSONDecodeError:
            return False

    def process_folder(self, public_key, cp, ld, api_url):
        try: os.makedirs(ld, exist_ok=True); self.app.chown_file(ld)
        except OSError: return None, None
        c = self.app.db.conn.cursor()  # type: ignore[union-attr]
        c.execute("SELECT revision, items, cached_at FROM yandex_tree WHERE public_key=? AND path=?", (self.app.link, cp))
        row = c.fetchone()
        items = self._is_cache_fresh(row, public_key, cp, api_url)
        if items: return items, True
        items, rev = self.app.api.fetch_api_items(public_key, cp, api_url)
        if items is None: return None, None
        if rev:
            c.execute("INSERT OR REPLACE INTO yandex_tree (public_key, path, revision, items, host_dest, cached_at) VALUES (?, ?, ?, ?, ?, ?)",
                      (self.app.link, cp, rev, json.dumps(items), self.app.host_dest, int(time.time())))
            self.app.db.conn.commit()  # type: ignore[union-attr]
        return items, False

    def refresh_tree_cache(self, public_key, dest=DOWNLOAD_DIR):
        self.app.set_status("[СТАТУС] Запрос списка файлов и папок у API Яндекс")
        queue = deque([(public_key, "", dest)])
        api_url = "https://cloud-api.yandex.net/v1/disk/public/resources"
        while queue:
            self.app.check_status()
            pk, cp, ld = queue.popleft()
            try: os.makedirs(ld, exist_ok=True); self.app.chown_file(ld)
            except OSError: continue
            all_items, current_rev = self.app.api.fetch_api_items(pk, cp, api_url)
            if all_items is None: return None
            # Р1-а: RAM-буфер у провайдера (после БД-реформы), не у DatabaseManager
            if current_rev: self.app.api.yandex_cache[cp] = {'revision': current_rev, 'items': all_items}
            for item in all_items:
                if item['type'] == 'dir': queue.append((pk, item['path'], os.path.join(ld, self.app.sanitize_filename(item['name']))))
                else:
                    with self.app.stats_lock: self.app.stats['files_seen'] += 1
            self.app.stop_event.wait(timeout=max(1.0, random.gauss(self.app.api.current_api_pause, 1.0)))
        self.app.api.save_cache(self.app)
        self.app.log("[INFO] Принудительное обновление кэша завершено.")
        return True

    def phase_1_and_2_build_queue(self, public_key, dest=DOWNLOAD_DIR):
        self.app.log("=== СТУПЕНЬ 1: Загрузка кэша дерева ===")
        self.app.api.load_cache(self.app)
        if self.app.refresh_cache:
            if self.refresh_tree_cache(public_key, dest) is None: return None
            return True
        self.pre_scan(dest)
        # №118: RAM-индекс диска + сбор корней листинга (скоуп сирот) — до обхода
        self._local_index = self.app.db.get_all_local_sizes()
        self._scan_dest_norm = os.path.normpath(dest)
        self.app.listing_roots = set()
        self._load_failed_records()
        self.app.log("=== СТУПЕНЬ 2: Сверка файлов и построение очереди ===")
        queue = deque([(public_key, "", dest)])
        api_url = "https://cloud-api.yandex.net/v1/disk/public/resources"
        while queue:
            self.app.check_status()
            pk, cp, ld = queue.popleft()
            items, use_cache = self.process_folder(pk, cp, ld, api_url)
            if items is None: return None
            for item in items:
                self.app.check_status()
                nxt = self.process_item(item, pk, ld)
                if nxt: queue.append(nxt)
            if not use_cache:
                t = time.time()
                self.app.stop_event.wait(timeout=max(1.0, random.gauss(self.app.api.current_api_pause, 1.0)))
                with self.app.stats_lock: self.app.stats['sleep_time'] += time.time() - t
        self._reconcile_failed_records()
        self.process_orphan_files(dest)
        self.app.api.save_cache(self.app)
        return True

# ==========================================
# КЛАСС: DownloadEngine
# ==========================================
class DownloadEngine:
    def __init__(self, app):
        self.app = app
        self.api_lock = threading.Lock()
        self.current_cdn_pause = 1.0
        self.MIN_CDN_PAUSE, self.MAX_CDN_PAUSE = 0.5, 10.0
        self.consecutive_failures = 0

    def _handle_fs_error(self, e):
        err = e.errno
        if err == errno.ENOSPC: return 'disk_full'
        if err in (errno.EROFS, errno.EFBIG, errno.EDQUOT): return 'apoptosis'
        if err in (errno.EBUSY, errno.EAGAIN, errno.EWOULDBLOCK): return 'retry'
        return 'fail'

    def _safe_write(self, f, chunk):
        for attempt in range(3):
            try:
                t_io = time.time()
                f.write(chunk)
                io_lat = (time.time() - t_io) * 1000
                with self.app.stats_lock:
                    self.app.stats['io_latency_ms'] = io_lat
                    self.app.stats['peak_io_latency_ms'] = max(self.app.stats['peak_io_latency_ms'], io_lat)
                return True
            except OSError as e:
                action = self._handle_fs_error(e)
                if action == 'disk_full':
                    raise DiskFullError(str(e))
                if action == 'apoptosis':
                    self.app.check_apoptosis(e)
                    return False
                if action == 'retry':
                    self.app.log(f"  -> [ВНИМАНИЕ] Файл заблокирован. Повтор {attempt+1}/3...", show_progress=True)
                    self.app.stop_event.wait(timeout=2 * (attempt + 1))
                    if attempt == 2: return False
                else:
                    return False
        return False

    def _log_download_speed(self, dest, curr, yandex_size, t_diff, threads_str):
        if t_diff <= 0: return
        speed = curr / t_diff
        eta_sec = (yandex_size - curr) / speed if speed > 0 else 0
        eta_str = f"{int(eta_sec // 60)}м {int(eta_sec % 60)}с" if eta_sec > 0 else "0с"
        self.app.log(f"[СТАТУС] Скачивание 📄 '{os.path.basename(dest)}' ({self.app.human_readable_size(curr)} из {self.app.human_readable_size(yandex_size)} | Скорость: {self.app.human_readable_size(speed)}/с | Осталось: {eta_str}) [{threads_str}]", show_progress=True)

    def _write_worker_chunk(self, f, chunk, state):
        if not self._safe_write(f, chunk):
            state['error'] = True
            state['error_msg'] = "Filesystem error or file locked"
            return False
        with state['lock']:
            state['downloaded'] += len(chunk)
        return True

    def _fetch_worker_chunks(self, url, p_path, start, end, f, state):
        curr = start
        retries = 0
        while curr <= end:
            if state['error']:
                os.remove(p_path)
                return False
            headers = {'Range': f'bytes={curr}-{min(curr + CONFIG["CHUNK_SIZE"] - 1, end)}'}
            try:
                with self.app.api.session_cdn.get(url, headers=headers, stream=True, timeout=CONFIG["CDN_TIMEOUT"]) as r:
                    r.raise_for_status()
                    for chunk in r.iter_content(chunk_size=1024*1024):
                        if not chunk: continue
                        if not self._write_worker_chunk(f, chunk, state):
                            os.remove(p_path)
                            return False
                        curr += len(chunk)
                # К-36: успешный чанк сбрасывает счётчик обрывов
                retries = 0
            except requests.exceptions.RequestException as e:
                retries += 1
                if retries >= CONFIG["MAX_RETRIES"]:
                    state['error']=True; state['error_msg']=str(e); os.remove(p_path); return False
                self.current_cdn_pause = min(self.MAX_CDN_PAUSE, self.current_cdn_pause * 1.5)
                logger.warning(f"Адаптивный CDN: Обрыв связи. Увеличение паузы до {self.current_cdn_pause:.1f}с.")
                self.app.stop_event.wait(timeout=self.current_cdn_pause)
        return True

    def download_worker(self, url, p_path, start, end, _tid, state):
        try:
            with open(p_path, 'wb') as f:
                if not self._fetch_worker_chunks(url, p_path, start, end, f, state):
                    return False
            self.current_cdn_pause = max(self.MIN_CDN_PAUSE, self.current_cdn_pause - 0.1)
            return True
        except DiskFullError as e:
            state['error'] = True
            state['disk_full'] = True
            state['error_msg'] = str(e)
            return False
        except OSError as e:
            state['error']=True; state['error_msg']=str(e); return False
        finally:
            if 'chunk_done_event' in state: state['chunk_done_event'].set()

    def cleanup_mt_parts(self, part_path):
        if os.path.exists(part_path): os.remove(part_path)
        for i in range(self.app.num_threads):
            if os.path.exists(f"{part_path}.{i}"): os.remove(f"{part_path}.{i}")

    def glue_parts(self, part_path, actual_threads):
        marker = part_path + '.gluing'
        if actual_threads <= 0: raise ValueError("Контракт нарушен: actual_threads <= 0")
        try:
            with open(marker, 'w') as f: f.write('gluing')
            with open(part_path, 'wb') as f_out:
                for i in range(actual_threads):
                    p = f"{part_path}.{i}"
                    with open(p, 'rb') as f_in: shutil.copyfileobj(f_in, f_out, length=CONFIG["CHUNK_SIZE"])
                    os.remove(p)
            os.remove(marker)
            if not os.path.exists(part_path): raise ValueError("Контракт нарушен: склеенный файл не существует")
            return True
        except OSError:
            if os.path.exists(part_path): os.remove(part_path)
            if os.path.exists(marker): os.remove(marker)
            for i in range(actual_threads):
                if os.path.exists(f"{part_path}.{i}"): os.remove(f"{part_path}.{i}")
            return False

    def safe_rename(self, src, dst):
        for attempt in range(3):
            try:
                os.replace(src, dst)
                return True
            except OSError as e:
                action = self._handle_fs_error(e)
                if action == 'disk_full':
                    raise DiskFullError(str(e))
                if action == 'apoptosis':
                    self.app.check_apoptosis(e)
                    return False
                if action == 'retry':
                    self.app.log(f"  -> [ВНИМАНИЕ] Файл заблокирован. Повтор {attempt+1}/3...", show_progress=True)
                    self.app.stop_event.wait(timeout=2 * (attempt + 1))
                else:
                    return False
        return False

    def _validate_mt_parts(self, p_path, actual, yandex_size):
        total_size = 0
        for i in range(actual):
            p = f"{p_path}.{i}"
            if not os.path.exists(p): return False
            total_size += os.path.getsize(p)
        return total_size == yandex_size

    def write_single_chunks(self, r, p_path, mode, existing, dest, yandex_size):
        try:
            with open(p_path, mode) as f:
                written = 0
                t_chunk = time.time()
                for chunk in r.iter_content(chunk_size=CONFIG["CHUNK_SIZE"]):
                    if chunk:
                        if not self._safe_write(f, chunk): return False
                        written += len(chunk)
                        curr_downloaded = existing + written

                        with self.app.stats_lock:
                            self.app.stats['downloaded_bytes'] += len(chunk)
                            self.app.stats['current_file_downloaded'] += len(chunk)

                        if time.time() - t_chunk > CONFIG["STATUS_LOG_INTERVAL"]:
                            self._log_download_speed(dest, curr_downloaded, yandex_size, time.time() - t_chunk, "1 поток")
                            t_chunk = time.time()

            return self._validate_chunk_size(p_path, yandex_size)
        except OSError as e:
            if self._handle_fs_error(e) == 'apoptosis': self.app.check_apoptosis(e)
            if os.path.exists(p_path): os.remove(p_path)
            return False

    def _validate_chunk_size(self, p_path, yandex_size):
        if yandex_size > 0 and os.path.getsize(p_path) != yandex_size:
            os.remove(p_path)
            return False
        return True

    def _handle_single_download_errors(self, e, dest):
        if isinstance(e, requests.exceptions.ReadTimeout):
            logger.error(f"  -> [ОШИБКА: TIMEOUT] 📄 '{os.path.basename(dest)}'")
        elif isinstance(e, OSError):
            self.app.check_apoptosis(e)
            logger.error(f"  -> [ОШИБКА: ОС] 📄 '{os.path.basename(dest)}': {e}")
        else:
            logger.error(f"  -> [ОШИБКА: UNKNOWN] 📄 '{os.path.basename(dest)}': {e}")

    def _prepare_single_download(self, dest, p_path, yandex_size):
        if os.path.exists(dest) and yandex_size > 0 and os.path.getsize(dest) == yandex_size:
            logger.info(f"  -> [ПРОПУСК] 📄 '{os.path.basename(dest)}' (уже существует)")
            self.app.db.upsert_local_file(dest, yandex_size, seen=1)
            return None, None
        existing = self._existing_part_size(p_path, yandex_size)
        if existing == yandex_size and yandex_size > 0:
            return {}, existing
        headers = {'Range': f'bytes={existing}-'} if existing > 0 else {}
        return headers, existing

    def _existing_part_size(self, p_path, yandex_size):
        existing = os.path.getsize(p_path) if os.path.exists(p_path) else 0
        if existing > 0 and yandex_size > 0 and existing > yandex_size:
            logger.warning("  -> [БИТЫЙ .part] 🗑 Удаляем")
            os.remove(p_path)
            existing = 0
        return existing

    def _prepare_mt_state(self, yandex_size):
        actual = min(self.app.num_threads, yandex_size // (10 * 1024 * 1024))
        actual = max(actual, 1)
        state = {'downloaded': 0, 'error': False, 'error_msg': '', 'lock': threading.Lock(), 'chunk_done_event': threading.Event()}
        return actual, state

    def _finalize_mt_download(self, p_path, dest, yandex_size, actual):
        if not self._validate_mt_parts(p_path, actual, yandex_size):
            logger.warning("  -> [БИТЫЙ .part] 🗑 Размеры кусков не совпадают. Удаляем")
            self.cleanup_mt_parts(p_path)
            return False
        if not self.glue_parts(p_path, actual): return False
        if os.path.getsize(p_path) != yandex_size:
            os.remove(p_path)
            return False
        if not self.safe_rename(p_path, dest): return False
        self.app.chown_file(dest)
        if not (os.path.exists(dest) and os.path.getsize(dest) == yandex_size):
            raise ValueError("Контракт нарушен: итоговый файл неверного размера")
        return True

    def _finalize_single_download(self, p_path, dest, yandex_size):
        if not self.safe_rename(p_path, dest): return False
        self.app.chown_file(dest)
        if yandex_size > 0 and not (os.path.exists(dest) and os.path.getsize(dest) == yandex_size):
            raise ValueError("Контракт нарушен: итоговый файл неверного размера")
        return True

    def _resume_completed_part(self, p_path, dest, yandex_size, existing):
        """№125-R5 / К-37: докачанный .part — валидация и переименование без сети.
        None = .part не завершён (качаем по сети); True/False — итог восстановления."""
        if existing == yandex_size and yandex_size > 0:
            if self._validate_chunk_size(p_path, yandex_size):
                return self._finalize_single_download(p_path, dest, yandex_size)
            return False
        return None

    def download_file_single(self, url, dest, yandex_size):
        if yandex_size < 0: raise ValueError("Контракт нарушен: yandex_size < 0")
        p_path = dest + CONFIG["PART_EXT"]
        headers, existing = self._prepare_single_download(dest, p_path, yandex_size)
        if headers is None: return True
        try:
            resumed = self._resume_completed_part(p_path, dest, yandex_size, existing)
            if resumed is not None: return resumed
            with self.app.api.session_cdn.get(url, headers=headers, stream=True, timeout=CONFIG["CDN_TIMEOUT"]) as r:
                r.raise_for_status()
                mode = 'ab' if r.status_code == 206 and existing > 0 else 'wb'
                if not self.write_single_chunks(r, p_path, mode, existing, dest, yandex_size): return False
                return self._finalize_single_download(p_path, dest, yandex_size)
        except (requests.exceptions.RequestException, OSError, ValueError) as e:
            self._handle_single_download_errors(e, dest)
            return False

    def monitor_threads(self, threads, state, dest, yandex_size):
        last_seen = 0
        local_timer = time.time()
        while any(t.is_alive() for t in threads):
            if state['chunk_done_event'].wait(timeout=5):
                state['chunk_done_event'].clear()
                if not any(t.is_alive() for t in threads): break
            with state['lock']: curr = state['downloaded']
            with self.app.stats_lock: self.app.stats['downloaded_bytes'] += (curr - last_seen)
            last_seen = curr
            if time.time() - local_timer > CONFIG["STATUS_LOG_INTERVAL"]:
                self._log_download_speed(dest, curr, yandex_size, time.time() - local_timer, f"{len(threads)} потока")
                local_timer = time.time()
        for t in threads: t.join()
        with state['lock']: curr = state['downloaded']
        with self.app.stats_lock: self.app.stats['downloaded_bytes'] += (curr - last_seen)

    def download_file_multithreaded(self, url, dest, yandex_size):
        if yandex_size <= 0: raise ValueError("Контракт нарушен: yandex_size <= 0")
        p_path = dest + CONFIG["PART_EXT"]
        marker_path = p_path + '.gluing'
        if os.path.exists(marker_path):
            logger.warning("  -> [ВНИМАНИЕ] Прерванная склейка. Удаляем .part")
            self.cleanup_mt_parts(p_path)
            if os.path.exists(marker_path): os.remove(marker_path)
        self.cleanup_mt_parts(p_path)
        actual, state = self._prepare_mt_state(yandex_size)
        chunk = yandex_size // actual
        threads = []
        for i in range(actual):
            start = i * chunk
            end = yandex_size - 1 if i == actual - 1 else (start + chunk - 1)
            t = threading.Thread(target=self.download_worker, args=(url, f"{p_path}.{i}", start, end, i, state))
            threads.append(t); t.start()
        self.monitor_threads(threads, state, dest, yandex_size)
        if state['error']:
            logger.error(f"  -> [ОШИБКА МНОГОПОТОЧНОСТИ] {state['error_msg']}. Удаляем .part*")
            self.cleanup_mt_parts(p_path)
            if state.get('disk_full'):
                if hasattr(self.app.api, 'save_cache'):
                    self.app.api.save_cache(self.app)
                raise SystemExit(1)
            return False
        return self._finalize_mt_download(p_path, dest, yandex_size, actual)

    def _execute_download_with_retry(self, func, href, local_path, yandex_size, api_url, dl_params, public_key):
        for attempt in range(CONFIG["DOWNLOAD_ATTEMPTS"]):
            t_cdn = time.time()
            if func(href, local_path, yandex_size):
                with self.app.stats_lock: self.app.stats['cdn_time'] += time.time() - t_cdn
                return 'downloaded'
            with self.app.stats_lock: self.app.stats['cdn_time'] += time.time() - t_cdn
            if attempt < CONFIG["DOWNLOAD_ATTEMPTS"] - 1:
                self.app.stop_event.wait(timeout=max(2, random.gauss(5, 2)))
                with self.api_lock:
                    dl_json = self.app.api.fetch_yandex_api(f"{api_url}/download", dl_params)
                if dl_json and dl_json.get('href'): href = dl_json.get('href')
                else: break
        logger.error(f"  -> [ПРОВАЛ] {CONFIG['DOWNLOAD_ATTEMPTS']} попыток исчерпано для '{os.path.basename(local_path)}'")
        return 'failed'

    def process_download_attempt(self, api_path, local_path, yandex_size, public_key, slot_num, total_slots):
        safe_name = os.path.basename(local_path)
        api_url = "https://cloud-api.yandex.net/v1/disk/public/resources"
        dl_params = {"public_key": public_key, "path": api_path}
        with self.api_lock:
            dl_json = self.app.api.fetch_yandex_api(f"{api_url}/download", dl_params)
        if not dl_json or not dl_json.get('href'):
            self.app.log(f"  -> [ОШИБКА] Файл недоступен: {dl_json.get('message', '') if dl_json else 'Нет ответа'}", show_progress=True)
            return 'failed', api_path, local_path, yandex_size
        href = dl_json.get('href')
        t_num = 1
        if yandex_size >= self.app.multithread_size and self.app.num_threads > 1:
            t_num = min(self.app.num_threads, yandex_size // (10 * 1024 * 1024))
        t_str = self.app.pluralize(t_num, "поток", "потока", "потоков")

        with self.app.stats_lock:
            self.app.stats['downloading'] += 1
            self.app.stats['in_progress_bytes'] += yandex_size
            self.app.stats['current_file_total'] = yandex_size
            self.app.stats['current_file_downloaded'] = 0

        self.app.log(f"[{slot_num}/{total_slots}] [СКАЧИВАНИЕ] 📄 '{safe_name}' [{self.app.human_readable_size(yandex_size)} | Скорость: 0.0 МБ/с | Осталось: ~ | {t_str}]", show_progress=True)

        use_mt = yandex_size >= self.app.multithread_size and self.app.num_threads > 1
        func = self.download_file_multithreaded if use_mt else self.download_file_single
        status = self._execute_download_with_retry(func, href, local_path, yandex_size, api_url, dl_params, public_key)
        return status, api_path, local_path, yandex_size

    def _process_future_result(self, status, api_path, local_path, yandex_size):
        with self.app.stats_lock:
            if status == DownloadStatus.DOWNLOADED:
                self.app.stats['downloaded'] += 1
                self.consecutive_failures = 0
            else:
                self.app.stats['errors'] += 1
                self.consecutive_failures += 1

        if status == DownloadStatus.DOWNLOADED:
            self.app.db.mark_as_downloaded(api_path)
            try: mtime = os.path.getmtime(local_path)
            except OSError: mtime = 0
            self.app.db.upsert_local_file(local_path, yandex_size, mtime=mtime, seen=1)
            if self.app.stats['downloaded'] % 50 == 0: self.app.db.commit()
        else:
            self.app.db.mark_as_failed(api_path)
            self.app.failed_downloads.append({'api_path': api_path, 'local_path': local_path})
        self.app.db.commit()
        if self.consecutive_failures >= 5:
            logger.error(f"{Colors.RED}[JIDOKA] 5 файлов подряд скачаны с ошибкой. Проверка доступности CDN.{Colors.NC}")
            return self._check_network_jidoka(api_path)
        self.app.adaptive_pause(yandex_size)
        return False

    def _handle_future_result(self, future, api_path, local_path, futures):
        try:
            status, _, local_path, yandex_size = future.result()
        except DiskFullError:
            self.app.log(f"{Colors.RED}[КРИТИЧНО] На диске закончилось место. Остановка конвейера для защиты данных.{Colors.NC}", show_progress=True)
            self.app.disk_full_abort = True
            self.app.db.reset_downloading()
            for f in futures: f.cancel()
            return True
        except Exception as e:  # noqa: BLE001
            self.app.log(f"[КРИТИЧНО] Поток скачивания упал с ошибкой: {e}", show_progress=True)
            # §9: стек упавшего потока — в журнал (Future.result() поднимает исходное исключение)
            logger.error(traceback.format_exc().rstrip())
            with self.app.stats_lock:
                self.app.stats['errors'] += 1
                self.consecutive_failures += 1
            self.app.db.mark_as_failed(api_path)
            self.app.failed_downloads.append({'api_path': api_path, 'local_path': local_path})
            self.app.db.commit()
            if self.consecutive_failures >= 5:
                logger.error(f"{Colors.RED}[JIDOKA] 5 файлов подряд скачаны с ошибкой. Проверка доступности CDN.{Colors.NC}")
                return self._check_network_jidoka(api_path)
            return False
        return self._process_future_result(status, api_path, local_path, yandex_size)

    def _probe_cdn_alive(self, api_path):
        """Проба CDN: свежая ссылка неудачного файла + запрос 1 байта (Range).
        True = сервер ответил любым HTTP-кодом (403/429 = файл/запрос блокирован,
        но сервер жив). False = сетевой отказ (таймаут/обрыв/DNS) или нет ссылки."""
        api_url = "https://cloud-api.yandex.net/v1/disk/public/resources"
        try:
            with self.api_lock:
                dl_json = self.app.api.fetch_yandex_api(f"{api_url}/download", {"public_key": self.public_key, "path": api_path})
            href = (dl_json or {}).get('href')
            if not href:
                self.app.log("[ПРОВЕРКА CDN] API не выдал ссылку — CDN считаем недоступным.", show_progress=True)
                return False
            r = self.app.api.session_cdn.get(href, headers={'Range': 'bytes=0-0'}, stream=True, timeout=CONFIG["CDN_TIMEOUT"])
            try:
                code = r.status_code
            finally:
                r.close()
            # №125.П9: 200/206 = жив; 403/429 = жив, но файл/запрос блокирован (в конце aske
            # 12×403 звучали бодро, а владелец закрыл файлы); остальное — как сетевой отказ
            if code in (403, 429):
                self.app.log(f"[ПРОВЕРКА CDN] CDN ответил HTTP {code} — сервер доступен, запрос блокирован: файл уйдёт в failed-отчёт, продолжаем.", show_progress=True)
                return True
            self.app.log(f"[ПРОВЕРКА CDN] CDN ответил HTTP {code} — сервер доступен, продолжаем.", show_progress=True)
            return True
        except SystemExit:
            raise
        except Exception as e:  # noqa: BLE001
            self.app.log(f"[ПРОВЕРКА CDN] Сетевой отказ ({e.__class__.__name__}) — CDN недоступен.", show_progress=True)
            return False

    def _check_internet(self):
        """Проверка интернета тем же маршрутом, что и запросы к Яндексу
        (туннель поднят — через туннель, нет — напрямую): 204 от gstatic = интернет есть."""
        try:
            proxies = self.app.api.session_cdn.proxies or None
            resp = requests.get('http://www.gstatic.com/generate_204', proxies=proxies, timeout=10)
            return resp.status_code == 204
        except Exception:  # noqa: BLE001
            return False

    def _check_network_jidoka(self, api_path):
        """JIDOKA после 5 неудачных файлов подряд: проба CDN; при сетевом отказе —
        проверка интернета, пауза 300 с (прерываемая) и ОДНА повторная проба (вариант В).
        True = остановить конвейер, False = продолжить (счётчик сброшен в 0)."""
        if self._probe_cdn_alive(api_path):
            self.consecutive_failures = 0
            return False
        if not self._check_internet():
            self.app.log(f"{Colors.RED}[JIDOKA] Интернет недоступен. Остановка конвейера.{Colors.NC}", show_progress=True)
            return True
        self.app.log(f"{Colors.YELLOW}[JIDOKA] CDN недоступен, интернет работает. Пауза 300 сек, затем одна повторная проверка.{Colors.NC}", show_progress=True)
        self.app.stop_event.wait(timeout=300)
        if self._probe_cdn_alive(api_path):
            self.app.log("[JIDOKA] CDN ответил после паузы — продолжаем очередь.", show_progress=True)
            self.consecutive_failures = 0
            return False
        self.app.log(f"{Colors.RED}[JIDOKA] CDN не отвечает, интернет в порядке. Остановка конвейера: Яндекс недоступен.{Colors.NC}", show_progress=True)
        return True

    def _fill_download_slots(self, executor, futures, slot_counter, public_key):
        """№125-R2: подача очереди в слоты (тело внутреннего while из phase_3)."""
        while len(futures) < self.app.quantity_files:
            item = self.app.db.get_pending_item()
            # №105: ретраи failed-записей — в самом конце очереди
            if not item and self.app.failed_retry_list:
                item = self.app.failed_retry_list.pop(0)
            if not item: break
            api_path, local_path, yandex_size = item
            self.app.db.mark_as_downloading(api_path)
            slot_counter += 1
            slot_num = (slot_counter % self.app.quantity_files) + 1
            future = executor.submit(self.process_download_attempt, api_path, local_path, yandex_size, public_key, slot_num, self.app.quantity_files)
            futures[future] = (api_path, local_path)
        return slot_counter

    def phase_3_download_queue(self, public_key):
        self.public_key = public_key
        self.app.total_queue_count = self.app.db.get_queue_count(DownloadStatus.PENDING) + len(self.app.failed_retry_list)
        total_size = self.app.db.get_queue_total_size() + sum(r[2] for r in self.app.failed_retry_list)
        files_str = self.app.pluralize(self.app.total_queue_count, "файл", "файла", "файлов")
        q_str = self.app.pluralize(self.app.quantity_files, "файл", "файла", "файлов")
        self.app.log(f"=== СТУПЕНЬ 3: Скачивание ({files_str} на {self.app.human_readable_size(total_size)}, параллельных: {q_str}) ===")
        self.app.current_status = "[СТАТУС] Скачивание недостающих файлов"
        self.app.in_download_phase = True  # №114: индикатор живёт по флагу, а не по строке статуса

        with concurrent.futures.ThreadPoolExecutor(max_workers=self.app.quantity_files) as executor:
            futures: dict = {}
            slot_counter = 0
            while True:
                slot_counter = self._fill_download_slots(executor, futures, slot_counter, public_key)

                if not futures: break

                done, _ = concurrent.futures.wait(futures, timeout=5.0, return_when=concurrent.futures.FIRST_COMPLETED)

                for future in done:
                    api_path, local_path = futures.pop(future)
                    with self.app.stats_lock: self.app.stats['downloading'] -= 1
                    if self._handle_future_result(future, api_path, local_path, futures):
                        return

                self.app.check_status()
                # №125.П5: каденс 1800 с удалён — отчёт выгружается один раз, в _finalize_process_all

    def generate_failed_report(self, public_key):
        if not self.app.failed_downloads: return
        # №112: один файл за сессию (штамп старта), список накопительный, старые отчёты не затираются
        if not self.app.failed_report_path:
            session_stamp = self.app.start_time.strftime('%Y%m%d_%H%M%S')
            self.app.failed_report_path = f"/report/failed_{self.app.container_name}_{session_stamp}.txt"
        with open(self.app.failed_report_path, "w", encoding="utf-8") as f:
            f.write(f"=== ОТЧЕТ О ПРОБЛЕМНЫХ ФАЙЛАХ ===\nДата: {datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S')}\nВсего записей: {len(self.app.failed_downloads)}\n")
            # №125.П5: браузерная ссылка источника (параметр public_key), не прямая CDN-ссылка
            f.write(f"Публичная ссылка: {public_key}\n")
            f.write("Пометка: публикация принадлежит владельцу — ссылка может перестать действовать; воспользоваться сразу после окончания скачивания.\n\n")
            f.writelines(f"Локальный путь: {item['local_path']}\nПуть на Яндексе: {item['api_path']}\n---\n" for item in self.app.failed_downloads)
        self.app.chown_file(self.app.failed_report_path)
        self.app.log(f"[INFO] Сформирован отчет об ошибках: {self.app.failed_report_path} (записей: {len(self.app.failed_downloads)})")

    def _calculate_local_md5(self, local_path):
        h = hashlib.md5(usedforsecurity=False)
        try:
            with open(local_path, "rb") as f:
                while True:
                    chunk = f.read(CONFIG["CHUNK_SIZE"])
                    if not chunk: break
                    h.update(chunk)
            return h.hexdigest()
        except OSError as e:
            logger.error(f"[ОШИБКА] Не удалось прочитать файл: {e}")
            return None

    def _fetch_yandex_md5(self, selected):
        yandex_md5 = selected.get('md5')
        if not yandex_md5:
            logger.info("[INFO] MD5 отсутствует в кэше. Запрос к API...")
            resp = self.app.api.fetch_yandex_api("https://cloud-api.yandex.net/v1/disk/public/resources", {"public_key": self.app.link, "path": selected['api_path']})
            if not resp or 'md5' not in resp:
                logger.error("[ОШИБКА] Не удалось получить MD5 от Яндекса.")
                return None
            yandex_md5 = resp['md5']
        return yandex_md5

    def _get_local_md5_to_compare(self, local_path):
        local_md5_hex = self.app.db.get_md5(local_path)
        if local_md5_hex:
            logger.info(f"[INFO] Найден сохраненный MD5 в БД: {local_md5_hex}")
            if input("Использовать сохраненный MD5? (yes - использовать, no - пересчитать): ").lower() not in ['y','yes','д']:
                local_md5_hex = None
        if not local_md5_hex:
            logger.info("[INFO] Подсчет локального MD5 (это может занять время)...")
            local_md5_hex = self._calculate_local_md5(local_path)
            if not local_md5_hex: return None
            self.app.db.set_md5(local_path, local_md5_hex)
            logger.info("[INFO] Локальный MD5 сохранен в БД.")
        return local_md5_hex

    def find_md5_targets(self):
        exact, fuzzy = [], []
        c = self.app.db.conn.cursor()  # type: ignore[union-attr]
        c.execute("SELECT path, items FROM yandex_tree WHERE public_key=?", (self.app.link,))
        for path, items_str in c.fetchall():
            for item in json.loads(items_str):
                if item.get('type') == 'file':
                    mapped = self.app.api.map_yandex_item(item)
                    if mapped['name'] == self.app.md5_target or mapped['api_path'] == self.app.md5_target: exact.append(mapped)
                    elif self.app.md5_target.lower() in mapped['name'].lower(): fuzzy.append(mapped)
        return exact if exact else fuzzy

    def select_md5_target(self, targets):
        if len(targets) > 20:
            self.app.log(f"[ОШИБКА] По запросу найдено {len(targets)} файлов. Слишком много совпадений. Уточните имя файла.")
            return None
        if len(targets) == 1: return targets[0]
        self.app.log(f"[ВНИМАНИЕ] Найдено {len(targets)} файлов.")
        for i, f in enumerate(targets):
            self.app.log(f"  {i+1}. [{self.app.human_readable_size(f['size'])}] {f['api_path']}")
        try:
            return targets[int(input("Выберите номер: ")) - 1]
        except (ValueError, IndexError):
            self.app.log("[ОШИБКА] Неверный номер.")
            return None

    def check_md5(self):
        logger.info("=== РЕЖИМ ПРОВЕРКИ MD5 ===")
        c = self.app.db.conn.cursor()  # type: ignore[union-attr]
        c.execute("SELECT count(*) FROM yandex_tree WHERE public_key=?", (self.app.link,))
        if c.fetchone()[0] == 0:
            logger.error("[ОШИБКА] Кэш дерева пуст в БД. Сначала запустите скачивание или обновите кэш.")
            return False
        targets = self.find_md5_targets()
        if not targets:
            logger.error(f"[ОШИБКА] Файл '{self.app.md5_target}' не найден в кэше дерева.")
            return False
        selected = self.select_md5_target(targets)
        if not selected: return False
        logger.info(f"[INFO] Выбран файл: '{selected['name']}' ({selected['api_path']})")
        yandex_md5 = self._fetch_yandex_md5(selected)
        if not yandex_md5: return False
        logger.info(f"[INFO] MD5 Яндекса: {yandex_md5}")
        local_path = os.path.join(DOWNLOAD_DIR, selected['api_path'].lstrip('/'))
        if not os.path.exists(local_path):
            logger.error(f"[ОШИБКА] Локальный файл не найден: {local_path}")
            return False
        local_md5_hex = self._get_local_md5_to_compare(local_path)
        if not local_md5_hex: return False
        logger.info(f"[INFO] Локальный MD5: {local_md5_hex}")
        if local_md5_hex == yandex_md5:
            logger.info("[УСПЕХ] MD5 совпадает! Файл скачан без ошибок.")
        else:
            logger.error("[КРИТИЧНО] MD5 НЕ совпадает! Файл поврежден.")
        return True

# ==========================================
# КЛАСС: YadpylesosMain (Утилиты и Проверки)
# ==========================================
class YadpylesosMain:
    def _init_args(self):
        parser = argparse.ArgumentParser(description="Я.Д-Пылесос")
        parser.add_argument('link', nargs='?', default='', help="Ссылка Яндекс.Диска")
        parser.add_argument('total_files', type=int, nargs='?', default=0, help="Ожидаемое количество файлов")
        parser.add_argument('browser_choice', nargs='?', default='1', help="Профиль браузера")
        parser.add_argument('container_name', nargs='?', default='default', help="Имя контейнера")
        parser.add_argument('verbose_flag', nargs='?', default='0', help="Флаг подробного лога (1/0)")
        parser.add_argument('--db-stats', action='store_true', help="Вывести статистику БД и выйти")
        parser.add_argument('--db-check', action='store_true', help="Проверить целостность БД и выйти")
        parser.add_argument('--vacuum', action='store_true', help="Сжать и оптимизировать все базы данных (VACUUM)")
        parser.add_argument('--auth-status', action='store_true', help="Проверить статус авторизации (токен, куки) и выйти")
        parser.add_argument('--vpn-test', action='store_true', help="Проверить работоспособность VPN (поднять туннель и узнать IP)")
        parser.add_argument('--simulate-ban', action='store_true', help="Симулировать бан API для теста VPN")
        parser.add_argument('--refresh-cache', action='store_true', help="Принудительно обновить кэш дерева")
        parser.add_argument('--md5-target', default='', help="Проверить MD5 конкретного файла")
        parser.add_argument('--move-extra-path', default='', help="Перенос локальных файлов, удаленных с Яндекса, в указанную папку")
        parser.add_argument('--drop-failed', action='store_true', help="№105: удалить все failed-записи из БД перед прогоном (ручной сброс)")
        parser.add_argument('--build-queue', action='store_true', help="Создать список для скачивания без скачивания")
        parser.add_argument('--host-dest', default=DOWNLOAD_DIR, help="Локальный путь для сохранения файлов (внутри контейнера)")
        parser.add_argument('--docker-img', default='', help="№116: имя docker-образа — в первый блок лога")
        parser.add_argument('--num-threads', type=int, default=1, help="Количество потоков для скачивания одного файла")
        parser.add_argument('--quantity-files', type=int, default=1, help="Количество одновременных файлов для скачивания")
        parser.add_argument('--force-vpn', '--vpn', dest='force_vpn', action='store_true', help="Принудительно запускать VPN при старте")
        parser.add_argument('--homeostasis-off', action='store_true', help="Отключить гомеостаз")
        parser.add_argument('--ssl-off', action='store_true', help="Отключить проверку SSL-сертификатов (обход просроченных сертификатов Яндекса)")
        parser.add_argument('--manage', action='store_true', help="Запустить интерактивный менеджер ссылок (source_links.txt)")
        parser.add_argument('--trace-mem', action='store_true', help="Запуск профилировщика памяти (tracemalloc) для поиска утечек RAM")
        parser.add_argument('--trace-status', action='store_true', help="Вывод панели состояния (CPU, RAM, Диск, VPN) раз в 60 сек")
        parser.add_argument('--notify-tg', action='store_true', help="Отправить итоговый отчет в Telegram по завершении работы")
        parser.add_argument('--force', action='store_true', help="Принудительное скачивание (игнорировать архив)")
        parser.add_argument('--tg-login', action='store_true', help="Telegram: интерактивный логин (создание session)")
        parser.add_argument('--g-login', action='store_true', help="Google: OAuth-вход (S1/S2; сохраняет auth/g_token.json)")
        parser.add_argument('--tg-logout', action='store_true', help="Telegram: логаут (удаление session)")
        self.args = parser.parse_args()

    def __init__(self):
        self._init_args()
        self._validate_int_args()

        self.quantity_files = self.args.quantity_files
        self.link = self.args.link
        self.total_files = self.args.total_files

        self.browser_choice = self.args.browser_choice
        self.container_name = self.args.container_name
        safe_cname = self.container_name if self.container_name else 'default'
        self.db_file = os.path.join(DB_DIR, f"{safe_cname}.db")

        self.verbose = self.args.verbose_flag in ('1', '-v', '--verbose', 'true')
        self.refresh_cache = self.args.refresh_cache
        self.md5_target = self.args.md5_target
        # №117: канонизация (срез «//» и хвостовых слэшей) — сравнения по чистому пути
        self.move_extra_path = os.path.normpath(self.args.move_extra_path) if self.args.move_extra_path else ''
        self.build_queue_mode = self.args.build_queue
        self.host_dest = self.args.host_dest
        # №116: имя образа для первого блока лога (передаётся обёрткой)
        self.docker_img = self.args.docker_img or 'yadpylesos-slim'

        self.num_threads = self.args.num_threads

        self.multithread_size = CONFIG["MULTITHREAD_SIZE_MB"] * 1024 * 1024

        self.FORCE_VPN = self.args.force_vpn

        # К-48-финал: дефолт ДО ветки
        self.auth_status_msg = "Анонимный"
        self.auth_details_msg = ""
        self.yad_token = ''
        if os.path.exists(os.path.join(AUTH_DIR, '.auth_enabled')):
            token_file_path = os.path.join(AUTH_DIR, '.yad_token')
            if os.path.exists(token_file_path):
                try:
                    with open(token_file_path, 'r', encoding='utf-8') as f: self.yad_token = f.read().strip()
                except OSError: pass
        else:
            self.auth_status_msg = "Анонимный (отключено через --auth-disable)"

        self.cookie_file = os.path.join(AUTH_DIR, "ya.ru.txt")
        self._auth_check_cancelled = False

        self.stats = {'skipped': 0, 'downloaded': 0, 'errors': 0, 'transfer_errors': 0, 'retries': 0, 'files_seen': 0, 'dirs_seen': 0, 'downloaded_bytes': 0, 'zero_byte_created': 0, 'zero_byte_deleted': 0, 'moved_extra': 0, 'orphan_total': 0, 'api_time': 0.0, 'sleep_time': 0.0, 'cdn_time': 0.0, 'downloading': 0, 'queued_bytes': 0, 'in_progress_bytes': 0, 'io_latency_ms': 0.0, 'api_req_count': 0, 'peak_cpu_temp': 0.0, 'peak_load_avg': 0.0, 'peak_io_latency_ms': 0.0, 'current_file_total': 0, 'current_file_downloaded': 0, 'queued_missing': 0, 'queued_size_mismatch': 0, 'orphans_out_of_scope': 0}
        self.failed_downloads = []
        self.failed_report_path = None  # №112: путь единого failed-отчёта (создаётся при первой выгрузке)
        # №125.П5: last_report_time удалён вместе с каденсом выгрузки (отчёт — один, в конце)
        self.failed_records = {}
        self.failed_retry_list = []
        # №118: корни верхнего уровня листинга (скоуп поиска сирот)
        self.listing_roots = set()
        self.disk_full_abort = False
        self.last_log_time = time.time()
        self.last_cache_save_time = time.time()
        self.last_trace_time = time.time()
        self.last_trace_bytes = 0  # type: float
        self.current_status = "Инициализация"
        self.total_queue_count = 0
        self.in_download_phase = False  # №114: флаг фазы для индикатора
        self.homeostasis_off = self.args.homeostasis_off
        self.is_google_provider = False
        self.telemetry_provider = 'unknown'  # метка сессии в telemetry.db — ставит фабрика _resolve_provider
        self.simulate_ban = self.args.simulate_ban
        self.last_direct_summary = ''
        self.original_num_threads = self.num_threads
        self.original_quantity_files = self.quantity_files

        self.log_lock = threading.Lock()
        self.stats_lock = threading.Lock()
        self.stop_event = threading.Event()

        self.start_time = datetime.now().astimezone()  # №112: время старта сессии (штамп имени failed-отчёта)
        self.LOG_FILE = os.path.join(REPORT_DIR, f"{self.container_name}_{self.start_time.strftime('%Y%m%d_%H%M%S')}.txt")

        self._init_logging()

        self._init_core_components()

    def _init_logging(self):
        """№125-R3: два хендлера (консоль с цветами, файл — чистый текст + ANSI-фильтр №125.П6)."""
        logger.setLevel(logging.DEBUG)
        ch = logging.StreamHandler()
        ch.setLevel(logging.INFO if not self.verbose else logging.DEBUG)
        ch.setFormatter(ColorFormatter('[%(asctime)s] %(message)s', datefmt='%Y-%m-%d %H:%M:%S'))
        ch.addFilter(SecretFilter())
        logger.addHandler(ch)

        if not self._is_service_mode():
            fh = RotatingFileHandler(self.LOG_FILE, maxBytes=CONFIG["MAX_LOG_SIZE"], backupCount=CONFIG["MAX_LOG_FILES"], encoding='utf-8')
            fh.setLevel(logging.DEBUG)
            fh.setFormatter(logging.Formatter('[%(asctime)s] %(message)s', datefmt='%Y-%m-%d %H:%M:%S'))
            fh.addFilter(SecretFilter())
            fh.addFilter(AnsiStripFilter())  # №125.П6
            logger.addHandler(fh)

        if CONFIG_WARNING:  # config.yaml не разобран на импорте — фиксация в журнале сессии
            logger.warning(CONFIG_WARNING)

    def _validate_int_args(self):
        """№125-R3: числовые аргументы — валидация до старта (Zero Trust к вводу)."""
        if not 1 <= self.args.quantity_files <= 8:
            print("[КРИТИЧНО] --quantity-files должно быть от 1 до 8.")
            sys.exit(1)
        if not 1 <= self.args.num_threads <= 8:
            print("[КРИТИЧНО] --num-threads от 1 до 8")
            sys.exit(1)
        if self.args.total_files < 0:
            print(f"{Colors.RED}[КРИТИЧНО] total_files не может быть отрицательным. Установлено в 0.{Colors.NC}")
            self.args.total_files = 0

    def _init_core_components(self):
        """Инициализация БД, телеметрии, провайдера, сканера, движка, VPN, TG"""
        from telemetry import Telemetry
        from tgservice import TelegramService

        self.db = DatabaseManager(self.db_file)
        is_service_mode = self.args.db_stats or self.args.db_check or self.args.vacuum or self.args.auth_status or self.args.manage
        self.telemetry = None if is_service_mode else Telemetry(os.path.join(DB_DIR, 'telemetry.db'))

        self.api, self.is_video_provider = self._resolve_provider()
        self.scanner = ScannerAgent(self)
        self.engine = DownloadEngine(self)

        from vpnmanager import VpnManager
        self.vpn_manager = VpnManager(self, VPN_DIR, REPORT_DIR, self.stop_event)
        self.tg = TelegramService(self)

    def _resolve_provider(self):
        """Фабрика провайдеров по ссылке; канон tg-ввода: t.me/<канал> (https и без)"""
        if 't.me/' in self.link:
            channel = self.link.rstrip('/').split('t.me/')[-1].lstrip('@')
            self.link = f'tg:@{channel}'
            from apitelegram import TelegramArchiveProvider
            # Метка сессии для телеметрии (telemetry_provider) ставится здесь, где провайдер
            # известен точно: телеметрия брала её по флагам ядра и подписывала Telegram как yandex
            self.telemetry_provider = 'telegram'
            return TelegramArchiveProvider(self), False
        if self.link == 'direct_links':
            from apidirect import DirectAPIService
            return DirectAPIService(self), False
        if _YANDEX_LINK_RE.search(self.link):  # №125.П8
            from apicloudyandex import YandexAPIService
            self.telemetry_provider = 'yandex'
            return YandexAPIService(self), False
        if "drive.google.com" in self.link or "docs.google.com" in self.link:
            from apicloudegoogle import GoogleDriveAPIService
            self.is_google_provider = True
            self.telemetry_provider = 'google'
            return GoogleDriveAPIService(self), False
        if 'cloud.mail.ru' in self.link:
            # Заглушка Mail.ru: метка 'mailru' — своя строка в телеметрии; отказ на старте — в process_all
            from apicloudmail import MailAPIService
            self.telemetry_provider = 'mailru'
            return MailAPIService(self), False
        from apivideo import VideoAPIService
        self.telemetry_provider = 'video'
        return VideoAPIService(self), True

    def _is_service_mode(self):
        # А-6: g_login — сервисный (не создаёт лог-файл сессии)
        return any([self.args.db_stats, self.args.db_check, self.args.vacuum, self.args.auth_status, self.args.manage, self.args.vpn_test, self.args.tg_login, self.args.tg_logout, self.args.g_login])

    def chown_file(self, filepath):
        try:
            uid = os.getuid()
            gid = os.getgid()
            if os.stat(filepath).st_uid != uid:
                try:
                    os.chown(filepath, uid, gid)
                except PermissionError:
                    logger.warning(f"[ВНИМАНИЕ] Файл {filepath} принадлежит другому владельцу; chown без root невозможен. Проверьте права.")
                    return
            if os.path.isdir(filepath):
                os.chmod(filepath, 0o775)
            else:
                os.chmod(filepath, 0o664)
        except OSError as e:
            logger.error(f"[ОШИБКА CHOWN] {filepath}: {e}")

    def pluralize(self, n, one, few, many):
        if n % 10 == 1 and n % 100 != 11: return f"{n} {one}"
        elif 2 <= n % 10 <= 4 and not (12 <= n % 100 <= 14): return f"{n} {few}"
        else: return f"{n} {many}"

    def human_readable_size(self, size_bytes):
        if size_bytes == 0: return "0Б"
        size_name = ("Б", "КБ", "МБ", "ГБ", "ТБ", "ПБ")
        i = math.floor(math.log(size_bytes, 1024))
        return f"{round(size_bytes / math.pow(1024, i), 2)}{size_name[i]}"

    def get_progress_str(self):
        # №114: total_files (аргумент запуска) больше НЕ перезаписываем —
        # самозалипание знаменателя ломало шкалу N/M в else-ветке.
        if self.is_video_provider:
            # Видео-конвейер: N/M = files_seen/total_files; ✓/⬇ = downloaded/downloaded_bytes
            # (В-Г: bytes с диска; current_status видео не содержит "Скачивание" —
            # общий else-хвост читал skipped/queued_bytes, которых видео не пишет)
            done = self.stats['files_seen']
            files_str = f"{done}/{self.total_files}" if self.total_files > 0 else f"{done}/?"
            size_str = self.human_readable_size(self.stats['downloaded_bytes'])
            return f"📄{files_str} ✓{self.stats['downloaded']} 📁{self.stats['dirs_seen']} ⬇{size_str}"
        if self.in_download_phase:
            # №114: ветка скачивания выбирается флагом фазы: set_status из
            # обработчиков ошибок (TIMEOUT/CONNECTION) больше не уводит
            # индикатор в else-ветку до конца сессии.
            done = self.stats['downloaded'] + self.stats['downloading']
            files_str = f"{done}/{self.total_queue_count}" if self.total_queue_count > 0 else f"{done}/?"
            # В-В: bytes = downloaded_bytes (оба конвейера ведут это поле)
            size_str = self.human_readable_size(self.stats['downloaded_bytes'])
            return f"📄{files_str} ✓{self.stats['downloaded']} 📁{self.stats['dirs_seen']} ⬇{size_str}"
        else:
            done = self.stats['files_seen']
            # №106-4: аргумент total_files не передан — знаменатель исключаем
            files_str = f"{done}/{self.total_files}" if self.total_files > 0 else f"{done}"
            size_str = self.human_readable_size(self.stats['queued_bytes'])
            return f"📄{files_str} ✓{self.stats['skipped']} 📁{self.stats['dirs_seen']} ⬇{size_str}"

    def log(self, msg, show_progress=False):
        with self.log_lock:
            if show_progress: msg = f"{self.get_progress_str()} {msg}"
            logger.info(msg); self.last_log_time = time.time()

    def verbose_log(self, msg, show_progress=False):
        if self.verbose:
            with self.log_lock:
                if show_progress: msg = f"{self.get_progress_str()} {msg}"
                logger.info(msg)

    def set_status(self, new_status):
        if new_status != self.current_status:
            self.current_status = new_status; self.last_log_time = time.time()
            self.log(f"{self.current_status}", show_progress=True)

    def check_status(self):
        self.check_homeostasis()
        if time.time() - self.last_log_time > CONFIG["STATUS_LOG_INTERVAL"]:
            if not self.verbose: self.log(f"{self.current_status}", show_progress=True)
            self.last_log_time = time.time()
        if time.time() - self.last_cache_save_time > CONFIG["CACHE_SAVE_INTERVAL"]:
            # Кэш-сохранение — метод провайдера (Яндекс); гард для прочих провайдеров
            if hasattr(self.api, 'save_cache'):
                self.api.save_cache(self)
            # ADR tg: конвейер без БД — conn None, любые БД-операции пропускаем
            if self.db.conn is not None:
                self.db.commit()
                try: self.db.conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
                except sqlite3.DatabaseError: pass
            self.last_cache_save_time = time.time()
        if self.args.trace_status and time.time() - self.last_trace_time > CONFIG["TRACE_INTERVAL"]:
            self._print_trace_status()
            self.last_trace_time = time.time()

    def _print_trace_status(self):
        load1 = "Н/Д"
        try:
            with open("/proc/loadavg", "r") as f: load1 = f.read().split()[0]
            with self.stats_lock:
                self.stats['peak_load_avg'] = max(self.stats['peak_load_avg'], float(load1))
        except OSError: pass

        temp_cpu = "Н/Д"
        try:
            with open("/sys_thermal_cpu", "r") as f: temp_val = float(f.read().strip()) / 1000
            temp_cpu = f"{temp_val:.1f}°C"
            with self.stats_lock:
                self.stats['peak_cpu_temp'] = max(self.stats['peak_cpu_temp'], temp_val)
        except (FileNotFoundError, ValueError): pass

        mem_str = self._get_host_memory()
        cpu_freq = self._get_cpu_freq()
        disk_str = self._get_disk_info()

        bytes_now = self.stats['downloaded_bytes']
        bytes_diff = bytes_now - self.last_trace_bytes
        speed_mb = (bytes_diff / (60 * 1024 * 1024)) if bytes_diff > 0 else 0
        self.last_trace_bytes = bytes_now
        total_gb = bytes_now / (1024 * 1024 * 1024)

        io_lat = self.stats.get('io_latency_ms', 0.0)
        api_req = self.stats.get('api_req_count', 0)
        avg_api_ms = (self.stats['api_time'] / api_req * 1000) if api_req > 0 else 0

        vpn_status, vpn_server = self._get_vpn_status_str()

        logger.info(f"[СТАТУС 60с] ЦП: {temp_cpu} ({cpu_freq} МГц) | Нагрузка: {load1} | Потоки: {self.num_threads}/{self.quantity_files}")
        logger.info(f"[СТАТУС 60с] ОЗУ (NAS): {mem_str} | Диск: Свободно {disk_str} | I/O: {io_lat:.0f} мс")
        curr_file_dl = self.stats.get('current_file_downloaded', 0)
        curr_file_tot = self.stats.get('current_file_total', 0)
        file_str = f"{self.human_readable_size(curr_file_dl)}/{self.human_readable_size(curr_file_tot)}" if curr_file_tot > 0 else "Н/Д"

        logger.info(f"[СТАТУС 60с] Сеть: Ск {speed_mb:.1f} МБ/с | Файл: {file_str} | API: {avg_api_ms:.0f} мс | Всего: {total_gb:.2f} ГБ")
        logger.info(f"[СТАТУС 60с] VPN: {vpn_status} | Сервер: {vpn_server}")

    def _get_vpn_status_str(self):
        if not (self.vpn_manager.process and self.vpn_manager.process.poll() is None):
            return "ВЫКЛ", "Н/Д"
        return "АКТИВЕН", self.vpn_manager.active_server_name

    def _get_host_memory(self):
        try:
            mem_total = mem_free = 0
            with open("/proc/meminfo", "r") as f:
                for line in f:
                    if line.startswith("MemTotal:"): mem_total = int(line.split()[1])
                    elif line.startswith("MemAvailable:"): mem_free = int(line.split()[1])
            mem_used_mb = (mem_total - mem_free) / 1024
            mem_total_mb = mem_total / 1024
            return f"{mem_used_mb:.0f} / {mem_total_mb:.0f} МБ"
        except OSError:
            return "Н/Д"

    def _get_cpu_freq(self):
        try:
            with open("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq", "r") as f:
                return int(f.read().strip()) // 1000
        except (FileNotFoundError, ValueError, OSError):
            return "Н/Д"

    def _get_disk_info(self):
        try:
            stat = os.statvfs(DOWNLOAD_DIR)
            free_bytes = stat.f_bavail * stat.f_frsize
            free_pct = (stat.f_bavail / stat.f_blocks) * 100 if stat.f_blocks > 0 else 0
            free_str = self.human_readable_size(free_bytes)
            return f"{free_str} ({free_pct:.1f}%) | Иноды: {stat.f_favail}"
        except OSError:
            return "Н/Д"

    def adaptive_pause(self, file_size):
        if file_size == 0: return
        t = time.time()
        if file_size < 1024 * 1024: self.stop_event.wait(timeout=random.uniform(0.5, 1.5))
        else: self.stop_event.wait(timeout=max(1.0, random.gauss(self.api.current_api_pause, 1.0)))
        with self.stats_lock: self.stats['sleep_time'] += time.time() - t

    def sanitize_filename(self, name):
        name = name.replace('/', '_').replace('\\', '_').replace('\0', '_').replace('"', '')
        name = "".join(c for c in name if c.isspace() or not unicodedata.category(c).startswith('C'))
        name_base, ext = os.path.splitext(name)
        while len(name.encode('utf-8')) > 250:
            if name_base:
                name_base = name_base[:-1]
                name = name_base + ext
            else:
                ext = ext[:-1]
                name = ext
        return name.strip(' .')

    def check_apoptosis(self, error):
        err_str = str(error).lower()
        if any(m in err_str for m in ("read-only file system", "no space left", "disk quota exceeded", "file too large")):
            self.log(f"{Colors.RED}[КРИТИЧНО: АПОПТОЗ] {error}. Завершение работы для защиты данных.{Colors.NC}")
            if hasattr(self.api, 'save_cache'):
                self.api.save_cache(self)
            raise SystemExit(str(error))

    def _check_required_dirs(self):
        for d in [DB_DIR, REPORT_DIR, DOWNLOAD_DIR]:
            if not os.path.isdir(d): os.makedirs(d, exist_ok=True)
            if not os.access(d, os.W_OK):
                print(f"[КРИТИЧНО] Нет прав на запись в {d}")
                sys.exit(1)

    def _cleanup_old_logs(self):
        days = CONFIG["LOG_RETENTION_DAYS"]
        now = time.time()
        log_patterns = ["batch_*.txt", "failed_*", "*_*.txt", "*_*.txt.*"]
        for pattern in log_patterns:
            for filepath in glob.glob(os.path.join(REPORT_DIR, pattern)):
                if "vpn_audit.log" in filepath or "bgutil_provider" in filepath or "telemetry" in filepath: continue
                try:
                    if now - os.path.getmtime(filepath) > days * 86400:
                        os.remove(filepath)
                except OSError: pass

    def _check_video_engine_update(self):
        days = CONFIG["VIDEO_ENGINE_UPDATE_DAYS"]
        if days < 0: return

        marker_file = os.path.join(DB_DIR, '.video_engine_updated')
        needs_update = True
        if os.path.exists(marker_file) and (time.time() - os.path.getmtime(marker_file)) < (days * 86400):
            needs_update = False
        if not needs_update: return

        logger.info("[INFO] Проверка обновлений видео-движка (yt-dlp)...")
        if self._update_video_engine(subprocess):
            try:
                with open(marker_file, 'w') as f: f.write(str(time.time()))
                logger.info("[УСПЕХ] yt-dlp проверен/обновлен.")
            except OSError as e:
                logger.warning(f"[ВНИМАНИЕ] Не удалось записать маркер обновления: {e}")
        else:
            logger.warning("[ВНИМАНИЕ] Обновление yt-dlp не выполнено. Попробуем при следующем запуске.")

    def _start_pot_provider(self):
        """Поднимает bgutil PO-провайдер (Node, порт 4416) и ждёт порт в рамках бюджета
        POT_START_TIMEOUT (сек, .env; по умолчанию 60 — раньше было жёстко 15). Процесс упал —
        ожидание прекращается сразу, не дожидаясь конца бюджета."""
        import socket
        pot_log = os.path.join(REPORT_DIR, 'bgutil_provider.log')
        try:
            self._pot_log = open(pot_log, 'a', encoding='utf-8')
            provider = subprocess.Popen(
                ['node', '/opt/bgutil/build/main.js'],
                stdout=self._pot_log, stderr=subprocess.STDOUT,
                start_new_session=True)
            self._pot_provider_process = provider
        except OSError as e:
            logger.warning(f"[ВНИМАНИЕ] PO-провайдер не запущен: {e}")
            self._pot_provider_process = None  # type: ignore[assignment]
            return
        budget = CONFIG["POT_START_TIMEOUT"]
        deadline = time.monotonic() + budget
        while True:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(1)
                if s.connect_ex(('127.0.0.1', 4416)) == 0:
                    logger.info(f"[ИНФО] PO-провайдер активен (bgutil, :4416), бюджет запуска {budget} с.")
                    return
            if provider.poll() is not None:
                logger.warning(f"[ВНИМАНИЕ] PO-провайдер завершился при запуске (код {provider.returncode}). "
                               f"Журнал: {pot_log}. Сессия продолжится без PO-токена.")
                self._pot_provider_process = None  # type: ignore[assignment]
                return
            if time.monotonic() >= deadline:
                logger.warning(f"[ВНИМАНИЕ] PO-провайдер не открыл порт за {budget} с. "
                               f"Журнал: {pot_log}. Сессия продолжится без PO-токена.")
                return
            # Ожидание прерывается сигналом остановки: docker stop не ждёт остаток бюджета
            if self.stop_event.wait(0.5):
                logger.warning("[ВНИМАНИЕ] Остановка по сигналу: ожидание PO-провайдера прервано.")
                return

    def _pypi_reachable(self):
        try:
            requests.get('https://pypi.org/simple/yt-dlp/', timeout=3)
            return True
        except requests.exceptions.RequestException:
            return False

    def _update_video_engine(self, subprocess):
        """Обновление yt-dlp: probe PyPI -> туннель -> graceful 'отложено'"""
        if self._pypi_reachable():
            result = subprocess.run([sys.executable, '-m', 'pip', 'install', '--user', '-U', 'yt-dlp'],
                                    capture_output=True, text=True, check=False)
            return self._interpret_pip_result(result)
        if self.vpn_manager.ensure('update'):
            result = subprocess.run([sys.executable, '-m', 'pip', 'install', '--user', '-U',
                                     '--proxy', self.vpn_manager.http_proxy_url, 'yt-dlp'],
                                    capture_output=True, text=True, check=False)
            ok = self._interpret_pip_result(result)
            self.vpn_manager.release('update')
            return ok
        logger.warning("[ВНИМАНИЕ] PyPI недоступен, туннель не поднялся. Обновление отложено, работа продолжается.")
        return False

    def _interpret_pip_result(self, result):
        if result.returncode == 0:
            return True
        logger.warning(f"[ВНИМАНИЕ] pip вернул код {result.returncode}. Попробуем при следующем запуске.")
        return False

    def preflight_check(self):
        """№125.П2: молчаливый 'пройдена' -> перечень фактически проверенного (наблюдаемость)"""
        self._check_required_dirs()
        dirs_ok = "каталоги (db/report/download) доступны на запись"
        try: os.chmod("/db", 0o700)
        except OSError: pass
        self._cleanup_old_logs()
        inodes_ok = "иноды не проверялись"
        try:
            statvfs = os.statvfs(DOWNLOAD_DIR)
            if statvfs.f_favail < 1000:
                print(f"{Colors.RED}[КРИТИЧНО] Недостаточно инодов: {statvfs.f_favail}{Colors.NC}")
                raise SystemExit(1)
            inodes_ok = f"свободных инодов: {statvfs.f_favail} (порог 1000)"
        except OSError: pass
        net_ok = "сеть не проверялась"
        try:
            requests.get('https://ya.ru', timeout=3)
            net_ok = "сеть доступна (ya.ru)"
        except requests.exceptions.RequestException:
            print(f"{Colors.RED}[КРИТИЧНО] Нет сетевого соединения (ya.ru недоступен).{Colors.NC}")
            raise SystemExit(1)
        logger.info(f"[INFO] Предстартовая проверка: {dirs_ok}; {inodes_ok}; {net_ok}.")

    def detect_disk_type(self):
        try:
            stat = os.stat(DOWNLOAD_DIR)
            dev = f"{os.major(stat.st_dev)}:{os.minor(stat.st_dev)}"
            with open(f"/sys/dev/block/{dev}/queue/rotational", "r") as f:
                rotational = f.read().strip()
            if rotational == "0": return "SSD"
            else: return "HDD"
        except OSError:
            return "Unknown"

    def _check_disk_space_and_inodes(self):
        try:
            statvfs = os.statvfs(DOWNLOAD_DIR)
            free_space = statvfs.f_bavail * statvfs.f_frsize
            free_inodes = statvfs.f_favail
        except OSError as e:
            logger.error(f"[КРИТИЧНО] Ошибка проверки диска: {e}")
            raise SystemExit(1)
        queue_size = self.db.get_queue_total_size()
        queue_count = self.db.get_queue_count('pending')
        if queue_count > free_inodes:
            logger.error(f"[КРИТИЧНО] Недостаточно инодов! В очереди: {queue_count}, свободно: {free_inodes}")
            raise SystemExit(1)
        if queue_size > free_space:
            logger.error(f"[КРИТИЧНО] Недостаточно места! В очереди: {self.human_readable_size(queue_size)}, свободно: {self.human_readable_size(free_space)}")
            raise SystemExit(1)
        if free_space > 0 and queue_size / free_space > 0.95:
            logger.warning("[ВНИМАНИЕ] После скачивания останется менее 5% свободного места на диске!")
        if free_inodes > 0 and queue_count / free_inodes > 0.95:
            logger.warning("[ВНИМАНИЕ] После скачивания останется менее 5% свободных инодов!")

    def _adjust_homeostasis_limits(self, load1, temp_cpu):
        temp_high = CONFIG["TEMP_CPU_HIGH"]
        temp_low = CONFIG["TEMP_CPU_LOW"]
        load_high = CONFIG["LOAD_HIGH"]
        load_low = CONFIG["LOAD_LOW"]
        io_lat_threshold = CONFIG["IO_LATENCY_THRESHOLD_MS"]

        cpu_freq = self._get_cpu_freq()
        io_lat = self.stats.get('io_latency_ms', 0.0)

        overheated = (load1 > load_high) or (temp_cpu > temp_high) or (isinstance(cpu_freq, int) and cpu_freq < 1000)
        io_stressed = io_lat > io_lat_threshold

        if overheated or io_stressed:
            self._apply_throttle(load1, temp_cpu, io_lat)
        elif (load1 < load_low) and (temp_cpu < temp_low):
            self._apply_cooldown(load1, temp_cpu)

    def _apply_throttle(self, load1, temp_cpu, io_lat=0):
        if self.quantity_files > 1:
            self.log(f"[ВНИМАНИЕ] Гомеостаз: Перегрузка (Load: {load1}, Temp: {temp_cpu}°C, I/O: {io_lat:.0f}мс). Снижаем кол-во файлов до 1.")
            self.quantity_files = 1
        elif self.num_threads > 1:
            self.log(f"[ВНИМАНИЕ] Гомеостаз: Перегрузка (Load: {load1}, Temp: {temp_cpu}°C, I/O: {io_lat:.0f}мс). Снижаем потоки до 1.")
            self.num_threads = 1
        else:
            self.engine.current_cdn_pause = min(self.engine.MAX_CDN_PAUSE, self.engine.current_cdn_pause * 1.2)

    def _apply_cooldown(self, load1, temp_cpu):
        if self.num_threads == 1 and self.original_num_threads > 1:
            self.log(f"[INFO] Гомеостаз: Остывание (Load: {load1}, Temp: {temp_cpu}°C). Восстанавливаем потоки ({self.original_num_threads}).")
            self.num_threads = self.original_num_threads
        elif self.quantity_files == 1 and self.original_quantity_files > 1:
            self.log(f"[INFO] Гомеостаз: Остывание (Load: {load1}, Temp: {temp_cpu}°C). Восстанавливаем файлы ({self.original_quantity_files}).")
            self.quantity_files = self.original_quantity_files
        else:
            self.engine.current_cdn_pause = max(self.engine.MIN_CDN_PAUSE, self.engine.current_cdn_pause - 0.1)

    def check_homeostasis(self):
        if self.homeostasis_off: return
        try:
            with open("/proc/loadavg", "r") as f: load1 = float(f.read().split()[0])
            temp_cpu = 0.0
            try:
                with open("/sys_thermal_cpu", "r") as f: temp_cpu = float(f.read().strip()) / 1000
            except (FileNotFoundError, ValueError): pass
            self._adjust_homeostasis_limits(load1, temp_cpu)
        except (OSError, ValueError): pass

    # --- БД-команды и auth-статус ---

    def _print_db_stats_for_file(self, db_path):
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
            c = conn.cursor()
            c.execute("PRAGMA busy_timeout = 5000")
            c.execute("SELECT count(*) FROM local_files"); local = c.fetchone()[0]
            c.execute("SELECT count(*) FROM download_queue WHERE status=?", (DownloadStatus.DOWNLOADED,)); dl = c.fetchone()[0]
            c.execute("SELECT count(*) FROM download_queue WHERE status=?", (DownloadStatus.PENDING,)); pend = c.fetchone()[0]
            tree = 0
            for tree_table in ("yandex_tree", "google_tree", "mail_tree"):
                try:
                    c.execute(f"SELECT count(*) FROM {tree_table}")
                    tree += c.fetchone()[0]
                except sqlite3.OperationalError:
                    pass
            print(f"БД: {os.path.basename(db_path)}")
            print(f"  Локальных файлов: {local} | Папок в кэше: {tree} | Скачано: {dl} | В очереди: {pend}")
            conn.close()
        except sqlite3.OperationalError as e:
            err = str(e).lower()
            reason = "занята другим процессом" if "locked" in err or "busy" in err else f"ошибка чтения: {e}"
            print(f"БД: {os.path.basename(db_path)} ({reason})")

    def handle_cli_modes(self):
        if self.args.db_stats:
            self._run_db_command("=== СТАТИСТИКА БАЗ ДАННЫХ ===", self._print_db_stats_for_file)
            sys.exit(0)
        if self.args.db_check:
            self._run_db_command("=== ПРОВЕРКА БД ===", self._check_db_integrity_for_file)
            sys.exit(0)
        if self.args.vacuum:
            self._run_db_command("=== ОПТИМИЗАЦИЯ БД (VACUUM) ===", self._vacuum_db_file)
            sys.exit(0)

    def _run_db_command(self, title, action_func):
        db_files = glob.glob(os.path.join(DB_DIR, '*.db'))
        if not db_files:
            print("Базы данных не найдены.")
            return
        print(title)
        for f in db_files:
            if "telemetry.db" in f and action_func == self._print_db_stats_for_file:
                self._print_telemetry_stats(f)
            elif os.path.isfile(f):
                action_func(f)

    def _print_telemetry_stats(self, db_path):
        limit = CONFIG["DB_STATS_LIMIT"]
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
            c = conn.cursor()  # type: ignore[union-attr]
            c.execute("PRAGMA busy_timeout = 5000")
            print(f"\nБД: {os.path.basename(db_path)} (по {limit} последних сессий на провайдера)")
            # Провайдеры — из самой БД: в списке были зашиты только Яндекс и видео,
            # сессии Google и Telegram в вывод не попадали
            try:
                c.execute("SELECT DISTINCT provider FROM api_sessions ORDER BY provider")
                providers = [row[0] for row in c.fetchall()]
            except sqlite3.OperationalError:
                providers = []  # таблицы нет — об этом скажет строка ниже
            if not providers:
                print("  Записей пока нет.")
            for provider in providers:
                self._print_provider_sessions(c, provider, limit)
            try:
                c2 = conn.cursor()  # type: ignore[union-attr]
                c2.execute("SELECT event, count(*) FROM video_events GROUP BY event ORDER BY 2 DESC")
                for ev, cnt in c2.fetchall():
                    print(f"  События {ev}: {cnt}")
            except sqlite3.OperationalError:
                print("  (таблица video_events ещё не создана — ни одной видео-сессии после обновления)")
            conn.close()  # type: ignore[union-attr]
        except sqlite3.OperationalError as e:
            err = str(e).lower()
            if "locked" in err or "busy" in err:
                print(f"БД: {os.path.basename(db_path)} (занята другим процессом)")
            else:
                print(f"БД: {os.path.basename(db_path)} (ошибка чтения: {e})")

    @staticmethod
    def _print_provider_sessions(c, provider, limit):
        try:
            c.execute("""SELECT timestamp, provider, auth_mode, total_requests, total_bans,
                          avg_response_time_ms, peak_cpu_temp, peak_load_avg, peak_io_latency_ms
                          FROM api_sessions WHERE provider = ? ORDER BY timestamp DESC LIMIT ?""", (provider, limit))
        except sqlite3.OperationalError:
            print(f"  [{provider}] таблица сессий недоступна")
            return
        rows = c.fetchall()
        if not rows:
            print(f"  [{provider}] Записей пока нет.")
            return
        print(f"  --- {provider} ---")
        for row in rows:
            ts, prov, auth, req, bans, api_ms, cpu_temp, load_avg, io_lat = row
            print(f"  [{ts}] Auth: {auth} | Запросов: {req} | Банов: {bans} | ЦП: {cpu_temp:.1f}°C | Нагрузка: {load_avg:.1f} | I/O: {io_lat:.0f}мс | API: {api_ms}мс")

    def _collect_run_flags(self):
        """№116: строка активных флагов запуска."""
        flags = []
        if self.refresh_cache: flags.append('--refresh-cache')
        if self.build_queue_mode: flags.append('--build-queue')
        if self.args.drop_failed: flags.append('--drop-failed')
        if self.FORCE_VPN: flags.append('--vpn')
        if self.args.ssl_off: flags.append('--ssl-off')
        if self.args.notify_tg: flags.append('--notify-tg')
        return ' '.join(flags) if flags else '-'

    def _log_devices_mode(self):
        """№116: устройства /download и карантина + ожидаемый режим переноса."""
        try:
            dest_dev = os.stat(DOWNLOAD_DIR).st_dev
            q_dev = os.stat(self.move_extra_path).st_dev if self.move_extra_path else dest_dev
            mode = "rename (одна ФС, мгновенно)" if dest_dev == q_dev else "copy (разные ФС, медленно)"
            logger.info(f"[ПУСК] Устройства: {DOWNLOAD_DIR} dev={dest_dev}, карантин dev={q_dev} → перенос: {mode}")
        except OSError as e:
            logger.warning(f"[ПУСК] Устройства не определены: {e}")

    def _host_quarantine_path(self):
        """№125.П1: хост-путь карантина для [ПУСК] — реверс ремапа №110.
        Обёртка (--move-extra-path) передаёт контейнерный путь /download/<rel>, если
        карантин лежит внутри папки скачивания, иначе путь совпадает с хост-пути.
        Внутри /download заменим префикс на host_dest; наружу — вернуть как есть."""
        if not self.move_extra_path:
            return ''
        if self.move_extra_path.startswith(DOWNLOAD_DIR + '/'):
            rel = self.move_extra_path[len(DOWNLOAD_DIR) + 1:]
            return os.path.join(self.host_dest, rel)
        return self.move_extra_path

    def _log_run_parameters(self):
        """№116: параметры запуска — самым первым блоком лога (наблюдаемость инцидентов)."""
        logger.info("=== ПАРАМЕТРЫ ЗАПУСКА ===")
        # №125.П1: только хост-пути и имя контейнера; контейнерные пути (/download и ремап
        # №110) не информативны, наименование образа не несёт информации о запуске
        logger.info(f"[ПУСК] Контейнер: {self.container_name}")
        logger.info(f"[ПУСК] Ссылка: {self.link}")
        logger.info(f"[ПУСК] Назначение: {self.host_dest}")
        logger.info(f"[ПУСК] Карантин: {self._host_quarantine_path() or 'не задан'}")
        logger.info(f"[ПУСК] Потоки: {self.num_threads} | Параллельно файлов: {self.quantity_files}")
        logger.info(f"[ПУСК] Ожидаемое количество файлов: {self.total_files or 'не задано'}")
        logger.info(f"[ПУСК] Флаги: {self._collect_run_flags()}")
        self._log_devices_mode()
        try:
            db_size = os.path.getsize(self.db_file)
            logger.info(f"[ПУСК] БД: {self.db_file} ({self.human_readable_size(db_size)})")
        except OSError:
            logger.info(f"[ПУСК] БД: {self.db_file} (новая, будет создана)")

    def log_startup_info(self):
        if self.FORCE_VPN: self.log("[INFO] VPN модуль: Принудительный режим (весь трафик API через VPN).")
        self.log(f"[INFO] Режим авторизации: {self.auth_status_msg}")
        if self.auth_details_msg:
            self.log(f"[INFO] {self.auth_details_msg}")

        t_str_mt = self.pluralize(self.num_threads, "поток", "потока", "потоков")
        if self.num_threads == 1:
            self.log("[INFO] Многопоточность: 1 поток")
        else:
            self.log(f"[INFO] Многопоточность: {self.num_threads} {t_str_mt} (порог: {self.multithread_size//(1024*1024)} МБ)")

        self.log(f"[INFO] Параллельное скачивание: {self.quantity_files} файл(ов) одновременно")

    def _vacuum_db_file(self, db_path):
        try:
            # А-21: busy_timeout перед VACUUM (занятая БД ждёт, не падает)
            conn = sqlite3.connect(db_path, timeout=5)
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("VACUUM")
            conn.close()
            print(f"БД: {os.path.basename(db_path)} - успешно сжата.")
        except sqlite3.OperationalError as e:
            print(f"БД: {os.path.basename(db_path)} - ошибка (занята?): {e}")

    def _handle_auth_status(self):
        if self.link:
            self._handle_deep_check()
        else:
            self._handle_full_audit()

    def _handle_deep_check(self):
        print("=== ПРОВЕРКА АВТОРИЗАЦИИ (Глубокая проверка) ===")
        if self.link.startswith('tg:') or 't.me/' in self.link:
            self._print_telegram_auth_status()
            return
        if _YANDEX_LINK_RE.search(self.link):  # №125.П8
            self._print_yandex_auth_status()
            return
        if "drive.google.com" in self.link or "docs.google.com" in self.link:
            from apicloudegoogle import GoogleDriveAPIService
            self._deep_check_with_vpn(GoogleDriveAPIService(self))
            return
        from apivideo import VideoAPIService
        self._deep_check_with_vpn(VideoAPIService(self))

    def _deep_check_with_vpn(self, provider):
        if self.FORCE_VPN:
            print("\n[INFO] Запрос на VPN. Поднимаю туннель для проверки...")
            if not self.vpn_manager.ensure('force'):
                print(f"{Colors.RED}[ОШИБКА]{Colors.NC} Не удалось поднять VPN. Проверка отменена.")
                self._auth_check_cancelled = True
                return
        provider.check_auth_status(self.link)
        if self.FORCE_VPN:
            self.vpn_manager.stop()

    def _handle_full_audit(self):
        print("=== ПРОВЕРКА АВТОРИЗАЦИИ (Полный аудит) ===")
        is_auth_enabled = os.path.exists(os.path.join(AUTH_DIR, '.auth_enabled'))
        print(f"Режим OAuth 2.0 для Яндекс {'активен' if is_auth_enabled else 'не активен'}.")

        print("\n--- Яндекс ---")
        self._print_yandex_auth_status()

        print("\n--- Видео-провайдеры ---")
        print("Для проверки cookies по видеопровайдерам требуется указание ссылок в аргументах.")
        print("Запустите команду повторно для конкретного сайта yadpylesos --auth-status 'https://youtube.com/watch?v=123'")

        cookie_files = glob.glob(os.path.join(AUTH_DIR, '*.txt'))
        video_cookies = [f for f in cookie_files if os.path.basename(f) != os.path.basename(self.cookie_file) and not os.path.basename(f).startswith('.')]

        if not video_cookies:
            print("\n[i] Файлы cookies для видео-сайтов не найдены.")
        else:
            for f in video_cookies:
                domain = os.path.basename(f).replace('.txt', '')
                print(f"\n[i] {domain} (cookies): Найдены.")
                print(f"[i] {domain} (cookies): Автопроверка невозможна. Укажите ссылку вручную.")

        tg_count = self._print_telegram_auth_status()

        print("\n--- Итог ---")
        total_found = (1 if os.path.exists(os.path.join(AUTH_DIR, '.yad_token')) else 0) + \
                      (1 if os.path.exists(self.cookie_file) else 0) + \
                      len(video_cookies) + tg_count
        print(f"Найдено файлов: {total_found}.")

    def _print_telegram_auth_status(self):
        print("\n--- Telegram ---")
        found = 0
        # Путь сессии — из провайдера (SESSION_FILE): тот же файл проверяют process_archive и телеметрия.
        # Импорт здесь, а не в шапке: ядро импортирует apitelegram (и pyrogram) только для Telegram-режимов
        from apitelegram import TelegramArchiveProvider
        if os.path.exists(TelegramArchiveProvider.SESSION_FILE):
            found += 1
            print("[+] Telegram (session): Найдена. Логин выполнен.")
        else:
            print("[-] Telegram (session): Не найдена. Выполните: ./yadpylesos --tg-login --vpn")
        if os.path.exists(os.path.join(AUTH_DIR, 'tg_api.json')):
            found += 1
            print("[+] Telegram (API-креды): Найдены — архивирование каналов доступно.")
        else:
            print("[-] Telegram (API-креды): tg_api.json не найден — архивирование недоступно.")
        if os.path.exists(os.path.join(AUTH_DIR, 'tg_config.yaml')):
            found += 1
            print("[+] Telegram (уведомления): tg_config.yaml найден.")
        else:
            print("[-] Telegram (уведомления): tg_config.yaml не найден — уведомления отключены.")
        return found

    def _print_yandex_auth_status(self):
        if os.path.exists(os.path.join(AUTH_DIR, '.yad_token')):
            self._print_token_status()
        else:
            print("[-] Яндекс (Токен): Не найден.")
        if os.path.exists(self.cookie_file):
            self._print_cookies_status()
        else:
            print("[-] Яндекс (cookies): Не найдены.")

    def _print_token_status(self):
        token_path = os.path.join(AUTH_DIR, '.yad_token')
        if not os.path.exists(token_path):
            print("\nOAuth Токен: Не найден.")
            return
        print("\nOAuth Токен: Обнаружен.")
        print("Выполняется запрос к API Яндекса с использованием OAuth токена...")
        try:
            with open(token_path, 'r', encoding='utf-8') as f:
                token = f.read().strip()
            sess = requests.Session()
            sess.headers.update({'Authorization': f'OAuth {token}'})
            resp = sess.get('https://cloud-api.yandex.net/v1/disk/', timeout=10)
            self._print_api_response_status(resp)
        except requests.exceptions.RequestException as e:
            print(f"[ОШИБКА] Сбой сети: {e}")

    def _print_cookies_status(self):
        cookie_path = self.cookie_file
        if not os.path.exists(cookie_path):
            print("\nCookies: Не найдены.")
            return
        print("\nCookies: Обнаружены.")
        print("Выполняется запрос к API Яндекса с использованием Cookies...")
        try:
            sess = requests.Session()
            sess.cookies = http.cookiejar.MozillaCookieJar(cookie_path)  # type: ignore[assignment]
            sess.cookies.load(ignore_discard=True)  # type: ignore[attr-defined]
            resp = sess.get('https://cloud-api.yandex.net/v1/disk/', timeout=10)
            self._print_api_response_status(resp)
        except (http.cookiejar.LoadError, OSError, requests.exceptions.RequestException) as e:
            print(f"[ОШИБКА] Сбой сети или ошибка загрузки куков: {e}")

    def _print_api_response_status(self, resp):
        if resp.status_code == 200:
            print("[УСПЕХ] Валидны (200 OK).")
        elif resp.status_code == 401:
            print("[ОШИБКА] Невалидны (401).")
        else:
            print(f"[ВНИМАНИЕ] Неожидаемый ответ: {resp.status_code}")

    def _check_db_integrity_for_file(self, db_path):
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
            c = conn.cursor()
            c.execute("PRAGMA busy_timeout = 5000")
            c.execute("PRAGMA integrity_check")
            res = c.fetchone()[0]
            print(f"БД: {os.path.basename(db_path)} - " + ("ОК" if res == "ok" else "ОШИБКА"))
            conn.close()
        except sqlite3.OperationalError:
            print(f"БД: {os.path.basename(db_path)} - занята другим процессом")

    # --- Конвейеры ---

    def _run_video_pipeline(self, public_key, dest):
        """Полный видео-конвейер: VPN, обновление движка, PO-провайдер, скачивание"""
        self._init_vpn()
        # А-11: антихрупкость — видео-конвейер наследует опыт (как Яндекс)
        self.db.load_global_state(self)
        self._check_video_engine_update()
        self.api.preflight_api_check()
        self._start_pot_provider()
        logger.info("=== ЗАПУСК ВИДЕО-СКАЧИВАНИЯ ===")
        video_ok = self.api.process_video_download(public_key, dest)
        self._finalize_process_all(public_key)
        if not video_ok:
            raise SystemExit(f"Видео-движок завершился с ошибкой. {self.api.last_video_error or 'Подробности в логе контейнера.'}")
        return True

    def _run_google_provider(self, public_key, dest):
        """№125-R6: google-конвейер (из process_all — снижение сложности метода)."""
        self._init_vpn()
        self.api.preflight_api_check()
        logger.info("=== ЗАПУСК GOOGLE-СКАЧИВАНИЯ ===")
        gid = self.api._extract_id(self.link)
        if not gid:
            logger.error("[ОШИБКА GOOGLE] ID не распознан в ссылке.")
            return False
        if '/folders/' in self.link:
            ok = self.api.process_folder_link(gid, dest)
        else:
            ok = self.api.process_file_link(gid, dest)
        self._finalize_process_all(public_key)
        return ok and not self.disk_full_abort

    def process_all(self, public_key, dest=DOWNLOAD_DIR):
        self._log_run_parameters()  # №116: параметры запуска — первый блок лога
        self._cleanup_old_logs()

        self.handle_cli_modes()

        # Провайдер-заглушка (Mail.ru): отказ на старте (этап 12, §1). Причина — в журнале, при --notify-tg
        # и в Telegram (переводит TelegramService, ключ — текст причины), код выхода 1
        unsupported = getattr(self.api, 'UNSUPPORTED', None)
        if unsupported:
            logger.critical(f"[КРИТИЧНО] {self.tg._translate_error(unsupported)}")
            raise SystemExit(unsupported)

        if self.md5_target:
            self.db.init_db()
            self.api.load_cache(self)
            raise SystemExit(0 if self.engine.check_md5() else 1)

        self.log_startup_info()
        self.preflight_check()

        if self.link.startswith('tg:'):
            # ADR tg: конвейер без БД
            return self._run_telegram_pipeline(self.link[3:], dest)

        self.db.init_db()

        if self.link == 'direct_links':
            self._init_vpn()
            self.api.preflight_api_check()
            logger.info("=== ЗАПУСК ПРЯМЫХ ССЫЛОК ===")
            ok = self.api.process_direct_links(dest)
            self._finalize_process_all(public_key)
            return ok

        if self.is_google_provider:
            return self._run_google_provider(public_key, dest)

        if self.is_video_provider:
            return self._run_video_pipeline(public_key, dest)

        return self._run_yandex_pipeline(public_key, dest)

    def _run_yandex_pipeline(self, public_key, dest):
        """Полный Яндекс-конвейер: префлайт, VPN, уборка, фазы 1-3, финализация"""
        self.api.preflight_api_check()
        self._init_vpn()

        logger.info("=== ЗАПУСК СКАЧИВАНИЯ ===")

        self._log_disk_type_warnings()

        self.scanner.orbital_garbage_collector(dest)
        self.db.load_global_state(self)
        self.scanner.cleanup_interrupted_files()

        c = self.db.conn.cursor()  # type: ignore[union-attr]
        # №105.6: очередь пересоздаётся каждый прогон, но failed-записи не удаляются автоматически
        c.execute("DELETE FROM download_queue WHERE status != ?", (DownloadStatus.FAILED,))
        if self.args.drop_failed:
            dropped = c.execute("SELECT count(*) FROM download_queue WHERE status=?", (DownloadStatus.FAILED,)).fetchone()[0]
            c.execute("DELETE FROM download_queue WHERE status=?", (DownloadStatus.FAILED,))
            logger.info(f"[БД] --drop-failed: удалено failed-записей: {dropped}")
        self.db.conn.commit()  # type: ignore[union-attr]

        res = self.scanner.phase_1_and_2_build_queue(public_key, dest)
        if res is None:
            self._finalize_process_all(public_key)
            return False

        if self.build_queue_mode:
            logger.info("[УСПЕХ] Ступень 3 отменена (--build-queue). Очередь в БД.")
            self._finalize_process_all(public_key)
            return True

        if not self.refresh_cache:
            self._check_disk_space_and_inodes()
            if self.db.get_queue_count('pending') > 0:
                self.engine.phase_3_download_queue(public_key)
            else:
                logger.info("[INFO] Очередь пуста. Все файлы на месте.")

        self._finalize_process_all(public_key)
        return not self.disk_full_abort

    def _run_telegram_pipeline(self, channel, dest):
        self._init_vpn()
        self.api.preflight_api_check()
        logger.info(f"=== АРХИВИРОВАНИЕ TELEGRAM-КАНАЛА: {channel} ===")
        ok = self.api.process_archive(channel, dest)
        self._finalize_process_all(channel)
        return ok

    def _init_vpn(self):
        if self.FORCE_VPN:
            if self.vpn_manager.ensure('force'):
                self.vpn_manager.attach_http(
                    *filter(None, (getattr(self.api, 'session_api', None),
                                   getattr(self.api, 'session_cdn', None))))
                self.log("[INFO] VPN модуль: Принудительный режим (весь трафик через VPN).")
            else:
                raise SystemExit("vpn tunnel test failed")
        else:
            self.log("[INFO] VPN модуль: Конфигурация обнаружена. Режим: По требованию.")

    def _log_disk_type_warnings(self):
        disk_type = self.detect_disk_type()
        if disk_type == "SSD" and self.quantity_files == 1:
            logger.info("[INFO] Обнаружен SSD. Для ускорения рекомендуется использовать --quantity-files=3")
        elif disk_type == "HDD" and self.quantity_files > 1:
            logger.warning(f"[ВНИМАНИЕ] Обнаружен HDD. Параллельная скачка ({self.quantity_files} файлов) может снизить производительность диска.")

    def _finalize_process_all(self, public_key):
        # №112: финальная выгрузка единого отчёта (короткая сессия = одна запись, каденс не успел сработать)
        if self.failed_downloads:
            self.engine.generate_failed_report(public_key)
        # Кэш-сохранение — метод провайдера (Яндекс); гард для прочих провайдеров
        if hasattr(self.api, 'save_cache'):
            self.api.save_cache(self)
        # ADR tg: conn может быть None (конвейер без init_db) — гард
        if self.db.conn is not None:
            self.db.save_global_state(self)
            # №105.1: чистка очереди после скачивания, перед удалением контейнера
            # (pending/downloaded удаляются; failed-записи сохраняются всегда)
            if not self.build_queue_mode:
                try: self.db.conn.execute("DELETE FROM download_queue WHERE status != ?", (DownloadStatus.FAILED,))
                except sqlite3.DatabaseError: pass
            # №32: commit + wal_checkpoint перееехали сюда из signal_handler
            self.db.conn.commit()
            try: self.db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.DatabaseError: pass

    def signal_handler(self, _sig, _frame):
        self.log("[ВНИМАНИЕ] Получен сигнал остановки. Прерывание ожиданий...")
        self.stop_event.set()
        self.in_download_phase = False  # №114: финальные строки — не веткой скачивания
        self.set_status("[СТАТУС] Остановка по сигналу")
        # №32: тяжёлые операции (save_cache/commit/wal_checkpoint) — не в обработчике сигнала:
        # сохранение делает _finalize_process_all из run() при перехвате SystemExit.
        # К-52: остановка != успех
        raise SystemExit("Session stopped by signal (SIGTERM): download queue incomplete")

    def _run_service_modes(self):
        """Служебные режимы: каждый завершает процесс своим кодом"""
        from sourcemanager import SourceManager
        signal.signal(signal.SIGINT, signal.default_int_handler)
        if self.args.manage:
            SourceManager(self).run_cli()
            sys.exit(0)
        if self.args.auth_status:
            self._handle_auth_status()
            sys.exit(1 if self._auth_check_cancelled else 0)
        if self.args.vpn_test:
            print(f"{Colors.CYAN}=== ТЕСТ VPN-МОДУЛЯ (Все сервера) ==={Colors.NC}")
            self.vpn_manager.test_all_servers()
            sys.exit(0)
        if self.args.tg_login or self.args.tg_logout:
            self._run_tg_service_mode()
        if self.args.g_login:
            from apicloudegoogle import GoogleDriveAPIService
            provider = GoogleDriveAPIService(self)
            ok = provider.oauth_login()
            sys.exit(0 if ok else 1)

    def _run_tg_service_mode(self):
        from apitelegram import TelegramArchiveProvider
        provider = TelegramArchiveProvider(self)
        if self.args.tg_login:
            self._run_tg_login_mode(provider)
        else:
            self._run_tg_logout_mode(provider)

    def _run_tg_login_mode(self, provider):
        if self.FORCE_VPN:
            if not self.vpn_manager.ensure('tg-login'):
                print(f"{Colors.RED}[ОШИБКА]{Colors.NC} Не удалось поднять VPN. Логин отменён.")
                sys.exit(1)
        try:
            login_ok = provider.auth_login()
        finally:
            self.vpn_manager.stop()
        sys.exit(0 if login_ok else 1)

    def _run_tg_logout_mode(self, provider):
        if self.FORCE_VPN:
            if not self.vpn_manager.ensure('force'):
                print(f"{Colors.RED}[ОШИБКА]{Colors.NC} Не удалось поднять VPN. Logout не выполнен.")
                sys.exit(1)
        try:
            provider.auth_logout()
        finally:
            self.vpn_manager.stop()
        sys.exit(0)

    def _exit_code_from_system_exit(self, e):
        """№125-R7: код выхода и критическое сообщение при SystemExit (№32)."""
        exit_code = e.code if isinstance(e.code, int) else 1
        if exit_code != 0:
            msg = str(e.code) if isinstance(e.code, str) and e.code else "Скрипт остановлен сигналом или критической ошибкой"
            return exit_code, msg
        return exit_code, ""

    def _log_failure(self, e):
        """§9: сбой — причина (критической строкой) и стек (следующей строкой) в журнал и консоль.
        Возвращает исходный текст причины: его переведёт TelegramService — один раз, при отправке.
        Перевод и здесь, и в tgservice давал «Неперехваченная ошибка: Неперехваченная ошибка: …»."""
        raw = str(e) or repr(e)
        translated_err = self.tg._translate_error(raw)
        # Стек — строкой, а не через exc_info: SecretFilter маскирует секреты в тексте
        # сообщения, а в traceback, приложенном через exc_info, — нет.
        logger.critical(f"[КРИТИЧНО] {translated_err}")
        logger.error(traceback.format_exc().rstrip())
        return raw

    def run(self):
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, self.signal_handler)

        # Сервисный режим завершается через SystemExit — он проходит мимо except Exception дальше,
        # как и раньше: без финализации (строки телеметрии и уведомления у сервисных режимов нет).
        try:
            self._run_service_modes()
        except Exception as e:  # noqa: BLE001
            # Сбой сервисного режима (--tg-login без tg_api.json, --g-login, --manage, --vpn-test):
            # раньше стек улетал в stderr мимо журнала. Финализация как у сбоя сессии, но строки
            # в телеметрии нет — сервисный режим сессией не является.
            self.telemetry = None
            self._finalize_execution(1, self._log_failure(e))

        exit_code = 1
        critical_error = ""
        try:
            exit_code = 0 if self.process_all(self.link, DOWNLOAD_DIR) else 1
            if self.disk_full_abort:
                critical_error = "No space left on device: download stopped"
            self._print_final_report()
        except BrokenPipeError:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
            exit_code = 0
        except SystemExit as e:
            # №32: штатное сохранение (кэш/БД/wal) при остановке по сигналу — здесь, не в обработчике
            self._finalize_process_all(self.link)
            exit_code, critical_error = self._exit_code_from_system_exit(e)
        except Exception as e:  # noqa: BLE001
            critical_error = self._log_failure(e)
        finally:
            self._finalize_execution(exit_code, critical_error)

    def _print_final_report(self):
        # №125.П4: дублирующий \n давал пустую строку перед заголовком в каждой записи лога
        logger.info("=== ИТОГОВЫЙ ОТЧЕТ ===")
        logger.info(f"Увидено файлов: {self.stats['files_seen']}")
        # №125.П4: «есть на диске» — причина пропуска, а не «пропущено вообще»
        logger.info(f"Пропущено файлов (есть на диске): {self.stats['skipped']}")
        logger.info(f"Скачано файлов: {self.stats['downloaded']}")
        logger.info(f"Размер: {self.human_readable_size(self.stats['downloaded_bytes'])}")
        logger.info(f"Ошибок: {self.stats['errors']}")
        # №125.П4: failed-отчёт уже выгружен в _finalize_process_all — сюда только ссылка на него
        if self.failed_downloads:
            logger.info(f"Отчёт об ошибках: {self.failed_report_path} (записей: {len(self.failed_downloads)})")
        try:
            pending_left = self.db.get_queue_count(DownloadStatus.PENDING)
            # №125.П4: pluralize уже возвращает число вместе со словом — без повторного {pending_left}
            logger.info(f"В очереди осталось: {self.pluralize(pending_left, 'файл', 'файла', 'файлов')}")
        except Exception:  # noqa: BLE001
            logger.info("В очереди осталось: н/д")

        orphan_count = self.stats.get('orphan_total', 0)
        if orphan_count > 0 and not self.move_extra_path:
            logger.warning(f"\n[ВНИМАНИЕ] Количество файлов, отсутствующих по ссылке: {orphan_count}")
            report_file = self.stats.get('orphan_report', '')
            if report_file:
                logger.warning(f"[ВНИМАНИЕ] Перечень файлов: {report_file}")
            logger.warning("[ВНИМАНИЕ] Запустите скрипт повторно, указав папку для карантина (--move-extra='/путь/'), для переноса файлов и их анализа.")
        else:
            moved = self.stats.get('moved_extra', 0)
            logger.info(f"Файлов для карантина: {orphan_count} | Успешно перенесено: {moved}")

        api_m, api_s = divmod(int(self.stats['api_time']), 60)
        sl_m, sl_s = divmod(int(self.stats['sleep_time']), 60)
        cdn_m, cdn_s = divmod(int(self.stats['cdn_time']), 60)
        logger.info(f"Время API: {api_m}м {api_s}с | Время CDN: {cdn_m}м {cdn_s}с | Время сна: {sl_m}м {sl_s}с")

    def _finalize_execution(self, exit_code, critical_error):
        if self.telemetry and self.link != 'direct_links':
            self.telemetry.finalize_session(self)

        self._dump_trace_mem()

        if self.args.notify_tg:
            err_to_send = critical_error if exit_code == 1 else ""
            self.tg.send_telegram_notification(exit_code == 0, err_to_send)

        self.vpn_manager.stop()

        if self.telemetry:
            self.telemetry.close()

        sys.exit(exit_code)

    def _dump_trace_mem(self):
        import tracemalloc
        if self.args.trace_mem and tracemalloc.is_tracing():
            snapshot = tracemalloc.take_snapshot()
            top_stats = snapshot.statistics('lineno')
            print(f"\n{Colors.CYAN}=== ТОП-10 ПОТРЕБИТЕЛЕЙ ПАМЯТИ (--trace-mem) ==={Colors.NC}")
            filtered_stats = [stat for stat in top_stats if 'yadpylesos.py' in str(stat.traceback)]
            for stat in filtered_stats[:10]:
                print(f"[{stat.size // 1024} KiB] {stat.count} blocks")
                for line in stat.traceback.format():
                    print(f"    {line.strip()}")
            print(f"{Colors.CYAN}============================================={Colors.NC}")
            tracemalloc.stop()

if __name__ == "__main__":
    try:
        app = YadpylesosMain()
    except Exception as e:  # noqa: BLE001
        # §9: сбой в конструкторе (до run(), где тот же приём в except Exception) — причина и стек
        # в журнал и консоль, код 1. Штатные отказы на старте идут через SystemExit и проходят мимо.
        # Уведомление в Telegram отсюда невозможно: отправитель (self.tg) создаётся в конструкторе.
        # Маскировка явная: до _init_logging у логгера нет хендлеров с SecretFilter.
        logger.critical(f"[КРИТИЧНО] Сбой при инициализации сессии: {mask_secrets(' '.join(str(e).split()))}")
        logger.error(mask_secrets(traceback.format_exc().rstrip()))
        sys.exit(1)
    app.run()
