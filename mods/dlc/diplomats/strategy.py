"""Private free-form strategy, reviewed every five turns."""
INTERVAL = 5
PROMPT = '战略书由你自由撰写，建议说明自己的外交理想和希望促成的天下格局。'
_LEGACY_FIELDS = ('international', 'strongest', 'weakest', 'needs_me', 'offer', 'five_turns', 'situation')


def normalize(answers):
    text = answers.get('text')
    if answers.keys() != {'text'} or not isinstance(text, str) or not text.strip() or '\x00' in text:
        raise ValueError('请用 text 提交非空的战略书正文。')
    return {'text': text.strip()}


def restore(record, period):
    if (not isinstance(record, dict) or type(record.get('period')) is not int
            or not 0 <= record['period'] <= period):
        raise ValueError('Invalid diplomat strategy book')
    written = record['period']
    if record.keys() == {*_LEGACY_FIELDS, 'period', 'mode'}:
        # Preserve the author's answers and review date without reintroducing the questionnaire.
        if record['mode'] not in ('study', 'travel', 'lobby') or any(
                not isinstance(record[key], str) or not record[key].strip() for key in _LEGACY_FIELDS):
            raise ValueError('Invalid legacy strategy book')
        answers = {'text': '\n\n'.join(record[key] for key in _LEGACY_FIELDS)}
    else:
        answers = {key: value for key, value in record.items() if key != 'period'}
    return {'period': written, **normalize(answers)}
