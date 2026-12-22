"""Hand-written manual documents, on demand and outside the rule assembly."""
from functools import cached_property
from pathlib import Path

from mods.dlc import DIPLOMATS, ORCHESTRATION, FRANCHISE

from engine.runtime import GameMod

DOCS = (
    ('basics', '基础指南.md'),
    ('economics', '经济学手册.md'),
    ('war', '战争手册.md'),
    ('strategy', '战略手册.md'),
    ('manual', '游戏说明书.md'),
)
DOC_DIR = Path(__file__).resolve().parents[1] / 'docs'
APPENDICES = {
    ORCHESTRATION: '附录-君主与首辅.md',
    DIPLOMATS: '附录-纵横家.md',
    FRANCHISE: '附录-特许经营.md',
}


def _title(text, fallback):
    for line in text.splitlines():
        if line.startswith('# '):
            return line[2:].strip()
    return fallback


class Manuals:
    def __init__(self, directory=DOC_DIR, *, appendices=()):
        self._dir = Path(directory)
        self._docs = tuple((key, filename) for key, filename in DOCS)
        self._appendices = tuple(appendices)
        self._cache = {}

    def _read_text(self, filename):
        path = self._dir / filename
        if not path.is_file():
            raise ValueError('手册文件缺失：' + filename)
        return path.read_text(encoding='utf-8')

    def _load(self, key):
        if key in self._cache:
            return self._cache[key]
        filename = dict(self._docs).get(key)
        if filename is None:
            raise ValueError('未知手册：' + str(key))
        text = self._read_text(filename)
        if key == 'manual' and self._appendices:
            text = '\n\n'.join([text.rstrip(), *(self._read_text(name).strip() for name in self._appendices)]) + '\n'
        entry = {'id': key, 'title': _title(text, key), 'body': text}
        self._cache[key] = entry
        return entry

    def catalog(self):
        return tuple({'id': key, 'title': self._load(key)['title']} for key, _ in self._docs)

    def read(self, doc):
        if not isinstance(doc, str) or not doc:
            raise ValueError('需要手册 id')
        return dict(self._load(doc))


class ManualsMod(GameMod):
    @cached_property
    def manuals(self):
        selected = (name for dlc, name in APPENDICES.items() if self.runtime.dlc_enabled(dlc))
        return Manuals(appendices=selected)

    def mixins(self):return ()

    def objects(self, world):
        return {'native:manuals': self.manuals}

    def player_api(self, world):
        from .api import ManualsAPI
        return ManualsAPI(self.manuals)

    def rule_sections(self, world=None):
        return ()
