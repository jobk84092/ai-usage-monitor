"""Run the real MV3 worker/alarm in Chromium against local synthetic pages.

Requires Python Playwright: python -m playwright install chromium.
The test uses an isolated profile and a fixture-only relay, never live accounts.
"""
import json
import re
import shutil
import sys
import threading
import time
from datetime import datetime, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

ROOT = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]
ALARM = 'ai-usage-hourly-sync'
PAGES = {
    '/dashboard/spending': 'CURRENT PLAN\nPro\nCursor Models\n{value}% used',
    '/settings/usage': 'Usage\n5-hour limit\n{value}% left\nWeekly limit\n89% left',
    '/manage-subscription': 'Hermes Plus\nToday\n{value}% used\nThis week\n1% used\nThis month\n1% used\nTop-up credits\n$0.00',
    '/dashboard': 'Usage credits\n$10\nWeekly usage\n{value}% used',
}
fixture = {'value': 25, 'signed_in': True, 'paths': set(), 'relay_code': 200, 'chatgpt_blank_once': True, 'chatgpt_loads': 0, 'direct_enabled': False}


class FixtureServer(BaseHTTPRequestHandler):
    def reply(self, body, mime, code=200):
        self.send_response(code)
        self.send_header('Content-Type', mime)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path not in PAGES:
            return self.reply(b'', 'text/plain', 404)
        fixture['paths'].add(path)
        text = 'Log in\nContinue with email' if path == '/settings/usage' and not fixture['signed_in'] else PAGES[path].format(value=fixture['value'])
        markup = f'<pre>{escape(text)}</pre>'
        if path == '/settings/usage':
            fixture['chatgpt_loads'] += 1
            if fixture['chatgpt_blank_once'] and fixture['signed_in']:
                # This tab's first document never renders, but a reload in that tab does.
                markup = f"""<script>
                    if (sessionStorage.getItem('usage-first-document')) {{
                        document.body.insertAdjacentHTML('afterbegin', {json.dumps(markup)});
                    }} else {{
                        sessionStorage.setItem('usage-first-document', '1');
                    }}
                </script>"""
        self.reply(f'<html><body>{markup}</body></html>'.encode(), 'text/html')

    def do_POST(self):
        self.rfile.read(int(self.headers.get('Content-Length', '0')))
        if self.path == '/collect':
            collected_at = datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
            results = {}
            latest = {}
            source_status = {}
            if fixture['direct_enabled']:
                direct_metrics = {
                    'antigravity': {
                        'geminiFiveHourRemainingPercent': 77,
                        'geminiWeeklyRemainingPercent': 88,
                        'claudeFiveHourRemainingPercent': 66,
                        'claudeWeeklyRemainingPercent': 55,
                    },
                    'fikra': {
                        'walletUsd': 12.34,
                        'paidCreditUsd': 12.34,
                        'freeRemainingUsd': 0.0,
                        'exhausted': False,
                        'usageStatus': 'ok',
                        'usageWindowDays': 90,
                        'usageRequests': 7,
                        'usagePromptTokens': 1000,
                        'usageCompletionTokens': 200,
                        'usageCacheHitTokens': 50,
                        'usageTotalTokens': 1200,
                        'usageCostUsd': 0.000123,
                        'lastUsageDate': '2026-12-10',
                    },
                }
                for provider, metrics in direct_metrics.items():
                    snapshot = {
                        'provider': provider,
                        'status': 'ok',
                        'plan': 'Fikra API' if provider == 'fikra' else 'Google AI Pro',
                        'via': 'direct_api',
                        'metrics': metrics,
                        'resets': {},
                        'capturedAt': collected_at,
                    }
                    results[provider] = {
                        'source': provider,
                        'status': 'ok',
                        'via': 'direct_api',
                        'attemptedAt': collected_at,
                        'message': '',
                        'snapshot': snapshot,
                    }
                    latest[provider] = snapshot
                    source_status[provider] = {
                        'status': 'ok',
                        'via': 'direct_api',
                        'attemptedAt': collected_at,
                        'lastSuccessAt': collected_at,
                        'message': '',
                    }
            return self.reply(json.dumps({
                'ok': True,
                'collectedAt': collected_at,
                'results': results,
                'latest': latest,
                'sourceStatus': source_status,
            }).encode(), 'application/json')
        self.reply(b'{}', 'application/json', fixture['relay_code'] if self.path == '/export' else 404)

    def log_message(self, format, *args):
        pass


def fixture_build(build, origin):
    for folder in ('src', 'chrome-extension'):
        shutil.copytree(ROOT / folder, build / folder)
    manifest = json.loads((ROOT / 'manifest.json').read_text())
    manifest['host_permissions'] = ['http://127.0.0.1/*']
    (build / 'manifest.json').write_text(json.dumps(manifest))
    worker = build / 'chrome-extension/service-worker.js'
    worker.write_text(re.sub(
        r'https://(?:cursor\.com|chatgpt\.com|portal\.nousresearch\.com|ollama\.com)(?=/)',
        origin,
        worker.read_text()
    ))
    relay = build / 'src/export-latest.mjs'
    relay.write_text(relay.read_text().replace('http://127.0.0.1:8792', origin))


with ThreadingHTTPServer(('127.0.0.1', 0), FixtureServer) as server, TemporaryDirectory(prefix='usage-e2e-') as tmp, sync_playwright() as p:
    origin = f'http://127.0.0.1:{server.server_port}'
    build = Path(tmp) / 'extension'
    fixture_build(build, origin)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    context = p.chromium.launch_persistent_context(str(Path(tmp) / 'profile'), channel='chromium', headless=True,
        args=[f'--disable-extensions-except={build}', f'--load-extension={build}', '--disable-background-networking'])
    try:
        worker = next((w for w in context.service_workers if w.url.endswith('/service-worker.js')), None)
        if not worker:
            worker = context.wait_for_event('serviceworker', timeout=15000)
        base = worker.url.rsplit('/chrome-extension/', 1)[0]
        page = context.pages[0]
        page.goto(f'{base}/chrome-extension/dashboard.html')

        def wait_for_state(predicate, attempts=120):
            data = {}
            for _ in range(attempts):
                data = page.evaluate('chrome.storage.local.get(["snapshots", "sourceStatus", "lastAlarmAt", "lastSyncAt", "lastSyncTrigger", "recentChecks", "syncing", "lastExportResult"])')
                if predicate(data):
                    return data
                page.wait_for_timeout(250)
            raise AssertionError(data)

        def provider_tabs():
            return page.evaluate('async urls => (await chrome.tabs.query({})).filter(t => urls.includes(t.url)).map(t => t.url)', [origin + path for path in PAGES])

        initial = wait_for_state(lambda s: s.get('lastSyncAt') and not s.get('syncing'))
        assert len(initial['snapshots']) == 4, initial
        assert 'Fikra API wallet and usage' in initial['sourceStatus']['fikra']['message'], initial
        assert fixture['paths'] == set(PAGES), fixture
        assert provider_tabs() == [], 'Initial check left provider tabs open'
        alarm = page.evaluate('name => chrome.alarms.get(name)', ALARM)
        assert alarm and alarm['periodInMinutes'] == 60, alarm
        assert fixture['chatgpt_loads'] == 2, 'Blank ChatGPT page was not retried exactly once'
        print('Initial check recovered the blank ChatGPT tab and left no provider tabs open.', flush=True)

        fixture['chatgpt_blank_once'] = False

        existing = context.new_page()
        existing.goto(origin + '/dashboard/spending')
        fixture.update(value=47, signed_in=False, paths=set(), relay_code=503, direct_enabled=True)
        page.evaluate('name => chrome.alarms.create(name, {delayInMinutes: 0.65, periodInMinutes: 60})', ALARM)
        page.close()  # Do not wake the worker via the dashboard during this test.
        deadline = time.monotonic() + 65
        while fixture['paths'] != set(PAGES) and time.monotonic() < deadline:
            time.sleep(0.2)
        assert fixture['paths'] == set(PAGES), f'No alarm checks with dashboard closed: {fixture}'
        time.sleep(4)
        page = context.new_page()
        page.goto(f'{base}/chrome-extension/dashboard.html')
        updated = wait_for_state(lambda s: s.get('lastAlarmAt') and s.get('lastSyncTrigger') == 'hourly' and not s.get('syncing') and s.get('lastExportResult'))
        assert updated['lastSyncAt'] > initial['lastSyncAt'], updated
        assert updated['lastExportResult'] == {'ok': False, 'reason': 'http_503'}, updated
        assert page.evaluate("!chrome.runtime.getManifest().permissions.includes('downloads')")
        page.locator('details summary').click()
        assert 'Local relay unavailable' in page.locator('#deliveryStatus').inner_text()
        print('Relay failure kept readings local and did not fall back to a browser download.', flush=True)
        assert updated['sourceStatus']['chatgpt']['status'] == 'auth_required', updated
        assert updated['sourceStatus']['fikra']['status'] == 'ok', updated
        assert len(updated['snapshots']) == 9, updated
        cursor_latest = [s for s in updated['snapshots'] if s.get('provider') == 'cursor'][-1]
        assert cursor_latest['metrics']['cursorModelsUsedPercent'] == 47, updated
        assert updated['recentChecks'][0]['readings'] == 5
        fikra_card = page.locator('.service').filter(has_text='Fikra API').first
        fikra_text = fikra_card.inner_text().lower()
        for expected in ('wallet balance', '$12.34', 'api cost · 90d', '$0.000123', '1,200', '1,000 input', '200 output', '50 cache-hit (separate)'):
            assert expected.lower() in fikra_text, fikra_text
        assert provider_tabs() == [origin + '/dashboard/spending']
        assert '25% used' in existing.locator('pre').inner_text(), 'User tab was reloaded or navigated'
        assert '5/7 fresh readings' in page.locator('#syncStatus').inner_text()
        print('Native alarm ran with dashboard closed, Fikra usage rendered separately from wallet balance, and the existing user tab stayed untouched.', flush=True)

        with page.expect_download() as pending_download:
            page.locator('#exportButton').click()
        assert pending_download.value.suggested_filename.endswith('.json')
        print('Explicit Export data still works.', flush=True)

        page.locator('#autoSync').uncheck()
        for _ in range(40):
            if not page.evaluate('name => chrome.alarms.get(name)', ALARM):
                break
            page.wait_for_timeout(250)
        else:
            raise AssertionError('Pausing auto-sync did not cancel the native alarm')
        print('Pausing auto-sync canceled the native alarm.', flush=True)
    finally:
        context.close()
        server.shutdown()
