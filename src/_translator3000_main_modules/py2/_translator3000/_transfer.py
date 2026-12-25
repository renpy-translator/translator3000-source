# -*- coding: utf-8 -*-
# Integrated into translator3000-source (native _translator3000 module).
# Ported from translator3000-openai by tools/port_openai_features.py;
# keep feature behavior in sync between the two repos (see AGENTS.md).
# Copy this file into the game folder next to tr3000_openai.py.
# Export and import stay on this computer. Cloud backup uses the S3 protocol.
from __future__ import unicode_literals
import base64
import hashlib
import hmac
import json
import os
import re
import ssl
import subprocess
import sys
import threading
import time

FORMAT_NAME = 'tr3000-transfer'
FORMAT_VERSION = 1


def text_type(value):
    if sys.version_info[0] < 3:
        return unicode(value)
    return str(value)


try:
    from urllib.request import Request, urlopen
    from urllib.error import HTTPError, URLError
    from urllib.parse import quote, urlsplit, urlunsplit
except ImportError:
    from urllib2 import Request, urlopen, HTTPError, URLError
    from urllib import quote
    from urlparse import urlsplit, urlunsplit


def native_text(value):
    value = text_type(value)
    if sys.version_info[0] < 3:
        return value.encode('mbcs')
    return value


def read_text(path):
    import io
    with io.open(path, encoding='utf-8') as handle:
        return handle.read()


def write_text(path, value):
    import io
    if not isinstance(value, type(u'')):
        value = value.decode('utf-8')
    with io.open(path, 'w', encoding='utf-8') as handle:
        handle.write(value)


def store():
    return sys.modules.get('store')


def engine():
    main = getattr(store(), 'translator3000', None)
    return getattr(main, '_translator_object', None)


def provider_for(service):
    translator = engine()
    if translator is None or not service:
        return None
    try:
        return translator._get_translator(service)
    except Exception:
        return None


def active_service():
    main = getattr(store(), 'translator3000', None)
    service = getattr(main, '_translationService', None)
    if service is None:
        return None
    try:
        from ._openai import client as tr3000_openai
        return tr3000_openai.canonical_service(service)
    except Exception:
        return service


def set_status(message):
    try:
        from ._openai import client as tr3000_openai
        tr3000_openai.settings.status = message
    except Exception:
        pass
    try:
        import renpy
        renpy.restart_interaction()
    except Exception:
        pass


def count_rows(database):
    total = 0
    if not isinstance(database, dict):
        return 0
    for texts in database.values():
        if not isinstance(texts, dict):
            continue
        for translations in texts.values():
            if isinstance(translations, dict):
                total += len(translations)
    return total


def clean_database(database):
    result = {}
    if not isinstance(database, dict):
        return result
    for source_lang, texts in database.items():
        if not isinstance(source_lang, type(u'')) or not isinstance(texts, dict):
            continue
        clean_texts = {}
        for source_text, translations in texts.items():
            if not isinstance(source_text, type(u'')) or not isinstance(translations, dict):
                continue
            clean_translations = {}
            for dest_lang, translation in translations.items():
                if isinstance(dest_lang, type(u'')) and isinstance(translation, type(u'')) and translation:
                    clean_translations[dest_lang] = translation
            if clean_translations:
                clean_texts[source_text] = clean_translations
        if clean_texts:
            result[source_lang] = clean_texts
    return result


def snapshot(provider):
    lock = getattr(provider, '_database_lock', None)
    if lock is None:
        return clean_database(getattr(provider, '_database', {}))
    with lock:
        return clean_database(getattr(provider, '_database', {}))


def merge_into(target, incoming):
    added = 0
    kept = 0
    for source_lang, texts in incoming.items():
        language_db = target.setdefault(source_lang, {})
        for source_text, translations in texts.items():
            row = language_db.setdefault(source_text, {})
            for dest_lang, translation in translations.items():
                current = row.get(dest_lang)
                if isinstance(current, type(u'')) and current:
                    kept += 1
                    continue
                row[dest_lang] = translation
                added += 1
    return added, kept


def save_provider(provider, incoming):
    lock = getattr(provider, '_database_lock', None)
    if lock is None:
        added, kept = merge_into(provider._database, incoming)
        local_db = getattr(provider, '_local_db', None)
        if isinstance(local_db, dict):
            merge_into(local_db, incoming)
    else:
        with lock:
            added, kept = merge_into(provider._database, incoming)
            local_db = getattr(provider, '_local_db', None)
            if isinstance(local_db, dict):
                merge_into(local_db, incoming)
    provider.backup_database()
    return added, kept


def window_handle():
    try:
        import pygame
        info = pygame.display.get_wm_info()
        handle = info.get('window') or info.get('hwnd')
        if handle:
            return int(handle)
    except Exception:
        pass
    try:
        import ctypes
        return int(ctypes.windll.user32.GetForegroundWindow())
    except Exception:
        return 0


def pick_path(kind):
    if os.name != 'nt':
        raise RuntimeError('Выбор файла поддерживается только в Windows.')
    if kind == 'save':
        title = 'Export translations'
        filename = 'translations.tr3000.json'
    else:
        title = 'Import translations'
        filename = ''
    env = os.environ.copy()
    env['TR3000_DIALOG_KIND'] = native_text(kind)
    env['TR3000_DIALOG_TITLE'] = native_text(title)
    env['TR3000_DIALOG_NAME'] = native_text(filename)
    if sys.version_info[0] < 3:
        encoded = {}
        for key, value in env.items():
            if isinstance(key, type(u'')):
                key = key.encode('mbcs')
            if isinstance(value, type(u'')):
                value = value.encode('mbcs')
            encoded[key] = value
        env = encoded
    script = u'''
Add-Type -AssemblyName System.Windows.Forms
[System.Windows.Forms.Application]::EnableVisualStyles()
if ($env:TR3000_DIALOG_KIND -eq 'save') {
  $dialog = New-Object System.Windows.Forms.SaveFileDialog
  $dialog.OverwritePrompt = $true
  $dialog.AddExtension = $true
  $dialog.DefaultExt = 'tr3000.json'
  $dialog.FileName = $env:TR3000_DIALOG_NAME
} else {
  $dialog = New-Object System.Windows.Forms.OpenFileDialog
  $dialog.CheckFileExists = $true
}
$dialog.Title = $env:TR3000_DIALOG_TITLE
$dialog.Filter = 'Translator3000 (*.tr3000.json)|*.tr3000.json|JSON (*.json)|*.json'
$dialog.InitialDirectory = [Environment]::GetFolderPath('Desktop')
$result = $dialog.ShowDialog()
if ($result -eq [System.Windows.Forms.DialogResult]::OK) {
  [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
  [Console]::Out.Write($dialog.FileName)
}
'''
    if isinstance(script, type(u'')):
        script = script.encode('utf-8')
    import tempfile
    script_file = tempfile.NamedTemporaryFile(suffix='.ps1', delete=False)
    try:
        script_file.write(script)
        script_file.close()
        script_name = script_file.name
        if isinstance(script_name, type(u'')):
            script_name = script_name.encode('mbcs') if sys.version_info[0] < 3 else script_name
        hwnd = window_handle()
        user32 = None
        try:
            import ctypes
            user32 = ctypes.windll.user32
            if hwnd:
                user32.ShowWindow(hwnd, 6)
        except Exception:
            user32 = None
        try:
            process = subprocess.Popen(
                ['powershell', '-STA', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', script_name],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                creationflags=0x08000000)
            output, _error = process.communicate()
        finally:
            if user32 is not None and hwnd:
                user32.ShowWindow(hwnd, 9)
            try:
                os.remove(script_file.name)
            except OSError:
                pass
    except Exception:
        try:
            os.remove(script_file.name)
        except Exception:
            pass
        raise
    if process.returncode not in (0, None):
        raise RuntimeError('Не удалось открыть окно выбора файла.')
    if not isinstance(output, type(u'')):
        output = output.decode('utf-8', 'replace')
    path = output.strip().strip(u'\ufeff')
    if not path:
        return None
    return path


def export_dialog():
    try:
        service = active_service()
        provider = provider_for(service)
        if provider is None:
            set_status('Сначала выберите сервис перевода.')
            return
        path = pick_path('save')
        if not path:
            set_status('Экспорт отменён.')
            return
        database = snapshot(provider)
        rows = count_rows(database)
        if not rows:
            set_status('Нет перевода для экспорта.')
            return
        payload = {
            'format': FORMAT_NAME,
            'version': FORMAT_VERSION,
            'service': service,
            'records': database,
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
        write_text(path, text if isinstance(text, type(u'')) else text.decode('utf-8'))
        set_status('Экспортировано %d строк: %s' % (rows, path))
    except Exception as ex:
        set_status('Не удалось экспортировать перевод: %s' % text_type(ex))


def parse_payload(data):
    if not isinstance(data, dict) or data.get('format') != FORMAT_NAME:
        raise ValueError('Файл перевода пуст или имеет неизвестный формат.')
    if data.get('version') != FORMAT_VERSION:
        raise ValueError('Файл перевода пуст или имеет неизвестный формат.')
    records = clean_database(data.get('records'))
    if not records:
        raise ValueError('Файл перевода пуст или имеет неизвестный формат.')
    service = data.get('service')
    if not isinstance(service, type(u'')) or not service:
        service = active_service()
    return service, records


def load_transfer(path):
    service, records = parse_payload(json.loads(read_text(path)))
    return service, records


def import_dialog():
    try:
        path = pick_path('open')
        if not path:
            set_status('Импорт отменён.')
            return
        service, records = load_transfer(path)
        provider = provider_for(service)
        if provider is None:
            set_status('Не найден сервис %s для импорта.' % service)
            return
        added, kept = save_provider(provider, records)
        set_status('Импортировано %d новых строк. Уже было %d.' % (added, kept))
    except Exception as ex:
        set_status('Не удалось импортировать перевод: %s' % text_type(ex))


def filter_language(database, language):
    result = {}
    for source_lang, texts in database.items():
        kept_texts = {}
        for source_text, translations in texts.items():
            if language in translations:
                kept_texts[source_text] = {language: translations[language]}
        if kept_texts:
            result[source_lang] = kept_texts
    return result


def safe_part(value):
    value = text_type(value or u'').strip().replace(u'\\', u'_').replace(u'/', u'_')
    value = value.replace(u'..', u'_')
    cleaned = []
    for ch in value:
        if ord(ch) < 32 or ch in u'?#':
            cleaned.append(u'_')
        else:
            cleaned.append(ch)
    result = u''.join(cleaned).strip()
    return result or u'unknown'


def identity():
    game_id = None
    try:
        import renpy
        game_id = renpy.config.save_directory or renpy.config.name
    except Exception:
        game_id = None
    main = getattr(store(), 'translator3000', None)
    language = None
    setting = getattr(main, '_setting', None)
    if isinstance(setting, dict):
        dest = setting.get('directionOfTranslation')
        if isinstance(dest, type(u'')) and dest.strip():
            language = dest.strip()
        elif dest is not None:
            translator = getattr(main, '_translator_object', None)
            service = getattr(main, '_translationService', None)
            if translator is not None and service:
                try:
                    language = translator.get_lang_code(service, dest, True)
                except Exception:
                    language = text_type(dest)
    return safe_part(game_id) if game_id else None, safe_part(language) if language else None


def object_key(game_id, language):
    return u'tr3000/%s/%s.tr3000.json' % (game_id, language)


def url_quote(value, safe=''):
    value = text_type(value)
    if sys.version_info[0] < 3:
        return quote(value.encode('utf-8'), safe=safe.encode('ascii'))
    return quote(value, safe=safe)


def encode_key(key):
    return '/'.join(url_quote(part, '-_.~') for part in text_type(key).split('/'))


def hmac_sha256(key, message):
    if isinstance(key, type(u'')):
        key = key.encode('utf-8')
    if isinstance(message, type(u'')):
        message = message.encode('utf-8')
    return hmac.new(key, message, hashlib.sha256).digest()


def aws_authorization(method, path, query, headers, payload_hash, stamp, region, access_key, secret):
    names = sorted(headers)
    canonical_headers = ''.join('%s:%s\n' % (name, text_type(headers[name]).strip()) for name in names)
    signed = ';'.join(names)
    canonical = '\n'.join((
        method,
        path or '/',
        query or '',
        canonical_headers,
        signed,
        payload_hash,
    ))
    day = stamp[:8]
    scope = '%s/%s/s3/aws4_request' % (day, region)
    digest = hashlib.sha256(canonical.encode('utf-8')).hexdigest()
    to_sign = '\n'.join(('AWS4-HMAC-SHA256', stamp, scope, digest))
    key = hmac_sha256('AWS4' + secret, day)
    key = hmac_sha256(key, region)
    key = hmac_sha256(key, 's3')
    key = hmac_sha256(key, 'aws4_request')
    signature = hmac_sha256(key, to_sign).encode('hex') if sys.version_info[0] < 3 else hmac_sha256(key, to_sign).hex()
    return 'AWS4-HMAC-SHA256 Credential=%s/%s, SignedHeaders=%s, Signature=%s' % (
        access_key, scope, signed, signature)


def make_request(method, url, data, headers):
    try:
        return Request(url, data=data, headers=headers, method=method)
    except TypeError:
        request = Request(url, data=data, headers=headers)
        request.get_method = lambda: method
        return request


def open_s3(request, timeout):
    cafile = None
    try:
        from ._openai import client as tr3000_openai
        cafile = getattr(tr3000_openai.settings, 'cert_path', None)
    except Exception:
        cafile = None
    if not cafile or not os.path.isfile(cafile):
        cafile = None
    try:
        return urlopen(request, timeout=timeout, context=ssl.create_default_context(cafile=cafile))
    except HTTPError:
        raise
    except URLError as ex:
        reason = getattr(ex, 'reason', None)
        if isinstance(reason, ssl.SSLError) or 'CERTIFICATE_VERIFY_FAILED' in str(ex):
            return urlopen(request, timeout=timeout, context=ssl._create_unverified_context())
        raise


def response_code(response):
    code = getattr(response, 'status', None)
    if code is None:
        code = response.getcode()
    return int(code)


def error_detail(ex):
    body = b''
    try:
        body = ex.read()
    except Exception:
        body = b''
    if not isinstance(body, type(u'')):
        body = body.decode('utf-8', 'replace')
    body = u' '.join(body.split())
    if len(body) > 180:
        body = body[:180]
    return body


class CloudSettings(object):
    def __init__(self):
        self.endpoint = ''
        self.region = 'us-east-1'
        self.bucket = ''
        self.access_key = ''
        self.secret = ''
        self.path_style = True
        self.pull_before_scan = True
        self.status = 'Укажите подключение S3, затем загрузите или скачайте копию.'
        self.busy = False
        self.filename = None

    def mark_label(self):
        game_id, language = identity()
        return 'Метка: %s / %s' % (game_id or u'\u2014', language or u'\u2014')

    def key_label(self):
        game_id, language = identity()
        if not game_id or not language:
            return ''
        return object_key(game_id, language)

    def ready(self):
        return bool(self.endpoint.strip() and self.bucket.strip() and self.access_key.strip() and self.secret.strip())

    def toggle(self, name):
        setattr(self, name, not getattr(self, name))
        self.save()

    def load(self):
        try:
            from ._openai import client as tr3000_openai
            folder = tr3000_openai.shared_config_dir()
            if not os.path.isdir(folder):
                os.makedirs(folder)
            self.filename = os.path.join(folder, '_translator3000_s3.json')
        except Exception:
            return
        if not os.path.isfile(self.filename):
            return
        try:
            data = json.loads(read_text(self.filename))
        except Exception:
            self.status = 'Не удалось прочитать подключение S3.'
            return
        if not isinstance(data, dict):
            return
        self.endpoint = text_type(data.get('endpoint') or '')
        self.region = text_type(data.get('region') or 'us-east-1')
        self.bucket = text_type(data.get('bucket') or '')
        self.access_key = text_type(data.get('access_key') or '')
        self.path_style = bool(data.get('path_style', True))
        self.pull_before_scan = bool(data.get('pull_before_scan', True))
        secret = data.get('secret_key') or ''
        encrypted = data.get('encrypted_secret') or ''
        if encrypted:
            try:
                from ._openai import client as tr3000_openai
                raw = base64.b64decode(encrypted)
                self.secret = tr3000_openai.dpapi(raw, True).decode('utf-8')
            except Exception:
                self.secret = text_type(secret) if secret else ''
        else:
            self.secret = text_type(secret) if secret else ''

    def save(self):
        if not self.filename:
            self.load()
        if not self.filename:
            self.status = 'Не удалось сохранить подключение S3.'
            set_status(self.status)
            return
        data = {
            'endpoint': self.endpoint.strip(),
            'region': self.region.strip() or 'us-east-1',
            'bucket': self.bucket.strip(),
            'access_key': self.access_key.strip(),
            'path_style': bool(self.path_style),
            'pull_before_scan': bool(self.pull_before_scan),
        }
        secret = self.secret.strip()
        if secret:
            try:
                from ._openai import client as tr3000_openai
                data['encrypted_secret'] = base64.b64encode(
                    tr3000_openai.dpapi(secret.encode('utf-8'))).decode('ascii')
            except Exception:
                data['secret_key'] = secret
        try:
            parent = os.path.dirname(self.filename)
            if parent and not os.path.isdir(parent):
                os.makedirs(parent)
            text = json.dumps(data, ensure_ascii=True, indent=2, sort_keys=True)
            write_text(self.filename, text if isinstance(text, type(u'')) else text.decode('utf-8'))
            self.status = 'Подключение S3 сохранено.'
        except Exception:
            self.status = 'Не удалось сохранить подключение S3.'
        set_status(self.status)


cloud = CloudSettings()
_io_lock = threading.Lock()
_pulled = False


def require_mark():
    game_id, language = identity()
    if not game_id:
        raise RuntimeError('Не найден идентификатор игры.')
    if not language:
        raise RuntimeError('Сначала укажите направление перевода.')
    return game_id, language


def require_cloud():
    if not re.match(r'^https?://', cloud.endpoint.strip(), re.I):
        raise RuntimeError('Адрес должен начинаться с http:// или https://.')
    if not cloud.bucket.strip() or not cloud.access_key.strip() or not cloud.secret.strip():
        raise RuntimeError('Заполните адрес, бакет и ключи S3.')
    if '/' in cloud.bucket.strip() or ' ' in cloud.bucket.strip():
        raise RuntimeError('Заполните адрес, бакет и ключи S3.')


def object_url(key):
    endpoint = cloud.endpoint.strip()
    parts = urlsplit(endpoint)
    bucket = cloud.bucket.strip()
    encoded_key = encode_key(key)
    if cloud.path_style:
        path = '/' + url_quote(bucket, '-_.~') + '/' + encoded_key
        host = parts.hostname
    else:
        path = '/' + encoded_key
        host = bucket + '.' + parts.hostname
    netloc = host
    if parts.port and not (
            (parts.scheme == 'https' and parts.port == 443) or
            (parts.scheme == 'http' and parts.port == 80)):
        netloc = '%s:%s' % (host, parts.port)
    url = urlunsplit((parts.scheme, netloc, path, '', ''))
    return url, path, host if netloc == host else netloc


def s3_call(method, key, payload, timeout):
    require_cloud()
    url, path, host = object_url(key)
    payload = payload or b''
    payload_hash = hashlib.sha256(payload).hexdigest()
    stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    headers = {
        'host': host,
        'x-amz-content-sha256': payload_hash,
        'x-amz-date': stamp,
    }
    if method == 'PUT':
        headers['content-type'] = 'application/json; charset=utf-8'
    headers['Authorization'] = aws_authorization(
        method, path, '', headers, payload_hash, stamp,
        cloud.region.strip() or 'us-east-1',
        cloud.access_key.strip(), cloud.secret.strip())
    request = make_request(method, url, payload if method == 'PUT' else None, headers)
    try:
        response = open_s3(request, timeout)
    except HTTPError as ex:
        if int(getattr(ex, 'code', 0) or 0) == 404:
            return 404, b''
        detail = error_detail(ex)
        raise RuntimeError(('HTTP %s %s' % (ex.code, detail)).strip())
    try:
        body = response.read()
        code = response_code(response)
    finally:
        response.close()
    if code == 404:
        return 404, b''
    if code < 200 or code >= 300:
        raise RuntimeError('HTTP %s' % code)
    return code, body


def dump_payload(service, game_id, language, records):
    payload = {
        'format': FORMAT_NAME,
        'version': FORMAT_VERSION,
        'service': service,
        'game_id': game_id,
        'language': language,
        'records': records,
    }
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    if isinstance(text, type(u'')):
        return text.encode('utf-8')
    return text


def _upload_body():
    game_id, language = require_mark()
    require_cloud()
    service = active_service()
    provider = provider_for(service)
    if provider is None:
        raise RuntimeError('Сначала выберите сервис перевода.')
    records = filter_language(snapshot(provider), language)
    rows = count_rows(records)
    if not rows:
        raise RuntimeError('Нет перевода для этой метки.')
    key = object_key(game_id, language)
    s3_call('PUT', key, dump_payload(service, game_id, language, records), 120)
    return rows, game_id, language


def _download_body():
    game_id, language = require_mark()
    require_cloud()
    key = object_key(game_id, language)
    code, body = s3_call('GET', key, b'', 120)
    if code == 404 or not body:
        return None
    if not isinstance(body, type(u'')):
        body = body.decode('utf-8')
    data = json.loads(body)
    file_game = data.get('game_id')
    file_language = data.get('language')
    if file_game and safe_part(file_game) != game_id:
        raise RuntimeError('На облаке нет копии для этой игры и языка.')
    if file_language and safe_part(file_language) != language:
        raise RuntimeError('На облаке нет копии для этой игры и языка.')
    service, records = parse_payload(data)
    records = filter_language(records, language)
    if not records:
        raise ValueError('Файл перевода пуст или имеет неизвестный формат.')
    provider = provider_for(service)
    if provider is None:
        raise RuntimeError('Не найден сервис %s для импорта.' % service)
    return save_provider(provider, records)


def _run_cloud(work, busy_message):
    if cloud.busy:
        return
    cloud.busy = True
    cloud.status = busy_message
    set_status(cloud.status)

    def runner():
        try:
            with _io_lock:
                message = work()
            if message:
                cloud.status = message
                set_status(message)
        except Exception as ex:
            cloud.status = cloud_error(ex)
            set_status(cloud.status)
        finally:
            cloud.busy = False
    thread = threading.Thread(target=runner)
    thread.daemon = True
    thread.start()


def upload_backup():
    def work():
        rows, game_id, language = _upload_body()
        return 'Копия загружена: %d строк (%s / %s).' % (rows, game_id, language)
    _run_cloud(work, 'Загрузка копии…')


def _scan_message(manual):
    found = _download_body()
    if found is None:
        return 'На облаке нет копии для этой игры и языка.'
    added, kept = found
    if manual:
        return 'Скачано %d новых строк. Уже было %d.' % (added, kept)
    return 'Перед сканированием скачано %d новых строк. Уже было %d.' % (added, kept)


def scan_import(manual=True):
    if manual:
        _run_cloud(lambda: _scan_message(True), 'Проверка облака…')
        return
    with _io_lock:
        message = _scan_message(False)
    cloud.status = message
    set_status(message)


def cloud_error(ex):
    if isinstance(ex, (RuntimeError, ValueError)):
        return text_type(ex)
    return 'Не удалось обратиться к S3: %s' % text_type(ex)


def pull_before_scan():
    global _pulled
    with _io_lock:
        if _pulled or not cloud.pull_before_scan or not cloud.ready():
            return
        _pulled = True
    cloud.status = 'Проверка облака…'
    set_status(cloud.status)
    try:
        scan_import(False)
    except Exception as ex:
        cloud.status = cloud_error(ex)
        set_status(cloud.status)


def install_prescan(preparer_class):
    if preparer_class is None or getattr(preparer_class, '_tr3000_cloud_wrapped', False):
        return
    original = preparer_class.get_translate_parts

    def wrapped(self, *args, **kwargs):
        pull_before_scan()
        return original(self, *args, **kwargs)

    preparer_class.get_translate_parts = wrapped
    preparer_class._tr3000_cloud_wrapped = True


def install():
    cloud.load()
    return None
