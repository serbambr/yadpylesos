import errno
import os
import random
import re
import time
import traceback

from yadpylesos import AUTH_DIR, CONFIG, DOWNLOAD_DIR, DownloadStatus, BaseCloudProvider, logger


class GoogleDriveAPIService(BaseCloudProvider):
    """Провайдер Google Drive v2.1 (канон Яндекс-конвейера):
    трёхступенчатость, свёртка при листинге, AIMD-паузы, апоптоз при FS-отказах,
    Jidoka-порог серии ошибок, полная статистика, лог-формат ядра.
    S3: публичные ссылки/папки/файлы; OAuth S1/S2; экспорт Docs (env-ручка)."""

    _SHORTCUT_MIME = 'application/vnd.google-apps.shortcut'
    _JIDOKA_LIMIT = 5

    _DOCS_MIME = {
        'document': ('application/pdf', '.pdf'),
        'spreadsheets': ('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', '.xlsx'),
        'presentation': ('application/pdf', '.pdf'),
    }

    _GD_ERROR_RULES = [
        ("daily limit", "Квота скачивания файла исчерпана (дневной лимит Google на популярный файл; повторить позже или другой источник)"),
        ("too many users", "Квота скачивания файла исчерпана (дневной лимит Google на популярный файл; повторить позже или другой источник)"),
        ("api key not valid", "API key Google невалиден (проверить auth/g_api_key и GCP-консоль)"),
        ("insufficient permissions", "Доступ запрещён (файл не публичный или у ключа нет прав)"),
        ("file not found", "Объект Google не найден (ссылка удалена или ошибочна)"),
        ("exceed", "Экспорт невозможен: документ больше 10МБ (лимит Google-экспорта)"),
        ("rate limit", "Лимит запросов Google (rate limit): пауза и повтор"),
        ("timed out", "Таймаут операции Google (сеть/размер): повтор при следующем запуске"),
    ]

    def __init__(self, app):
        super().__init__(app)
        self.api_key = self._read_secret('g_api_key')
        self._service = None  # type: ignore[assignment]
        self._oauth_credentials = None
        self._root_id = None
        self.current_api_pause = 1.0
        self._consecutive_failures = 0
        # AIMD-контур (канон CDN-паузы движка)
        self.MIN_API_PAUSE, self.MAX_API_PAUSE = 0.5, 10.0

    # --- Секреты и SDK ---

    @staticmethod
    def _read_secret(name):
        try:
            with open(os.path.join(AUTH_DIR, name), 'r', encoding='utf-8') as f:
                value = f.read().strip()
            if value:
                return value
        except OSError:
            pass
        return None

    @staticmethod
    def _refuse_no_credentials():
        """Отказ без ключа API и без OAuth-токена: причина — строкой в журнал сессии, затем остановка.
        Без строки причина уходила только в уведомление (--notify-tg), а без него отказ был немым."""
        logger.critical("[КРИТИЧНО] Google Drive: нет ни ключа API (файл auth/g_api_key), "
                       "ни рабочего OAuth-токена (auth/g_token.json). Остановка: скачивание не начато.")
        raise SystemExit("config file not found: auth/g_api_key (см. MANUAL: GCP-этап)")

    def _get_service(self):
        """Ленивый build. Приоритет: OAuth (S1/S2) -> API key (S3). Таймаут 300с
        (5 мин на чанк: мёртвый туннель не молчит 20 минут; SDK retry внутри)."""
        if self._service is None:
            if not self.api_key and not self._load_oauth_credentials():
                self._refuse_no_credentials()
            import httplib2
            from googleapiclient.discovery import build
            http = httplib2.Http(timeout=300)
            if self._load_oauth_credentials():
                from google_auth_httplib2 import AuthorizedHttp
                self._service = build('drive', 'v3',
                                      http=AuthorizedHttp(self._oauth_credentials, http=http),
                                      cache_discovery=False)
            else:
                self._service = build('drive', 'v3', developerKey=self.api_key,
                                      http=http, cache_discovery=False)
        return self._service

    # --- Контракт ядра ---

    def preflight_api_check(self):
        """Fail-Fast: отсутствие кред — честный отказ на старте (не печать-и-работа)"""
        if not self.api_key and not self._load_oauth_credentials():
            self._refuse_no_credentials()
        try:
            self._get_service()
            logger.info("[INFO] Google-провайдер (Drive API v3) активирован.")
        except SystemExit:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[ВНИМАНИЕ] SDK Google не инициализировался: {e}")

    def fetch_yandex_api(self, url, params): pass

    def check_auth_status(self, link):
        gid = self._extract_id(link)
        if not gid:
            print("[-] Google Drive: ID не распознан в ссылке.")
            return
        oauth = self._load_oauth_credentials()
        mode = "OAuth (S1/S2)" if oauth else ("API key (S3)" if self.api_key else "нет кред")
        print(f"[i] Режим: {mode}")
        try:
            meta = self._get_service().files().get(fileId=gid, fields='name,size,mimeType',
                                                   supportsAllDrives=True).execute()
            size = int(meta.get('size', 0) or 0)
            print(f"[+] Google Drive: доступ работает. Объект: {meta.get('name')} "
                  f"({size} байт, {meta.get('mimeType')})")
        except Exception as e:  # noqa: BLE001
            print(f"[-] Google Drive: {self._translate_error(e)}")

    # --- Листинг (аналог fetch_api_items: замер + счётчик API) ---

    def fetch_api_items(self, public_key, current_path, api_url):
        """Листинг папки: пагинация + развёртка ярлыков. Замер api_time/req_count.
        Возврат: (items, None) — ревизии в Google-контракте нет (TTL вместо неё)."""
        if not current_path:
            current_path = public_key
        try:
            items = []
            page_token = None
            svc = self._get_service()
            while True:
                t0 = time.time()
                response = svc.files().list(
                    q=f"'{current_path}' in parents and trashed=false",
                    fields='nextPageToken, files(id, name, size, mimeType, md5Checksum, modifiedTime, shortcutDetails)',
                    supportsAllDrives=True, includeItemsFromAllDrives=True,
                    pageSize=100, pageToken=page_token
                ).execute()
                self._register_api_time(t0)
                for raw in response.get('files', []):
                    item = self._resolve_shortcut(raw)
                    if item is not None:
                        items.append(item)
                page_token = response.get('nextPageToken')
                if not page_token:
                    break
                self._pause()
            return items, None
        except Exception as e:  # noqa: BLE001
            logger.error(f"[ОШИБКА GOOGLE] Листинг {current_path}: {e}")
            # §9: стек сбоя — следующей строкой в журнал и консоль (SecretFilter маскирует секреты в тексте)
            logger.error(traceback.format_exc().rstrip())
            return None, None

    def map_yandex_item(self, raw_item):
        is_folder = raw_item.get('mimeType') == 'application/vnd.google-apps.folder'
        return {
            'api_path': raw_item.get('id', ''),
            'name': raw_item.get('name', ''),
            'size': int(raw_item.get('size', 0) or 0),
            'type': 'dir' if is_folder else 'file',
            'md5': raw_item.get('md5Checksum', '') or ''
        }

    # --- ID/шорткаты/паузы (канон AIMD) ---

    @staticmethod
    def _extract_id(link):
        for pattern in (r'/folders/([A-Za-z0-9_-]+)', r'/d/([A-Za-z0-9_-]+)',
                        r'[?&]id=([A-Za-z0-9_-]+)'):
            m = re.search(pattern, link)
            if m:
                return m.group(1)
        return None

    def _resolve_shortcut(self, raw):
        details = raw.get('shortcutDetails')
        if details and raw.get('mimeType') == self._SHORTCUT_MIME:
            target = details.get('targetId')
            if target:
                try:
                    t0 = time.time()
                    resp = self._get_service().files().get(
                        fileId=target,
                        fields='id, name, size, mimeType, md5Checksum, modifiedTime',
                        supportsAllDrives=True).execute()
                    self._register_api_time(t0)
                    return resp
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"[ВНИМАНИЕ] Ярлык {raw.get('name')} не развёрнут: {e}")
                    return None
        return raw

    def _register_api_time(self, t0):
        """Замер API-времени и счётчика (канон: один метод на все вызовы)"""
        with self.app.stats_lock:
            self.app.stats['api_time'] += time.time() - t0
            self.app.stats['api_req_count'] += 1

    def _pause(self):
        """AIMD-пауза листинга (канон гаусса); sleep_time копится (канон Фазы 2)"""
        t = time.time()
        self.app.stop_event.wait(timeout=max(0.2, random.gauss(self.current_api_pause, 0.5)))
        with self.app.stats_lock:
            self.app.stats['sleep_time'] += time.time() - t

    def _is_quota_error(self, exc):
        """Классификация: суточная квота (продолжать бессмысленно — Jidoka-стоп)"""
        text = str(exc).lower()
        return 'daily limit' in text or 'too many users' in text

    # --- ГЛАВНЫЙ КОНВЕЙЕР (канон _run_yandex_pipeline) ---

    def process_folder_link(self, public_key, dest):
        """Трёхступенчатый конвейер по канону Яндекса.
        Orphan-анализ — ПОСЛЕ скачивания (финальный seen-снимок)"""
        self._root_id = public_key
        self.app.db.init_db()
        self._cleanup_gpart(dest)

        logger.info("=== СТУПЕНЬ 1: Кэш дерева Google ===")
        self._load_or_build_tree(public_key)

        logger.info("=== СТУПЕНЬ 2: Сверка файлов и построение очереди ===")
        res = self._phase_2_walk(public_key, dest)
        if res is None:
            return False

        count = self.app.db.get_queue_count(DownloadStatus.PENDING)
        total_size = self.app.db.get_queue_total_size()
        if count == 0:
            logger.info("[INFO] Очередь пуста. Все файлы на месте.")
            self._final_orphan_check()
            return True
        files_str = self.app.pluralize(count, "файл", "файла", "файлов")
        logger.info(f"[INFO] Очередь: {files_str} ({self.app.human_readable_size(total_size)})")

        logger.info(f"=== СТУПЕНЬ 3: Скачивание ({files_str}) ===")
        ok = self._download_queue(dest)
        self._final_orphan_check()
        return ok

    def _final_orphan_check(self):
        """Orphan-предупреждение на ФИНАЛЬНОМ seen-снимке (после скачивания дельты)"""
        c = self.app.db.conn.cursor()  # type: ignore[union-attr]
        c.execute("SELECT count(*) FROM local_files WHERE seen_on_yandex=0")
        orphans = c.fetchone()[0]
        with self.app.stats_lock:
            self.app.stats['orphan_total'] = orphans

    def _load_or_build_tree(self, public_key):
        """Кэш дерева: TTL-свежесть -> живой обход (аналог load_cache + build)"""
        c = self.app.db.conn.cursor()  # type: ignore[union-attr]
        c.execute("SELECT count(*), max(cached_at) FROM google_tree WHERE public_key=?", (public_key,))
        row = c.fetchone()
        count, cached_at = row if row else (0, None)
        if count > 0 and cached_at and (time.time() - cached_at) < CONFIG["CACHE_TTL_DAYS"] * 86400:
            logger.info(f"[INFO] Кэш дерева: Найдено {count} записей в SQLite (TTL свеж).")
            return
        if count > 0:
            logger.warning("[ВНИМАНИЕ] Кэш дерева просрочен (TTL). Перестройка.")
        self._build_tree_cache(public_key)

    def _build_tree_cache(self, public_key):
        """BFS-обход: дерево -> google_tree (SSOT)"""
        from collections import deque
        c = self.app.db.conn.cursor()  # type: ignore[union-attr]
        c.execute("DELETE FROM google_tree WHERE public_key=?", (public_key,))
        self.app.db.conn.commit()  # type: ignore[union-attr]
        queue = deque([(public_key, '')])
        while queue:
            self.app.check_status()
            gid, gpath = queue.popleft()
            items, _ = self.fetch_api_items(public_key, gid, None)
            if items is None:
                raise SystemExit("google tree: листинг не удался")
            now = int(time.time())
            rows = []
            for raw in items:
                mapped = self.map_yandex_item(raw)
                sub_path = f"{gpath}/{mapped['name']}" if gpath else mapped['name']
                rows.append((self._root_id, sub_path, mapped['api_path'], mapped['name'],
                             mapped['size'], mapped['md5'], raw.get('mimeType', ''),
                             1 if mapped['type'] == 'dir' else 0, now))
                if mapped['type'] == 'dir':
                    queue.append((mapped['api_path'], sub_path))
            c.executemany(
                "INSERT OR REPLACE INTO google_tree VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
            self.app.db.conn.commit()  # type: ignore[union-attr]
        logger.info(f"[INFO] Кэш дерева Google построен ({self._count_tree(public_key)} записей).")

    def _count_tree(self, public_key):
        try:
            c = self.app.db.conn.cursor()  # type: ignore[union-attr]
            c.execute("SELECT count(*) FROM google_tree WHERE public_key=?", (public_key,))
            return c.fetchone()[0]
        except Exception:  # noqa: BLE001
            return '?'

    # --- ФАЗА 2: свёртка-на-лету (канон process_item + pre_scan) ---

    def _phase_2_walk(self, public_key, dest):
        """Сверка при листинге (канон Яндекса): скан -> seen-маркировка -> очередь.
        Батч-коммит маркировки (крах = максимум 50 потерянных меток)."""
        self.app.scanner.pre_scan(dest)
        c = self.app.db.conn.cursor()  # type: ignore[union-attr]
        c.execute("DELETE FROM download_queue")
        self.app.db.conn.commit()  # type: ignore[union-attr]
        c.execute("""SELECT gpath, gid, _name, size, md5 FROM google_tree
                     WHERE public_key=? AND is_folder=0""", (public_key,))
        seen_paths = {}
        pending = 0
        for gpath, gid, _name, size, md5 in c.fetchall():
            self.app.check_status()
            local = os.path.join(DOWNLOAD_DIR, gpath)
            if gpath in seen_paths:
                suffix = f"[{gid[:8]}]"
                base, ext = os.path.splitext(gpath)
                local = os.path.join(DOWNLOAD_DIR, f"{base}{suffix}{ext}")
            else:
                seen_paths[gpath] = gid
            if self._process_item(local, gpath, size, md5):
                pending += 1
                if pending % 50 == 0:
                    self.app.db.commit()
                continue
            with self.app.stats_lock:
                self.app.stats['queued_bytes'] += size
            self.app.db.add_to_queue(gid, local, size)
            self.app.verbose_log(
                f"[В ОЧЕРЕДЬ] 📄 '{os.path.basename(gpath)}' "
                f"[{self.app.human_readable_size(size)}]", show_progress=True)
        self.app.db.conn.commit()  # type: ignore[union-attr]
        return True

    def _process_item(self, local, gpath, size, md5):
        """process_item-семантика (канон Яндекса): seen + skip/queue"""
        with self.app.stats_lock:
            self.app.stats['files_seen'] += 1
        if size == 0:
            self._handle_zero_byte_file(local, gpath)
            return True
        local_size = self.app.db.get_file_size(local)
        exists = local_size is not None and local_size == size and size > 0
        if exists and md5:
            local_md5 = self.app.db.get_md5(local)
            exists = local_md5 is not None and local_md5 == md5
        if exists:
            self.app.db.mark_as_seen(local)
            with self.app.stats_lock:
                self.app.stats['skipped'] += 1
            self.app.verbose_log(f"[ПРОПУСК] 📄 '{os.path.basename(gpath)}' (уже скачан)",
                                 show_progress=True)
            return True
        return False

    def _handle_zero_byte_file(self, local, gpath):
        """Пустой файл (канон Яндекса — _handle_zero_byte_file): в очередь не попадает, запроса нет"""
        name = os.path.basename(gpath)
        try:
            local_size = os.path.getsize(local)
            mtime = os.path.getmtime(local)
        except OSError:
            local_size, mtime = -1, 0
        if local_size > 0:
            if self.app.db.get_file_size(local) != local_size:
                logger.warning(f"[ВНИМАНИЕ] 📄 '{name}' на диске {local_size}Б, а на Google Drive 0Б. "
                               "Сохраняем локальный.")
            self.app.db.upsert_local_file(local, local_size, seen=1, mtime=mtime)
            return
        if local_size == 0:
            self.app.db.upsert_local_file(local, 0, seen=1, mtime=mtime)
            self.app.verbose_log(f"[ПУСТОЙ ФАЙЛ] 📄 '{name}' (0Б на диске и на Google Drive)",
                                 show_progress=False)
            return
        try:
            self._prepare_local_dir(local)
            with open(local, 'w'):
                pass
            self.app.chown_file(local)
            try:
                mtime = os.path.getmtime(local)
            except OSError:
                mtime = 0
            self.app.db.upsert_local_file(local, 0, seen=1, mtime=mtime)
            self.app.verbose_log(f"[СОЗДАН ПУСТОЙ ФАЙЛ] 📄 '{name}'", show_progress=False)
            with self.app.stats_lock:
                self.app.stats['zero_byte_created'] += 1
        except OSError as e:
            logger.error(f"[ОШИБКА] Создание пустого файла '{name}': {e}")
            if self._is_fs_apoptosis(e):
                self.app.check_apoptosis(e)
            with self.app.stats_lock:
                self.app.stats['errors'] += 1

    # --- Скачивание (канон: cdn_time-замер, AIMD, Jidoka-порог, апоптоз) ---

    def _download_queue(self, dest):
        ok = True
        while True:
            self.app.check_status()
            if self.app.stop_event.is_set():
                ok = False
                break
            item = self.app.db.get_pending_item()
            if not item:
                break
            gid, local_path, yandex_size = item
            self.app.db.mark_as_downloading(gid)
            if self._download_one(gid, local_path, yandex_size):
                self._register_success(gid, local_path, yandex_size)
            else:
                self.app.db.mark_as_failed(gid)
                self.app.db.commit()
                ok = False
                if self._consecutive_failures >= self._JIDOKA_LIMIT:
                    logger.error(f"{chr(27)}[31m[JIDOKA] {self._JIDOKA_LIMIT} файлов подряд "
                                 f"скачаны с ошибкой. Остановка конвейера (защита от "
                                 f"массового 403/квоты).{chr(27)}[0m")
                    break
            self._pause()
        return ok

    def _register_success(self, gid, local_path, yandex_size):
        """Успех: очередь + local_files + сброс Jidoka-счётчика (канон движка)"""
        self.app.db.mark_as_downloaded(gid)
        # В md5_local — контрольная сумма файла, реально записанного на диск (а не удалённая из дерева):
        # только тогда сверка «файл на месте» в _process_item замечает битую загрузку
        md5 = self._md5_of_file(local_path)
        remote_md5 = self._tree_md5(gid)
        if md5 and remote_md5 and md5 != remote_md5:
            logger.warning(f"[ВНИМАНИЕ] Файл '{os.path.basename(local_path)}': MD5 после загрузки не совпал "
                           "с контрольной суммой Google Drive. Файл будет скачан заново при следующем запуске.")
        try:
            mtime = os.path.getmtime(local_path)
        except OSError:
            mtime = 0
        self.app.db.upsert_local_file(local_path, yandex_size,
                                      md5_local=md5, seen=1, mtime=mtime)
        self.app.db.commit()
        self._consecutive_failures = 0

    def _tree_md5(self, gid):
        try:
            c = self.app.db.conn.cursor()  # type: ignore[union-attr]
            c.execute("SELECT md5 FROM google_tree WHERE public_key=? AND gid=?",
                      (self._root_id, gid))
            row = c.fetchone()
            return row[0] if row and row[0] else None
        except Exception:  # noqa: BLE001
            return None

    def _download_one(self, gid, local_path, size):
        """SDK-скачивание: .gpart -> os.replace; cdn_time; апоптоз при FS-отказе;
        Jidoka-квота (суточный лимит — стоп, пауза бессмысленна)"""
        name = os.path.basename(local_path)
        p_path = local_path + '.gpart'
        try:
            self._prepare_local_dir(local_path)
            self._log_download_start(name, size)
            t0 = time.time()
            self._stream_to_file(gid, p_path, name, size)
            with self.app.stats_lock:
                self.app.stats['cdn_time'] += time.time() - t0
            os.replace(p_path, local_path)
            self.app.chown_file(local_path)
            with self.app.stats_lock:
                self.app.stats['downloaded'] += 1
                self.app.stats['downloaded_bytes'] += os.path.getsize(local_path)
            self.current_api_pause = max(self.MIN_API_PAUSE, self.current_api_pause - 0.2)
            logger.info(f"[УСПЕХ] {name} скачан.")
            return True
        except Exception as e:  # noqa: BLE001
            if os.path.exists(p_path):
                try:
                    os.remove(p_path)
                except OSError:
                    pass
            self._handle_download_failure(e, name)
            return False

    def _prepare_local_dir(self, local_path):
        os.makedirs(os.path.dirname(local_path), exist_ok=True)

    def _stream_to_file(self, gid, p_path, name, size):
        """Поток чанков в .gpart (апоптоз-контур при OSError записи в handle_failure)"""
        importer = self._make_importer(gid, p_path)
        done = False
        while not done:
            status, done = importer.next_chunk()
            self._report_progress(name, status, size)

    def _make_importer(self, gid, p_path):
        """Импортер SDK: файл открыт на запись, запрос get_media (acknowledgeAbuse)"""
        from googleapiclient.http import MediaIoBaseDownload
        request = self._get_service().files().get_media(fileId=gid, acknowledgeAbuse=True)
        fh = open(p_path, 'wb')
        return MediaIoBaseDownload(fh, request)

    def _handle_download_failure(self, e, name):
        """Классификация провала: FS-апоптоз / квота-Jidoka / AIMD-рост"""
        with self.app.stats_lock:
            self.app.stats['errors'] += 1
            self.app.stats['retries'] += 1
        if self._is_fs_apoptosis(e):
            self.app.check_apoptosis(e)
            return
        # §9: стек сбоя — строкой после причины, в журнал и консоль (SecretFilter маскирует секреты
        # в тексте). Вызов идёт из except блока _download_one — стек берётся у текущего исключения
        stack = traceback.format_exc().rstrip()
        if self._is_quota_error(e):
            self._consecutive_failures += 1
            logger.error(f"[ОШИБКА GOOGLE] {name}: {self._translate_error(e)} "
                         f"(суточный лимит — остановка серии после {self._JIDOKA_LIMIT})")
            logger.error(stack)
            return
        self._consecutive_failures += 1
        self.current_api_pause = min(self.MAX_API_PAUSE, self.current_api_pause * 1.5)
        self._pause_backoff()
        logger.error(f"[ОШИБКА GOOGLE] {name}: {self._translate_error(e)}")
        logger.error(stack)

    @staticmethod
    def _is_fs_apoptosis(e):
        """FS-отказы записи (канон errno-классификации движка)"""
        errno_code = getattr(e, 'errno', None)
        return errno_code in (errno.ENOSPC, errno.EROFS, errno.EFBIG, errno.EDQUOT)

    def _pause_backoff(self):
        """AIMD-рост при ошибке (sleep_time копится)"""
        t = time.time()
        self.app.stop_event.wait(timeout=self.current_api_pause)
        with self.app.stats_lock:
            self.app.stats['sleep_time'] += time.time() - t

    def _log_download_start(self, name, size):
        self.app.log(f"[СКАЧИВАНИЕ] 📄 '{name}' "
                     f"[{self.app.human_readable_size(size)}]", show_progress=True)

    def _report_progress(self, name, status, size):
        if status and time.time() - self.app.last_log_time > CONFIG["STATUS_LOG_INTERVAL"]:
            pct = int(status.progress() * 100)
            total = self.app.human_readable_size(size or int(getattr(status, 'total_size', 0) or 0))
            self.app.log(f"[СТАТУС] 📄 {name}: {pct}% из {total}", show_progress=True)
            self.app.last_log_time = time.time()

    # --- Файл-ссылка (S3-одиночка: дедуп + антиколлизия) ---

    def process_file_link(self, gid, dest):
        """S3-файл: метаданные -> дедуп -> антиколлизия -> скачивание/экспорт"""
        try:
            meta = self._get_service().files().get(
                fileId=gid, fields='name,size,mimeType,md5Checksum',
                supportsAllDrives=True).execute()
        except Exception as e:  # noqa: BLE001
            logger.error(f"[ОШИБКА GOOGLE] {self._translate_error(e)}")
            # §9: стек сбоя — следующей строкой в журнал и консоль (SecretFilter маскирует секреты в тексте)
            logger.error(traceback.format_exc().rstrip())
            return False
        if meta.get('mimeType', '').startswith('application/vnd.google-apps.'):
            return self._export_document(gid, meta.get('name', gid), dest)
        size = int(meta.get('size', 0) or 0)
        md5 = meta.get('md5Checksum', '') or ''
        safe = self.app.sanitize_filename(meta.get('name', gid))
        local = self._unique_file_path(safe, gid)
        if self._file_matches(local, size, md5):
            with self.app.stats_lock:
                self.app.stats['skipped'] += 1
            logger.info(f"[ПРОПУСК] 📄 {safe}: уже скачан ({self.app.human_readable_size(size)})")
            return True
        with self.app.stats_lock:
            self.app.stats['files_seen'] += 1
            self.app.stats['queued_bytes'] += size
        return self._download_one(gid, local, size)

    def _unique_file_path(self, safe, gid):
        """Антиколлизия файлового маршрута: существующее имя чужого файла -> [id8]"""
        local = os.path.join(DOWNLOAD_DIR, safe)
        if not os.path.exists(local):
            return local
        base, ext = os.path.splitext(local)
        return f"{base}[{gid[:8]}]{ext}"

    @staticmethod
    def _md5_of_file(local):
        """MD5 содержимого файла на диске (порциями по 8 МиБ); None — файл не читается"""
        try:
            import hashlib
            h = hashlib.md5(usedforsecurity=False)
            with open(local, 'rb') as f:
                for chunk in iter(lambda: f.read(8 * 1024 * 1024), b''):
                    h.update(chunk)
            return h.hexdigest()
        except OSError:
            return None

    @staticmethod
    def _file_matches(local, size, md5):
        """Дедуп файлового маршрута: size обязателен, md5 — при наличии обоих"""
        try:
            if not os.path.exists(local):
                return False
            if os.path.getsize(local) != size:
                return False
            if md5:
                return GoogleDriveAPIService._md5_of_file(local) == md5
            return True
        except OSError:
            return False

    # --- Экспорт Docs (лимит 10МБ; env-ручка GOOGLE_EXPORT_DOCS) ---

    def _export_document(self, doc_id, name, dest):
        """Экспорт: GOOGLE_EXPORT_DOCS!=0 (дефолт on); лимит 10МБ — Jidoka-пропуск"""
        if not CONFIG["GOOGLE_EXPORT_DOCS"]:
            logger.info(f"[ИНФО] Экспорт {name} пропущен (GOOGLE_EXPORT_DOCS=0).")
            return True
        from googleapiclient.http import MediaIoBaseDownload
        kind = self._extract_doc_kind(self.app.link)
        if kind not in self._DOCS_MIME:
            kind = 'document'
        export_mime, ext = self._DOCS_MIME[kind]
        safe = self.app.sanitize_filename(name or doc_id)
        local = os.path.join(DOWNLOAD_DIR, f"{safe}{ext}")
        p_path = local + '.gpart'
        try:
            request = self._get_service().files().export(fileId=doc_id, mimeType=export_mime)
            with open(p_path, 'wb') as fh:
                importer = MediaIoBaseDownload(fh, request)
                done = False
                while not done:
                    status, done = importer.next_chunk()
            os.replace(p_path, local)
            self.app.chown_file(local)
            with self.app.stats_lock:
                self.app.stats['downloaded'] += 1
                self.app.stats['downloaded_bytes'] += os.path.getsize(local)
            logger.info(f"[УСПЕХ] {safe}{ext} экспортирован.")
            return True
        except Exception as e:  # noqa: BLE001
            if os.path.exists(p_path):
                try:
                    os.remove(p_path)
                except OSError:
                    pass
            reason = self._translate_error(e)
            logger.error(f"[ОШИБКА GOOGLE-ЭКСПОРТ] {safe}: {reason}")
            if 'Экспорт' in reason or 'exceed' in reason.lower():
                with self.app.stats_lock:
                    self.app.stats['skipped'] += 1
            else:
                # §9: стек сбоя — следующей строкой в журнал и консоль; лимит экспорта — штатный пропуск
                logger.error(traceback.format_exc().rstrip())
            return False

    @staticmethod
    def _extract_doc_kind(link):
        for kind in ('spreadsheets', 'presentation', 'document'):
            if kind in link:
                return kind
        return None

    # --- OAuth (S1/S2) ---

    def oauth_login(self):
        """OAuth S1: headless-консент (URL -> PO открывает где угодно -> code)"""
        client_id = self._read_secret('g_client_id')
        client_secret = self._read_secret('g_client_secret')
        if not client_id or not client_secret:
            print("[КРИТИЧНО] auth/g_client_id или g_client_secret не найдены (GCP: OAuth-клиент D4).")
            return False
        from google_auth_oauthlib.flow import Flow
        flow = Flow.from_client_config(
            {"web": {"client_id": client_id, "client_secret": client_secret,
                     "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                     "token_uri": "https://oauth2.googleapis.com/token"}},
            scopes=['https://www.googleapis.com/auth/drive.readonly'])
        flow.redirect_uri = 'http://localhost:1/'
        auth_url, _ = flow.authorization_url(prompt='consent', access_type='offline')
        print("\n=== GOOGLE OAUTH: вход ===")
        print("1. Открой ссылку НА ЛЮБОМ устройстве (где залогинен твой Google):")
        print(f"\n{auth_url}\n")
        print("2. Разреши доступ (unverified: Advanced -> Go to yadpylesos).")
        print("3. Браузер уйдёт на localhost и скажет 'не удалось подключиться' — ЭТО НОРМА.")
        print("4. Скопируй значение code из адресной строки (между code= и &).")
        code = input("\nВставь code сюда: ").strip()
        if not code:
            print("[ОТМЕНА] Код не введён.")
            return False
        try:
            flow.fetch_token(code=code)
            creds = flow.credentials
            import json
            token_data = {
                'refresh_token': creds.refresh_token,
                'token': creds.token,
                'token_uri': 'https://oauth2.googleapis.com/token',
                'client_id': client_id,
                'client_secret': client_secret,
                'scopes': ['https://www.googleapis.com/auth/drive.readonly']
            }
            token_file = os.path.join(AUTH_DIR, 'g_token.json')
            with open(token_file, 'w', encoding='utf-8') as f:
                json.dump(token_data, f, indent=2)
            os.chmod(token_file, 0o600)
            print("[УСПЕХ] OAuth-токен сохранён: auth/g_token.json (refresh долгоживущий).")
            return True
        except Exception as e:  # noqa: BLE001
            print(f"[КРИТИЧНО] Обмен кода не удался: {e}")
            return False

    def _load_oauth_credentials(self):
        """OAuth-креды (lazy): None = S3-режим"""
        if self._oauth_credentials is not None:
            return self._oauth_credentials
        try:
            import json
            from google.oauth2.credentials import Credentials
            with open(os.path.join(AUTH_DIR, 'g_token.json'), 'r', encoding='utf-8') as f:
                data = json.load(f)
            self._oauth_credentials = Credentials(
                token=data.get('token'),
                refresh_token=data.get('refresh_token'),
                token_uri=data.get('token_uri'),
                client_id=data.get('client_id'),
                client_secret=data.get('client_secret'),
                scopes=data.get('scopes'))
            return self._oauth_credentials
        except (OSError, ValueError, KeyError):
            return None

    # --- Уборка и перевод ошибок ---

    def _cleanup_gpart(self, dest):
        """Зачистка .gpart старше часа (обрывки прошлых сессий)"""
        import glob as glob_mod
        removed = 0
        for path in glob_mod.glob(os.path.join(dest, '**', '*.gpart'), recursive=True):
            try:
                if time.time() - os.path.getmtime(path) > 3600:
                    os.remove(path)
                    removed += 1
            except OSError:
                pass
        if removed:
            logger.info(f"[INFO] Зачистка Google: удалено .gpart-обрывков: {removed}")

    def _translate_error(self, exc):
        """Перевод SDK-ошибок по таблице правил (канон TG-словаря)"""
        text = str(exc).lower()
        for marker, translation in self._GD_ERROR_RULES:
            if marker in text:
                return translation
        raw = str(exc)
        if 'returned' in raw:
            reason = raw[raw.index('returned'):]
            return f"Google API: {reason[:300]}"
        return f"Google API: {raw[:300]}"
