#!/usr/bin/env python3
"""Зарисовки: local publisher. Python 3.11+, git, optional ffmpeg/ffprobe."""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import getpass
import hashlib
import json
import mimetypes
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile

ROOT = Path(__file__).resolve().parent
CONFIG = Path.home() / '.config/zarisovki'
DATA = Path.home() / '.local/share/zarisovki'
DEFAULT_SITE = 'https://mikhailovv-ch.github.io'
SLUG = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}\Z')
LIMIT = 256 * 1024 * 1024
MEDIA_NAMES = {'preview.mp4', 'preview.mov', 'preview.webm', 'preview.gif', 'cover.jpg', 'cover.jpeg', 'cover.png'}
RESERVED = MEDIA_NAMES | {'post.txt', 'title.txt'}


class Error(Exception):
    pass


class Rejected(Error):
    """Telegram explicitly rejected this request; retry is safe."""

    def __init__(self, message, *, code=None, not_modified=False, retry_after=None):
        super().__init__(message)
        self.code = code
        self.not_modified = not_modified
        self.retry_after = retry_after


class Uncertain(Error):
    """May have reached Telegram. Never automatically resend."""


def run(*args, capture=False):
    result = subprocess.run(args, cwd=ROOT, text=True,
                            stdout=subprocess.PIPE if capture else None,
                            stderr=subprocess.PIPE if capture else None)
    if result.returncode:
        raise Error('Не выполнена команда: ' + ' '.join(map(str, args[:3])))
    return result.stdout.strip() if capture else ''


def save_json(path, value, private=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.tmp')
    with temp.open('w', encoding='utf-8') as f:
        if private:
            os.fchmod(f.fileno(), 0o600)
        json.dump(value, f, ensure_ascii=False, indent=2)
        f.write('\n')
        f.flush()
        os.fsync(f.fileno())
    temp.replace(path)


def load_json(path, default=None):
    return json.loads(path.read_text('utf-8')) if path.exists() else default


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def file_hash(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def validate_name(name):
    p = PurePosixPath(name)
    if '\\' in name or p.is_absolute() or '..' in p.parts or not p.parts:
        raise Error(f'Небезопасный путь: {name!r}')
    if any(part.startswith('.') or part.lower() in {'id_rsa', 'id_ed25519', 'token', 'token.txt', 'config.toml'} for part in p.parts):
        raise Error(f'Скрытый или служебный файл в произведении: {name!r}')
    if p.suffix.lower() in {'.pem', '.key', '.py', '.sh', '.exe'}:
        raise Error(f'Неожиданный файл в произведении: {name!r}')
    return p


@contextlib.contextmanager
def source_files(source):
    """Only extract validated regular files. Never use ZipFile.extractall."""
    with tempfile.TemporaryDirectory(prefix='zarisovki-') as temp:
        base = Path(temp)
        if source.is_dir():
            entries = [p for p in source.rglob('*') if not p.is_dir() or p.is_symlink()]
            if len(entries) > 5000:
                raise Error('В произведении больше 5000 файлов.')
            size = 0
            for p in entries:
                name = p.relative_to(source).as_posix()
                validate_name(name)
                if p.is_symlink() or not p.is_file():
                    raise Error('Ссылки и специальные файлы не поддерживаются.')
                size += p.stat().st_size
                if size > LIMIT:
                    raise Error('Распакованное произведение больше 256 МиБ.')
                target = base / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(p, target)
        elif zipfile.is_zipfile(source):
            with zipfile.ZipFile(source) as z:
                seen = set()
                if len(z.infolist()) > 5000:
                    raise Error('В архиве больше 5000 записей.')
                total = 0
                for info in z.infolist():
                    name = validate_name(info.filename).as_posix()
                    if info.is_dir():
                        continue
                    if name.casefold() in seen:
                        raise Error('Повторяющиеся имена файлов в архиве.')
                    seen.add(name.casefold())
                    kind = (info.external_attr >> 16) & 0o170000
                    if kind not in (0, stat.S_IFREG):
                        raise Error('Архив содержит ссылку или специальный файл.')
                    total += info.file_size
                    if total > LIMIT:
                        raise Error('Распакованный архив больше 256 МиБ.')
                    target = base / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with z.open(info) as src, target.open('wb') as dst:
                        shutil.copyfileobj(src, dst)
        else:
            raise Error('Передайте папку или ZIP-архив.')
        children = list(base.iterdir())
        if len(children) == 1 and children[0].is_dir():
            base = children[0]
        files = {p.relative_to(base).as_posix(): p for p in sorted(base.rglob('*')) if p.is_file()}
        if not files:
            raise Error('Нет файлов для публикации.')
        yield base, files


def read_post(files, args):
    text = files['post.txt'].read_text('utf-8-sig').strip() if 'post.txt' in files else ''
    if not text and 'index.html' not in files and not MEDIA_NAMES.intersection(files):
        raise Error('Нужен post.txt, index.html, cover.jpg/png или preview.mp4/mov/webm/gif.')
    if len(text.encode('utf-16-le')) // 2 > 4096:
        raise Error('Текст длиннее 4096 символов Telegram. Сократите post.txt.')
    previews = [files[n] for n in sorted(MEDIA_NAMES) if n.startswith('preview.') and n in files]
    covers = [files[n] for n in sorted(MEDIA_NAMES) if n.startswith('cover.') and n in files]
    if len(previews) > 1 or len(covers) > 1:
        raise Error('Оставьте одну анимацию preview.* и одну обложку cover.*.')
    title = args.title or (files['title.txt'].read_text('utf-8-sig').strip() if 'title.txt' in files else '')
    title = title or next((line.strip() for line in text.splitlines() if line.strip()), 'Зарисовка')[:100]
    if not title or len(title) > 200:
        raise Error('Название должно быть от 1 до 200 символов.')
    web = {n: p for n, p in files.items() if n not in RESERVED} if 'index.html' in files else {}
    for n, p in web.items():
        if p.stat().st_size > 50 * 1024 * 1024:
            raise Error(f'Файл сайта больше 50 МиБ: {n}')
    if covers and covers[0].stat().st_size > 10 * 1024 * 1024:
        raise Error('Обложка больше 10 МиБ. Уменьшите изображение.')
    return text, title, web, previews[0] if previews else None, covers[0] if covers else None


def buttons(args, config, slug, has_web):
    result = []
    if has_web:
        result.append([{'text': args.button, 'url': f"https://t.me/{config['bot_username']}?startapp={slug}", 'style': 'primary'}])
    for spec in args.link:
        label, sep, url = spec.partition('=')
        if not sep or not label.strip() or urllib.parse.urlparse(url).scheme != 'https' or not urllib.parse.urlparse(url).netloc:
            raise Error('Дополнительная кнопка: --link "Название=https://адрес"')
        result.append([{'text': label.strip(), 'url': url}])
    return {'inline_keyboard': result} if result else None


def api(token, method, fields, upload=None):
    """Do not leak the token through URLs, exception text or process arguments."""
    url = f'https://api.telegram.org/bot{token}/{method}'
    if upload:
        field, path = upload
        boundary = uuid.uuid4().hex
        chunks = []
        for key, value in fields.items():
            value = json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else str(value)
            chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
        mime = mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
        chunks.extend([f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="upload{path.suffix}"\r\nContent-Type: {mime}\r\n\r\n'.encode(), path.read_bytes(), f'\r\n--{boundary}--\r\n'.encode()])
        body = b''.join(chunks)
        headers = {'Content-Type': f'multipart/form-data; boundary={boundary}'}
    else:
        body = json.dumps(fields).encode()
        headers = {'Content-Type': 'application/json'}
    try:
        with urllib.request.urlopen(urllib.request.Request(url, body, headers), timeout=180) as response:
            result = json.load(response)
    except urllib.error.HTTPError as e:
        try:
            result = json.loads(e.read())
        except (ValueError, OSError):
            result = {}
        if 400 <= e.code < 500 and result.get('ok') is False:
            # Do not include arbitrary response text: tokens must never be logged.
            raise Rejected(f'Telegram отклонил {method}: HTTP {e.code}.', code=e.code,
                           not_modified='message is not modified' in str(result.get('description', '')).lower(),
                           retry_after=(result.get('parameters') or {}).get('retry_after')) from None
        raise Uncertain(f'Нет достоверного ответа Telegram для {method}.') from None
    except (OSError, ValueError):
        raise Uncertain(f'Связь с Telegram прервалась при {method}.') from None
    if result.get('ok') is not True:
        raise Rejected(f'Telegram отклонил {method}.', code=result.get('error_code'),
                       not_modified='message is not modified' in str(result.get('description', '')).lower(),
                       retry_after=(result.get('parameters') or {}).get('retry_after'))
    return result['result']


def load_config():
    path = CONFIG / 'config.toml'
    if not path.exists():
        raise Error('Сначала выполните: python3 publish.py --setup')
    with path.open('rb') as f:
        config = tomllib.load(f)
    for name in ('channel', 'bot_username', 'site_url'):
        if not config.get(name):
            raise Error(f'В конфиге отсутствует {name}.')
    if not re.fullmatch(r'[A-Za-z0-9_]{5,64}', config['bot_username']):
        raise Error('Некорректный bot_username.')
    if not config['site_url'].startswith('https://'):
        raise Error('site_url должен начинаться с https://')
    return config


def token_value():
    path = CONFIG / 'telegram-token'
    if not path.exists():
        raise Error('Токен не настроен. Выполните --setup.')
    if path.stat().st_mode & 0o077:
        raise Error('Ограничьте доступ: chmod 600 ~/.config/zarisovki/telegram-token')
    token = path.read_text().strip()
    if not re.fullmatch(r'\d+:[A-Za-z0-9_-]+', token):
        raise Error('Некорректный формат токена.')
    return token


def check_bot(config, token, require_app=False):
    me = api(token, 'getMe', {})
    if me.get('username', '').lower() != config['bot_username'].lower():
        raise Error('Токен принадлежит другому боту. Повторите --setup.')
    if require_app and not me.get('has_main_web_app'):
        raise Error('У бота не включён Main Mini App. Настройте в BotFather адрес ' + config['site_url'].rstrip('/') + '/app.html')
    chat = api(token, 'getChat', {'chat_id': config['channel']})
    if chat.get('type') != 'channel':
        raise Error('В конфиге указан не канал.')
    member = api(token, 'getChatMember', {'chat_id': chat['id'], 'user_id': me['id']})
    if member.get('status') != 'administrator' or not member.get('can_post_messages'):
        raise Error('Добавьте бота администратором канала с правом публикации.')
    print(f"Telegram: @{me['username']}, канал «{chat.get('title', '')}», право публикации есть.")
    return chat


def discussion_group(config, token, chat):
    """Группа обсуждения канала, если бот добавлен в неё администратором."""
    linked = chat.get('linked_chat_id')
    if not linked:
        return None
    try:
        group = api(token, 'getChat', {'chat_id': linked})
        if not isinstance(group, dict) or 'id' not in group:
            return None
        member = api(token, 'getChatMember', {'chat_id': group['id'], 'user_id': api(token, 'getMe', {})['id']})
    except Rejected:
        return None
    if member.get('status') not in {'administrator', 'creator'}:
        return None
    return group


def check_comments(config, token, chat):
    group = discussion_group(config, token, chat)
    if not group:
        print('Комментарии: бот не добавлен администратором в группу обсуждения — кнопка добавляться не будет.')
        return
    print(f"Комментарии: группа «{group.get('title', '')}», бот администратор — кнопка добавляется.")
    if api(token, 'getWebhookInfo', {}).get('url'):
        print('Внимание: у бота установлен webhook, getUpdates не работает. Удалите webhook, иначе кнопка комментариев не появится.')


def collect_discussions(token, chat, group):
    """Persist ALL observed thread mappings before acknowledging their updates."""
    path = DATA / 'updates.json'
    data = load_json(path, {'offset': 0})
    offset = int(data.get('offset', 0))
    discussions = data.setdefault('discussions', {})
    updates = api(token, 'getUpdates', {'offset': offset, 'timeout': 0, 'allowed_updates': ['message']})
    for update in updates:
        msg = update.get('message') or {}
        if msg.get('is_automatic_forward') and msg.get('chat', {}).get('id') == group['id']:
            origin = msg.get('forward_origin') or {}
            channel_id = origin.get('chat', {}).get('id') or msg.get('forward_from_chat', {}).get('id')
            post_id = origin.get('message_id') or msg.get('forward_from_message_id')
            if channel_id == chat['id'] and isinstance(post_id, int):
                discussions[f'{channel_id}:{post_id}'] = {'group_id': group['id'], 'message_id': msg['message_id']}
        offset = max(offset, update['update_id'] + 1)
    data['offset'] = offset
    save_json(path, data, private=True)
    return discussions


def prime_comments(config, token, chat):
    # Subscribe to messages BEFORE sending: allowed_updates is not retroactive.
    if not chat.get('linked_chat_id'):
        return
    try:
        group = discussion_group(config, token, chat)
        if group and not api(token, 'getWebhookInfo', {}).get('url'):
            collect_discussions(token, chat, group)
    except Error as error:
        print(f'Комментарии: подготовка отложена ({error}). Повтор после отправки.')


def discussion_link(config, token, chat, post_id, timeout=20):
    group = discussion_group(config, token, chat)
    if not group:
        return None
    key = f"{chat['id']}:{post_id}"
    data = load_json(DATA / 'updates.json', {})
    deadline = time.monotonic() + timeout
    while True:
        thread = data.get('discussions', {}).get(key)
        if thread and thread.get('group_id') == group['id']:
            message = thread['message_id']
            prefix = f"https://t.me/{group['username']}" if group.get('username') else f"https://t.me/c/{abs(int(group['id'])) - 10 ** 12}"
            return f'{prefix}/{message}?thread={message}'
        if time.monotonic() >= deadline:
            return None
        data = {'discussions': collect_discussions(token, chat, group)}
        candidate = data['discussions'].get(key)
        if not candidate or candidate.get('group_id') != group['id']:
            time.sleep(1)


def comment_button(markup):
    return next((button for row in (markup or {}).get('inline_keyboard', [])
                 for button in row if button.get('text') == 'Комментарии' and button.get('url')), None)


def attach_comments(config, token, chat, post_id, markup, discussion_post_id=None):
    """Idempotent edit: polling and editing may be retried; sending is never retried here."""
    if not chat.get('linked_chat_id'):
        return markup, 'unavailable'
    previous = comment_button(markup)
    url = previous['url'] if previous else None
    for attempt in range(1, 4):
        try:
            if not url:
                group = discussion_group(config, token, chat)
                if not group:
                    print('Комментарии: добавьте бота администратором в группу обсуждения; затем повторите команду.')
                    return markup, 'unavailable'
                if api(token, 'getWebhookInfo', {}).get('url'):
                    print('Комментарии: установлен webhook. Кнопка отложена; webhook автоматически не удаляется.')
                    return markup, 'pending'
                print(f'Комментарии: ищу ветку обсуждения, попытка {attempt}/3…')
                url = discussion_link(config, token, chat, discussion_post_id or post_id)
                if not url:
                    continue
            keyboard = [[dict(button) for button in row if button.get('text') != 'Комментарии']
                        for row in (markup or {}).get('inline_keyboard', [])]
            keyboard = [row for row in keyboard if row]
            keyboard.append([{'text': 'Комментарии', 'url': url}])
            result = {'inline_keyboard': keyboard}
            try:
                api(token, 'editMessageReplyMarkup', {'chat_id': config['channel'], 'message_id': post_id, 'reply_markup': result})
            except Rejected as error:
                if not error.not_modified:
                    raise
            print('Комментарии: кнопка установлена.')
            return result, 'added'
        except Error as error:
            print(f'Комментарии: попытка {attempt}/3 не завершена ({error}).')
            if isinstance(error, Rejected) and error.code in {400, 401, 403, 409}:
                break
            if attempt < 3:
                delay = getattr(error, 'retry_after', None) or 2 * attempt
                if delay > 10:
                    break
                time.sleep(delay)
    print('Пост опубликован, кнопка комментариев отложена. Повторите ту же команду — пост не будет отправлен заново.')
    return markup, 'pending'



def check_site(config):
    base = config['site_url'].rstrip('/')
    try:
        with urllib.request.urlopen(base + '/app.html', timeout=20) as response:
            body = response.read(65536).decode('utf-8')
        if '<!-- zarisovki:mini-app -->' not in body:
            raise Error('По адресу app.html опубликован другой файл. Проверьте источник GitHub Pages: GitHub Actions.')
        with urllib.request.urlopen(base + '/catalog.json', timeout=20) as response:
            catalog = json.load(response)
        if not isinstance(catalog, list):
            raise Error('Некорректный каталог сайта.')
    except (OSError, ValueError):
        raise Error('Mini App или каталог сайта недоступны. В Settings → Pages выберите Source: GitHub Actions и дождитесь развёртывания.') from None
    print('Сайт: Mini App и каталог доступны по правильным адресам.')


def setup():
    CONFIG.mkdir(parents=True, exist_ok=True)
    CONFIG.chmod(0o700)
    current = {}
    path = CONFIG / 'config.toml'
    if path.exists():
        with path.open('rb') as f:
            current = tomllib.load(f)
    channel = input(f"Канал [{current.get('channel', '@mikhailovv_ch')}]: ").strip() or current.get('channel', '@mikhailovv_ch')
    token = getpass.getpass('Токен BotFather (ввод скрыт; Enter — сохранить текущий): ').strip()
    if not token:
        token = token_value()
    if not re.fullmatch(r'\d+:[A-Za-z0-9_-]+', token):
        raise Error('Некорректный формат токена.')
    me = api(token, 'getMe', {})
    site = input(f"Адрес сайта [{current.get('site_url', DEFAULT_SITE)}]: ").strip() or current.get('site_url', DEFAULT_SITE)
    config = dict(current, channel=channel, bot_username=me['username'], site_url=site.rstrip('/'))
    check_bot(config, token)
    # Only save validated credentials; getpass ensures they aren't in shell history.
    fd = os.open(CONFIG / 'telegram-token', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(token + '\n')
    for key, value in {'crf': 23, 'max_side': 1280, 'max_fps': 30, 'preset': 'veryfast'}.items():
        config.setdefault(key, value)
    path.write_text(''.join(f'{key} = {json.dumps(value, ensure_ascii=False)}\n' for key, value in config.items()), 'utf-8')
    path.chmod(0o600)
    print('\nНастройки сохранены вне Git. В BotFather настройте Main App URL:')
    print(site.rstrip('/') + '/app.html')
    print('BotFather → /mybots → ваш бот → Bot Settings → Configure Mini App → Enable Mini App.')
    print('Названия пунктов могут отличаться. После настройки проверьте ссылку на реальной зарисовке.')


def site_cover(cover, target):
    """Лёгкая обложка для сайта: крупный PNG/JPEG пережимается в JPEG через ffmpeg."""
    if cover.suffix.lower() not in {'.png', '.jpg', '.jpeg'}:
        shutil.copyfile(cover, target / cover.name)
        return cover.name
    name = cover.name
    if cover.stat().st_size > 200 * 1024:
        out = target / 'cover.jpg'
        try:
            run('ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', '-i', str(cover),
                '-vf', "scale='min(1000,iw)':-2", '-q:v', '4', str(out))
            if out.stat().st_size:
                name = out.name
            else:
                raise Error('Пустая обложка.')
        except (Error, OSError):
            out.unlink(missing_ok=True)
    if name == cover.name:
        shutil.copyfile(cover, target / cover.name)
    return name


def prepare_video(source, config, passthrough=False):
    if not source:
        return None
    profile = {k: config.get(k, v) for k, v in {'crf': 23, 'max_side': 1280, 'max_fps': 30, 'preset': 'veryfast'}.items()}
    if not 0 <= profile['crf'] <= 51 or not 2 <= profile['max_side'] <= 4096 or not 1 <= profile['max_fps'] <= 60:
        raise Error('Некорректные параметры сжатия в конфиге.')
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        raise Error('Для анимации установите: pkg install ffmpeg')
    if passthrough:
        probe = json.loads(run('ffprobe', '-v', 'error', '-show_streams', '-of', 'json', str(source), capture=True))
        streams = probe['streams']
        if source.suffix.lower() != '.mp4' or len(streams) != 1 or streams[0].get('codec_name') != 'h264':
            raise Error('--no-compress принимает только MP4/H.264 с одним видеопотоком без звука.')
        target = source
    else:
        key = digest([file_hash(source), profile, 1])
        target = DATA / 'video' / (key + '.mp4')
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix('.tmp.mp4')
            side, fps = profile['max_side'], profile['max_fps']
            filters = f"scale=w='min({side},iw)':h='min({side},ih)':force_original_aspect_ratio=decrease:force_divisible_by=2,fps=fps='min(source_fps,{fps})'"
            print('Сжимаю анимацию…')
            run('ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin', '-y', '-i', str(source), '-map', '0:v:0', '-an', '-sn', '-dn', '-vf', filters, '-c:v', 'libx264', '-crf', str(profile['crf']), '-preset', profile['preset'], '-pix_fmt', 'yuv420p', '-movflags', '+faststart', '-map_metadata', '-1', str(tmp))
            tmp.replace(target)
    if target.stat().st_size > 49 * 1024 * 1024:
        raise Error('Анимация больше 49 МиБ. Увеличьте crf или уменьшите max_side в конфиге.')
    print(f'Анимация: {source.stat().st_size / 1048576:.2f} → {target.stat().st_size / 1048576:.2f} МиБ')
    return target


def plan(text, preview, cover, markup):
    """One media message when possible; long text remains untruncated."""
    result = []
    media = preview or cover
    units = len(text.encode('utf-16-le')) // 2
    if media:
        method, field = ('sendAnimation', 'animation') if preview else ('sendPhoto', 'photo')
        fields = {'caption': text} if units <= 1024 and text else {}
        result.append({'method': method, 'fields': fields, 'upload': (field, media)})
    if not media or units > 1024:
        if text:
            result.append({'method': 'sendMessage', 'fields': {'text': text, 'link_preview_options': {'is_disabled': True}}, 'upload': None})
    if not result:
        result.append({'method': 'sendMessage', 'fields': {'text': 'Зарисовка'}, 'upload': None})
    if markup:
        result[-1]['fields']['reply_markup'] = markup
    return result


def changed_paths(*options):
    value = run('git', *options, capture=True)
    return {name for name in value.split('\0') if name}


def require_owned_changes(paths):
    if run('git', 'branch', '--show-current', capture=True) != 'main':
        raise Error('Для публикации переключитесь на ветку main.')
    changed = (changed_paths('diff', '--name-only', '-z') |
               changed_paths('diff', '--cached', '--name-only', '-z') |
               changed_paths('ls-files', '--others', '--exclude-standard', '-z'))
    unexpected = changed - set(paths)
    if unexpected:
        raise Error('Сначала сохраните посторонние изменения отдельным коммитом: ' + ', '.join(sorted(unexpected)))


def git_clean():
    require_owned_changes([])


def commit_paths(paths, message):
    staged = changed_paths('diff', '--cached', '--name-only', '-z')
    if staged - set(paths):
        raise Error('В индексе Git есть посторонние изменения; они не будут включены в публикацию.')
    run('git', 'add', '--', *paths)
    if run('git', 'diff', '--cached', '--name-only', capture=True):
        run('git', 'commit', '-m', message)
    return run('git', 'rev-parse', 'HEAD', capture=True)


def prepare_content(state, state_path, text, title, web, cover, config):
    """Journal expected bytes BEFORE changing the checkout; recover partial copies/commits."""
    slug, identity = state['slug'], state['identity']
    with tempfile.TemporaryDirectory(prefix='zarisovki-content-') as tmp:
        stage = Path(tmp)
        postdir = stage / 'posts' / slug
        postdir.mkdir(parents=True)
        (postdir / 'post.txt').write_text(text + '\n', 'utf-8')
        record = {'title': title, 'date': state['date'], 'identity': identity,
                  'channel': config['channel'], 'buttons': state['initial_buttons'], 'messages': []}
        if web:
            target = stage / 'site/sketches' / slug
            target.mkdir(parents=True)
            for name, source in web.items():
                dest = target / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, dest)
            (target / 'release.txt').write_text(identity + '\n')
            entry = {'title': title, 'date': state['date'], 'path': f'sketches/{slug}/'}
            if cover:
                entry['cover'] = f'sketches/{slug}/' + site_cover(cover, target)
            catalog = load_json(ROOT / 'site/catalog.json', [])
            catalog = [item for item in catalog if item.get('path') != entry['path']]
            save_json(stage / 'site/catalog.json', [entry] + catalog)
            record['site'] = config['site_url'].rstrip('/') + '/' + entry['path']
        save_json(postdir / 'publication.json', record)
        generated = {p.relative_to(stage).as_posix(): p for p in stage.rglob('*') if p.is_file()}
        if 'files' not in state:
            state['files'] = {name: {'before': file_hash(ROOT / name) if (ROOT / name).is_file() else None,
                                     'after': file_hash(source)} for name, source in generated.items()}
            save_json(state_path, state, private=True)
        if set(generated) != set(state['files']):
            raise Error('Набор подготовленных файлов изменился. Проверьте незавершённую публикацию.')
        paths = list(generated)
        temporary = [name + '.publish-tmp' for name in paths]
        require_owned_changes(paths + temporary)
        # Validate all files before modifying any of them. Never overwrite user edits.
        for name, source in generated.items():
            expected = state['files'][name]
            target = ROOT / name
            current = file_hash(target) if target.is_file() else None
            if file_hash(source) != expected['after'] or current not in (expected['before'], expected['after']):
                raise Error(f'Файл изменился после подготовки: {name}. Автоматически не перезаписываю.')
        for name, source in generated.items():
            target = ROOT / name
            target.parent.mkdir(parents=True, exist_ok=True)
            temp = ROOT / (name + '.publish-tmp')
            shutil.copyfile(source, temp)
            temp.replace(target)
        state['content_commit'] = commit_paths(paths, f'Publish sketch: {title}')
        save_json(state_path, state, private=True)


def finish_record(config, token, chat, record_path, state=None, state_path=None):
    """The only Telegram mutation here is editing markup, never sending a message."""
    relative = record_path.relative_to(ROOT).as_posix()
    require_owned_changes([relative, relative + '.tmp'])
    record = load_json(record_path)
    if not isinstance(record, dict):
        raise Error('Нет записи публикации в posts/. Восстановите её из Git перед повтором.')
    messages = (state or {}).get('messages') or record.get('messages')
    if not messages:
        raise Error('В записи нет подтверждённых сообщений. Сначала продолжите команду публикации.')
    markup = (state or {}).get('buttons', record.get('buttons'))
    if markup:
        # Upgrade legacy receipts too: retrying must preserve the default CTA style.
        prefix = f"https://t.me/{config['bot_username']}?startapp="
        markup = {'inline_keyboard': [
            [dict(button, style='primary') if button.get('url', '').startswith(prefix)
             else dict(button) for button in row]
            for row in markup.get('inline_keyboard', [])]}
    markup, status = attach_comments(config, token, chat, messages[-1], markup,
                                     discussion_post_id=messages[0])
    if state is not None:
        state['buttons'] = markup
        state['comments_status'] = status
        save_json(state_path, state, private=True)
    record.update(messages=messages, buttons=markup, complete=True,
                  comments={'status': status, 'message_id': messages[-1], 'discussion_post_id': messages[0]})
    save_json(record_path, record)
    commit_paths([relative], f'Record Telegram publication: {record_path.parent.name}')
    run('git', 'push', 'origin', 'main')
    if state is not None:
        state['complete'] = True
        save_json(state_path, state, private=True)
    return status


def retry_comments(post_id):
    config, token = load_config(), token_value()
    candidates = [p for p in (ROOT / 'posts').glob('*/publication.json')
                  if post_id in (load_json(p).get('messages') or []) and
                  load_json(p).get('channel', config['channel']) == config['channel']]
    if len(candidates) != 1:
        raise Error('Не найдена единственная запись поста в posts/. Проверьте ID и актуальность репозитория.')
    record_path = candidates[0]
    record = load_json(record_path)
    state_path = DATA / 'publications' / (record['identity'] + '.json')
    state = load_json(state_path)
    chat = check_bot(config, token)
    status = finish_record(config, token, chat, record_path, state, state_path)
    print(f'Пост №{post_id}: комментарии {"готовы" if status == "added" else "ожидают повторной попытки"}. Новых сообщений не отправлено.')


def wait_site(url, expected, timeout):
    print('Жду публикации GitHub Pages…')
    deadline = time.monotonic() + timeout
    while True:
        try:
            request = urllib.request.Request(url + '?v=' + expected, headers={'Cache-Control': 'no-cache'})
            with urllib.request.urlopen(request, timeout=15) as response:
                if response.read(256).decode().strip() == expected:
                    print('Новая версия сайта доступна.')
                    return
        except (OSError, ValueError):
            pass
        if time.monotonic() >= deadline:
            raise Error('Сайт пока не обновился. Проверьте GitHub Actions и Settings → Pages → GitHub Actions. Затем повторите ту же команду.')
        time.sleep(5)


def send_parts(parts, state, state_path, config, token):
    state.setdefault('messages', [])
    for i, part in enumerate(parts):
        if i < len(state['messages']):
            continue
        if state.get('sending') is not None:
            raise Error(f"Неясен результат отправки части {state['sending'] + 1}. Проверьте канал. Если пост есть: повторите команду с --resolve-message ID. Если точно нет: с --retry-unsent.")
        state['sending'] = i
        save_json(state_path, state, private=True)
        try:
            msg = api(token, part['method'], dict(part['fields'], chat_id=config['channel']), part['upload'])
        except Rejected:
            state['sending'] = None
            save_json(state_path, state, private=True)
            raise
        # Leave 'sending' set after a network error, malformed success, or Ctrl-C.
        if not isinstance(msg, dict) or not isinstance(msg.get('message_id'), int):
            raise Uncertain('Telegram не вернул message_id. Проверьте канал перед повторной отправкой.')
        state['messages'].append(msg['message_id'])
        state['sending'] = None
        save_json(state_path, state, private=True)
        print(f"Отправлена часть {i + 1}/{len(parts)} (ID {msg['message_id']}).")


def publish(args):
    config = ({'channel': '@mikhailovv_ch', 'bot_username': 'not_configured_bot', 'site_url': DEFAULT_SITE}
              if args.dry_run and not (CONFIG / 'config.toml').exists() else load_config())
    with source_files(args.source.resolve()) as (_, files):
        text, title, web, preview, cover = read_post(files, args)
        identity = digest({'files': {n: file_hash(p) for n, p in files.items()}, 'channel': config['channel'], 'bot': config['bot_username'], 'site': config['site_url'], 'title': title, 'slug': args.slug, 'button': args.button, 'links': args.link, 'compression': [args.no_compress, {k: config.get(k) for k in ('crf','max_side','max_fps','preset')}]})
        state_path = DATA / 'publications' / (identity + '.json')
        state = load_json(state_path, {})
        slug = args.slug or state.get('slug') or ('sketch-' + identity[:12])
        if not SLUG.fullmatch(slug):
            raise Error('--slug: от 1 до 64 латинских букв нижнего регистра, цифр, - или _.')
        markup = buttons(args, config, slug, bool(web))
        print(f'Канал: {config["channel"]}\nНазвание: {title}\nТекст: {len(text)} символов\nПроизведение: {"есть" if web else "нет"}\nМедиа: {preview.name if preview else cover.name if cover else "нет"}')
        if preview and cover:
            print('В пост пойдёт анимация; cover будет обложкой сайта.')
        if args.dry_run:
            if web and sum(p.stat().st_size for p in web.values()) > 50 * 1024 * 1024:
                print('Внимание: произведение займёт больше 50 МиБ на сайте.')
            print('Проверка завершена. Git, сайт, Telegram и видео не изменены.')
            return
        record_path = ROOT / 'posts' / slug / 'publication.json'
        record = load_json(record_path, {})
        if record and record.get('identity') != identity:
            raise Error('Такой slug уже существует. Выберите другое имя --slug.')
        if state.get('complete') or record.get('complete'):
            print('Пост уже опубликован; проверяю только кнопку комментариев и сохранение результата.')
            if not state:
                state = {'identity': identity, 'slug': slug, 'date': record['date'],
                         'messages': record['messages'], 'complete': True}
            chat = check_bot(config, token_value())
            finish_record(config, token_value(), chat, record_path, state, state_path)
            return
        token = token_value()
        chat = check_bot(config, token, require_app=bool(web))
        if web:
            check_site(config)
        video = prepare_video(preview, config, args.no_compress)
        parts = plan(text, video, cover, markup)
        print(f'Сообщений в канал: {len(parts)}. Текст отправляется буквально, без разметки Markdown/HTML.')
        if not args.yes and input('Опубликовать / продолжить? [да/НЕТ]: ').strip().lower() not in {'да', 'yes', 'y'}:
            print('Отменено. В канал ничего не отправлено.')
            return
        if args.resolve_message is not None:
            if state.get('sending') != len(state.get('messages', [])):
                raise Error('Нет неопределённой отправки для восстановления.')
            state.setdefault('messages', []).append(args.resolve_message)
            state['sending'] = None
            save_json(state_path, state, private=True)
        if args.retry_unsent:
            if state.get('sending') is None:
                raise Error('Нет неопределённой отправки для повтора.')
            state['sending'] = None
            save_json(state_path, state, private=True)
        if state.get('sending') is not None:
            raise Error('Предыдущая отправка не подтверждена. Проверьте канал и используйте --resolve-message ID или --retry-unsent.')
        if not state:
            git_clean()
            run('git', 'pull', '--ff-only', 'origin', 'main')
            git_clean()
            record = load_json(record_path, {})
            if record:
                if record.get('identity') == identity and record.get('complete'):
                    finish_record(config, token, chat, record_path)
                    return
                raise Error('В Git уже есть запись публикации. Не отправляю пост повторно; сначала сверьте журнал и канал.')
            if web and (ROOT / 'site/sketches' / slug).exists():
                raise Error('Адрес произведения уже занят. Выберите --slug.')
            state = {'slug': slug, 'identity': identity, 'date': dt.datetime.now(dt.timezone.utc).isoformat(),
                     'messages': [], 'sending': None, 'initial_buttons': markup}
            save_json(state_path, state, private=True)
        state.setdefault('initial_buttons', markup)
        if not state.get('content_commit'):
            prepare_content(state, state_path, text, title, web, cover, config)
        else:
            relative = record_path.relative_to(ROOT).as_posix()
            require_owned_changes([relative, relative + '.tmp'])
        if not state.get('pushed'):
            run('git', 'push', 'origin', 'main')
            state['pushed'] = True
            save_json(state_path, state, private=True)
        if web and len(state.get('messages', [])) < len(parts):
            url = config['site_url'].rstrip('/') + f'/sketches/{slug}/release.txt'
            wait_site(url, identity, args.wait)
        if len(state.get('messages', [])) < len(parts):
            prime_comments(config, token, chat)
        send_parts(parts, state, state_path, config, token)
        finish_record(config, token, chat, record_path, state, state_path)
        print('Готово. Адреса публикаций:')
        for message_id in state['messages']:
            channel = config['channel']
            print(f'https://t.me/{channel[1:]}/{message_id}' if channel.startswith('@') else f'ID {message_id}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', nargs='?', type=Path, help='ZIP-архив или папка')
    parser.add_argument('--setup', action='store_true', help='Настроить токен и канал локально')
    parser.add_argument('--retry-comments', type=int, metavar='POST_ID', help='Добавить / восстановить комментарии у существующего поста')
    parser.add_argument('--check', action='store_true', help='Проверить доступ бота к каналу без публикации')
    parser.add_argument('--dry-run', action='store_true', help='Проверить файлы без изменений')
    parser.add_argument('--yes', action='store_true', help='Не спрашивать подтверждение публикации')
    parser.add_argument('--slug', help='Постоянное имя произведения в адресе')
    parser.add_argument('--title', help='Название для каталога')
    parser.add_argument('--button', default='Открыть зарисовку', help='Название кнопки Mini App')
    parser.add_argument('--link', action='append', default=[], help='Дополнительная кнопка Название=https://адрес')
    parser.add_argument('--no-compress', action='store_true', help='Не сжимать уже готовую анимацию MP4/H.264')
    parser.add_argument('--wait', type=int, default=600, help='Ожидание GitHub Pages в секундах')
    recovery = parser.add_mutually_exclusive_group()
    recovery.add_argument('--resolve-message', type=int, help='ID уже отправленного сообщения при обрыве связи')
    recovery.add_argument('--retry-unsent', action='store_true', help='Повторить неопределённую отправку: только после проверки канала')
    args = parser.parse_args()
    DATA.mkdir(parents=True, exist_ok=True)
    DATA.chmod(0o700)
    with (DATA / 'publish.lock').open('w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Error('Другая публикация уже выполняется.')
        if args.setup:
            setup()
        elif args.check:
            config = load_config()
            token = token_value()
            chat = check_bot(config, token, require_app=True)
            check_comments(config, token, chat)
            check_site(config)
        elif args.retry_comments is not None:
            if args.source or args.retry_comments < 1:
                raise Error('--retry-comments требует положительный ID поста и не принимает архив.')
            retry_comments(args.retry_comments)
        elif args.source:
            if args.wait < 0 or (args.resolve_message is not None and args.resolve_message < 1):
                raise Error('Некорректное время ожидания или ID сообщения.')
            publish(args)
        else:
            parser.print_help()


if __name__ == '__main__':
    try:
        main()
    except (Error, OSError, ValueError, zipfile.BadZipFile) as e:
        # Our network helpers sanitize errors before they arrive here.
        print(f'Ошибка: {e}', file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print('\nПрервано. Повторите ту же команду для продолжения.', file=sys.stderr)
        sys.exit(130)
