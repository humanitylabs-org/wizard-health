"""Package: run `wam package-inline .`, then apply this app's runtime specifics (port, private data dir, pinned base
image) and pack the inline payload with xz (lzma: stdlib, present in the pinned python image). Run from the repo root:
python3 tools/package.py   (verify: --check)

Why xz (0.20, #22): Linux refuses one exec argument over 128 KiB and wam stops at 120 KB. Health's files passed that
with zlib; xz packs the same files about 13% smaller. When wam itself refuses (its own zlib pack is over its limit), the
payload is swapped into the current compose in place, so everything else stays as wam last wrote it."""
import base64
import json
import lzma
import re
import subprocess
import sys
from pathlib import Path

root = Path(__file__).resolve().parent.parent
APP = 'wizard-health'
LIMIT = 120000
PAT = re.compile(r"json\.loads\(base64\.b64decode\('([A-Za-z0-9+/=]+)'\)\)")
ZPAT = re.compile(r"json\.loads\(zlib\.decompress\(base64\.b64decode\('([A-Za-z0-9+/=]+)'\)\)\)")
XPAT = re.compile(r"json\.loads\(lzma\.decompress\(base64\.b64decode\('([A-Za-z0-9+/=]+)'\)\)\)")
IMPORT = 'import base64,json,pathlib,runpy'


def source_files():
    """The files wam ships: the server, the API spec and every file of the view (wam builder_assets.package_inline)."""
    view = sorted('web/' + p.name for p in (root / 'web').iterdir() if p.is_file() and not p.name.startswith('.'))
    return {p: (root / p).read_text() for p in ['app/server.py', 'openapi.json'] + view}


def with_xz(t, m):
    raw = json.dumps(source_files(), sort_keys=True).encode()
    blob = base64.b64encode(lzma.compress(raw, preset=9 | lzma.PRESET_EXTREME)).decode()
    t = t[:m.start()] + f"json.loads(lzma.decompress(base64.b64decode('{blob}')))" + t[m.end():]
    for old in (IMPORT + ',zlib', IMPORT + ',lzma', IMPORT):
        if old in t:
            return t.replace(old, IMPORT + ',lzma', 1)
    raise SystemExit('package template changed: import line not found')


if '--check' in sys.argv:
    import yaml
    compose = yaml.safe_load((root / 'runtipi/docker-compose.yml').read_text())
    command = compose['services'][APP]['command'][-1]
    assert len(command.encode()) < LIMIT, 'inline runtime argument exceeds safe size'
    m = XPAT.search(command)
    assert m, 'xz inline payload missing'
    assert command.startswith(IMPORT + ',lzma\n'), 'lzma import missing'
    files = json.loads(lzma.decompress(base64.b64decode(m.group(1))))
    for name, text in files.items():
        assert (root / name).read_text() == text, f'stale packaged source: {name}'
    assert set(files) == set(source_files()), 'packaged file list differs from the source'
    assert 'app/server.py' in files and 'web/app.js' in files
    compile(command, '<inline>', 'exec')
    print(f'PASS: {len(files)} embedded runtime files match source; argument {len(command.encode())} bytes')
    raise SystemExit(0)

p = root / 'runtipi' / 'docker-compose.yml'
before = p.read_text()
run = subprocess.run(['wam', 'package-inline', str(root)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
t = p.read_text()
if run.returncode:
    if 'even packed' not in run.stderr or t != before:
        sys.stderr.write(run.stderr)
        raise SystemExit('wam package-inline failed')
    m = XPAT.search(t) or ZPAT.search(t)          # wam's own pack is too big: swap the payload in place
    if not m:
        raise SystemExit('package template changed: inline payload not found')
    t = with_xz(t, m)
else:
    m = PAT.search(t) or ZPAT.search(t)
    if not m:
        raise SystemExit('package template changed: inline payload not found')
    t = with_xz(t, m)
    swaps = [
        ('    image: python:3.12-alpine\n',
         '    image: python:3.12-alpine@sha256:1b668429b3511ab407d8e00648891631b0b1a4d7e15e3ca70f38ab5b91ad4ab4\n    pids_limit: 64\n'),
        ("      PORT: '8799'\n", "      PORT: '8826'\n      BIND: 0.0.0.0\n      PYTHONDONTWRITEBYTECODE: '1'\n"),
        ('      DATA_DIR: /data\n', '      DATA_DIR: /data/private\n'),
    ]
    for old, new in swaps:
        if t.count(old) != 1:
            raise SystemExit(f'package template changed; expected one {old.strip()!r}, found {t.count(old)}')
        t = t.replace(old, new)
    t = t.replace('internal_port: 8799', 'internal_port: 8826')
blob = XPAT.search(t).group(1)
assert '/data/private' in t and '@sha256:' in t and '8799' not in t.replace(blob, ''), 'port/data swaps incomplete'
assert max(map(len, t.splitlines())) < LIMIT, 'inline payload too large'
p.write_text(t)
print('packaged', p.relative_to(root), f'({len(source_files())} files, {len(blob)} b64 bytes, xz)')
