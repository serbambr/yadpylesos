import hashlib
import os
import re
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
        """Чтение direct_links.txt: URL без дубликатов, пропуская комментарии и пустые.
        Файл не прочитан (нет, каталог, нет прав) — None: это не «пуст», а отказ."""
        urls = []
        try:
            with open(self.links_file, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith('#'): continue
                    if line not in urls: urls.append(line)
        except OSError as e:
            logger.error(f"[ОШИБКА] Не удалось прочитать {self.links_file}: {e}")
            return None
        return urls

    def _comment_line(self, url):
        """Комментирование обработанной строки (успех или пропуск) — перезапись файла по месту.
        К-68 пересмотрен: каталог /config в контейнере доступен только на чтение — временный файл
        рядом со списком не создать, а os.replace поверх подключённого тома запрещён ядром (EBUSY).
        Поэтому «tmp + os.replace» внутри контейнера всегда заканчивался предупреждением, и
        обработанные ссылки оставались активными. Теперь файл читается и пишется через один
        дескриптор с усечением: тот же inode (том остаётся тем же), права не меняются.
        Замена не атомарна: список мал, окно записи — миллисекунды."""
        try:
            with open(self.links_file, 'r+', encoding='utf-8') as f:
                lines = f.readlines()
                f.seek(0)
                for line in lines:
                    if line.strip() == url:
                        f.write(f"# {url}\n")
                    else:
                        f.write(line)
                f.truncate()
            logger.info(f"[ИНФО] Строка закомментирована: {url}")
        except OSError as e:
            logger.warning(f"[ВНИМАНИЕ] Не удалось закомментировать строку: {e}")

    @staticmethod
    def _link_hash(url):
        """К-69: стабильный хэш ссылки вместо рандомизированного hash() (одна ссылка = одно имя)"""
        return hashlib.md5(url.encode('utf-8'), usedforsecurity=False).hexdigest()[:8]

    def _name_from_disposition(self, value):
        """Имя из Content-Disposition: filename* (RFC 5987) важнее filename; имени нет — ''"""
        return self._extended_filename(value) or self._plain_filename(value)

    def _extended_filename(self, value):
        """filename* (RFC 5987): charset'lang'percent-код; значения нет или оно битое — ''"""
        ext = re.search(r"filename\*\s*=\s*\"?([^\";\s]+)", value or '', re.I)
        if not ext:
            return ''
        parts = ext.group(1).split("'", 2)
        # имя пригодно, только если значение — цельный percent-код; обрыв вроде bad%ZZ — не имя
        if len(parts) != 3 or not re.fullmatch(r'(?:%[0-9A-Fa-f]{2}|[^%])*', parts[2]):
            return ''
        try:
            return unquote(parts[2], encoding=parts[0] or 'utf-8', errors='strict')
        except (UnicodeDecodeError, LookupError):
            return ''

    def _plain_filename(self, value):
        """filename= из Content-Disposition (в кавычках или без); имени нет — ''"""
        plain = re.search(r"filename\s*=\s*(?:\"((?:[^\"\\]|\\.)*)\"|([^;]*))", value or '', re.I)
        if not plain:
            return ''
        name = (plain.group(1) or plain.group(2) or '').replace('\\"', '"').strip()
        return unquote(name, errors='replace')

    def _clean_name(self, raw):
        """Имя к имени файла на диске: без пути, percent-декодировано, очищено sanitize_filename"""
        return self.app.sanitize_filename(unquote(os.path.basename(raw.replace('\\', '/'))))

    @staticmethod
    def _has_ext(name):
        """Имя с расширением («video.mp4»), а не без («get», «123»)"""
        return 2 <= len(os.path.splitext(name)[1]) <= 7

    def _filename_from_url(self, url, resp=None):
        """Имя файла ссылки: Content-Disposition ответа; иначе последний элемент пути
        адреса после перенаправлений или путь самой ссылки — имя с расширением важнее имени без
        (адрес без имени даёт «get», «123»). Имени нет нигде — file_<хэш ссылки>.bin (К-69)"""
        names = [self._clean_name(os.path.basename(urlparse(url).path))]  # путь самой ссылки
        if resp is not None:
            cd = self._clean_name(self._name_from_disposition(resp.headers.get('Content-Disposition')))
            if cd:  # после очистки пусто («..») — не имя: смотрим адреса
                return cd
            if resp.url:
                names.insert(0, self._clean_name(os.path.basename(urlparse(resp.url).path)))
        names = [n for n in names if n]
        if not names:
            return f"file_{self._link_hash(url)}.bin"
        return next((n for n in names if self._has_ext(n)), names[0])

    def _name_taken(self, url, name, dest, size):
        """Под этим именем на диске лежит файл другого размера — файл другой ссылки.
        Для имени-хэша (file_<хэш>.bin) такого не бывает: оно уникально для ссылки"""
        if size is None or name == f"file_{self._link_hash(url)}.bin":
            return False
        try:
            on_disk_size = os.path.getsize(os.path.join(dest, name))
        except OSError:
            return False
        return on_disk_size > 0 and on_disk_size != size

    def _head(self, url):
        """HEAD-запрос: ответ сервера (имя, размер) или None — сервер HEAD не отдаёт"""
        try:
            return self.session_cdn.head(url, timeout=15, allow_redirects=True)
        except requests.exceptions.RequestException:
            return None

    @staticmethod
    def _content_length(resp):
        """Content-Length ответа или None (заголовка нет или значение не число)"""
        length = resp.headers.get('Content-Length') if resp is not None else None
        try:
            return int(length) if length and int(length) >= 0 else None
        except ValueError:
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
        if urls is None:
            logger.error("[ОШИБКА] Файл прямых ссылок не прочитан — сессия прекращена.")
            return False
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
        head = self._head(url)
        size = self._content_length(head)
        fname = self._filename_from_url(url, head)
        target = os.path.join(dest, fname)
        logger.info(f"[ПРЯМАЯ ССЫЛКА] {url} -> {fname}")

        # Имя занято файлом другого размера: на диске лежит файл другой ссылки. К-69: своя копия —
        # под именем с хэшем ссылки, у разных ссылок он разный
        if self._name_taken(url, fname, dest, size):
            base, ext = os.path.splitext(fname)
            fname = f"{base}_{self._link_hash(url)}{ext}"
            target = os.path.join(dest, fname)
            logger.warning(f"  -> [ВНИМАНИЕ] '{base}' на диске уже есть другого размера "
                           f"(на сервере {size}Б): скачиваю как '{fname}'")

        if os.path.exists(target) and os.path.getsize(target) > 0:
            logger.info(f"  -> [ПРОПУСК] '{fname}' (уже существует)")
            self._comment_line(url)
            return 'skipped'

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
