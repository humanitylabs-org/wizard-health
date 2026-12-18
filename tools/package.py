"""Check the Runtipi recipe. Run from the repo root: python3 tools/package.py   (same as --check)

Health ships as `runtime.package: source` (wizard-os#1711): the box copies this repo at its pinned commit and mounts
it read-only at /app, and the container runs `python /app/app/server.py` from there. Nothing is packed into the
compose any more, so there is no `wam package-inline` step: the inline payload had grown to 114,770 bytes, close to
Linux's 128 KiB limit on one exec argument and wam's 120 KB stop. This script only checks that the compose keeps the
source shape and the hardening, so a later edit can't quietly bring an inline payload back. Stdlib only (CI has no
yaml)."""
import re
import sys
from pathlib import Path

root = Path(__file__).resolve().parent.parent
LIMIT = 4096        # the whole recipe; a packed payload would be ~100x this
IMAGE = re.compile(r'^    image: python:3\.12-alpine@sha256:[0-9a-f]{64}$', re.M)
NEEDED = [          # lines the main service must keep, each exactly once
    'services:\n  wizard-health:\n',
    '    user: 1000:1000\n',
    '    read_only: true\n',
    '    working_dir: /app\n',
    '    command:\n    - python\n    - /app/app/server.py\n',
    "      PYTHONDONTWRITEBYTECODE: '1'\n",
    "      PORT: '8826'\n",
    '      DATA_DIR: /data/private\n',
    '    volumes:\n    - ${APP_SOURCE_DIR}:/app:ro\n    - ${APP_DATA_DIR}/data:/data\n',
    '    tmpfs:\n    - /tmp\n',
    '    init: true\n',
    '      internal_port: 8826\n',
]


def problems(base=root):
    """Every way the recipe left the source shape, as plain lines; empty when it is right."""
    out = []
    compose = (base / 'runtipi/docker-compose.yml').read_text()
    if len(compose.encode()) > LIMIT:
        out.append(f'docker-compose.yml is {len(compose.encode())} bytes (limit {LIMIT}): no inline payload')
    if re.search(r'^\s*- -c\s*$|b64decode', compose, re.M):
        out.append('docker-compose.yml runs inline code (python -c / base64): Health ships as source')
    if not IMAGE.search(compose):
        out.append('image must be python:3.12-alpine pinned by @sha256')
    out += [f'docker-compose.yml lacks: {line.strip()!r}' for line in NEEDED if compose.count(line) != 1]
    manifest = (base / 'wizard.md').read_text().split('\n---', 1)[0]
    if not re.search(r'^runtime:\n(?:  .*\n)*?  package: source$', manifest, re.M):
        out.append('wizard.md runtime: needs package: source')
    for name in ['app/server.py', 'openapi.json', 'web/index.html', 'web/app.js']:
        if not (base / name).is_file():
            out.append(f'{name} missing: the box runs straight from the repo')
    return out


if __name__ == '__main__':
    bad = problems()
    for line in bad:
        print('FAIL:', line, file=sys.stderr)
    if bad:
        raise SystemExit(1)
    size = len((root / 'runtipi/docker-compose.yml').read_bytes())
    print(f'PASS: source recipe ({size} byte compose, runs /app/app/server.py from the read-only source mount)')
