import os
import sqlite3
import threading

from yadpylesos import CONFIG, logger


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

    def finalize_video_session(self, requests_count, bans, avg_ms):
        if not self.conn: return
        auth_mode = 'cookies' if os.path.exists('/auth/youtube.com.txt') else 'anonymous'
        try:
            with self._lock:
                c = self.conn.cursor()
                c.execute("""INSERT INTO api_sessions VALUES (
                    datetime('now'), 'video', '', ?, ?, ?, ?, 0.0, 0.0, 0.0
                )""", (auth_mode, requests_count, bans, avg_ms))
                self.conn.commit()
        except sqlite3.Error as e:
            logger.warning(f"[ТЕЛЕМЕТРИЯ] Ошибка записи video-сессии: {e}")

    def finalize_session(self, app):
        if not self.conn: return
        try:
            with self._lock:
                provider, auth_mode = self._get_session_context(app)
                avg_api_ms = (app.stats['api_time'] / app.stats['api_req_count'] * 1000) if app.stats['api_req_count'] > 0 else 0
                self._insert_session_record(app, provider, auth_mode, avg_api_ms)
                self.conn.commit()
        except sqlite3.Error as e:
            logger.warning(f"[ТЕЛЕМЕТРИЯ] Ошибка записи сессии: {e}")

    def _get_session_context(self, app):
        provider = self._provider_name(app)
        auth_mode = self._auth_mode(app, provider)
        return provider, auth_mode

    @staticmethod
    def _provider_name(app):
        if getattr(app, 'is_google_provider', False):
            return "google"
        if app.is_video_provider:
            return "video"
        return "yandex"

    @staticmethod
    def _auth_mode(app, provider):
        if provider == "google":
            return "oauth" if os.path.exists('/auth/g_token.json') else "api_key"
        if provider != "yandex":
            domain = app.link.replace('www.', '').replace('m.', '')
            if 'youtube.com' in domain or 'youtu.be' in domain:
                domain = 'youtube.com'
            return "cookies" if os.path.exists(f'/auth/{domain}.txt') else "anonymous"
        if app.yad_token:
            return "oauth"
        return "cookies" if os.path.exists(app.cookie_file) else "anonymous"

    def _insert_session_record(self, app, provider, auth_mode, avg_api_ms):
        c = self.conn.cursor()  # type: ignore[union-attr]
        c.execute("""INSERT INTO api_sessions VALUES (
            datetime('now'), ?, ?, ?, ?, ?, ?, ?, ?, ?
        )""", (
            provider, app.link, auth_mode, app.stats['api_req_count'], app.stats['retries'],
            int(avg_api_ms), app.stats.get('peak_cpu_temp', 0), app.stats.get('peak_load_avg', 0),
            app.stats.get('peak_io_latency_ms', 0)
        ))

    def close(self):
        if self.conn:
            self.conn.close()
