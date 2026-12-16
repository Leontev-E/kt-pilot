"""Small Telegram HTML builders. Section lines are already escaped HTML."""
from datetime import datetime
import html
import re
from zoneinfo import ZoneInfo

MSK = ZoneInfo('Europe/Moscow')
SAMARA = ZoneInfo('Europe/Samara')


def esc(text) -> str:
    return html.escape(str(text).replace('\u2014', '-') if text is not None else '')


def header(badge, title, subtitle=None) -> str:
    return f'{esc(badge)} <b>{esc(title)}</b>' + (f'\n{esc(subtitle)}' if subtitle else '')


def kv_block(rows) -> str:
    return '\n'.join(f'{esc(label)}: <b>{esc("-" if value is None or value == "" else value)}</b>'
                     for label, value in rows)


def section(title, lines) -> str:
    return '\n'.join([f'<b>{esc(title)}</b>', *lines])


def details_block(lines, expandable=True) -> str:
    body = '\n'.join(lines)
    attr = ' expandable' if expandable else ''
    return f'<blockquote{attr}>{body}</blockquote>' if body else ''


def redact_text(raw_err, limit: int = 300) -> str:
    raw = str(raw_err or '').strip().replace('\u2014', '-')
    raw = re.sub(r'https?://\S+|(?:EAA|sk-)[\w-]{12,}|\b\d{6,}:[\w-]{15,}', '[скрыто]', raw, flags=re.I)
    raw = re.sub(r'''(?i)\b(?:[a-z_]*token|password|api[_-]?key|authorization|cookie|secret|csrf|key)\b["']?\s*[:=]\s*(?:Bearer\s+)?(?:"[^"]*"|'[^']*'|[^\s,;]+)''',
                 '[скрыто]', raw)
    return raw[:limit] + ('…' if len(raw) > limit else '')


def human_error(raw_err) -> str:
    raw = str(raw_err or '').strip()
    norm = raw.lower()
    if re.search(r'\b(190|464)\b|oauthexception', norm):
        message = 'Meta отклонила доступ. Проверьте авторизацию аккаунта.'
    elif re.search(r'quota|rate.limit|лимит|(?<!\d)429(?!\d)', norm):
        message = 'Достигнут лимит запросов. Повторите позже.'
    elif re.search(r'time.?out|таймаут|\b50[234]\b|unavailable|недоступ', norm):
        message = 'Сервис не ответил. Проверьте его состояние и повторите позже.'
    else:
        message = 'Операция не завершилась. Проверьте статус в приложении.'
    raw = redact_text(raw)
    return message + ('\n' + details_block([esc(raw)]) if raw else '')


def fmt_time_samara(dt_or_iso, show_msk=False) -> str:
    try:
        dt = dt_or_iso if isinstance(dt_or_iso, datetime) else datetime.fromisoformat(str(dt_or_iso).replace('Z', '+00:00'))
    except (ValueError, TypeError):
        return 'Время неизвестно'
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=MSK)
    return f'{dt.astimezone(SAMARA):%H:%M} Самара' + (f' ({dt.astimezone(MSK):%H:%M} МСК)' if show_msk else '')


_TOKEN = re.compile(r'<(/?)([a-zA-Z][\w-]*)(?:\s+(?:"[^"]*"|[^">])*)?>|&(?:#[0-9]+|#x[0-9a-fA-F]+|\w+);|.', re.S)


def safe_clip_html(html_text: str, limit: int = 3900) -> str:
    html_text = (html_text or '').replace('\u2014', '-')
    if len(html_text) <= limit:
        return html_text
    if limit <= 0:
        return ''
    parts, stack = [], []
    size = 0
    for match in _TOKEN.finditer(html_text):
        token = match[0]
        closing, tag = match.groups()
        tag = tag.lower() if tag else None
        next_stack = list(stack)
        if tag and closing:
            if not next_stack or next_stack[-1] != tag:
                break
            next_stack.pop()
        elif tag and not token.rstrip().endswith('/>') and tag not in {'br', 'hr'}:
            next_stack.append(tag)
        closing_size = sum(len(name) + 3 for name in next_stack)
        if size + len(token) + closing_size + 1 > limit:
            break
        parts.append(token)
        size += len(token)
        stack = next_stack
    return ''.join(parts) + '…' + ''.join(f'</{tag}>' for tag in reversed(stack))
