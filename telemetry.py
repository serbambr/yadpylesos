import os
import sqlite3
import threading

from yadpylesos import AUTH_DIR, CONFIG, logger


class Telemetry:
    """Глобальная БД телеметрии (telemetry.db). Q42: vpn_events исключена из модели."""

    def __init__(self, db_path):
        self.db_path = db_path
        self.conn: sqlite3.Connection | None = None
        # К-22: conn шарится между потоками — сериализация обязательна (включая init)
        self._lock = threading.Lock()
        try:
            self.conn = sqlite3.connect(db_path, check_same_thread=False)
            self._init_db()
            self._cleanup_old_records()
        except sqlite3.Error as e:
            logger.error(f"[ТЕЛЕМЕТРИЯ] Ошибка инициализации: {e}")
            self.conn = None

    def _init_db(self):
        with self._lock:
            c = self.conn.cursor()  # type: ignore[union-attr]
            c.execute("""CREATE TABLE IF NOT EXISTS api_sessions (
                timestamp TEXT, provider TEXT, link TEXT, auth_mode TEXT,
                total_requests INTEGER, total_bans INTEGER, avg_response_time_ms INTEGER,
                peak_cpu_temp REAL, peak_load_avg REAL, peak_io_latency_ms REAL
            )""")
            c.execute("CREATE TABLE IF NOT EXISTS video_events (timestamp TEXT, event TEXT)")
            self.conn.commit()  # type: ignore[union-attr]

    def _cleanup_old_records(self):
        days = CONFIG["TELEMETRY_RETENTION_DAYS"]
        try:
            with self._lock:
                c = self.conn.cursor()  # type: ignore[union-attr]
                c.execute("DELETE FROM api_sessions WHERE timestamp < datetime('now', ?)", (f'-{days} days',))
                c.execute("DELETE FROM video_events WHERE timestamp < datetime('now', ?)", (f'-{days} days',))
                self.conn.commit()  # type: ignore[union-attr]
        except sqlite3.Error: pass

    def log_video_event(self, event):
        if not self.conn: return
        try:
            with self._lock:
                c = self.conn.cursor()
                c.execute("INSERT INTO video_events VALUES (datetime('now'), ?)", (event,))
                self.conn.commit()
        except sqlite3.Error as e:
            logger.warning(f"[ТЕЛЕМЕТРИЯ] Ошибка записи video_event: {e}")

    def finalize_session(self, app):
        """Одна строка на сессию — в конце сессии. Метку провайдера ставит фабрика
        (app.telemetry_provider): по флагам ядра Telegram определялся как yandex, а видео
        писало вторую строку из apivideo (finalize_video_session) — теперь строка одна."""
        if not self.conn: return
        try:
            with self._lock:
                provider = app.telemetry_provider
                requests, bans, avg_ms = self._session_counters(app, provider)
                self._insert_session_record(app, provider, self._auth_mode(app, provider), requests, bans, avg_ms)
                self.conn.commit()
        except sqlite3.Error as e:
            logger.warning(f"[ТЕЛЕМЕТРИЯ] Ошибка записи сессии: {e}")

    @staticmethod
    def _session_counters(app, provider):
        """Запросы, баны и среднее время — в единицах самого провайдера: видео — попытки
        скачивания и 429 от yt-dlp, Telegram — обработанные сообщения и FloodWait (аналог 429),
        остальные — API-запросы ядра."""
        if provider == 'video':
            return app.api.video_attempts, app.api.video_bans, app.api.video_avg_ms
        if provider == 'telegram':
            return app.api.tg_requests, app.api.tg_bans, app.api.tg_avg_ms
        requests = app.stats['api_req_count']
        avg_ms = int(app.stats['api_time'] / requests * 1000) if requests > 0 else 0
        return requests, app.stats['retries'], avg_ms

    @classmethod
    def _auth_mode(cls, app, provider):
        """Режим авторизации строки телеметрии: диспетчер по метке провайдера и по одному
        помощнику на провайдера. Прежний монолит радон оценивал в 11 (ранг C).
        Для меток yandex, google, telegram и video результат прежний."""
        if provider == 'yandex':
            return cls._auth_yandex(app)
        if provider == 'google':
            return cls._auth_google()
        if provider == 'telegram':
            return cls._auth_telegram(app)
        if provider == 'mailru':
            return 'none'  # провайдер-заглушка: авторизации нет, сессия отказывает на старте
        return cls._auth_video(app)

    @staticmethod
    def _auth_yandex(app):
        if app.yad_token:
            return "oauth"
        return "cookies" if os.path.exists(app.cookie_file) else "anonymous"

    @staticmethod
    def _auth_google():
        return "oauth" if os.path.exists(os.path.join(AUTH_DIR, 'g_token.json')) else "api_key"

    @staticmethod
    def _auth_telegram(app):
        # путь сессии — у провайдера (TelegramArchiveProvider.SESSION_FILE, единственное место);
        # без файла канал не архивируется. Импорт apitelegram сюда невозможен: нужен pyrogram
        session_file = app.api.SESSION_FILE
        return "session" if os.path.exists(session_file) else "none"

    @staticmethod
    def _auth_video(app):
        # метка video и любые прочие значения: куки домена ссылки, youtube — одним именем
        domain = app.link.replace('www.', '').replace('m.', '')
        if 'youtube.com' in domain or 'youtu.be' in domain:
            domain = 'youtube.com'
        return "cookies" if os.path.exists(os.path.join(AUTH_DIR, f'{domain}.txt')) else "anonymous"

    def _insert_session_record(self, app, provider, auth_mode, requests, bans, avg_ms):
        c = self.conn.cursor()  # type: ignore[union-attr]
        c.execute("""INSERT INTO api_sessions VALUES (
            datetime('now'), ?, ?, ?, ?, ?, ?, ?, ?, ?
        )""", (
            provider, app.link, auth_mode, requests, bans,
            avg_ms, app.stats.get('peak_cpu_temp', 0), app.stats.get('peak_load_avg', 0),
            app.stats.get('peak_io_latency_ms', 0)
        ))

    def close(self):
        if self.conn:
            self.conn.close()
