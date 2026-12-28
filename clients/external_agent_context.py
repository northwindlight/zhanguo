"""Resume only from external-agent transcripts matching a committed game boundary."""
from hashlib import file_digest, sha256
import os
from pathlib import Path
import stat
from tempfile import NamedTemporaryFile
from uuid import uuid4


def context_file(agent, conversation):
    home = Path.home()
    if agent == 'agy':
        matches = [(home / '.gemini/antigravity-cli/conversations' / f'{conversation}.db')]
    elif agent == 'codex':
        root = Path(os.environ.get('CODEX_HOME') or home / '.codex')
        matches = (root / 'sessions').glob(f'*/*/*/*-{conversation}.jsonl')
    elif agent == 'codebuddy':
        root = Path(os.environ.get('CODEBUDDY_CONFIG_DIR') or home / '.codebuddy')
        matches = (root / 'projects').glob(f'*/{conversation}.jsonl')
    else:
        root = Path(os.environ.get('CLAUDE_CONFIG_DIR') or home / '.claude')
        matches = (root / 'projects').glob(f'*/{conversation}.jsonl')
    files = [file for file in matches if file.is_file() and not file.is_symlink()]
    return files[0] if len(files) == 1 else None


def identity(file):
    info = file.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def fingerprint(file):
    # A live SQLite WAL can hold newer data than the main database file.
    if file is None or file.with_name(file.name + '-wal').exists():
        return None
    try:
        before = identity(file)
        with file.open('rb') as stream:
            digest = file_digest(stream, 'sha256').hexdigest()
        if before == identity(file):
            return {'size': before[2], 'sha256': digest}
    except OSError:
        pass
    return None


def trim_tail(file, checkpoint):
    """Reversibly remove an appended suffix from a verified JSONL checkpoint."""
    if file is None or file.suffix != '.jsonl' or file.resolve() != file.absolute():
        return False
    temp_path = None
    try:
        before = identity(file)
        remaining = checkpoint['size']
        if type(remaining) is not int or not 0 < remaining < before[2]:
            return False
        info = file.stat()
        if info.st_nlink != 1 or info.st_uid != os.getuid():
            return False
        digest = sha256()
        with file.open('rb') as source, NamedTemporaryFile(
            mode='wb', prefix='.' + file.name + '.', dir=file.parent, delete=False,
        ) as repaired:
            temp_path = Path(repaired.name)
            while remaining:
                data = source.read(min(remaining, 1024 * 1024))
                if not data:
                    return False
                remaining -= len(data)
                digest.update(data)
                repaired.write(data)
            if not data.endswith(b'\n') or digest.hexdigest() != checkpoint['sha256']:
                return False
            os.fchmod(repaired.fileno(), stat.S_IMODE(info.st_mode))
            repaired.flush()
            os.fsync(repaired.fileno())
        if identity(file) != before:
            return False
        # Keep the full original beyond the CLI's session scan, for manual recovery.
        root = next(parent for parent in file.parents if parent.name in ('sessions', 'projects'))
        backups = root.parent / 'zhanguo-session-backups'
        backups.mkdir(mode=0o700, exist_ok=True)
        backup = backups / f'{file.stem}-{uuid4().hex}.jsonl'
        os.link(file, backup, follow_symlinks=False)
        if identity(backup) != before or identity(file) != before:
            return False
        os.replace(temp_path, file)
        return True
    except (OSError, StopIteration, KeyError, TypeError):
        return False
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
