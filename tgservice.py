import os

import requests
import yaml

from yadpylesos import AUTH_DIR, Colors, logger, mask_secrets


class TelegramService:
    """Уведомления Telegram: probe-first (Q44), ретраи, перевод ошибок (SSOT: словарь здесь)"""

    def __init__(self, app):
        self.app = app

    def load_telegram_config(self):
        tg_file = os.path.join(AUTH_DIR, 'tg_config.yaml')
        if not os.path.exists(tg_file): return None
        try:
            with open(tg_file, 'r', encoding='utf-8') as f:
                config = yaml.safe_load(f)
                if config and 'telegram' in config:
                    tg = config['telegram']
                    if 'bot_token' in tg and 'chat_id' in tg: return tg
        except (yaml.YAMLError, OSError): pass
        return None

    def _translate_error(self, error_msg):
        err_lower = error_msg.lower()
        rules = [
            ("session stopped by signal", "[Сигнал] Сессия остановлена (SIGTERM/docker stop): скачивание не завершено. Запустите повторно — докачает с места остановки (кэш и очередь сохранены)."),
            ("readonly database", "[БД] Ошибка записи: База данных доступна только для чтения. Проверьте права доступа к папке /db."),
            ("database is locked", "[БД] Ошибка блокировки: База данных занята другим процессом. Возможен параллельный запуск скрипта."),
            ("malformed", "[БД] Критическая ошибка: Файл базы данных поврежден. Требуется удаление и пересоздание."),
            ("unable to open database file", "[БД] Ошибка: Не удается открыть файл базы данных. Проверьте наличие свободных инодов и прав на папку /db."),
            ("no space left", "[Диск] Критическая ошибка: Закончилось свободное место на диске."),
            ("read-only file system", "[Диск] Критическая ошибка: Файловая система доступна только для чтения."),
            ("permission denied", "[Диск] Ошибка доступа: Недостаточно прав для записи файла. Проверьте UID/GID."),
            ("file name too long", "[Диск] Ошибка: Имя файла слишком длинное для файловой системы."),
            ("max retries exceeded", "[Сеть] Ошибка: Превышено количество попыток подключения. Нет связи с интернетом или API Яндекса."),
            ("readtimeout", "[Сеть] Ошибка: Превышено время ожидания ответа от сервера (Timeout)."),
            ("sslerror", "[Сеть] Ошибка SSL-сертификата. Возможно, требуется флаг --ssl-off."),
            ("[ssl:", "[Сеть] Ошибка SSL при обмене с сервером: обрыв защищённого соединения или проверка сертификата не пройдена. Если повторяется — попробуйте флаг --ssl-off."),
            ("ssleof", "[Сеть] Ошибка SSL при обмене с сервером: обрыв защищённого соединения или проверка сертификата не пройдена. Если повторяется — попробуйте флаг --ssl-off."),
            ("яндекс изменил api", "[API] Критическая ошибка: Изменилась структура ответа API Яндекса. Требуется обновление скрипта."),
            ("vpn tunnel test failed", "[VPN] Ошибка: Туннель поднялся, но тестовый запрос не прошел. Сервер недоступен."),
            ("vpn rotation failed", "[VPN] Ошибка: После бана не удалось сменить туннель — нет доступного сервера. Проверьте серверы командой --vpn-test и повторите запуск позже."),
            ("config file not found", "[Google Drive] Ошибка: нет ни ключа API (файл auth/g_api_key), ни рабочего OAuth-токена (auth/g_token.json). Скачивание не начато."),
            ("mail.ru: поддержка в разработке", "[Mail.ru] Поддержка находится в разработке (долгосрочная перспектива)."),
            ("sign in to confirm your age", "[YouTube] Контент 18+: сессия не распознана. Нужны свежие куки залогиненного аккаунта (экспорт из инкогнито-вкладки)."),
            ("cookies are no longer valid", "[YouTube] Куки ротированы браузером. Требуется свежий экспорт (инкогнито-вкладка, немедленное закрытие)."),
            ("login with oauth", "[YouTube] OAuth-вход не поддерживается YouTube. Авторизация только через куки."),
            ("age-restricted", "[YouTube] Возрастное ограничение: аккаунт должен иметь подтверждённый возраст. Проверь верификацию аккаунта и свежесть кук."),
            ("antiban abort", "[YouTube] Рейт-лимит: серия 429 не снялась паузами. Сессия остановлена корректно — продолжи позже (1-2 часа или завтра).")
        ]
        for keyword, translation in rules:
            if keyword in err_lower: return translation
        return f"Неперехваченная ошибка: {error_msg}"

    def _format_telegram_message(self, is_success, error_msg=""):
        status_emoji = "✅" if is_success else "❌"
        status_text = "Успешно" if is_success else "Ошибка"
        error_block = ""
        if not is_success and error_msg:
            error_text = self._translate_error(error_msg)
            error_block = f"\n💥 Причина ошибки:\n{error_text}\n"

        stats = self.app.stats
        api_m, api_s = divmod(int(stats['api_time']), 60)
        cdn_m, cdn_s = divmod(int(stats['cdn_time']), 60)
        sl_m, sl_s = divmod(int(stats['sleep_time']), 60)

        # А-70: сводка direct-сессий в отчёте (была пишущейся, но невидимой)
        direct_block = ""
        direct_summary = getattr(self.app, 'last_direct_summary', '')
        if direct_summary:
            direct_block = f"\n📥 {direct_summary}\n"

        msg = (
            f"🚀 Я.Д-Пылесос: Завершено\n"
            f"📦 Контейнер: {self.app.container_name}\n"
            f"{status_emoji} Статус: {status_text}\n"
            f"{error_block}{direct_block}"
            f"\n📊 Статистика файлов:\n"
            f"  Увидено: {stats['files_seen']}\n"
            f"  Пропущено: {stats['skipped']}\n"
            f"  Скачано: {stats['downloaded']} ({self.app.human_readable_size(stats['downloaded_bytes'])})\n"
            f"  Ошибок: {stats['errors']}\n\n"
            f"🗑 Карантин:\n"
            f"  Найдено осиротевших: {stats['orphan_total']}\n"
            f"  Перенесено: {stats.get('moved_extra', 0)}\n\n"
            f"🛡 Защита API:\n"
            f"  Срабатываний бана (429): {stats['retries']}\n\n"
            f"⏱ Время:\n"
            f"  API: {api_m}м {api_s}с | CDN: {cdn_m}м {cdn_s}с | Сон: {sl_m}м {sl_s}с"
        )
        return msg

    def send_telegram_notification(self, is_success, error_msg=""):
        tg_config = self.load_telegram_config()
        if not tg_config:
            print(f"{Colors.YELLOW}[ВНИМАНИЕ] Файл auth/tg_config.yaml не найден или некорректен. Уведомление в Telegram отменено.{Colors.NC}")
            return
        # Исходящий текст покидает хост: секреты в причине сбоя маскируются тем же правилом, что в журнале
        message = mask_secrets(self._format_telegram_message(is_success, error_msg))
        url = f"https://api.telegram.org/bot{tg_config['bot_token']}/sendMessage"
        payload = {'chat_id': tg_config['chat_id'], 'text': message}

        if self._tg_api_direct_reachable():
            self._send_tg_with_retry(url, payload, None)
            return
        logger.info("[INFO] Telegram API недоступен напрямую. Отправка через VPN...")
        if self.app.vpn_manager.ensure('tg-notify'):
            proxies = {'http': self.app.vpn_manager.http_proxy_url, 'https': self.app.vpn_manager.http_proxy_url}
            self._send_tg_with_retry(url, payload, proxies)
            self.app.vpn_manager.release('tg-notify')
        else:
            logger.error("[ОШИБКА] Уведомление в Telegram не отправлено: прямой путь недоступен, туннель не поднялся.")

    def _tg_api_direct_reachable(self):
        """Probe (Q44): любой HTTP-код = путь жив; таймаут/обрыв = нет"""
        try:
            requests.get('https://api.telegram.org', timeout=10)
            return True
        except requests.exceptions.RequestException:
            return False

    def _send_tg_with_retry(self, url, payload, proxies):
        """Отправка с 3 попытками и паузами, прерываемыми stop_event"""
        for attempt in range(3):
            try:
                resp = requests.post(url, json=payload, proxies=proxies, timeout=15)
                if resp.status_code == 200:
                    logger.info("[УСПЕХ] Уведомление в Telegram успешно отправлено.")
                    return
                logger.warning(f"[ВНИМАНИЕ] Telegram API вернул {resp.status_code} (попытка {attempt+1}/3).")
            except requests.exceptions.RequestException as e:
                logger.warning(f"[ВНИМАНИЕ] Сбой сети при отправке в Telegram (попытка {attempt+1}/3): {e}")
            self.app.stop_event.wait(timeout=5)
        logger.error("[ОШИБКА] Уведомление в Telegram не отправлено после 3 попыток.")

