"""Upgrade a zhanguo session's dependency manifest to the current tool contract.

The domain state format is unchanged; only the manifest (module/tool/panel/content
declarations) needs to be refreshed. This does not replay actions and does not
touch module state. Writes a new main save to an explicit unused path.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.session import SAVE_FORMAT
from host import GameHost


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True)
    parser.add_argument('--save', required=True)
    parser.add_argument('--output', required=True, help='write upgraded save to this new file')
    parser.add_argument('--no-verify', action='store_true')
    args = parser.parse_args()

    config_path = Path(args.config)
    save_path = Path(args.save)
    cfg = json.loads(config_path.read_text(encoding='utf-8'))
    prepared = GameHost.prepare(cfg)
    manifest = prepared.runtime.dependency_manifest()

    data = json.loads(save_path.read_text(encoding='utf-8'))
    if not isinstance(data, dict) or data.get('format') != SAVE_FORMAT:
        raise SystemExit(f'unsupported session format: {data.get("format")!r}')
    old = data.get('dependencies') or {}
    old_dist = (old.get('distribution') or {}).get('Version')
    new_dist = (manifest.get('distribution') or {}).get('Version')
    data['dependencies'] = manifest

    if not args.no_verify:
        GameHost(prepared).session.restore(data)
        print('verify: Session.restore OK')
    target = Path(args.output)
    target.parent.mkdir(parents=True, exist_ok=True)
    created = False
    try:
        with target.open('x', encoding='utf-8') as stream:
            created = True
            json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write('\n')
    except Exception:
        if created:
            target.unlink(missing_ok=True)
        raise
    print(f'manifest: {old_dist} -> {new_dist}')
    print(f'written: {target}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
