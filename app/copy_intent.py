"""A campaign-copy command is authorized only by its authenticated original text."""
import re
from . import winner_intent


class CopyIntentError(ValueError):
    pass


def parse_intent(text):
    text = winner_intent._unquoted(str(text or '').lower().replace('ё', 'е')).strip()
    if re.search(r'\b(?:пример\w*|как|объясни|переведи|проверь|обсуд\w*|баер|пользователь)\b|'
                 r'сделай\s+(?:чтобы|что\s+бы)|\bне\s+(?:(?:нужно|надо|прошу|разрешаю|пока)\s+)*'
                 r'(?:скопир|копир|дублир)|\b(?:нельзя|запрещено)\b', text):
        raise CopyIntentError('Для копирования нужна прямая команда пользователя')
    if not re.search(r'\b(?:скопируй(?:те)?|копируй(?:те)?|продублируй(?:те)?|сделай(?:те)?\s+копию)\b', text):
        raise CopyIntentError('Для копирования нужна прямая команда пользователя')
    if re.search(r'\b(?:кейтаро|keitaro|кт)\s*\d|\b(?:завтра|послезавтра|полночь|вечером|утром|через|позже|отлож\w*)\b|'
                 r'\bв\s+\d{1,2}(?:[:.]\d{2})?\b|\b(?:другой|новый)\s+кабинет|'
                 r'\b\d+\s*(?:раз\w*|копи\w*)\b|\bбюджет\b|\bпо\s+\$?\d|\$', text):
        raise CopyIntentError('Сейчас доступна одна копия кампании Facebook в том же кабинете с исходным бюджетом. Уточните команду')
    ids = re.findall(r'(?<![\w.])\d{5,30}(?![\w.])', text)
    if len(ids) != 1 or not re.search(r'\bк[ао]мпани(?:ю|и|я)\b', text):
        raise CopyIntentError('Укажите один точный ID кампании Facebook')
    paused = bool(re.search(r'\bна\s+пауз[еу]\b|\bбез\s+(?:запуска|включения)\b|\bоставь(?:те)?\s+выключенн\w*|'
                            r'\bне\s+(?:(?:надо|нужно|пока|сейчас)\s+)*(?:запускай(?:те)?|запускать|включай(?:те)?|включать)\b', text))
    return {'campaign_id': ids[0], 'activate': not paused}
