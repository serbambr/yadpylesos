import http.cookiejar
import json
import os
import random
import sqlite3
import time

import requests
import urllib3
from requests.structures import CaseInsensitiveDict

# Импорт общих компонентов из основного скрипта
from yadpylesos import CONFIG, PROFILES, BaseCloudProvider, Colors, logger

# Ротация User-Agent: текущий профиль узнаём по UA, который реально стоит в сессии;
# ключи заголовков — объединение всех профилей (при уходе с Chrome снимаются его sec-ch-ua*).
_PROFILE_BY_UA = {p['User-Agent']: int(n) for n, p in PROFILES.items()}
_PROFILE_HEADER_KEYS = frozenset(k.lower() for p in PROFILES.values() for k in p)


# ==========================================
# КЛАСС: YandexAPIService
# ==========================================
class YandexAPIService(BaseCloudProvider):
    def __init__(self, app):
        super().__init__(app)
        self.session_api = requests.Session()
        self.session_api.headers.update(PROFILES.get(app.browser_choice, PROFILES['1']))
        self.session_api.headers.update({'Referer': 'https://disk.yandex.ru/'})

        self.session_cdn = requests.Session()
        self.session_cdn.headers.update(PROFILES.get(app.browser_choice, PROFILES['1']))

        if app.args.ssl_off:
            self.session_api.verify = False
            self.session_cdn.verify = False
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            print(f"{Colors.YELLOW}[ВНИМАНИЕ] Проверка SSL-сертификатов ОТКЛЮЧЕНА (--ssl-off).{Colors.NC}")

        if app.yad_token:
            self._init_auth_and_cookies(app)

        # RAM-буфер кэша дерева (refresh-путь; SSOT = БД, ADR-0001)
        self.yandex_cache = {}
        self.ban_wait_time = CONFIG["INITIAL_BAN_WAIT"]
        self.current_api_pause = 4.0
        self.consecutive_errors = 0
        self.MIN_API_PAUSE, self.MAX_API_PAUSE = 1.0, 5.0

    def _init_auth_and_cookies(self, app):
        # 1. Проверяем токен изолированно
        token_ok = False
        if app.yad_token:
            token_ok = self._test_credential(app.yad_token, is_token=True)
            if token_ok:
                self.session_api.headers.update({'Authorization': f'OAuth {app.yad_token}'})
                app.auth_status_msg = "OAuth 2.0"

        # 2. Проверяем куки изолированно (если файла нет, пропускаем)
        cookies_ok = False
        if os.path.exists(app.cookie_file):
            cookies_ok = self._test_credential(app.cookie_file, is_token=False)
            if cookies_ok:
                self.session_api.cookies = http.cookiejar.MozillaCookieJar(app.cookie_file)  # type: ignore[assignment]
                try: self.session_api.cookies.load(ignore_discard=True)  # type: ignore[attr-defined]
                except (http.cookiejar.LoadError, OSError): pass
                if not token_ok: app.auth_status_msg = "Cookies"

        # 3. Формируем честный отчет для лога
        self._set_auth_details(app, token_ok, cookies_ok)

    def _set_auth_details(self, app, token_ok, cookies_ok):
        methods = []
        if token_ok: methods.append("OAuth Токен")
        if cookies_ok: methods.append("Cookies")

        if methods:
            methods_str = " + ".join(methods)
            app.auth_details_msg = f"Доступ к API разрешен (200 OK). В сессию загружены: {methods_str}."
            if os.path.exists(app.cookie_file) and not cookies_ok:
                if getattr(self, "last_cred_error", None) == "network":
                    app.auth_details_msg += " (Cookies не проверены — сеть недоступна)."
                else:
                    app.auth_details_msg += " (Cookies отклонены Яндексом как невалидные)."
        else:
            if getattr(self, "last_cred_error", None) == "network":
                app.auth_status_msg = "НЕ ПРОВЕРЕНО"
                app.auth_details_msg = "Сеть недоступна — авторизация не проверялась."
            else:
                app.auth_status_msg = "Анонимный"
                app.auth_details_msg = "Токен и Cookies не найдены или невалидны. Работа анонимно."

    def _test_credential(self, credential, is_token=True):
        """Изолированная проверка токена или куков"""
        try:
            sess = requests.Session()
            if is_token:
                sess.headers.update({'Authorization': f'OAuth {credential}'})
            else:
                sess.cookies = http.cookiejar.MozillaCookieJar(credential)  # type: ignore[assignment]
                sess.cookies.load(ignore_discard=True)  # type: ignore[attr-defined]

            resp = sess.get('https://cloud-api.yandex.net/v1/disk/', timeout=10)
            self.last_cred_error = None if resp.status_code == 200 else "rejected"
            return resp.status_code == 200
        except (requests.exceptions.RequestException, http.cookiejar.LoadError, OSError):
            self.last_cred_error = "network"
            return False

    def _simulate_network_issues(self):
        rand_val = random.random()
        if rand_val < 0.6:
            class FakeResponse:
                def __init__(self):
                    self.status_code = 429
                    self.headers = {}
                    self.text = '<html>ban</html>'
                def json(self): return {'error': 'simulated ban'}
            return FakeResponse()
        elif rand_val < 0.8:
            raise requests.exceptions.ConnectionError("Simulated connection error")
        else:
            raise requests.exceptions.Timeout("Simulated timeout")

    def _is_silent_ban(self, resp):
        content_type = resp.headers.get('Content-Type', '')
        if 'text/html' in content_type: return True
        try:
            if '<html' in resp.text[:200].lower(): return True
        except (AttributeError, TypeError): pass
        return False

    def _handle_vpn_failover(self):
        """Бан Яндекса: подъем туннеля через сервис (pool-scan выбирает живой сервер)"""
        self.app.log("[КРИТИЧНО] Вероятна блокировка IP. Запуск VPN...")
        if self.app.vpn_manager.ensure('reactive'):
            self.app.vpn_manager.attach_http(self.session_api, self.session_cdn)
            self.app.log("[УСПЕХ] VPN-туннель активирован и протестирован. Трафик API и CDN переключен.")
            return True
        self.app.log("[ОШИБКА] VPN-туннель не поднят (пул пуст или все серверы недоступны).")
        return False

    def _handle_api_429(self, resp, url, params):
        with self.app.stats_lock:
            self.app.stats['retries'] += 1
        # Текущий профиль — по UA, который реально стоит в сессии: app.browser_choice может
        # с ним разойтись («опыт» из БД грузится после создания сессий) или быть не числом.
        ua = str(self.session_api.headers.get('User-Agent') or '')
        current = _PROFILE_BY_UA.get(ua, 1)
        self.browser_choice = str(current % len(PROFILES) + 1)
        # app.browser_choice — тот же профиль: его читают «опыт» (save_global_state) и новый провайдер
        self.app.browser_choice = self.browser_choice
        self._rotate_user_agent(self.browser_choice)
        self.app.log(f"[ВНИМАНИЕ] Смена User-Agent из-за 429: профиль {current} -> {self.browser_choice}.")
        self.current_api_pause = min(self.MAX_API_PAUSE, self.current_api_pause * 1.5)
        retry_after = resp.headers.get('Retry-After')
        wait_time = int(retry_after) + 10 if retry_after and retry_after.isdigit() else self.ban_wait_time
        self.ban_wait_time = min(self.ban_wait_time * 2, CONFIG["MAX_BAN_WAIT"])
        self.consecutive_errors += 1

        if self.consecutive_errors >= self.app.vpn_manager.rotate_after:
            self.app.log("[КРИТИЧНО] Пауза. Сеть или API недоступны.")
            return self._recover_after_bans()

        self.app.set_status(f"[БАН 429] Ожидание {wait_time} сек")
        self.app.stop_event.wait(timeout=wait_time)
        return 'continue'

    def _rotate_user_agent(self, profile):
        """К-74: ротация на ОБОИХ сессиях (API и CDN — единый отпечаток клиента)"""
        headers = PROFILES.get(profile, PROFILES['1'])
        for session in (self.session_api, self.session_cdn):
            # Заголовки подменяются целиком: потоки скачивания читают их в это же время.
            # Чужие ключи профиля снимаются (после Chrome не летят его sec-ch-ua* с Firefox).
            merged = CaseInsensitiveDict((k, v) for k, v in session.headers.items() if k.lower() not in _PROFILE_HEADER_KEYS)
            merged.update(headers)
            session.headers = merged

    def _recover_after_bans(self):
        """Провал ротации/фаиловера: сохранение опыта через ПРОВАЙДЕР-контракт
        (save_cache у провайдера, БД-реформа) и честный апоптоз"""
        if self.session_api.proxies:
            rotated = self.app.vpn_manager.rotate('yandex-ban-under-tunnel')
        else:
            rotated = self._handle_vpn_failover()
        if rotated:
            self.consecutive_errors = 0
            self.ban_wait_time = CONFIG["INITIAL_BAN_WAIT"]
            self.current_api_pause = self.MIN_API_PAUSE
            return 'reset'
        self.save_cache(self.app)
        self.app.db.save_global_state(self.app)
        raise SystemExit("vpn rotation failed: no available tunnel server")

    def _handle_api_http_errors(self, resp):
        if resp.status_code in (401, 403):
            logger.error(f"[ОШИБКА] Доступ запрещен ({resp.status_code}). Файл или ссылка недоступны.")
            return 'fail'
        if 500 <= resp.status_code <= 599:
            logger.warning(f"[ВНИМАНИЕ] Сервер Яндекса недоступен ({resp.status_code}). Повтор через 15 сек.")
            self.app.stop_event.wait(timeout=15)
            return 'continue'
        return None

    def _handle_api_exceptions(self, e, url, params):
        """№125.П6: слепое ожидание 60 с заменено диагностикой доступности (см. check_api_availability).
        Решение (пауза/пауза+VPN/остановка) принимается ПОСЛЕ выяснения, что именно недоступно."""
        if isinstance(e, requests.exceptions.Timeout):
            self.app.set_status("[ОШИБКА: ТИП - TIMEOUT] Диагностика доступности")
        elif isinstance(e, requests.exceptions.ConnectionError):
            self.app.set_status("[ОШИБКА: ТИП - CONNECTION] Диагностика доступности")
        elif isinstance(e, requests.exceptions.RequestException):
            self.app.set_status(f"[ОШИБКА: ТИП - UNKNOWN] {str(e)[:50]}. Диагностика доступности")
        else:
            return False
        return self.check_api_availability()

    def _probe_internet_same_route(self):
        """№125: проба интернета тем же маршрутом, что и запросы к Яндексу
        (как _check_internet у DownloadEngine: туннель поднят — через туннель, нет — напрямую).
        204 от gstatic = интернет есть."""
        try:
            proxies = self.session_cdn.proxies or None
            resp = requests.get('http://www.gstatic.com/generate_204', proxies=proxies, timeout=10)
            return resp.status_code == 204
        except Exception:  # noqa: BLE001
            return False

    def check_api_availability(self):
        """№125 (п.4 + п.6): вызывается при любой ошибке недоступности API перед принятием
        решения. Шаги: 1) прямая проба API; 2) нет — проба интернета тем же маршрутом;
        3) интернет есть, API нет — подъём туннеля через существующий _handle_vpn_failover();
        4) повторная проба через туннель; 5) успех — сброс ошибок, короткий ретрай;
        провал — честная остановка по §6."""
        try:
            proxies = self.session_api.proxies or None
            resp = requests.get('https://cloud-api.yandex.net/v1/disk/', proxies=proxies, timeout=10)
            api_direct_ok = resp.status_code in (200, 401)
        except Exception:  # noqa: BLE001
            api_direct_ok = False
        if api_direct_ok:
            logger.info("[INFO] API-серверы Яндекса отвечают (прямая проба). Повтор вызова.")
            self.consecutive_errors = 0
            self.app.stop_event.wait(timeout=15)
            return True

        if not self._probe_internet_same_route():
            logger.critical("[КРИТИЧНО] Интернет недоступен. Остановка: без сети продолжение невозможно.")
            self.save_cache(self.app)
            self.app.db.save_global_state(self.app)
            raise SystemExit("no internet: api unreachable, internet down")

        logger.warning("[ВНИМАНИЕ] API Яндекса недоступен напрямую, интернет работает. Поднимаем VPN...")
        if not self._handle_vpn_failover():
            logger.critical("[КРИТИЧНО] VPN-туннель не поднят. Остановка: API недоступен, обходного пути нет.")
            self.save_cache(self.app)
            self.app.db.save_global_state(self.app)
            raise SystemExit("api unreachable: vpn pool exhausted")

        try:
            resp = self.session_api.get('https://cloud-api.yandex.net/v1/disk/', timeout=10)
            api_tunnel_ok = resp.status_code in (200, 401)
        except Exception:  # noqa: BLE001
            api_tunnel_ok = False
        if api_tunnel_ok:
            logger.info("[УСПЕХ] API-серверы Яндекса отвечают через VPN. Повтор вызова.")
            self.consecutive_errors = 0
            self.app.stop_event.wait(timeout=15)
            return True

        logger.critical("[КРИТИЧНО] API Яндекса недоступен и через VPN. Остановка: дальнейшие попытки бессмысленны.")
        self.save_cache(self.app)
        self.app.db.save_global_state(self.app)
        raise SystemExit("api unreachable after vpn failover")

    def _get_valid_api_response(self, resp, url, params):
        http_err = self._handle_api_http_errors(resp)
        if http_err == 'fail': return None
        if http_err == 'continue': return 'retry'

        if resp.status_code == 429:
            verdict = self._handle_api_429(resp, url, params)
            if verdict == 'continue': return 'retry'
            return verdict

        if self._is_silent_ban(resp):
            with self.app.stats_lock: self.app.stats['retries'] += 1
            logger.warning("[ВНИМАНИЕ] API вернуло HTML вместо JSON. Возможен тихий бан.")
            self.app.stop_event.wait(timeout=self.ban_wait_time)
            self.ban_wait_time = min(self.ban_wait_time * 2, CONFIG["MAX_BAN_WAIT"])
            return 'retry'

        resp_json = resp.json()
        if 'error' in resp_json:
            with self.app.stats_lock: self.app.stats['retries'] += 1
            self.current_api_pause = min(self.MAX_API_PAUSE, self.current_api_pause * 1.5)
            self.app.set_status(f"[БАН API] {resp_json.get('message', '')}. Ожидание {self.ban_wait_time} сек")
            self.app.stop_event.wait(timeout=self.ban_wait_time)
            self.ban_wait_time = min(self.ban_wait_time * 2, CONFIG["MAX_BAN_WAIT"])
            return 'retry'
        return resp_json

    def fetch_yandex_api(self, url, params):
        """Ядро API-вызова: AIMD-контур, фаиловер (rotate_after), максимум 3 сброса"""
        attempt = 0
        failover_rounds = 0
        while attempt < CONFIG["MAX_RETRIES"]:
            try:
                t = time.time()
                if self.app.simulate_ban:
                    resp = self._simulate_network_issues()
                else:
                    resp = self.session_api.get(url, params=params, timeout=CONFIG["API_TIMEOUT"])
                with self.app.stats_lock:
                    self.app.stats['api_time'] += time.time() - t
                    self.app.stats['api_req_count'] += 1

                result = self._get_valid_api_response(resp, url, params)
                if result == 'retry':
                    attempt += 1
                    continue
                if result == 'reset':
                    failover_rounds += 1
                    if failover_rounds > 3:
                        self.save_cache(self.app)
                        self.app.db.save_global_state(self.app)
                        raise SystemExit("failover exhausted: >3 tunnel resets without progress")
                    attempt = 0
                    continue
                if result is None: return None

                self.ban_wait_time = CONFIG["INITIAL_BAN_WAIT"]
                self.current_api_pause = max(self.MIN_API_PAUSE, self.current_api_pause - 0.1)
                self.consecutive_errors = 0
                return result
            except Exception as e:  # noqa: BLE001
                if not self._handle_api_exceptions(e, url, params):
                    raise
            attempt += 1
        return None

    def fetch_api_items(self, public_key, current_path, api_url):
        params = {"public_key": public_key, "limit": 1000}
        if current_path: params["path"] = current_path
        offset = 0; all_items = []; rev = None
        while True:
            params["offset"] = offset
            resp = self.fetch_yandex_api(api_url, params)
            if not resp: return None, None
            if '_embedded' not in resp and 'error' not in resp:
                logger.error(f"{Colors.RED}[ТРЕВОГА: ЯНДЕКС ИЗМЕНИЛ API] Отсутствует ключ _embedded.{Colors.NC}")
                self.save_cache(self.app)
                raise SystemExit("яндекс изменил api")
            items = resp.get('_embedded', {}).get('items', [])
            if not items: break
            all_items.extend(items)
            if offset == 0: rev = resp.get('revision')
            if len(items) < 1000: break
            offset += 1000
        return all_items, rev

    def preflight_api_check(self):
        try:
            resp = self.session_api.get('https://cloud-api.yandex.net/v1/disk/', timeout=10)
            if resp.status_code == 401 and 'Authorization' in self.session_api.headers:
                self.app.log("[КРИТИЧНО] OAuth токен невалиден (401).")
                self.session_api.headers.pop('Authorization', None)
                resp_cookies = self.session_api.get('https://cloud-api.yandex.net/v1/disk/', timeout=10)
                if resp_cookies.status_code == 200:
                    self.app.log("[УСПЕХ] Cookies валидны! Работаем по кукам.")
                    self.app.auth_status_msg = "Только Cookies"
                else:
                    self.app.log("[ВНИМАНИЕ] Переход в анонимный режим через 15 сек...")
                    self.app.stop_event.wait(timeout=15)
                    self.app.auth_status_msg = "Анонимный"
            elif resp.status_code == 200:
                # №125.П2: дубль убран — режим авторизации уже печатается в log_startup_info
                pass
        except requests.exceptions.RequestException as e:
            self.app.log(f"[ВНИМАНИЕ] Ошибка проверки API: {e}")

    def load_cache(self, app):
        """Кэш дерева: отчёт о наличии и возрасте (SSOT = БД; чтение фактического состояния)"""
        c = self.app.db.conn.cursor()  # type: ignore[union-attr]
        c.execute("SELECT count(*) FROM yandex_tree WHERE public_key=?", (app.link,))
        count = c.fetchone()[0]
        if count > 0 and not app.refresh_cache:
            # №125.П3: возраст кеша — решает, можно ли верить кешу без обновления
            c.execute("SELECT MAX(cached_at) FROM yandex_tree WHERE public_key=?", (app.link,))
            row = c.fetchone()
            age_str = "возраст неизвестен"
            if row and row[0]:
                age_h = (time.time() - int(row[0])) / 3600
                age_str = f"последний обход {time.strftime('%Y-%m-%d %H:%M', time.localtime(int(row[0])))} ({age_h:.0f} ч назад)"
            logger.info(f"[INFO] Кэш дерева: Найдено {count} папок в SQLite, {age_str}.")
        else:
            if app.refresh_cache:
                logger.warning("[ВНИМАНИЕ] Режим --refresh-cache. Кэш будет сброшен.")
            else:
                logger.info("[INFO] Кэш дерева: Не обнаружен. Будет создан новый.")

    def save_cache(self, app):
        """RAM-буфер -> yandex_tree (refresh-путь); atomic-ошибки видимы (К-31)"""
        if app.refresh_cache and self.yandex_cache:
            try:
                c = self.app.db.conn.cursor()  # type: ignore[union-attr]
                c.execute("DELETE FROM yandex_tree WHERE public_key=?", (app.link,))
                data = [(app.link, path, d.get('revision',''), json.dumps(d.get('items',[])), app.host_dest, int(time.time())) for path, d in self.yandex_cache.items()]
                c.executemany("INSERT INTO yandex_tree (public_key, path, revision, items, host_dest, cached_at) VALUES (?, ?, ?, ?, ?, ?)", data)
                self.app.db.conn.commit()  # type: ignore[union-attr]
            except (sqlite3.DatabaseError, OSError) as e:
                logger.warning(f"[ВНИМАНИЕ] Кэш дерева не сохранён: {e}")

    def map_yandex_item(self, raw_item):
        return {'api_path': raw_item.get('path', ''), 'name': raw_item.get('name', ''), 'size': raw_item.get('size', 0), 'type': raw_item.get('type', ''), 'md5': raw_item.get('md5', '')}
