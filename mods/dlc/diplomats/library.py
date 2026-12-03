"""Permanent, local books shared across Zhanguo campaigns."""
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3

_SCHEMA = """
CREATE TABLE IF NOT EXISTS books (
    sequence INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    category TEXT NOT NULL,
    author TEXT NOT NULL,
    game TEXT NOT NULL,
    period INTEGER NOT NULL,
    text TEXT NOT NULL
)
"""
_BOOK_DETAILS = 'id, title, category, author, game, period, length(text) AS characters'
_INSERT_BOOK = '''
INSERT INTO books (id, title, category, author, game, period, text)
VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING
'''
_UPSERT_INITIAL_BOOK = '''
INSERT INTO books (id, title, category, author, game, period, text)
VALUES (?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(id) DO UPDATE SET text = excluded.text
WHERE books.game = excluded.game AND books.text <> excluded.text
'''
_INITIAL_CATALOGUE_REVISION = 12
_INITIAL_SOURCE = '初始馆藏'
# Keep the original edition readable by its old ID for existing memories.
ARCHIVED_PERSUASION = 'book:zhanguo-diplomat-persuasion'
_PERSUASION_CHAPTERS = (
    ('说客篇 · 第一章　先押一个天下还没有的局', 'persuasion-01.md'),
    ('说客篇 · 第二章　弱国养兵养穷了谁', 'persuasion-02.md'),
    ('说客篇 · 第三章　合纵先问谁肯吃第一口亏', 'persuasion-03.md'),
    ('说客篇 · 第四章　赢了这一仗 谁来收天下', 'persuasion-04.md'),
    ('说客篇 · 第五章　大师敢拿自己的名字下注', 'persuasion-05.md'),
)
_INITIAL_BOOKS = (
    ('book:zhanguo-diplomat-guide', '纵横家指南', '指南', 'guide.md'),
    ('book:zhanguo-diplomat-strategy', '谋略篇', '谋略', 'strategy.md'),
    (ARCHIVED_PERSUASION, '说客篇', '谋略', 'persuasion.md'),
    # Seed in reverse chapter order because the catalogue puts newer entries first.
    *((f'{ARCHIVED_PERSUASION}-{number:02}', title, '谋略', filename)
      for number, (title, filename) in reversed(tuple(enumerate(_PERSUASION_CHAPTERS, 1)))),
    (f'{ARCHIVED_PERSUASION}-06', '说客篇 · 卷六　封面先生', '寓言', 'persuasion-06.md'),
)


def library_path(configured=None):
    path = configured or os.environ.get('ZHANGUO_DIPLOMAT_LIBRARY')
    if path:
        return Path(path).expanduser().resolve()
    data_root = os.environ.get('LOCALAPPDATA' if os.name == 'nt' else 'XDG_DATA_HOME')
    return (Path(data_root) if data_root else Path.home() / '.local' / 'share') / 'zhanguo' / 'diplomat-library.sqlite3'


def _visible_text(value, label, *, maximum=None, empty=False):
    if not isinstance(value, str) or '\x00' in value or not (empty or value.strip()):
        raise ValueError(f'{label}须填写有效文字')
    if maximum is not None and len(value.strip()) > maximum:
        raise ValueError(f'{label}最多 {maximum} 字')
    return value.strip() if maximum is not None else value


def _seed_initial_books(db):
    revision = db.execute('PRAGMA user_version').fetchone()[0]
    if revision >= _INITIAL_CATALOGUE_REVISION:
        return
    db.execute('BEGIN IMMEDIATE')
    if db.execute('PRAGMA user_version').fetchone()[0] >= _INITIAL_CATALOGUE_REVISION:
        return
    db.executemany(_UPSERT_INITIAL_BOOK, [
        (ident, title, category, '北风', _INITIAL_SOURCE, 0,
         Path(__file__).with_name(filename).read_bytes().decode('utf-8'))
        for ident, title, category, filename in _INITIAL_BOOKS
    ])
    db.execute(f'PRAGMA user_version = {_INITIAL_CATALOGUE_REVISION}')


def _describe(row):
    book = dict(row)
    book.pop('sequence', None)
    if book['game'] == _INITIAL_SOURCE:
        book.update(author_role='游戏作者', period=None)
    return book


class DiplomatLibrary:
    def __init__(self, path):
        self.path = path

    @contextmanager
    def _open(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with closing(sqlite3.connect(self.path)) as db, db:
                db.row_factory = sqlite3.Row
                db.execute(_SCHEMA)
                _seed_initial_books(db)
                yield db
        except (OSError, sqlite3.Error) as exc:
            raise ValueError('图书馆暂时无法访问') from exc

    def publish(self, *, game, period, actor, author, title, category, text):
        title = _visible_text(title, '书名', maximum=100)
        category = _visible_text(category, '分类', maximum=30)
        text = _visible_text(text, '书稿')
        identity = json.dumps([game, actor, title, category, text], ensure_ascii=False, separators=(',', ':'))
        ident = 'book:' + sha256(identity.encode('utf-8')).hexdigest()[:24]
        with self._open() as db:
            result = db.execute(_INSERT_BOOK, (ident, title, category, author, game, period, text))
            details = db.execute(f'SELECT {_BOOK_DETAILS} FROM books WHERE id = ?', (ident,)).fetchone()
            return {**_describe(details), 'published': result.rowcount == 1}

    def list_books(self, *, keyword='', category='', cursor=None, limit=20):
        keyword = _visible_text(keyword, '关键词', maximum=100, empty=True)
        category = _visible_text(category, '分类', maximum=30, empty=True)
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError('每页可查 1 至 50 本')
        if cursor is not None and (type(cursor) is not int or not 1 <= cursor <= 2**63-1):
            raise ValueError('cursor 须使用上页返回的 next_cursor')
        with self._open() as db:
            rows = db.execute(f'''
                SELECT sequence, {_BOOK_DETAILS} FROM books
                WHERE id <> ? AND (? IS NULL OR sequence < ?) AND (? = '' OR category = ?)
                    AND (? = '' OR instr(lower(title), lower(?)) > 0 OR instr(lower(author), lower(?)) > 0
                        OR instr(lower(category), lower(?)) > 0 OR instr(lower(text), lower(?)) > 0)
                ORDER BY sequence DESC LIMIT ?
            ''', (ARCHIVED_PERSUASION, cursor, cursor, category, category, keyword, keyword, keyword, keyword, keyword, limit+1)).fetchall()
        next_cursor = rows[limit-1]['sequence'] if len(rows) > limit else None
        return {'books': [_describe(row) for row in rows[:limit]],
                'next_cursor': next_cursor}

    def read_book(self, *, id, offset=0, limit=2500):
        if not isinstance(id, str) or not id:
            raise ValueError('id 须使用图书目录返回的书号')
        if type(offset) is not int or not 0 <= offset < 2**63-1 or type(limit) is not int or limit < 1:
            raise ValueError('offset 须为非负整数，limit 须为正整数字数')
        with self._open() as db:
            row = db.execute(f'''
                SELECT {_BOOK_DETAILS}, substr(text, ?, ?) AS text FROM books WHERE id = ?
            ''', (offset+1, min(limit, 2**63-1), id)).fetchone()
        if row is None:
            raise ValueError('未找到这本书')
        next_offset = offset + len(row['text'])
        edition = _INITIAL_CATALOGUE_REVISION if row['game'] == _INITIAL_SOURCE else 0
        return {**_describe(row), 'offset': offset, 'edition': edition,
                'next_offset': next_offset if next_offset < row['characters'] else None}
