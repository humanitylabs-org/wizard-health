"""Health: the owner's health tracker for a Wizard box, over any number of health-data connectors.

Health never talks to WHOOP, Oura, Garmin or any other provider and never holds their keys. It reads connector apps
that fill the `health-data` spot through the shared contract `wizard.health-data/1` (docs/health-data-contract.md),
keeps its own copy of their normalized day records, and builds Today, 7/30/90-day trends and workouts from it.

Discovery mirrors Money over bank connections: candidates come from the App Manager's grants file
(`/wizard/grants.json`: provider_endpoints_all lists every provider of the spot, provider_endpoints one; written
because wizard.md says `uses: [health-data]`), the HEALTH_SOURCES env (`id=http://host:port,...`) and a built-in list
of known connectors (WHOOP, Oura, Fitbit, Polar, Withings with their ports). Every candidate is probed at
GET /api/status in parallel; a reply with the contract names itself, so a new connector needs no code change here.
Probes are cached and kept warm by a background loop; reads never wait on a connector.

Several sources: one is the main source (the owner's pick, else the first connected in KNOWN order). Each day is the
main source's record; a metric it lacks that day is filled from another source and marked in `origins`/`filled`.

Each source is pulled with its `changed_since` cursor (only days that changed). When a source's `dataset` id changes
(Disconnect wiped it), Health drops that source's copy and reads it again.

A source that reports not_configured/disconnected, or is no longer discovered (uninstalled), stops counting at once:
its days are left out of every read. Its stored days are purged only after it has stayed that way for
HEALTH_GONE_PURGE_HOURS (24 h), so a connector restart never wipes anything. When it comes back Health reads it again
from the start.

Stdlib only. DATA_DIR holds health.sqlite3 (0600, folder 0700).
"""
import datetime as dt
import json
import math
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

ROOT = Path(__file__).resolve().parent.parent if '__file__' in globals() else Path(os.environ.get('APP_ROOT', '.')).resolve()
DATA = Path(os.environ.get('DATA_DIR', ROOT / '.data'))
APP_ID = 'wizard-health'
VERSION = '0.30.1'
PREFIX = '/' + APP_ID
PORT = os.environ.get('PORT', '8826')
CONTRACT = 'wizard.health-data/1'
GRANTS_FILE = os.environ.get('WIZARD_GRANTS_FILE', '/wizard/grants.json')
# Connectors Health knows by name, as Money knows SimpleFIN/Monarch/Teller: a fallback for App Managers whose grants
# file lists one endpoint per spot. Anything else that fills the spot is found through the grants file
# (provider_endpoints_all lists every provider) or HEALTH_SOURCES, and names itself. The order is also the default
# choice of main source when several are connected.
KNOWN = [
    {'id': 'wizard-whoop', 'name': 'WHOOP', 'base': 'http://wizard-whoop:8824', 'app_path': '/wizard-whoop/',
     'blurb': 'Recovery, sleep, strain and workouts from your WHOOP.'},
    {'id': 'wizard-oura', 'name': 'Oura', 'base': 'http://wizard-oura:8828', 'app_path': '/wizard-oura/',
     'blurb': 'Readiness, sleep and activity from your Oura ring.'},
    {'id': 'wizard-fitbit', 'name': 'Fitbit', 'base': 'http://wizard-fitbit:8830', 'app_path': '/wizard-fitbit/',
     'blurb': 'Sleep, heart and activity from your Fitbit or Pixel Watch.'},
    {'id': 'wizard-polar', 'name': 'Polar', 'base': 'http://wizard-polar:8832', 'app_path': '/wizard-polar/',
     'blurb': 'Recharge, sleep and training from your Polar.'},
    {'id': 'wizard-withings', 'name': 'Withings', 'base': 'http://wizard-withings:8834', 'app_path': '/wizard-withings/',
     'blurb': 'Sleep, heart and activity from your Withings devices.'},
]
# 0.17 (#8): days the owner logs by hand or imports from a file live in Health itself, as two local
# sources. They fill the same squares, cards and colours as a wearable, always after every wearable (a connected
# wearable wins each metric on a day it covers), and are never probed, pulled, aged out or purged.
LOCAL = {
    'health-log': {'name': 'Logged by hand', 'how': 'hand', 'blurb': 'Days you logged in Health.'},
    'health-import': {'name': 'Imported file', 'how': 'file', 'blurb': 'Days imported from a CSV file or an Apple Health export.'},
}
# Active minutes judged against how you felt (the stand-in recovery): Ready 45-90 min, So-so 20-45, Run down under 20.
# A day with active minutes but no feeling (an Apple Health import, #9) is judged against `goal`, Apple's default daily
# Exercise goal: green at 30 minutes or more, yellow below it, never red.
LOCAL_LOAD = {'label': 'Active minutes', 'unit': 'min', 'min': 0, 'max': None, 'scale_max': 120,
              'targets': {'high': [45, 90], 'medium': [20, 45], 'low': [0, 20]}, 'over_margin': 30, 'goal': 30}
# How you feel -> the recovery band it stands for. The score only places the day in its band (Ready 67+, So-so
# 34-66, Run down 0-33); `felt` says it was not measured, and the screen shows the word, never a percentage.
FEEL = {'ready': (80, 'high'), 'so-so': (50, 'medium'), 'run-down': (20, 'low')}
FEEL_ALIASES = {'ready': 'ready', 'good': 'ready', 'green': 'ready', 'so-so': 'so-so', 'soso': 'so-so', 'so so': 'so-so',
                'ok': 'so-so', 'okay': 'so-so', 'yellow': 'so-so', 'run-down': 'run-down', 'run down': 'run-down',
                'rundown': 'run-down', 'tired': 'run-down', 'bad': 'run-down', 'red': 'run-down'}
MAX_IMPORT_BYTES = int(os.environ.get('HEALTH_MAX_IMPORT_BYTES', str(4 * 1024 * 1024)))
STALE_HOURS = 3   # a connected source that has not synced for this long is shown as behind
# 0.19.1: a connected source whose newest night ended this long ago is behind too, even while its cloud link syncs
# fine (a WHOOP band out of battery keeps syncing nothing new; no wearable API tells Health its battery level).
DATA_STALE_HOURS = float(os.environ.get('HEALTH_DATA_STALE_HOURS', '36'))
NOTIFY_URL = os.environ.get('WIZARD_NOTIFY_URL', 'http://notifications:8080/mcp').strip()
NOTIFY_RETRY_SECONDS = 3600
ENV_SOURCES = [s.split('=', 1) for s in os.environ.get('HEALTH_SOURCES', '').split(',') if '=' in s]
PROBE_TTL = float(os.environ.get('HEALTH_PROBE_TTL', '90'))
PULL_MINUTES = float(os.environ.get('HEALTH_PULL_MINUTES', '10'))
LOOP_SECONDS = float(os.environ.get('HEALTH_LOOP_SECONDS', '60'))
LIVE = ('connected', 'syncing', 'rate_limited')
# A source reporting one of these (or no longer discovered at all) is off: its days are not used, and after
# GONE_PURGE_HOURS in a row they are deleted. needs_login and errors are not off: the data is still the owner's.
GONE = ('not_configured', 'disconnected')
GONE_PURGE_HOURS = float(os.environ.get('HEALTH_GONE_PURGE_HOURS', '24'))
STATIC = {'.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8', '.css': 'text/css; charset=utf-8', '.svg': 'image/svg+xml'}
DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
ID_RE = re.compile(r'^[a-z0-9][a-z0-9-]{1,40}$')
LOCK = threading.RLock()
PULL_LOCK = threading.Lock()
WAKE = threading.Event()


class Problem(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


# ---------------- storage ----------------

def db():
    DATA.mkdir(parents=True, exist_ok=True)
    os.chmod(DATA, 0o700)
    path = DATA / 'health.sqlite3'
    fresh = not path.exists()
    c = sqlite3.connect(path, timeout=15)
    if fresh:
        os.chmod(path, 0o600)
    c.row_factory = sqlite3.Row
    c.executescript('''
      CREATE TABLE IF NOT EXISTS sources (id TEXT PRIMARY KEY, name TEXT, provider TEXT, app_path TEXT, base TEXT,
        dataset TEXT, cursor TEXT, last_pull TEXT, pull_error TEXT, status TEXT);
      CREATE TABLE IF NOT EXISTS days (source TEXT NOT NULL, date TEXT NOT NULL, data TEXT NOT NULL, pulled_at TEXT,
        PRIMARY KEY (source, date));
      CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
    ''')
    if 'gone_since' not in {r[1] for r in c.execute('PRAGMA table_info(sources)')}:
        try:
            with c:
                c.execute('ALTER TABLE sources ADD COLUMN gone_since TEXT')
        except sqlite3.OperationalError:      # another thread added it first
            pass
    return c


def secure_files():
    db().close()
    for p in DATA.iterdir():
        if p.is_file():
            os.chmod(p, 0o600)


def _now():
    return dt.datetime.now(dt.timezone.utc)


def _iso(t=None):
    return (t or _now()).astimezone(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')


def _ago(iso):
    try:
        return (_now() - dt.datetime.fromisoformat(str(iso).replace('Z', '+00:00'))).total_seconds()
    except (TypeError, ValueError):
        return 1e12


def _setting(key, value=None, clear=False):
    with LOCK:
        c = db()
        try:
            if value is not None or clear:
                with c:
                    if clear:
                        c.execute('DELETE FROM settings WHERE key=?', (key,))
                    else:
                        c.execute('INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)', (key, value))
                return value
            row = c.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
            return row['value'] if row else None
        finally:
            c.close()


# ---------------- connectors ----------------

def _get(base, path, params=None, timeout=10):
    url = base.rstrip('/') + path + ('?' + urlencode(params) if params else '')
    req = urllib.request.Request(url, headers={'Accept': 'application/json', 'User-Agent': f'{APP_ID}/{VERSION}'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get('error')
        except ValueError:
            msg = None
        raise Problem(502, msg or f'The health connection answered {e.code}.') from None
    except (OSError, ValueError):
        raise Problem(502, 'Could not reach that health connection app.') from None


def _rank(sid):
    """Known connectors first, in KNOWN order; anything else after them, by id; Health's own local sources last."""
    if sid in LOCAL:
        return (len(KNOWN) + 1 + list(LOCAL).index(sid), str(sid))
    i = next((n for n, k in enumerate(KNOWN) if k['id'] == sid), len(KNOWN))
    return (i, str(sid or ''))


def _local_entry(sid):
    """A local source in the shape of a probed one (status 'local': neither live nor off)."""
    m = LOCAL[sid]
    return {'id': sid, 'base': None, 'name': m['name'], 'provider': 'wizard-health', 'app_path': PREFIX + '/',
            'contract_ok': True, 'status': 'local', 'local': True, 'account': None, 'dataset': None,
            'last_sync': None, 'next_sync': None, 'error': None,
            'scales': {'readiness': {'label': 'Recovery', 'min': 0, 'max': 100}, 'load': dict(LOCAL_LOAD)},
            'has_readiness': True}


def _live():
    """Source id -> probe: every reachable connector, plus Health's own local sources."""
    live = {p['id']: p for p in probe_all()}
    for sid in LOCAL:
        live[sid] = _local_entry(sid)
    return live


def candidates():
    """(id or None, base) pairs to probe: grants file, env, then the known list; first one per address wins."""
    out, seen = [], set()

    def add(sid, base):
        base = str(base or '').rstrip('/')
        if not re.match(r'^https?://[A-Za-z0-9._-]+(:\d+)?$', base) or base in seen:
            return
        seen.add(base)
        out.append((sid if sid and ID_RE.match(sid) else None, base))
    try:
        g = json.loads(Path(GRANTS_FILE).read_text())
        # Newer App Managers list every provider of a spot (provider_endpoints_all: target -> app id -> URL);
        # provider_endpoints keeps one endpoint per target.
        for key, many in sorted((g.get('provider_endpoints_all') or {}).items()):
            for sid, base in sorted((many if isinstance(many, dict) else {}).items(), key=lambda x: _rank(x[0])):
                add(sid, base)
        for key, base in sorted((g.get('provider_endpoints') or {}).items()):
            add(None if str(key).startswith('slot:') else key, base)
    except (OSError, ValueError, AttributeError):
        pass
    for sid, base in ENV_SOURCES:
        add(sid.strip(), base.strip())
    for k in KNOWN:
        add(k['id'], k['base'])
    return out


def _app_path(p, sid):
    p = str(p or '')
    return p if re.fullmatch(r'/[a-z0-9][a-z0-9-]{1,40}/', p) else f'/{sid}/'


def _probe(sid, base):
    """One candidate's status; None when nothing (or no health-data connector) answers there."""
    try:
        st = _get(base, '/api/status', timeout=4)
    except Problem:
        return None
    if not isinstance(st, dict) or not str(st.get('contract', '')).startswith('wizard.health-data/'):
        return None
    src = st.get('source') if isinstance(st.get('source'), dict) else {}
    real = src.get('id') if ID_RE.match(str(src.get('id') or '')) else sid
    if not real:
        return None
    known = next((k for k in KNOWN if k['id'] == real), {})
    acct = st.get('account') if isinstance(st.get('account'), dict) else {}
    scales = st.get('scales') if isinstance(st.get('scales'), dict) else {}
    return {'id': real, 'base': base, 'name': str(src.get('name') or known.get('name') or real)[:60],
            'provider': str(src.get('provider') or '')[:40], 'app_path': _app_path(src.get('app_path'), real),
            'contract_ok': st.get('contract') == CONTRACT, 'status': str(st.get('status') or 'unknown'),
            'account': acct.get('name'), 'dataset': st.get('dataset'), 'last_sync': st.get('last_sync'),
            'next_sync': st.get('next_sync'), 'history_from': st.get('history_from'), 'latest_date': st.get('latest_date'),
            'counts': st.get('counts') or {}, 'error': st.get('error'), 'scales': scales,
            'has_readiness': _has_readiness(scales, st.get('provides'))}


def _has_readiness(scales, provides=None):
    """Whether a source gives a readiness/recovery score at all. None when its scales leave readiness out (or null),
    mark it `available: false`, or its `provides.readiness` is false; a connector that sends no scales at all is an
    older one: assume it does."""
    if isinstance(provides, dict) and provides.get('readiness') is False:
        return False
    if not scales:
        return True
    r = scales.get('readiness')
    return bool(r) and not (isinstance(r, dict) and r.get('available') is False)


_PROBE = {'at': 0.0, 'list': None}
_PROBE_LOCK = threading.Lock()


def probe_all(fresh=False):
    """Every reachable health-data source. Probed in parallel and cached: an app that isn't installed takes seconds
    to fail its name lookup, and that must never sit in front of a screen tap."""
    if not fresh and _PROBE['list'] is not None and time.time() - _PROBE['at'] < PROBE_TTL:
        return [dict(x) for x in _PROBE['list']]
    with _PROBE_LOCK:
        if not fresh and _PROBE['list'] is not None and time.time() - _PROBE['at'] < PROBE_TTL:
            return [dict(x) for x in _PROBE['list']]
        cands = candidates()
        out = [None] * len(cands)

        def one(i, sid, base):
            out[i] = _probe(sid, base)
        ts = [threading.Thread(target=one, args=(i, sid, base), daemon=True) for i, (sid, base) in enumerate(cands)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(8)
        found, ids = [], set()
        for s in out:
            if s and s['id'] not in ids:
                ids.add(s['id'])
                found.append(s)
        found.sort(key=lambda s: _rank(s['id']))
        _PROBE.update(at=time.time(), list=found)
        return [dict(x) for x in found]


def _store_source(p):
    with LOCK:
        c = db()
        try:
            with c:
                c.execute('''INSERT INTO sources (id, name, provider, app_path, base, status) VALUES (?,?,?,?,?,?)
                             ON CONFLICT(id) DO UPDATE SET name=excluded.name, provider=excluded.provider,
                               app_path=excluded.app_path, base=excluded.base, status=excluded.status''',
                          (p['id'], p['name'], p['provider'], p['app_path'], p['base'], json.dumps(p)))
            return dict(c.execute('SELECT * FROM sources WHERE id=?', (p['id'],)).fetchone())
        finally:
            c.close()


def _exec(sql, args=()):
    with LOCK:
        c = db()
        try:
            with c:
                c.execute(sql, args)
        finally:
            c.close()


def pull(p):
    """Bring one source's changed days into Health's copy. Returns how many day records were written."""
    row = _store_source(p)
    if not p['contract_ok']:
        return 0
    if p.get('dataset') and row.get('dataset') and p['dataset'] != row['dataset']:
        # the connector's copy was wiped or replaced: start over for this source
        _exec('DELETE FROM days WHERE source=?', (p['id'],))
        _exec('UPDATE sources SET cursor=NULL, dataset=NULL WHERE id=?', (p['id'],))
        row['cursor'] = None
    cursor = row.get('cursor') or ''
    n, page, new_cursor = 0, None, None
    try:
        for _ in range(1000):
            q = {'changed_since': cursor, 'limit': 500}
            if page:
                q['page'] = page
            r = _get(p['base'], '/api/days', q, timeout=30)
            if r.get('dataset') and p.get('dataset') and r['dataset'] != p['dataset']:
                raise Problem(409, 'The source changed while Health was reading it; it is read again shortly.')
            days = [d for d in (r.get('days') or []) if isinstance(d, dict) and DATE_RE.match(str(d.get('date', '')))]
            with LOCK:
                c = db()
                try:
                    with c:
                        for d in days:
                            c.execute('INSERT OR REPLACE INTO days (source, date, data, pulled_at) VALUES (?,?,?,?)',
                                      (p['id'], d['date'], json.dumps(d, ensure_ascii=False), _iso()))
                finally:
                    c.close()
            n += len(days)
            new_cursor = r.get('cursor') or new_cursor
            page = r.get('next_page')
            if not page:
                break
        _exec('UPDATE sources SET cursor=?, dataset=?, last_pull=?, pull_error=NULL WHERE id=?',
              (new_cursor or cursor, p.get('dataset') or r.get('dataset'), _iso(), p['id']))
    except Problem as e:
        _exec('UPDATE sources SET pull_error=? WHERE id=?', (e.message, p['id']))
    return n


def is_gone(p):
    """Whether a probed source (None = not discovered) is off: its days must not be shown."""
    return not p or p.get('status') in GONE


def hidden_sources(live=None):
    """Ids whose days Health holds but must not use right now: off (not set up / disconnected) or no longer found."""
    live = live if live is not None else _live()
    with LOCK:
        c = db()
        try:
            held = {r['source'] for r in c.execute('SELECT DISTINCT source FROM days')}
        finally:
            c.close()
    return {sid for sid in held if is_gone(live.get(sid))}


def purge_source(sid, keep_row=True):
    """Delete Health's copy of one source's days and reset its cursor, so a reconnect reads it from the start."""
    _exec('DELETE FROM days WHERE source=?', (sid,))
    if keep_row:
        _exec('UPDATE sources SET cursor=NULL, dataset=NULL, last_pull=NULL WHERE id=?', (sid,))
    else:
        _exec('DELETE FROM sources WHERE id=?', (sid,))


def track_presence(found, rows=None):
    """After a fresh probe: stamp when each held source went off, clear the stamp when it is back (and make it read
    again from the start), and purge sources that have stayed off for GONE_PURGE_HOURS. Returns the ids that came
    back. Only ever touches sources that are off right now."""
    live = {p['id']: p for p in found}
    rows = rows if rows is not None else _source_rows()
    back = set()
    for sid, row in rows.items():
        if sid in LOCAL:          # Health's own days: never aged out
            continue
        p = live.get(sid)
        if not is_gone(p):
            if row.get('gone_since'):
                back.add(sid)
                _exec('UPDATE sources SET gone_since=NULL, cursor=NULL, last_pull=NULL WHERE id=?', (sid,))
            continue
        if not row.get('gone_since'):
            _exec('UPDATE sources SET gone_since=? WHERE id=?', (_iso(), sid))
        elif _ago(row['gone_since']) >= GONE_PURGE_HOURS * 3600:
            # installed but off: keep the row (it is still listed); uninstalled: forget it entirely
            purge_source(sid, keep_row=bool(p))
            if p:
                _exec('UPDATE sources SET gone_since=NULL WHERE id=?', (sid,))
            elif _setting('primary') == sid:
                _setting('primary', clear=True)
    return back


def pull_all(fresh_probe=True, force=False):
    if not PULL_LOCK.acquire(blocking=force):
        return {'pulled': {}, 'note': 'Already refreshing.'}
    try:
        got = {}
        found = probe_all(fresh=fresh_probe)
        back = track_presence(found)
        rows = _source_rows()
        for p in found:
            row = rows.get(p['id']) or {}
            prev = json.loads(row['status']) if row.get('status') else {}
            due = p['status'] in LIVE and (force or p['id'] in back or not row.get('last_pull')
                   or _ago(row.get('last_pull')) > PULL_MINUTES * 60
                   or prev.get('last_sync') != p.get('last_sync') or row.get('dataset') != p.get('dataset'))
            got[p['id']] = pull(p) if due else 0
            if not due:
                _store_source(p)
        return {'pulled': got}
    finally:
        PULL_LOCK.release()


def _loop():
    time.sleep(2)
    while True:
        try:
            pull_all(fresh_probe=True)
        except Exception:  # noqa: BLE001 - one bad connector reply must not stop the loop
            pass
        try:
            stale_notify_tick()
        except Exception as e:  # noqa: BLE001 - a notification problem never stops pulling
            print(f'stale-notify: round failed: {type(e).__name__}', flush=True)
        WAKE.wait(LOOP_SECONDS)
        WAKE.clear()


# ---- 0.19.1 one Notifications alert when a wearable stops sending nights ----
# Through the box's Notifications app (its `notify` tool on http://notifications:8080/mcp; wizard.md
# `uses: [notifications]`, the same contract the Tracker uses). ONE alert per stale stretch: when a connected
# source's newest night first passes DATA_STALE_HOURS. Kept in settings `stale_told` (source -> the night it told
# about); a new night clears it, so the next stretch is told once again. A failed send is retried at most hourly.

def notify_owner(title, message, priority='default'):
    """One alert through the Notifications app's `notify` tool. True only when it answered that it was sent."""
    u = urlsplit(NOTIFY_URL)
    if u.scheme != 'http' or u.username or u.password or not u.hostname:
        return False
    args = {'title': title[:120], 'message': message[:600], 'priority': priority, 'app': APP_ID}
    body = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'notify', 'arguments': args}}).encode()
    req = urllib.request.Request(NOTIFY_URL, data=body, method='POST', headers={
        'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream', 'User-Agent': f'{APP_ID}/{VERSION}'})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            raw = r.read(65536).decode('utf-8', 'replace')
    except (OSError, urllib.error.URLError, ValueError):
        return False
    m = re.search(r'\{.*\}', raw, re.S)   # plain JSON or one SSE data line
    try:
        res = (json.loads(m.group(0)).get('result') or {}) if m else {}
    except ValueError:
        return False
    return bool(res) and not res.get('isError')


def stale_notify_tick(post=None, now=None):
    """One round -> {source id: what it did}. Tells once per stale stretch per connected source."""
    post = post or notify_owner
    now = now or _now()
    try:
        told = json.loads(_setting('stale_told') or '{}')
    except ValueError:
        told = {}
    if not isinstance(told, dict):
        told = {}
    did, changed = {}, False
    for s in sources_info()['sources']:
        sid = s['id']
        if s.get('local') or not s.get('connected') or not s.get('held_days'):
            continue
        lag = data_behind(sid, s.get('name'), now=now)
        mark = told.get(sid) if isinstance(told.get(sid), dict) else {}
        if not lag['behind']:
            if mark:
                told.pop(sid, None)
                changed = True
            continue
        if mark.get('night') == lag['latest_night'] and (mark.get('sent') or now.timestamp() - float(mark.get('tried') or 0) < NOTIFY_RETRY_SECONDS):
            did[sid] = 'already told' if mark.get('sent') else 'waiting to retry'
            continue
        name = s.get('name') or sid
        sent = post(f'No new {name} data since {_short_day(lag["latest_night"])}',
                    f"No new {name} data since {_short_day(lag['latest_night'])}. Check it's charged and on your wrist.")
        told[sid] = {'night': lag['latest_night'], 'sent': bool(sent), 'tried': int(now.timestamp())}
        changed = True
        did[sid] = 'told' if sent else 'send failed'
        print(f"stale-notify: {sid} newest night {lag['latest_night']}: {did[sid]}", flush=True)
    if changed:
        _setting('stale_told', json.dumps(told))
    return did


def _source_rows():
    with LOCK:
        c = db()
        try:
            rows = {r['id']: dict(r) for r in c.execute('SELECT * FROM sources')}
            for r in c.execute('SELECT source, COUNT(*) n, MIN(date) a, MAX(date) b FROM days GROUP BY source'):
                if r['source'] in LOCAL and r['source'] not in rows:
                    rows[r['source']] = {'id': r['source'], 'name': LOCAL[r['source']]['name'], 'status': None,
                                         'last_pull': None, 'gone_since': None, 'local': True}
                if r['source'] in rows:
                    rows[r['source']].update(days=r['n'], first_date=r['a'], last_date=r['b'])
            return rows
        finally:
            c.close()


def primary_source(live=None, rows=None):
    """The main source the screen and tools use: the owner's pick, else the first connected source in KNOWN order
    (WHOOP, Oura, Fitbit, Polar, Withings, then any other), preferring one that already holds data."""
    rows = rows if rows is not None else _source_rows()
    live = live if live is not None else _live()
    chosen = _setting('primary')
    # an owner's pick that is off right now is skipped (kept saved: it is the main source again once it is back)
    if chosen and (chosen in rows or chosen in live) and not is_gone(live.get(chosen)):
        return chosen
    order = sorted(set(live) | set(rows), key=_rank)
    connected = [s for s in order if s in live and live[s]['status'] in LIVE]
    for sid in connected:
        if rows.get(sid, {}).get('days'):
            return sid
    if connected:
        return connected[0]
    with_data = [sid for sid in order if rows.get(sid, {}).get('days') and not is_gone(live.get(sid))]
    if with_data:
        return with_data[0]
    return next((s for s in order if s in live and s not in LOCAL), None)


def _state(status, installed, connected, last_sync, data_behind=False):
    """The one word the Sources sheet shows: connected, stale (connected but behind: not synced for STALE_HOURS, or
    0.19.1 its newest night is over DATA_STALE_HOURS old), not_set_up, sign_in, needs_update, error or not_installed."""
    if status == 'local':
        return 'local'
    if not installed:
        return 'not_installed'
    if status == 'needs_update':
        return 'needs_update'
    if connected:
        return 'stale' if data_behind or _ago(last_sync) > STALE_HOURS * 3600 else 'connected'
    return {'not_configured': 'not_set_up', 'disconnected': 'not_set_up', 'needs_login': 'sign_in'}.get(status, 'error')


def _short_day(iso):
    """'2026-11-19' -> 'Nov 19'."""
    d = dt.date.fromisoformat(iso)
    return f'{d:%b} {d.day}'


def _latest_night(sid):
    """(date, end) of the source's newest day that has a night in it (end: the sleep's end, aware UTC), or (None, None)."""
    with LOCK:
        c = db()
        try:
            rows = c.execute('SELECT date, data FROM days WHERE source=? ORDER BY date DESC LIMIT 7', (sid,)).fetchall()
        finally:
            c.close()
    for r in rows:
        try:
            s = json.loads(r['data']).get('sleep') or {}
        except ValueError:
            continue
        if s.get('asleep_h') is not None and s.get('end'):
            try:
                end = dt.datetime.fromisoformat(str(s['end']).replace('Z', '+00:00'))
            except ValueError:
                continue
            return r['date'], end if end.tzinfo else end.replace(tzinfo=dt.timezone.utc)
    return None, None


def data_behind(sid, name=None, now=None):
    """0.19.1: is a connected source's newest night more than DATA_STALE_HOURS old? -> {'behind', 'latest_night',
    'hours', 'reason'}. Wearable clouds keep syncing when the device sends nothing (battery out, not worn), so this
    is the only sign Health gets."""
    day, end = _latest_night(sid)
    if not day:
        return {'behind': False, 'latest_night': None, 'hours': None, 'reason': None}
    hours = ((now or _now()) - end).total_seconds() / 3600
    behind = hours > DATA_STALE_HOURS
    n = max(1, int(hours // 24))
    reason = (f"No new night from {name or sid} since {_short_day(day)}, over {n} day{'s' if n != 1 else ''} ago. "
              "It's probably out of battery or not being worn.") if behind else None
    return {'behind': behind, 'latest_night': day, 'hours': round(hours, 1), 'reason': reason}


def sources_info():
    """Every source Health knows (reachable now, or held from before) plus the connector apps it can use."""
    live = _live()
    rows = _source_rows()
    primary = primary_source(live, rows)
    out = []
    for sid in sorted(set(live) | set(rows), key=_rank):
        p, r = live.get(sid), rows.get(sid, {})
        if sid in LOCAL and not (p and r.get('days')):
            continue      # listed only while it holds days
        off = is_gone(p)
        held = r.get('days', 0)
        # an off source's days are not used: report none, and when the held copy will be purged
        gone_at = r.get('gone_since') if off else None
        purge_at = None
        if off and held and gone_at:
            try:
                purge_at = _iso(dt.datetime.fromisoformat(gone_at.replace('Z', '+00:00')) + dt.timedelta(hours=GONE_PURGE_HOURS))
            except ValueError:
                purge_at = None
        prev = json.loads(r['status']) if r.get('status') else {}
        base = p or prev or {}
        status = p['status'] if p else 'not_installed'
        if p and not p['contract_ok']:
            status = 'needs_update'
        connected = bool(p) and p['status'] in LIVE and p['contract_ok']
        scales = base.get('scales') or {}
        name = base.get('name') or r.get('name') or sid
        lag = data_behind(sid, name) if connected and held and sid not in LOCAL else {}
        out.append({'id': sid, 'name': name, 'provider': base.get('provider') or r.get('provider'),
                    'app_path': base.get('app_path') or r.get('app_path') or f'/{sid}/', 'installed': bool(p), 'status': status,
                    'state': _state(status, bool(p), connected, base.get('last_sync'), lag.get('behind')),
                    'stale_reason': lag.get('reason') or (f'{name} has not synced for over {STALE_HOURS} hours.'
                                                          if connected and sid not in LOCAL and _ago(base.get('last_sync')) > STALE_HOURS * 3600 else None),
                    'latest_night': lag.get('latest_night'),
                    'connected': connected, 'account': base.get('account'),
                    'last_sync': base.get('last_sync'), 'next_sync': base.get('next_sync') if p else None,
                    'last_pull': r.get('last_pull'), 'pull_error': r.get('pull_error'), 'error': base.get('error') if p else None,
                    'days': 0 if off else held, 'held_days': held, 'off_since': gone_at, 'purge_at': purge_at,
                    'first_date': None if off else r.get('first_date'), 'latest_date': None if off else r.get('last_date'),
                    'scales': scales, 'has_readiness': base.get('has_readiness', _has_readiness(scales)), 'primary': sid == primary,
                    'local': sid in LOCAL})
    have = {s['id']: s for s in out}
    connectors = [{'id': k['id'], 'name': k['name'], 'app_path': k['app_path'], 'blurb': k['blurb'],
                   'installed': k['id'] in live, 'connected': bool(have.get(k['id'], {}).get('connected'))} for k in KNOWN]
    return {'sources': out, 'primary': primary, 'connectors': connectors,
            'choose_primary': sum(1 for s in out if s['connected']) >= 2}


def set_primary(body):
    """Save the owner's main source (server-side, so every device follows). `auto` (or an empty id) goes back to the
    default: the first connected source in WHOOP, Oura, Fitbit, Polar, Withings order."""
    sid = str(body.get('id') or '')
    if sid in ('', 'auto'):
        _setting('primary', clear=True)
        return status_info()
    if sid not in _source_rows() and sid not in {p['id'] for p in probe_all()}:
        raise Problem(404, 'No such health source.')
    _setting('primary', sid)
    return status_info()


def forget_source(body):
    """Remove a source that is no longer installed, with Health's copy of its days."""
    sid = str(body.get('id') or '')
    if sid in LOCAL:
        raise Problem(409, 'Delete logged or imported days in Health instead.')
    if sid in {p['id'] for p in probe_all(fresh=True)}:
        raise Problem(409, 'That source is still installed. Disconnect it in its own app first.')
    _exec('DELETE FROM days WHERE source=?', (sid,))
    _exec('DELETE FROM sources WHERE id=?', (sid,))
    if _setting('primary') == sid:
        _setting('primary', clear=True)
    return status_info()


# ---------------- days logged by hand or imported (#8) ----------------

def _opt_num(v, name, lo, hi):
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    if isinstance(v, str):
        s = v.strip().replace(',', '.')
        m = re.fullmatch(r'(\d{1,2}):(\d{2})', s)          # 7:30 = 7 h 30 min (sleep)
        try:
            v = int(m[1]) + int(m[2]) / 60 if m else float(s)
        except ValueError:
            raise Problem(400, f'{name} must be a number.') from None
    if not _num(v) or not math.isfinite(v):
        raise Problem(400, f'{name} must be a number.')
    if not lo <= v <= hi:
        raise Problem(400, f'{name} must be between {lo:g} and {hi:g}.')
    return v


def _feel(v):
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    f = FEEL_ALIASES.get(re.sub(r'[\s_]+', ' ', str(v).strip().lower()).replace(' - ', '-'))
    if not f:
        raise Problem(400, 'feel must be Ready, So-so or Run down.')
    return f


def _log_date(v):
    d = _check_day(v, 'date') if v else _now().date().isoformat()
    try:
        day = dt.date.fromisoformat(d)
    except ValueError:
        raise Problem(400, 'date must be YYYY-MM-DD.') from None
    if day > _now().date() + dt.timedelta(days=1) or day.year < 1900:
        raise Problem(400, 'date must not be in the future.')
    return d


def local_day(date, sleep_h=None, feel=None, activity_min=None, weight_kg=None, note=None, how='hand', file=None):
    """One day record in the health-data day shape, built from what the owner logged. Only what he gave is set."""
    rec = {'date': date, 'updated_at': _iso(), 'entry': {'how': how}}
    if file:
        rec['entry']['file'] = str(file)[:120]
    if sleep_h is not None:
        rec['sleep'] = {'asleep_h': round(sleep_h, 2), 'state': 'scored', 'logged': True}
    if feel:
        score, band = FEEL[feel]
        rec['readiness'] = {'score': score, 'band': band, 'state': 'scored', 'felt': feel}
    if activity_min is not None:
        rec['load'] = dict(LOCAL_LOAD, value=round(activity_min))
    if weight_kg is not None:
        rec['weight_kg'] = round(weight_kg, 1)
    if note:
        rec['note'] = note
    return rec


def _parse_entry(e, how='hand', file=None):
    if not isinstance(e, dict):
        raise Problem(400, 'Expected a day object.')
    date = _log_date(e.get('date'))
    note = e.get('note')
    if note is not None and not isinstance(note, str):
        raise Problem(400, 'note must be text.')
    note = (note or '').strip()[:500] or None
    weight = _opt_num(e.get('weight_kg'), 'weight_kg', 20, 400)
    if weight is None and e.get('weight_lb') not in (None, ''):
        weight = _opt_num(e.get('weight_lb'), 'weight_lb', 44, 880) * 0.45359237
    rec = local_day(date, _opt_num(e.get('sleep_h'), 'sleep_h', 0, 24), _feel(e.get('feel')),
                    _opt_num(e.get('activity_min'), 'activity_min', 0, 1440), weight, note, how, file)
    if len(rec) <= 3:
        raise Problem(400, 'Give at least one of sleep_h, feel, activity_min, weight_kg or note.')
    return rec


def _write_local(sid, recs):
    with LOCK:
        c = db()
        try:
            with c:
                for r in recs:
                    c.execute('INSERT OR REPLACE INTO days (source, date, data, pulled_at) VALUES (?,?,?,?)',
                              (sid, r['date'], json.dumps(r, ensure_ascii=False), _iso()))
        finally:
            c.close()


def log_day(body):
    """Save (or replace) the owner's hand-logged day. Every field optional but one: sleep_h, feel
    (ready/so-so/run-down), activity_min, weight_kg (or weight_lb), note. date defaults to today (UTC)."""
    rec = _parse_entry(body)
    _write_local('health-log', [rec])
    return {'ok': True, 'day': rec, 'status': status_info()}


def logged_day(args):
    """What the owner logged by hand for one date (for the log form), or null."""
    date = _log_date(args.get('date'))
    got = _days('health-log', date, date, 1)
    return {'date': date, 'day': got[0] if got else None}


def delete_logged(body):
    """Delete one hand-logged day (`source` health-log, the default) or every imported day (`source` health-import)."""
    sid = str(body.get('source') or 'health-log')
    if sid not in LOCAL:
        raise Problem(400, 'source must be health-log or health-import.')
    if sid == 'health-log':
        date = _log_date(body.get('date'))
        _exec('DELETE FROM days WHERE source=? AND date=?', (sid, date))
    else:
        _exec('DELETE FROM days WHERE source=?', (sid,))
    return {'ok': True, 'status': status_info()}


# CSV headers Health understands (case, spaces and units in brackets ignored); the first column that matches wins.
CSV_COLS = {
    'date': ('date', 'day'),
    'sleep_h': ('sleep_h', 'sleep_hours', 'sleep', 'hours_slept', 'asleep_h', 'asleep'),
    'feel': ('feel', 'feeling', 'how_you_feel', 'how_i_feel', 'mood', 'recovery'),
    'activity_min': ('activity_min', 'activity_minutes', 'activity', 'active_minutes', 'exercise_minutes', 'exercise'),
    'weight_kg': ('weight_kg', 'weight', 'body_mass_kg'),
    'weight_lb': ('weight_lb', 'weight_lbs'),
    'note': ('note', 'notes', 'comment'),
}


def _col_key(h):
    return re.sub(r'[^a-z0-9]+', '_', re.sub(r'\(.*?\)', '', str(h).lower())).strip('_')


def import_csv(body):
    """Import a CSV of daily rows (a header row, then one row per day) as the 'Imported file' source. A date imported
    again replaces its row; other dates stay. Returns how many days were imported and the rows that were skipped."""
    import csv
    import io
    text, name = body.get('csv'), body.get('name')
    if not isinstance(text, str) or not text.strip():
        raise Problem(400, 'Send the file as text in csv.')
    text = text.lstrip('\ufeff')
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=',;\t')
    except csv.Error:
        dialect = csv.excel
    rows = list(csv.reader(io.StringIO(text), dialect))
    if not rows:
        raise Problem(400, 'The file is empty.')
    head = [_col_key(h) for h in rows[0]]
    idx = {}
    for key, names in CSV_COLS.items():
        i = next((head.index(n) for n in names if n in head), None)
        if i is not None:
            idx[key] = i
    if 'date' not in idx:
        raise Problem(400, 'The first row must name the columns, with a date column (YYYY-MM-DD).')
    if len(idx) < 2:
        raise Problem(400, 'No column Health knows: use sleep_hours, feel, activity_minutes, weight_kg or note.')
    recs, skipped = {}, []
    for n, row in enumerate(rows[1:], start=2):
        if not any(c.strip() for c in row):
            continue
        e = {k: (row[i] if i < len(row) else '') for k, i in idx.items()}
        try:
            r = _parse_entry(e, how='file', file=name)
        except Problem as err:
            skipped.append({'row': n, 'error': err.message})
            continue
        recs[r['date']] = r
    if len(recs) > 20000:
        raise Problem(413, 'That file has more than 20,000 days.')
    _write_local('health-import', list(recs.values()))
    return {'ok': True, 'imported': len(recs), 'skipped': skipped[:50], 'skipped_count': len(skipped),
            'from': min(recs) if recs else None, 'to': max(recs) if recs else None, 'status': status_info()}


# ---------------- the iPhone Health app's export (#9) ----------------
# Health > profile > Export All Health Data makes export.zip (often hundreds of MB; export.xml inside can be several
# GB). The page sends the file as it is; Health spools it to disk in DATA_DIR (never memory: the container has 128 MB
# and /tmp is RAM), then reads export.xml straight out of the zip with a streaming parser in a background thread and
# keeps only a few numbers per day. The days land in the Imported file source with the CSV import's rules: a date
# imported again replaces its row, a connected wearable wins a day it covers.
MAX_APPLE_BYTES = int(os.environ.get('HEALTH_MAX_APPLE_BYTES', str(4 * 1024 ** 3)))
MAX_APPLE_XML_BYTES = int(os.environ.get('HEALTH_MAX_APPLE_XML_BYTES', str(20 * 1024 ** 3)))
APPLE_TYPES = ('application/zip', 'application/x-zip-compressed', 'application/octet-stream')   # never a CORS-simple type
APPLE_SLEEP = 'HKCategoryTypeIdentifierSleepAnalysis'
APPLE_EXERCISE = 'HKQuantityTypeIdentifierAppleExerciseTime'
APPLE_WEIGHT = 'HKQuantityTypeIdentifierBodyMass'
APPLE_NIGHT_SHIFT = dt.timedelta(hours=6)   # sleep ending before 18:00 belongs to that day, later to the next (the night)
_APPLE = {'state': 'idle'}
_APPLE_LOCK = threading.Lock()


def _apple_time(s):
    """'2026-10-01 23:10:00 +0200' -> (aware datetime, the owner's local wall-clock time then)."""
    t = dt.datetime.strptime(s.strip(), '%Y-%m-%d %H:%M:%S %z')
    return t, t.replace(tzinfo=None)


def _apple_member(zf):
    """The export.xml inside an export.zip (its name is translated on some phones, so fall back to the largest .xml
    that is not the clinical-records export)."""
    infos = [i for i in zf.infolist() if not i.is_dir() and i.filename.lower().endswith('.xml')]
    named = [i for i in infos if i.filename.lower().rsplit('/', 1)[-1] == 'export.xml']
    rest = [i for i in infos if 'cda' not in i.filename.lower().rsplit('/', 1)[-1]
            and '/electrocardiograms/' not in i.filename.lower() and '/workout-routes/' not in i.filename.lower()]
    pick = named or sorted(rest, key=lambda i: i.file_size, reverse=True)
    if not pick:
        raise Problem(400, 'That zip has no export.xml. Pick the export.zip the Health app made.')
    return pick[0]


def parse_apple_export(f, total=None, progress=None):
    """Stream an Apple Health export.xml (a file object) into {date: {'sleep_h', 'activity_min', 'weight_kg'}}.
    Sleep is the time asleep (overlapping records from the phone and a watch counted once), on the day you woke up;
    active minutes are Apple's exercise minutes (the source with the most that day, so two devices don't add up);
    weight is the day's last body-mass reading."""
    import xml.parsers.expat
    sleep, exercise, weight = {}, {}, {}
    seen = {'root': None, 'records': 0}

    def start(name, a):
        if seen['root'] is None:
            seen['root'] = name
            if name != 'HealthData':
                raise Problem(400, 'That is not an Apple Health export.')
        if name != 'Record':
            return
        seen['records'] += 1
        kind = a.get('type')
        try:
            if kind == APPLE_SLEEP:
                if not str(a.get('value', '')).startswith('HKCategoryValueSleepAnalysisAsleep'):
                    return            # in bed / awake
                t0, _ = _apple_time(a['startDate'])
                t1, w1 = _apple_time(a['endDate'])
                if t1 > t0:
                    sleep.setdefault((w1 + APPLE_NIGHT_SHIFT).date().isoformat(), []).append((t0, t1))
            elif kind == APPLE_EXERCISE:
                v = float(a['value'])
                if a.get('unit', 'min') != 'min' or not 0 <= v <= 1440:
                    return
                _, w0 = _apple_time(a['startDate'])
                d = exercise.setdefault(w0.date().isoformat(), {})
                src = a.get('sourceName', '')
                d[src] = d.get(src, 0) + v
            elif kind == APPLE_WEIGHT:
                v, unit = float(a['value']), a.get('unit', 'kg')
                kg = v if unit == 'kg' else v * 0.45359237 if unit == 'lb' else v / 1000 if unit == 'g' else \
                    v * 6.35029318 if unit == 'st' else None
                if kg is None or not 20 <= kg <= 400:
                    return
                _, w0 = _apple_time(a['startDate'])
                day, at = w0.date().isoformat(), w0.isoformat()
                if day not in weight or at >= weight[day][0]:
                    weight[day] = (at, kg)
        except (KeyError, ValueError, TypeError):
            return                    # one odd record never stops the import

    def no_entities(*_a):
        raise Problem(400, 'That is not an Apple Health export.')   # Apple's DTD declares no entities

    p = xml.parsers.expat.ParserCreate()
    p.StartElementHandler = start
    p.EntityDeclHandler = no_entities
    done = 0
    try:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            done += len(chunk)
            if done > MAX_APPLE_XML_BYTES:
                raise Problem(413, 'That export is too big.')
            p.Parse(chunk, False)
            if progress:
                progress(done, total, seen['records'])
        p.Parse(b'', True)
    except xml.parsers.expat.ExpatError:
        raise Problem(400, 'That file is damaged or not an Apple Health export.') from None
    if seen['root'] is None:
        raise Problem(400, 'That file is empty.')
    days = {}
    for day, spans in sleep.items():
        spans.sort()
        secs, cur = 0.0, None
        for a, b in spans:                       # union of the intervals: the phone and a watch both log a night
            if cur and a <= cur[1]:
                cur[1] = max(cur[1], b)
            else:
                if cur:
                    secs += (cur[1] - cur[0]).total_seconds()
                cur = [a, b]
        if cur:
            secs += (cur[1] - cur[0]).total_seconds()
        if secs > 0:
            days.setdefault(day, {})['sleep_h'] = min(secs / 3600, 24)
    for day, by_src in exercise.items():
        days.setdefault(day, {})['activity_min'] = min(max(by_src.values()), 1440)
    for day, (_, kg) in weight.items():
        days.setdefault(day, {})['weight_kg'] = kg
    return days, seen['records']


def _apple_set(**kw):
    with _APPLE_LOCK:
        _APPLE.update(kw)


def _apple_run(path, name):
    import zipfile
    try:
        with open(path, 'rb') as raw:
            zipped = raw.read(4) == b'PK\x03\x04'
        tick = lambda done, total, n: _apple_set(read=done, total=total, records=n)
        if zipped:
            try:
                zf = zipfile.ZipFile(path)
            except zipfile.BadZipFile:
                raise Problem(400, 'That zip is damaged. Export it again from the Health app.') from None
            with zf:
                info = _apple_member(zf)
                with zf.open(info) as f:
                    days, n = parse_apple_export(f, info.file_size, tick)
        else:
            with open(path, 'rb') as f:
                days, n = parse_apple_export(f, os.path.getsize(path), tick)
        today = _now().date() + dt.timedelta(days=1)
        recs = []
        for day, v in sorted(days.items()):
            try:
                if not (1900 <= int(day[:4]) and dt.date.fromisoformat(day) <= today):
                    continue
            except ValueError:
                continue
            recs.append(local_day(day, v.get('sleep_h'), None, v.get('activity_min'), v.get('weight_kg'),
                                  None, 'file', name))
        if not recs:
            raise Problem(400, 'No sleep, exercise minutes or weight in that export.')
        _write_local('health-import', recs)
        _apple_set(state='done', finished_at=_iso(), records=n, imported=len(recs), error=None,
                   **{'from': recs[0]['date'], 'to': recs[-1]['date']},
                   counts={'sleep': sum(1 for v in days.values() if 'sleep_h' in v),
                           'activity': sum(1 for v in days.values() if 'activity_min' in v),
                           'weight': sum(1 for v in days.values() if 'weight_kg' in v)})
    except Problem as e:
        _apple_set(state='error', finished_at=_iso(), error=e.message)
    except Exception:                                    # noqa: BLE001 - never leave the job "reading" forever
        _apple_set(state='error', finished_at=_iso(), error='Health could not read that file.')
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def apple_import_info():
    """Where the Apple Health import stands: idle, receiving, reading (with read/total bytes), done or error."""
    with _APPLE_LOCK:
        out = dict(_APPLE)
    if out.get('state') == 'done':
        out['status'] = status_info()
    return out


def apple_import_start(read, size, kind, name):
    """Receive an export.zip (or its export.xml) as the raw request body, spooled to disk, then read it in the
    background. `read(n)` reads the body; returns the job (poll GET /api/import/apple-health)."""
    if kind not in APPLE_TYPES:
        raise Problem(415, 'Send the file as application/zip.')
    if not 0 < size <= MAX_APPLE_BYTES:
        raise Problem(413, 'That file is too big.' if size else 'The file is empty.')
    name = (str(name or 'export.zip').replace('/', ' ').strip() or 'export.zip')[:120]
    with _APPLE_LOCK:
        if _APPLE.get('state') in ('receiving', 'reading'):
            raise Problem(409, 'An Apple Health import is already running.')
        _APPLE.clear()
        _APPLE.update(state='receiving', name=name, started_at=_iso(), read=0, total=size)
    DATA.mkdir(parents=True, exist_ok=True)
    path = DATA / 'apple-health-import.part'
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'wb') as out:
            left = size
            while left:
                chunk = read(min(left, 1 << 20))
                if not chunk:
                    raise Problem(400, 'The upload stopped before the end.')
                out.write(chunk)
                left -= len(chunk)
    except BaseException as e:
        try:
            os.unlink(path)
        except OSError:
            pass
        _apple_set(state='error', finished_at=_iso(),
                   error=e.message if isinstance(e, Problem) else 'The upload stopped before the end.')
        raise
    _apple_set(state='reading', read=0, total=None, records=0)
    threading.Thread(target=_apple_run, args=(path, name), daemon=True).start()
    return apple_import_info()


# ---------------- reading Health's copy ----------------

def _source_arg(args):
    sid = args.get('source') or primary_source()
    if sid and not ID_RE.match(str(sid)):
        raise Problem(400, 'source must be a source id such as wizard-whoop.')
    return sid


def _view(args):
    """What a read covers: (main source, the sources in order whose days are merged). An explicit `source` reads that
    one source alone; otherwise the main source, with any metric it lacks on a day filled from the other sources."""
    live = _live()
    off = hidden_sources(live)
    if args.get('source'):
        sid = _source_arg(args)
        return sid, [] if sid in off else [sid]
    rows = _source_rows()
    sid = primary_source(live, rows)
    if not sid:
        return None, []
    others = sorted((s for s, r in rows.items() if s != sid and r.get('days') and s not in off), key=_rank)
    return sid, ([] if sid in off else [sid]) + others


def _check_day(v, name):
    if v is None or v == '':
        return None
    if not DATE_RE.match(str(v)):
        raise Problem(400, f'{name} must be YYYY-MM-DD.')
    return str(v)


def _limit(args, default=100, cap=1000):
    try:
        n = int(args.get('limit') or default)
    except (TypeError, ValueError):
        raise Problem(400, 'limit must be a number.') from None
    return max(1, min(cap, n))


def _days(sid, frm=None, to=None, limit=None, newest_first=True):
    if not sid:
        return []
    q, p = ['SELECT data FROM days WHERE source=?'], [sid]
    if frm:
        q.append('AND date>=?'); p.append(frm)
    if to:
        q.append('AND date<=?'); p.append(to)
    q.append('ORDER BY date ' + ('DESC' if newest_first else 'ASC'))
    if limit:
        q.append('LIMIT ?'); p.append(int(limit))
    with LOCK:
        c = db()
        try:
            return [json.loads(r['data']) for r in c.execute(' '.join(q), p)]
        finally:
            c.close()


def _latest_date(sid):
    rows = _days(sid, limit=1)
    return rows[0]['date'] if rows else None


# Per-day merge across sources. Each key is one metric: a section (readiness, sleep, load) counts as present when its
# main number is there; workouts when the source sent a list (an empty list means "none that day"); the rest when the
# value is a number. A metric the main source lacks is taken whole from the first other source that has it.
_SECTION = {'readiness': 'score', 'sleep': 'asleep_h', 'load': 'value'}
MERGE_KEYS = ('readiness', 'hrv_ms', 'resting_hr_bpm', 'spo2_pct', 'skin_temp_c', 'skin_temp_delta_c', 'respiratory_rate',
              'sleep', 'load', 'calories_kcal', 'energy_kj', 'avg_hr_bpm', 'max_hr_bpm', 'steps', 'workouts',
              'weight_kg', 'note')


def _present(key, v):
    if key in _SECTION:
        return isinstance(v, dict) and _num(v.get(_SECTION[key]))
    if key == 'workouts':
        return isinstance(v, list)
    if key == 'note':
        return isinstance(v, str) and bool(v.strip())
    return _num(v)


def merge_day(date, main, recs):
    """One day from the main source's record (`recs[main]`, may be missing), every metric it lacks filled from the
    other sources in `recs` (in order). Adds `source` (the main source) and `origins` (metric -> source id, only for
    metrics present) and `filled` (the metrics taken from another source)."""
    own = recs.get(main)
    out = dict(own) if own else {'date': date, 'updated_at': None}
    origins = {k: main for k in MERGE_KEYS if own and _present(k, own.get(k))}
    # A score the main source says is still coming (readiness.state pending: scored after waking) is not missing:
    # filling it from another wearable for an hour and then switching would only confuse.
    pending = bool(own) and (own.get('readiness') or {}).get('state') == 'pending'
    extras = dict(out.get('extras') or {})
    for sid, r in recs.items():
        if sid == main or not r:
            continue
        for k in MERGE_KEYS:
            if k not in origins and _present(k, r.get(k)) and not (pending and k == 'readiness'):
                out[k] = r[k]
                origins[k] = sid
        for prov, ex in (r.get('extras') or {}).items():
            extras.setdefault(prov, ex)
    if extras:
        out['extras'] = extras
    out['source'] = main
    out['origins'] = origins
    out['filled'] = sorted(k for k, s in origins.items() if s != main)
    return out


# A day's load repeats its source's scales.load; these keys come from scales.load when the record leaves them out,
# so every record can be judged on its own scale (targets often live only in the status).
_LOAD_KEYS = ('max', 'scale_max', 'targets', 'over_margin', 'unit')


def _load_scales(ids):
    """Source id -> its scales.load (from the live probe, else what Health stored from the last one)."""
    live = _live()
    rows = _source_rows()
    out = {}
    for sid in ids:
        p = live.get(sid) or (json.loads(rows[sid]['status']) if rows.get(sid, {}).get('status') else {})
        sc = (p.get('scales') or {}).get('load')
        out[sid] = sc if isinstance(sc, dict) else {}
    return out


def _with_scale(d, scales):
    ld = d.get('load')
    if not isinstance(ld, dict):
        return d
    sc = scales.get((d.get('origins') or {}).get('load') or d.get('source')) or {}
    if ld.get('label') and sc.get('label') and ld['label'] != sc['label']:
        return d        # #28: an older day on another scale (strain before active minutes) keeps its own
    extra = {k: sc[k] for k in _LOAD_KEYS if k not in ld and k in sc}
    return dict(d, load=dict(ld, **extra)) if extra else d


def _read(view, frm=None, to=None, limit=None, newest_first=True):
    """Day records for a view: the main source's day per date, with missing metrics filled from the others."""
    main, ids = view
    if not main:
        return []
    per = {sid: {d['date']: d for d in _days(sid, frm, to, limit, newest_first)} for sid in ids}
    dates = sorted(set().union(*per.values()), reverse=newest_first)
    if limit:
        dates = dates[:int(limit)]
    scales = _load_scales(ids)
    out = [_with_scale(merge_day(day, main, {sid: per[sid].get(day) for sid in ids}), scales) for day in dates]
    return [_with_naps(d) for d in out]


# ---- naps count toward the day's sleep (#59, on for everyone) ----

def _nap_hours(n):
    """(hours, whether they are time asleep): asleep time when the source sent it, else time in bed, else start to end."""
    for k in ('asleep_h', 'in_bed_h'):
        if _num(n.get(k)) and n[k] > 0:
            return n[k], k == 'asleep_h'
    a, b = _ts(n.get('start')), _ts(n.get('end'))
    return ((b - a).total_seconds() / 3600 if a and b and b > a else 0), False


def _with_naps(d):
    """Adds `naps_h`, `naps_counted`, `naps_in_bed` (some nap had no asleep time) and `total_h` (night + naps) to a
    day's sleep. `asleep_h` and everything else stay the night alone. A nap overlapping the night or an earlier nap is
    the same sleep reported twice, so it is not added again."""
    sl = d.get('sleep')
    if not isinstance(sl, dict) or not _num(sl.get('asleep_h')) or not isinstance(sl.get('naps'), list):
        return d
    taken = [(_ts(sl.get('start')), _ts(sl.get('end')))]
    hours, in_bed, count = 0, False, 0
    for n in sorted((n for n in sl['naps'] if isinstance(n, dict)), key=lambda n: str(n.get('start') or '')):
        h, asleep = _nap_hours(n)
        a, b = _ts(n.get('start')), _ts(n.get('end'))
        h = round(h * 60) / 60                # whole minutes, so the split always adds up to the total shown
        if h <= 0 or (a and b and any(x and y and a < y and x < b for x, y in taken)):
            continue
        taken.append((a, b))
        hours, in_bed, count = hours + h, in_bed or not asleep, count + 1
    if not count:
        return d
    return dict(d, sleep=dict(sl, naps_h=round(hours, 4), naps_counted=count, naps_in_bed=in_bed,
                              total_h=round(round(sl['asleep_h'] * 60) / 60 + hours, 4)))


def _slept(sl):
    """The day's sleep: night plus counted naps, else the night."""
    return sl['total_h'] if _num(sl.get('total_h')) else sl.get('asleep_h')


def _nap_word(sl):
    return 'nap' if sl.get('naps_counted') == 1 else 'naps'


def _view_latest(view):
    got = [d for d in (_latest_date(s) for s in view[1]) if d]
    return max(got) if got else None


def _default_range(args, view, span=30):
    frm, to = _check_day(args.get('from'), 'from'), _check_day(args.get('to'), 'to')
    if frm and to and frm > to:
        raise Problem(400, 'from must be on or before to.')
    if not frm and not to:
        to = _view_latest(view)
        frm = (dt.date.fromisoformat(to) - dt.timedelta(days=span - 1)).isoformat() if to else None
    return frm, to


def _meta(sid):
    s = next((x for x in sources_info()['sources'] if x['id'] == sid), None)
    return s or {'id': sid, 'name': sid, 'scales': {}, 'connected': False, 'last_sync': None, 'last_pull': None, 'status': 'unknown'}


def _labels(meta):
    sc = meta.get('scales') or {}
    return {'readiness': (sc.get('readiness') or {}).get('label') or 'Readiness',
            'sleep_score': (sc.get('sleep_score') or {}).get('label') or 'Sleep score',
            'load': (sc.get('load') or {}).get('label') or 'Load', 'load_max': (sc.get('load') or {}).get('max')}


def _hm(h):
    m = round(h * 60)
    return f'{m // 60}h {m % 60:02d}m'


# One traffic light for all three metrics, the same rules as the screen (web/words.js): green good, yellow okay,
# red needs attention; None = no data (grey).
_LIGHT = {'hi': 'green', 'md': 'yellow', 'lo': 'red'}
# WHOOP's own strain guidance per recovery band, on its 0-21 scale. Any other scale gets the same fractions of its
# scale_max (14/21 ... 18/21), unless the source sends its own targets.
_REC_TARGET = {'hi': (14, 18), 'md': (10, 14), 'lo': (0, 10)}
_BASE_MAX, _SLACK = 21, 3
_BAND_KEY = {'hi': 'high', 'md': 'medium', 'lo': 'low'}


def _clean(x):
    """14.0 -> 14, 66.66 -> 66.7: whole numbers stay whole in JSON and in words."""
    x = math.floor(float(x) * 10 + 0.5) / 10          # half up, exactly as the screen's Math.round
    return int(x) if x.is_integer() else x


def load_targets(load=None):
    """The activity target per recovery band for a day's load: {'hi': (lo, hi), 'md': ..., 'lo': ..., 'slack': n,
    'scale_max': m, 'from': 'source'|'scale'}, or None when the load has no scale to judge it by.
    No load at all (older callers) means WHOOP's 0-21 scale."""
    if load is None:
        load = {'scale_max': _BASE_MAX}
    if not isinstance(load, dict):
        return None
    smax = load.get('scale_max') if _num(load.get('scale_max')) else load.get('max')
    smax = smax if _num(smax) and smax > 0 else None
    hints = load.get('targets') if isinstance(load.get('targets'), dict) else {}
    out = {}
    for b, key in _BAND_KEY.items():
        h = hints.get(key)
        if isinstance(h, (list, tuple)) and len(h) == 2 and all(_num(x) for x in h) and h[0] <= h[1]:
            out[b] = (_clean(h[0]), _clean(h[1]))
        elif smax:
            nice = (lambda v: int(math.floor(v + 0.5))) if smax >= 50 else _clean
            out[b] = tuple(nice(x * smax / _BASE_MAX) for x in _REC_TARGET[b])
        else:
            return None
    if _num(load.get('over_margin')) and load['over_margin'] >= 0:
        slack = _clean(load['over_margin'])                 # the source's own "a bit much" margin
    elif smax:
        slack = _clean(_SLACK * smax / _BASE_MAX)
    else:
        slack = _clean(0.75 * (out['md'][1] - out['md'][0]))
    out.update(slack=slack, scale_max=_clean(smax) if smax else None, **{'from': 'source' if hints else 'scale'})
    return out


def _target_text(b, t):
    return f"under {t['lo'][1]}" if b == 'lo' else f'{t[b][0]}-{t[b][1]}'


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _rec_band(score):
    return None if not _num(score) else 'hi' if score >= 67 else 'md' if score >= 34 else 'lo'


def sleep_band(asleep_h, need_h):
    """Sleep vs need: green 85%+ ('Enough'), yellow 70-85% ('A bit short'), red under 70% ('Short'); without a need,
    by hours: 7h+, 6-7h, under 6h."""
    if not _num(asleep_h):
        return None
    pct = None
    if _num(need_h) and need_h > 0:
        pct = asleep_h / need_h
        b = 'hi' if pct >= 0.85 else 'md' if pct >= 0.70 else 'lo'
    else:
        b = 'hi' if asleep_h >= 7 else 'md' if asleep_h >= 6 else 'lo'
    return {'colour': _LIGHT[b], 'word': {'hi': 'Enough', 'md': 'A bit short', 'lo': 'Short'}[b],
            'pct_of_need': round(pct * 100) if pct is not None else None, 'by': 'need' if pct is not None else 'hours'}


def activity_match(strain, score, load=None):
    """How well a day's effort matched that day's recovery. Target from the recovery band, on the load's own scale
    (WHOOP 0-21: Ready 14-18, So-so 10-14, Run down under 10; other scales the same fractions of scale_max, or the
    source's own targets). Green inside the target (or below it on a Run down day); yellow up to the slack (3 on
    WHOOP's scale) above ('A bit much') or anywhere below ('Room to push'); red more than the slack above ('Too much
    for today'). Under-doing is never red. None when either value is missing or the load has no scale.
    `rest` marks a Run down day inside its target; `daily_goal_reached` compares with the source's own daily goal (None
    without one), so 'Right amount' is never read as a goal passed. A load marked incomplete (mark_incomplete) gets no
    verdict unless it is already settled: more effort cannot undo 'over' or a reached goal (#36)."""
    r = _rec_band(score)
    t = load_targets(load)
    goal = (load or {}).get('goal') if isinstance(load, dict) else None
    if _num(strain) and not r and _num(goal):       # a logged or imported day with no feeling: the daily goal (#9)
        v = round(strain * 10) / 10
        b, side, word = ('hi', 'in', 'Goal reached') if v >= goal else ('md', 'under', 'Room to push')
        return _open_if_incomplete({'colour': _LIGHT[b], 'word': word, 'side': side, 'strain': v, 'target': f'{goal:g}+',
                                    'target_low': goal, 'target_high': None, 'scale_max': load.get('scale_max'), 'target_from': 'goal',
                                    'rest': False, 'daily_goal_reached': v >= goal}, load, settled=side == 'in')
    if not _num(strain) or not r or not t:
        return None
    v, (lo, hi) = round(strain * 10) / 10, t[r]
    if v > hi + t['slack']:
        b, side, word = 'lo', 'over', 'Too much for today'
    elif v > hi:
        b, side, word = 'md', 'over', 'A bit much'
    elif v >= lo or r == 'lo':
        b, side, word = 'hi', 'in', 'Right amount'
    else:
        b, side, word = 'md', 'under', 'Room to push'
    return _open_if_incomplete({'colour': _LIGHT[b], 'word': word, 'side': side, 'strain': v,
                                'target': _target_text(r, t), 'target_low': lo, 'target_high': hi,
                                'scale_max': t['scale_max'], 'target_from': t['from'], 'rest': r == 'lo' and side == 'in',
                                'daily_goal_reached': v >= goal if _num(goal) else None}, load, settled=side == 'over')


def _open_if_incomplete(match, load, settled):
    incomplete = bool(isinstance(load, dict) and load.get('incomplete'))
    if incomplete and not settled:
        match.update(colour=None, word='Incomplete', side='open')
    return dict(match, incomplete=incomplete)


def mark_incomplete(days, info):
    """#36: a source that went quiet mid-day has only sent part of its newest day, so that day's load carries
    `incomplete` {source, last_sync}. Two signs: it has not synced for STALE_HOURS and its last sync was before the
    day was over (12:00 UTC the next day, when it is over in every time zone); or it syncs but its device has sent
    no night for DATA_STALE_HOURS (battery out). A logged or imported day is never incomplete."""
    srcs = {s['id']: s for s in info['sources'] if not s.get('local')}
    out = []
    for d in days:
        s = srcs.get((d.get('origins') or {}).get('load') or d.get('source'))
        if s and _present('load', d.get('load')) and d['date'] == s.get('latest_date'):
            over = dt.datetime.fromisoformat(d['date']).replace(tzinfo=dt.timezone.utc) + dt.timedelta(hours=36)
            quiet = _ago(s.get('last_sync'))
            cut_off = STALE_HOURS * 3600 < quiet < 1e12 and _now() - dt.timedelta(seconds=quiet) < over
            silent = s.get('state') == 'stale' and (s.get('latest_night') or d['date']) < d['date'] and quiet <= STALE_HOURS * 3600
            if cut_off or silent:
                d = dict(d, load=dict(d['load'], incomplete={'source': s['name'], 'last_sync': s.get('last_sync')}))
        out.append(d)
    return out


def activity_say(match, load, past=False):
    """The day's activity in one sentence an alert can send as it is (#36), or None without a verdict."""
    if not match:
        return None
    words, hi = _load_words(load, match['strain']), match['target_high']
    f = (lambda x: f'{round(x)}') if _is_min(load) else (lambda x: f'{_clean(x):g}')
    day = 'that day' if past else 'today'
    if match['side'] == 'open':
        inc = load['incomplete']
        quiet = _ago(inc.get('last_sync'))
        when = f', last synced {round(quiet / 3600)} hours ago' if STALE_HOURS * 3600 < quiet < 48 * 3600 else ''
        return (f"Incomplete: {inc['source']} has not sent the rest of {'that' if past else 'the'} day{when}. "
                f"So far {words}, target {match['target']}")
    if match['rest']:
        return f"Rest day: {words}, {'' if past else 'stay '}{match['target']}"
    if match['side'] == 'over':
        return f"{words}, {f(match['strain'] - hi)} over the limit of {hi:g} for {day}"
    if match['side'] == 'under':
        return f"{words}, {f(match['target_low'] - match['strain'])} short of the target {match['target']} for {day}"
    return f"{words}, inside the target {match['target']} for {day}"


def _lights(d):
    """The additive traffic-light fields for one day record."""
    sl, ld = d.get('sleep') or {}, d.get('load') or {}
    score = (d.get('readiness') or {}).get('score')
    rb = _rec_band(score)
    return {'recovery_colour': _LIGHT.get(rb), 'sleep_band': sleep_band(_slept(sl), sl.get('need_h')),
            'activity_match': activity_match(ld.get('value'), score, ld)}


def _scored(d):
    r = d.get('readiness') or {}
    return r.get('score') is not None and r.get('state', 'scored') == 'scored'


def _no_score_from(d, info=None):
    """The name of the source to credit in 'No score from <source>' when a day has no readiness score because none
    of the sources it came from gives one; None otherwise (a missing score is then just 'not scored yet')."""
    if _num((d.get('readiness') or {}).get('score')):
        return None
    srcs = {s['id']: s for s in (info or sources_info())['sources']}
    used = [d.get('source')] + [v for v in (d.get('origins') or {}).values() if v != d.get('source')]
    used = [u for u in dict.fromkeys(used) if u]
    if not used or any(srcs.get(u, {}).get('has_readiness', True) for u in used):
        return None
    return srcs.get(used[0], {}).get('name') or used[0]


def _with_meta(d, names):
    """The additive per-day fields: traffic lights, and the name of every source a metric came from."""
    used = sorted(set((d.get('origins') or {}).values()) | ({d['source']} if d.get('source') else set()), key=_rank)
    return dict(d, **_lights(d), source_names={s: names.get(s, s) for s in used})


_PLAIN = {'readiness': 'recovery', 'load': 'activity', 'hrv_ms': 'HRV', 'resting_hr_bpm': 'resting HR', 'spo2_pct': 'blood oxygen',
          'skin_temp_c': 'skin temp', 'skin_temp_delta_c': 'skin temp change', 'respiratory_rate': 'breathing rate',
          'calories_kcal': 'calories', 'energy_kj': 'energy', 'avg_hr_bpm': 'average HR', 'max_hr_bpm': 'max HR',
          'weight_kg': 'weight'}
_FELT_WORD = {'ready': 'ready', 'so-so': 'so-so', 'run-down': 'run down'}


def daily_summary(args=None):
    """The latest day (or the given day) in one compact shape, for the screen, the agent and other apps."""
    args = args or {}
    view = _view(args)
    sid = view[0]
    day = _check_day(args.get('day'), 'day')
    info = sources_info()
    meta = next((x for x in info['sources'] if x['id'] == sid), None) or ({'id': sid, 'name': sid, 'scales': {}} if sid else {})
    names = {s['id']: s['name'] for s in info['sources']}
    base = {'source': sid, 'source_name': meta.get('name'), 'connected': bool(meta.get('connected')),
            'last_sync': meta.get('last_sync'), 'last_pull': meta.get('last_pull'), 'labels': _labels(meta)}
    if not sid:
        return dict(base, available=False, day=day, text='No health source is connected yet. Connect one (for example WHOOP) in its own app.')
    rows = _read(view, to=day, limit=4)
    if not rows or (day and rows[0]['date'] != day):
        return dict(base, available=False, day=day, text='No health data for that day yet.' if day else 'No health data synced yet.')
    d = mark_incomplete(rows[:1], info)[0]
    d['origins'] = dict(d.get('origins') or {})
    readiness_date = d['date']
    # Readiness is scored after waking; before that the newest day has no score yet. Report the latest scored one.
    if not day and not _scored(d):
        prev = next((r for r in rows[1:] if _scored(r)), None)
        if prev:
            readiness_date = prev['date']
            keys = ['readiness', 'hrv_ms', 'resting_hr_bpm', 'spo2_pct', 'skin_temp_c', 'skin_temp_delta_c']
            if not d.get('sleep'):
                keys.append('sleep')
            for k in keys:
                d[k] = prev.get(k)
                if (prev.get('origins') or {}).get(k):
                    d['origins'][k] = prev['origins'][k]
                else:
                    d['origins'].pop(k, None)
            d['filled'] = sorted(k for k, s in d['origins'].items() if s != sid)
    lb = base['labels']
    parts = []
    rd = d.get('readiness') or {}
    nofrom = _no_score_from(d, info)
    if rd.get('felt'):
        parts.append(f"felt {_FELT_WORD.get(rd['felt'], rd['felt'])} (logged, not measured)")
    elif rd.get('score') is not None:
        parts.append(f"{lb['readiness']} {rd['score']:g}%" + (f" ({rd['band']})" if rd.get('band') else '') +
                     (f", HRV {d['hrv_ms']:g} ms" if d.get('hrv_ms') is not None else '') +
                     (f", resting HR {d['resting_hr_bpm']:g} bpm" if d.get('resting_hr_bpm') is not None else ''))
    elif nofrom:
        parts.append(f"no recovery score from {nofrom}" +
                     (f", HRV {d['hrv_ms']:g} ms" if d.get('hrv_ms') is not None else '') +
                     (f", resting HR {d['resting_hr_bpm']:g} bpm" if d.get('resting_hr_bpm') is not None else ''))
    sl = d.get('sleep') or {}
    if sl.get('asleep_h') is not None:
        extra = [f"{_hm(sl['asleep_h'])} at night + {_hm(sl['naps_h'])} {_nap_word(sl)}" if sl.get('naps_h') else '',
                 f"{lb['sleep_score'].lower()} {sl['score']:g}%" if sl.get('score') is not None else '']
        extra = ', '.join(x for x in extra if x)
        parts.append(f"slept {_hm(_slept(sl))}" + (f' ({extra})' if extra else ''))
    m = _with_meta(d, names)
    ld, am = d.get('load') or {}, m['activity_match']
    said = dict(ld, label=ld.get('label') or lb['load'])
    # 'today' only for the newest day while it can still be today somewhere (the box does not know the owner's zone)
    past = d['date'] < max(_view_latest(view), (_now().date() - dt.timedelta(days=1)).isoformat())
    act_say = activity_say(am, said, past=past)
    if ld.get('value') is not None:
        parts.append(act_say if am and (am['rest'] or am['side'] == 'open') else _load_words(said))
    if d.get('workouts'):
        parts.append(f"{len(d['workouts'])} workout" + ('s' if len(d['workouts']) != 1 else ''))
    filled = [(k, d['origins'][k]) for k in d.get('filled') or []]
    if filled:
        by = {}
        for k, s in filled:
            by.setdefault(names.get(s, s), []).append(_PLAIN.get(k, k.replace('_', ' ')))
        parts.append('; '.join(f"{', '.join(ks)} from {n}" for n, ks in by.items()))
    try:
        old = (dt.date.today() - dt.date.fromisoformat(d['date'])).days
    except ValueError:
        old = None
    return dict(base, available=True, day=d['date'], readiness_date=readiness_date, days_old=old,
                readiness=d.get('readiness'), hrv_ms=d.get('hrv_ms'), resting_hr_bpm=d.get('resting_hr_bpm'),
                spo2_pct=d.get('spo2_pct'), skin_temp_c=d.get('skin_temp_c'), skin_temp_delta_c=d.get('skin_temp_delta_c'),
                respiratory_rate=d.get('respiratory_rate'), sleep=d.get('sleep'), load=d.get('load'),
                calories_kcal=d.get('calories_kcal'), avg_hr_bpm=d.get('avg_hr_bpm'), max_hr_bpm=d.get('max_hr_bpm'),
                steps=d.get('steps'), workouts=d.get('workouts') or [], weight_kg=d.get('weight_kg'), note=d.get('note'),
                recovery_colour=m['recovery_colour'], sleep_band=m['sleep_band'], activity_match=am,
                activity_say=act_say + '.' if act_say else None, origins=d['origins'],
                filled=d.get('filled') or [], source_names=m['source_names'], no_readiness_from=nofrom,
                text=('; '.join(parts) + '.') if parts else 'Not scored yet.')


def days_list(args):
    view = _view(args)
    frm, to = _default_range(args, view)
    info = sources_info()
    names = {s['id']: s['name'] for s in info['sources']}
    return {'source': view[0], 'merged_from': view[1], 'from': frm, 'to': to,
            'days': [_with_meta(d, names) for d in mark_incomplete(_read(view, frm, to, _limit(args, 100, 400)), info)]}


# ---- every night for the owner's usual (#77, switch usual-all-history) ----
# WHOOP's own app and NOOP read the same strap, so their nights are one history; any other wearable is its own.
WHOOP_STRAP = {'whoop', 'noop'}
NIGHT_KEYS = ('resting_hr_bpm', 'hrv_ms', 'skin_temp_delta_c', 'skin_temp_c', 'respiratory_rate')


def _night(d):
    """Only the overnight readings of a merged day, and which source sent each that is not the main one's."""
    out = {k: d[k] for k in NIGHT_KEYS if _num(d.get(k))}
    breath = (d.get('sleep') or {}).get('respiratory_rate')
    if 'respiratory_rate' not in out and _num(breath):
        out['sleep'] = {'respiratory_rate': breath}
    if not out:
        return None
    origins = {k: s for k, s in d['origins'].items() if k in out and s != d['source']}
    return dict(out, date=d['date'], source=d['source'], **({'origins': origins} if origins else {}))


def every_night():
    """Every night Health holds with an overnight reading, per strap, one record per night, oldest first."""
    live, straps = _live(), {}
    for sid in _view({})[1]:
        same = {str((live.get(sid) or {}).get('provider') or '').lower(), sid.removeprefix('wizard-')} & WHOOP_STRAP
        straps.setdefault('whoop strap' if same else sid, []).append(sid)
    out = []
    for ids in straps.values():
        per = {sid: {d['date']: d for d in _days(sid)} for sid in ids}
        nights = (_night(merge_day(day, ids[0], {sid: per[sid].get(day) for sid in ids})) for day in sorted(set().union(*per.values())))
        out.append({'sources': ids, 'nights': [n for n in nights if n]})
    return {'straps': out}


# ---- Morning report section (format wizard.report-section/1, see docs/report-section.md) ----
# A morning report asks GET /api/report?date=<report day>&tz=<owner's zone> and gets one section: the Recovery and
# Sleep card for the newest scored night on or before that day, plus a Monday "Last 7 nights" look. `final` is true
# only once that night is done (see wake_info): it is the report day's night, scored, it ended at least the settle
# time ago (a night that just ended may still grow when he dozes off again), and the source has been read again since
# then. `wait` asks the report to hold its final version for this section. Read-only, box-only data, no extra pulls.
# 0.16: the settle is HEALTH_WAKE_SETTLE_MIN (30) minutes; HEALTH_REPORT_SETTLE_H still wins when set (older boxes).
WAKE_SETTLE_MIN = float(os.environ.get('HEALTH_WAKE_SETTLE_MIN', '30'))
REPORT_SETTLE_H = (float(os.environ['HEALTH_REPORT_SETTLE_H']) if os.environ.get('HEALTH_REPORT_SETTLE_H')
                   else WAKE_SETTLE_MIN / 60)
_REC_WORD = {'green': 'Ready', 'yellow': 'So-so', 'red': 'Run down'}
_REC_PHRASE = {'green': 'Recovered', 'yellow': 'Partly recovered', 'red': 'Run down'}
_SLEEP_PHRASE = {'Enough': 'enough sleep', 'A bit short': 'a bit short on sleep', 'Short': 'short on sleep'}


def _night_scored(d):
    """Last night's sleep and that morning's recovery are both in (no half-scored night)."""
    r, s = d.get('readiness') or {}, d.get('sleep') or {}
    return (r.get('score') is not None and r.get('state', 'scored') == 'scored'
            and s.get('asleep_h') is not None and bool(s.get('end')) and s.get('state', 'scored') == 'scored')


def _report_hm(hours):
    m = round(float(hours) * 60)
    return f'{m // 60}h {m % 60}m'


def _zone(name):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name or 'UTC')
    except Exception:
        return dt.timezone.utc


def _weekly_sleep_lines(report_date, days, tz):
    """Monday only: nights slept vs need, typical bedtime and wake, bedtime spread, change from the week before."""
    import statistics as st
    if dt.date.fromisoformat(report_date).weekday() != 0:
        return []
    days = sorted((d for d in days if d.get('date') and d['date'] <= report_date), key=lambda d: d['date'])

    def nights(chunk):
        return [d['sleep'] for d in chunk if (d.get('sleep') or {}).get('asleep_h') is not None
                and d['sleep'].get('start') and d['sleep'].get('end')]
    week, prev = nights(days[-7:]), nights(days[-14:-7])
    if len(week) < 4:
        return []

    def clock(ts, shift):  # minutes after `shift` o'clock so bedtimes around midnight average cleanly
        t = dt.datetime.fromisoformat(str(ts).replace('Z', '+00:00')).astimezone(tz)
        return (t.hour * 60 + t.minute - shift * 60) % 1440

    def fmt(m, shift):
        m = int(round(m + shift * 60)) % 1440
        return f'{m // 60:02d}:{m % 60:02d}'
    avg = st.mean(_slept(s) for s in week)
    needs = [s['need_h'] for s in week if s.get('need_h')]
    short = sum(1 for s in week if s.get('need_h') and _slept(s) < 0.7 * s['need_h'])
    beds = [clock(s['start'], 18) for s in week]
    wakes = [clock(s['end'], 0) for s in week]
    out = ['', "**Last 7 nights' sleep**", '']
    out.append(f'- Slept {_report_hm(avg)} a night on average' + (', naps included' if any(s.get('naps_h') for s in week) else '') + (f', needed about {_report_hm(st.mean(needs))}' if needs else '')
               + (f'; {short} of {len(week)} nights were short.' if needs else '.'))
    out.append(f'- Usually asleep around {fmt(st.median(beds), 18)} and up around {fmt(st.median(wakes), 0)};'
               f' earliest bedtime {fmt(min(beds), 18)}, latest {fmt(max(beds), 18)}.')
    if len(prev) >= 4:
        diff = round((avg - st.mean(_slept(s) for s in prev)) * 60)
        pb = st.median(clock(s['start'], 18) for s in prev)
        bdiff = round(st.median(beds) - pb)
        sleep_part = 'about the same sleep' if abs(diff) < 15 else f"{_report_hm(abs(diff) / 60)} {'more' if diff > 0 else 'less'} sleep a night"
        bed_part = 'same bedtime' if abs(bdiff) < 15 else f"bedtime {_report_hm(abs(bdiff) / 60)} {'later' if bdiff > 0 else 'earlier'}"
        out.append(f'- Versus the week before: {sleep_part}, {bed_part}.')
    return out


def _ts(v):
    try:
        t = dt.datetime.fromisoformat(str(v).replace('Z', '+00:00'))
        return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
    except (TypeError, ValueError):
        return None


def _checked_at(sid):
    """When Health last saw this source's data fresh: the older of the source's own last sync and Health's last pull."""
    row = _source_rows().get(sid) or {}
    try:
        st = json.loads(row.get('status') or '{}')
    except ValueError:
        st = {}
    times = [t for t in (_ts(st.get('last_sync')), _ts(row.get('last_pull'))) if t]
    return min(times) if len(times) == 2 else None


def _settle_h(args):
    if (args or {}).get('settle_h') not in (None, ''):
        return max(0.0, min(float(args['settle_h']), 6.0))
    return REPORT_SETTLE_H


def wake_info(args=None, now=None, days=None):
    """The owner's wake signal for a day: when last night's sleep ended (`woke_at`, straight from the source) and
    whether that night is final (`night_final`): scored (sleep + recovery), ended at least the settle time ago, and
    the source synced again after that, still showing the same end. `final_at` = woke_at + settle (earliest final)."""
    args = args or {}
    now = now or dt.datetime.now(dt.timezone.utc)
    tz = _zone(args.get('tz'))
    date = _check_day(args.get('date'), 'date') or now.astimezone(tz).date().isoformat()
    settle = _settle_h(args)
    out = {'date': date, 'woke_at': None, 'fell_asleep_at': None, 'night_scored': False, 'night_final': False,
           'final_at': None, 'settle_minutes': round(settle * 60), 'source': None, 'checked_at': None}
    if days is None:
        view = _view(args)
        if not view[0]:
            return out
        days = {d['date']: d for d in days_list({'from': date, 'to': date}).get('days') or [] if d.get('date')}
    d = days.get(date)
    sl = (d or {}).get('sleep') or {}
    woke = _ts(sl.get('end'))
    if not d or not woke:
        return out
    sid = ((d.get('origins') or {}).get('sleep')) or d.get('source')
    checked = _checked_at(sid) if sid else None
    final_at = woke + dt.timedelta(hours=settle)
    scored = _night_scored(d)
    out.update(woke_at=_iso(woke), fell_asleep_at=_iso(_ts(sl['start'])) if _ts(sl.get('start')) else None,
               night_scored=scored, final_at=_iso(final_at), source=sid, checked_at=_iso(checked) if checked else None,
               night_final=bool(scored and now >= final_at and (checked is None or checked >= final_at)))
    return out


def _activity_tile(day, days, pick):
    """0.16.3 (Miguel, 15 Nov 2026): the morning report shows the last FINISHED day's activity (the day before the
    report), judged against that day's recovery: did he hit the target. Today's activity has barely started."""
    d = days.get(day) or {}
    am = d.get('activity_match') or {}
    v = (d.get('load') or {}).get('value')
    when = '' if day == pick else 'yesterday · '
    if not am:
        return {'name': 'Activity', 'value': (f'{round(v)}' if _is_min(d.get('load')) else f'{v:.1f}') if _num(v) else '–', 'word': 'No data', 'tone': 'grey',
                'note': (when + 'no recovery score to judge it').strip(' ·') if _num(v) else (when + 'not recorded').strip(' ·')}
    s, lo, hi, tgt = am['strain'], am['target_low'], am['target_high'], am['target'].replace('-', '–')
    # #28: a minutes load reads as whole minutes ('12 min short of 22–150'), never as a strain-style decimal
    f = (lambda x: f'{round(x)} min') if _is_min(d.get('load')) else (lambda x: f'{x:.1f}')
    if am['side'] == 'under' and lo:
        note = f'{f(lo - s)} short of {tgt}'
    elif am['side'] == 'over':
        note = f'{f(s - hi)} over {tgt}'
    else:
        note = f'target {tgt}'
    return {'name': 'Activity', 'value': f(s).replace(' min', ''), 'word': am['word'], 'tone': am['colour'] or 'grey', 'note': when + note}


def report_section(args, now=None):
    """The Health section of a morning report (wizard.report-section/1)."""
    args = args or {}
    now = now or dt.datetime.now(dt.timezone.utc)
    tz = _zone(args.get('tz'))
    report_date = _check_day(args.get('date'), 'date') or now.astimezone(tz).date().isoformat()
    settle = _settle_h(args)
    base = {'id': APP_ID, 'title': 'Health', 'link': PREFIX + '/', 'order': 20, 'wait': True,
            'updated': int(now.timestamp()), 'final': False, 'lines': []}
    out = {'report': 1, 'app': APP_ID, 'date': report_date, 'sections': []}
    view = _view(args)
    if not view[0]:
        return out  # nothing connected: a quiet report, no section
    frm = (dt.date.fromisoformat(report_date) - dt.timedelta(days=29)).isoformat()
    days = {d['date']: d for d in days_list({'from': frm, 'to': report_date}).get('days') or [] if d.get('date')}
    wake = wake_info(dict(args, date=report_date), now=now, days=days)
    out['wake'] = wake   # additive (0.16): the wake signal, also on its own at GET /api/wake
    pick = next((k for k in sorted(days, reverse=True) if _night_scored(days[k])), None)
    s = daily_summary({'day': pick}) if pick else {}
    if not pick or s.get('day') != pick or not _night_scored(s):
        out['sections'].append(dict(base, lines=['_No scored night yet._'], woke_at=wake['woke_at'], night_final=False))
        return out
    rec, sl = s['readiness'], s['sleep']
    rc = s.get('recovery_colour') or 'grey'
    sb = s.get('sleep_band') or {}
    yesterday = (dt.date.fromisoformat(report_date) - dt.timedelta(days=1)).isoformat()
    if pick < yesterday:
        # 0.19.1: last night and the night before are both missing. Say so loudly instead of showing an old night's
        # numbers as if they were current (a WHOOP out of battery kept a 9-day-old night in the report unnoticed).
        name = s.get('source_name') or 'your wearable'
        gap = (dt.date.fromisoformat(report_date) - dt.date.fromisoformat(pick)).days
        since = _short_day(pick)
        warn = (f"Your {name} hasn't sent a new night in {gap} days. It's probably out of battery or not being worn.")
        old = [f"Recovery {rec['score']:.0f}%" if rec.get('score') is not None and not rec.get('felt') else '',
               f"sleep {_report_hm(_slept(sl))}" if sl.get('asleep_h') is not None else '']
        old = ', '.join(x for x in old if x)
        end = dt.date.fromisoformat(report_date)
        strip_days = [(end - dt.timedelta(days=6 - i)).isoformat() for i in range(7)]
        rows = [{'name': 'Recovery', 'tones': [(days.get(k) or {}).get('recovery_colour') for k in strip_days]},
                {'name': 'Sleep', 'tones': [((days.get(k) or {}).get('sleep_band') or {}).get('colour') for k in strip_days]}]
        card = {'kind': 'health', 'v': 1, 'day': pick, 'label': f'No new data since {since}', 'link': PREFIX + '/',
                'stale': True, 'stale_days': gap,
                'tiles': [{'name': name, 'value': f'{gap} days', 'word': 'No new data', 'tone': 'red',
                           'note': f'last night in: {since}'}],
                'line': warn, 'strip': {'days': strip_days, 'rows': rows}}
        lines = [f'_Last scored night, {since}: {old} (old, not current)._'] if old else []
        out['sections'].append(dict(base, card=card, lines=lines, final=False, stale=True, night_end=sl.get('end'),
                                    woke_at=wake['woke_at'], night_final=False, final_at=wake['final_at']))
        return out
    sleep_note = [f"{sb['pct_of_need']}% of {_report_hm(sl['need_h'])} needed" if sb.get('pct_of_need') is not None and sl.get('need_h') else '',
                  f"{_report_hm(sl['naps_h'])} of it napping" if sl.get('naps_h') else '']
    tiles = [
        {'name': 'Recovery', 'value': _REC_WORD.get(rc, '–') if rec.get('felt') else f"{rec['score']:.0f}%",
         'word': _REC_WORD.get(rc, 'No data'), 'tone': rc,
         'note': 'how you felt (logged)' if rec.get('felt') else 'from your heart overnight'},
        {'name': 'Sleep', 'value': _report_hm(_slept(sl)), 'word': sb.get('word') or 'No data', 'tone': sb.get('colour') or 'grey',
         'note': ', '.join(x for x in sleep_note if x) or None},
    ]
    show_activity = switch_on('report-yesterday-activity')
    if show_activity:
        tiles.append(_activity_tile((dt.date.fromisoformat(report_date) - dt.timedelta(days=1)).isoformat(), days, pick))
    text = str(s.get('text') or '')
    hrv = re.search(r'HRV ([\d.]+) ms', text)
    rhr = re.search(r'resting HR (\d+) bpm', text)
    heart = ', '.join(x for x in (f'HRV {hrv[1]} ms' if hrv else '', f'resting heart rate {rhr[1]} bpm' if rhr else '') if x)
    line = f"{_REC_PHRASE.get(rc, 'No recovery score')}, {_SLEEP_PHRASE.get(sb.get('word'), 'no sleep score')}." + (f' {heart[0].upper()}{heart[1:]}.' if heart else '')
    today_am = (days.get(report_date) or {}).get('activity_match') or {}
    if show_activity and pick == report_date and today_am.get('target'):   # 0.16.4: today's goal from this morning's recovery
        tl, tt = (days.get(report_date) or {}).get('load') or {}, today_am['target'].replace('-', '–')
        line += (f" Today's activity target: {tt} {str(tl.get('label') or 'active minutes').lower()}." if _is_min(tl) else
                 f" Today's activity target: {tl.get('label') or 'strain'} {tt}.")
    end = dt.date.fromisoformat(pick)
    strip_days = [(end - dt.timedelta(days=6 - i)).isoformat() for i in range(7)]
    rows = [{'name': 'Recovery', 'tones': [(days.get(k) or {}).get('recovery_colour') for k in strip_days]},
            {'name': 'Sleep', 'tones': [((days.get(k) or {}).get('sleep_band') or {}).get('colour') for k in strip_days]}]
    if show_activity:   # 0.16.3: finished days only; the report's own day is still running, so its square stays empty
        rows.append({'name': 'Activity', 'tones': [((days.get(k) or {}).get('activity_match') or {}).get('colour')
                                                   if k < report_date else None for k in strip_days]})
    # one night missing (pick is yesterday's): the night shown is named by its date, not a quiet 'Latest scored'
    label, final = ('Last night' if pick == report_date else f'Latest scored: {_short_day(pick)}'), False
    if pick == report_date:
        final = wake['night_final']
        if not final:
            label = 'Last night so far'
    card = {'kind': 'health', 'v': 1, 'day': pick, 'label': label, 'link': PREFIX + '/', 'tiles': tiles,
            'line': line, 'strip': {'days': strip_days, 'rows': rows}}
    try:
        weekly = _weekly_sleep_lines(report_date, list(days.values()), tz)
    except Exception:
        weekly = []
    out['sections'].append(dict(base, card=card, lines=weekly, final=final, night_end=sl.get('end'),
                                woke_at=wake['woke_at'], night_final=final, final_at=wake['final_at']))
    return out


def _avg(xs):
    xs = [x for x in xs if isinstance(x, (int, float))]
    return round(sum(xs) / len(xs), 1) if xs else None


METRICS = {'readiness': lambda d: (d.get('readiness') or {}).get('score'), 'hrv': lambda d: d.get('hrv_ms'),
           'rhr': lambda d: d.get('resting_hr_bpm'), 'sleep_hours': lambda d: _slept(d.get('sleep') or {}),
           'sleep_score': lambda d: (d.get('sleep') or {}).get('score'), 'load': lambda d: (d.get('load') or {}).get('value'),
           'calories': lambda d: d.get('calories_kcal')}


def trends(args):
    try:
        n = int(args.get('days') or 30)
    except (TypeError, ValueError):
        raise Problem(400, 'days must be 7, 30 or 90.') from None
    if n not in (7, 30, 90):
        raise Problem(400, 'days must be 7, 30 or 90.')
    view = _view(args)
    sid = view[0]
    meta = _meta(sid) if sid else {}
    end_s = _view_latest(view)
    end = dt.date.fromisoformat(end_s) if end_s else dt.date.today()
    frm = end - dt.timedelta(days=n - 1)
    cur = _read(view, frm.isoformat(), end.isoformat(), newest_first=False)
    prev = _read(view, (end - dt.timedelta(days=2 * n - 1)).isoformat(), (frm - dt.timedelta(days=1)).isoformat())
    # #28: one load scale per series. Old strain days and newer active-minute days never share an axis or an average:
    # the series keeps only the days on the newest day's scale (active minutes start on their first day).
    newest = next((d['load'] for d in reversed(cur) if _present('load', d.get('load'))), None)
    if newest is not None:
        keep = lambda d: dict(d, load=None) if _present('load', d.get('load')) and _is_min(d['load']) != _is_min(newest) else d
        cur, prev = [keep(d) for d in cur], [keep(d) for d in prev]
    by = {d['date']: d for d in cur}
    series = []
    for i in range(n):
        day = (frm + dt.timedelta(days=i)).isoformat()
        d = by.get(day)
        series.append({'day': day, **{k: (f(d) if d else None) for k, f in METRICS.items()},
                       'band': ((d or {}).get('readiness') or {}).get('band')})
    summary = {}
    for k, f in METRICS.items():
        a, b = _avg([f(d) for d in cur]), _avg([f(d) for d in prev])
        summary[k] = {'avg': a, 'previous_avg': b, 'change': round(a - b, 1) if a is not None and b is not None else None}
    bands = {b: sum(1 for s in series if s['band'] == b) for b in ('high', 'medium', 'low')}
    filled = sorted({k for d in cur for k in d.get('filled') or []})
    return {'source': sid, 'merged_from': view[1], 'days': n, 'from': frm.isoformat(), 'to': end.isoformat(), 'labels': _labels(meta),
            'summary': summary, 'readiness_bands': bands, 'days_with_data': len(cur), 'series': series,
            'filled_metrics': filled}


# ---- Fitness (#28): standard measures a doctor recognises, worked out from the raw wearable data ----
# Weekly active minutes against the WHO goal (a load with unit 'min' and week_goal, e.g. NOOP 0.3.0's
# moderate-equivalent MVPA minutes), VO2max as a 30-day median (a source's real VO2max first, else its estimate in
# extras.<provider>.vo2max_est), the VO2max age from the FRIEND registry's treadmill medians (Kaminsky et al. 2015,
# Mayo Clin Proc, table 3: 50th percentile per decade, by sex), and resting HR / HRV as 7-day averages and 30-day lines.
FRIEND_P50 = {'male': (48.0, 42.4, 37.8, 32.6, 28.2, 24.4), 'female': (37.6, 30.2, 26.7, 23.4, 20.0, 18.3)}
FRIEND_AGES = (25, 35, 45, 55, 65, 75)          # the middle of each decade, 20-29 ... 70-79
SEXES = {'male': 'male', 'man': 'male', 'm': 'male', 'female': 'female', 'woman': 'female', 'f': 'female', 'w': 'female'}


def _is_min(ld):
    return isinstance(ld, dict) and str(ld.get('unit') or '').strip().lower() in ('min', 'mins', 'minutes')


def _load_words(ld, v=None):
    """A load in words: '35 active minutes' for a minutes load, else '<label> 12.5 of 21' (WHOOP keeps its strain)."""
    v = ld.get('value') if v is None else v
    label = str(ld.get('label') or 'Load').lower()
    if _is_min(ld):
        return f"{round(v)} {label if 'min' in label else label + ' minutes'}"
    return f'{label} {v:g}' + (f" of {ld['max']:g}" if _num(ld.get('max')) else '')


def sex_setting(value=None, clear=False):
    """The sex whose norms the VO2max age uses ('male' or 'female'), asked once, kept on the box."""
    if clear or value is not None:
        v = SEXES.get(str(value).strip().lower()) if not clear else None
        if not clear and not v:
            raise Problem(400, "Sex must be 'male' or 'female' (which norms to compare with).")
        _setting('sex', v, clear=clear)
    return _setting('sex')


def vo2max_age(vo2, sex):
    """The age whose FRIEND median VO2max equals this one: straight lines between the decade medians, the nearest
    line carried past either end, kept within 20-90. None without a value or a sex."""
    p = FRIEND_P50.get(sex)
    if not p or not _num(vo2) or vo2 <= 0:
        return None
    i = next((k for k in range(len(p) - 1) if vo2 >= p[k + 1]), len(p) - 2)
    age = FRIEND_AGES[i] + (p[i] - vo2) * 10 / (p[i] - p[i + 1])
    return round(min(max(age, 20.0), 90.0), 1)


def _vo2_of(d):
    """One day's VO2max: (value, 'measured') from a source's real VO2max, else (value, 'estimate'), else (None, None)."""
    ex = [x for x in (d.get('extras') or {}).values() if isinstance(x, dict)]
    for v, kind in ([(d.get(k), 'measured') for k in ('vo2max_ml_kg_min', 'vo2max')] + [(x.get('vo2max'), 'measured') for x in ex]
                    + [(x.get('vo2max_est'), 'estimate') for x in ex]):
        if _num(v) and 10 <= v <= 95:
            return v, kind
    return None, None


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    return (xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2) if n else None


def week_minutes(rows, end):
    """Active minutes over the 7 days up to `end` against the source's week_goal (only days whose load is in
    minutes count); None unless the newest load is a minutes load with a week_goal."""
    loads = [d for d in rows if d['date'] <= end and _present('load', d.get('load'))]
    ld = loads[-1]['load'] if loads else None
    if not _is_min(ld) or not _num(ld.get('week_goal')) or ld['week_goal'] <= 0:
        return None
    start = (dt.date.fromisoformat(end) - dt.timedelta(days=6)).isoformat()
    vals = [d['load']['value'] for d in loads if d['date'] >= start and _is_min(d['load'])]
    total, goal = round(sum(vals)), _clean(ld['week_goal'])
    return {'minutes': total, 'goal': goal, 'from': start, 'to': end, 'days': len(vals), 'reached': total >= goal,
            'pct': round(100 * total / goal), 'method': ld.get('method'),
            'text': f'This week {total} of {goal:g} active minutes'}


def _trend(rows, end, get, name, unit):
    days = [(dt.date.fromisoformat(end) - dt.timedelta(days=29 - i)).isoformat() for i in range(30)]
    by = {d['date']: get(d) for d in rows}
    series = [{'day': k, 'value': by.get(k) if _num(by.get(k)) else None} for k in days]
    a7, a30 = _avg([s['value'] for s in series[-7:]]), _avg([s['value'] for s in series])
    return {'avg7': a7, 'avg30': a30, 'unit': unit, 'series': series,
            'text': f'{name} {round(a7)} {unit}, 7-day average' if a7 is not None else f'No {name.split(" (")[0].lower()} in the last 7 days.'}


def combined_age(pheno, vo2):
    """Biological age as the mean of PhenoAge and the VO2max age (as on bio.pieter.com), only when both exist."""
    p = pheno.get('biological_age') if pheno.get('available') else None
    v = (vo2 or {}).get('age')
    out = {'available': p is not None and v is not None, 'phenoage': p, 'vo2max_age': v,
           'method': 'the mean of PhenoAge (blood) and VO2max age (fitness)'}
    if out['available']:
        out['age'] = round((p + v) / 2, 1)
        out['text'] = f"Combined biological age {round(out['age'])}: the mean of PhenoAge {round(p)} and VO2max age {round(v)}"
    else:
        out['text'] = ('Biological age (combined) needs ' + ' and '.join(x for x, ok in (('PhenoAge from blood results', p is not None),
                       ('a VO2max age', v is not None)) if not ok) + '.')
    return out


def fitness(args=None):
    """The Fitness card: week active minutes, VO2max and its age, resting HR and HRV lines, the combined biological age."""
    view = _view(args or {})
    end = _view_latest(view)
    birth, sex = birth_date(), sex_setting()
    out = {'source': view[0], 'available': bool(end), 'to': end, 'sex': sex, 'birth_date': birth}
    if not end:
        return dict(out, text='No health data synced yet.')
    rows = _read(view, (dt.date.fromisoformat(end) - dt.timedelta(days=29)).isoformat(), end, newest_first=False)
    vals = {'measured': [], 'estimate': []}
    for d in rows:
        v, kind = _vo2_of(d)
        if kind:
            vals[kind].append(v)
    kind = 'measured' if vals['measured'] else 'estimate'
    vo2 = None
    if vals[kind]:
        med = round(_median(vals[kind]), 1)
        real = _age_at(birth, dt.date.today().isoformat()) if birth else None
        age = vo2max_age(med, sex)
        vo2 = {'value': med, 'unit': 'ml/kg/min', 'kind': kind, 'days': len(vals[kind]), 'age': age,
               'real_age': round(real, 1) if real else None, 'needs': [] if sex else ['sex'],
               'method': 'VO2max age: FRIEND registry treadmill medians by age and sex (Kaminsky 2015)',
               'note': ('An estimate from your heart rate, not a lab test.' if kind == 'estimate' else
                        'From your wearable, not a lab test.'),
               'text': f'VO2max {med:g} ml/kg/min (30-day median)' + (f', VO2max age {round(age)}' if age is not None else '')}
    out.update(week=week_minutes(rows, end), vo2max=vo2,
               resting_hr=_trend(rows, end, lambda d: d.get('resting_hr_bpm'), 'Resting heart rate', 'bpm'),
               hrv=_trend(rows, end, lambda d: d.get('hrv_ms'), 'HRV (RMSSD)', 'ms'),
               biological_age=combined_age(biological_age(), vo2))
    out['text'] = '; '.join(x for x in ((out['week'] or {}).get('text'), (vo2 or {}).get('text'), out['resting_hr']['text'],
                                        out['hrv']['text']) if x) + '.'
    return out


def set_profile(body):
    if 'sex' in body:
        sex_setting(body['sex'], clear=body['sex'] in (None, ''))
    if body.get('birth_date'):
        birth_date(body['birth_date'])
    return {'ok': True, 'fitness': fitness()}


def workouts(args):
    view = _view(args)
    frm, to = _default_range(args, view)
    out = []
    for d in _read(view, frm, to):
        for w in reversed(d.get('workouts') or []):
            out.append(dict(w, date=d['date'], source=(d.get('origins') or {}).get('workouts', d.get('source'))))
    return {'source': view[0], 'from': frm, 'to': to, 'count': len(out), 'workouts': out[:_limit(args)]}


def sleep_list(args):
    view = _view(args)
    frm, to = _default_range(args, view)
    out = [dict(d['sleep'], date=d['date'], source=(d.get('origins') or {}).get('sleep', d.get('source')))
           for d in _read(view, frm, to, _limit(args)) if d.get('sleep')]
    return {'source': view[0], 'from': frm, 'to': to, 'sleep': out}


def status_info():
    info = sources_info()
    out = {'app': APP_ID, 'version': VERSION, 'primary': info['primary'], 'sources': info['sources'],
           'connectors': info['connectors'], 'connected': any(s['connected'] for s in info['sources']),
           'choose_primary': info['choose_primary']}
    # a page feature's switch reaches the page only while it is on; #39's own Snapshot, #43/#45's four tabs, #60's
    # waiting-for-last-night banner and #72's swing bar are on for everyone now, so the page no longer needs to be
    # told about any of them.
    if switch_on('usual-all-history'):
        out['usual_all_history'] = True
    return out


# ---------------- MCP ----------------

_SRC = {'source': {'type': 'string', 'description': 'source id (default: the source Health shows, e.g. wizard-whoop)'}}
_RANGE = {'type': 'object', 'properties': dict({'from': {'type': 'string', 'description': 'YYYY-MM-DD inclusive (default: 30 days up to the latest day)'},
                                               'to': {'type': 'string', 'description': 'YYYY-MM-DD inclusive'},
                                               'limit': {'type': 'integer', 'description': 'max rows, default 100'}}, **_SRC),
          'additionalProperties': False}
RO = {'readOnlyHint': True}
TOOLS = [
    {'name': 'health_daily_summary', 'description': "The owner's latest day (or a given day) from Health: readiness/recovery score 0-100 with band (high/medium/low), HRV, resting HR, SpO2, skin temp, last night's sleep (hours, stages, score, efficiency, respiratory rate), the day's load on the source's own scale (WHOOP: strain of 21; a load with unit 'min', e.g. NOOP, is active minutes: WHO moderate-equivalent minutes, never strain), calories and workouts, plus a one-line text. Also the screen's one traffic light (green good, yellow okay, red needs attention): recovery_colour; sleep_band (colour, word Enough/A bit short/Short, pct_of_need: green 85%+, yellow 70-85%, red under 70%; judged on sleep.total_h, the night plus sleep.naps_h, when present); activity_match (colour, word Right amount/A bit much/Room to push/Too much for today, target range from that day's recovery: on WHOOP's strain Ready 14-18, So-so 10-14, Run down under 10; a minutes load uses the source's own targets, e.g. 22-150 minutes). `activity_say` is that verdict as one finished sentence: use it for any activity alert or message. 'Right amount' is not a goal reached: only `activity_match.daily_goal_reached` true means the daily goal was passed, and `rest` true means a rest day where less is right. When `activity_match.incomplete` is true the source has not sent the whole day (word Incomplete, no colour): say so, never conclude. Labels come from the source. Omit day for the latest; readiness is scored after waking, so early in the day it reports the latest scored day (readiness_date). With several wearables: `source` is the owner's main source, `origins` maps each metric to the source it came from, `filled` lists metrics taken from another source because the main one had none that day, `source_names` names them, and `no_readiness_from` names the source when it gives no recovery score at all (never invented). Activity targets scale to the source's own load scale (activity_match.scale_max).",
     'inputSchema': {'type': 'object', 'properties': dict({'day': {'type': 'string', 'description': 'YYYY-MM-DD (optional)'}}, **_SRC), 'additionalProperties': False}, 'annotations': RO},
    {'name': 'health_days', 'description': 'Day-by-day health records (readiness, HRV, resting HR, SpO2, skin temp, sleep, load, calories, workouts, extras, plus recovery_colour, sleep_band and activity_match as in health_daily_summary) between from and to, newest first. Each day is the main source record with any missing metric filled from another source: `source`, `origins` (metric -> source id), `filled`, `source_names`. Pass source=<id> to read one source alone. Use for specific dates or weeks.',
     'inputSchema': _RANGE, 'annotations': RO},
    {'name': 'health_trends', 'description': 'Averages and a day series over the last 7, 30 or 90 days for readiness, HRV, resting HR, sleep hours, sleep score, load and calories, with the change versus the previous period and the count of high/medium/low readiness days.',
     'inputSchema': {'type': 'object', 'properties': dict({'days': {'type': 'integer', 'enum': [7, 30, 90]}}, **_SRC), 'additionalProperties': False}, 'annotations': RO},
    {'name': 'health_sleep', 'description': 'Main sleeps by date range, newest first: start/end, hours asleep and in bed, light/deep/REM, score, efficiency, respiratory rate, sleep need, naps. `asleep_h` stays the night alone and `total_h` is the night plus `naps_h`.',
     'inputSchema': _RANGE, 'annotations': RO},
    {'name': 'health_workouts', 'description': 'Workouts by date range, newest first: sport, start/end, minutes, load on the source scale, average and max HR, calories, distance, minutes per heart-rate zone 0-5.',
     'inputSchema': _RANGE, 'annotations': RO},
    {'name': 'health_status', 'description': "Which health sources Health reads (WHOOP, Oura, Fitbit, Polar, Withings or any other connector), whether each is connected (`state`: connected, stale, not_set_up, sign_in, needs_update, not_installed), which one is the main source (`primary`; the owner picks it in the Sources sheet when two or more are connected), whether it gives a recovery score (`has_readiness`), how fresh its data is (source last_sync, Health last_pull, latest day) and which connector apps exist. If nothing is connected, send the owner the connector app link it lists (e.g. [WHOOP](/wizard-whoop/)); setup happens only on that app's screen, never in chat.",
     'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False}, 'annotations': RO},
    {'name': 'health_wake', 'description': "When the owner woke up: the end of last night's main sleep for a day (default today in tz), straight from the wearable (`woke_at`, UTC ISO; `fell_asleep_at`), whether that night is scored (`night_scored`) and final (`night_final`: scored, ended at least `settle_minutes` ago and the source synced again since, so it will not grow). `final_at` = earliest time it can be final. woke_at is null until the source has that night. Use for 'when did I wake up', or to wait for the owner to be up.",
     'inputSchema': {'type': 'object', 'properties': {'date': {'type': 'string', 'description': 'YYYY-MM-DD (default today)'},
                                                      'tz': {'type': 'string', 'description': "IANA zone for 'today' (default UTC), e.g. Asia/Bangkok"}},
                     'additionalProperties': False}, 'annotations': RO},
]
# 0.17 (#8): the agent may add a logged day. A write tool: it reaches an agent only when the owner
# ticked Health for it (the gateway's tick list).
LOG_TOOL = {'name': 'health_log_day', 'description': "Log one day by hand in Health (for days no wearable covers, or with no wearable at all): date (YYYY-MM-DD, default today), sleep_h (hours asleep), feel (ready, so-so or run-down: how the owner feels, which stands in for recovery), activity_min (active minutes), weight_kg, note. Give at least one. It replaces what was logged for that date and fills the same squares and cards as wearable data, marked 'Logged by hand'; a connected wearable still wins any metric it has that day. Only when the owner asked.",
            'inputSchema': {'type': 'object', 'properties': {'date': {'type': 'string', 'description': 'YYYY-MM-DD (default today)'},
                                                             'sleep_h': {'type': 'number'}, 'feel': {'type': 'string', 'enum': ['ready', 'so-so', 'run-down']},
                                                             'activity_min': {'type': 'number'}, 'weight_kg': {'type': 'number'},
                                                             'note': {'type': 'string'}}, 'additionalProperties': False},
            'annotations': {'readOnlyHint': False, 'destructiveHint': False}}


FITNESS_TOOL = {'name': 'health_fitness', 'description': "The owner's standard fitness measures, worked out on the box from the wearable's raw data (never a proprietary score): `week` active minutes over the last 7 days against the WHO goal of 150 (when the source counts active minutes), `vo2max` (ml/kg/min, 30-day median; kind measured or estimate, e.g. the Uth heart-rate estimate) with its `age` (VO2max age from the FRIEND registry medians by age and sex; needs the owner's sex), `resting_hr` and `hrv` (RMSSD) as 7-day and 30-day averages with a 30-day series, and `biological_age`: the mean of PhenoAge (blood) and VO2max age, only when both exist. Say it is an estimate, not a lab test.",
                'inputSchema': {'type': 'object', 'properties': dict(_SRC), 'additionalProperties': False}, 'annotations': RO}


def tools():
    return TOOLS + [LOG_TOOL, FITNESS_TOOL] + BLOOD_TOOLS


def call(name, a):
    if name == 'health_daily_summary':
        return daily_summary(a)
    if name == 'health_days':
        return days_list(a)
    if name == 'health_trends':
        return trends(a)
    if name == 'health_sleep':
        return sleep_list(a)
    if name == 'health_workouts':
        return workouts(a)
    if name == 'health_status':
        return status_info()
    if name == 'health_wake':
        return wake_info(a)
    if name == 'health_fitness':
        return fitness(a)
    if name == 'health_log_day':
        out = log_day(a)
        return {'ok': True, 'day': out['day']}
    if name in {t['name'] for t in BLOOD_TOOLS}:
        return blood_call(name, a)
    raise KeyError(name)


def rpc(msg):
    if not isinstance(msg, dict):
        return {'jsonrpc': '2.0', 'id': None, 'error': {'code': -32600, 'message': 'Expected a JSON-RPC object.'}}
    m, i, p = msg.get('method'), msg.get('id'), msg.get('params') or {}
    if 'id' not in msg:
        return None
    try:
        if m == 'initialize':
            r = {'protocolVersion': '2025-06-18', 'capabilities': {'tools': {}}, 'serverInfo': {'name': APP_ID, 'version': VERSION}}
        elif m == 'tools/list':
            r = {'tools': tools()}
        elif m == 'tools/call':
            try:
                v = call(p.get('name'), p.get('arguments') or {})
            except KeyError:
                return {'jsonrpc': '2.0', 'id': i, 'error': {'code': -32602, 'message': 'Unknown tool.'}}
            img = v.pop('_image', None) if isinstance(v, dict) else None
            r = {'content': [{'type': 'text', 'text': json.dumps(v, ensure_ascii=False)}], 'structuredContent': v, 'isError': False}
            if img:      # a lab report photo for the agent to read (health_blood_report)
                r['content'].append({'type': 'image', 'data': img['data'], 'mimeType': img['mimeType']})
        elif m == 'ping':
            r = {}
        else:
            return {'jsonrpc': '2.0', 'id': i, 'error': {'code': -32601, 'message': 'Unknown method.'}}
    except Problem as e:
        r = {'content': [{'type': 'text', 'text': e.message}], 'isError': True}
    except (ValueError, TypeError, AttributeError):
        r = {'content': [{'type': 'text', 'text': 'Invalid arguments.'}], 'isError': True}
    return {'jsonrpc': '2.0', 'id': i, 'result': r}


# ---------------- blood results (#22) ----------------
# Lab results the owner drops in (a PDF, a photo or pasted report text) or types, stored on the box in one unit per
# marker so history lines up across labs and countries. Biological age is Levine's PhenoAge (Levine et al. 2018,
# Aging 10(4):573) from nine markers and real age. Health has no model of its own: a PDF's text layer and pasted text
# are read here; a photo or a scanned PDF waits for the agent (health_blood_report / health_blood_add). Every read row
# lands as "to check" and counts only once the owner saved it.

MAX_BLOOD_BYTES = int(os.environ.get('HEALTH_MAX_BLOOD_BYTES', str(15 * 1024 * 1024)))
BLOOD_TYPES = {'application/pdf': 'pdf', 'image/jpeg': 'jpg', 'image/png': 'png', 'image/webp': 'webp',
               'image/heic': 'heic', 'image/heif': 'heif', 'image/gif': 'gif'}
BLOOD_ID_RE = re.compile(r'^[a-f0-9]{16}$')

# id: name, gloss, canonical unit, {unit: factor to canonical}, (green lo, green hi), (yellow lo, yellow hi), aliases.
# A value inside green is green, inside yellow (the wider band) yellow, else red. None = open-ended.
_U = lambda **k: k
BLOOD_MARKERS = {
    'albumin': ('Albumin', 'protein made by the liver', 'g/L', _U(**{'g/l': 1, 'g/dl': 10}), (35, 50), (32, 55),
                ('serum albumin', 'albumin, serum', 'albumin')),
    'creatinine': ('Creatinine', 'how well the kidneys filter', 'µmol/L', _U(**{'umol/l': 1, 'mg/dl': 88.42, 'mmol/l': 1000}),
                   (60, 110), (50, 130), ('creatinine, serum', 'serum creatinine', 'creatinine')),
    'glucose': ('Fasting glucose', 'blood sugar after fasting', 'mmol/L', _U(**{'mmol/l': 1, 'mg/dl': 1 / 18.016}),
                (3.9, 5.5), (3.5, 6.9), ('fasting plasma glucose', 'fasting glucose', 'glucose, fasting', 'glucose fasting',
                                         'glucose, serum', 'glucose')),
    'crp': ('CRP', 'inflammation marker', 'mg/L', _U(**{'mg/l': 1, 'mg/dl': 10, 'ug/ml': 1, 'nmol/l': 1 / 9.524}),
            (None, 1), (None, 3), ('hs-crp', 'hscrp', 'hs crp', 'high sensitivity crp', 'c-reactive protein, cardiac',
                                   'c-reactive protein', 'c reactive protein', 'crp')),
    'lymph_pct': ('Lymphocytes', 'share of white cells that fight viruses', '%', _U(**{'%': 1}), (20, 40), (15, 45),
                  ('lymphocytes %', 'lymphocyte %', 'lymphocytes percent', 'lymphocyte percent', 'lymph %', 'lymphs',
                   'lymphocytes', 'lymphocyte', 'lymph')),
    'mcv': ('MCV', 'average red cell size', 'fL', _U(**{'fl': 1, 'um3': 1}), (80, 100), (76, 104),
            ('mean corpuscular volume', 'mean cell volume', 'mcv')),
    'rdw': ('RDW', 'how much red cells vary in size', '%', _U(**{'%': 1}), (11.5, 14.5), (11, 16),
            ('red cell distribution width', 'red cell dist width', 'rdw-cv', 'rdw cv', 'rdw')),
    'alp': ('ALP', 'liver and bone enzyme', 'U/L', _U(**{'u/l': 1, 'iu/l': 1, 'ukat/l': 60}), (40, 130), (30, 150),
            ('alkaline phosphatase', 'alk phos', 'alk. phosphatase', 'alp')),
    'wbc': ('White blood cells', 'cells that fight infection', '10³/µL', _U(**{'10^3/ul': 1, '10^9/l': 1, '/ul': 0.001}),
            (4, 10), (3.5, 11), ('white blood cell count', 'white blood cells', 'white cell count', 'leukocytes', 'leucocytes', 'wbc')),
    'hba1c': ('HbA1c', 'average blood sugar over 3 months', '%', _U(**{'%': 1}), (None, 5.6), (None, 6.4),
              ('hemoglobin a1c', 'haemoglobin a1c', 'glycated hemoglobin', 'glycated haemoglobin', 'hba1c', 'a1c')),
    'ldl': ('LDL cholesterol', 'the cholesterol that builds up in arteries', 'mmol/L', _U(**{'mmol/l': 1, 'mg/dl': 1 / 38.67}),
            (None, 3.0), (None, 4.1), ('ldl cholesterol', 'ldl-cholesterol', 'ldl-c', 'ldl')),
    'apob': ('ApoB', 'particles that carry cholesterol', 'mg/dL', _U(**{'mg/dl': 1, 'g/l': 100}), (None, 90), (None, 120),
             ('apolipoprotein b', 'apo b', 'apob')),
    'vitd': ('Vitamin D', 'bones, muscles and immunity', 'ng/mL', _U(**{'ng/ml': 1, 'nmol/l': 1 / 2.496, 'ug/l': 1}), (30, 80), (20, 100),
             ('vitamin d, 25-hydroxy', '25-hydroxy vitamin d', '25-oh vitamin d', '25(oh)d', 'vitamin d 25-oh', 'vitamin d3', 'vitamin d')),
    'tsh': ('TSH', 'thyroid signal', 'mIU/L', _U(**{'miu/l': 1, 'uiu/ml': 1, 'mu/l': 1}), (0.4, 4.0), (0.3, 5.0),
            ('thyroid stimulating hormone', 'tsh')),
}
_UNIT_LABEL = {'g/l': 'g/L', 'g/dl': 'g/dL', 'umol/l': 'µmol/L', 'mg/dl': 'mg/dL', 'mmol/l': 'mmol/L', 'mg/l': 'mg/L',
               'ug/ml': 'µg/mL', 'nmol/l': 'nmol/L', 'fl': 'fL', 'um3': 'µm³', 'u/l': 'U/L', 'iu/l': 'IU/L', 'ukat/l': 'µkat/L',
               '10^3/ul': '10³/µL', '10^9/l': '10⁹/L', '/ul': '/µL (per mm³)', 'ng/ml': 'ng/mL', 'ug/l': 'µg/L',
               'miu/l': 'mIU/L', 'uiu/ml': 'µIU/mL', 'mu/l': 'mU/L'}
PHENO_MARKERS = ('albumin', 'creatinine', 'glucose', 'crp', 'lymph_pct', 'mcv', 'rdw', 'alp', 'wbc')
# What a value can plausibly be in the canonical unit (to pick a unit when a row has none).
_PLAUSIBLE = {'albumin': (15, 70), 'creatinine': (20, 1500), 'glucose': (1.5, 40), 'crp': (0, 300), 'lymph_pct': (1, 95),
              'mcv': (50, 140), 'rdw': (8, 35), 'alp': (5, 2000), 'wbc': (0.3, 200), 'hba1c': (3, 20), 'ldl': (0.2, 15),
              'apob': (10, 400), 'vitd': (2, 200), 'tsh': (0.001, 200)}
LAB_LIST = {
    'core': ['CBC with differential (complete blood count)', 'Comprehensive metabolic panel (CMP)', 'hs-CRP'],
    'fast': 'Fast about 8 hours before (water is fine).',
    'optional': ['HbA1c', 'Lipid panel or ApoB', 'Vitamin D', 'TSH'],
    'why': 'These three standard orders cover the nine markers biological age needs; any lab understands them.',
}


def _unit_key(u):
    u = (u or '').strip().lower().replace('³', '^3').replace('µ', 'u').replace('μ', 'u').replace(' ', '').replace('×', 'x')
    u = re.sub(r'^x', '', u)
    u = re.sub(r'10\*|10e|10\^', '10^', u)
    u = u.replace('cells/', '/').replace('/cumm', '/ul').replace('/mm3', '/ul').replace('/mm^3', '/ul').replace('/µl', '/ul')
    u = {'k/ul': '10^3/ul', 'thou/ul': '10^3/ul', 'thousand/ul': '10^3/ul', 'x10^3/ul': '10^3/ul', '10^3/mm3': '10^3/ul', '10^9/l': '10^9/l',
         'g/l': 'g/l', 'iu/l': 'iu/l', 'ui/l': 'iu/l', 'mu/l': 'mu/l', 'mlu/l': 'miu/l', 'uu/ml': 'uiu/ml', 'mciu/ml': 'uiu/ml',
         'umol/l': 'umol/l', 'mcmol/l': 'umol/l', 'mcg/ml': 'ug/ml', 'mcg/l': 'ug/l', 'gm/dl': 'g/dl', 'percent': '%'}.get(u, u)
    return u


def blood_convert(marker, value, unit):
    """(value in the marker's own unit, unit used) or Problem. A missing or unknown unit is picked by plausibility."""
    m = BLOOD_MARKERS.get(marker)
    if not m:
        raise Problem(400, f'Unknown marker {marker!r}. Known: {", ".join(BLOOD_MARKERS)}.')
    try:
        v = float(str(value).replace(',', '.'))
    except (TypeError, ValueError):
        raise Problem(400, f'{m[0]}: the value must be a number.') from None
    if not math.isfinite(v) or v < 0:
        raise Problem(400, f'{m[0]}: the value must be a number of 0 or more.')
    units, lo_hi = m[3], _PLAUSIBLE[marker]
    key = _unit_key(unit)
    if marker == 'hba1c' and key == 'mmol/mol':
        return round(v * 0.0915 + 2.15, 2), 'mmol/mol'
    if key in units and lo_hi[0] <= v * units[key] <= lo_hi[1]:
        return round(v * units[key], 4), key
    # no unit, or one Health does not know: the first unit that gives a plausible value (canonical first)
    for k, f in units.items():
        if lo_hi[0] <= v * f <= lo_hi[1]:
            return round(v * f, 4), k
    if key in units:
        return round(v * units[key], 4), key
    raise Problem(400, f'{m[0]}: Health does not know the unit {unit!r}; use {m[2]}.')


def blood_colour(marker, v):
    if v is None:
        return 'grey'
    g, y = BLOOD_MARKERS[marker][4], BLOOD_MARKERS[marker][5]
    inside = lambda r: (r[0] is None or v >= r[0]) and (r[1] is None or v <= r[1])
    return 'green' if inside(g) else 'yellow' if inside(y) else 'red'


def _range_text(marker):
    lo, hi = BLOOD_MARKERS[marker][4]
    u = BLOOD_MARKERS[marker][2]
    return f'under {hi:g} {u}' if lo is None else f'{lo:g}–{hi:g} {u}'


def _blood_db():
    c = db()
    c.executescript('''
      CREATE TABLE IF NOT EXISTS blood (id INTEGER PRIMARY KEY AUTOINCREMENT, marker TEXT NOT NULL, date TEXT NOT NULL,
        value REAL NOT NULL, raw TEXT, status TEXT NOT NULL, report TEXT, how TEXT, added_at TEXT);
      CREATE TABLE IF NOT EXISTS blood_reports (id TEXT PRIMARY KEY, name TEXT, kind TEXT, size INTEGER, added_at TEXT,
        state TEXT, rows INTEGER);
    ''')
    return c


def birth_date(value=None, clear=False):
    if clear or value is not None:
        if not clear:
            if not isinstance(value, str) or not DATE_RE.match(value):
                raise Problem(400, 'Birth date must be YYYY-MM-DD.')
            d = dt.date.fromisoformat(value)
            if not dt.date(1900, 1, 1) <= d <= dt.date.today():
                raise Problem(400, 'That birth date is not possible.')
        _setting('birth_date', value, clear=clear)
    return _setting('birth_date')


def _age_at(birth, on):
    b, d = dt.date.fromisoformat(birth), dt.date.fromisoformat(on)
    return (d - b).days / 365.2425


def phenoage(vals, age):
    """Levine PhenoAge. vals in Health's units (albumin g/L, creatinine µmol/L, glucose mmol/L, CRP mg/L, lymphocytes %,
    MCV fL, RDW %, ALP U/L, WBC 10^3/µL)."""
    crp = max(vals['crp'], 0.01) / 10          # the model takes ln(CRP in mg/dL)
    xb = (-19.907 - 0.0336 * vals['albumin'] + 0.0095 * vals['creatinine'] + 0.1953 * vals['glucose']
          + 0.0954 * math.log(crp) - 0.0120 * vals['lymph_pct'] + 0.0268 * vals['mcv'] + 0.3306 * vals['rdw']
          + 0.00188 * vals['alp'] + 0.0554 * vals['wbc'] + 0.0804 * age)
    g = 0.0076927
    mort = 1 - math.exp(-math.exp(xb) * (math.exp(120 * g) - 1) / g)
    mort = min(max(mort, 1e-12), 1 - 1e-12)
    return 141.50225 + math.log(-0.00553 * math.log(1 - mort)) / 0.090165


def _saved_rows(c):
    return [dict(r) for r in c.execute("SELECT * FROM blood WHERE status='saved' ORDER BY date, id")]


def biological_age(rows=None):
    if rows is None:
        c = _blood_db()
        try:
            rows = _saved_rows(c)
        finally:
            c.close()
    birth = birth_date()
    latest = {}
    for r in rows:      # date order: the last one wins
        latest[r['marker']] = r
    have = [m for m in PHENO_MARKERS if m in latest]
    missing = [m for m in PHENO_MARKERS if m not in latest]
    out = {'available': False, 'birth_date': birth, 'needs': [], 'missing': [{'id': m, 'name': BLOOD_MARKERS[m][0]} for m in missing],
           'method': 'Levine PhenoAge (2018) from albumin, creatinine, fasting glucose, CRP, lymphocyte %, MCV, RDW, ALP and white blood cells'}
    if not birth:
        out['needs'].append('birth_date')
    if missing:
        out['needs'].append('markers')
    if out['needs']:
        names = [x['name'] for x in out['missing']]
        out['text'] = ('Add your birth date to see your biological age.' if not missing else
                       'Biological age needs ' + (', '.join(names[:-1]) + ' and ' + names[-1] if len(names) > 1 else names[0]) +
                       '.' + ('' if birth else ' And your birth date.'))
        return out
    date = max(latest[m]['date'] for m in have)
    oldest = min(latest[m]['date'] for m in have)
    real = _age_at(birth, date)
    if real < 18:
        out['text'] = 'Biological age is only worked out for adults.'
        return out
    bio = phenoage({m: latest[m]['value'] for m in PHENO_MARKERS}, real)
    diff = bio - real
    out.update(available=True, biological_age=round(bio, 1), real_age=round(real, 1), difference=round(diff, 1),
               date=date, from_date=oldest,
               text=f'Biological age {round(bio)} · real age {round(real)} ('
                    + ('the same' if abs(diff) < 0.5 else f'{abs(diff):.1f} years {"younger" if diff < 0 else "older"}') + ')')
    return out


def blood_info():
    c = _blood_db()
    try:
        saved = _saved_rows(c)
        check = [dict(r) for r in c.execute("SELECT * FROM blood WHERE status='check' ORDER BY id")]
        reports = [dict(r) for r in c.execute('SELECT * FROM blood_reports ORDER BY added_at DESC LIMIT 20')]
    finally:
        c.close()
    markers = []
    for mid, m in BLOOD_MARKERS.items():
        hist = [{'id': r['id'], 'date': r['date'], 'value': r['value'], 'colour': blood_colour(mid, r['value']), 'raw': r['raw']}
                for r in saved if r['marker'] == mid]
        last = hist[-1] if hist else None
        markers.append({'id': mid, 'name': m[0], 'gloss': m[1], 'unit': m[2], 'core': mid in PHENO_MARKERS,
                        'usual': _range_text(mid), 'latest': last, 'colour': last['colour'] if last else 'grey', 'history': hist})
    for r in check:
        r['name'], r['unit'] = BLOOD_MARKERS[r['marker']][0], BLOOD_MARKERS[r['marker']][2]
    birth = birth_date()
    bio = biological_age(saved)
    return {'markers': markers, 'biological_age': bio, 'combined_age': combined_age(bio, fitness().get('vo2max')), 'birth_date': birth,
            'to_check': check, 'reports': reports, 'lab_list': LAB_LIST, 'has_results': bool(saved),
            'units': {k: [{'id': u, 'label': _UNIT_LABEL.get(u, u)} for u in v[3]] for k, v in BLOOD_MARKERS.items()}}


def _row_in(r, how='hand'):
    if not isinstance(r, dict):
        raise Problem(400, 'Each result is an object with marker, value, unit and date.')
    marker = str(r.get('marker') or '').strip().lower()
    marker = _MARKER_BY_NAME.get(marker, marker)
    value, used = blood_convert(marker, r.get('value'), r.get('unit'))
    lo, hi = _PLAUSIBLE[marker]
    if not lo * 0.2 <= value <= hi * 3:
        raise Problem(400, f'{BLOOD_MARKERS[marker][0]}: {r.get("value")} {r.get("unit") or ""} is not a possible value; check the number and unit.')
    date = r.get('date') or dt.date.today().isoformat()
    if not isinstance(date, str) or not DATE_RE.match(date):
        raise Problem(400, 'Date must be YYYY-MM-DD.')
    if date > dt.date.today().isoformat():
        raise Problem(400, 'The test date is in the future.')
    raw = f'{r.get("value")} {r.get("unit") or ""}'.strip()[:60]
    return {'marker': marker, 'date': date, 'value': value, 'raw': raw, 'how': how}


def blood_add(body, status='saved', how='hand'):
    """Rows straight in (the owner typed them: saved) or as rows to check (read from a report or by the agent)."""
    rows = body.get('rows')
    if rows is None and 'marker' in body:
        rows = [body]
    if not isinstance(rows, list) or not rows or len(rows) > 100:
        raise Problem(400, 'Give one to 100 results (rows: marker, value, unit, date).')
    report = body.get('report')
    if report is not None and not (isinstance(report, str) and BLOOD_ID_RE.match(report)):
        raise Problem(400, 'Unknown report.')
    clean = [_row_in(r, how) for r in rows]
    now = _iso()
    with LOCK:
        c = _blood_db()
        try:
            with c:
                for r in clean:
                    if status == 'saved':      # one value per marker and test date: a new one replaces it
                        c.execute("DELETE FROM blood WHERE status='saved' AND marker=? AND date=?", (r['marker'], r['date']))
                    c.execute('INSERT INTO blood (marker, date, value, raw, status, report, how, added_at) VALUES (?,?,?,?,?,?,?,?)',
                              (r['marker'], r['date'], r['value'], r['raw'], status, report, how, now))
                if report:
                    c.execute("UPDATE blood_reports SET state='read', rows=COALESCE(rows,0)+? WHERE id=?", (len(clean), report))
        finally:
            c.close()
    return {'ok': True, 'added': len(clean), 'status': status, 'blood': blood_info()}


def blood_check(body):
    """The owner's answer to the rows to check: `save` (edited rows with their ids) become results, `drop` ids go."""
    save, drop = body.get('save') or [], body.get('drop') or []
    if not isinstance(save, list) or not isinstance(drop, list):
        raise Problem(400, 'save and drop are lists.')
    clean = []
    for r in save:
        if not isinstance(r, dict) or not isinstance(r.get('id'), int):
            raise Problem(400, 'Each saved row needs its id.')
        clean.append((r['id'], _row_in(r, r.get('how') or 'report')))
    with LOCK:
        c = _blood_db()
        try:
            with c:
                for i, r in clean:
                    old = c.execute("SELECT how, report FROM blood WHERE id=? AND status='check'", (i,)).fetchone()
                    if not old:
                        raise Problem(404, 'That row is gone; open Blood again.')
                    c.execute("DELETE FROM blood WHERE status='saved' AND marker=? AND date=?", (r['marker'], r['date']))
                    c.execute("UPDATE blood SET marker=?, date=?, value=?, raw=?, status='saved', added_at=? WHERE id=?",
                              (r['marker'], r['date'], r['value'], r['raw'], _iso(), i))
                for i in drop:
                    if isinstance(i, int):
                        c.execute("DELETE FROM blood WHERE id=? AND status='check'", (i,))
        finally:
            c.close()
    return {'ok': True, 'saved': len(clean), 'blood': blood_info()}


def blood_delete(body):
    with LOCK:
        c = _blood_db()
        try:
            with c:
                if isinstance(body.get('id'), int):
                    n = c.execute('DELETE FROM blood WHERE id=?', (body['id'],)).rowcount
                elif isinstance(body.get('report'), str) and BLOOD_ID_RE.match(body['report']):
                    c.execute("DELETE FROM blood WHERE report=? AND status='check'", (body['report'],))
                    n = c.execute('DELETE FROM blood_reports WHERE id=?', (body['report'],)).rowcount
                    for p in (DATA / 'blood').glob(body['report'] + '.*'):
                        p.unlink()
                else:
                    raise Problem(400, 'Give id (a result) or report.')
        finally:
            c.close()
    if not n:
        raise Problem(404, 'Already gone.')
    return {'ok': True, 'blood': blood_info()}


def set_birth(body):
    birth_date(body.get('birth_date'), clear=body.get('birth_date') in (None, ''))
    return {'ok': True, 'blood': blood_info()}


# ---- reading a report: text (pasted or a PDF's text layer) ----
_MARKER_BY_NAME = {}
_ALIASES = []
for _mid, _m in BLOOD_MARKERS.items():
    _MARKER_BY_NAME[_m[0].lower()] = _mid
    for _a in _m[6]:
        _ALIASES.append((_a, _mid))
        _MARKER_BY_NAME.setdefault(_a, _mid)
_ALIASES.sort(key=lambda x: -len(x[0]))
_ALIAS_RE = re.compile(r'(?<![a-z0-9])(' + '|'.join(re.escape(a) for a, _ in _ALIASES) + r')(?![a-z0-9])', re.I)
_NUM_RE = re.compile(r'(?<![\d.])([<>≤≥]=?\s*)?(\d+(?:[.,]\d+)?)(?![\d])(?!\s*-\s*\d)(?!-)')
_UNIT_RE = re.compile(r'\s*((?:x\s*)?10\s*[\^*e]?\s*[39³]\s*/\s*[uµμ]?l|k/[uµμ]l|thousand/[uµμ]l|thou/[uµμ]l|cells/[uµμ]l|/[uµμ]l|/mm3|/cumm|'
                      r'mg/dl|mg/l|g/dl|g/l|mmol/mol|mmol/l|[uµμ]mol/l|mcmol/l|nmol/l|ng/ml|[uµμ]g/l|mcg/l|[uµμ]g/ml|'
                      r'[uµμ]iu/ml|miu/l|mu/l|iu/l|u/l|[uµμ]kat/l|fl|%)', re.I)
_EXCLUDE = re.compile(r'microalbumin|albumin\s*/\s*globulin|a/g ratio|creatine kinase|urine|absolute|abs\b|#|lymphocytes?\s*\(abs|'
                      r'rdw-sd|rdw sd|non-hdl|hdl|\bratio\b|estimated|egfr|vldl', re.I)
_MONTHS = {m: i + 1 for i, m in enumerate(['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'])}
_DATE_PATS = [
    (re.compile(r'\b(20\d\d|19\d\d)-(\d{1,2})-(\d{1,2})\b'), lambda g: (g[0], g[1], g[2])),
    (re.compile(r'\b(\d{1,2})/(\d{1,2})/(20\d\d|19\d\d)\b'), lambda g: (g[2], g[0], g[1]) if int(g[0]) <= 12 else (g[2], g[1], g[0])),
    (re.compile(r'\b(\d{1,2})\.(\d{1,2})\.(20\d\d|19\d\d)\b'), lambda g: (g[2], g[1], g[0])),
    (re.compile(r'\b(\d{1,2})\s+([A-Za-z]{3})[a-z]*\.?,?\s+(20\d\d|19\d\d)\b'), lambda g: (g[2], _MONTHS.get(g[1].lower()), g[0])),
    (re.compile(r'\b([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2}),?\s+(20\d\d|19\d\d)\b'), lambda g: (g[2], _MONTHS.get(g[0].lower()), g[1])),
]
_DATE_HINT = re.compile(r'collect|drawn|specimen|sample|test date|date of test|taken|received|reported|date', re.I)


def _dates_in(line):
    out = []
    for pat, order in _DATE_PATS:
        for m in pat.finditer(line):
            try:
                y, mo, d = order(m.groups())
                out.append(dt.date(int(y), int(mo), int(d)).isoformat())
            except (TypeError, ValueError):
                pass
    return [d for d in out if d <= dt.date.today().isoformat()]


def report_date(text):
    lines = text.splitlines()
    for hint in (re.compile(r'collect|drawn|specimen|sample|test date|date of test|taken', re.I), _DATE_HINT):
        for i, line in enumerate(lines):
            if hint.search(line) and not re.search(r'birth|dob|d\.o\.b', line, re.I):
                ds = _dates_in(line) or (_dates_in(lines[i + 1]) if i + 1 < len(lines) else [])
                if ds:
                    return ds[0]
    for line in lines:
        if not re.search(r'birth|dob|d\.o\.b', line, re.I):
            ds = _dates_in(line)
            if ds:
                return ds[0]
    return None


def parse_report_text(text):
    """Rows {marker, value, unit, date} found in lab report text; one per marker (the first)."""
    date = report_date(text) or dt.date.today().isoformat()
    rows, seen = [], set()
    for line in text.splitlines():
        line = line.replace('\u00a0', ' ').strip()
        m = _ALIAS_RE.search(line)
        if not m or _EXCLUDE.search(line):
            continue
        mid = _MARKER_BY_NAME[m.group(1).lower()]
        if mid in seen:
            continue
        rest = line[m.end():]
        n = _NUM_RE.search(rest)
        if not n:
            continue
        value = float(n.group(2).replace(',', '.'))
        um = _UNIT_RE.match(rest[n.end():])
        unit = um.group(1) if um else ''
        if not unit:      # a unit column before the value ("Albumin  g/dL  4.5") or after a flag ("4.5 H g/dL")
            um2 = _UNIT_RE.search(rest[n.end():n.end() + 12]) or _UNIT_RE.search(rest[:n.start()])
            unit = um2.group(1) if um2 else ''
        if mid == 'lymph_pct' and unit and unit != '%':
            continue      # the absolute lymphocyte count, not the share
        if mid == 'lymph_pct' and not unit and not 5 <= value <= 80:
            continue
        try:
            blood_convert(mid, value, unit)
        except Problem:
            continue
        seen.add(mid)
        rows.append({'marker': mid, 'name': BLOOD_MARKERS[mid][0], 'value': value, 'unit': unit, 'date': date})
    return rows


# ---- reading a report: a PDF's text layer (stdlib only; scanned PDFs have none) ----
_PDF_STREAM = re.compile(rb'<<(.*?)>>\s*stream\r?\n', re.S)


def _pdf_streams(data):
    """(dict bytes, decoded bytes) for every stream."""
    out = []
    for m in _PDF_STREAM.finditer(data):
        d, start = m.group(1), m.end()
        end = data.find(b'endstream', start)
        if end < 0:
            continue
        raw = data[start:end].rstrip(b'\r\n')
        if b'FlateDecode' in d:
            try:
                raw = zlib.decompressobj().decompress(raw)
            except zlib.error:
                continue
        elif b'/Filter' in d:
            continue
        out.append((d, raw))
    return out


def _cmap(raw):
    """A ToUnicode CMap: code bytes (hex) -> text."""
    t = raw.decode('latin-1', 'replace')
    m = {}
    u = lambda h: bytes.fromhex(h).decode('utf-16-be', 'replace') if len(h) % 4 == 0 else chr(int(h, 16))
    for block in re.findall(r'beginbfchar(.*?)endbfchar', t, re.S):
        for a, b in re.findall(r'<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>', block):
            m[a.upper()] = u(b)
    for block in re.findall(r'beginbfrange(.*?)endbfrange', t, re.S):
        for a, b, c in re.findall(r'<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*(<[0-9A-Fa-f]+>|\[[^\]]*\])', block):
            lo, hi, w = int(a, 16), int(b, 16), len(a)
            if hi - lo > 5000:
                continue
            if c.startswith('['):
                for i, h in enumerate(re.findall(r'<([0-9A-Fa-f]+)>', c)):
                    m[format(lo + i, f'0{w}X')] = u(h)
            else:
                base = int(c[1:-1], 16)
                for i in range(hi - lo + 1):
                    m[format(lo + i, f'0{w}X')] = chr(base + i) if base + i < 0x110000 else ''
    return m


_PDF_TOK = re.compile(rb'\((?:\\.|[^\\)])*\)|<[0-9A-Fa-f\s]*>|\[|\]|/[^\s/\[\]()<>]+|-?\d*\.?\d+|[A-Za-z\'"*]+', re.S)


def _pdf_literal(tok):
    s, out, i = tok[1:-1], bytearray(), 0
    esc = {b'n': 10, b'r': 13, b't': 9, b'b': 8, b'f': 12, b'(': 40, b')': 41, b'\\': 92}
    while i < len(s):
        ch = s[i:i + 1]
        if ch == b'\\' and i + 1 < len(s):
            nx = s[i + 1:i + 2]
            if nx in esc:
                out.append(esc[nx]); i += 2; continue
            oc = re.match(rb'[0-7]{1,3}', s[i + 1:i + 4])
            if oc:
                out.append(int(oc.group(), 8) & 255); i += 1 + len(oc.group()); continue
            i += 2; continue
        out += ch; i += 1
    return bytes(out)


def pdf_text(data):
    """The text layer of a PDF, one line per text line, as well as stdlib can: Flate streams, simple and
    ToUnicode-mapped (Identity-H) fonts. Empty for a scanned PDF."""
    if not data.startswith(b'%PDF'):
        return ''
    objs = {int(m.group(1)): m.start() for m in re.finditer(rb'(\d+)\s+0\s+obj\b', data)}
    streams = _pdf_streams(data)
    # font object -> its ToUnicode map; font resource name -> font object
    by_obj = {}
    for num, pos in objs.items():
        head = data[pos:pos + 2000]
        tu = re.search(rb'/ToUnicode\s+(\d+)\s+0\s+R', head.split(b'endobj')[0])
        if tu and int(tu.group(1)) in objs:
            s = _pdf_streams(data[objs[int(tu.group(1))]:objs[int(tu.group(1))] + 400000])
            if s:
                by_obj[num] = _cmap(s[0][1])
    names = {}
    for fd in re.findall(rb'/Font\s*<<(.*?)>>', data, re.S):
        for n, o in re.findall(rb'/([^\s/<>]+)\s+(\d+)\s+0\s+R', fd):
            names[n.decode('latin-1')] = int(o)
    for d, raw in streams:
        if b'/Font' in d or b'/XRef' in d:
            continue
        for fd in re.findall(rb'/Font\s*<<(.*?)>>', raw, re.S):
            for n, o in re.findall(rb'/([^\s/<>]+)\s+(\d+)\s+0\s+R', fd):
                names[n.decode('latin-1')] = int(o)
    lines = []
    for d, raw in streams:
        if b'BT' not in raw or (b'Tj' not in raw and b'TJ' not in raw):
            continue
        font, cur, arr, stack, last_y = None, [], None, [], None

        def text_of(tok):
            if tok.startswith(b'('):
                b = _pdf_literal(tok)
                cm = by_obj.get(names.get(font))
                if cm and any(len(k) == 4 for k in cm):
                    h = b.hex().upper()
                    return ''.join(cm.get(h[i:i + 4], '') for i in range(0, len(h), 4))
                if cm:
                    return ''.join(cm.get(format(x, '02X'), chr(x)) for x in b)
                return b.decode('latin-1')
            h = re.sub(rb'\s', b'', tok[1:-1]).decode().upper()
            cm = by_obj.get(names.get(font))
            if cm:
                w = 4 if any(len(k) == 4 for k in cm) else 2
                return ''.join(cm.get(h[i:i + w], '') for i in range(0, len(h), w))
            try:
                return bytes.fromhex(h).decode('latin-1')
            except ValueError:
                return ''

        def newline():
            if cur and ''.join(cur).strip():
                lines.append(''.join(cur))
            cur.clear()

        for tok in _PDF_TOK.findall(raw):
            if tok == b'[':
                arr = []
            elif tok == b']':
                stack.append(arr if arr is not None else [])
                arr = None
            elif arr is not None:
                arr.append(tok)
            elif tok in (b'Tj', b"'", b'"'):
                if tok != b'Tj':
                    newline()
                if stack and isinstance(stack[-1], bytes):
                    cur.append(text_of(stack[-1]))
                stack = []
            elif tok == b'TJ':
                for t in (stack[-1] if stack and isinstance(stack[-1], list) else []):
                    if t[:1] in (b'(', b'<'):
                        cur.append(text_of(t))
                    else:
                        try:
                            if float(t) < -180:
                                cur.append(' ')
                        except ValueError:
                            pass
                stack = []
            elif tok == b'Tf':
                if len(stack) >= 2 and isinstance(stack[-2], bytes) and stack[-2].startswith(b'/'):
                    font = stack[-2][1:].decode('latin-1')
                stack = []
            elif tok in (b'Td', b'TD', b'Tm'):
                try:
                    y = float(stack[-1])
                    x = float(stack[-2])
                except (IndexError, ValueError, TypeError):
                    y = x = None
                if tok == b'Tm':
                    if last_y is None or y is None or abs(y - last_y) > 1:
                        newline()
                    elif cur:
                        cur.append(' ')
                    last_y = y
                elif y is not None and abs(y) > 1:
                    newline()
                stack = []      # a same-line Td is a glyph nudge (kerning); words carry their own spaces
            elif tok in (b'T*', b'ET'):
                if tok == b'T*':
                    newline()
                stack = []
            elif tok == b'BT':
                stack = []
            elif re.match(rb'^[A-Za-z]', tok) and not tok.startswith(b'/'):
                stack = []
            else:
                stack.append(tok)
        newline()
    return '\n'.join(re.sub(r'[ \t]+', ' ', l).strip() for l in lines)


def _report_path(rid):
    for p in (DATA / 'blood').glob(rid + '.*'):
        return p
    return None


def blood_upload(read, size, kind, name):
    """A lab report as it is (PDF or photo): kept on the box; a PDF's text is read now, a photo waits for the agent."""
    ext = BLOOD_TYPES.get(kind)
    if not ext:
        raise Problem(415, 'Send a PDF or a photo (JPEG, PNG, HEIC or WebP).')
    if not 0 < size <= MAX_BLOOD_BYTES:
        raise Problem(413, f'That file is too big ({MAX_BLOOD_BYTES // (1024 * 1024)} MB at most).')
    data = read(size)
    if len(data) != size:
        raise Problem(400, 'The file did not arrive whole; try again.')
    rid = os.urandom(8).hex()
    folder = DATA / 'blood'
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    path = folder / f'{rid}.{ext}'
    path.write_bytes(data)
    os.chmod(path, 0o600)
    rows = []
    if ext == 'pdf':
        try:
            rows = parse_report_text(pdf_text(data))
        except Exception:      # a PDF Health cannot read is the agent's job, never an error for the owner
            rows = []
    clean_name = re.sub(r'[\x00-\x1f/\\]', '', name or '')[:120] or f'report.{ext}'
    state = 'read' if rows else 'needs_reading'
    with LOCK:
        c = _blood_db()
        try:
            with c:
                c.execute('INSERT INTO blood_reports (id, name, kind, size, added_at, state, rows) VALUES (?,?,?,?,?,?,0)',
                          (rid, clean_name, ext, size, _iso(), state))
        finally:
            c.close()
    if rows:
        blood_add({'rows': rows, 'report': rid}, status='check', how='report')
    return {'ok': True, 'report': rid, 'found': len(rows), 'needs_reading': not rows, 'blood': blood_info()}


def blood_text(body):
    """Pasted report text: read here, the rows land as rows to check."""
    text = body.get('text')
    if not isinstance(text, str) or not text.strip():
        raise Problem(400, 'Paste the report text.')
    rows = parse_report_text(text[:200000])
    if rows:
        blood_add({'rows': rows}, status='check', how='text')
    return {'ok': True, 'found': len(rows), 'blood': blood_info()}


def blood_report_for_agent(a):
    """One report for the agent to read (the newest waiting one by default): a PDF's text, or the photo itself."""
    c = _blood_db()
    try:
        rid = a.get('report')
        r = (c.execute('SELECT * FROM blood_reports WHERE id=?', (rid,)).fetchone() if rid else
             c.execute("SELECT * FROM blood_reports ORDER BY state='needs_reading' DESC, added_at DESC LIMIT 1").fetchone())
    finally:
        c.close()
    if not r:
        return {'report': None, 'text': 'No lab report in Health yet. The owner drops one in the Blood card.'}
    r = dict(r)
    p = _report_path(r['id'])
    out = {'report': r, 'markers': {k: {'name': v[0], 'unit': v[2], 'units': list(v[3])} for k, v in BLOOD_MARKERS.items()},
           'next': 'Read marker name, value, unit and the test (collection) date, then call health_blood_add with report '
                   'set to this id. The owner checks the rows in Health before they count.'}
    if not p:
        out['text'] = 'The file is gone.'
    elif r['kind'] == 'pdf':
        out['pdf_text'] = pdf_text(p.read_bytes())[:60000] or None
        if not out['pdf_text']:
            out['text'] = 'This PDF has no text layer (a scan). Ask the owner for a photo of the page instead.'
    elif p.stat().st_size <= 5 * 1024 * 1024 and r['kind'] in ('jpg', 'png', 'webp', 'gif'):
        import base64
        out['_image'] = {'data': base64.b64encode(p.read_bytes()).decode(), 'mimeType': 'image/' + ('jpeg' if r['kind'] == 'jpg' else r['kind'])}
    else:
        out['text'] = f'The photo is {r["kind"]}; ask the owner for a JPEG or PNG (5 MB at most) to read it.'
    return out


BLOOD_TOOLS = [
    {'name': 'health_blood_results', 'description': "The owner's blood test results in Health: every marker (albumin, creatinine, fasting glucose, CRP, lymphocyte %, MCV, RDW, ALP, white blood cells, plus HbA1c, LDL, ApoB, vitamin D, TSH) with a one-line plain explanation, its unit, the usual healthy range, the latest value and colour (green usual range, yellow borderline, red outside, grey no data) and its history by test date; rows still waiting for the owner to check (`to_check`), the reports dropped in, the biological age and `lab_list` (what to ask the lab for). Plain wording only, never a diagnosis.",
     'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False}, 'annotations': RO},
    {'name': 'health_biological_age', 'description': "The owner's biological age (Levine PhenoAge) from their latest blood results and real age: biological_age, real_age, difference (negative = younger) and text like 'Biological age 33 · real age 40 (7.0 years younger)'. `combined` adds the VO2max age and their mean (only when both exist). When markers or the birth date are missing it names them (`missing`, `needs`) instead of guessing; then suggest `lab_list` from health_blood_lab_list.",
     'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False}, 'annotations': RO},
    {'name': 'health_blood_lab_list', 'description': "What blood test to ask any lab for: the three standard orders that cover biological age (CBC with differential, comprehensive metabolic panel, hs-CRP), fasting about 8 hours, and the optional extras (HbA1c, lipid panel or ApoB, vitamin D, TSH). Use for 'what blood test should I get'.",
     'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False}, 'annotations': RO},
    {'name': 'health_blood_report', 'description': "A lab report the owner dropped into Health, for you to read: by default the newest one still waiting to be read (or pass report=<id>). Returns the PDF's text (`pdf_text`) or the photo itself as an image, plus the markers Health knows and their units. Read every marker's value, unit and the collection date, then call health_blood_add with report=<id>.",
     'inputSchema': {'type': 'object', 'properties': {'report': {'type': 'string', 'description': 'report id (default: the newest waiting one)'}}, 'additionalProperties': False}, 'annotations': RO},
    {'name': 'health_blood_add', 'description': "Add blood test results you read from a lab report (or the owner told you): rows of {marker, value, unit, date}. marker is a Health id (albumin, creatinine, glucose, crp, lymph_pct, mcv, rdw, alp, wbc, hba1c, ldl, apob, vitd, tsh) or its name; unit as printed on the report (Health converts g/dL, mg/dL, mmol/L, µmol/L, /mm3 and so on); date is the test date YYYY-MM-DD. They land as rows to check: tell the owner to open Health's Blood card and tap Save. Only when the owner asked.",
     'inputSchema': {'type': 'object', 'properties': {'rows': {'type': 'array', 'items': {'type': 'object', 'properties': {
         'marker': {'type': 'string'}, 'value': {'type': 'number'}, 'unit': {'type': 'string'}, 'date': {'type': 'string'}},
         'required': ['marker', 'value'], 'additionalProperties': False}},
         'report': {'type': 'string', 'description': 'the report id from health_blood_report, when read from one'}},
         'required': ['rows'], 'additionalProperties': False},
     'annotations': {'readOnlyHint': False, 'destructiveHint': False}},
]


def blood_call(name, a):
    if name == 'health_blood_results':
        return blood_info()
    if name == 'health_biological_age':
        out = biological_age()
        return dict(out, combined=combined_age(out, fitness().get('vo2max')))
    if name == 'health_blood_lab_list':
        return LAB_LIST
    if name == 'health_blood_report':
        return blood_report_for_agent(a)
    if name == 'health_blood_add':
        out = blood_add(a, status='check', how='agent')
        return {'ok': True, 'added': out['added'], 'to_check': len(out['blood']['to_check']),
                'next': 'The owner checks these in Health (Blood) and taps Save before they count.'}
    raise KeyError(name)


# ---------------- HTTP ----------------

def _csv(name):
    return {x.strip().lower() for x in os.environ.get(name, '').split(',') if x.strip()}


FORWARDED = ('tailscale-user-login', 'x-forwarded-for', 'forwarded', 'x-real-ip', 'cf-connecting-ip')
_LOOPBACK = {f'127.0.0.1:{PORT}', f'localhost:{PORT}', f'{APP_ID}:{PORT}'}
TRUSTED_HOSTS = _csv('WIZARD_TRUSTED_HOSTS') | _LOOPBACK
TRUSTED_ORIGINS = _csv('WIZARD_TRUSTED_ORIGINS') | {'http://' + h for h in _LOOPBACK}
TRUSTED_NAMES = {h.split(':')[0] for h in TRUSTED_HOSTS}   # a bare trusted host name is trusted on every shell port
CSP = ("default-src 'self'; script-src 'self'; connect-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
       "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'self'")


def _host_ok(host):
    host = (host or '').lower()
    return host in TRUSTED_HOSTS or host.split(':')[0] in TRUSTED_NAMES


class Handler(BaseHTTPRequestHandler):
    def refused(self, write=False):
        host = (self.headers.get('Host') or '').lower()
        if not _host_ok(host):
            self.send(403, {'error': 'Unknown host.'}); return True
        origin = (self.headers.get('Origin') or '').lower()
        if origin and origin not in TRUSTED_ORIGINS and urlsplit(origin).netloc != host and not (origin == 'null' and self.page_file()):
            self.send(403, {'error': 'Cross-origin request refused.'}); return True
        if write and not origin and (self.headers.get('Sec-Fetch-Site') or '') == 'cross-site':
            self.send(403, {'error': 'Cross-origin request refused.'}); return True
        return False

    def page_file(self):
        """A GET/HEAD of one of the page's own script/style/icon files. Wizard's sealed app windows (browser boundary,
        wizard-os#133) load them from an opaque origin, and Chromium names it `Origin: null` even on a plain script or
        stylesheet load; they hold no data, so that may load them. The page, the API and writes keep the rule."""
        name = self.route()[1:]
        return self.command in ('GET', 'HEAD') and '/' not in name and Path(name).suffix in ('.js', '.css', '.svg')

    def send(self, code, body=None, kind='application/json'):
        b = body if isinstance(body, bytes) else b'' if body is None else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(b)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', CSP)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(b)

    def route(self):
        p = urlsplit(self.path).path
        return '/' if p == PREFIX else p[len(PREFIX):] if p.startswith(PREFIX + '/') else p

    def body(self, cap=65536):
        if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
            raise Problem(415, 'Use application/json.')
        size = int(self.headers.get('Content-Length', '0') or 0)
        if not 0 <= size <= cap:
            raise Problem(413, 'Request too large.')
        try:
            d = json.loads(self.rfile.read(size) or b'{}')
        except ValueError:
            raise Problem(400, 'Invalid JSON.') from None
        if not isinstance(d, dict):
            raise Problem(400, 'Expected a JSON object.')
        return d

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if self.refused():
            return
        path = self.route()
        query = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
        try:
            if path in ('/healthz', '/api/health'):
                info = sources_info()
                return self.send(200, {'ok': True, 'app': APP_ID, 'version': VERSION, 'primary': info['primary'],
                                       'sources': [{'id': s['id'], 'status': s['status'], 'last_pull': s['last_pull']} for s in info['sources']]})
            if path in ('/api/status', '/api/sources'):
                return self.send(200, status_info())
            if path in ('/api/summary', '/api/today'):
                return self.send(200, daily_summary(query))
            if path == '/api/days':
                return self.send(200, days_list(query))
            if path == '/api/nights' and switch_on('usual-all-history'):
                return self.send(200, every_night())
            if path == '/api/report':
                return self.send(200, report_section(query))
            if path == '/api/wake':
                return self.send(200, wake_info(query))
            if path == '/api/trends':
                return self.send(200, trends(query))
            if path == '/api/fitness':
                return self.send(200, fitness(query))
            if path == '/api/workouts':
                return self.send(200, workouts(query))
            if path == '/api/sleep':
                return self.send(200, sleep_list(query))
            if path == '/api/log':
                return self.send(200, logged_day(query))
            if path == '/api/import/apple-health':
                return self.send(200, apple_import_info())
            if path == '/api/blood':
                return self.send(200, blood_info())
            if path == '/api/blood/file':
                rid = query.get('report', '')
                p = _report_path(rid) if BLOOD_ID_RE.match(rid) else None
                if not p:
                    raise Problem(404, 'Not found.')
                kind = next((k for k, e in BLOOD_TYPES.items() if e == p.suffix[1:]), 'application/octet-stream')
                return self.send(200, p.read_bytes(), kind)
            if path == '/openapi.json':
                return self.send(200, (ROOT / 'openapi.json').read_bytes())
            name = 'index.html' if path == '/' else path[1:]
            kind = STATIC.get(Path(name).suffix)
            if kind and '/' not in name and not name.startswith('.') and (ROOT / 'web' / name).is_file():
                return self.send(200, (ROOT / 'web' / name).read_bytes(), kind)
            self.send(405 if path == '/mcp' else 404, {'error': 'Use POST /mcp.' if path == '/mcp' else 'Not found.'})
        except Problem as e:
            self.send(e.code, {'error': e.message})
        except (ValueError, TypeError):
            self.send(400, {'error': 'Invalid query.'})

    def do_POST(self):
        if self.refused(write=True):
            return
        path = self.route()
        try:
            if path == '/mcp':
                if any(self.headers.get(h) for h in FORWARDED):
                    return self.send(403, {'error': 'MCP is box-only.'})
                out = rpc(self.body())
                return self.send(202 if out is None else 200, out)
            if path == '/api/import':
                return self.send(200, import_csv(self.body(MAX_IMPORT_BYTES)))
            if path == '/api/import/apple-health':
                size = int(self.headers.get('Content-Length', '0') or 0)
                kind = (self.headers.get('Content-Type') or '').split(';')[0].strip().lower()
                name = parse_qs(urlsplit(self.path).query).get('name', [''])[0]
                try:
                    return self.send(202, apple_import_start(self.rfile.read, size, kind, name))
                except Problem:
                    self.close_connection = True      # the unread body must not be taken for the next request
                    raise
            if path == '/api/blood/upload':
                size = int(self.headers.get('Content-Length', '0') or 0)
                kind = (self.headers.get('Content-Type') or '').split(';')[0].strip().lower()
                name = parse_qs(urlsplit(self.path).query).get('name', [''])[0]
                try:
                    return self.send(200, blood_upload(self.rfile.read, size, kind, name))
                except Problem:
                    self.close_connection = True
                    raise
            b = self.body(MAX_IMPORT_BYTES if path == '/api/blood/text' else 65536)
            if path == '/api/blood':
                return self.send(200, blood_add(b))
            if path == '/api/blood/check':
                return self.send(200, blood_check(b))
            if path == '/api/blood/text':
                return self.send(200, blood_text(b))
            if path == '/api/blood/delete':
                return self.send(200, blood_delete(b))
            if path == '/api/blood/birth':
                return self.send(200, set_birth(b))
            if path == '/api/fitness/profile':
                return self.send(200, set_profile(b))
            if path == '/api/log':
                return self.send(200, log_day(b))
            if path == '/api/log/delete':
                return self.send(200, delete_logged(b))
            if path == '/api/refresh':
                pull_all(fresh_probe=True, force=True)
                return self.send(200, status_info())
            if path == '/api/primary':
                return self.send(200, set_primary(b))
            if path == '/api/forget':
                return self.send(200, forget_source(b))
            self.send(404, {'error': 'Not found.'})
        except Problem as e:
            self.send(e.code, {'error': e.message})
        except (ValueError, TypeError):
            self.send(400, {'error': 'Invalid request.'})

    def log_message(self, *a):
        pass


def main():
    secure_files()
    try:
        forget_retired_switches()
    except OSError:
        pass
    threading.Thread(target=_loop, daemon=True).start()
    ThreadingHTTPServer((os.environ.get('BIND', '0.0.0.0'), int(PORT)), Handler).serve_forever()

# ---- wizard.app-switches/1 ------------------------------------------------------------------------------------------
# Owner feature switches for the Tracker's Try it (wizard-os docs/APP_SWITCHES.md). Shared block: the same text ships in
# every Wizard app (template: wizard-app-manager templates/hello-wizard). Every new feature ships behind a switch, off by
# default: append it to SWITCHES with the issue it delivers, e.g.
#   {'id': 'compact-header', 'name': 'Compact top bar', 'description': '...', 'default': False,
#    'issues': ['humanitylabs-org/<repo>#20']}
# and gate the feature on switch_on('compact-header'). State lives on the box (DATA_DIR/switches.json), so the app's
# page, the Tracker (through the App Manager) and the agent see one state. GET/POST /api/switches, owner only: the
# box's Tailscale Serve owner login with X-Wizard-Switch: 1; never a bearer, agent grant or box-local host.
import json as _sw_json
import os as _sw_os
import re as _sw_re
import threading as _sw_threading
from pathlib import Path as _SwPath
from urllib.parse import urlsplit as _sw_urlsplit

SWITCHES = [
    {'id': 'report-yesterday-activity', 'name': "Yesterday's activity in the morning report",
     'description': "The Health card in the morning report adds an Activity tile for yesterday (strain vs that day's "
                    "recovery target: did you hit it) and an Activity row in the 7-day strip. Today is never shown.",
     'default': False, 'issues': ['humanitylabs-org/wizard-health#5']},
    {'id': 'usual-all-history', 'name': 'Work out your usual from all your history',
     'description': "Snapshot's usual and normal swing come from every night Health has from the same strap (WHOOP and NOOP "
                    "count as one), not only the last 30, and it says how many nights that is.",
     'default': False, 'reason': 'preference', 'issues': ['humanitylabs-org/wizard-health#77']},
]
_SW_CONTRACT = 'wizard.app-switches/1'
_SW_ROUTE = _sw_re.compile(r'(?:/[a-z0-9][a-z0-9-]{0,62})?/api/switches/?')
_SW_LOCAL = {'localhost', '127.0.0.1', '::1', '[::1]', '0.0.0.0'}
_sw_lock = _sw_threading.Lock()


def _sw_file():
    return _SwPath(_sw_os.environ.get('WIZARD_SWITCHES_DIR') or _sw_os.environ.get('DATA_DIR') or '/data') / 'switches.json'


def _sw_saved():
    try:
        saved = _sw_json.loads(_sw_file().read_text())
    except (OSError, ValueError):
        return {}
    return saved if isinstance(saved, dict) else {}


def switches_doc():
    saved = _sw_saved()
    return {'contract': _SW_CONTRACT, 'switches': [
        dict(s, on=saved[s['id']] if isinstance(saved.get(s['id']), bool) else bool(s.get('default'))) for s in SWITCHES]}


def switch_on(switch_id):
    return next((s['on'] for s in switches_doc()['switches'] if s['id'] == switch_id), False)


def _sw_set(switch_id, on):
    with _sw_lock:
        ids = {s['id'] for s in SWITCHES}
        saved = {k: v for k, v in _sw_saved().items() if k in ids and isinstance(v, bool)}
        saved[switch_id] = on
        f = _sw_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_name(f.name + '.tmp')
        tmp.write_text(_sw_json.dumps(saved))
        _sw_os.replace(tmp, f)
    return switches_doc()


def _sw_owner(h, write):
    hd = h.headers
    if hd.get('Authorization') or hd.get('X-Wizard-Switch') != '1':
        return False
    if (hd.get('Sec-Fetch-Site') or 'same-origin').lower() not in ('same-origin', 'none'):
        return False
    host = (hd.get('Host') or '').strip().lower()
    name = host.split(']')[0] + ']' if host.startswith('[') else host.rsplit(':', 1)[0]
    if not name or name in _SW_LOCAL or '.' not in name:      # box-local and container hosts never prove the owner
        return False
    origin = hd.get('Origin')
    trusted = {o.strip() for o in (_sw_os.environ.get('WIZARD_TRUSTED_ORIGINS') or '').split(',') if o.strip()}
    if origin and _sw_urlsplit(origin).netloc.lower() != host and origin not in trusted:
        return False
    if write and not origin:
        return False
    logins = [x.strip() for x in (hd.get_all('Tailscale-User-Login') or [])]
    owners = {x.strip().lower() for x in (_sw_os.environ.get('WIZARD_OWNER_LOGINS') or '').split(',') if x.strip()}
    return len(logins) == 1 and '@' in logins[0] and (not owners or logins[0].lower() in owners)


def _sw_send(h, code, doc):
    body = _sw_json.dumps(doc).encode()
    h.send_response(code)
    h.send_header('Content-Type', 'application/json')
    h.send_header('Cache-Control', 'no-store')
    h.send_header('Content-Length', str(len(body)))
    h.end_headers()
    if h.command != 'HEAD':
        h.wfile.write(body)


def _sw_handle(h):
    """Serve /api/switches (or /<app>/api/switches) and return True; False for every other request."""
    if not _SW_ROUTE.fullmatch(_sw_urlsplit(h.path).path):
        return False
    if h.command in ('GET', 'HEAD'):
        if not _sw_owner(h, False):
            _sw_send(h, 403, {'error': "Only this Wizard's owner can see these switches.", 'code': 'owner_only'})
        else:
            _sw_send(h, 200, switches_doc())
        return True
    if not _sw_owner(h, True):
        _sw_send(h, 403, {'error': "Only this Wizard's owner can change these switches.", 'code': 'owner_only'})
        return True
    try:
        if (h.headers.get('Content-Type') or '').split(';')[0].strip() != 'application/json':
            raise ValueError
        size = int(h.headers.get('Content-Length') or '0')
        if size <= 0 or size > 4096:
            raise ValueError
        body = _sw_json.loads(h.rfile.read(size))
        if not isinstance(body, dict) or not isinstance(body.get('id'), str) or not isinstance(body.get('on'), bool) \
                or set(body) - {'id', 'on'}:
            raise ValueError
    except (ValueError, TypeError):
        _sw_send(h, 400, {'error': 'Send JSON {"id": "...", "on": true|false}', 'code': 'invalid_input'})
        return True
    if body['id'] not in {s['id'] for s in SWITCHES}:
        _sw_send(h, 404, {'error': 'No such switch', 'code': 'unknown_switch'})
        return True
    try:
        _sw_send(h, 200, _sw_set(body['id'], body['on']))
    except OSError:
        _sw_send(h, 500, {'error': 'storage_failure'})
    return True


def wizard_switches_install(handler_cls):
    """Route the switch endpoint ahead of the app's own GET/HEAD/POST handlers."""
    for method in ('do_GET', 'do_HEAD', 'do_POST'):
        orig = getattr(handler_cls, method, None)
        if getattr(orig, '_wizard_switches', False):
            continue

        def wrapped(self, _orig=orig):
            if _sw_handle(self):
                return None
            if _orig is None:
                return self.send_error(501)
            return _orig(self)
        wrapped._wizard_switches = True
        setattr(handler_cls, method, wrapped)
    return handler_cls
# ---- end wizard.app-switches/1 ---------------------------------------------------------------------------------------

wizard_switches_install(Handler)

# Switches that are gone: their feature is now on for everyone (manual-log, #8 and #9; blood-results, #22; tabs,
# #43, #45 and wizard-os#1867: Health always opens in the four tabs, each leading with its takeaway card; snapshot,
# #39: its content now shows only inside that always-on Snapshot tab, so its own switch does nothing; naps-in-sleep,
# #59: naps always count toward the day's sleep; waiting-night, #60: Snapshot and Recovery & Sleep always say when
# last night's readings are not in yet; snapshot-swing, #72: every Snapshot row always shows the swing bar and
# label), so a stored value is dropped.
RETIRED_SWITCHES = ('manual-log', 'blood-results', 'tabs', 'snapshot', 'naps-in-sleep', 'waiting-night', 'snapshot-swing')


def forget_retired_switches():
    with _sw_lock:
        saved = _sw_saved()
        if not any(k in saved for k in RETIRED_SWITCHES):
            return
        f = _sw_file()
        tmp = f.with_name(f.name + '.tmp')
        tmp.write_text(_sw_json.dumps({k: v for k, v in saved.items() if k not in RETIRED_SWITCHES}))
        _sw_os.replace(tmp, f)


if __name__ == '__main__':
    main()
