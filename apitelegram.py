import asyncio
import glob
import json
import os
import shutil
import time
import traceback

from pyrogram import Client

from yadpylesos import AUTH_DIR, CONFIG, BaseCloudProvider, logger

API_FILE = os.path.join(AUTH_DIR, 'tg_api.json')
SESSION_NAME = 'tg_session'
WORKDIR = AUTH_DIR


class TelegramArchiveProvider(BaseCloudProvider):
    """Провайдер Telegram-архива: дедуп «в лоб» по диску (ADR tg: без БД, без истории, без курсора).
    Ссылка: t.me/<канал>. VPN поднимается ядром (_init_vpn) — провайдер использует работающий SOCKS."""

    _MEDIA_EXT = {
        'PHOTO': '.jpg',
        'VIDEO': '.mp4',
        'ANIMATION': '.mp4',
        'AUDIO': '.mp3',
        'VOICE': '.ogg',
        'VIDEO_NOTE': '.mp4',
        'STICKER': '.webp',
    }

    _MIME_EXT = {
        'application/pdf': '.pdf',
        'application/zip': '.zip',
        'application/x-rar-compressed': '.rar',
        'text/plain': '.txt',
        'image/png': '.png',
        'image/jpeg': '.jpg',
        'application/epub+zip': '.epub',
    }

    # Единственное место пути сессии: отсюда его берут auth_logout, process_archive и режим
    # авторизации в telemetry.py (_auth_mode) — раньше там был свой литерал '/auth/tg_session.session'
    SESSION_FILE = os.path.join(WORKDIR, f'{SESSION_NAME}.session')

    def __init__(self, app):
        super().__init__(app)
        self.api_id, self.api_hash = self._load_api_creds()
        # Контракт ядра: save_global_state читает current_api_pause у любого провайдера
        self.current_api_pause = 1.0
        # Счётчики сессии для телеметрии: «запрос» — обработанное сообщение канала (выдача истории
        # и скачивание медиа), «бан» — FloodWait (аналог 429), tg_api_time — время обработки
        # сообщений без паузы между ними
        self.tg_requests = 0
        self.tg_bans = 0
        self.tg_api_time = 0.0

    @property
    def tg_avg_ms(self):
        """Среднее время обработки сообщения, мс. Считается на момент записи строки сессии —
        верно и для сессии, оборванной сигналом или сбоем."""
        return int(self.tg_api_time / self.tg_requests * 1000) if self.tg_requests else 0

    @staticmethod
    def _load_api_creds():
        with open(API_FILE, 'r', encoding='utf-8') as f:
            creds = json.load(f)
        return int(creds['api_id']), creds['api_hash']

    # --- Контракт ядра (заглушки) ---

    def preflight_api_check(self):
        logger.info("[INFO] Провайдер Telegram-архива активирован.")

    def fetch_yandex_api(self, url, params): pass

    # --- Прокси из сервиса ---

    def _get_pyrogram_proxy(self):
        return self.app.vpn_manager.socks_proxy()

    # --- Auth (login/logout) — через ядро ---

    def auth_login(self):
        proxy = self._get_pyrogram_proxy()
        if proxy is None:
            logger.error("[КРИТИЧНО] APITelegram недоступен, попробуйте использовать VPN.")
            return False

        logger.info("[ИНФО] Управляемый вход: код без таймаута, r — повторная отправка, q — отмена.")

        async def _login():
            from pyrogram.errors import SessionPasswordNeeded
            client = Client(SESSION_NAME, api_id=self.api_id, api_hash=self.api_hash, workdir=WORKDIR, proxy=proxy)
            await client.connect()
            try:
                phone = (await asyncio.to_thread(input, "Номер телефона (+7XXXXXXXXXX): ")).strip()
                sent = await client.send_phone_number_code(phone)
                code_hash = self._log_sent_code(sent, "Код запрошен")
                me = await self._managed_code_dialog(client, phone, code_hash, SessionPasswordNeeded)
                name = f"{me.first_name or ''} {me.last_name or ''}".strip()
                logger.info(f"[УСПЕХ] Авторизован как: {name} (@{me.username}) id={me.id}")
                return True
            finally:
                await self._quiet_client_stop(client)

        try:
            return asyncio.run(_login())
        except KeyboardInterrupt:
            self._cleanup_failed_session()
            logger.error("[КРИТИЧНО] Вход прерван (Ctrl+C). Файлы сессии очищены — повторите --tg-login.")
            return False
        except Exception as e:  # noqa: BLE001
            self._cleanup_failed_session()
            logger.error(f"[КРИТИЧНО] Вход не выполнен: {e}. Файлы сессии очищены — повторите --tg-login.")
            # §9: стек сбоя — следующей строкой в журнал и консоль (SecretFilter маскирует секреты в тексте)
            logger.error(traceback.format_exc().rstrip())
            return False

    async def _managed_code_dialog(self, client, phone, code_hash, pwd_exc):
        """Цикл код/2FA: q — отмена (RuntimeError), r — повторная отправка"""
        while True:
            entry = (await asyncio.to_thread(input, "Код (r — отправить повторно, q — отмена): ")).strip()
            if entry.lower() == 'q':
                raise RuntimeError("отменено пользователем (q)")
            if entry.lower() == 'r':
                code_hash = await self._resend_code(client, phone, code_hash)
                continue
            if not entry.isdigit():
                print("Код состоит только из цифр.")
                continue
            me = await self._try_sign_in(client, phone, code_hash, entry, pwd_exc)
            if me is not None:
                return me

    async def _resend_code(self, client, phone, code_hash):
        try:
            sent = await client.resend_phone_number_code(phone, code_hash)
            return self._log_sent_code(sent, "Повторная отправка")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[ВНИМАНИЕ] Повторная отправка не выполнена: {e}")
        return code_hash

    async def _try_sign_in(self, client, phone, code_hash, code, pwd_exc):
        try:
            return await client.sign_in(phone, code_hash, code)
        except pwd_exc:
            pwd = (await asyncio.to_thread(input, "2FA-пароль: ")).strip()
            await client.check_password(pwd)
            return await client.get_me()
        except Exception as e:  # noqa: BLE001
            print(f"Код не принят: {e}. Введите заново или r для повторной отправки.")
            return None

    @staticmethod
    def _log_sent_code(sent, label):
        """Аудит ответа (repr объекта) + возврат phone_code_hash"""
        logger.info(f"[DIAG] {label}: {sent!r}")
        return getattr(sent, 'phone_code_hash', None) or ''

    @staticmethod
    async def _quiet_client_stop(client):
        try:
            await client.stop()
        except Exception:  # noqa: BLE001
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001
                pass

    def _cleanup_failed_session(self):
        """Удаление артефактов недописанной сессии (session + journal/wal/shm)"""
        for path in glob.glob(os.path.join(WORKDIR, f'{SESSION_NAME}.session*')):
            try:
                os.remove(path)
            except OSError:
                pass

    def auth_logout(self):
        """Logout: probe → серверный отзыв → удаление файла. Файл живёт, пока отзыв не подтверждён."""
        session_path = self.SESSION_FILE
        if not os.path.exists(session_path):
            logger.info("[ИНФО] Session-файл отсутствует — серверного отзыва не требуется.")
            return True
        channel = self._logout_channel()
        if channel is None:
            logger.error("[КРИТИЧНО] APITelegram недоступен, попробуйте использовать VPN.")
            logger.warning("[ВНИМАНИЕ] Файл сессии СОХРАНЁН (серверный отзыв не выполнен).")
            return False
        ok = False
        try:
            ok = asyncio.run(self._revoke_own_session(channel))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[ВНИМАНИЕ] Серверный отзыв не выполнен: {e}.")
        self._cleanup_failed_session()
        if ok:
            logger.info("[УСПЕХ] Серверная сессия отозвана, файл удалён. Требуется повторный --tg-login.")
        else:
            logger.info("[УСПЕХ] Файл сессии удалён (серверную запись погасит Telegram по неактивности).")
            logger.warning("[ВНИМАНИЕ] Само-отзыв (ResetAuthorization) невозможен для текущей сессии (протокол MTProto).")
            logger.info("[ИНФО] При желании завершите сессию вручную: Telegram → Settings → Devices.")
        return True

    def _logout_channel(self):
        """Канал отзыва: туннель (при --vpn) либо прямой (probe). None = API недоступен"""
        proxy = self._get_pyrogram_proxy()
        if proxy is not None:
            return proxy
        if self.app.tg._tg_api_direct_reachable():
            logger.info("[ИНФО] APITelegram доступен напрямую — серверный отзыв без VPN.")
            return 'direct'
        return None

    async def _revoke_own_session(self, channel):
        """Отзыв ТОЛЬКО своей сессии: raw GetAuthorizations -> ResetAuthorization(hash).
        log_out() запрещён: auth.LogOut глобален (выкидывает все устройства)."""
        from pyrogram import raw
        proxy = None if channel == 'direct' else channel
        client = Client(SESSION_NAME, api_id=self.api_id, api_hash=self.api_hash, workdir=WORKDIR, proxy=proxy)
        await client.connect()
        try:
            result = await client.invoke(raw.functions.account.GetAuthorizations())
            own = self._find_own_raw_session(result.authorizations)
            if own is None:
                logger.warning("[ВНИМАНИЕ] Своя сессия не найдена в списке активных.")
                return False
            revoked = await client.invoke(raw.functions.account.ResetAuthorization(hash=own.hash))
            if revoked:
                logger.info("[ИНФО] Сервер подтвердил отзыв сессии.")
            return bool(revoked)
        finally:
            try:
                await client.stop()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _find_own_raw_session(authorizations):
        """Опознание своей сессии в raw-списке: флаг current или device-признак"""
        for a in authorizations:
            if getattr(a, 'current', None) or getattr(a, 'is_current', None):
                return a
        for a in authorizations:
            model = f"{getattr(a, 'device_model', '')} {getattr(a, 'app_name', '')}".lower()
            if 'pyrogram' in model or 'kurigram' in model:
                return a
        return None

    # --- Имя файла ---

    def _media_filename(self, msg, dest):
        if msg.document and msg.document.file_name:
            safe_name = self.app.sanitize_filename(msg.document.file_name)
            return os.path.join(dest, f"{msg.id}_{safe_name}")
        ext = '.bin'
        media_type = getattr(msg, 'media', None)
        type_name = getattr(media_type, 'name', '') if media_type is not None else ''
        if type_name in self._MEDIA_EXT:
            ext = self._MEDIA_EXT[type_name]
        if msg.document and msg.document.mime_type:
            ext = self._MIME_EXT.get(msg.document.mime_type, ext)
        return os.path.join(dest, f"{msg.id}{ext}")

    # --- Архивирование (ADR tg: в лоб, дедуп по диску) ---

    def process_archive(self, channel, dest):
        """Синхронная точка входа: сессия → туннель → конвейер (формат лога ядра)"""
        session_path = self.SESSION_FILE
        if not os.path.exists(session_path):
            logger.error("[КРИТИЧНО] Session-файл не найден. Сначала выполните: ./yadpylesos --tg-login (с --vpn)")
            return False

        proxy = self._get_pyrogram_proxy()
        if proxy is None:
            logger.error("[КРИТИЧНО] APITelegram недоступен, попробуйте использовать VPN.")
            return False

        host_dest = getattr(self.app, 'host_dest', dest)
        logger.info("=== СТУПЕНЬ 1: Подключение и проверка канала ===")
        logger.info(f"[INFO] Канал: {channel} | Папка (хост): {host_dest}")
        try:
            client = Client(SESSION_NAME, api_id=self.api_id, api_hash=self.api_hash, workdir=WORKDIR, proxy=proxy)
            return asyncio.run(self._connect_and_download(client, channel, dest))
        except Exception as e:  # noqa: BLE001
            logger.error(f"[КРИТИЧНО] Telegram-архивирование: {e}")
            # §9: стек сбоя — следующей строкой в журнал и консоль (SecretFilter маскирует секреты в тексте)
            logger.error(traceback.format_exc().rstrip())
            return False

    async def _connect_and_download(self, client, channel, dest):
        """Подключение + скачивание + корректное закрытие"""
        await client.connect()
        try:
            return await self._download_async(client, channel, dest)
        finally:
            await self._quiet_client_stop(client)

    async def _download_async(self, client, channel, dest):
        """Полный проход канала (ADR: в лоб). Две ступени + Итоги (финализация без БД — ядро)."""
        os.makedirs(dest, exist_ok=True)
        text_dir = os.path.join(dest, '_posts')
        os.makedirs(text_dir, exist_ok=True)

        logger.info("=== СТУПЕНЬ 2: Скачивание канала ===")
        counters = {'media': 0, 'text': 0, 'skip': 0, 'error': 0, 'service': 0}
        bytes_done = 0
        processed = 0
        top_id = None
        t_start = time.time()

        async for msg in client.get_chat_history(channel, limit=CONFIG["TG_HISTORY_LIMIT"]):
            if self.app.stop_event.is_set():
                logger.warning("[ВНИМАНИЕ] Остановка по сигналу.")
                break
            # Гомеостаз: NAS-мониторинг в цикле (канон check_status ядра; А-4)
            self.app.check_status()
            if top_id is None:
                top_id = msg.id
            # Пауза нужна только после обращения к сети за медиа: разбор текста и пропуск уже скачанного
            # сеть не трогают. «Запрос» телеметрии — обработанное сообщение; пауза в него не входит
            needs_media = bool(msg.media) and not self._is_downloaded(dest, msg.id)
            t0 = time.time()
            bytes_done += await self._process_tg_message(client, channel, dest, text_dir, msg, counters)
            self.tg_requests += 1
            self.tg_api_time += time.time() - t0
            processed += 1
            if needs_media:
                await asyncio.sleep(CONFIG["TG_MSG_PAUSE_SEC"])

        elapsed = int(time.time() - t_start)
        logger.info("=== ИТОГИ АРХИВА ===")
        logger.info(f"Обработано сообщений: {processed}")
        logger.info(f"Медиа: {counters['media']} | Текстов: {counters['text']} | "
                    f"Пропущено: {counters['skip']} | Сервисных: {counters['service']} | Ошибок: {counters['error']}"
                    f" | FloodWait: {self.tg_bans}")
        logger.info(f"Размер скачанного: {self.app.human_readable_size(bytes_done)}")
        logger.info(f"Время: {elapsed // 60}м {elapsed % 60}с")
        with self.app.stats_lock:
            self.app.stats['downloaded'] += counters['media']
            self.app.stats['skipped'] += counters['skip']
            self.app.stats['errors'] += counters['error']
            self.app.stats['downloaded_bytes'] += bytes_done
        return True

    async def _process_tg_message(self, client, channel, dest, text_dir, msg, counters):
        """Одно сообщение: дедуп → скачать недостающее. Возвращает bytes скачанного."""
        post_path = os.path.join(text_dir, f"post_{msg.id}.txt")
        media_exists = self._is_downloaded(dest, msg.id)
        text_exists = os.path.exists(post_path)

        if media_exists and (text_exists or not msg.text):
            counters['skip'] += 1
            self.app.verbose_log(f"[ПРОПУСК] 📄 {msg.id}: уже скачано")
            return 0

        gained = 0
        if msg.media:
            # Гвард: текстовые посты не заходят в download_media (раньше давали тихий skip)
            gained = await self._download_media(client, dest, msg, counters)
        self._save_text(msg, post_path, text_exists, counters)

        if not msg.media and not msg.text:
            counters['service'] += 1
            self.app.verbose_log(f"[ПРОПУСК] 📄 {msg.id}: сервисное (без контента)")
        return gained

    async def _download_media(self, client, dest, msg, counters):
        """Медиа: дедуп -> download. Сеть -> лог+счёт; FS-отказ -> апоптоз (А-1-семья)"""
        try:
            target = self._media_filename(msg, dest)
            fname = await client.download_media(msg, file_name=target)
            if fname:
                # Имя на диске — всегда target: только по нему дедуп найдёт файл в следующий прогон.
                # Клиент вернул другое имя — переносим
                if os.path.abspath(str(fname)) != os.path.abspath(target):
                    shutil.move(str(fname), target)
                counters['media'] += 1
                gained = os.path.getsize(target)
                logger.info(f"[УСПЕХ] 📎 {msg.id}: {os.path.basename(target)} "
                            f"({self.app.human_readable_size(gained)})")
                return gained
            counters['skip'] += 1
            logger.info(f"[ПРОПУСК] 📎 {msg.id}: клиент вернул пусто (медиа не скачано)")
        except ValueError as e:
            counters['skip'] += 1
            logger.info(f"[ПРОПУСК] 📎 {msg.id}: неподдерживаемый тип медиа ({e})")
        except OSError as e:
            if isinstance(e, (TimeoutError, ConnectionError)):
                # Сеть, не ФС: таймаут/обрыв. Счётчик + лог; повторный прогон докачает
                logger.warning(f"[ВНИМАНИЕ] Медиа {msg.id}: сеть — {type(e).__name__}: {e}")
            else:
                # Апоптоз: место кончилось/RO — качать дальше нельзя (А-1-семья)
                self.app.check_apoptosis(e)
                logger.warning(f"[ВНИМАНИЕ] Медиа {msg.id}: ФС-отказ — {type(e).__name__}: {e}")
            counters['error'] += 1
        except Exception as e:  # noqa: BLE001
            from pyrogram.errors import FloodWait
            if isinstance(e, FloodWait):
                self.tg_bans += 1  # аналог 429: уходит в графу «Банов» строки Telegram в телеметрии
            logger.warning(f"[ВНИМАНИЕ] Медиа {msg.id}: {e}")
            # §9: стек сбоя — следующей строкой в журнал и консоль (SecretFilter маскирует секреты в тексте)
            logger.error(traceback.format_exc().rstrip())
            counters['error'] += 1
        return 0

    def _save_text(self, msg, post_path, text_exists, counters):
        """Текст поста: дедуп по файлу -> запись с превью в лог"""
        if not msg.text or text_exists:
            return
        try:
            preview = msg.text[:60].replace('\n', ' ')
            with open(post_path, 'w', encoding='utf-8') as f:
                f.write(msg.text)
            counters['text'] += 1
            logger.info(f"[УСПЕХ] 📄 {msg.id}: «{preview}…»")
        except OSError as e:
            # Апоптоз: место кончилось/RO (канон ядра; А-1-семья)
            self.app.check_apoptosis(e)

    @staticmethod
    def _is_downloaded(dest, msg_id):
        """Дедуп «в лоб»: файл с префиксом msg.id существует на диске — целиком.
        Обрывок <имя>.temp (клиент пишет в него и переименовывает в конце) скачанным не считается"""
        names = glob.glob(os.path.join(dest, f"{msg_id}_*")) + glob.glob(os.path.join(dest, f"{msg_id}.*"))
        return any(not name.endswith(".temp") for name in names)
