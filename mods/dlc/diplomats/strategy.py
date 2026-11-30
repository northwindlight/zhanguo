"""The private, five-turn strategic book used by travelling diplomats."""

INTERVAL = 5
ANSWER_LIMIT = 1000
QUESTIONS = (
    ('international', '当前国际形势怎么样', 'What is the international situation now?'),
    ('strongest', '谁最强', 'Who is strongest?'),
    ('weakest', '谁最弱', 'Who is weakest?'),
    ('needs_me', '谁最需要我', 'Who needs me most?'),
    ('offer', '我能给他拿出什么东西', 'What can I bring to them?'),
    ('five_turns', '我的五回合战略', 'What is my five-turn strategy?'),
    ('situation', '我现在的处境怎么样', 'What is my position now?'),
)
MODES = {
    'study': ('读书', 'Study'),
    'travel': ('继续周游列国看清形势', 'Travel and assess the situation'),
    'lobby': ('开始游说', 'Start persuading'),
}
PROMPT = (
    '《纵横战略书》依七问写自己的判断。'
    '国际形势写列国眼下在争什么、谁在打仗、谁在观望、哪件事能改变站队。'
    '最强与最弱分别点名一国，给关键理由。'
    '谁最需要我，点名正卡在重大抉择上的国家或执政者。'
    '我能拿出什么，直接写出能改变抉择的一句话，例如「楚军难以回防，楚廷仍忙于建设，现在就该打。」'
    '五回合战略要写下一步、打算说动谁、希望促成的变化。'
    '最后交代驻地、盘缠、门路和自己对局势的了解，并选择读书、继续周游列国看清形势或开始游说。'
    '依据手头消息判断，信息不足要写清哪一点还要验证。'
)


def normalize(fields):
    clean = {}
    for key, question, _ in QUESTIONS:
        value = fields[key]
        if not isinstance(value, str) or not value.strip() or '\x00' in value or len(value.strip()) > ANSWER_LIMIT:
            raise ValueError(f'「{question}」须填写 1–{ANSWER_LIMIT} 字的回答。')
        clean[key] = value.strip()
    mode = fields['mode']
    if not isinstance(mode, str) or mode not in MODES:
        raise ValueError('请在 study（读书）、travel（继续周游列国看清形势）、lobby（开始游说）中选择。')
    clean['mode'] = mode
    return clean


def validate(record, period):
    expected = {key for key, _, _ in QUESTIONS} | {'mode', 'period'}
    if (not isinstance(record, dict) or record.keys() != expected or type(record['period']) is not int
            or not 0 <= record['period'] <= period):
        raise ValueError('Invalid diplomat strategy book')
    normalize(record)
