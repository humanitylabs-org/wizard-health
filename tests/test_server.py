"""Tests for Health against fake health-data connectors (contract wizard.health-data/1): multi-source discovery
from the grants file, HEALTH_SOURCES and the known list; pulling with changed_since cursors and paging; dataset
resets; source-neutral labels; a removed source; a newer contract; summary, trends, workouts; HTTP and MCP.
Run: python3 -m unittest discover -s tests"""
import base64
import datetime as dt
import importlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import zipfile
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent
END = dt.date(2026, 10, 20)


def make_day(date, i, label='Strain', mx=21, provider='whoop'):
    return {'date': date, 'updated_at': date + 'T08:00:00.000Z',
            'readiness': {'score': [25, 50, 80][i % 3], 'band': ['low', 'medium', 'high'][i % 3], 'state': 'scored', 'calibrating': False},
            'hrv_ms': 60.0 + i % 7, 'resting_hr_bpm': 50 + i % 5, 'spo2_pct': 96.2, 'skin_temp_c': 33.7, 'skin_temp_delta_c': None,
            'respiratory_rate': 15.1,
            'sleep': {'start': date + 'T00:00:00.000Z', 'end': date + 'T07:30:00.000Z', 'asleep_h': 7.0, 'in_bed_h': 7.5, 'awake_h': 0.5,
                      'light_h': 3.5, 'deep_h': 1.5, 'rem_h': 2.0, 'score': 85, 'efficiency_pct': 93, 'respiratory_rate': 15.1, 'need_h': 8.0, 'naps': []},
            'load': {'value': 10.0 + i % 5, 'max': mx, 'label': label}, 'calories_kcal': 2200 + i, 'energy_kj': 9200 + i,
            'avg_hr_bpm': 66, 'max_hr_bpm': 160, 'steps': 8000 + i,
            'workouts': ([{'id': f'w{i}', 'sport': 'running', 'start': date + 'T10:00:00.000Z', 'end': date + 'T10:40:00.000Z', 'minutes': 40,
                           'load': {'value': 9.5, 'max': mx, 'label': label}, 'avg_hr_bpm': 150, 'max_hr_bpm': 175, 'calories_kcal': 450,
                           'energy_kj': 1880, 'distance_m': 7000, 'zones_min': [1, 2, 10, 20, 6, 1]}] if i % 2 == 0 else []),
            'extras': {provider: {'note': 'fake'}}}


def iso_now():
    """A last_sync of right now."""
    return dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')


class Connector:
    """A fake contract connector: status + days with paging and a changed_since cursor."""

    def __init__(self, sid, name, provider, label, mx, n, contract='wizard.health-data/1'):
        self.sid, self.name, self.provider, self.label, self.mx, self.contract = sid, name, provider, label, mx, contract
        self.dataset = sid + '-ds1'
        self.seq = 1
        self.days = {}
        for i in range(n):
            d = (END - dt.timedelta(days=n - 1 - i)).isoformat()
            self.days[d] = (make_day(d, i, label, mx, provider), 1)
        self.calls = []
        self.scales = None          # None = the default WHOOP-like scales below
        self.status = 'connected'
        self.last_sync = '2026-10-20T08:00:00.000Z'

    def change(self, date, **kv):
        self.seq += 1
        day, _ = self.days[date]
        day = dict(day, **kv)
        self.days[date] = (day, self.seq)
        self.last_sync = dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')

    def wipe_and_reload(self):
        self.dataset = self.sid + '-ds2'
        self.seq += 1
        self.days = {d: (v, self.seq) for d, (v, _) in list(self.days.items())[-3:]}

    def handler(self):
        me = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, code, body):
                b = json.dumps(body).encode()
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                u = urlsplit(self.path)
                q = {k: v[0] for k, v in parse_qs(u.query, keep_blank_values=True).items()}
                me.calls.append((u.path, q))
                if u.path == '/api/status':
                    return self.reply(200, {'contract': me.contract, 'source': {'id': me.sid, 'provider': me.provider, 'name': me.name, 'app_path': f'/{me.sid}/'},
                                            'status': me.status, 'account': {'name': 'Sam'}, 'dataset': me.dataset, 'last_sync': me.last_sync,
                                            'next_sync': None, 'history_from': min(me.days), 'latest_date': max(me.days),
                                            'counts': {'days': len(me.days)}, 'error': None,
                                            'scales': me.scales if me.scales is not None else {
                                                'readiness': {'label': 'Recovery' if me.provider == 'whoop' else 'Readiness', 'min': 0, 'max': 100},
                                                'sleep_score': {'label': 'Sleep performance' if me.provider == 'whoop' else 'Sleep score', 'min': 0, 'max': 100},
                                                'load': {'label': me.label, 'min': 0, 'max': me.mx}}})
                if u.path == '/api/days':
                    since = int(q['changed_since'].split('.')[1]) if q.get('changed_since') else 0
                    page = json.loads(base64.urlsafe_b64decode(q['page'])) if q.get('page') else {}
                    hw = page.get('hw', me.seq)
                    lim = int(q.get('limit') or 100)
                    dates = sorted(d for d, (_, s) in me.days.items() if since < s <= hw and d > page.get('after', ''))
                    more = len(dates) > lim
                    dates = dates[:lim]
                    nxt = base64.urlsafe_b64encode(json.dumps({'after': dates[-1], 'hw': hw}).encode()).decode() if more else None
                    return self.reply(200, {'contract': me.contract, 'source': me.sid, 'dataset': me.dataset,
                                            'days': [me.days[d][0] for d in dates], 'next_page': nxt, 'cursor': f'x.{hw}'})
                self.reply(404, {'error': 'Not found.'})
        return H


def serve(handler):
    srv = ThreadingHTTPServer(('127.0.0.1', 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def http(port, method, path, body=None, headers=None):
    h = {'Host': f'127.0.0.1:{port}'}
    if body is not None:
        h['Content-Type'] = 'application/json'
    h.update(headers or {})
    req = urllib.request.Request(f'http://127.0.0.1:{port}{path}', data=body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else None, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


class HealthTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.whoop = Connector('wizard-whoop', 'WHOOP', 'whoop', 'Strain', 21, 120)
        cls.oura = Connector('fake-oura', 'Oura', 'oura', 'Activity', 100, 40)
        cls.srv_w = serve(cls.whoop.handler())
        cls.srv_o = serve(cls.oura.handler())
        cls.tmp = tempfile.mkdtemp()
        grants = Path(cls.tmp) / 'grants.json'
        # what the App Manager writes for `uses: [health-data]`: one endpoint under the spot key
        grants.write_text(json.dumps({'outgoing': {'slot:health-data': 'x'}, 'incoming': [], 'enforce': False,
                                      'provider_endpoints': {'slot:health-data': f'http://127.0.0.1:{cls.srv_w.server_address[1]}'}}))
        os.environ.update({'DATA_DIR': cls.tmp + '/private', 'WIZARD_GRANTS_FILE': str(grants), 'PORT': '18998',
                           'HEALTH_SOURCES': f'fake-oura=http://127.0.0.1:{cls.srv_o.server_address[1]}',
                           'WIZARD_TRUSTED_HOSTS': 'box.example.ts.net'})
        sys.path.insert(0, str(ROOT / 'app'))
        import server
        cls.S = importlib.reload(server)
        # the built-in WHOOP address does not resolve in tests; point it at a closed loopback port instead
        cls.S.KNOWN = [dict(cls.S.KNOWN[0], base='http://127.0.0.1:9')]
        cls.app = serve(cls.S.Handler)
        cls.port = cls.app.server_address[1]
        cls.S.TRUSTED_HOSTS.add(f'127.0.0.1:{cls.port}')

    @classmethod
    def tearDownClass(cls):
        for s in (cls.srv_w, cls.srv_o, cls.app):
            s.shutdown()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_1_discovery_and_pull(self):
        S = self.S
        found = S.probe_all(fresh=True)
        self.assertEqual([p['id'] for p in found], ['wizard-whoop', 'fake-oura'])   # grants first, then env; named by the source
        self.assertEqual(found[1]['name'], 'Oura')
        r = S.pull_all(force=True)
        self.assertEqual(r['pulled'], {'wizard-whoop': 120, 'fake-oura': 40})
        pages = [c for c in self.whoop.calls if c[0] == '/api/days']
        self.assertEqual(len(pages), 1)                         # 120 days fit one 500-day page
        self.assertEqual(pages[0][1]['changed_since'], '')
        info = S.sources_info()
        self.assertEqual(info['primary'], 'wizard-whoop')
        self.assertEqual({s['id']: s['days'] for s in info['sources']}, {'wizard-whoop': 120, 'fake-oura': 40})
        self.assertTrue(all(s['connected'] and s['installed'] for s in info['sources']))
        self.assertEqual(info['connectors'][0]['id'], 'wizard-whoop')

        # nothing changed upstream -> the next pull asks with the cursor and gets nothing
        self.whoop.calls.clear()
        self.assertEqual(S.pull(S.probe_all(fresh=True)[0]), 0)
        self.assertEqual(self.whoop.calls[-1][1]['changed_since'], 'x.1')

        # a late re-score upstream -> only that day comes over, and Health's copy shows it
        self.whoop.change('2026-10-18', hrv_ms=99.0)
        self.assertEqual(S.pull_all()['pulled']['wizard-whoop'], 1)   # due because the source's last_sync moved
        self.assertEqual(S.days_list({'from': '2026-10-18', 'to': '2026-10-18'})['days'][0]['hrv_ms'], 99.0)

    def test_2_reads_and_labels(self):
        S = self.S
        t = S.daily_summary()
        self.assertTrue(t['available'])
        self.assertEqual(t['day'], END.isoformat())
        self.assertEqual(t['source_name'], 'WHOOP')
        self.assertIn('Recovery', t['text'])
        self.assertIn('strain', t['text'])
        self.assertIn('of 21', t['text'])
        self.assertEqual(t['labels']['load'], 'Strain')
        # 0.9 additive traffic-light fields, the same in the summary and in every day record
        self.assertIn(t['recovery_colour'], ('green', 'yellow', 'red'))
        self.assertEqual(t['sleep_band'], {'colour': 'green', 'word': 'Enough', 'pct_of_need': 88, 'by': 'need'})   # 7h of 8h
        rows = S.days_list({})['days']
        self.assertTrue(all('activity_match' in r and 'sleep_band' in r for r in rows))
        self.assertEqual(rows[0]['activity_match'], t['activity_match'])
        tr = S.trends({'days': 30})
        self.assertEqual(len(tr['series']), 30)
        self.assertEqual(tr['days_with_data'], 30)
        self.assertEqual(sum(tr['readiness_bands'].values()), 30)
        self.assertIsNotNone(tr['summary']['hrv']['change'])
        with self.assertRaises(S.Problem):
            S.trends({'days': 12})
        w = S.workouts({})
        self.assertEqual(w['count'], 15)                           # every other day over the last 30
        self.assertEqual(w['workouts'][0]['date'], END.isoformat() if 119 % 2 == 0 else (END - dt.timedelta(days=1)).isoformat())
        self.assertEqual(S.sleep_list({'limit': 5})['sleep'][0]['asleep_h'], 7.0)
        with self.assertRaises(S.Problem):
            S.days_list({'from': 'yesterday'})
        # the other source on demand, and as the shown source: its own words, no WHOOP terms
        o = S.daily_summary({'source': 'fake-oura'})
        self.assertIn('Readiness', o['text'])
        self.assertIn('activity', o['text'])
        self.assertNotIn('strain', o['text'].lower())
        S.set_primary({'id': 'fake-oura'})
        self.assertEqual(S.daily_summary()['source'], 'fake-oura')
        self.assertEqual(S.trends({'days': 7})['labels']['load'], 'Activity')
        S.set_primary({'id': 'wizard-whoop'})
        with self.assertRaises(S.Problem):
            S.set_primary({'id': 'nope'})

    def test_3_readiness_not_scored_yet(self):
        S = self.S
        self.whoop.change(END.isoformat(), readiness={'score': None, 'band': None, 'state': 'pending', 'calibrating': False}, hrv_ms=None)
        S.pull_all()
        t = S.daily_summary()
        self.assertEqual(t['day'], END.isoformat())
        self.assertEqual(t['readiness_date'], (END - dt.timedelta(days=1)).isoformat())
        self.assertIsNotNone(t['readiness']['score'])

    def test_4_dataset_reset_removed_source_and_newer_contract(self):
        S = self.S
        self.oura.wipe_and_reload()          # the connector was disconnected and reconnected: a new copy
        S.pull_all()
        self.assertEqual(next(s for s in S.sources_info()['sources'] if s['id'] == 'fake-oura')['days'], 3)
        # source uninstalled: kept with its days, marked not installed, then removed on request
        port = self.srv_o.server_address[1]
        self.srv_o.shutdown(); self.srv_o.server_close()
        S.probe_all(fresh=True)
        o = next(s for s in S.sources_info()['sources'] if s['id'] == 'fake-oura')
        # kept for now (purged after 24 h off) but no longer used: no days count, held_days says what is kept
        self.assertEqual((o['installed'], o['status'], o['days'], o['held_days']), (False, 'not_installed', 0, 3))
        with self.assertRaises(S.Problem):
            S.forget_source({'id': 'wizard-whoop'})       # still installed
        S.forget_source({'id': 'fake-oura'})
        self.assertNotIn('fake-oura', [s['id'] for s in S.sources_info()['sources']])
        self.srv_o = type(self).srv_o = ThreadingHTTPServer(('127.0.0.1', port), self.oura.handler())
        threading.Thread(target=self.srv_o.serve_forever, daemon=True).start()
        # a connector speaking a newer contract is listed but not read
        self.oura.contract = 'wizard.health-data/2'
        S.pull_all(force=True)
        o = next(s for s in S.sources_info()['sources'] if s['id'] == 'fake-oura')
        self.assertEqual((o['status'], o['days']), ('needs_update', 0))
        self.oura.contract = 'wizard.health-data/1'

    def test_5_http_and_mcp(self):
        for path in ('/healthz', '/api/status', '/api/summary', '/api/summary?day=2026-10-10', '/api/days', '/api/trends?days=90',
                     '/api/workouts', '/api/sleep', '/wizard-health/api/status', '/', '/app.js', '/words.js', '/styles.css'):
            code, body = http(self.port, 'GET', path)
            self.assertEqual(code, 200, path)
        code, body = http(self.port, 'GET', '/api/summary?day=2026-10-10')
        self.assertEqual(json.loads(body)['day'], '2026-10-10')
        self.assertEqual(http(self.port, 'GET', '/api/status', headers={'Host': 'evil.example'})[0], 403)
        self.assertEqual(http(self.port, 'GET', '/api/status', headers={'Host': 'box.example.ts.net:8444'})[0], 200)
        self.assertEqual(http(self.port, 'POST', '/api/refresh', {}, {'Host': 'box.example.ts.net:8444', 'Origin': 'https://evil.example'})[0], 403)
        self.assertEqual(http(self.port, 'POST', '/api/refresh', {})[0], 200)
        code, body = http(self.port, 'POST', '/mcp', {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
        names = [t['name'] for t in json.loads(body)['result']['tools']]
        self.assertEqual(names, ['health_daily_summary', 'health_days', 'health_trends', 'health_sleep', 'health_workouts', 'health_status', 'health_wake', 'health_log_day', 'health_fitness',
                                  'health_blood_results', 'health_biological_age', 'health_blood_lab_list', 'health_blood_report', 'health_blood_add'])
        for name, args in [('health_daily_summary', {}), ('health_daily_summary', {'day': '2026-10-01'}), ('health_days', {'from': '2026-10-01'}),
                           ('health_trends', {'days': 7}), ('health_sleep', {}), ('health_workouts', {}), ('health_status', {}), ('health_wake', {'date': '2026-10-20'})]:
            code, body = http(self.port, 'POST', '/mcp', {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': name, 'arguments': args}})
            self.assertFalse(json.loads(body)['result']['isError'], (name, body[:300]))
        code, _ = http(self.port, 'POST', '/mcp', {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/list'}, {'X-Forwarded-For': '100.1.1.1'})
        self.assertEqual(code, 403)

    def test_7_one_view_no_looks(self):
        """0.4 is one screen: the looks endpoint and the look/motion scripts are gone; the summary stays."""
        self.assertEqual(http(self.port, 'GET', '/api/look')[0], 404)
        for path in ('/motion.js', '/looks.js'):
            self.assertEqual(http(self.port, 'GET', path)[0], 404, path)
        self.assertEqual(http(self.port, 'GET', '/api/summary')[0], 200)

    def test_8_report_section(self):
        """0.15 morning report section (wizard.report-section/1): card + Monday lines, final once the night has settled."""
        S, utc = self.S, dt.timezone.utc
        self.whoop.change(END.isoformat(), readiness={'score': 80, 'band': 'high', 'state': 'scored', 'calibrating': False})
        S.pull_all(force=True)
        q = {'date': END.isoformat(), 'tz': 'Asia/Bangkok'}
        r = S.report_section(q, now=dt.datetime(2026, 10, 20, 7, 50, tzinfo=utc))      # night ended 07:30Z, 20 min ago
        self.assertEqual((r['report'], r['app'], r['date']), (1, 'wizard-health', END.isoformat()))
        sec = r['sections'][0]
        self.assertEqual((sec['id'], sec['title'], sec['link'], sec['wait'], sec['final']), ('wizard-health', 'Health', '/wizard-health/', True, False))
        self.assertEqual(sec['card']['kind'], 'health')
        self.assertEqual(sec['card']['label'], 'Last night so far')
        self.assertEqual([t['name'] for t in sec['card']['tiles']], ['Recovery', 'Sleep'])
        self.assertEqual(sec['card']['tiles'][1]['value'], '7h 0m')
        self.assertEqual(len(sec['card']['strip']['days']), 7)
        self.assertEqual(sec['lines'], [])                                               # a Tuesday: no weekly look
        self.assertEqual((sec['woke_at'], sec['night_final'], sec['final_at']), ('2026-10-20T07:30:00.000Z', False, '2026-10-20T08:00:00.000Z'))
        self.assertEqual(r['wake']['woke_at'], '2026-10-20T07:30:00.000Z')
        r = S.report_section(q, now=dt.datetime(2026, 10, 20, 8, 0, tzinfo=utc))        # 0.16: 30 min settle, not 1.5 h
        self.assertTrue(r['sections'][0]['final'])
        self.assertTrue(r['sections'][0]['night_final'])
        r = S.report_section(q, now=dt.datetime(2026, 10, 20, 9, 30, tzinfo=utc))       # 2 h later: final
        self.assertTrue(r['sections'][0]['final'])
        self.assertEqual(r['sections'][0]['card']['label'], 'Last night')
        self.assertTrue(S.report_section(dict(q, settle_h='0'), now=dt.datetime(2026, 10, 20, 7, 31, tzinfo=utc))['sections'][0]['final'])
        later = S.report_section({'date': '2026-10-22'}, now=dt.datetime(2026, 10, 22, 9, 0, tzinfo=utc))['sections'][0]
        # 0.19.1: two nights missing (Oct 21 and 22): loud, not a quiet 'Latest scored'
        self.assertEqual((later['card']['day'], later['card']['label'], later['final']), (END.isoformat(), 'No new data since Oct 20', False))
        monday = S.report_section({'date': '2026-10-19', 'tz': 'Asia/Bangkok'})['sections'][0]
        self.assertIn("**Last 7 nights' sleep**", monday['lines'])
        self.assertTrue(any(ln.startswith('- Slept 7h 0m a night') for ln in monday['lines']))
        code, body = http(self.port, 'GET', '/api/report?date=2026-10-20&tz=Asia/Bangkok')
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)['sections'][0]['id'], 'wizard-health')
        self.assertEqual(http(self.port, 'GET', '/wizard-health/api/report?date=2026-10-20')[0], 200)
        self.assertEqual(http(self.port, 'GET', '/api/report?date=20-10-2026')[0], 400)

    def test_8b_report_yesterday_activity(self):
        """0.16.3: behind switch report-yesterday-activity the card adds yesterday's Activity tile and an Activity strip row
        (finished days only); off by default the card is unchanged."""
        S, utc = self.S, dt.timezone.utc
        S.pull_all(force=True)
        nxt = (END + dt.timedelta(days=1)).isoformat()
        q = {'date': nxt, 'tz': 'Asia/Bangkok'}
        card = S.report_section(q, now=dt.datetime(2026, 10, 21, 9, 0, tzinfo=utc))['sections'][0]['card']
        self.assertEqual([t['name'] for t in card['tiles']], ['Recovery', 'Sleep'])
        self.assertEqual([r['name'] for r in card['strip']['rows']], ['Recovery', 'Sleep'])
        orig = S.switch_on
        S.switch_on = lambda i: i == 'report-yesterday-activity'
        try:
            card = S.report_section(q, now=dt.datetime(2026, 10, 21, 9, 0, tzinfo=utc))['sections'][0]['card']
        finally:
            S.switch_on = orig
        act = card['tiles'][-1]
        self.assertEqual(act['name'], 'Activity')
        self.assertIn(act['tone'], ('green', 'yellow', 'red', 'grey'))
        row = card['strip']['rows'][-1]
        self.assertEqual(row['name'], 'Activity')
        self.assertEqual(len(row['tones']), 7)
        for day, tone in zip(card['strip']['days'], row['tones']):
            if day >= nxt:
                self.assertIsNone(tone)
        self.assertIn('report-yesterday-activity', [x['id'] for x in S.SWITCHES])
        S.switch_on = lambda i: i == 'report-yesterday-activity'
        try:
            today = S.report_section({'date': END.isoformat(), 'tz': 'Asia/Bangkok'},
                                     now=dt.datetime(2026, 10, 20, 9, 30, tzinfo=utc))['sections'][0]['card']
        finally:
            S.switch_on = orig
        if today['day'] == END.isoformat():
            self.assertIn("Today's activity target:", today['line'])

    def test_8c_report_stale_wearable(self):
        """0.19.1: a wearable that stops sending nights (battery out, not worn) while its cloud link still syncs.
        One missing night keeps the card with its date in the label; two or more turn it into a loud 'No new data'
        card naming the source; the Sources state is stale with a plain reason; Notifications is told once."""
        S, utc = self.S, dt.timezone.utc
        self.whoop.change(END.isoformat(), readiness={'score': 41, 'band': 'low', 'state': 'scored', 'calibrating': False})
        S.pull_all(force=True)
        now = dt.datetime(2026, 10, 29, 2, 0, tzinfo=utc)
        # last night missing only: the night before is shown, named by its date
        sec = S.report_section({'date': '2026-10-21', 'tz': 'Asia/Bangkok'}, now=dt.datetime(2026, 10, 21, 2, 0, tzinfo=utc))['sections'][0]
        self.assertEqual(sec['card']['label'], 'Latest scored: Oct 20')
        self.assertEqual([t['name'] for t in sec['card']['tiles']], ['Recovery', 'Sleep'])
        self.assertNotIn('stale', sec)
        # nine nights missing: loud, the old numbers only as dated context
        r = S.report_section({'date': '2026-10-29', 'tz': 'Asia/Bangkok'}, now=now)
        sec = r['sections'][0]
        card = sec['card']
        self.assertTrue(sec['stale'] and card['stale'])
        self.assertEqual(card['label'], 'No new data since Oct 20')
        self.assertEqual(card['day'], END.isoformat())
        self.assertEqual(card['line'], "Your WHOOP hasn't sent a new night in 9 days. It's probably out of battery or not being worn.")
        self.assertEqual(card['tiles'], [{'name': 'WHOOP', 'value': '9 days', 'word': 'No new data', 'tone': 'red',
                                          'note': 'last night in: Oct 20'}])
        self.assertEqual(sec['lines'], ['_Last scored night, Oct 20: Recovery 41%, sleep 7h 0m (old, not current)._'])
        self.assertEqual(card['strip']['days'][-1], '2026-10-29')        # the strip ends today: the empty days show the gap
        self.assertEqual(card['strip']['rows'][0]['tones'][-1], None)
        self.assertFalse(sec['final'])
        # the data age check behind the Sources state
        self.assertFalse(S.data_behind('wizard-whoop', 'WHOOP', now=dt.datetime(2026, 10, 21, 12, 0, tzinfo=utc))['behind'])   # 28.5 h
        lag = S.data_behind('wizard-whoop', 'WHOOP', now=dt.datetime(2026, 10, 22, 0, 0, tzinfo=utc))                       # 40.5 h
        self.assertTrue(lag['behind'])
        self.assertEqual((lag['latest_night'], lag['reason']), (END.isoformat(), "No new night from WHOOP since Oct 20, over 1 day ago. It's probably out of battery or not being worn."))
        # the fixture's newest night is weeks before the real clock: connected and freshly synced, still stale
        self.whoop.last_sync = S._iso()
        S._PROBE.update(at=0, list=None)
        w = next(s for s in S.status_info()['sources'] if s['id'] == 'wizard-whoop')
        self.assertEqual((w['status'], w['connected'], w['state'], w['latest_night']), ('connected', True, 'stale', END.isoformat()))
        self.assertTrue(w['stale_reason'].startswith('No new night from WHOOP since Oct 20'))
        code, body = http(self.port, 'POST', '/mcp', {'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call', 'params': {'name': 'health_status', 'arguments': {}}})
        self.assertIn('No new night from WHOOP since Oct 20', body.decode())
        # one Notifications alert per stale stretch, never daily
        S._setting('stale_told', clear=True)
        sent = []
        ok = lambda t, m: sent.append((t, m)) or True
        self.assertEqual(S.stale_notify_tick(post=ok, now=now).get('wizard-whoop'), 'told')
        self.assertIn(('No new WHOOP data since Oct 20', "No new WHOOP data since Oct 20. Check it's charged and on your wrist."), sent)
        n = len(sent)
        for later in (now + dt.timedelta(days=1), now + dt.timedelta(days=5)):
            self.assertEqual(S.stale_notify_tick(post=ok, now=later).get('wizard-whoop'), 'already told')
        self.assertEqual(len(sent), n)
        # fresh again (a new night arrived) clears the mark; the next stretch is told once more
        self.assertNotIn('wizard-whoop', S.stale_notify_tick(post=ok, now=dt.datetime(2026, 10, 20, 12, 0, tzinfo=utc)))
        self.assertNotIn('wizard-whoop', json.loads(S._setting('stale_told') or '{}'))
        self.assertEqual(S.stale_notify_tick(post=ok, now=now).get('wizard-whoop'), 'told')
        # Notifications not answering: not marked as told, retried at most hourly
        S._setting('stale_told', clear=True)
        fail = lambda t, m: False
        self.assertEqual(S.stale_notify_tick(post=fail, now=now).get('wizard-whoop'), 'send failed')
        self.assertEqual(S.stale_notify_tick(post=fail, now=now + dt.timedelta(minutes=10)).get('wizard-whoop'), 'waiting to retry')
        self.assertEqual(S.stale_notify_tick(post=ok, now=now + dt.timedelta(hours=2)).get('wizard-whoop'), 'told')
        S._setting('stale_told', clear=True)
        # the notify call itself: nothing listens there, so it reports not sent
        keep_url, S.NOTIFY_URL = S.NOTIFY_URL, 'http://127.0.0.1:9/mcp'
        try:
            self.assertFalse(S.notify_owner('t', 'm'))
        finally:
            S.NOTIFY_URL = keep_url
        self.assertEqual(S.NOTIFY_URL, 'http://notifications:8080/mcp')

    def test_9_wake_signal(self):
        """0.16 wake signal: woke_at straight from the source's sleep end; night_final once scored, settled (30 min)
        and the source synced again after the settle; GET /api/wake and the health_wake tool."""
        S, utc = self.S, dt.timezone.utc
        day = END.isoformat()
        self.whoop.change(day, readiness={'score': 80, 'band': 'high', 'state': 'scored', 'calibrating': False})
        self.whoop.last_sync = '2026-10-20T07:40:00.000Z'          # last synced 10 min after waking
        S.pull_all(force=True)
        w = S.wake_info({'date': day}, now=dt.datetime(2026, 10, 20, 8, 30, tzinfo=utc))
        self.assertEqual((w['woke_at'], w['fell_asleep_at'], w['night_scored'], w['settle_minutes'], w['source']),
                         ('2026-10-20T07:30:00.000Z', '2026-10-20T00:00:00.000Z', True, 30, 'wizard-whoop'))
        self.assertFalse(w['night_final'])                           # nobody has looked since the settle ended
        self.assertEqual(w['checked_at'], '2026-10-20T07:40:00.000Z')
        self.whoop.last_sync = '2026-10-20T08:05:00.000Z'
        S.pull_all(force=True)
        w = S.wake_info({'date': day}, now=dt.datetime(2026, 10, 20, 8, 6, tzinfo=utc))
        self.assertTrue(w['night_final'])                            # 36 min after waking, not 1.5 h
        self.assertFalse(S.wake_info({'date': day, 'settle_h': '1.5'}, now=dt.datetime(2026, 10, 20, 8, 6, tzinfo=utc))['night_final'])
        # a night that is in but not scored yet: woke_at known, not final
        self.whoop.change(day, readiness={'score': None, 'band': None, 'state': 'pending', 'calibrating': False})
        S.pull_all(force=True)
        w = S.wake_info({'date': day}, now=dt.datetime(2026, 10, 20, 12, 0, tzinfo=utc))
        self.assertEqual((w['woke_at'], w['night_scored'], w['night_final']), ('2026-10-20T07:30:00.000Z', False, False))
        # no record for the day yet: nothing known
        w = S.wake_info({'date': '2026-10-21'}, now=dt.datetime(2026, 10, 21, 1, 0, tzinfo=utc))
        self.assertEqual((w['woke_at'], w['night_final'], w['final_at']), (None, False, None))
        code, body = http(self.port, 'GET', '/api/wake?date=2026-10-20&tz=Asia/Bangkok')
        self.assertEqual((code, json.loads(body)['woke_at']), (200, '2026-10-20T07:30:00.000Z'))
        self.assertEqual(http(self.port, 'GET', '/wizard-health/api/wake?date=bad')[0], 400)
        code, body = http(self.port, 'POST', '/mcp', {'jsonrpc': '2.0', 'id': 9, 'method': 'tools/call',
                                                     'params': {'name': 'health_wake', 'arguments': {'date': day}}})
        self.assertEqual(json.loads(body)['result']['structuredContent']['woke_at'], '2026-10-20T07:30:00.000Z')
        self.whoop.change(day, readiness={'score': 80, 'band': 'high', 'state': 'scored', 'calibrating': False})
        S.pull_all(force=True)

    def test_6_empty_state(self):
        """No connector reachable and nothing held: the screen gets the connector apps to open."""
        S = self.S
        saved = (S.GRANTS_FILE, S.ENV_SOURCES, S.DATA)
        tmp = Path(tempfile.mkdtemp())
        try:
            S.GRANTS_FILE, S.ENV_SOURCES, S.DATA = '/nonexistent', [], tmp
            S._PROBE.update(at=0, list=None)
            st = S.status_info()
            self.assertEqual(st['sources'], [])
            self.assertIsNone(st['primary'])
            self.assertEqual([(c['id'], c['app_path'], c['installed']) for c in st['connectors']], [('wizard-whoop', '/wizard-whoop/', False)])
            self.assertFalse(S.daily_summary()['available'])
            self.assertEqual(S.report_section({'date': '2026-10-20'})['sections'], [])   # nothing connected: no section
        finally:
            S.GRANTS_FILE, S.ENV_SOURCES, S.DATA = saved
            S._PROBE.update(at=0, list=None)
            shutil.rmtree(tmp, ignore_errors=True)


class MultiSourceTest(unittest.TestCase):
    """0.10: several connectors at once. Discovery through the grants file's provider_endpoints_all (every provider)
    or, with an older App Manager, the built-in list; one main source (default in WHOOP, Oura, Fitbit, Polar, Withings
    order, the owner's pick saved server-side); per-day fill of missing metrics with their origin; a source with no
    readiness score; per-source states for the Sources sheet."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(ROOT / 'app'))
        import server
        cls.S = S = importlib.reload(server)          # the full built-in list (HealthTest narrows it)
        cls.saved = (S.GRANTS_FILE, S.ENV_SOURCES, S.DATA, S.KNOWN)
        cls.tmp = Path(tempfile.mkdtemp())
        # WHOOP: 10 days, its own 0-21 scale with scale_max; Oura: 12 days (two newer), a 0-100 activity score
        cls.whoop = Connector('wizard-whoop', 'WHOOP', 'whoop', 'Strain', 21, 10)
        cls.oura = Connector('wizard-oura', 'Oura', 'oura', 'Activity', 100, 12)
        for d, (day, seq) in list(cls.whoop.days.items()):
            day['load']['scale_max'] = 21
        cls.gap = (END - dt.timedelta(days=3)).isoformat()
        day, seq = cls.whoop.days[cls.gap]
        cls.whoop.days[cls.gap] = (dict(day, sleep=None, steps=None), seq)     # WHOOP missed that night's sleep and steps
        # Withings: no readiness score at all (its scales have none), heart numbers and sleep only
        cls.withings = Connector('wizard-withings', 'Withings', 'withings', 'Steps', 0, 5)
        cls.withings.scales = {'sleep_score': {'label': 'Sleep score', 'min': 0, 'max': 100}, 'load': None}
        for d, (day, seq) in list(cls.withings.days.items()):
            cls.withings.days[d] = (dict(day, readiness=None, load=None, workouts=None, hrv_ms=41.0, resting_hr_bpm=58), seq)
        # Fitbit-shaped: readiness marked unavailable, Active Zone Minutes with no top; targets and margin only in scales
        cls.fitbit = Connector('wizard-fitbit', 'Fitbit', 'fitbit', 'Active Zone Minutes', None, 4)
        cls.fitbit.scales = {'readiness': {'label': 'Readiness', 'min': 0, 'max': 100, 'available': False},
                             'load': {'label': 'Active Zone Minutes', 'unit': 'min', 'min': 0, 'max': None, 'scale_max': 60,
                                      'targets': {'high': [22, 45], 'medium': [10, 22], 'low': [0, 10]}, 'over_margin': 15}}
        for i, (d, (day, seq)) in enumerate(list(cls.fitbit.days.items())):
            cls.fitbit.days[d] = (dict(day, readiness=None, load={'value': [30, 50, 5, 61][i], 'max': None, 'label': 'Active Zone Minutes',
                                                                  'scale_max': 60, 'unit': 'min'}), seq)
        # Polar: installed, not set up yet
        cls.polar = Connector('wizard-polar', 'Polar', 'polar', 'Training load', 0, 1)
        cls.polar.status = 'not_configured'
        cls.polar.days = {}
        cls.polar.days[END.isoformat()] = (make_day(END.isoformat(), 0), 1)
        cls.srv = {c.sid: serve(c.handler()) for c in (cls.whoop, cls.oura, cls.withings, cls.polar, cls.fitbit)}
        cls.url = {sid: f'http://127.0.0.1:{s.server_address[1]}' for sid, s in cls.srv.items()}

    @classmethod
    def tearDownClass(cls):
        S = cls.S
        S.GRANTS_FILE, S.ENV_SOURCES, S.DATA, S.KNOWN = cls.saved
        S._PROBE.update(at=0, list=None)
        for s in cls.srv.values():
            s.shutdown()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def fresh_box(self, grants, known_urls=None):
        """A clean Health copy with this grants file and the built-in list pointing at the fake connectors."""
        S = self.S
        S.DATA = self.tmp / ('data-' + str(len(list(self.tmp.iterdir()))))
        g = self.tmp / 'grants.json'
        g.write_text(json.dumps(grants))
        S.GRANTS_FILE, S.ENV_SOURCES = str(g), []
        urls = known_urls or {}
        S.KNOWN = [dict(k, base=urls.get(k['id'], 'http://127.0.0.1:9')) for k in self.saved[3]]
        S._PROBE.update(at=0, list=None)
        S.pull_all(force=True)

    def test_1_grants_list_every_provider(self):
        S = self.S
        # what an App Manager with provider_endpoints_all writes: Oura listed first, every provider named
        self.fresh_box({'outgoing': {'slot:health-data': 'x'}, 'incoming': [], 'enforce': False,
                        'provider_endpoints': {'slot:health-data': self.url['wizard-oura']},
                        'provider_endpoints_all': {'slot:health-data': {k: self.url[k] for k in ('wizard-oura', 'wizard-whoop', 'wizard-polar', 'wizard-withings')}}})
        info = S.sources_info()
        self.assertEqual([s['id'] for s in info['sources']], ['wizard-whoop', 'wizard-oura', 'wizard-polar', 'wizard-withings'])   # KNOWN order
        self.assertEqual(info['primary'], 'wizard-whoop')            # default: first connected in WHOOP, Oura... order
        self.assertTrue(info['choose_primary'])
        st = {s['id']: s for s in info['sources']}
        self.assertEqual(st['wizard-polar']['state'], 'not_set_up')
        self.assertFalse(st['wizard-polar']['connected'])
        self.assertEqual(st['wizard-polar']['days'], 0)              # nothing is read from a connector that is not set up
        self.assertEqual(st['wizard-polar']['app_path'], '/wizard-polar/')
        self.assertFalse(st['wizard-withings']['has_readiness'])
        self.assertTrue(st['wizard-whoop']['has_readiness'])
        self.assertEqual([c['id'] for c in info['connectors']], ['wizard-whoop', 'wizard-oura', 'wizard-fitbit', 'wizard-polar', 'wizard-withings'])
        self.assertFalse(next(c for c in info['connectors'] if c['id'] == 'wizard-fitbit')['installed'])

    def test_2_old_grants_known_list_fallback(self):
        S = self.S
        # an older App Manager: one endpoint per spot; the rest are found through the built-in list (ids + ports)
        self.fresh_box({'outgoing': {}, 'incoming': [], 'enforce': False, 'provider_endpoints': {'slot:health-data': self.url['wizard-whoop']}},
                       known_urls={'wizard-oura': self.url['wizard-oura']})
        self.assertEqual([s['id'] for s in S.sources_info()['sources']], ['wizard-whoop', 'wizard-oura'])

    def test_3_fill_switch_and_stale(self):
        S = self.S
        self.fresh_box({'outgoing': {}, 'incoming': [], 'enforce': False,
                        'provider_endpoints_all': {'slot:health-data': {k: self.url[k] for k in ('wizard-whoop', 'wizard-oura')}}})
        # per day: WHOOP's record; only the metrics it lacks come from Oura, marked with their origin
        d = S.days_list({'from': self.gap, 'to': self.gap})['days'][0]
        self.assertEqual(d['source'], 'wizard-whoop')
        self.assertEqual(d['origins']['sleep'], 'wizard-oura')
        self.assertEqual(d['origins']['steps'], 'wizard-oura')
        self.assertEqual(d['origins']['readiness'], 'wizard-whoop')
        self.assertEqual(d['origins']['load'], 'wizard-whoop')
        self.assertEqual(d['filled'], ['sleep', 'steps'])
        self.assertEqual(d['source_names'], {'wizard-whoop': 'WHOOP', 'wizard-oura': 'Oura'})
        self.assertEqual(d['sleep']['asleep_h'], 7.0)
        self.assertEqual(d['load']['max'], 21)                       # WHOOP's own load, not Oura's
        full = S.days_list({'from': (END - dt.timedelta(days=1)).isoformat(), 'to': (END - dt.timedelta(days=1)).isoformat()})['days'][0]
        self.assertEqual(full['filled'], [])
        # Oura's two older days (WHOOP has none) come whole from Oura
        old = S.days_list({'to': (END - dt.timedelta(days=10)).isoformat(), 'from': (END - dt.timedelta(days=11)).isoformat()})['days']
        self.assertEqual(len(old), 2)
        self.assertTrue(all(set(x['origins'].values()) == {'wizard-oura'} for x in old))
        t = S.daily_summary({'day': self.gap})
        self.assertEqual((t['source'], t['origins']['sleep'], t['filled']), ('wizard-whoop', 'wizard-oura', ['sleep', 'steps']))
        self.assertIn('sleep, steps from Oura', t['text'])
        self.assertEqual(t['sleep_band']['colour'], 'green')        # judged on the filled sleep
        # one source alone, on request: no fill
        self.assertIsNone(S.days_list({'source': 'wizard-whoop', 'from': self.gap, 'to': self.gap})['days'][0]['sleep'])
        # the owner switches the main source (saved server-side): Oura's records, gaps from WHOOP
        S.set_primary({'id': 'wizard-oura'})
        self.assertEqual(S._setting('primary'), 'wizard-oura')
        self.assertEqual(S.sources_info()['primary'], 'wizard-oura')
        d = S.days_list({'from': self.gap, 'to': self.gap})['days'][0]
        self.assertEqual((d['source'], d['origins']['sleep'], d['origins']['load'], d['filled']), ('wizard-oura', 'wizard-oura', 'wizard-oura', []))
        self.assertEqual(d['load']['max'], 100)
        self.assertEqual(S.daily_summary()['source_name'], 'Oura')
        code = S.rpc({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'health_daily_summary', 'arguments': {}}})
        self.assertEqual(code['result']['structuredContent']['source'], 'wizard-oura')
        S.set_primary({'id': 'auto'})
        self.assertIsNone(S._setting('primary'))
        self.assertEqual(S.sources_info()['primary'], 'wizard-whoop')
        # a connected source that has not synced for hours is shown as behind
        keep, keep_h = self.oura.last_sync, S.DATA_STALE_HOURS
        S.DATA_STALE_HOURS = 1e9          # the fixture's nights are weeks old; this part tests sync age alone
        try:
            self.oura.last_sync = '2026-01-01T00:00:00.000Z'
            S._PROBE.update(at=0, list=None)
            self.assertEqual(next(s for s in S.sources_info()['sources'] if s['id'] == 'wizard-oura')['state'], 'stale')
            self.oura.last_sync = S._iso()
            S._PROBE.update(at=0, list=None)
            self.assertEqual(next(s for s in S.sources_info()['sources'] if s['id'] == 'wizard-oura')['state'], 'connected')
        finally:
            self.oura.last_sync, S.DATA_STALE_HOURS = keep, keep_h

    def test_4_no_readiness_source(self):
        S = self.S
        self.fresh_box({'outgoing': {}, 'incoming': [], 'enforce': False,
                        'provider_endpoints_all': {'slot:health-data': {k: self.url[k] for k in ('wizard-withings',)}}})
        self.assertEqual(S.sources_info()['primary'], 'wizard-withings')
        t = S.daily_summary()
        self.assertTrue(t['available'])
        self.assertIsNone(t['recovery_colour'])                       # grey: never a made-up score
        self.assertIsNone((t['readiness'] or {}).get('score'))
        self.assertEqual(t['no_readiness_from'], 'Withings')
        self.assertEqual((t['hrv_ms'], t['resting_hr_bpm']), (41.0, 58))   # heart numbers still there
        self.assertIsNone(t['activity_match'])
        self.assertIn('no recovery score from Withings', t['text'])
        # with WHOOP as well and Withings picked as main: WHOOP's score fills in, marked as WHOOP's
        self.fresh_box({'outgoing': {}, 'incoming': [], 'enforce': False,
                        'provider_endpoints_all': {'slot:health-data': {k: self.url[k] for k in ('wizard-withings', 'wizard-whoop')}}})
        S.set_primary({'id': 'wizard-withings'})
        t = S.daily_summary({'day': END.isoformat()})
        self.assertEqual(t['origins']['readiness'], 'wizard-whoop')
        self.assertEqual(t['origins']['hrv_ms'], 'wizard-withings')
        self.assertIsNone(t['no_readiness_from'])
        self.assertIsNotNone(t['recovery_colour'])

    def test_5_scale_aware_targets(self):
        S = self.S
        # WHOOP's 0-21 numbers stay exactly as before, with or without scale_max
        self.assertEqual({b: S.load_targets({'scale_max': 21})[b] for b in ('hi', 'md', 'lo', 'slack')},
                         {'hi': (14, 18), 'md': (10, 14), 'lo': (0, 10), 'slack': 3})
        for load in (None, {'max': 21}, {'scale_max': 21, 'max': 21, 'label': 'Strain'}):
            for v in [x / 2 for x in range(0, 43)]:
                for r in (0, 20, 33, 34, 50, 66, 67, 90):
                    a, b = S.activity_match(v, r, load), S.activity_match(v, r)
                    self.assertEqual((a or {}).get('colour'), (b or {}).get('colour'), (load, v, r))
                    self.assertEqual((a or {}).get('target'), (b or {}).get('target'))
        self.assertEqual(S.activity_match(5.8, 41, {'scale_max': 21})['target'], '10-14')
        self.assertEqual(S.activity_match(3, 20, {'scale_max': 21})['target'], 'under 10')
        self.assertEqual(S.activity_match(12, 50, {'scale_max': 21})['target_low'], 10)
        # another scale: the same fractions of its scale_max
        self.assertEqual(S.load_targets({'scale_max': 100})['md'], (48, 67))
        self.assertEqual(S.activity_match(55, 50, {'scale_max': 100})['colour'], 'green')
        self.assertEqual(S.activity_match(30, 50, {'scale_max': 100})['word'], 'Room to push')
        # explicit target hints from the source win
        hints = {'scale_max': 100, 'targets': {'high': [70, 90], 'medium': [40, 60], 'low': [0, 30]}}
        self.assertEqual(S.activity_match(65, 50, hints)['word'], 'A bit much')
        self.assertEqual(S.activity_match(50, 50, hints)['target'], '40-60')
        self.assertEqual(S.activity_match(50, 50, hints)['target_from'], 'source')
        # hints with no scale (zone minutes): slack from the medium band's width
        zm = {'label': 'Active zone minutes', 'unit': 'zone minutes', 'targets': {'high': [40, 60], 'medium': [20, 40], 'low': [0, 20]}}
        self.assertEqual(S.activity_match(55.1, 50, zm)['word'], 'Too much for today')   # over 40 + 0.75 x 20
        self.assertEqual(S.activity_match(50, 50, zm)['word'], 'A bit much')
        # no scale and no hints: no target, so no colour
        self.assertIsNone(S.activity_match(30, 50, {'label': 'Steps'}))

    def test_7_fitbit_shape(self):
        S = self.S
        # no readiness (available: false), open-ended load whose targets and margin live only in scales.load
        self.fresh_box({'outgoing': {}, 'incoming': [], 'enforce': False,
                        'provider_endpoints_all': {'slot:health-data': {'wizard-fitbit': self.url['wizard-fitbit']}}})
        self.assertFalse(S.sources_info()['sources'][0]['has_readiness'])
        days = S.days_list({})['days']
        self.assertEqual(days[0]['load']['targets'], {'high': [22, 45], 'medium': [10, 22], 'low': [0, 10]})   # from scales
        self.assertEqual(days[0]['load']['over_margin'], 15)
        self.assertTrue(all(d['activity_match'] is None for d in days))          # no recovery: grey, never invented
        self.assertEqual(S.daily_summary()['no_readiness_from'], 'Fitbit')
        # with WHOOP as main: Fitbit's own records still judged on Fitbit's targets when a day's load is filled from it
        ld = days[1]['load']   # a finished day (the newest one stopped syncing mid-day: Incomplete, #36)
        self.assertEqual(S.activity_match(30, 80, ld)['word'], 'Right amount')    # Ready: 22-45
        self.assertEqual(S.activity_match(55, 80, ld)['word'], 'A bit much')      # up to 15 over
        self.assertEqual(S.activity_match(61, 80, ld)['word'], 'Too much for today')
        self.assertEqual(S.activity_match(15, 80, ld)['word'], 'Room to push')
        self.assertEqual(S.activity_match(15, 80, ld)['target'], '22-45')

    def test_6_scale_rules_match_screen(self):
        import shutil as sh
        import subprocess
        node = sh.which('node')
        if not node:
            self.skipTest('node is not installed')
        words = ROOT / 'web' / 'words.js'
        loads = [None, {'scale_max': 21}, {'max': 21}, {'scale_max': 100}, {'scale_max': 10},
                 {'scale_max': 100, 'targets': {'high': [70, 90], 'medium': [40, 60], 'low': [0, 30]}},
                 {'unit': 'zone minutes', 'targets': {'high': [40, 60], 'medium': [20, 40], 'low': [0, 20]}}, {'label': 'Steps'},
                 {'max': None, 'scale_max': 60, 'unit': 'min', 'targets': {'high': [22, 45], 'medium': [10, 22], 'low': [0, 10]}, 'over_margin': 15}]
        grid = [(v / 2, r, i) for i in range(len(loads)) for v in range(0, 201, 3) for r in (0, 20, 33, 34, 50, 66, 67, 90)]
        js = subprocess.run([node, '-e', f"const W=require({json.dumps(str(words))});const L={json.dumps(loads)};"
                             f"process.stdout.write(JSON.stringify({json.dumps(grid)}.map(([v,r,i])=>{{const m=W.actMatch(v,r,L[i]===null?undefined:L[i]);"
                             f"return m?[m.band,W.targetText(W.recBand(r),L[i]===null?undefined:L[i])]:null}})))"],
                            check=True, capture_output=True, text=True).stdout
        light = {'green': 'hi', 'yellow': 'md', 'red': 'lo'}
        py = []
        for v, r, i in grid:
            m = self.S.activity_match(v, r, loads[i])
            py.append([light[m['colour']], m['target'].replace('-', '\u2013')] if m else None)
        self.assertEqual(json.loads(js), py)


class PresenceTest(unittest.TestCase):
    """0.10.1: a source that is not set up / disconnected, or no longer discovered (uninstalled), stops counting at
    once; its stored days are purged only after 24 h off in a row (a restart never wipes anything); when it is back
    Health reads it again from the start. WHOOP's rows are never touched while WHOOP is connected."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(ROOT / 'app'))
        import server
        cls.S = S = importlib.reload(server)
        cls.saved = (S.GRANTS_FILE, S.ENV_SOURCES, S.DATA, S.KNOWN)
        cls.tmp = Path(tempfile.mkdtemp())

    @classmethod
    def tearDownClass(cls):
        S = cls.S
        S.GRANTS_FILE, S.ENV_SOURCES, S.DATA, S.KNOWN = cls.saved
        S._PROBE.update(at=0, list=None)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        S = self.S
        self.whoop = Connector('wizard-whoop', 'WHOOP', 'whoop', 'Strain', 21, 10)
        self.oura = Connector('wizard-oura', 'Oura', 'oura', 'Activity', 100, 12)    # two days older than WHOOP's
        self.srv = {c.sid: serve(c.handler()) for c in (self.whoop, self.oura)}
        self.url = {sid: f'http://127.0.0.1:{s.server_address[1]}' for sid, s in self.srv.items()}
        S.DATA = self.tmp / ('data-' + self._testMethodName)
        self.grants = self.tmp / ('grants-' + self._testMethodName + '.json')
        S.GRANTS_FILE, S.ENV_SOURCES = str(self.grants), []
        S.KNOWN = [dict(k, base='http://127.0.0.1:9') for k in self.saved[3]]
        self.listed(['wizard-whoop', 'wizard-oura'])
        S.pull_all(force=True)

    def tearDown(self):
        for s in self.srv.values():
            s.shutdown(); s.server_close()

    def listed(self, ids):
        """What the App Manager grants: the providers installed right now."""
        self.grants.write_text(json.dumps({'provider_endpoints_all': {'slot:health-data': {i: self.url[i] for i in ids}}}))
        self.S._PROBE.update(at=0, list=None)

    def held(self, sid):
        c = self.S.db()
        try:
            return c.execute('SELECT COUNT(*) FROM days WHERE source=?', (sid,)).fetchone()[0]
        finally:
            c.close()

    def whoop_rows(self):
        c = self.S.db()
        try:
            return c.execute("SELECT date, data, pulled_at FROM days WHERE source='wizard-whoop' ORDER BY date").fetchall()
        finally:
            c.close()

    def age(self, sid, hours):
        """Pretend the source went off `hours` ago."""
        t = self.S._iso(self.S._now() - dt.timedelta(hours=hours))
        self.S._exec('UPDATE sources SET gone_since=? WHERE id=?', (t, sid))

    def src(self, sid):
        return next((x for x in self.S.sources_info()['sources'] if x['id'] == sid), None)

    def oldest(self):
        """The two oldest days only Oura has: the merged view shows them only while Oura counts."""
        return self.S.days_list({'from': (END - dt.timedelta(days=11)).isoformat(), 'to': (END - dt.timedelta(days=10)).isoformat()})['days']

    def test_1_disconnect(self):
        S = self.S
        S.set_primary({'id': 'wizard-oura'})
        self.assertEqual(S.daily_summary()['source'], 'wizard-oura')
        self.assertEqual(len(self.oldest()), 2)
        before = self.whoop_rows()
        for status in ('not_configured', 'disconnected'):
            self.oura.status = status
            S.pull_all(force=True)
            # stops counting at once: not the main source, nothing filled from it, its own read is empty
            self.assertEqual(S.daily_summary()['source'], 'wizard-whoop')
            self.assertEqual(self.oldest(), [])
            self.assertEqual(S.days_list({'source': 'wizard-oura'})['days'], [])
            self.assertTrue(all('wizard-oura' not in d['origins'].values() for d in S.days_list({})['days']))
            o = self.src('wizard-oura')
            self.assertEqual((o['days'], o['held_days'], o['installed']), (0, 12, True))
            self.assertIsNotNone(o['purge_at'])
            self.assertEqual(self.held('wizard-oura'), 12)            # kept for now
        self.assertEqual(S._setting('primary'), 'wizard-oura')        # the owner's pick is kept for when it is back
        self.age('wizard-oura', 23)
        S.pull_all(force=True)
        self.assertEqual(self.held('wizard-oura'), 12)                # under 24 h: still kept
        self.age('wizard-oura', 25)
        S.pull_all(force=True)
        self.assertEqual(self.held('wizard-oura'), 0)                 # purged
        self.assertEqual(self.src('wizard-oura')['state'], 'not_set_up')   # still listed: it is installed
        self.assertEqual(self.whoop_rows(), before)                   # WHOOP untouched throughout
        self.assertEqual(S.daily_summary()['source'], 'wizard-whoop')

    def test_2_uninstall(self):
        S = self.S
        S.set_primary({'id': 'wizard-oura'})
        before = self.whoop_rows()
        self.listed(['wizard-whoop'])                                  # Oura uninstalled
        self.srv['wizard-oura'].shutdown()
        S.pull_all(force=True)
        o = self.src('wizard-oura')
        self.assertEqual((o['installed'], o['state'], o['days'], o['held_days']), (False, 'not_installed', 0, 12))
        self.assertEqual(self.oldest(), [])
        self.assertEqual(S.daily_summary()['source'], 'wizard-whoop')
        self.age('wizard-oura', 25)
        S.pull_all(force=True)
        self.assertEqual(self.held('wizard-oura'), 0)
        self.assertIsNone(self.src('wizard-oura'))                     # forgotten entirely
        self.assertIsNone(S._setting('primary'))                       # its pick goes back to auto
        self.assertEqual(self.whoop_rows(), before)

    def test_3_brief_outage_keeps_data(self):
        S = self.S
        n = self.held('wizard-whoop')
        self.listed(['wizard-oura'])                                   # WHOOP restarting: not found for a moment
        S.pull_all(force=True)
        self.assertEqual(S.daily_summary()['source'], 'wizard-oura')   # its days are not used meanwhile
        self.assertEqual(self.held('wizard-whoop'), n)
        self.age('wizard-whoop', 2)
        S.pull_all(force=True)
        self.listed(['wizard-whoop', 'wizard-oura'])                   # back well inside 24 h
        self.whoop.calls.clear()
        S.pull_all()
        self.assertEqual(self.held('wizard-whoop'), n)                 # nothing was wiped
        self.assertEqual(S.daily_summary()['source'], 'wizard-whoop')
        self.assertIsNone(self.src('wizard-whoop')['off_since'])
        self.assertIn(('/api/days', {'changed_since': '', 'limit': '500'}), self.whoop.calls)   # read again from the start
        # Health's own restart: an off stamp from before is cleared by the first probe that finds the source
        self.age('wizard-whoop', 30)
        S._exec("UPDATE sources SET gone_since=NULL WHERE id='wizard-whoop'")
        S.pull_all(force=True)
        self.assertEqual(self.held('wizard-whoop'), n)

    def test_4_reconnect_repulls(self):
        S = self.S
        self.oura.status = 'not_configured'
        S.pull_all(force=True)
        self.age('wizard-oura', 25)
        S.pull_all(force=True)
        self.assertEqual(self.held('wizard-oura'), 0)
        self.oura.status = 'connected'                                 # set up again, same copy on the connector
        self.oura.calls.clear()
        S._PROBE.update(at=0, list=None)
        S.pull_all()
        self.assertEqual(self.held('wizard-oura'), 12)                 # everything read again, not just changes
        self.assertEqual(self.src('wizard-oura')['days'], 12)
        self.assertEqual(len(self.oldest()), 2)
        # reconnect inside 24 h: also read from the start
        self.oura.status = 'not_configured'
        S.pull_all(force=True)
        self.assertEqual(self.oldest(), [])
        self.oura.status = 'connected'
        self.oura.calls.clear()
        S._PROBE.update(at=0, list=None)
        S.pull_all()
        self.assertIn(('/api/days', {'changed_since': '', 'limit': '500'}), self.oura.calls)
        self.assertEqual(len(self.oldest()), 2)


class ReplyTest(unittest.TestCase):
    """Reply: the shown day as an unsent Chats draft (web/words.js dayContext, run in node; app.js wiring)."""
    words = Path(__file__).resolve().parent.parent / 'web' / 'words.js'

    def run_js(self, expr):
        return WordsTest.run_js(self, expr)

    def test_reply_day_context(self):
        # Reply: one day as plain text for an unsent Chats draft; the id stays inside the shell's [A-Za-z0-9_-]{1,128}
        day = {'date': '2026-11-03', 'source': 'wizard-whoop', 'readiness': {'score': 51}, 'hrv_ms': 41.2, 'resting_hr_bpm': 56,
               'spo2_pct': 96.4, 'skin_temp_c': 33.41, 'calories_kcal': 1840.6, 'steps': 4012,
               'load': {'value': 5.84, 'max': 21, 'scale_max': 21, 'label': 'Strain'},
               'sleep': {'asleep_h': 6 + 20 / 60, 'need_h': 583 / 60, 'need_parts': {'usual_h': 456 / 60}, 'deep_h': 1.5, 'rem_h': 1.25,
                         'light_h': 3.5, 'awake_h': 0.5, 'in_bed_h': 6.9, 'start': '2026-11-02T18:20:00Z', 'end': '2026-11-03T01:12:00Z'},
               'workouts': [{'sport': 'Running', 'start': '2026-11-03T10:00:00Z', 'end': '2026-11-03T10:42:00Z', 'minutes': 42,
                             'load': {'value': 9.8}, 'avg_hr_bpm': 148, 'distance_m': 7210}],
               'origins': {'steps': 'wizard-oura'}}
        c = self.run_js("W.dayContext(" + json.dumps(day) + ", {date: '2026-11-03', label: 'Tue, Nov 3', past: true, source: 'WHOOP',"
                        " names: {'wizard-oura': 'Oura'}, usual: {hrv: 48, rhr: 54}})")
        self.assertEqual(c['id'], 'day-2026-11-03')
        self.assertEqual(c['title'], 'Health: Tue, Nov 3')
        m = c['message']
        self.assertTrue(m.startswith('Health day: Tue, Nov 3 (2026-11-03, id day-2026-11-03, from WHOOP).'))
        for need in ('Activity: 5.8 out of 21 (Room to push, target 10\u201314 from recovery). 4.2 short of your target.',
                     '- Running, 10:00 UTC-10:42 UTC, 42 min, activity 9.8, average heart rate 148 bpm, 7.2 km',
                     'Recovery: 51% (So-so). Partly recovered. A normal day was fine. Your heart coped, but short sleep held this back.',
                     'Heart rate variability (HRV) 41 ms (usual 48), resting heart rate 56 bpm (usual 54), blood oxygen 96.4%',
                     'Sleep: 6h 20m asleep of 9h 43m needed (65%, Short). 3h 23m short: 1h 16m under a normal night',
                     'Need: usual 7h 36m + 2h 7m catch-up.', 'Night: fell asleep 18:20 UTC, woke 01:12 UTC, 6h 54m in bed.',
                     'Stages: Deep 1h 30m, Dreaming (REM) 1h 15m, Light 3h 30m, Awake 30m.', 'Moving: 1841 kcal burned, 4012 steps.',
                     'Filled from other sources: steps from Oura.'):
            self.assertIn(need, m)
        # an empty day still reads, and nothing outside the limits
        e = self.run_js("W.dayContext({}, {date: '2026-11-04'})")
        self.assertIn('Activity: none recorded.', e['message']); self.assertIn('Sleep: none recorded', e['message'])
        self.assertRegex(e['id'], r'^[A-Za-z0-9_-]{1,128}$')

    def test_reply_wiring(self):
        js = (ROOT / 'web' / 'app.js').read_text(); html = (ROOT / 'web' / 'index.html').read_text()
        self.assertIn('>Reply</button>', html)
        self.assertIn("typeof window.WizardApp?.nav?.openContextDraft === 'function'", js)
        self.assertIn("receipt?.kind !== 'unsent-draft' || receipt.sent !== false", js)
        handler = js[js.index("el('reply').onclick"):js.index('// ---------- the sources sheet')]
        self.assertNotIn('await', handler)                  # the draft opens synchronously inside the tap
        for gone in ('openThread', 'sessions', '/runs'):
            self.assertNotIn(gone, js)


class SnapshotTest(unittest.TestCase):
    """#39: the Snapshot maths (web/snapshot.js, run in node)."""

    def run_js(self, days, day, picked=False):
        """The rows by measure id, the night and the headline for `days` (date -> record)."""
        import subprocess
        code = ('const H = require(' + json.dumps(str(ROOT / 'web' / 'snapshot.js')) + ');'
                'const s = H.snapshot(' + json.dumps(days) + ',' + json.dumps(day) + ',' + json.dumps(picked) + ');'
                'console.log(JSON.stringify({night: s.night, text: H.headline(s.measures), rows: Object.fromEntries(s.measures.map(r => [r.m.id, r]))}))')
        return json.loads(subprocess.run(['node', '-e', code], capture_output=True, text=True, check=True).stdout)

    def days(self, n=40, **newest):
        out = {}
        for i in range(n):
            d = (END - dt.timedelta(days=i)).isoformat()
            out[d] = {'date': d, 'source': 'w', 'resting_hr_bpm': 50 + i % 3, 'hrv_ms': 60 + i % 5, 'skin_temp_c': 33.6 + (i % 3) / 10,
                      'skin_temp_delta_c': None, 'respiratory_rate': 15.0, 'sleep': {'asleep_h': 7}}
        out[END.isoformat()].update(newest)
        return out

    def test_deviation_range_and_date(self):
        s = self.run_js(self.days(resting_hr_bpm=58, hrv_ms=40, skin_temp_c=34.3), END.isoformat())
        r = s['rows']
        self.assertEqual({k: v['state'] for k, v in r.items()}, {'rhr': 'above', 'hrv': 'below', 'temp': 'above', 'breath': 'usual'})
        self.assertEqual((r['rhr']['lo'], r['rhr']['hi'], r['rhr']['date']), (49, 53, '2026-10-20'))
        self.assertEqual((r['temp']['value'], r['temp']['lo'], r['temp']['hi']), (0.6, -0.2, 0.2))   # a change, from the temperature itself
        self.assertEqual(s['text'], 'Outside your usual range: resting heart rate (above), HRV (below) and wrist temperature change (above).')
        self.assertEqual(self.run_js(self.days(), END.isoformat())['text'], 'All 4 readings are in your usual range.')
        # the edge of the range is still usual: judged on the numbers as shown
        self.assertEqual(self.run_js(self.days(resting_hr_bpm=53.4), END.isoformat())['rows']['rhr']['state'], 'usual')

    def night(self, **series):
        """The rows for the newest night; each list is newest first, a measure without one stays steady."""
        days = self.days(31)
        for i in range(31):
            d = days[(END - dt.timedelta(days=i)).isoformat()]
            d.update({'skin_temp_delta_c': 0.0, 'hrv_ms': 65}, **{k: v[i] for k, v in series.items()})
        return self.run_js(days, END.isoformat())['rows']

    NEW, OLD = [45, 44, 46, 43, 45, 47, 45, 44, 46, 45], [53, 50, 55, 57, 52, 54, 51, 56, 53, 50, 54, 52, 55, 57, 51, 53, 50, 52]
    TEMPS = [0.3, -0.6, 0.1, 0.7, -0.5, 0.0, 0.6, -0.7, 0.4, -0.4]

    def test_mixed_levels_and_ill_nights_do_not_stretch_usual(self):
        """#56: 60 bpm and +0.9 are off when the normal nights read 43-47, whatever an older level and ill nights say."""
        r = self.night(resting_hr_bpm=[60, 52, 49] + self.NEW + self.OLD, skin_temp_delta_c=[0.9] + self.TEMPS * 3)
        rhr, temp = r['rhr'], r['temp']
        self.assertEqual((rhr['state'], rhr['bit'], rhr['value'], rhr['mid'], rhr['lo'], rhr['hi']), ('above', False, 60, 45, 43, 47))
        # the 18 older nights count too, on the level he reads at now (#80)
        since = (END - dt.timedelta(days=12)).isoformat()
        self.assertEqual((rhr['used'], rhr['shifts']), (28, [{'source': 'w', 'by': -8, 'before': since}]))
        self.assertEqual((temp['state'], temp['hi']), ('above', 0.4))       # a wide spread, still never usual
        # the older level's noisy temperatures are left out with its heart rates: +0.9 is off, not a bit off
        r = self.night(resting_hr_bpm=[60, 52, 49] + self.NEW + self.OLD, skin_temp_delta_c=[0.9, 0.3, 0.2, 0.1, -0.1, 0.0, 0.2, -0.2, 0.1, 0.0, -0.1, 0.2, 0.0] + (self.TEMPS * 2)[:18])
        self.assertEqual((r['temp']['state'], r['temp']['bit'], r['temp']['used']), ('above', False, 10))
        # ill nights among the normal ones, on the same level: left out for every measure
        ill = [60, 47, 45] + [58, 57, 59, 58] + (self.NEW * 3)[:24]
        r = self.night(resting_hr_bpm=ill, hrv_ms=[65, 65, 65] + [64] * 4 + [65] * 24)
        self.assertEqual((r['rhr']['mid'], r['rhr']['hi'], r['rhr']['used'], r['hrv']['used']), (45, 47, 24, 24))
        self.assertEqual(r['rhr']['shifts'], [])

    def test_a_bit_off_then_off(self):
        at = lambda v, spread=self.NEW: (lambda r: (r['state'], r['bit']))(self.night(resting_hr_bpm=[v] + (spread * 4)[:30])['rhr'])
        self.assertEqual([at(v) for v in (43, 45, 47, 48, 49, 50, 42, 40)],
                         [('usual', False)] * 3 + [('above', True)] * 2 + [('above', False), ('below', True), ('below', False)])
        wide = [38, 52, 45, 40, 50, 45, 37, 53, 44, 46]                      # one spread is more than 5 bpm: +5 is still not usual
        self.assertEqual([at(v, wide) for v in (49, 50)], [('usual', False), ('above', True)])
        temp = lambda v: self.night(skin_temp_delta_c=[v] + self.TEMPS * 3)['temp']['state']
        self.assertEqual((temp(0.4), temp(0.5)), ('usual', 'above'))

    def test_a_long_illness_is_not_the_new_usual(self):
        normal = self.NEW * 3
        for ill in (5, 9, 12):
            r = self.night(resting_hr_bpm=([60, 59, 61, 60] * 3)[:ill] + normal[:31 - ill])['rhr']
            self.assertEqual((r['state'], r['mid']), ('above', 45), ill)
        # it holds for more than two weeks: this is his level now
        r = self.night(resting_hr_bpm=[60, 59, 61, 60] * 5 + normal[:11])['rhr']
        self.assertEqual((r['state'], r['mid']), ('usual', 60))

    def every(self, look, nights=200, noop=14, whoop=52):
        """#77: NOOP nights (temperature change) after WHOOP nights (the temperature) of one strap; the page's `look` at them."""
        days = {}
        for i in range(nights):
            d = (END - dt.timedelta(days=i)).isoformat()
            days[d] = {'date': d, 'source': 'noop', 'hrv_ms': 60 + i % 5, 'respiratory_rate': 15.0}
            days[d].update({'resting_hr_bpm': 45 + i % 3, 'skin_temp_delta_c': (i % 3 - 1) / 10} if i < noop else
                           {'resting_hr_bpm': whoop + i % 3, 'skin_temp_c': 33.6 + (i % 3 - 1) / 10,
                            'origins': {k: 'whoop' for k in ('resting_hr_bpm', 'hrv_ms', 'respiratory_rate', 'skin_temp_c')}})
        code = ('const H = require(' + json.dumps(str(ROOT / 'web' / 'snapshot.js')) + '), days = ' + json.dumps(days) + ', day = ' + json.dumps(END.isoformat())
                + ', every = { noop: days, whoop: days }; console.log(JSON.stringify(' + look + '))')
        return json.loads(subprocess.run(['node', '-e', code], capture_output=True, text=True, check=True).stdout)

    def test_all_history_is_one_usual_across_both_apps(self):
        at = lambda **k: {r['m']['id']: r for r in self.every('H.snapshot(days, day, false, every).measures', **k)}
        every = at(whoop=45)
        self.assertEqual({k: r['used'] for k, r in every.items()}, dict.fromkeys(('rhr', 'hrv', 'temp', 'breath'), 197))  # all but the latest 2
        self.assertEqual((every['temp']['mid'], every['temp']['lo'], every['temp']['hi']), (0, -0.2, 0.2))    # 33.6 is WHOOP's own middle
        # about the same level: joined as they are, and nothing is left out for being old
        r = at(noop=60, whoop=46)['rhr']
        self.assertEqual((r['mid'], r['used'], r['shifts']), (47, 197, []))

    def test_two_apps_at_different_levels_are_lined_up(self):
        """#80: WHOOP reads 52-54 and NOOP 45-47 on one strap: WHOOP's nights move onto NOOP's scale, per reading."""
        rows = "H.snapshot(days, day, false, every).measures"
        rhr, hrv, _, breath = self.every(rows)
        self.assertEqual((rhr['state'], rhr['mid'], rhr['lo'], rhr['hi'], rhr['used']), ('usual', 46, 44, 48, 197))
        self.assertEqual((rhr['shifts'], hrv['shifts'], breath['shifts']), ([{'source': 'whoop', 'by': -7, 'before': None}], [], []))
        self.assertEqual(self.every("H.usualOf('rhr', days, day, every)"), 46)                    # the Recovery card agrees
        ill = self.every("(days[day].resting_hr_bpm = 59, " + rows + "[0])")
        self.assertEqual((ill['state'], ill['bit'], round(ill['swing'], 1)), ('above', False, 6.5))
        # HRV and breathing rate too
        move = "(Object.values(days).forEach(d => { if (d.origins) { d.hrv_ms -= 20; d.respiratory_rate += 2; } }), " + rows + ")"
        _, hrv, _, breath = self.every(move)
        self.assertEqual((hrv['mid'], hrv['shifts'][0]['by'], breath['mid'], breath['shifts'][0]['by']), (62, 20, 15, -2))

    def test_an_app_that_holds_nights_at_the_old_level_still_lines_up(self):
        """#80: NOOP itself sent 12 nights at WHOOP's level before its own start; they do not pull its middle up."""
        early = "Object.keys(days).sort().slice(-26, -14).forEach(d => { delete days[d].origins; })"
        r = self.every("(" + early + ", H.snapshot(days, day, false, every).measures[0])")
        self.assertEqual((r['state'], r['mid'], r['used']), ('usual', 46, 197))
        self.assertEqual({(x['source'], x['by'], x['before']) for x in r['shifts']}, {('whoop', -7, None), ('noop', -7, '2026-10-07')})

    def test_a_level_that_is_not_known_yet_is_left_out(self):
        rows = "H.snapshot(days, day, false, every).measures[0]"
        few = self.every(rows, noop=5)                                        # 4 earlier nights from the app he uses now
        self.assertEqual((few['state'], few['nights']), ('learning', 4))
        self.assertEqual(self.every(rows, nights=20)['used'], 11)             # 6 WHOOP nights: only NOOP's own count

    def test_all_history_keeps_its_rules(self):
        # an ill night long ago is left out for every reading
        r = self.every("(days['2026-06-01'].resting_hr_bpm = 70, H.snapshot(days, day, false, every).measures.map(r => r.used))", whoop=45)
        self.assertEqual(r, [196] * 4)
        # too few temperatures to know WHOOP's middle: they are left out, never compared as 33.6 against 0.1
        temp = "H.snapshot(days, day, false, every).measures[2]"
        self.assertEqual(self.every(temp, nights=20)['used'], 11)
        self.assertEqual(self.every(temp, nights=30, noop=0)['mid'], 0)
        # a source without its own nights is still learning
        self.assertEqual(self.every("H.snapshot(days, day, false, {}).measures[0]")['state'], 'learning')

    def test_other_cards_use_the_same_usual(self):
        days = self.days(31)
        for i, v in enumerate([60, 52, 49] + self.NEW + self.OLD):
            days[(END - dt.timedelta(days=i)).isoformat()]['resting_hr_bpm'] = v
        code = ('const H = require(' + json.dumps(str(ROOT / 'web' / 'snapshot.js')) + '), days = ' + json.dumps(days) + ';'
                "console.log(JSON.stringify([H.usualOf('rhr', days, '2026-10-20'), H.usualOf('rhr', {}, '2026-10-20'), H.usualOf('rhr', days, '2026-09-22')]))")
        out = json.loads(subprocess.run(['node', '-e', code], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(out, [45, None, None])                              # none yet: no reading, or still learning

    def test_missing_is_never_normal(self):
        days = self.days(hrv_ms=None, respiratory_rate=None)
        s = self.run_js(days, END.isoformat())
        self.assertEqual(s['rows']['hrv']['state'], 'missing')
        self.assertEqual((s['rows']['hrv']['last']['date'], s['rows']['hrv']['last']['value']), ('2026-10-19', 61))
        self.assertEqual(s['text'], 'In your usual range: resting heart rate and wrist temperature change. No reading: HRV and breathing rate.')
        for d in days.values():
            d['hrv_ms'] = None
        self.assertIsNone(self.run_js(days, END.isoformat())['rows']['hrv']['last'])
        # breathing rate that only sits in the sleep record counts as a reading
        days[END.isoformat()]['sleep']['respiratory_rate'] = 15.2
        self.assertEqual(self.run_js(days, END.isoformat())['rows']['breath']['value'], 15.2)

    def test_which_night(self):
        gone = dict(resting_hr_bpm=None, hrv_ms=None, skin_temp_c=None, respiratory_rate=None, sleep=None)
        # activity only so far, or a night still being scored: the newest night that is in; a picked day stays that day
        self.assertEqual(self.run_js(self.days(**gone), '2026-10-20')['night'], '2026-10-19')
        self.assertEqual(self.run_js(self.days(**dict(gone, sleep={'asleep_h': 7}, readiness={'state': 'pending'})), '2026-10-20')['night'], '2026-10-19')
        picked = self.run_js(self.days(**gone), '2026-10-20', True)
        self.assertEqual((picked['night'], picked['rows']['rhr']['state']), ('2026-10-20', 'missing'))
        # slept, but the wearable sent no readings: that night, all missing
        self.assertEqual(self.run_js(self.days(**dict(gone, sleep={'asleep_h': 7})), '2026-10-20')['rows']['hrv']['state'], 'missing')
        self.assertIsNone(self.run_js({}, '2026-10-20')['night'])

    def test_learning_and_other_wearables(self):
        s = self.run_js(self.days(7), END.isoformat())
        self.assertEqual((s['rows']['rhr']['state'], s['rows']['rhr']['nights']), ('learning', 6))
        self.assertEqual(self.run_js(self.days(8), END.isoformat())['rows']['rhr']['state'], 'usual')
        # a reading another wearable filled in is never compared with the main one's nights
        s = self.run_js(self.days(hrv_ms=30, origins={'hrv_ms': 'o'}), END.isoformat())
        self.assertEqual((s['rows']['hrv']['state'], s['rows']['hrv']['nights'], s['rows']['hrv']['source']), ('learning', 0, 'o'))
        # a source's own temperature change is used as it is, not mixed with bare temperatures
        days = self.days()
        for d in days.values():
            d['skin_temp_delta_c'] = 0.1
        days[END.isoformat()]['skin_temp_delta_c'] = -0.8
        t = self.run_js(days, END.isoformat())['rows']['temp']
        self.assertEqual((t['value'], t['state'], t['lo'], t['hi']), (-0.8, 'below', -0.1, 0.3))

    def test_direction(self):
        days = self.days()
        self.assertEqual(self.run_js(days, END.isoformat())['rows']['rhr']['direction'], 'steady')
        for i, v in enumerate((56, 55, 54)):
            days[(END - dt.timedelta(days=i)).isoformat()]['resting_hr_bpm'] = v
        self.assertEqual(self.run_js(days, END.isoformat())['rows']['rhr']['direction'], 'rising')
        for i in (1, 2):
            days[(END - dt.timedelta(days=i)).isoformat()]['resting_hr_bpm'] = None
        row = self.run_js(days, END.isoformat())['rows']['rhr']
        self.assertIsNone(row['direction'])
        self.assertEqual(row['line'][-3:-1], [None, None])     # nights without a reading stay gaps


class TabsTest(unittest.TestCase):
    """#43, #45: the four tabs' switch, and what Blood and Fitness show in them (web/tabs.js, run in node with a tiny page)."""

    def test_switch_is_gone_and_its_stored_value_cleared(self):
        sys.path.insert(0, str(ROOT / 'app'))
        import server as S
        self.assertNotIn('tabs', [x['id'] for x in S.SWITCHES])
        self.assertIn('tabs', S.RETIRED_SWITCHES)
        old = S.switch_on
        try:
            S.switch_on = lambda i: False
            st = S.status_info()
            self.assertNotIn('tabs', st)
            self.assertNotIn('snapshot', st)
        finally:
            S.switch_on = old

    PAGE = """
    const node = (tag, cls, text) => ({ tag, cls, text, kids: [], append(...x) { this.kids.push(...x); }, get children() { return this.kids; },
      querySelector(c) { return this.kids.find(k => '.' + k.cls === c); } });
    const h = node, DASH = '-', num = v => typeof v === 'number', cap = x => x, fmtV = String, fmtD = String, dayName = String, short = String;
    const BCLS = {}, BWORD = {}, trend = () => null, trendLine = () => h('svg'), labList = () => h('lab'), ageCard = () => h('age'), actions = () => h('actions');
    const profileForm = () => h('form'), fillRows = (dl, rows) => { dl.rows = rows; }, join = xs => xs.join(', '), s = () => h('svg');
    const words = n => (typeof n === 'string' ? [n] : [...(n.text ? [n.text] : []), ...n.kids.flatMap(words)]).map(t => t.trim()).filter(Boolean);
    const all = (n, tag) => typeof n === 'string' ? [] : [...(n.tag === tag ? [n] : []), ...n.kids.flatMap(k => all(k, tag))];
    let sheet = null, sel = null, BY = {}, FIT = null, B = null, ST = null, EVERY = null; const hasData = () => true, srcName = String, closeSheet = () => {}, inkFor = () => '';
    const openSheet = (t, n) => { sheet = [t, n]; };
    const takeCard = t => h('section', 'take', t), HealthTakeaway = { fitness: () => 'fit words', blood: () => 'blood words' };
    """

    def run_js(self, look, page=None):
        code = (page or self.PAGE) + ''.join((ROOT / 'web' / f).read_text().replace("'use strict';", '', 1) for f in ('snapshot.js', 'tabs.js')) + look
        return json.loads(subprocess.run(['node', '-e', code], capture_output=True, text=True, check=True).stdout)

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_blood_lists_every_result_with_what_is_off_first(self):
        """Every result is in the open with value, unit, range, date and status; a tap shows its history."""
        out = self.run_js("""
        const M = (id, colour, core) => ({ id, name: id, gloss: '', usual: '1-2 u', unit: 'u', colour, core, latest: colour === 'grey' ? null : { value: 3, date: 'd2' },
          history: colour === 'grey' ? [] : [{ value: 1, date: 'd1', colour: 'green' }, { value: 3, date: 'd2', colour }] });
        B = { has_results: true, biological_age: { available: true, biological_age: 36.6, real_age: 42.6, difference: -6, date: 'd2' }, markers: [M('g1', 'green'), M('y1', 'yellow'), M('g2', 'green'), M('r1', 'red'), M('n1', 'grey', true), M('n2', 'grey')] };
        const [left, right] = bloodRows(), rows = all(right, 'li');
        all(rows[0], 'button')[0].onclick();
        const history = sheet[1].find(n => n.tag === 'dl').rows; all(left, 'button')[0].onclick();
        console.log(JSON.stringify({ say: words(left)[0], note: words(right).at(-1), rows: rows.map(words), folds: all(right, 'details').length, history, add: sheet[1][0].tag }));
        """)
        self.assertEqual(out['say'], 'blood words')       # the takeaway card, then the rows
        self.assertEqual([r[0] for r in out['rows']], ['r1', 'y1', 'g1', 'g2', 'n1', 'Biological age'])
        self.assertEqual(out['rows'][0], ['r1', 'Range 1-2 u \u00b7 d2', '3', 'u', 'Out of range'])
        self.assertEqual([r[-1] for r in out['rows'][1:]], ['Borderline', 'In range', 'In range', 'No result yet', '6 years younger'])
        self.assertEqual(out['rows'][-1][1:3], ['Real age 43 \u00b7 d2', '37'])
        self.assertEqual(out['folds'], 0)
        self.assertIn('No result yet for n2.', out['note'])
        self.assertEqual(out['history'], [['d2', '3 u', 'Out of range'], ['d1', '1 u', 'In range']])
        self.assertEqual(out['add'], 'actions')

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_snapshot_rows_say_how_far_from_usual_and_leave_the_goal_to_activity(self):
        """Every reading in the open with its distance from usual, date and status; the two-week line behind a tap."""
        days = SnapshotTest().days(resting_hr_bpm=58, hrv_ms=62, respiratory_rate=None)
        look = """
        const rec4 = () => ({}), recov = () => null;
        const focusOf = m => m === 'activity' ? { value: '14', of: 'active minutes', chip: 'Room to push', say: '8 to go' } : { value: '71%', say: '' };
        BY = DAYS; const rows = all(snapRows(module.exports.snapshot(DAYS, DAY, false), DAY, false), 'li'), out = rows.map(words);
        const taps = rows.slice(0, 4).map(r => { all(r, 'button')[0].onclick(); return sheet[1].flatMap(words); });
        console.log(JSON.stringify({ rows: out, taps, line: all(rows[0], 'svg').length }));
        """
        out = self.run_js('const DAYS = ' + json.dumps(days) + ', DAY = ' + json.dumps(END.isoformat()) + ';' + look)
        day, before = END.isoformat(), (END - dt.timedelta(days=1)).isoformat()
        self.assertEqual(out['rows'], [
            ['Resting heart rate', '3.5\u00d7 your normal swing \u00b7 ' + day, '58', 'bpm', 'Off, above'],
            ['Heart rate variability (HRV)', 'Same as your usual \u00b7 ' + day, '62', 'ms', 'In usual range'],
            ['Wrist temperature change', 'Within your normal swing \u00b7 ' + day, out['rows'][2][2], '\u00b0C', 'In usual range'],
            ['Breathing rate', 'Last: 15.0 per min, ' + before, '-', 'No reading'],
            ['Activity vs recovery', day, '14', 'active minutes', 'Recovery 71%']])
        self.assertEqual(out['line'], 5)                                          # the test's svg stub ignores tag names
        self.assertIn('Your usual is 49 to 53 bpm, based on 37 normal nights', out['taps'][0][0])
        self.assertIn('+7 vs your usual 51. Your normal swing from night to night is about 2.0 bpm.', out['taps'][0][1])
        self.assertIn('Your usual is 14.5 to 15.5 per min', out['taps'][3][0])

    SWING = """
        const rec4 = () => ({}), recov = () => null, focusOf = () => ({ value: '', say: '' });
        s = (tag, attrs) => { const n = h(tag, attrs.class); n.at = attrs; return n; };
        const rows = all(snapRows(module.exports.snapshot(DAYS, DAY, false), DAY, false), 'li').slice(0, 4);
        all(rows[0], 'button')[0].onclick();
        console.log(JSON.stringify({ rows: rows.map(r => words(r)[1]), bars: rows.map(r => { const b = all(r, 'svg').find(x => (x.cls || '').startsWith('hl-swing')); return b && b.kids.map(k => [k.cls || k.tag, k.at.cx || k.at.x, k.at.width]); }), tap: sheet[1].flatMap(words) }));
        """

    def swing(self, days):
        code = 'const DAYS = ' + json.dumps(days) + ', DAY = ' + json.dumps(END.isoformat()) + ';' + self.SWING
        return self.run_js(code, page=self.PAGE.replace(", s = () => h('svg');", "; let s = () => h('svg');"))

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_snapshot_swing_says_how_much_a_reading_matters(self):
        """#72, on for everyone: the distance in the owner's own swings, on a bar with one scale for every row."""
        day = ' \u00b7 ' + END.isoformat()
        out = self.swing(SnapshotTest().days(resting_hr_bpm=59, hrv_ms=22, respiratory_rate=None))
        rows, bars = out['rows'], out['bars']
        self.assertEqual(rows[:3], ['4\u00d7 your normal swing' + day, '10\u00d7 your normal swing' + day, 'Within your normal swing' + day])
        self.assertIsNone(bars[3])                                                # no reading: no bar
        # 51 +/- 2 is normal, +/- 4 a bit off; the bar runs to eight swings each side
        self.assertEqual(bars[0], [['is-line', 0, '100%'], ['is-bit', '37.5%', '25.0%'], ['is-usual', '43.8%', '12.5%'], ['circle', '75.0%', None]])
        self.assertEqual(bars[1][3], ['svg', '0.0%', None])                       # past the end: an arrow there
        self.assertIn('+8 vs your usual 51. Your normal swing from night to night is about 2.0 bpm.', out['tap'][1])

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_snapshot_swing_draws_no_bar_before_it_knows_the_spread(self):
        out = self.swing(SnapshotTest().days(4))
        self.assertEqual(out['rows'][0], 'Too few nights yet (3 of 7) \u00b7 ' + END.isoformat())
        self.assertEqual(out['bars'], [None] * 4)

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_snapshot_swing_never_calls_a_capped_rise_normal(self):
        """A temperature rise of 0.5 is never usual, also when his nights vary more than that."""
        days = SnapshotTest().days()
        for i, d in enumerate(sorted(days)):
            days[d]['skin_temp_delta_c'] = (-0.8, 0.0, 0.8)[i % 3]
        days[END.isoformat()]['skin_temp_delta_c'] = 0.5
        self.assertRegex(self.swing(days)['rows'][2], r'^0\.\d\u00d7 your normal swing, but high')

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_snapshot_says_how_many_nights_the_usual_comes_from(self):
        look = """
        const days = %s, S = module.exports.snapshot(days, '2026-10-20', false);
        all(snapRow(S.measures[0], false), 'button')[0].onclick();
        console.log(JSON.stringify([snapNights(S).map(words), words(sheet[1][0])[0]]));
        """
        days = SnapshotTest().days(60)
        days['2026-09-01']['hrv_ms'] = None
        foot, sheet = self.run_js(look % json.dumps(days))
        self.assertEqual(foot, [['Your usual is based on 56 to 57 normal nights.']])
        self.assertIn('based on 57 normal nights: all that Health has from the same wearable.', sheet)
        # another app's older nights at another level: the note says they were moved, the sheet by how much (#80)
        for d in sorted(days)[:40]:
            days[d].update(resting_hr_bpm=days[d]['resting_hr_bpm'] + 8, origins={'resting_hr_bpm': 'WHOOP'})
        foot, sheet = self.run_js(look % json.dumps(days))
        self.assertEqual(foot, [['Your usual is based on 56 to 57 normal nights, older WHOOP nights adjusted to match w.']])
        self.assertIn('older WHOOP nights adjusted by \u22128 bpm to match w.', sheet)

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_fitness_rows_say_unit_kind_and_window_and_what_is_missing(self):
        rows = lambda fit: self.run_js("FIT = " + json.dumps(fit) + "; console.log(JSON.stringify(fitRows().flatMap(n => all(n, 'li')).map(words)));")
        trend = {'avg7': 53.6, 'avg30': 52.2, 'unit': 'bpm'}
        full = {'to': '2026-10-20', 'sex': 'male', 'birth_date': '1984-05-01', 'resting_hr': trend, 'hrv': dict(trend, avg7=None, unit='ms'),
                'vo2max': {'value': 44.5, 'unit': 'ml/kg/min', 'kind': 'estimate', 'days': 28, 'age': 32.1, 'real_age': 42.6, 'note': ''}}
        vo2, rhr, hrv = rows(full)
        self.assertEqual(vo2, ['VO\u2082 max', '30-day median, 28 readings', '44.5', 'ml/kg/min', 'Estimated'])
        self.assertEqual(rhr, ['Resting heart rate', '7-day average \u00b7 30-day 52 bpm', '54', 'bpm'])
        self.assertEqual(hrv[1:], ['30-day average 52 ms', '-', 'No reading this week'])       # never an old number as this week's
        self.assertEqual(rows(dict(full, vo2max=dict(full['vo2max'], kind='measured')))[0][-1], 'Measured')
        none = {'avg7': None, 'avg30': None, 'unit': 'bpm'}
        for r in rows(dict(full, vo2max=None, resting_hr=none, hrv=none)):
            self.assertEqual(r[1:], ['None in the last 30 days', '-', 'No reading'])


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class TakeawayTest(unittest.TestCase):
    """wizard-os#1867: the one takeaway on top of Snapshot, Fitness and Blood (web/takeaway.js, run in node)."""

    def say(self, call):
        code = 'const T = require(' + json.dumps(str(ROOT / 'web' / 'takeaway.js')) + '); console.log(JSON.stringify(' + call + '))'
        return json.loads(subprocess.run(['node', '-e', code], capture_output=True, text=True, check=True).stdout)

    def snap(self, when='today', last=True, bits=(), trend=None, **states):
        rows = [{'m': {'id': k}, 'state': states.get(k, 'usual'), 'bit': k in bits, 'last': {} if last else None, 'need': 7} for k in ('rhr', 'hrv', 'temp', 'breath')]
        trend = dict({'nights': 1, 'after': 0, 'way': None, 'better': 0}, **(trend or {}))
        return self.say('T.snapshot(' + json.dumps({'night': '2026-10-20', 'measures': rows, 'trend': trend}) + ',' + json.dumps(when) + ", 'Tue')")

    ILL = dict(rhr='above', temp='above', hrv='below')

    def test_snapshot_says_what_the_rows_cannot(self):
        # #69: the picture, how long, which way and what to do; the readings are listed right under it
        o = self.snap(trend={'nights': 3, 'way': 'worse'}, **self.ILL)
        self.assertEqual((o['cls'], o['value'], o['unit'], o['chip']), ('c-md', '3', 'of 4 unusual', 'Rest, skip training'))
        self.assertEqual(o['say'], 'Your body is still fighting something: 3rd night off, worse than yesterday.')
        o = self.snap(trend={'nights': 4, 'way': 'better', 'better': 2}, **self.ILL)
        self.assertEqual((o['chip'], o['say']), ('Go easier', 'Your body is still fighting something: 4th night off, improving for 2 nights.'))
        self.assertIn('11th night off, no better yet.', self.snap(trend={'nights': 11, 'way': 'same'}, **self.ILL)['say'])
        self.assertEqual(self.snap(**self.ILL)['say'], 'Your body may be fighting something.')
        # without a rise in temperature or breathing it is not called an illness
        o = self.snap(rhr='above', hrv='below', trend={'way': 'worse'})
        self.assertEqual((o['chip'], o['say']), ('Go easier', 'Your body is under stress, worse than yesterday.'))
        # a bit off is said as such, and only a reading that is well off asks for rest (#56)
        o = self.snap(bits=('rhr', 'temp'), rhr='above', temp='above', trend={'nights': 2, 'way': 'better', 'better': 1})
        self.assertEqual((o['chip'], o['say']), ('Don\u2019t push it', 'Your body is still slightly off its usual: 2nd night off, better than yesterday.'))

    def test_snapshot_names_a_reading_only_when_it_stands_out(self):
        self.assertEqual(self.snap(temp='above')['say'], 'Only your wrist temperature is up.')
        o = self.snap(bits=('hrv',), hrv='below', trend={'nights': 0, 'way': 'worse'})
        self.assertEqual((o['chip'], o['say']), ('Carry on', 'Only your HRV is a bit down, worse than yesterday.'))
        self.assertEqual(self.snap(bits=('hrv',), hrv='below', trend={'nights': 0, 'after': 3})['say'], 'Nearly back to your usual after 3 nights off.')
        # the good side of usual never asks for rest
        o = self.snap(rhr='below', hrv='above', trend={'nights': 0})
        self.assertEqual((o['chip'], o['say']), ('Carry on', 'Unusual, but nothing that points to stress or illness.'))
        o = self.snap(trend={'nights': 0})
        self.assertEqual((o['cls'], o['value'], o['say']), ('c-hi', 'All usual', 'Nothing unusual overnight, so follow your Activity target.'))
        self.assertEqual(self.snap(trend={'nights': 0, 'after': 1})['say'], 'Back to your usual after 1 night off. Follow your Activity target.')

    @staticmethod
    def nights(levels):
        """40 steady nights; `levels` says how ill the newest are (0 none, 3 clearly), newest first; None = not worn."""
        out = {}
        for i in range(40):
            x, d = levels[i] if i < len(levels) else 0, (END - dt.timedelta(days=i)).isoformat()
            if x is not None:
                out[d] = {'date': d, 'source': 'w', 'resting_hr_bpm': 50 + i % 3 + 4 * x, 'hrv_ms': 62 + i % 5 - 8 * x, 'skin_temp_delta_c': .3 * x,
                          'respiratory_rate': 15.0, 'sleep': {'asleep_h': 7}}
        return out

    def trend(self, levels):
        t = self.say('require(' + json.dumps(str(ROOT / 'web' / 'snapshot.js')) + ').snapshot(' + json.dumps(self.nights(levels)) + ',' + json.dumps(END.isoformat()) + ').trend')
        return t['nights'], t['after'], t['way'], t['better']

    def test_trend_counts_the_nights_and_the_way(self):
        self.assertEqual(self.trend([3, 2, 2]), (3, 0, 'worse', 0))
        self.assertEqual(self.trend([1.5, 2.5, 3.5, 3.5]), (4, 0, 'better', 2))
        self.assertEqual(self.trend([3, 3]), (2, 0, 'same', 0))
        self.assertEqual(self.trend([3]), (1, 0, 'worse', 0))
        self.assertEqual(self.trend([0, 3, 3]), (0, 2, 'better', 1))
        self.assertEqual(self.trend([]), (0, 0, 'same', 0))
        # a night without readings is never counted or compared with
        self.assertEqual(self.trend([3, None, 3]), (1, 0, None, 0))

    def card(self, newest, when='today'):
        """The trend and the card of the newest night. `newest`: (rhr, hrv, temp, breath) per night, newest first, over 40 usual
        nights (resting HR 42 to 48, temperature -0.6 to +0.4, breathing 13.2 to 14.2); None leaves a reading out."""
        z, days = (-1.4, .2, 1.1, -.6, 0, 1.3, -1.0, .6, -.2), {}
        for i in range(45):
            d = (END - dt.timedelta(days=i)).isoformat()
            v = newest[i] if i < len(newest) else (45 + 3 * z[i % 9], 55 + 6 * z[(i + 2) % 9], -.1 + .5 * z[(i + 4) % 9], 13.7 + .5 * z[(i + 7) % 9])
            days[d] = dict(zip(('resting_hr_bpm', 'hrv_ms', 'skin_temp_delta_c', 'respiratory_rate'), v), date=d, source='w', sleep={'asleep_h': 7})
        S = 'require(' + json.dumps(str(ROOT / 'web' / 'snapshot.js')) + ').snapshot(' + json.dumps(days) + ',' + json.dumps(END.isoformat()) + ')'
        return self.say('(S => [S.trend, T.snapshot(S, ' + json.dumps(when) + ", 'Tue')])(" + S + ')')

    CALM, D25, D26, D27 = (45, 55, -.1, 13.7), (51, 53, -.93, 12.6), (60, 43.6, .9, 14.6), (58, 45.7, 2.05, 16.6)

    def test_nights_off_are_counted_as_the_rows_judge_them(self):
        # #83: temperature and breathing below usual are off too, so the count starts there
        t, o = self.card([self.D27, self.D26, self.D25])
        self.assertEqual((t['nights'], t['way']), (3, 'mixed'))
        self.assertEqual((o['chip'], o['say']), ('Rest, skip training', 'Fighting something, 3rd night off: heart steadier, temperature and breathing higher.'))
        self.assertEqual(self.card([self.D25])[0]['nights'], 1)
        # one reading a bit off is noise, and a calm heart is a good night, however far from usual
        self.assertEqual(self.card([self.D27, (45, 55, -.8, 13.7)])[0]['nights'], 1)
        self.assertEqual(self.card([self.D27, (36, 80, -.1, 13.7)])[0]['nights'], 1)
        self.assertEqual(self.card([(45, 55, -1.5, 12.3), self.D26])[1]['say'], '2nd night off, but nothing that points to stress or illness.')

    def test_worse_or_better_only_when_most_readings_agree(self):
        way = lambda *n: (lambda t: (t['way'], t['better']))(self.card(list(n))[0])
        self.assertEqual(way((60, 40, 1.5, 15.5), (55, 47, .8, 14.7)), ('worse', 0))
        self.assertEqual(way((55, 47, .8, 14.7), (60, 40, 1.5, 15.5), (65, 33, 2.2, 16.3)), ('better', 2))
        self.assertEqual(way((60, 40, 1.5, 15.5), (60, 40, 1.5, 15.5)), ('same', 0))
        # two far worse and two the same is not most of them, nor is one that jumped (the average would say worse)
        self.assertEqual(way((60, 40, 3, 18), (60, 40, 1.5, 15.5)), ('mixed', 0))
        self.assertEqual(self.card([(56, 46, 4, 15), (60, 40, 1.5, 16)])[0]['way'], 'better')
        # readings within usual on both nights have no say, unless one that is off went the other way
        self.assertEqual(way((60, 40, -.1, 13.7), (55, 47, -.1, 13.7)), ('worse', 0))
        self.assertEqual(way((58, 53, 2.05, 16.6), (60, 53, .9, 14.6)), ('mixed', 0))
        # a reading within usual on both nights did not move
        self.assertEqual(self.card([(60, 60, -.1, 13.7), (60, 50, -.1, 13.7)])[0]['moves'], [])

    def test_a_mixed_night_says_what_moved(self):
        say = lambda moves, when='today', **kw: self.snap(when=when, trend={'nights': 3, 'way': 'mixed', 'moves': [dict(zip(('id', 'way', 'up'), m)) for m in moves]}, **(kw or self.ILL))['say']
        self.assertEqual(say([('rhr', 'worse', True), ('hrv', 'better', True), ('temp', 'better', False), ('breath', 'worse', True)]),
                         'Fighting something, 3rd night off: heart rate, HRV and breathing higher, temperature closer to usual.')
        self.assertEqual(say([('hrv', 'worse', False), ('temp', 'better', False)], 'picked'), 'Fighting something, 3rd night off: heart less steady, temperature closer to usual.')
        # the one reading that stands out is not named twice
        self.assertEqual(say([('rhr', 'better', False), ('hrv', 'worse', False)], hrv='below'), 'Only your HRV is down, 3rd night off: heart steadier.')
        self.assertEqual(say([('hrv', 'worse', False)], hrv='below'), 'Only your HRV is down: 3rd night off, further from usual than yesterday.')

    def test_snapshot_never_shows_missing_as_normal(self):
        o = self.snap(temp='missing')
        self.assertNotIn('cls', o)
        self.assertEqual((o['value'], o['unit'], o['say']), ('3', 'of 4 usual', 'No reading for wrist temperature. The rest is as usual.'))
        o = self.snap(temp='missing', breath='learning')
        self.assertNotIn('cls', o)
        self.assertEqual((o['value'], o['unit']), ('2', 'of 4 usual'))
        self.assertEqual(o['say'], '2 readings are missing or still learning your usual. The rest is as usual.')
        gone = dict(rhr='missing', hrv='missing', temp='missing', breath='missing')
        for o in (self.snap(**gone), self.snap(last=False, **gone), self.snap(when='old')):
            self.assertNotIn('cls', o)
            self.assertEqual(o['value'], '\u2013')
        # a reading this wearable never sends is not one that went missing
        self.assertEqual(self.snap(last=False, temp='missing')['value'], 'All usual')

    def test_snapshot_gives_advice_only_for_last_night(self):
        for when in ('picked', 'waiting'):
            o = self.snap(when=when, trend={'nights': 2, 'way': 'better', 'better': 1}, **self.ILL)
            self.assertNotIn('chip', o)
            self.assertTrue(o['say'].endswith('Your body was still fighting something: 2nd night off, improving.'), o['say'])
        self.assertTrue(o['say'].startswith('Last night is not in yet. '))

    def test_fitness(self):
        f = lambda age, real=42.6, sex='male', birth='1984-05-01': self.say('T.fitness(' + json.dumps(
            {'sex': sex, 'birth_date': birth, 'vo2max': {'value': 44.2, 'age': age, 'real_age': real, 'text': 'x'}}) + ')')
        o = f(32.1)
        self.assertEqual((o['cls'], o['value'], o['chip'], o['say']), ('c-hi', '32', '11 years younger', 'Fitter than most men your age. Keep doing what you do.'))
        self.assertEqual([(f(a)['cls'], f(a)['chip']) for a in (42.9, 44, 48, 49)],
                         [('c-hi', 'Your real age'), ('c-md', '1 year older'), ('c-md', '5 years older'), ('c-lo', '6 years older')])
        o = f(None, real=None, sex=None, birth=None)
        self.assertEqual((o['value'], o['unit'], o['say']), ('44', 'VO\u2082 max', 'Add your sex and birth date to see how fit that is for your age.'))
        o = self.say("T.fitness({vo2max: null, resting_hr: {avg7: 53.6, avg30: 52}})")
        self.assertEqual((o['value'], o['unit']), ('54', 'bpm resting'))

    def test_blood(self):
        def blood(colours, check=0, reports=()):
            ms = [{'name': f'M{i}', 'colour': c, 'latest': None if c == 'grey' else {}} for i, c in enumerate(colours)]
            return self.say('T.blood(' + json.dumps({'markers': ms, 'to_check': [{}] * check, 'reports': [{'state': r} for r in reports]}) + ')')
        o = blood(['green', 'red', 'yellow', 'yellow', 'grey'])
        self.assertEqual((o['cls'], o['value'], o['unit'], o['say']), ('c-lo', '3', 'of 4 need a look', 'Ask your doctor about M1. M2 and M3 are borderline.'))
        o = blood(['green', 'yellow'])
        self.assertEqual((o['cls'], o['say']), ('c-md', 'Check M1 again at your next test.'))
        self.assertEqual(blood(['red'] * 5)['say'], 'Ask your doctor about M0, M1 and 3 more.')
        self.assertEqual((blood(['green'])['value'], blood(['green'])['say']), ('All in range', 'Nothing to do until your next test.'))
        self.assertEqual(blood(['red'], check=2)['say'], 'Check them, then tap Save. Nothing counts until you do.')
        self.assertIn('Ask Wizard', blood(['grey'], reports=['needs_reading'])['say'])
        self.assertIn('Ask any lab', blood(['grey'])['say'])


class WaitingNightTest(unittest.TestCase):
    """#60: last night is not in yet, always on (web/waiting.js, run in node)."""
    TODAY, YDAY, BEFORE = '2026-10-20', '2026-10-19', '2026-10-18'
    IN = {'sleep': {'asleep_h': 7}, 'readiness': {'state': 'scored', 'score': 70}}

    def js(self, call):
        code = 'const W = require(' + json.dumps(str(ROOT / 'web' / 'waiting.js')) + '); console.log(JSON.stringify(' + call + '))'
        return json.loads(subprocess.run(['node', '-e', code], capture_output=True, text=True, check=True).stdout)

    def state(self, by, day, night, readiness_date=None, hour=8):
        return self.js('W.state(' + json.dumps({'by': by, 'day': day, 'night': night, 'today': self.TODAY, 'hour': hour,
                                                'sum': {'day': day, 'readiness_date': readiness_date or day}}) + ')')

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_which_night_each_card_shows(self):
        T, Y, B = self.TODAY, self.YDAY, self.BEFORE
        cards = lambda w: (w['night'], w['recovery'], w['sleep'], w['scoring'], w['late'])
        # the night is in: nothing waits
        self.assertIsNone(self.state({T: self.IN, Y: self.IN}, T, T))
        # nothing from today at all; or today has only activity so far
        self.assertEqual(cards(self.state({Y: self.IN}, Y, Y)), (Y, Y, Y, False, True))
        self.assertEqual(cards(self.state({T: {'load': {'value': 5}}, Y: self.IN}, T, Y, Y)), (Y, Y, Y, False, True))
        # days behind: the last night there is
        self.assertEqual(cards(self.state({B: self.IN}, B, B)), (B, B, B, False, True))
        # slept, still being scored: the sleep is last night's, only the recovery is older
        half = {'sleep': {'asleep_h': 7}, 'readiness': {'state': 'pending', 'score': None}}
        self.assertEqual(cards(self.state({T: half, Y: self.IN}, T, T, Y)), (T, Y, T, True, True))
        # no score will come: the older recovery is still marked, but nothing is waited for
        none = dict(half, readiness={'state': 'unscorable', 'score': None})
        self.assertEqual(cards(self.state({T: none, Y: self.IN}, T, T, Y)), (T, Y, T, False, False))
        # a wearable that gives no recovery score is not late with one
        self.assertIsNone(self.state({T: {'sleep': {'asleep_h': 7}}}, T, T))
        # the night is still going on; and a box without a single night has nothing to wait with
        self.assertIsNone(self.state({Y: self.IN}, Y, Y, hour=3))
        self.assertIsNotNone(self.state({Y: self.IN}, Y, Y, hour=4))
        self.assertIsNone(self.state({}, Y, None))

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_words_name_the_day_and_the_last_sync(self):
        say = lambda scoring=False, **sync: self.js('W.words(' + json.dumps({'scoring': scoring}) + ", 'yesterday', "
                                                    + json.dumps(dict({'name': 'WHOOP', 'when': 'today at 7:40', 'ago': '3 h ago', 'fresh': False, 'problem': ''}, **sync)) + ')')
        self.assertEqual(say(), {'title': 'Waiting for last night\u2019s readings', 'say': 'Showing yesterday until your wearable syncs.',
                                 'sync': 'WHOOP last synced today at 7:40 (3 h ago).'})
        self.assertEqual(say(fresh=True)['sync'], 'WHOOP last synced today at 7:40 (3 h ago), without last night.')
        self.assertEqual(say(problem='sign in again')['sync'], 'WHOOP: sign in again. WHOOP last synced today at 7:40 (3 h ago).')
        self.assertEqual(say(when=None)['sync'], 'WHOOP has not synced yet.')
        self.assertEqual(say(True, fresh=True), {'title': 'Last night is still being scored', 'say': 'Showing yesterday until it is done.',
                                                'sync': 'WHOOP last synced today at 7:40 (3 h ago).'})


class ViewTest(unittest.TestCase):
    """The one-screen view: picker, one focus card, the graph; every pop-up is the one sheet; band colours never use bare --danger."""
    web = Path(__file__).resolve().parent.parent / 'web'

    def test_one_screen(self):
        import re
        html = (self.web / 'index.html').read_text()
        js = (self.web / 'app.js').read_text()
        css = (self.web / 'styles.css').read_text()
        words = (self.web / 'words.js').read_text()
        # three panels (Recovery, Sleep, Activity), each a title, a coloured summary card and its own graph, cloned from one template
        for need in ('id="screen"', 'id="panels"', 'id="panel-tpl"', 'class="hl-cells"', 'class="hl-months"', 'id="legend"',
                     'id="metric"', 'id="dock"', 'data-m="recovery"', 'data-m="sleep"', 'data-m="activity"',
                     'class="hl-focus"', 'class="fnum"', 'fchip', 'class="hl-say fsay"', 'fkv', 'fstages', 'id="today"', 'id="when"', 'id="srcdot"',
                     'id="connect"', 'class="hl-tip"', '>Mon<', '>Wed<', '>Fri<', '>Back to today<'):
            self.assertIn(need, html)
        self.assertEqual(html.count('class="hl-panel"'), 3)
        tpl = html[html.index('id="panel-tpl"'):]
        self.assertLess(tpl.index('hl-title'), tpl.index('hl-focus'))
        # 0.8: no Why?/More sheet, no captions, no repeated day/Today inside the cards; the day shows once, only for a past day
        for gone in ('fmore', 'ftoday', 'fday', 'hl-cap', 'hl-ask', 'fbar', 'fscale', 'falso'):
            self.assertNotIn(gone, html + js, gone)
        for gone in ('openAbout', 'Why?', "'More'", 'Last 30 days'):
            self.assertNotIn(gone, js, gone)
        self.assertIn("el('when').hidden = !sel", js)
        # 0.11: narrow windows always open on Activity (first in the bottom bar); its card draws the target zone bar
        dock = html[html.index('id="metric"'):]
        self.assertLess(dock.index('data-m="activity"'), dock.index('data-m="recovery"'))
        self.assertIn('data-m="activity" aria-checked="true"', html)
        self.assertIn("let METRIC = 'activity'", js)
        self.assertNotIn('wizard-health.metric', js)
        for need in ('hl-abar fgoal', 'hl-azone', 'hl-amark', 'hl-aticks'):
            self.assertIn(need, html)
        self.assertIn('actGuide(', js)
        # the card wears its day's square class: same variable, so card fill == square fill
        self.assertIn("SCALE[m].cls(d)", js)
        self.assertRegex(css, r'\.hl-focus \{[^}]*background: var\(--c, var\(--cell0\)\)')
        self.assertIn('.hl-focus[data-on="canvas"]', css)
        self.assertLess(tpl.index('hl-focus'), tpl.index('hl-graph'))
        # 0.9: ONE legend for all three graphs, outside the cloned template, after the panels
        self.assertNotIn('hl-legend', tpl[:tpl.index('</template>')])
        self.assertNotIn('hl-foot', html + css)
        self.assertEqual(html.count('class="hl-legend"'), 1)
        self.assertLess(html.index('id="panels"'), html.index('id="legend"'))
        self.assertIn("['c-hi', 'Green', 'good'], ['c-md', 'Yellow', 'okay'], ['c-lo', 'Red', 'needs attention'], ['', '', 'No data']", js)
        # 0.9: one traffic light: every metric wears only c-hi/c-md/c-lo (no green/blue intensity steps)
        self.assertNotRegex(css + js, r"[.' ]c-(?:g|a|[1-5])\b")
        for gone in ('--blu', '--hue', 'sleepLevel', 'actLevel', 'ACT_SAY'):
            self.assertNotIn(gone, css + js + words, gone)
        self.assertIn("const LIGHT = { hi: 'c-hi', md: 'c-md', lo: 'c-lo' }", js)
        self.assertNotRegex(tpl[:tpl.index('</template>')], r'\sid="')          # cloned three times: no ids inside
        # narrow windows: the picker is a bottom bar after the scrolling content, never inside it
        self.assertLess(html.index('</main>'), html.index('id="dock"'))
        self.assertLess(html.index('id="panels"'), html.index('id="metric"'))
        # wide = container width (never the device), the same breakpoint in CSS and JS, all three at once with no picker
        self.assertIn('const WIDE = 680', js)
        self.assertIn('@container wz-app (min-width: 680px)', css)
        self.assertIn('@container wz-app (max-width: 679.98px)', css)
        self.assertRegex(css, r'@container wz-app \(min-width: 680px\) \{\s*\.hl-dock \{ display: none; \}')
        # 0.14: one row sized by importance: Activity half, Recovery and Sleep a quarter each
        self.assertIn('grid-template-columns: minmax(0, 2fr) minmax(0, 1fr) minmax(0, 1fr)', css)
        # phones: two tabs, Activity and Recovery & sleep (Sleep stacked under Recovery)
        dock2 = html[html.index('id="metric"'):html.index('</nav>')]
        self.assertEqual(dock2.count('role="radio"'), 2)
        self.assertIn('>Recovery &amp; sleep<', dock2)
        self.assertIn("recovery: ['recovery', 'sleep']", js)
        self.assertLess(html.index('data-m="activity" aria-label'), html.index('data-m="recovery" aria-label'))
        self.assertIn('grid-template-rows: subgrid', css)
        self.assertNotIn('@media (min-width', css)
        # one picked day for all three: pick() re-renders every panel; side-by-side graphs scroll together
        self.assertIn('for (const m of METRICS) focusPanel(P[m], iso)', js)
        self.assertIn('function syncScroll', js)
        # the bottom bar carries the safe-area/full-screen clearance
        self.assertRegex(css, r'\.hl-dock \{[^}]*var\(--hl-below\)')
        # plain words for the bands (WHOOP recovery 0-33/34-66/67-100; strain <10/10-14/14-18/18+; sleep vs need 85%/70%)
        self.assertIn('src="words.js"', html)
        self.assertLess(html.index('src="words.js"'), html.index('src="app.js"'))
        for word in ("'Ready'", "'So-so'", "'Run down'", "'High'", "'Light'", "'Moderate'", "'All out'", "'Enough'", "'A bit short'", "'Short'",
                     'needed', 'less than you needed', 'Partly recovered', 'Not recovered', 'Well recovered', 'Right amount', 'Room to push',
                     'A bit much', 'Too much for today', 'No recovery data', 'out of ', 'Target for today', 'from your recovery',
                     'Back to today', 'usual', 'Resting heart rate', 'Blood oxygen', 'Skin temperature', 'Calories', 'Steps', 'Workouts',
                     'Heart rate variability', 'higher = more recovered', 'lower is better', 'Time in bed', 'Dreaming (REM)', 'Deep',
                     'did you get enough', 'did it match your recovery', 'Measured from your heart overnight, so it can differ from your sleep.'):
            self.assertIn(word, js + html + words, word)
        # 0.10: several sources: per-source states with Set up links to the connector's own app, the main-source choice,
        # the tiny origin note of a filled metric, and an honest no-score for a source without readiness
        for word in ("'Set up'", "'Make main'", "'Main'", "'No score from '", "' does not give a recovery score.'", "'from ' + srcName(o)",
                     "'Behind'", "'Not set up'", "'Set up ' + c.name", "api('api/primary', { id })", 'class="hl-from ffrom"', 'id="setups"'):
            self.assertIn(word, js + html, word)
        self.assertIn('actMatch(act(d), recov(d), loadOf(d))', js)          # targets on the source's own scale
        self.assertIn("'out of ' + mx", js)
        self.assertIn('v >= 67', words); self.assertIn('v >= 34', words)
        self.assertIn('v >= 18', words); self.assertIn('v >= 14', words); self.assertIn('v >= 10', words)
        self.assertIn('0.85', words); self.assertIn('0.70', words)
        # no bare jargon on the screen or in sheets: HRV only beside its plain name; no strain/efficiency/performance words
        code = re.sub(r'(?m)(^|\s)//.*$', '', js + words)   # comments may say what WHOOP calls things
        shown = re.findall(r"'([^'\\]*(?:\\.[^'\\]*)*)'", code)
        for t in shown:
            if 'HRV' in t:
                self.assertIn('Heart rate variability (HRV)', t)
            for bad in ('RHR', 'SpO2', 'Strain', 'strain', 'Efficiency', 'efficiency', 'performance', 'Performance', 'alcool', "'Low'", "'Medium'"):
                self.assertNotIn(bad, t, t)
        # thumb-sized squares on a phone
        self.assertRegex(js, r'narrow \? 22')
        self.assertIn('WizardApp.back.register', js)
        self.assertIn('WzSheet.open', js)
        self.assertIn("api('api/summary')", js)
        self.assertNotIn('role="tablist"', html)
        self.assertEqual(html.count('<dialog'), 1)
        self.assertIn('class="wz-sheet', html)
        # flat GitHub squares: small radius, no gradients, glow or dithering
        self.assertRegex(css, r'\.hl-cell \{[^}]*border-radius: [2-4]px')
        for gone in ('gradient', 'drop-shadow', 'image-rendering', 'animation: cd-'):
            self.assertNotIn(gone, css)
        self.assertNotRegex(css, r'#[0-9a-fA-F]{3,8}\b|\b(?:rgba?|hsla?)\s*\(')
        bands = re.findall(r'--(?:hi|md|lo|blu|grn):\s*([^;]+);', css)
        self.assertGreaterEqual(len(bands), 5)
        for v in bands:
            self.assertNotIn('var(--danger)', v)


class LightsTest(unittest.TestCase):
    """The server's traffic-light fields (summary, days, MCP) follow the same rules as the screen."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(ROOT / 'app'))
        os.environ.setdefault('DATA_DIR', tempfile.mkdtemp())
        import server
        cls.S = server

    def test_sleep_band(self):
        sb = self.S.sleep_band
        self.assertEqual([sb(h, 10)['colour'] for h in (8.5, 8.49, 7.0, 6.99)], ['green', 'yellow', 'yellow', 'red'])
        self.assertEqual(sb(5.13, 9.52), {'colour': 'red', 'word': 'Short', 'pct_of_need': 54, 'by': 'need'})
        self.assertEqual([sb(h, None)['colour'] for h in (7, 6.5, 5.9)], ['green', 'yellow', 'red'])
        self.assertEqual(sb(6.5, 0)['by'], 'hours')
        self.assertIsNone(sb(None, 9))

    def test_activity_match(self):
        am = self.S.activity_match
        c = lambda v, r: (am(v, r) or {}).get('colour')
        self.assertEqual([c(v, 80) for v in (2, 13.9, 14, 18, 18.1, 21)], ['yellow', 'yellow', 'green', 'green', 'yellow', 'yellow'])
        self.assertEqual([c(v, 41) for v in (5.8, 9.9, 10, 14, 17, 17.1)], ['yellow', 'yellow', 'green', 'green', 'yellow', 'red'])
        self.assertEqual([c(v, 20) for v in (0, 10, 10.1, 13, 13.1)], ['green', 'green', 'yellow', 'yellow', 'red'])
        self.assertEqual(am(5.8, 41)['word'], 'Room to push')
        self.assertEqual(am(5.8, 41)['target'], '10-14')
        self.assertEqual(am(19, 20)['word'], 'Too much for today')
        self.assertEqual(am(3, 20)['target'], 'under 10')
        self.assertIsNone(am(10, None)); self.assertIsNone(am(None, 50))

    def test_lights_match_screen(self):
        # the Python and JS rules agree on a grid of values
        import shutil as sh
        import subprocess
        node = sh.which('node')
        if not node:
            self.skipTest('node is not installed')
        words = ROOT / 'web' / 'words.js'
        grid = [(v / 2, r) for v in range(0, 43) for r in (0, 20, 33, 34, 50, 66, 67, 90)]
        js = subprocess.run([node, '-e', f"const W=require({json.dumps(str(words))});process.stdout.write(JSON.stringify("
                             f"{json.dumps(grid)}.map(([v,r])=>(W.actMatch(v,r)||{{}}).band||null)))"], check=True, capture_output=True, text=True).stdout
        py = [{'green': 'hi', 'yellow': 'md', 'red': 'lo'}.get((self.S.activity_match(v, r) or {}).get('colour')) for v, r in grid]
        self.assertEqual(json.loads(js), py)


class IconTest(unittest.TestCase):
    """The app ships its own icon: a full-colour square for the store (icon.png from wizard.md) and a one-colour
    silhouette at web/icon.svg (served at /wizard-health/icon.svg) that the shell tints like its own sigils."""
    root = Path(__file__).resolve().parent.parent

    def test_icons(self):
        import re
        w = (self.root / 'wizard.md').read_text()
        self.assertIn('\nicon: icon.png\n', w)
        png = (self.root / 'icon.png').read_bytes()
        self.assertEqual(png[:8], b'\x89PNG\r\n\x1a\n')
        self.assertEqual(int.from_bytes(png[16:20], 'big'), 1024)
        self.assertEqual(int.from_bytes(png[20:24], 'big'), 1024)
        mask = (self.root / 'web' / 'icon.svg').read_text()
        self.assertIn('viewBox="0 0 512 512"', mask)
        self.assertNotRegex(mask, r'fill="#|<text|<image|href=')          # a pure silhouette: the shell paints it
        self.assertEqual(mask.count('<rect'), 3)                           # three days stepping up, like the graph


class WordsTest(unittest.TestCase):
    """The plain words and sentences (web/words.js), run in node exactly as the screen runs them."""
    words = Path(__file__).resolve().parent.parent / 'web' / 'words.js'

    def run_js(self, expr):
        import json
        import shutil as sh
        import subprocess
        node = sh.which('node')
        if not node:
            self.skipTest('node is not installed')
        code = f"const W = require({json.dumps(str(self.words))}); process.stdout.write(JSON.stringify({expr}));"
        return json.loads(subprocess.run([node, '-e', code], check=True, capture_output=True, text=True).stdout)

    def test_week_minutes(self):
        # #28: 7 days of loads, newest first; only minute loads count, the newest one sets the weekly goal
        m = "{unit: 'min', week_goal: 150, value: %s}"
        week = '[' + ', '.join([m % 40, 'null', m % 25, "{label: 'Strain', max: 21, value: 12}", m % 60, m % 0, m % 90]) + ']'
        self.assertEqual(self.run_js(f"W.weekMinutes({week})"), {'v': 215, 'goal': 150, 'text': 'This week 215 of 150 active minutes'})
        self.assertEqual(self.run_js(f"W.weekMinutes({week}, true).text"), 'That week 215 of 150 active minutes')
        self.assertIsNone(self.run_js("W.weekMinutes([{label: 'Strain', max: 21, value: 12}, null, null, null, null, null, null])"))
        self.assertIsNone(self.run_js("W.weekMinutes([{unit: 'min', value: 30}, null, null, null, null, null, null])"))   # no weekly goal

    def test_titles(self):
        # the title says what each metric is; exactly one line (Recovery's) explains recovery vs sleep
        self.assertEqual(self.run_js("W.title('recovery')"),
                         {'name': 'Recovery', 'gloss': 'how ready your body is', 'sub': 'Measured from your heart overnight, so it can differ from your sleep.'})
        self.assertEqual(self.run_js("W.title('sleep').sub"), '')
        self.assertEqual(self.run_js("W.title('activity').sub"), '')
        self.assertEqual(self.run_js("W.title('sleep').gloss"), 'did you get enough')
        self.assertEqual(self.run_js("W.title('activity').gloss"), 'did it match your recovery')

    def test_summaries(self):
        self.assertEqual(self.run_js("W.REC_SAY.now.md"), 'Partly recovered. A normal day is fine.')
        self.assertEqual(self.run_js("W.sleepSay(308, 571)"), '4h 23m less than you needed.')
        self.assertEqual(self.run_js("W.sleepSay(40, 70)"), '30m less than you needed.')
        self.assertEqual(self.run_js("W.sleepSay(500, 480)"), 'All the sleep you needed.')
        # 0.12: with the need's parts, say which part was missed (the real 2 Nov night: 6h 20m of 9h 43m, usual 7h 36m)
        self.assertEqual(self.run_js("W.sleepSay(380, 583, 456)"), '3h 23m short: 1h 16m under a normal night, plus 2h 7m to catch up from earlier nights.')
        self.assertEqual(self.run_js("W.sleepSay(470, 583, 456)"), 'A normal night, but you are still 1h 53m behind from earlier short nights.')
        self.assertEqual(self.run_js("W.sleepSay(400, 466, 456)"), '1h 6m less than you needed.')      # catch-up under 15m: plain
        self.assertEqual(self.run_js("W.sleepSay(600, 583, 456)"), 'All the sleep you needed.')
        self.assertEqual(self.run_js("W.needGloss(583, 456)"), 'usual 7h 36m + 2h 7m catch-up')
        self.assertEqual(self.run_js("W.needGloss(460, 456)"), 'your usual night')
        self.assertEqual(self.run_js("W.needGloss(583, null)"), '')
        for say in self.run_js("[...Object.values(W.REC_SAY.now), ...Object.values(W.REC_SAY.past), ...Object.values(W.MATCH_SAY.now), ...Object.values(W.MATCH_SAY.past)]"):
            self.assertLessEqual(len(say), 45, say)

    def test_contrast(self):
        self.assertAlmostEqual(self.run_js("W.contrast([0,0,0],[255,255,255])"), 21, places=3)
        self.assertEqual(self.run_js("W.betterInk([240,240,240],[20,20,20],[250,250,250])"), 'a')
        self.assertEqual(self.run_js("W.betterInk([30,30,40],[20,20,20],[250,250,250])"), 'b')

    def test_chip_words(self):
        self.assertEqual(self.run_js("[0, 33, 34, 66, 67, 100].map(v => W.REC_WORD[W.recBand(v)])"),
                         ['Run down', 'Run down', 'So-so', 'So-so', 'Ready', 'Ready'])
        self.assertEqual(self.run_js("[[8.5, 9], [7, 9], [5, 9]].map(([h, n]) => W.SLEEP_WORD[W.sleepBand(h, n)])"),
                         ['Enough', 'A bit short', 'Short'])

    def test_sleep_band_edges(self):
        # by percent of need: 85% and over green, 70-85% yellow, under 70% red
        B = lambda h, n: self.run_js(f"W.sleepBand({h}, {n})")
        self.assertEqual(B(8.5, 10), 'hi'); self.assertEqual(B(8.49, 10), 'md')
        self.assertEqual(B(7.0, 10), 'md'); self.assertEqual(B(6.99, 10), 'lo')
        self.assertEqual(B(5.13, 9.52), 'lo')                       # the real 5h 8m of 9h 31m night: 54%
        self.assertEqual(B(10, 9), 'hi')
        # no need: by hours (7h+ green, 6-7h yellow, under 6h red)
        for n in ('null', 0, 'undefined'):
            self.assertEqual([B(h, n) for h in (7, 6.99, 6, 5.99)], ['hi', 'md', 'md', 'lo'], n)
        self.assertIsNone(B('null', 9))                               # no sleep: grey

    def test_activity_match_edges(self):
        M = lambda v, r: self.run_js(f"W.actMatch({v}, {r})")
        band = lambda v, r: (M(v, r) or {}).get('band')
        word = lambda v, r: (M(v, r) or {}).get('word')
        # Ready (target 14-18): under -> yellow Room to push (never red, even a very light day), in -> green, over -> yellow only
        self.assertEqual([band(v, 80) for v in (0, 5, 10.9, 11, 13.9, 14, 18, 18.1, 21)], ['md', 'md', 'md', 'md', 'md', 'hi', 'hi', 'md', 'md'])
        self.assertEqual(word(2, 80), 'Room to push'); self.assertEqual(word(19, 80), 'A bit much'); self.assertEqual(word(16, 80), 'Right amount')
        # So-so (target 10-14): under -> yellow, in -> green, up to 17 -> yellow A bit much, over 17 -> red
        self.assertEqual([band(v, 41) for v in (5.8, 6.9, 7, 9.9, 10, 14, 14.1, 17, 17.1, 21)], ['md', 'md', 'md', 'md', 'hi', 'hi', 'md', 'md', 'lo', 'lo'])
        self.assertEqual(word(5.8, 41), 'Room to push'); self.assertEqual(word(15, 41), 'A bit much'); self.assertEqual(word(18, 41), 'Too much for today')
        # Run down (target under 10): any rest is green, 10-13 yellow, over 13 red (High or All out)
        self.assertEqual([band(v, 20) for v in (0, 4, 10, 10.1, 13, 13.1, 15, 19)], ['hi', 'hi', 'hi', 'md', 'md', 'lo', 'lo', 'lo'])
        self.assertEqual(word(1, 20), 'Right amount'); self.assertEqual(word(12, 20), 'A bit much'); self.assertEqual(word(19, 20), 'Too much for today')
        # recovery band edges pick the target: 33 Run down, 34 So-so, 66 So-so, 67 Ready
        self.assertEqual([band(12, r) for r in (33, 34, 66, 67)], ['md', 'hi', 'hi', 'md'])
        # rounded as shown: 17.04 shows as 17.0, so yellow on a So-so day
        self.assertEqual(band(17.04, 50), 'md'); self.assertEqual(band(17.06, 50), 'lo')
        # missing recovery or strain: no colour (grey)
        for args in ((10, 'null'), ('null', 50), (10, 'undefined')):
            self.assertIsNone(M(*args), args)
        # the plain sentences
        S = lambda v, r, past: self.run_js(f"W.matchSay(W.actMatch({v}, {r}), {r}, {str(past).lower()})")
        self.assertEqual(S(12, 50, True), 'Right amount for how recovered you were.')
        self.assertEqual(S(18, 20, True), 'More than your body was ready for.')
        self.assertEqual(S(5, 80, True), 'You had room to push harder.')
        self.assertEqual(S(16, 50, False), 'A little more than your body is ready for.')
        self.assertEqual(S(3, 20, False), 'Taking it easy is right today.')
        self.assertEqual(self.run_js("[W.targetText('hi'), W.targetText('md'), W.targetText('lo')]"), ['14\u201318', '10\u201314', 'under 10'])

    def test_incomplete_day_has_no_verdict(self):
        # #36: the source went quiet mid-day (load.incomplete from the server): grey and "Incomplete", never "Right amount"
        L = "{label: 'Active minutes', unit: 'min', scale_max: 200, targets: {high: [22, 150], medium: [22, 90], low: [0, 45]}, over_margin: 60, goal: 22, incomplete: {source: 'NOOP'}}"
        m = self.run_js(f"W.actMatch(0, 23, {L})")
        self.assertEqual((m['band'], m['side'], m['word']), (None, 'open', 'Incomplete'))
        G = lambda v, r, past='false': self.run_js(f"W.actGuide({v}, {r}, {L}, {past})")
        self.assertEqual(G(0, 23)['text'], 'NOOP has not sent the rest of the day. Rest day: stay under 45.')
        self.assertEqual(G(0, 23, 'true')['text'], 'NOOP has not sent the rest of that day.')
        self.assertEqual(G(5, 80)['text'], 'NOOP has not sent the rest of the day.')
        self.assertEqual(self.run_js(f"W.actMatch(120, 23, {L})")['word'], 'Too much for today')
        self.assertEqual(self.run_js(f"W.actMatch(30, null, {L})")['word'], 'Goal reached')
        self.assertEqual(self.run_js(f"W.matchSay(W.actMatch(5, null, {L}), null, false)"), 'NOOP has not sent the rest of the day.')
        self.assertIn('Activity: 0 active minutes (Incomplete, target under 45 from recovery). NOOP has not sent the rest of the day.',
                      self.run_js(f"W.dayContext({{load: Object.assign({L}, {{value: 0}}), readiness: {{score: 23}}}}, {{date: '2026-12-25'}})")['message'])

    def test_activity_daily_goal(self):
        # #9: a logged or imported day with active minutes but no feeling is judged against the daily goal, never red
        L = "{label: 'Active minutes', unit: 'min', scale_max: 120, targets: {high: [45, 90], medium: [20, 45], low: [0, 20]}, over_margin: 30, goal: 30}"
        m = self.run_js(f"W.actMatch(45, null, {L})")
        self.assertEqual((m['band'], m['word']), ('hi', 'Goal reached'))
        m = self.run_js(f"W.actMatch(12, undefined, {L})")
        self.assertEqual((m['band'], m['word'], m['left']), ('md', 'Room to push', 18))
        self.assertEqual(self.run_js(f"W.actMatch(200, null, {L})")['band'], 'hi')
        self.assertEqual(self.run_js(f"W.matchSay(W.actMatch(12, null, {L}), null, false)"), '18 minutes to go to the daily goal of 30.')
        self.assertEqual(self.run_js(f"W.matchSay(W.actMatch(30, null, {L}), null, true)"), 'You reached the daily goal of 30 active minutes.')
        self.assertIsNone(self.run_js(f"W.actGuide(12, null, {L}, false)"))
        self.assertEqual(self.run_js(f"W.actMatch(100, 20, {L})")['word'], 'Too much for today')   # a feeling still wins

    def test_activity_guide(self):
        # 0.11: the Activity bar + direction line, so a yellow card says which way to go
        G = lambda v, r, past=False: self.run_js(f"W.actGuide({v}, {r}, undefined, {str(past).lower()})")
        g = G(2.5, 70)                                                # the real 2 Nov morning: Ready, 2.5 of 14-18
        self.assertEqual((g['lo'], g['hi'], g['max'], g['v'], g['side']), (14, 18, 21, 2.5, 'under'))
        self.assertEqual(g['text'], '11.5 to go to reach your target.')
        self.assertEqual(G(2.5, 70, True)['text'], '11.5 short of your target.')
        self.assertEqual(G(12, 50)['text'], 'In your target. Fine to stop, or go up to 14.')
        self.assertEqual(G(14, 50)['text'], 'Top of your target. Stop here.')
        self.assertEqual(G(15.5, 50)['text'], '1.5 over your target. Take it easy.')
        self.assertEqual(G(18, 50)['text'], '4 over your target. Stop for today.')
        self.assertEqual(G(18, 50, True)['text'], '4 over your target.')
        r = G(4, 20)                                                  # Run down: the zone runs from 0, rest is right
        self.assertEqual((r['lo'], r['hi'], r['text']), (0, 10, 'Rest is right today. Stay under 10.'))
        self.assertIsNone(G(5, 'null'))                               # no recovery: no bar
        # the direction always agrees with the colour's side
        for v in (0, 9.9, 10, 14, 14.1, 17.1, 21):
            self.assertEqual(G(v, 50)['side'], self.run_js(f"W.actMatch({v}, 50).side"), v)
        # #29: a source's target past its scale_max (NOOP: 90-150 on a 0-120 scale) stretches the bar to the target's top
        N = "{label: 'Active minutes', unit: 'min', scale_max: 120, targets: {high: [90, 150], medium: [45, 90], low: [0, 45]}, over_margin: 30}"
        g = self.run_js(f"W.actGuide(88, 80, {N}, false)")
        self.assertEqual((g['lo'], g['hi'], g['max'], g['v']), (90, 150, 150, 88))
        self.assertEqual(self.run_js(f"W.actGuide(170, 80, {N}, false).max"), 170)    # the value still wins past both
        self.assertEqual(self.run_js(f"W.actGuide(30, 50, {N}, false).max"), 120)     # inside the scale: unchanged

    def test_recovery_vs_sleep(self):
        R = lambda score, h, need, past=False: self.run_js(f"W.recoveryVsSleep({score}, {h}, {need}, {str(past).lower()})")
        # short sleep (under 70% of need), heart held up
        self.assertEqual(R(80, 5, 9), 'Short sleep, but your heart still looks rested.')
        self.assertEqual(R(41, 5.13, 9.52), 'Your heart coped, but short sleep is holding this back.')   # a real short night
        self.assertEqual(R(41, 5.13, 9.52, True), 'Your heart coped, but short sleep held this back.')
        self.assertEqual(R(80, 5, 9, True), 'Short sleep, but your heart still looks rested.')
        # enough sleep, heart says otherwise
        low = R(20, 8.5, 9)
        self.assertTrue(low.startswith('Enough sleep, so something else'), low)
        self.assertIn('alcohol', low)
        self.assertIn('is weighing on you', low)
        self.assertIn('was weighing on you', R(20, 8.5, 9, True))
        self.assertIn('may be holding you back', R(50, 8.5, 9))
        self.assertIn('may have held you back', R(50, 8.5, 9, True))
        # sleep and recovery agree, or a value is missing: no extra sentence
        for args in ((20, 5, 9), (80, 8.5, 9), (80, 7, 9), (20, 7, 9), ('null', 5, 9), (80, 'null', 9), (80, 5, 'null')):
            self.assertEqual(R(*args), '', args)



class ManualLogTest(unittest.TestCase):
    """0.17 (#8, on for everyone since 0.19): Health works without a wearable. Days logged by hand or imported from a CSV
    fill the same squares, cards and colours, marked where they came from; a connected wearable wins for a day it covers;
    agent tools read them and can add one."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(ROOT / 'app'))
        import server
        cls.S = S = importlib.reload(server)
        cls.saved = (S.GRANTS_FILE, S.ENV_SOURCES, S.DATA, S.KNOWN)
        cls.tmp = Path(tempfile.mkdtemp())
        cls.app = serve(S.Handler)
        cls.port = cls.app.server_address[1]
        S.TRUSTED_HOSTS.add(f'127.0.0.1:{cls.port}')

    @classmethod
    def tearDownClass(cls):
        S = cls.S
        S.GRANTS_FILE, S.ENV_SOURCES, S.DATA, S.KNOWN = cls.saved
        S._PROBE.update(at=0, list=None)
        cls.app.shutdown()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        """A fresh box with no wearable at all."""
        S = self.S
        S.DATA = self.tmp / ('data-' + self._testMethodName)
        S.GRANTS_FILE, S.ENV_SOURCES = '/nonexistent', []
        S.KNOWN = [dict(k, base='http://127.0.0.1:9') for k in self.saved[3]]
        S._PROBE.update(at=0, list=None)

    def week(self):
        feels = ['ready', 'so-so', 'run-down', 'ready', 'so-so', 'ready', 'run-down']
        for i in range(7):
            d = (END - dt.timedelta(days=6 - i)).isoformat()
            self.S.log_day({'date': d, 'sleep_h': [8, 6.5, 5, 7.5, '7:15', 9, 4][i], 'feel': feels[i],
                            'activity_min': [60, 30, 10, 100, 0, 45, 50][i], 'weight_kg': 80 - i / 10, 'note': 'day %d' % i})

    def test_1_fresh_box_logs_a_week_into_all_three_graphs(self):
        S = self.S
        st = S.status_info()
        self.assertNotIn('manual_log', st)
        self.assertEqual(st['sources'], [])                  # nothing yet: the empty screen (with Log a day)
        self.assertFalse(S.daily_summary()['available'])
        self.week()
        st = S.status_info()
        self.assertEqual([(s['id'], s['state'], s['days'], s['local'], s['primary']) for s in st['sources']],
                         [('health-log', 'local', 7, True, True)])
        self.assertFalse(st['connected'])                    # no wearable is claimed
        days = S.days_list({})['days']
        self.assertEqual(len(days), 7)
        for d in days:   # every logged day has a colour in all three graphs
            self.assertTrue(d['recovery_colour'] and d['sleep_band'] and d['activity_match'], d['date'])
            self.assertEqual(d['source'], 'health-log')
            self.assertEqual(d['source_names'], {'health-log': 'Logged by hand'})
            self.assertEqual(d['readiness']['state'], 'scored')
        by = {d['date']: d for d in days}
        first, third = by[(END - dt.timedelta(days=6)).isoformat()], by[(END - dt.timedelta(days=4)).isoformat()]
        self.assertEqual((first['recovery_colour'], first['sleep_band']['colour'], first['activity_match']['colour']), ('green', 'green', 'green'))
        self.assertEqual(first['readiness']['felt'], 'ready')
        self.assertEqual(first['activity_match']['target'], '45-90')        # active minutes, from how you felt
        self.assertEqual((third['recovery_colour'], third['sleep_band']['colour'], third['activity_match']['word']), ('red', 'red', 'Right amount'))
        self.assertEqual(by[(END - dt.timedelta(days=2)).isoformat()]['sleep']['asleep_h'], 7.25)    # 7:15
        s = S.daily_summary()
        self.assertTrue(s['available'])
        self.assertEqual(s['day'], END.isoformat())
        self.assertIn('felt run down (logged, not measured)', s['text'])
        self.assertEqual(s['weight_kg'], 79.4)
        self.assertEqual(s['note'], 'day 6')
        tr = S.trends({'days': 7})
        self.assertEqual(tr['days_with_data'], 7)
        # the log form reads a day back; logging it again replaces it; delete removes it
        self.assertEqual(S.logged_day({'date': END.isoformat()})['day']['note'], 'day 6')
        S.log_day({'date': END.isoformat(), 'feel': 'Ready'})
        got = S.logged_day({'date': END.isoformat()})['day']
        self.assertEqual((got['readiness']['felt'], got.get('sleep'), got.get('note')), ('ready', None, None))
        S.delete_logged({'date': END.isoformat()})
        self.assertIsNone(S.logged_day({'date': END.isoformat()})['day'])
        self.assertEqual(len(S.days_list({})['days']), 6)

    def test_2_checks(self):
        S = self.S
        for bad in ({'date': '2026-13-01', 'feel': 'ready'}, {'feel': 'great'}, {'sleep_h': 30}, {'activity_min': -1},
                    {'weight_kg': 5}, {'date': '2999-01-01', 'feel': 'ready'}, {'note': 7}, {}, {'date': END.isoformat()}):
            with self.assertRaises(S.Problem, msg=bad):
                S.log_day(bad)
        self.assertEqual(S.log_day({'weight_lb': 176})['day']['weight_kg'], 79.8)
        with self.assertRaises(S.Problem):
            S.forget_source({'id': 'health-log'})

    def test_3_import_csv(self):
        S = self.S
        csv_text = ('\ufeffDate,Sleep (hours),How you feel,Active minutes,Weight (kg),Notes\n'
                    '2026-10-01,7.5,Ready,50,81.2,first\n'
                    '2026-10-02,6,so-so,25,,\n'
                    '2026-10-03,lots,Ready,10,,\n'
                    '\n'
                    '2026-10-04;;;\n')
        r = S.import_csv({'csv': csv_text, 'name': 'my-days.csv'})
        self.assertEqual((r['imported'], r['skipped_count'], r['from'], r['to']), (2, 2, '2026-10-01', '2026-10-02'))
        self.assertEqual(r['skipped'][0]['row'], 4)
        src = {s['id']: s for s in r['status']['sources']}
        self.assertEqual(src['health-import']['name'], 'Imported file')
        d = S.days_list({'from': '2026-10-01', 'to': '2026-10-02'})['days']
        self.assertEqual([x['source'] for x in d], ['health-import', 'health-import'])
        self.assertEqual(d[1]['entry'], {'how': 'file', 'file': 'my-days.csv'})
        # semicolons work too; a header without a date column or without any known column is refused
        r = S.import_csv({'csv': 'date;sleep;feel\n2026-10-05;8;run down\n'})
        self.assertEqual(r['imported'], 1)
        for bad in ('sleep,feel\n7,ready\n', 'date,steps\n2026-10-01,9000\n', ''):
            with self.assertRaises(S.Problem):
                S.import_csv({'csv': bad})
        # hand-logged beats imported on the same day
        S.log_day({'date': '2026-10-01', 'feel': 'run-down'})
        d = S.days_list({'from': '2026-10-01', 'to': '2026-10-01'})['days'][0]
        self.assertEqual((d['readiness']['felt'], d['origins']['readiness'], d['origins']['sleep']), ('run-down', 'health-log', 'health-import'))
        S.delete_logged({'source': 'health-import'})
        self.assertNotIn('health-import', {s['id'] for s in S.status_info()['sources']})

    def test_4_wearable_wins_and_marks_the_rest(self):
        S = self.S
        whoop = Connector('wizard-whoop', 'WHOOP', 'whoop', 'Strain', 21, 3)
        srv = serve(whoop.handler())
        try:
            g = self.tmp / 'grants-4.json'
            g.write_text(json.dumps({'provider_endpoints_all': {'slot:health-data': {'wizard-whoop': f'http://127.0.0.1:{srv.server_address[1]}'}}}))
            S.GRANTS_FILE = str(g)
            S._PROBE.update(at=0, list=None)
            S.pull_all(force=True)
            S.log_day({'date': END.isoformat(), 'feel': 'run-down', 'sleep_h': 3, 'weight_kg': 70, 'note': 'sore'})
            S.log_day({'date': (END - dt.timedelta(days=5)).isoformat(), 'feel': 'ready', 'activity_min': 60})   # before WHOOP's days
            self.assertEqual(S.status_info()['primary'], 'wizard-whoop')
            d = S.daily_summary({'day': END.isoformat()})
            self.assertEqual(d['source'], 'wizard-whoop')
            self.assertNotIn('felt', d['readiness'])                      # WHOOP's measured score wins
            self.assertEqual(d['sleep']['asleep_h'], 7.0)
            self.assertEqual((d['weight_kg'], d['note']), (70, 'sore'))   # what WHOOP lacks comes from the log, marked
            self.assertEqual((d['origins']['weight_kg'], d['origins']['note']), ('health-log', 'health-log'))
            self.assertEqual(d['source_names']['health-log'], 'Logged by hand')
            old = S.days_list({'from': (END - dt.timedelta(days=5)).isoformat(), 'to': (END - dt.timedelta(days=5)).isoformat()})['days'][0]
            self.assertEqual((old['origins']['readiness'], old['activity_match']['colour']), ('health-log', 'green'))
            # the wearable's presence tracking never ages the log out
            S.track_presence([])
            self.assertEqual(S._source_rows()['health-log'].get('gone_since'), None)
        finally:
            srv.shutdown(); srv.server_close()

    def test_5_switch_is_gone_and_its_stored_value_cleared(self):
        S = self.S
        self.assertNotIn('manual-log', [x['id'] for x in S.SWITCHES])
        self.assertNotIn('blood-results', [x['id'] for x in S.SWITCHES])
        self.assertNotIn('snapshot', [x['id'] for x in S.SWITCHES])
        self.assertNotIn('naps-in-sleep', [x['id'] for x in S.SWITCHES])
        self.assertNotIn('waiting-night', [x['id'] for x in S.SWITCHES])
        self.assertNotIn('snapshot-swing', [x['id'] for x in S.SWITCHES])
        d = self.tmp / 'sw-5'; d.mkdir()
        old = os.environ.get('WIZARD_SWITCHES_DIR'); os.environ['WIZARD_SWITCHES_DIR'] = str(d)
        try:
            (d / 'switches.json').write_text(json.dumps({'manual-log': False, 'blood-results': False, 'snapshot': False, 'naps-in-sleep': False, 'waiting-night': False, 'snapshot-swing': True, 'report-yesterday-activity': True}))
            S.forget_retired_switches()
            self.assertEqual(json.loads((d / 'switches.json').read_text()), {'report-yesterday-activity': True})
            self.assertNotIn('manual-log', [x['id'] for x in S.switches_doc()['switches']])
            self.assertNotIn('blood-results', [x['id'] for x in S.switches_doc()['switches']])
            self.assertNotIn('snapshot', [x['id'] for x in S.switches_doc()['switches']])
            self.assertNotIn('naps-in-sleep', [x['id'] for x in S.switches_doc()['switches']])
            self.assertNotIn('waiting-night', [x['id'] for x in S.switches_doc()['switches']])
            self.assertNotIn('snapshot-swing', [x['id'] for x in S.switches_doc()['switches']])
        finally:
            if old is None: os.environ.pop('WIZARD_SWITCHES_DIR', None)
            else: os.environ['WIZARD_SWITCHES_DIR'] = old
        js = (ROOT / 'web' / 'app.js').read_text(); html = (ROOT / 'web' / 'index.html').read_text()
        self.assertNotIn('manualOn', js)
        self.assertNotIn('manual_log', js)
        self.assertIn('id="manual-empty">', html)
        self.assertIn('id="logbtn">Log', html)

    def test_6_http_and_mcp(self):
        S = self.S
        code, body = http(self.port, 'POST', '/api/log', {'date': END.isoformat(), 'sleep_h': 8, 'feel': 'ready', 'activity_min': 50})
        self.assertEqual(code, 200, body)
        code, body = http(self.port, 'GET', '/api/log?date=' + END.isoformat())
        self.assertEqual(json.loads(body)['day']['sleep']['asleep_h'], 8)
        big = 'date,sleep,note\n' + ''.join(f'{(END - dt.timedelta(days=i)).isoformat()},7.{i % 10},from my old tracker\n' for i in range(1, 4000))
        self.assertGreater(len(big), 65536)
        code, body = http(self.port, 'POST', '/api/import', {'csv': big, 'name': 'long.csv'})
        self.assertEqual((code, json.loads(body)['imported']), (200, 3999))
        self.assertEqual(http(self.port, 'POST', '/api/log', {'feel': 'ready'}, {'Host': 'box.example.ts.net', 'Origin': 'https://evil.example'})[0], 403)
        self.assertEqual(http(self.port, 'POST', '/api/forget', {'id': 'health-log'})[0], 409)
        code, body = http(self.port, 'POST', '/api/log/delete', {'date': END.isoformat()})
        self.assertEqual(code, 200)
        names = [x['name'] for x in S.rpc({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})['result']['tools']]
        self.assertIn('health_log_day', names)
        tool = next(x for x in S.tools() if x['name'] == 'health_log_day')
        self.assertFalse(tool['annotations']['readOnlyHint'])
        r = S.rpc({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'health_log_day', 'arguments': {'date': END.isoformat(), 'feel': 'so-so', 'sleep_h': 6.5}}})
        self.assertFalse(r['result']['isError'], r)
        r = S.rpc({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'health_days', 'arguments': {'from': END.isoformat(), 'to': END.isoformat()}}})
        day = r['result']['structuredContent']['days'][0]
        self.assertEqual((day['readiness']['felt'], day['origins']['readiness'], day['origins']['sleep']), ('so-so', 'health-log', 'health-log'))
        r = S.rpc({'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call', 'params': {'name': 'health_log_day', 'arguments': {'feel': 'meh'}}})
        self.assertTrue(r['result']['isError'])


    def apple_zip(self, path, extra=''):
        """A small export.zip as the iPhone Health app makes it: a DTD, then Records from a phone and a watch."""
        def rec(kind, start, end, value, unit=None, src='Apple Watch'):
            u = f' unit="{unit}"' if unit else ''
            return f' <Record type="{kind}" sourceName="{src}"{u} startDate="{start}" endDate="{end}" value="{value}"/>\n'
        xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE HealthData [\n<!ELEMENT HealthData (ExportDate,Me,(Record|Workout)*)>\n'
               '<!ATTLIST HealthData locale CDATA #REQUIRED>\n]>\n<HealthData locale="en_GB">\n <ExportDate value="2026-10-04 08:00:00 +0200"/>\n'
               ' <Me HKCharacteristicTypeIdentifierBiologicalSex="HKBiologicalSexMale"/>\n'
               # night to 2 Oct: in bed (ignored), core 23:00-03:00 and REM 03:00-06:30 from the watch, the phone's
               # "asleep" 23:30-06:00 overlaps it and must not add up: 7.5 h
               + rec('HKCategoryTypeIdentifierSleepAnalysis', '2026-10-01 22:40:00 +0200', '2026-10-02 06:45:00 +0200', 'HKCategoryValueSleepAnalysisInBed', src='iPhone')
               + rec('HKCategoryTypeIdentifierSleepAnalysis', '2026-10-01 23:00:00 +0200', '2026-10-02 03:00:00 +0200', 'HKCategoryValueSleepAnalysisAsleepCore')
               + rec('HKCategoryTypeIdentifierSleepAnalysis', '2026-10-02 03:00:00 +0200', '2026-10-02 06:30:00 +0200', 'HKCategoryValueSleepAnalysisAsleepREM')
               + rec('HKCategoryTypeIdentifierSleepAnalysis', '2026-10-01 23:30:00 +0200', '2026-10-02 06:00:00 +0200', 'HKCategoryValueSleepAnalysisAsleep', src='iPhone')
               + rec('HKCategoryTypeIdentifierSleepAnalysis', '2026-10-02 06:30:00 +0200', '2026-10-02 06:40:00 +0200', 'HKCategoryValueSleepAnalysisAwake')
               # a 30 min nap on 2 Oct afternoon counts for 2 Oct; a night ending 3 Oct: 6 h
               + rec('HKCategoryTypeIdentifierSleepAnalysis', '2026-10-02 14:00:00 +0200', '2026-10-02 14:30:00 +0200', 'HKCategoryValueSleepAnalysisAsleepCore')
               + rec('HKCategoryTypeIdentifierSleepAnalysis', '2026-10-03 00:30:00 +0200', '2026-10-03 06:30:00 +0200', 'HKCategoryValueSleepAnalysisAsleepUnspecified')
               # exercise minutes: the watch 20+25 on 2 Oct, the phone 10 (the bigger source wins, never added)
               + rec('HKQuantityTypeIdentifierAppleExerciseTime', '2026-10-02 07:00:00 +0200', '2026-10-02 07:20:00 +0200', '20', 'min')
               + rec('HKQuantityTypeIdentifierAppleExerciseTime', '2026-10-02 18:00:00 +0200', '2026-10-02 18:25:00 +0200', '25', 'min')
               + rec('HKQuantityTypeIdentifierAppleExerciseTime', '2026-10-02 18:00:00 +0200', '2026-10-02 18:10:00 +0200', '10', 'min', 'iPhone')
               + rec('HKQuantityTypeIdentifierAppleExerciseTime', '2026-10-03 12:00:00 +0200', '2026-10-03 12:30:00 +0200', 'lots', 'min')
               # weight in pounds on 1 Oct (two readings, the later wins); steps and heart rate are skipped
               + rec('HKQuantityTypeIdentifierBodyMass', '2026-10-01 07:00:00 +0200', '2026-10-01 07:00:00 +0200', '180', 'lb', 'Scale')
               + rec('HKQuantityTypeIdentifierBodyMass', '2026-10-01 21:00:00 +0200', '2026-10-01 21:00:00 +0200', '178', 'lb', 'Scale')
               + rec('HKQuantityTypeIdentifierStepCount', '2026-10-02 07:00:00 +0200', '2026-10-02 08:00:00 +0200', '4000', 'count')
               + rec('HKQuantityTypeIdentifierHeartRate', '2026-10-02 07:00:00 +0200', '2026-10-02 07:00:00 +0200', '61', 'count/min')
               + extra + '</HealthData>\n')
        with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
            z.writestr('apple_health_export/export_cda.xml', '<ClinicalDocument/>')
            z.writestr('apple_health_export/export.xml', xml)
        return path

    def wait_apple(self):
        for _ in range(200):
            j = self.S.apple_import_info()
            if j['state'] not in ('receiving', 'reading'):
                return j
            import time
            time.sleep(0.05)
        self.fail('Apple Health import never finished')

    def test_7_apple_health_export_zip(self):
        """#9: an owner with no wearable picks his export.zip and sees his sleep, activity and weight."""
        S = self.S
        z = self.apple_zip(self.tmp / 'export.zip')
        with zipfile.ZipFile(z) as zf, zf.open(S._apple_member(zf)) as f:
            days, n = S.parse_apple_export(f)
        self.assertEqual(n, 15)
        self.assertEqual(days['2026-10-02'], {'sleep_h': 7.5 + 0.5, 'activity_min': 45})
        self.assertEqual(days['2026-10-03'], {'sleep_h': 6.0})
        self.assertAlmostEqual(days['2026-10-01']['weight_kg'], 178 * 0.45359237)
        # over HTTP, as the page sends it: the raw file, then poll until done
        body = z.read_bytes()
        code, out = http(self.port, 'POST', '/api/import/apple-health?name=export.zip', body,
                         {'Content-Type': 'application/zip'})
        self.assertEqual(code, 202, out)
        j = self.wait_apple()
        self.assertEqual((j['state'], j['imported'], j['from'], j['to']), ('done', 3, '2026-10-01', '2026-10-03'), j)
        self.assertEqual(j['counts'], {'sleep': 2, 'activity': 1, 'weight': 1})
        code, out = http(self.port, 'GET', '/api/import/apple-health')
        self.assertEqual((code, json.loads(out)['state']), (200, 'done'))
        self.assertFalse((S.DATA / 'apple-health-import.part').exists())          # the upload is deleted
        d = {x['date']: x for x in S.days_list({'from': '2026-10-01', 'to': '2026-10-03'})['days']}
        self.assertEqual(set(d), {'2026-10-01', '2026-10-02', '2026-10-03'})
        self.assertEqual((d['2026-10-02']['source'], d['2026-10-02']['sleep']['asleep_h'], d['2026-10-02']['load']['value']),
                         ('health-import', 8.0, 45))
        self.assertEqual(d['2026-10-02']['entry'], {'how': 'file', 'file': 'export.zip'})
        self.assertEqual(d['2026-10-01']['weight_kg'], 80.7)
        self.assertTrue(d['2026-10-02']['sleep_band'])                          # coloured in the Sleep graph
        am = d['2026-10-02']['activity_match']                                  # and in Activity: the daily goal
        self.assertEqual((am['colour'], am['word'], am['target']), ('green', 'Goal reached', '30+'))
        src = {s['id']: s for s in S.status_info()['sources']}
        self.assertEqual((src['health-import']['name'], src['health-import']['days']), ('Imported file', 3))
        # imported again: a date replaces its row, other dates stay; a CSV day on another date stays too
        S.import_csv({'csv': 'date,sleep\n2026-09-01,7\n'})
        S.log_day({'date': '2026-10-03', 'feel': 'ready'})
        code, out = http(self.port, 'POST', '/api/import/apple-health', body, {'Content-Type': 'application/octet-stream'})
        self.assertEqual(code, 202, out)
        self.assertEqual(self.wait_apple()['imported'], 3)
        self.assertEqual(len(S.days_list({'from': '2026-09-01', 'to': '2026-10-03'})['days']), 4)
        d = S.days_list({'from': '2026-10-03', 'to': '2026-10-03'})['days'][0]
        self.assertEqual((d['origins']['readiness'], d['origins']['sleep']), ('health-log', 'health-import'))
        # a plain export.xml works as well
        with zipfile.ZipFile(z) as zf:
            xml = zf.read('apple_health_export/export.xml')
        self.assertEqual(http(self.port, 'POST', '/api/import/apple-health', xml, {'Content-Type': 'application/zip'})[0], 202)
        self.assertEqual(self.wait_apple()['state'], 'done')

    def test_8_apple_health_refusals(self):
        S = self.S
        z = self.apple_zip(self.tmp / 'export8.zip').read_bytes()
        # a simple cross-site form type, another site, or the switch off: refused before anything is read
        self.assertEqual(http(self.port, 'POST', '/api/import/apple-health', z, {'Content-Type': 'text/plain'})[0], 415)
        self.assertEqual(http(self.port, 'POST', '/api/import/apple-health', z,
                              {'Content-Type': 'application/zip', 'Host': 'box.example.ts.net', 'Origin': 'https://evil.example'})[0], 403)
        # not an export, a damaged zip, a zip with no xml, an XML bomb: an error the page shows, nothing imported
        bad = [b'hello there', b'PK\x03\x04 broken', b'<?xml version="1.0"?><Other/>',
               b'<?xml version="1.0"?><!DOCTYPE HealthData [<!ENTITY a "aaaaaaaaaa">]><HealthData>&a;</HealthData>']
        nz = self.tmp / 'noxml.zip'
        with zipfile.ZipFile(nz, 'w') as zf:
            zf.writestr('readme.txt', 'hi')
        bad.append(nz.read_bytes())
        for b in bad:
            code, out = http(self.port, 'POST', '/api/import/apple-health', b, {'Content-Type': 'application/zip'})
            self.assertEqual(code, 202, out)
            j = self.wait_apple()
            self.assertEqual(j['state'], 'error', b[:20])
            self.assertTrue(j['error'])
        self.assertNotIn('health-import', {s['id'] for s in S.status_info()['sources']})

if __name__ == '__main__':
    unittest.main()


class BloodTest(unittest.TestCase):
    """#22: lab results in Health. A PDF's text layer and pasted text are read here, a photo waits
    for the agent; read rows count only once the owner saved them; units line up; PhenoAge from the nine markers; MCP."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(ROOT / 'app'))
        import server
        cls.S = S = importlib.reload(server)
        cls.saved = (S.GRANTS_FILE, S.ENV_SOURCES, S.DATA, S.KNOWN)
        cls.tmp = Path(tempfile.mkdtemp())
        cls.app = serve(S.Handler)
        cls.port = cls.app.server_address[1]
        S.TRUSTED_HOSTS.add(f'127.0.0.1:{cls.port}')

    @classmethod
    def tearDownClass(cls):
        S = cls.S
        S.GRANTS_FILE, S.ENV_SOURCES, S.DATA, S.KNOWN = cls.saved
        cls.app.shutdown()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        S = self.S
        S.DATA = self.tmp / ('data-' + self._testMethodName)
        S.GRANTS_FILE, S.ENV_SOURCES = '/nonexistent', []
        S.KNOWN = [dict(k, base='http://127.0.0.1:9') for k in self.saved[3]]

    def get(self, path):
        code, b = http(self.port, 'GET', path)
        return code, json.loads(b)

    def post(self, path, body):
        code, b = http(self.port, 'POST', path, body)
        return code, json.loads(b)

    def mcp(self, name, args=None):
        code, b = http(self.port, 'POST', '/mcp', {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': name, 'arguments': args or {}}})
        return json.loads(b)

    def upload(self, data, kind, name):
        return http(self.port, 'POST', '/api/blood/upload?name=' + name, data, {'Content-Type': kind})

    def test_pdf_report_read_checked_then_saved(self):
        pdf = (ROOT / 'tests/fixtures/lab-report.pdf').read_bytes()      # Chrome's print of lab-report.html (CID fonts)
        code, b = self.upload(pdf, 'application/pdf', 'lab.pdf')
        self.assertEqual(code, 200, b)
        r = json.loads(b)
        self.assertEqual(r['found'], 9)
        rows = {x['marker']: x for x in r['blood']['to_check']}
        self.assertEqual(set(rows), set(self.S.PHENO_MARKERS))
        self.assertEqual({x['date'] for x in rows.values()}, {'2026-03-14'})     # collection date, not birth or report date
        self.assertEqual(rows['lymph_pct']['value'], 34)                            # the share, not the absolute count
        self.assertEqual(rows['wbc']['value'], 5.6)
        self.assertFalse(r['blood']['has_results'])                                # nothing counts before Save
        self.assertFalse(self.get('/api/blood')[1]['biological_age']['available'])
        save = [dict(id=x['id'], marker=x['marker'], value=x['value'], unit=x['unit'], date=x['date']) for x in rows.values()]
        save[0]['value'] = save[0]['value']        # the owner may edit; here unchanged
        code, r = self.post('/api/blood/check', {'save': save, 'drop': []})
        self.assertEqual(code, 200, r)
        self.assertEqual(r['saved'], 9)
        self.assertEqual(r['blood']['to_check'], [])
        a = r['blood']['biological_age']
        self.assertEqual(a['needs'], ['birth_date'])
        _, r = self.post('/api/blood/birth', {'birth_date': '1986-04-12'})
        a = r['blood']['biological_age']
        self.assertTrue(a['available'])
        self.assertAlmostEqual(a['biological_age'], 30.8, places=1)
        self.assertEqual(a['real_age'], 39.9)
        self.assertIn('Biological age 31 · real age 40', a['text'])

    def test_phenoage_reference(self):
        # Levine 2018 published coefficients; a healthy 40-year-old reads about ten years younger
        v = dict(albumin=45, creatinine=80, glucose=5.0, crp=0.5, lymph_pct=30, mcv=90, rdw=12.5, alp=60, wbc=5.5)
        self.assertAlmostEqual(self.S.phenoage(v, 40), 29.9, places=1)
        self.assertGreater(self.S.phenoage(dict(v, rdw=15.5, crp=8, glucose=7.2), 40), 45)     # worse markers read older

    def test_units_line_up(self):
        conv = self.S.blood_convert
        self.assertEqual(conv('albumin', 4.4, 'g/dL')[0], 44)
        self.assertAlmostEqual(conv('glucose', 90, 'mg/dL')[0], 4.995, places=2)
        self.assertAlmostEqual(conv('creatinine', 0.8, 'mg/dL')[0], 70.7, places=1)
        self.assertEqual(conv('crp', 0.3, 'mg/dL')[0], 3)
        self.assertEqual(conv('wbc', 6200, '/mm3')[0], 6.2)
        self.assertEqual(conv('wbc', 6.2, 'x10^9/L')[0], 6.2)
        self.assertEqual(conv('wbc', 6.2, 'K/uL')[0], 6.2)
        self.assertEqual(conv('albumin', 44, '')[0], 44)           # no unit: picked by what is plausible
        self.assertEqual(conv('albumin', 4.4, '')[0], 44)
        self.post('/api/blood', {'rows': [{'marker': 'glucose', 'value': 99, 'unit': 'mg/dL', 'date': '2025-03-01'},
                                          {'marker': 'glucose', 'value': 4.9, 'unit': 'mmol/L', 'date': '2026-03-14'}]})
        g = next(m for m in self.get('/api/blood')[1]['markers'] if m['id'] == 'glucose')
        self.assertEqual([round(x['value'], 1) for x in g['history']], [5.5, 4.9])
        self.assertEqual(g['colour'], 'green')
        self.assertEqual(g['history'][0]['colour'], 'green')
        code, r = self.post('/api/blood', {'marker': 'glucose', 'value': 4000, 'unit': 'mg/dL'})
        self.assertEqual(code, 400)

    def test_missing_markers_named_and_lab_list(self):
        _, r = self.post('/api/blood', {'rows': [{'marker': 'albumin', 'value': 44, 'unit': 'g/L'}, {'marker': 'mcv', 'value': 90, 'unit': 'fL'}]})
        a = r['blood']['biological_age']
        self.assertFalse(a['available'])
        self.assertEqual(len(a['missing']), 7)
        self.assertIn('CRP', a['text'])
        self.assertNotIn('biological_age', a)                       # never guessed
        lab = self.mcp('health_blood_lab_list')['result']['structuredContent']
        self.assertEqual(lab['core'][:3], ['CBC with differential (complete blood count)', 'Comprehensive metabolic panel (CMP)', 'hs-CRP'])
        self.assertIn('8 hours', lab['fast'])
        self.assertEqual(lab['optional'], ['HbA1c', 'Lipid panel or ApoB', 'Vitamin D', 'TSH'])
        colours = {m['id']: m['colour'] for m in r['blood']['markers']}
        self.assertEqual(colours['crp'], 'grey')
        self.assertEqual(self.S.blood_colour('crp', 2), 'yellow')
        self.assertEqual(self.S.blood_colour('crp', 6), 'red')

    def test_photo_waits_for_the_agent(self):
        png = (ROOT / 'icon.png').read_bytes()
        code, b = self.upload(png, 'image/png', 'IMG_1.png')
        r = json.loads(b)
        self.assertTrue(r['needs_reading'])
        rid = r['report']
        out = self.mcp('health_blood_report')['result']
        self.assertEqual([c['type'] for c in out['content']], ['text', 'image'])
        self.assertEqual(out['structuredContent']['report']['id'], rid)
        res = self.mcp('health_blood_add', {'report': rid, 'rows': [{'marker': 'CRP', 'value': 0.9, 'unit': 'mg/L', 'date': '2026-02-01'},
                                                                    {'marker': 'albumin', 'value': 4.5, 'unit': 'g/dL', 'date': '2026-02-01'}]})['result']
        self.assertFalse(res['isError'], res)
        info = self.get('/api/blood')[1]
        self.assertEqual(len(info['to_check']), 2)                  # the agent's rows wait for the owner too
        self.assertFalse(info['has_results'])
        self.assertEqual(info['reports'][0]['state'], 'read')
        self.assertEqual(http(self.port, 'GET', '/api/blood/file?report=' + rid)[1], png)
        drop = [x['id'] for x in info['to_check']]
        self.assertEqual(self.post('/api/blood/check', {'save': [], 'drop': drop})[1]['blood']['to_check'], [])
        self.assertEqual(self.post('/api/blood/delete', {'report': rid})[0], 200)
        self.assertEqual(http(self.port, 'GET', '/api/blood/file?report=' + rid)[0], 404)

    def test_pasted_text(self):
        text = 'Patient DOB: 01/02/1980\nCollected: 11/02/2026\nHemoglobin A1c 5.4 %\nLDL Cholesterol 128 mg/dL\nLymphocytes, absolute 2.0 K/uL\nTSH 2.1 uIU/mL\nVitamin D, 25-Hydroxy 34 ng/mL'
        _, r = self.post('/api/blood/text', {'text': text})
        got = {x['marker']: (round(x['value'], 2), x['date']) for x in r['blood']['to_check']}
        self.assertEqual(got, {'hba1c': (5.4, '2026-11-02'), 'ldl': (3.31, '2026-11-02'), 'tsh': (2.1, '2026-11-02'), 'vitd': (34, '2026-11-02')})

    def test_view_hooks(self):
        js = (ROOT / 'web/blood.js').read_text()
        html = (ROOT / 'web/index.html').read_text()
        self.assertIn('<script defer src="blood.js"></script>', html)
        self.assertIn('id="blood"', html)
        self.assertNotIn('data-m="blood"', html)                     # the Blood tab exists only while the switch is on
        self.assertIn("api('api/blood')", js)
        self.assertNotRegex((ROOT / 'web/styles.css').read_text(), r'#[0-9a-fA-F]{3,6}\b|rgb\(')


class EveryNightTest(unittest.TestCase):
    """#77: /api/nights joins the nights of one strap, one record per date."""

    def test_nights_per_strap(self):
        cons = [Connector('wizard-noop', 'NOOP', 'noop', 'Strain', 21, 10), Connector('wizard-whoop', 'WHOOP', 'whoop', 'Strain', 21, 450),
                Connector('wizard-oura', 'Oura', 'oura', 'Activity', 100, 20)]
        newest = END.isoformat()
        for c, v in zip(cons, (45, 55, 65)):
            for d in c.days:
                c.days[d][0].update(resting_hr_bpm=v)
        cons[0].days[newest][0].update(hrv_ms=None)
        cons[1].days[newest][0].update(hrv_ms=77.0)
        srvs = [serve(c.handler()) for c in cons]
        sys.path.insert(0, str(ROOT / 'app'))
        import server
        S = importlib.reload(server)
        known, S.DATA = S.KNOWN, Path(tempfile.mkdtemp())
        S.GRANTS_FILE, S.ENV_SOURCES = '/nonexistent', [[c.sid, f'http://127.0.0.1:{v.server_address[1]}'] for c, v in zip(cons, srvs)]
        S.KNOWN = [dict(k, base='http://127.0.0.1:9') for k in known]
        app = serve(S.Handler)
        S.TRUSTED_HOSTS.add(f'127.0.0.1:{app.server_address[1]}')
        url = f'http://127.0.0.1:{app.server_address[1]}/api/nights'
        try:
            S.pull_all(force=True)
            S._setting('primary', 'wizard-noop')
            strap, oura = json.loads(urllib.request.urlopen(url).read())['straps']
            self.assertEqual((strap['sources'], oura['sources']), (['wizard-noop', 'wizard-whoop'], ['wizard-oura']))
            nights = {n['date']: n for n in strap['nights']}
            self.assertEqual((len(strap['nights']), len(nights)), (450, 450))          # past the page's 400 days, each date once
            self.assertEqual([n['resting_hr_bpm'] for n in strap['nights']], [55] * 440 + [45] * 10)
            self.assertEqual((nights[newest]['hrv_ms'], nights[newest]['origins']['hrv_ms']), (77.0, 'wizard-whoop'))
            self.assertNotIn('load', nights[newest])
        finally:
            S.KNOWN = known
            for v in srvs + [app]:
                v.shutdown()
            importlib.reload(server)


class FitnessTest(unittest.TestCase):
    """#28: standard measures from the raw wearable data. Week active minutes against the WHO goal (only minute days),
    VO2max as a 30-day median and its FRIEND VO2max age, resting HR / HRV 7-day averages, the combined biological age;
    a minutes load reads as minutes, old strain days keep their own scale and never share a series with minutes."""
    LOAD = {'label': 'Active minutes', 'unit': 'min', 'min': 0, 'max': None, 'scale_max': 120, 'goal': 22, 'week_goal': 150,
            'over_margin': 60, 'targets': {'high': [22, 150], 'medium': [22, 90], 'low': [0, 45]}, 'method': 'mvpa-hrr-who/1'}
    MINS = [10, 25, 40, 0, 60, 18, 35]

    @classmethod
    def setUpClass(cls):
        c = cls.noop = Connector('wizard-noop', 'NOOP', 'noop', 'Strain', 21, 30)
        for i, d in enumerate(sorted(c.days)):
            day = c.days[d][0]
            day['resting_hr_bpm'], day['hrv_ms'] = 46 + i % 4, 70.0 + i % 9
            if i >= 10:     # the last 20 days: active minutes, with the Uth VO2max estimate
                day['load'] = dict(cls.LOAD, value=cls.MINS[i % 7])
                day['extras'] = {'noop': {'vo2max_est': 50.0 + i % 3}}
        c.scales = {'readiness': {'label': 'Charge', 'min': 0, 'max': 100}, 'sleep_score': None, 'load': cls.LOAD}
        cls.srv = serve(c.handler())
        sys.path.insert(0, str(ROOT / 'app'))
        import server
        cls.S = S = importlib.reload(server)
        cls.saved = (S.GRANTS_FILE, S.ENV_SOURCES, S.DATA, S.KNOWN)
        cls.tmp = Path(tempfile.mkdtemp())
        S.DATA = cls.tmp
        S.GRANTS_FILE, S.ENV_SOURCES = '/nonexistent', [['wizard-noop', f'http://127.0.0.1:{cls.srv.server_address[1]}']]
        S.KNOWN = [dict(k, base='http://127.0.0.1:9') for k in cls.saved[3]]
        S.pull_all(force=True)
        cls.app = serve(S.Handler)
        cls.port = cls.app.server_address[1]
        S.TRUSTED_HOSTS.add(f'127.0.0.1:{cls.port}')

    @classmethod
    def tearDownClass(cls):
        S = cls.S
        S.GRANTS_FILE, S.ENV_SOURCES, S.DATA, S.KNOWN = cls.saved
        cls.app.shutdown(); cls.srv.shutdown()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.S.sex_setting(clear=True)
        self.S.birth_date(clear=True)

    def test_vo2max_age_from_friend_medians(self):
        age = self.S.vo2max_age
        self.assertEqual(age(48.0, 'male'), 25.0)          # the 20-29 median
        self.assertEqual(age(32.6, 'male'), 55.0)
        self.assertEqual(age(35.2, 'male'), 50.0)          # half way between the 40s and 50s medians
        self.assertEqual(age(26.7, 'female'), 45.0)
        self.assertEqual(age(70, 'male'), 20.0)            # kept within 20-90
        self.assertEqual(age(5, 'female'), 90.0)
        self.assertIsNone(age(40, None))

    def test_week_vo2max_trends_and_profile(self):
        f = self.S.fitness()
        self.assertEqual(f['week']['minutes'], sum(self.MINS))      # the last 7 days, all minute days
        self.assertEqual(f['week']['goal'], 150)
        self.assertEqual(f['week']['text'], f'This week {sum(self.MINS)} of 150 active minutes')
        self.assertTrue(f['week']['reached'])
        v = f['vo2max']
        self.assertEqual((v['value'], v['kind'], v['days']), (51.0, 'estimate', 20))   # median of 50/51/52 over the minute days
        self.assertIsNone(v['age'])
        self.assertEqual(v['needs'], ['sex'])
        self.assertIn('not a lab test', v['note'])
        self.assertEqual(f['resting_hr']['text'], f"Resting heart rate {round(f['resting_hr']['avg7'])} bpm, 7-day average")
        self.assertTrue(f['hrv']['text'].startswith('HRV (RMSSD) ') and f['hrv']['text'].endswith(' ms, 7-day average'))
        self.assertEqual(len(f['hrv']['series']), 30)
        self.assertNotIn('recovery', f['text'].lower())
        code, b = http(self.port, 'POST', '/api/fitness/profile', {'sex': 'female', 'birth_date': '1986-03-01'})
        self.assertEqual(code, 200, b)
        f = json.loads(b)['fitness']
        self.assertEqual(f['vo2max']['age'], 20.0)
        self.assertEqual(f['vo2max']['needs'], [])
        self.assertEqual(http(self.port, 'POST', '/api/fitness/profile', {'sex': 'robot'})[0], 400)
        code, b = http(self.port, 'GET', '/api/fitness')
        self.assertEqual(json.loads(b)['sex'], 'female')

    def test_combined_biological_age_only_with_both(self):
        S = self.S
        none = S.combined_age({'available': False}, {'age': 40.0})
        self.assertFalse(none['available'])
        self.assertNotIn('age', none)
        both = S.combined_age({'available': True, 'biological_age': 33.0}, {'age': 41.0})
        self.assertEqual((both['age'], both['phenoage'], both['vo2max_age']), (37.0, 33.0, 41.0))
        self.assertIn('PhenoAge 33 and VO2max age 41', both['text'])
        self.assertIn('combined_age', S.blood_info())
        r = S.rpc({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'health_biological_age', 'arguments': {}}})
        self.assertIn('combined', json.loads(r['result']['content'][0]['text']))

    def newest(self, minutes, charge, last_sync, now):
        """The newest day as a box answers it, with that many minutes and Charge, the last push and the clock set."""
        S, c, d = self.S, self.noop, END.isoformat()
        kept = c.days[d], c.last_sync, S._now
        rec = c.days[d][0]
        c.change(d, load=dict(rec['load'], value=minutes), readiness=dict(rec['readiness'], score=charge))
        c.last_sync, S._now = last_sync, lambda: dt.datetime.fromisoformat(now)
        try:
            S.pull_all(force=True)
            return S.daily_summary(), S.days_list({})['days']
        finally:
            c.last_sync, S._now = kept[1], kept[2]
            c.change(d, **{k: v for k, v in kept[0][0].items() if k != 'date'})
            c.last_sync = kept[1]
            S.pull_all(force=True)

    def test_rest_day_never_reads_as_a_goal_reached(self):
        # #36: 0 active minutes on Charge 23 read like the daily 22 was passed
        s, days = self.newest(0, 23, '2026-10-20T18:30:00.000Z', '2026-10-20T19:00:00+00:00')
        m = s['activity_match']
        self.assertEqual((m['word'], m['colour'], m['rest'], m['daily_goal_reached'], m['incomplete']), ('Right amount', 'green', True, False, False))
        self.assertEqual(s['activity_say'], 'Rest day: 0 active minutes, stay under 45.')
        self.assertIn('Rest day: 0 active minutes, stay under 45', s['text'])
        self.assertEqual(days[0]['activity_match'], m)
        s, _ = self.newest(0, 23, '2026-10-22T18:30:00.000Z', '2026-10-22T19:00:00+00:00')       # a day long over is not 'today'
        self.assertEqual(s['activity_say'], 'Rest day: 0 active minutes, under 45.')
        s, _ = self.newest(30, 50, '2026-10-20T18:30:00.000Z', '2026-10-20T19:00:00+00:00')
        self.assertEqual((s['activity_match']['rest'], s['activity_match']['daily_goal_reached']), (False, True))
        self.assertEqual(s['activity_say'], '30 active minutes, inside the target 22-90 for today.')
        s, _ = self.newest(10, 50, '2026-10-20T18:30:00.000Z', '2026-10-20T19:00:00+00:00')
        self.assertEqual(s['activity_say'], '10 active minutes, 12 short of the target 22-90 for today.')
        s, _ = self.newest(50, 23, '2026-10-20T18:30:00.000Z', '2026-10-20T19:00:00+00:00')
        self.assertEqual(s['activity_say'], '50 active minutes, 5 over the limit of 45 for today.')

    def test_a_day_cut_off_by_a_quiet_source_is_incomplete(self):
        # #36: NOOP had not pushed for 11 hours, yet the morning was judged as the whole day
        cut, now = '2026-10-20T08:00:00.000Z', '2026-10-20T19:00:00+00:00'
        s, days = self.newest(0, 23, cut, now)
        m = s['activity_match']
        self.assertEqual((m['word'], m['colour'], m['side'], m['incomplete'], m['daily_goal_reached']), ('Incomplete', None, 'open', True, False))
        self.assertEqual(s['activity_say'], 'Incomplete: NOOP has not sent the rest of the day, last synced 11 hours ago. '
                                            'So far 0 active minutes, target under 45.')
        self.assertEqual(days[0]['activity_match'], m)
        self.assertFalse(any(d['activity_match']['incomplete'] for d in days[1:] if d['activity_match']))   # finished days keep theirs
        tile = self.S._activity_tile(days[0]['date'], {d['date']: d for d in days}, None)      # the morning report's tile
        self.assertEqual((tile['word'], tile['tone']), ('Incomplete', 'grey'))
        self.assertEqual(self.newest(5, 80, cut, now)[0]['activity_match']['word'], 'Incomplete')           # too early for Room to push
        self.assertEqual(self.newest(120, 23, cut, now)[0]['activity_match']['word'], 'Too much for today')  # more cannot undo this
        self.assertFalse(self.newest(0, 23, '2026-10-20T17:00:00.000Z', now)[0]['activity_match']['incomplete'])   # 2 h is not quiet
        self.assertFalse(self.newest(0, 23, '2026-10-21T13:00:00.000Z', '2026-10-22T08:00:00+00:00')[0]['activity_match']['incomplete'])  # synced after the day
        # it syncs, but the band has sent no night for over 36 hours (battery out)
        S, info = self.S, {'sources': [{'id': 'w', 'name': 'WHOOP', 'state': 'stale', 'last_sync': iso_now(), 'latest_date': '2026-10-20', 'latest_night': '2026-10-18'}]}
        day = {'date': '2026-10-20', 'source': 'w', 'origins': {}, 'load': {'value': 0.1, 'max': 21}}
        self.assertEqual(S.mark_incomplete([day], info)[0]['load']['incomplete']['source'], 'WHOOP')
        info['sources'][0].update(state='connected', latest_night='2026-10-20')
        self.assertNotIn('incomplete', S.mark_incomplete([day], info)[0]['load'])

    def test_minutes_read_as_minutes_and_scales_never_mix(self):
        S = self.S
        s = S.daily_summary()
        self.assertIn(f'{self.MINS[29 % 7]} active minutes', s['text'])
        self.assertNotIn('strain', s['text'].lower())
        old = S._read(S._view({}), limit=30, newest_first=False)[0]['load']
        self.assertEqual((old['label'], old.get('unit')), ('Strain', None))     # an old day keeps its own scale
        t = S.trends({'days': '30'})
        loads = [x['load'] for x in t['series']]
        self.assertEqual(loads[:10], [None] * 10)                               # active minutes start on their first day
        self.assertEqual(loads[10:17], [self.MINS[i % 7] for i in range(10, 17)])
        desc = next(x for x in S.tools() if x['name'] == 'health_daily_summary')['description']
        self.assertIn("unit 'min'", desc)
        tile = S._activity_tile(S._read(S._view({}), limit=1)[0]['date'], {d['date']: d for d in S.days_list({})['days']},
                                None)
        self.assertNotIn('.', tile['value'])


class NapsTest(unittest.TestCase):
    """#59: naps count toward the day's sleep, always."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        os.environ['DATA_DIR'] = cls.tmp.name
        spec = importlib.util.spec_from_file_location('health_server_naps', ROOT / 'app' / 'server.py')
        S = cls.S = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(S)
        c = Connector('wizard-noop', 'NOOP', 'noop', 'Strain', 21, 14)
        cls.d = d = END.isoformat()
        c.change(d, sleep=dict(c.days[d][0]['sleep'], asleep_h=6.3, need_h=9.5, naps=[
            {'start': d + 'T13:00:00.000Z', 'end': d + 'T18:20:00.000Z', 'asleep_h': None}]))
        cls.srv = serve(c.handler())
        S.GRANTS_FILE, S.ENV_SOURCES = '/nonexistent', [['wizard-noop', f'http://127.0.0.1:{cls.srv.server_address[1]}']]
        S.KNOWN = [dict(k, base='http://127.0.0.1:9') for k in S.KNOWN]
        S.pull_all(force=True)

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.tmp.cleanup()

    def test_counts_the_nap_everywhere_but_the_night(self):
        s = self.S.daily_summary({})
        self.assertIn('slept 11h 38m (6h 18m at night + 5h 20m nap, sleep score 85%)', s['text'])
        self.assertEqual((s['sleep_band']['word'], s['sleep']['asleep_h'], s['sleep']['naps_in_bed']), ('Enough', 6.3, True))
        day = self.S.days_list({'from': self.d, 'to': self.d})['days'][0]
        self.assertEqual((day['sleep_band']['colour'], day['sleep']['end']), ('green', self.d + 'T07:30:00.000Z'))
        self.assertAlmostEqual(self.S.trends({'days': 7})['series'][-1]['sleep_hours'], 11 + 38 / 60, 3)
        self.assertEqual(self.S.sleep_list({})['sleep'][0]['asleep_h'], 6.3)
        now = dt.datetime.fromisoformat(self.d + 'T20:00:00+00:00')
        tile = self.S.report_section({'date': self.d}, now=now)['sections'][0]['card']['tiles'][1]
        self.assertEqual((tile['value'], tile['word'], tile['note']), ('11h 38m', 'Enough', '122% of 9h 30m needed, 5h 20m of it napping'))
        self.assertEqual(self.S.wake_info({'date': self.d}, now=now)['woke_at'], self.d + 'T07:30:00.000Z')

    def test_which_naps_count(self):
        def nap(a, b, **kw):
            return dict({'start': f'2026-10-20T{a}:00Z', 'end': f'2026-10-20T{b}:00Z', 'asleep_h': None}, **kw)

        def out(*naps):
            sl = {'start': '2026-10-20T00:00:00Z', 'end': '2026-10-20T07:00:00Z', 'asleep_h': 6, 'naps': list(naps)}
            sl = self.S._with_naps({'sleep': sl})['sleep']
            return sl.get('total_h'), sl.get('naps_counted'), sl.get('naps_in_bed')
        self.assertEqual(out(nap('13:00', '14:00', asleep_h=.5, in_bed_h=.9)), (6.5, 1, False))      # asleep time first
        self.assertEqual(out(nap('13:00', '14:00', in_bed_h=.75)), (6.75, 1, True))                  # then time in bed
        self.assertEqual(out(nap('13:00', '14:00'), nap('16:00', '17:00', asleep_h=1)), (8, 2, True))  # then start to end
        self.assertEqual(out(nap('13:00', '14:00'), nap('13:00', '14:00')), (7, 1, True))            # sent twice
        self.assertEqual(out(nap('06:00', '07:30')), (None, None, None))                             # part of the night
        self.assertEqual(out(nap('14:00', '13:00'), {'asleep_h': None}), (None, None, None))         # nothing to count
        self.assertEqual(self.S._with_naps({'sleep': None}), {'sleep': None})
        no_night = {'sleep': {'asleep_h': None, 'naps': [nap('13:00', '14:00')]}}
        self.assertEqual(self.S._with_naps(no_night), no_night)

    def test_words(self):
        js = lambda e: json.loads(subprocess.run(['node', '-e', f"const W=require({json.dumps(str(ROOT / 'web/words.js'))});"
                                                  f'console.log(JSON.stringify({e}))'], capture_output=True, text=True, check=True).stdout)
        sl = "{asleep_h: 6.3, need_h: 9.5, naps_h: 5.3333, naps_counted: 1, total_h: 11.6333}"
        self.assertEqual(js(f'[W.slept({sl}), W.napSplit({sl}), W.slept({{asleep_h: 7}}), W.napSplit({{asleep_h: 7}})]'),
                         [11.6333, '6h 18m at night + 5h 20m nap', 7, ''])
        self.assertEqual(js("W.sleepSay(470, 583, 456, true)"), 'As much as a normal night, but you are still 1h 53m behind from earlier short nights.')
        self.assertEqual(js("W.recoveryVsSleep(80, 6.3, 9.5, false, true)"), 'Short night, but your heart still looks rested.')
        self.assertEqual(js("W.recoveryVsSleep(50, 6.3, 9.5, false, true)"), 'Your heart coped, but a short night is holding this back.')
        self.assertIn('Sleep: 11h 38m asleep (6h 18m at night + 5h 20m nap) of 9h 30m needed (122%, Enough). All the sleep you needed.',
                      js(f"W.dayContext({{readiness: {{score: 80}}, sleep: {sl}}}, {{date: '2026-10-20'}}).message"))


class PackagingTest(unittest.TestCase):
    """wizard-os#1711: Health ships as source (the box mounts the repo at /app); no inline payload in the compose."""

    def load(self):
        spec = importlib.util.spec_from_file_location('health_package', ROOT / 'tools/package.py')
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def copy(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        for name in ['wizard.md', 'runtipi/docker-compose.yml', 'app/server.py', 'openapi.json', 'web/index.html',
                     'web/app.js']:
            (d / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / name, d / name)
        return d

    def test_repo_recipe_is_source(self):
        mod = self.load()
        self.assertEqual(mod.problems(), [])
        compose = (ROOT / 'runtipi/docker-compose.yml').read_text()
        self.assertLess(len(compose.encode()), 2000)
        self.assertIn('${APP_SOURCE_DIR}:/app:ro', compose)

    def test_inline_payload_or_inline_manifest_fails(self):
        mod = self.load()
        d = self.copy()
        p = d / 'runtipi/docker-compose.yml'
        p.write_text(p.read_text().replace("    - /app/app/server.py\n",
                                           "    - -c\n    - \"import base64;exec(base64.b64decode('" + 'A' * 5000 + "'))\"\n"))
        m = d / 'wizard.md'
        m.write_text(m.read_text().replace('  package: source\n', ''))
        bad = '\n'.join(mod.problems(d))
        self.assertIn('inline code', bad)
        self.assertIn('limit', bad)
        self.assertIn('package: source', bad)
        self.assertIn('/app/app/server.py', bad)

    def test_hardening_kept(self):
        mod = self.load()
        d = self.copy()
        p = d / 'runtipi/docker-compose.yml'
        p.write_text(p.read_text().replace('    read_only: true\n', '').replace('@sha256:', ':x'))
        bad = '\n'.join(mod.problems(d))
        self.assertIn('read_only', bad)
        self.assertIn('sha256', bad)
