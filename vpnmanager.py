import glob
import json
import os
import socket
import subprocess
import threading
import time
import urllib.parse
from datetime import datetime

import requests

from yadpylesos import CONFIG, Colors, logger


class VpnManager:
    """BL-VPN: Автономный модуль управления VPN (Xray-core).
    Ядро VpnService: единственный владелец процесса Xray, pool-scan, watchdog."""
    ROTATE_AFTER_DEFAULT = 5
    SCAN_TIMEOUT_DEFAULT = 20

    def __init__(self, app, vpn_dir, report_dir, stop_event):
        self.app = app
        self.vpn_dir = vpn_dir
        self.report_dir = report_dir
        self.stop_event = stop_event
        self.runtime_file = os.path.join(vpn_dir, 'config_runtime.json')
        self.log_file = os.path.join(report_dir, 'xray.log')
        self.audit_file = os.path.join(report_dir, 'vpn_audit.log')
        try:
            self.proxy_port = int(str(os.environ.get('PROXY_PORT', '10808')).strip())
        except ValueError:
            raise SystemExit("[КРИТИЧНО] PROXY_PORT не является числом. Проверьте .env.")
        self.http_proxy_port = self.proxy_port + 1  # 10809
        self.http_proxy_url = f"http://127.0.0.1:{self.http_proxy_port}"

        # --- Ядро VpnService: единственный владелец процесса Xray ---
        self.all_proxies = []
        self.current_proxy_idx = 0
        self.critical_failure = False
        # mypy: тип поля — словарь прокси или None (присвоения dict в start/failover)
        self.proxies = None  # type: dict | None
        self._process = None
        self._state = 'down'              # down | starting | up | exhausted
        self._reason = None               # причина, удерживающая туннель (force/reactive - sticky)
        self._watchdog_thread = None
        self._watchdog_stop = threading.Event()
        self._hold_reason = None
        # А-18/SSOT: пороги читаются из env ОДИН раз при создании (дефолты из констант)
        self.rotate_after = self._env_int('VPN_ROTATE_AFTER', self.ROTATE_AFTER_DEFAULT)
        self.scan_timeout = self._env_int('VPN_SCAN_TIMEOUT', self.SCAN_TIMEOUT_DEFAULT)

    @staticmethod
    def _env_int(name, default):
        """Единая точка env-валидации порогов (SSOT; мусор в .env -> человекочитаемо)"""
        raw = os.environ.get(name, str(default))
        try:
            return int(raw)
        except ValueError:
            raise SystemExit(f"[КРИТИЧНО] {name}='{raw}' не является числом. Проверьте .env.")

    @property
    def process(self):
        """Процесс Xray или None (совместимость: чтение/запись/удаление;
        пишет _test_single_server, читают провайдеры)"""
        return self._process

    @process.setter
    def process(self, value):
        self._process = value

    @process.deleter
    def process(self):
        self._process = None

    # proxies: обычный атрибут (пишут ядро и Яндекс-провайдер; читает apivideo)

    def _audit(self, event, server, reason):
        """Единая точка аудита: vpn_audit.log с причиной события"""
        try:
            with open(self.audit_file, 'a', encoding='utf-8') as f:
                timestamp = datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S')
                f.write(f"[{timestamp}] Событие: {event} | Сервер: {server} | Причина: {reason}\n")
        except OSError:
            pass

    def _active_name(self):
        return getattr(self, 'active_server_name', 'Н/Д')

    def _parse_uri(self, line):
        """Парсинг vless://, trojan:// в формат Xray JSON.
        А-7: содержимое URI в логи не утекает (маска <uri>)"""
        try:
            parsed = urllib.parse.urlparse(line)
            name = urllib.parse.unquote(parsed.fragment) if parsed.fragment else f"{parsed.hostname}:{parsed.port}"
            proto = parsed.scheme.lower()
            params = {}
            for p in parsed.query.split('&'):
                if '=' in p:
                    k, v = p.split('=', 1)
                    params[k] = urllib.parse.unquote(v)

            if proto == 'vless':
                user = {'id': parsed.username, 'encryption': 'none'}
                if params.get('flow'): user['flow'] = params.get('flow')

                stream: dict = {'network': params.get('type', 'tcp')}
                security = params.get('security', 'none')

                if security == 'reality':
                    stream['security'] = 'reality'
                    stream['realitySettings'] = {
                        'serverName': params.get('sni', ''),
                        'fingerprint': params.get('fp', 'chrome'),
                        'publicKey': params.get('pbk', ''),
                        'shortId': params.get('sid', ''),
                        'spiderX': params.get('spx', '/')
                    }
                elif security == 'tls':
                    stream['security'] = 'tls'
                    stream['tlsSettings'] = {'serverName': params.get('sni', '')}

                return {
                    'tag': name,
                    'protocol': 'vless',
                    'settings': {'vnext': [{'address': parsed.hostname, 'port': parsed.port, 'users': [user]}]},
                    'streamSettings': stream
                }
            if proto == 'trojan':
                stream = {'network': params.get('type', 'tcp'), 'security': 'tls', 'tlsSettings': {'serverName': params.get('sni', parsed.hostname)}}
                return {
                    'tag': name,
                    'protocol': 'trojan',
                    'settings': {'servers': [{'address': parsed.hostname, 'port': parsed.port, 'password': parsed.username}]},
                    'streamSettings': stream
                }
        except (ValueError, TypeError, AttributeError, KeyError) as e:  # noqa: BLE001
            # А-7: без фрагмента URI (uuid/пароль в первых 50 символах)
            logger.warning(f"[ВНИМАНИЕ] VPN парсер URI: Ошибка чтения <uri>: {e}")
        return None

    def _parse_xray_json(self, content):
        """Извлечение outbound из готового JSON конфига Xray"""
        try:
            data = json.loads(content)
            outbounds = data.get('outbounds', [])
            for ob in outbounds:
                if ob.get('tag') in ('proxy', 'vless', 'trojan', 'hysteria'):
                    proto = ob.get('protocol')
                    if proto == 'vless':
                        addr = ob.get('settings', {}).get('vnext', [{}])[0].get('address', 'unknown')
                    elif proto == 'trojan':
                        addr = ob.get('settings', {}).get('servers', [{}])[0].get('address', 'unknown')
                    else:
                        addr = 'unknown'

                    port = ob.get('settings', {}).get('vnext', [{}])[0].get('port', 'unknown') if proto == 'vless' else ob.get('settings', {}).get('servers', [{}])[0].get('port', 'unknown')
                    base_name = data.get('remarks', '') or f"{proto}_{addr}:{port}"
                    ob['tag'] = base_name
                    return ob
        except (json.JSONDecodeError, KeyError, IndexError, TypeError) as e:  # noqa: BLE001
            logger.warning(f"[ВНИМАНИЕ] VPN парсер JSON: Ошибка чтения: {e}")
        return None

    def _load_proxies_from_files(self):
        proxies: list = []
        for filepath in glob.glob(os.path.join(self.vpn_dir, 'link*.txt')):
            self._load_proxies_from_file(filepath, proxies)

        self._ensure_unique_names(proxies)
        return proxies

    def _load_proxies_from_file(self, filepath, proxies):
        try:
            with open(filepath, 'r', encoding='utf-8') as f:
                content = f.read().strip()
                if not content: return
                if content.startswith('{'):
                    p = self._parse_xray_json(content)
                    if p: proxies.append(p)
                else:
                    for line in content.splitlines():
                        line = line.strip()
                        if not line or line.startswith('#'): continue
                        p = self._parse_uri(line)
                        if p: proxies.append(p)
        except OSError: pass

    def _ensure_unique_names(self, proxies):
        seen_tags = set()
        for i, p in enumerate(proxies):
            base_tag = p.get('tag', f'proxy_{i}')
            if base_tag == 'proxy' or not base_tag: base_tag = f'proxy_{i}'
            new_tag = base_tag
            counter = 1
            while new_tag in seen_tags:
                new_tag = f"{base_tag}_{counter}"
                counter += 1
            seen_tags.add(new_tag)
            p['tag'] = new_tag

    def _generate_config(self, proxy=None):
        """Генерация config_runtime.json: сервер из ротации по индексу либо явно переданный"""
        if not self.all_proxies:
            self.all_proxies = self._load_proxies_from_files()

        if proxy is None:
            if not self.all_proxies: return None
            proxy = self.all_proxies[self.current_proxy_idx]

        self.active_server_name = proxy.get('tag', 'unknown')
        outbound = dict(proxy)
        outbound['tag'] = 'proxy'

        inbounds = [
            {"tag": "socks-in", "port": self.proxy_port, "listen": "127.0.0.1", "protocol": "socks", "settings": {"udp": True}},
            {"tag": "http-in", "port": self.http_proxy_port, "listen": "127.0.0.1", "protocol": "http", "settings": {}}
        ]
        outbounds = [outbound, {"tag": "direct", "protocol": "freedom", "settings": {}}, {"tag": "block", "protocol": "blackhole", "settings": {}}]
        routing = {"domainStrategy": "AsIs", "rules": [{"type": "field", "ip": ["geoip:private"], "outboundTag": "direct"}]}

        return {
            "log": {"loglevel": "warning"},
            "inbounds": inbounds,
            "outbounds": outbounds,
            "routing": routing
        }

    def _wait_for_port(self, port, timeout=15):
        start_time = time.time()
        while time.time() - start_time < timeout:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(1)
                if s.connect_ex(('127.0.0.1', port)) == 0: return True
            # Ожидание прерывается сигналом остановки: docker stop не ждёт остаток таймаута
            if self.stop_event.wait(1):
                return False
        return False

    # --- Публичное ядро VpnService ---

    def ensure(self, reason):
        """Поднять туннель с pool-scan. Идемпотентно. Sticky-причины: force, reactive.
        tg-login: hold — watchdog не ротирует туннель до конца интерактивной фазы."""
        if self._state == 'up':
            return True
        if self._state == 'exhausted':
            return False
        if not self._pool_scan(reason):
            return False
        if reason in ('force', 'reactive'):
            self._reason = reason
        self._state = 'up'
        self._hold_reason = reason if reason == 'tg-login' else None
        self._start_watchdog_if_needed()
        return True

    def release(self, reason):
        """Погасить туннель, если его держит только эта не-sticky причина"""
        if self._state != 'up' or self._reason in ('force', 'reactive'):
            return False
        if reason != self._reason:
            return False
        self._shutdown_tunnel()
        return True

    def rotate(self, reason):
        """Переключиться на следующий живой сервер (pool-scan от следующего индекса)"""
        if self._state == 'exhausted':
            return False
        self._audit('rotate', self._active_name(), reason)
        self.current_proxy_idx += 1
        return self._pool_scan(reason, rotate=True)

    def is_up(self):
        return self._state == 'up'

    def socks_proxy(self):
        """SOCKS-конфиг для pyrogram/MTProto (Q41: гибрид, SOCKS только здесь)"""
        if self._state == 'up':
            return dict(scheme='socks5', hostname='127.0.0.1', port=self.proxy_port, enabled=True)
        return None

    def attach_http(self, *sessions):
        """Применить HTTP-прокси к requests-сессиям (дефолт для утилит)"""
        if self._state == 'up':
            for s in sessions:
                s.proxies = {'http': self.http_proxy_url, 'https': self.http_proxy_url}
            return True
        return False

    # --- Внутренности жизненного цикла ---

    def _pool_scan(self, reason, rotate=False):
        """Перебор пула до первого живого сервера. Максимум один полный круг."""
        if not self.all_proxies:
            self.all_proxies = self._load_proxies_from_files()
        if not self.all_proxies:
            self._state = 'exhausted'
            self.critical_failure = True
            logger.error("[КРИТИЧНО] Пул VPN пуст. Проверьте vpn/link*.txt")
            self._audit('fail', 'pool', 'empty')
            return False

        total = len(self.all_proxies)
        for _ in range(total):
            if self.stop_event.is_set():
                return False
            if self.current_proxy_idx >= total:
                self.current_proxy_idx = 0
            idx = self.current_proxy_idx
            server = self.all_proxies[idx]
            if self._try_start_server(server, idx, total):
                self.active_server_name = server.get('tag', 'unknown')
                self._state = 'up'
                return True
            self.current_proxy_idx += 1
        self._state = 'exhausted'
        self.critical_failure = True
        logger.error("[КРИТИЧНО] Все VPN серверы исчерпаны.")
        self._audit('fail', 'pool', 'all-dead')
        return False

    def _try_start_server(self, server, idx, total):
        """Старт одного сервера: конфиг -> Xray -> порт -> тест. False = мёртв, следующий."""
        config_data = self._generate_config(proxy=server)
        try:
            with open(self.runtime_file, 'w', encoding='utf-8') as f:
                json.dump(config_data, f, indent=2)
        except (OSError, TypeError):
            return False

        logger.info(f"[INFO] VPN: сервер {idx + 1}/{total} ({server.get('tag', 'unknown')})...")
        try:
            if os.path.exists(self.log_file) and os.path.getsize(self.log_file) > CONFIG["MAX_LOG_SIZE"]:
                os.remove(self.log_file)
        except OSError:
            pass

        try:
            env = os.environ.copy()
            env['XRAY_LOCATION_ASSET'] = '/etc/xray'
            with open(self.log_file, 'a', encoding='utf-8') as xray_log:
                self._process = subprocess.Popen(['xray', 'run', '-c', self.runtime_file], stdout=xray_log, stderr=subprocess.STDOUT, env=env)
            if not self._wait_for_port(self.http_proxy_port, self.scan_timeout):
                logger.warning(f"[ВНИМАНИЕ] Сервер {idx + 1}/{total} не открыл порт. Следующий.")
                self._kill_process()
                return False
            if not self.test_tunnel():
                logger.warning(f"[ВНИМАНИЕ] Сервер {idx + 1}/{total} не прошёл тест туннеля. Следующий.")
                self._audit('skip', server.get('tag', 'unknown'), 'tunnel-test-failed')
                self._kill_process()
                return False
            logger.info(f"[УСПЕХ] VPN-туннель активен через {server.get('tag', 'unknown')}.")
            self._audit('start', server.get('tag', 'unknown'), 'pool-scan')
            return True
        except OSError as e:
            logger.warning(f"[ВНИМАНИЕ] Сервер {idx + 1}/{total}: ошибка запуска Xray ({e}). Следующий.")
            self._kill_process()
            return False

    def _kill_process(self):
        if self._process and self._process.poll() is None:
            self._process.terminate()
            try:
                self._process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._process.kill()
        self._process = None

    def _shutdown_tunnel(self):
        """Полная остановка туннеля и watchdog.
        А-13: watchdog-сон прерывается explicitly (set + короткий wait) до join —
        join не отваливается по таймауту на спящем в wait(60) потоке."""
        self._hold_reason = None
        if self._process is not None and self._process.poll() is None:
            logger.info("[INFO] Остановка процесса Xray...")
            self._audit('stop', self._active_name(), 'release')
        self._watchdog_stop.set()
        if self._watchdog_thread and self._watchdog_thread.is_alive():
            # А-13: будим спящий wait(60) — поток выйдет в течение ~0.1с
            self._watchdog_stop.wait(0.1)
            self._watchdog_thread.join(timeout=3)
        self._watchdog_stop.clear()
        self._watchdog_thread = None
        self._kill_process()
        self._remove_runtime()
        self._state = 'down'
        self._reason = None

    def _remove_runtime(self):
        try:
            if os.path.exists(self.runtime_file):
                os.remove(self.runtime_file)
        except OSError:
            pass

    def stop(self):
        """Обёртка: полная остановка туннеля (старый контракт: безусловно)"""
        self._shutdown_tunnel()

    def test_tunnel(self):
        try:
            proxies = {'http': f'http://127.0.0.1:{self.http_proxy_port}', 'https': f'http://127.0.0.1:{self.http_proxy_port}'}
            resp = requests.get('http://www.gstatic.com/generate_204', proxies=proxies, timeout=10)
            return resp.status_code == 204
        except requests.RequestException:  # noqa: BLE001
            return False

    def _watchdog_loop(self):
        failed_checks = 0
        while not self._watchdog_stop.wait(60):
            if self._state != 'up':
                return
            if self._hold_reason is not None:
                # Интерактивная фаза (логин): ротация отложена до её завершения
                continue
            if self._process is None or self._process.poll() is not None:
                logger.error("[КРИТИЧНО] Процесс Xray упал! Ротация...")
                self._audit('fail', self._active_name(), 'process-crashed')
                if not self.rotate('process-crashed'):
                    return
                failed_checks = 0
                continue
            if self.test_tunnel():
                failed_checks = 0
            else:
                failed_checks += 1
                if failed_checks >= 5:
                    logger.error("[КРИТИЧНО] Xray завис (5 неудачных проверок). Ротация...")
                    self._audit('fail', self._active_name(), 'tunnel-frozen')
                    if not self.rotate('tunnel-frozen'):
                        return
                    failed_checks = 0

    def _start_watchdog_if_needed(self):
        if self._watchdog_thread and self._watchdog_thread.is_alive():
            return
        self._watchdog_stop.clear()
        self._watchdog_thread = threading.Thread(target=self._watchdog_loop, name="VpnWatchdog", daemon=True)
        self._watchdog_thread.start()
        logger.info("[INFO] VPN Watchdog запущен (мониторинг каждые 60 сек).")

    def test_all_servers(self):
        """Массовое тестирование всех серверов из конфига"""
        proxies_list = self._load_proxies_from_files()
        if not proxies_list:
            print(f"{Colors.RED}[ОШИБКА]{Colors.NC} Сервера не найдены.")
            return

        print(f"Найдено серверов: {len(proxies_list)}. Начинаю тестирование...\n")
        print(f"{'Имя сервера':<35} | {'IP-адрес':<18} | {'Статус':<15}")
        print("-" * 75)

        for proxy in proxies_list:
            self._test_single_server(proxy)
        self.stop()

    def _test_single_server(self, proxy):
        server_name = proxy.get('tag', 'unknown')
        config_data = self._generate_config(proxy=proxy)
        if not config_data: return

        try:
            with open(self.runtime_file, 'w') as f:
                json.dump(config_data, f)
        except (OSError, TypeError): pass

        if self.process:
            self.process.terminate()
            try: self.process.wait(timeout=5)
            except subprocess.TimeoutExpired: self.process.kill()

        try:
            env = os.environ.copy()
            env['XRAY_LOCATION_ASSET'] = '/etc/xray'
            with open(self.log_file, 'a') as xray_log:
                self.process = subprocess.Popen(['xray', 'run', '-c', self.runtime_file], stdout=xray_log, stderr=subprocess.STDOUT, env=env)
            self.stop_event.wait(timeout=3)

            if not self._wait_for_port(self.http_proxy_port, 10):
                print(f"{server_name:<35} | {'Н/Д':<18} | {Colors.RED}Нет связи{Colors.NC}")
                return

            self._check_server_ip(server_name)
        except (OSError, subprocess.SubprocessError) as e:
            print(f"{server_name:<35} | {'Н/Д':<18} | {Colors.RED}Ошибка ({e}){Colors.NC}")

    def _check_server_ip(self, server_name):
        proxies = {'http': f'http://127.0.0.1:{self.http_proxy_port}', 'https': f'http://127.0.0.1:{self.http_proxy_port}'}
        ip_address = "Н/Д"
        ip_success = False

        try:
            ip_resp = requests.get('https://api.ipify.org?format=json', proxies=proxies, timeout=15)
            if ip_resp.status_code == 200:
                ip_address = ip_resp.json().get('ip', 'Н/Д')
                ip_success = True
        except (requests.RequestException, ValueError): pass

        if not ip_success:
            try:
                ip_resp = requests.get('http://ip-api.com/json', proxies=proxies, timeout=15)
                if ip_resp.status_code == 200:
                    ip_address = ip_resp.json().get('query', 'Н/Д')
                    ip_success = True
            except (requests.RequestException, ValueError): pass

        test_resp = requests.get('http://www.gstatic.com/generate_204', proxies=proxies, timeout=15)
        if test_resp.status_code == 204 and ip_success:
            print(f"{server_name:<35} | {ip_address:<18} | {Colors.GREEN}Успех{Colors.NC}")
        else:
            print(f"{server_name:<35} | {'Н/Д':<18} | {Colors.RED}Нет связи{Colors.NC}")
