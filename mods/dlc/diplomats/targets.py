"""Resolve public country and diplomat references without guessing ambiguous names."""

from unicodedata import normalize
import re

_LABEL = re.compile(r'^.+?\(\s*([^()]+:[^()]+)\s*\)$')


def _fold(text):
    return ' '.join(normalize('NFKC', text).casefold().split())


def _id_key(text):
    return re.sub(r'[\s_‐‑–—-]+', '', _fold(text))


def resolve_reference(value, contacts, *, kind, query):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'须填写{kind}的姓名、短 ID 或完整 ID。可查 {query}。')

    text = normalize('NFKC', value).strip()
    label = _LABEL.fullmatch(text)
    if label:
        text = label.group(1).strip()
    if text.startswith('nation/'):
        text = text.removeprefix('nation/').strip()
    elif text.casefold().startswith('diplomat/'):
        text = 'diplomat:' + text.split('/', 1)[1]

    if text in contacts:
        return text
    key = _fold(text)
    if ':' in text:
        matches = [ident for ident in contacts if _id_key(ident) == _id_key(text)]
    else:
        matches = [ident for ident, name in contacts.items()
                   if _fold(name) == key or _id_key(ident.split(':', 1)[-1]) == _id_key(text)]

    if len(matches) == 1:
        return matches[0]
    if matches:
        choices = '、'.join(f'{contacts[ident]}（{ident}）' for ident in matches)
        raise ValueError(f'“{value}”对应多个{kind}：{choices}。请使用完整 ID。')
    namespace = text.partition(':')[0].casefold() if ':' in text else None
    sample = [(ident, name) for ident, name in contacts.items()
              if namespace is None or ident.partition(':')[0].casefold() == namespace]
    examples = '、'.join(f'{name}（{ident}）' for ident, name in sample[:3])
    hint = f' 可用 ID 示例：{examples}。' if examples else ''
    raise ValueError(f'未找到{kind}“{value}”。请查 {query} 并使用其中的完整 ID。{hint}')
