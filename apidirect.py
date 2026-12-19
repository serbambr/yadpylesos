import hashlib
import os
import time
from urllib.parse import urlparse, unquote

import requests

from yadpylesos import CONFIG, BaseCloudProvider, logger


class DirectAPIService(BaseCloudProvider):
    """Провайдер прямых ссылок: config/direct_links.txt — URL, скачивание в dest, без истории/телеметрии"""

    def __init__(self, app):
        super().__init__(app)
        self.links_file = CONFIG["DIRECT_LINKS_FILE"]
        self.session_api = requests.Session()
        self.session_cdn = requests.Session()
        # Контракт ядра: save_global_state читает атрибут у любого провайдера при финализации
        self.current_api_pause = 1.0

    def preflight_api_check(self):
        logger.info("[INFO] Провайдер прямых ссылок активирован.")

    # Контракт ядра (заглушки: direct-путь не использует дерево/антiban Яндекса)
    def fetch_yandex_api(self, url, params): pass
    def fetch_api_items(self, public_key, current_path, api_url): return [], None
    def map_yandex_item(self, raw_item): return {}

    def _read_links(self):
        """Чтение direct_links.txt: URL без дубликатов, пропуская комментарии и пустые"""
        urls = []
        try:
            with open(self.links_file, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith('#'): continue
                    if line not in urls: urls.append(line)
        except OSError as e:
            logger.error(f"[ОШИБКА] Не удалось прочитать {self.links_file}: {e}")
        return urls

    def _comment_line(self, url):
        """Комментирование обработанной строки (успех или пропуск). К-68: атомарно (tmp + os.replace)"""
        try:
            with open(self.links_file, 'r', encoding='utf-8') as f:
                lines = f.readlines()
            tmp_file = f"{self.links_file}.tmp"
            with open(tmp_file, 'w', encoding='utf-8') as f:
                for line in lines:
                    if line.strip() == url:
                        f.write(f"# {url}\n")
                    else:
                        f.write(line)
            os.replace(tmp_file, self.links_file)
            logger.info(f"[ИНФО] Строка закомментирована: {url}")
        except OSError as e:
            logger.warning(f"[ВНИМАНИЕ] Не удалось закомментировать строку: {e}")

    def _filename_from_url(self, url):
        path = urlparse(url).path
        name = unquote(os.path.basename(path)) if path else ''
        # К-69: стабильный хэш вместо рандомизированного hash() (одна ссылка = одно имя)
        stable = hashlib.md5(url.encode('utf-8'), usedforsecurity=False).hexdigest()[:8]
        return self.app.sanitize_filename(name) if name else f"file_{stable}.bin"

    def _head_size(self, url):
        """HEAD-запрос: Content-Length или None (размер неизвестен)"""
        try:
            r = self.session_cdn.head(url, timeout=15, allow_redirects=True)
            length = r.headers.get('Content-Length')
            return int(length) if length and int(length) >= 0 else None
        except (requests.exceptions.RequestException, ValueError):
            return None

    def _download_simple(self, url, target):
        """Прямое потоковое скачивание (для серверов без Content-Length)"""
        t0 = time.time()
        try:
            with self.session_cdn.get(url, stream=True, timeout=CONFIG["CDN_TIMEOUT"]) as r:
                r.raise_for_status()
                tmp = target + '.part_dl'
                with open(tmp, 'wb') as f:
                    for chunk in r.iter_content(chunk_size=CONFIG["CHUNK_SIZE"]):
                        if self.app.stop_event.is_set():
                            os.remove(tmp)
                            return False
                        if chunk:
                            f.write(chunk)
            if os.path.getsize(tmp) > 0:
                os.replace(tmp, target)
                logger.info(f"[УСПЕХ] {os.path.basename(target)} | {time.time()-t0:.0f}с")
                return True
            os.remove(tmp)
            logger.error(f"[ОШИБКА] Пустой ответ: {url}")
            return False
        except (requests.exceptions.RequestException, OSError) as e:
            logger.error(f"[ОШИБКА] {url}: {e}")
            tmp = target + '.part_dl'
            if os.path.exists(tmp): os.remove(tmp)
            return False

    def process_direct_links(self, dest):
        """Главный метод: чтение ссылок, скачивание, комментирование обработанных"""
        urls = self._read_links()
        if not urls:
            logger.info("[ИНФО] direct_links.txt пуст (или все строки закомментированы).")
            return True
        logger.info(f"=== ПРЯМЫЕ ССЫЛКИ: {len(urls)} шт. ===")

        downloaded = skipped = failed = 0
        for url in urls:
            if self.app.stop_event.is_set():
                logger.warning("[ВНИМАНИЕ] Остановка по сигналу. Необработанные ссылки остались активными.")
                break
            outcome = self._process_single_link(url, dest)
            if outcome == 'downloaded': downloaded += 1
            elif outcome == 'skipped': skipped += 1
            else: failed += 1

        logger.info(f"[ИТОГ ПРЯМЫХ ССЫЛОК] Скачано: {downloaded} | Пропущено: {skipped} | Ошибок: {failed}")
        with self.app.stats_lock:
            self.app.stats['skipped'] += skipped
        self.last_direct_summary = f"Прямые ссылки: скачано {downloaded}, пропущено {skipped}, ошибок {failed}"
        return failed == 0

    def _process_single_link(self, url, dest):
        """Обработка одного URL. Возвращает: 'downloaded' | 'skipped' | 'failed'"""
        fname = self._filename_from_url(url)
        target = os.path.join(dest, fname)
        logger.info(f"[ПРЯМАЯ ССЫЛКА] {url} -> {fname}")

        if os.path.exists(target) and os.path.getsize(target) > 0:
            logger.info(f"  -> [ПРОПУСК] '{fname}' (уже существует)")
            self._comment_line(url)
            return 'skipped'

        size = self._head_size(url)
        if size:
            ok = self.app.engine.download_file_single(url, target, size)
            if not ok and not os.path.exists(target):
                ok = self._download_simple(url, target)
        else:
            ok = self._download_simple(url, target)

        if ok and os.path.exists(target) and os.path.getsize(target) > 0:
            self.app.chown_file(target)
            with self.app.stats_lock:
                self.app.stats['downloaded'] += 1
                self.app.stats['downloaded_bytes'] += os.path.getsize(target)
            self._comment_line(url)
            return 'downloaded'

        with self.app.stats_lock: self.app.stats['errors'] += 1
        logger.warning(f"[ВНИМАНИЕ] Не скачано (строка остаётся активной): {url}")
        return 'failed'
