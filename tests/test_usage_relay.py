import json
import tempfile
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest.mock import patch

from scripts import direct_collectors as dc
from scripts import format_usage_telegram as fmt
from scripts import usage_telegram_relay as relay


class FakeJsonResponse:
    def __init__(self, payload):
        self.payload = json.dumps(payload).encode('utf-8')

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return self.payload


class UsageRelayTest(unittest.TestCase):
    def test_polling_settings_default_persist_validation_and_reenable(self):
        import threading
        import urllib.request
        from http.server import ThreadingHTTPServer
        with tempfile.TemporaryDirectory() as tmp:
            handler = type('SettingsHandler', (relay.Handler,), {'data_dir': Path(tmp)})
            server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            base = f'http://127.0.0.1:{server.server_port}/settings'
            try:
                with urllib.request.urlopen(base) as response:
                    self.assertEqual(json.load(response), {'ollamaCloudEnabled': False})
                for enabled in (True, False):
                    request = urllib.request.Request(base, data=json.dumps({'ollamaCloudEnabled': enabled}).encode(), headers={'Content-Type': 'application/json'}, method='POST')
                    with urllib.request.urlopen(request) as response:
                        self.assertEqual(json.load(response)['ollamaCloudEnabled'], enabled)
                    self.assertEqual(json.loads((Path(tmp) / relay.SETTINGS_NAME).read_text())['ollamaCloudEnabled'], enabled)
                request = urllib.request.Request(base, data=b'{"ollamaCloudEnabled":"true"}', method='POST')
                with self.assertRaises(urllib.error.HTTPError) as err:
                    urllib.request.urlopen(request)
                self.assertEqual(err.exception.code, 400)
            finally:
                server.shutdown()
                server.server_close()
                worker.join()


    def test_hourly_export_uses_app_storage_and_never_copies_to_downloads(self):
        payload = {
            'schema': 'ai-usage-monitor/v1',
            'lastSyncAt': '2025-01-01T01:00:00Z',
            'lastSyncTrigger': 'hourly',
            'latest': {},
        }
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            downloads = home / 'Downloads'
            downloads.mkdir()
            data_dir = home / '.local' / 'share' / 'ai-usage-monitor'
            with (
                patch.object(Path, 'home', return_value=home),
                patch.object(relay, 'publish_to_contabo') as publish,
                patch.object(relay, 'format_message', return_value='Fixture digest'),
                patch.object(relay, 'notify_telegram') as notify,
            ):
                result = relay.handle_payload(payload, data_dir)

            latest = data_dir / 'latest.json'
            self.assertEqual(result, {'ok': True, 'saved': str(latest), 'notified': True})
            self.assertEqual(json.loads(latest.read_text(encoding='utf-8')), payload)
            publish.assert_called_once_with(latest)
            notify.assert_called_once_with('Fixture digest')
            self.assertFalse((downloads / 'ai-usage-monitor').exists())

    def test_merge_preserves_browser_only_ollama_across_direct_syncs(self):
        existing = {
            'latest': {
                'ollama': {'provider': 'ollama', 'capturedAt': '2026-12-03T07:00:00Z', 'metrics': {'weeklyUsedPercent': 20}},
                'chatgpt': {'provider': 'chatgpt', 'capturedAt': '2026-12-03T06:00:00Z', 'metrics': {'fiveHourRemainingPercent': 90}},
            },
            'sourceStatus': {
                'ollama': {'status': 'ok', 'attemptedAt': '2026-12-03T07:00:00Z'},
            },
        }
        incoming = {
            'latest': {
                'chatgpt': {'provider': 'chatgpt', 'capturedAt': '2026-12-03T07:30:00Z', 'metrics': {'fiveHourRemainingPercent': 84}},
                'chatgpt2': {'provider': 'chatgpt2', 'capturedAt': '2026-12-03T07:30:00Z', 'metrics': {'fiveHourRemainingPercent': 50}},
                'nous': {'provider': 'nous', 'capturedAt': '2026-12-03T07:30:00Z', 'metrics': {'dailyUsedPercent': 35.8}},
            },
            'sourceStatus': {
                'chatgpt2': {'status': 'ok', 'attemptedAt': '2026-12-03T07:30:00Z'},
                'nous': {'status': 'ok', 'attemptedAt': '2026-12-03T07:30:00Z'},
            },
        }
        merged = relay._merge_payloads(existing, incoming)
        self.assertEqual(merged['latest']['ollama']['metrics']['weeklyUsedPercent'], 20)
        self.assertEqual(merged['latest']['chatgpt']['metrics']['fiveHourRemainingPercent'], 84)
        self.assertEqual(merged['latest']['chatgpt2']['metrics']['fiveHourRemainingPercent'], 50)
        self.assertEqual(merged['latest']['nous']['metrics']['dailyUsedPercent'], 35.8)

    def test_cors_only_allows_extension_and_localhost_origins(self):
        self.assertEqual(
            relay._allowed_cors_origin('chrome-extension://abcdef'),
            'chrome-extension://abcdef',
        )
        self.assertEqual(
            relay._allowed_cors_origin('http://127.0.0.1:8792'),
            'http://127.0.0.1:8792',
        )
        self.assertIsNone(relay._allowed_cors_origin('https://evil.example.com'))

    def test_direct_collectors_parsers_and_slot_assignment(self):
        creds = [
            {'email': 'work@example.com', 'access_token': 't1', 'account_id': 'a1', 'plan_type': 'team'},
            {'email': 'me@gmail.com', 'access_token': 't2', 'account_id': 'a2', 'plan_type': 'team'},
        ]
        assigned = dc._assign_chatgpt_slots(creds, {
            'chatgpt': {'email': 'me@gmail.com', 'label': 'Personal'},
            'chatgpt2': {'email': 'work@example.com', 'label': 'Work'},
        })
        self.assertEqual([(s, c['email'], lbl) for s, c, lbl in assigned], [
            ('chatgpt', 'me@gmail.com', 'Personal'),
            ('chatgpt2', 'work@example.com', 'Work'),
        ])

        cg = dc._parse_chatgpt_wham_response(
            'chatgpt2',
            {
                'plan_type': 'team',
                'rate_limit': {
                    'primary_window': {'used_percent': 50, 'reset_after_seconds': 3660},
                    'secondary_window': {'used_percent': 37, 'reset_after_seconds': 90000},
                },
            },
            account_label='Work',
            captured_at='2026-12-03T07:30:00Z',
        )
        self.assertEqual(cg['status'], 'ok')
        self.assertEqual(cg['snapshot']['metrics']['fiveHourRemainingPercent'], 50.0)
        self.assertEqual(cg['snapshot']['metrics']['weeklyRemainingPercent'], 63.0)
        self.assertEqual(cg['snapshot']['account'], 'Work')
        self.assertEqual(cg['snapshot']['plan'], 'Team')

        nous = dc._parse_nous_helper_payload(
            {
                'logged_in': True,
                'plan': 'Hermes Plus',
                'topupCredits': 0.0,
                'renews': '2026-12-30T11:50:15.000Z',
                'windows': [
                    {'label': 'Today', 'usedPercent': 35.84, 'resetAt': '2026-12-03T16:49:09+00:00'},
                    {'label': 'This week', 'usedPercent': 67.6, 'resetAt': '2026-12-07T11:59:10+00:00'},
                    {'label': 'This month', 'usedPercent': 22.53, 'resetAt': '2026-12-30T11:50:15+00:00'},
                ],
            },
            captured_at='2026-12-03T07:30:00Z',
        )
        self.assertEqual(nous['status'], 'ok')
        self.assertEqual(nous['snapshot']['plan'], 'Hermes Plus')
        self.assertEqual(nous['snapshot']['metrics']['dailyUsedPercent'], 35.8)
        self.assertEqual(nous['snapshot']['metrics']['weeklyUsedPercent'], 67.6)
        self.assertEqual(nous['snapshot']['metrics']['monthlyUsedPercent'], 22.5)
        self.assertEqual(nous['snapshot']['metrics']['topupCredits'], 0.0)

        cursor = dc._parse_cursor_api_response(
            {
                'billingCycleEnd': '1798017989000',
                'planUsage': {'autoPercentUsed': 13.78, 'apiPercentUsed': 4.38},
                'spendLimitUsage': {'individualLimit': 10000, 'individualRemaining': 9500},
            },
            {'planInfo': {'planName': 'Pro'}},
            captured_at='2026-12-03T07:30:00Z',
        )
        self.assertEqual(cursor['status'], 'ok')
        self.assertEqual(cursor['snapshot']['plan'], 'Pro')
        self.assertEqual(cursor['snapshot']['metrics']['cursorModelsUsedPercent'], 13.8)
        self.assertEqual(cursor['snapshot']['metrics']['otherModelsUsedPercent'], 4.4)
        self.assertEqual(cursor['snapshot']['metrics']['onDemandSpent'], 5.0)
        self.assertEqual(cursor['snapshot']['metrics']['onDemandLimit'], 100.0)

    def test_telegram_formatter_includes_both_chatgpt_accounts_and_nous(self):
        msg = fmt.format_telegram_summary({
            'lastSyncAt': '2026-12-03T07:30:00Z',
            'lastSyncTrigger': 'relay_hourly',
            'host': 'hp',
            'latest': {
                'cursor': {'provider': 'cursor', 'plan': 'Pro', 'metrics': {'cursorModelsUsedPercent': 13.8}},
                'chatgpt': {'provider': 'chatgpt', 'account': 'Personal', 'plan': 'Team', 'metrics': {'fiveHourRemainingPercent': 84, 'weeklyRemainingPercent': 87}},
                'chatgpt2': {'provider': 'chatgpt2', 'account': 'Retro', 'plan': 'Team', 'metrics': {'fiveHourRemainingPercent': 50, 'weeklyRemainingPercent': 63}},
                'nous': {'provider': 'nous', 'plan': 'Hermes Plus', 'metrics': {'dailyUsedPercent': 35.8, 'weeklyUsedPercent': 67.6, 'monthlyUsedPercent': 22.5, 'topupCredits': 0}},
                'ollama': {'provider': 'ollama', 'metrics': {'usageCredits': 0, 'weeklyUsedPercent': 100}},
            },
        })
        self.assertIn('ChatGPT tools #1 · Personal · Team', msg)
        self.assertIn('ChatGPT tools #2 · Retro · Team', msg)
        self.assertIn('Nous Hermes · Hermes Plus', msg)
        self.assertIn('today 35.8% used', msg)

    def test_telegram_formatter_reports_fikra_usage_separately_from_wallet(self):
        msg = fmt.format_telegram_summary({
            'latest': {
                'antigravity': {
                    'provider': 'antigravity',
                    'metrics': {'geminiFiveHourRemainingPercent': 77},
                },
                'fikra': {
                    'provider': 'fikra',
                    'metrics': {
                        'walletUsd': 12.34,
                        'paidCreditUsd': 12.34,
                        'usageStatus': 'ok',
                        'usageWindowDays': 90,
                        'usageRequests': 7,
                        'usagePromptTokens': 1000,
                        'usageCompletionTokens': 200,
                        'usageCacheHitTokens': 50,
                        'usageTotalTokens': 1200,
                        'usageCostUsd': 0.000123,
                        'lastUsageDate': '2026-01-02',
                    },
                },
            },
        })
        self.assertIn('Antigravity', msg)
        self.assertIn('Gemini 5h 77% left', msg)
        self.assertIn('Fikra API', msg)
        self.assertIn('wallet $12.34', msg)
        self.assertIn('90d $0.000123', msg)
        self.assertIn('1,200 tokens', msg)
        self.assertIn('7 requests', msg)
        self.assertIn('50 cache-hit tokens (separate)', msg)
        self.assertIn('last activity 2 Jan 2026', msg)

        partial_msg = fmt.format_telegram_summary({
            'latest': {
                'fikra': {
                    'provider': 'fikra',
                    'metrics': {
                        'walletStatus': 'unavailable',
                        'usageStatus': 'ok',
                        'usageCostUsd': 0.000123,
                    },
                },
            },
        })
        self.assertIn('wallet unavailable', partial_msg)
        self.assertIn('90d $0.000123', partial_msg)


class FikraUsageCollectorTest(unittest.TestCase):
    def _balance_response(self):
        return FakeJsonResponse({
            'paid_credit': 12.34,
            'total': 12.34,
            'free_allocation': {'remaining': 0.0},
            'exhausted': False,
        })

    def test_collect_fikra_keeps_wallet_separate_from_90_day_usage(self):
        usage = FakeJsonResponse({
            'object': 'usage',
            'days': 90,
            'totals': {
                'requests': 7,
                'prompt_tokens': 1000,
                'completion_tokens': 200,
                'cache_hit_tokens': 50,
                'cost_usd': 0.000123,
            },
            'daily': [
                {'date': '2026-01-01', 'requests': 5, 'prompt_tokens': 600, 'completion_tokens': 100, 'cache_hit_tokens': 30, 'cost_usd': 0.000080},
                {'date': '2026-01-02', 'requests': 2, 'prompt_tokens': 400, 'completion_tokens': 100, 'cache_hit_tokens': 20, 'cost_usd': 0.000043},
            ],
        })
        with (
            patch.object(dc, '_load_env_key', return_value='fk_live_synthetic_test_key'),
            patch.object(dc.urllib.request, 'urlopen', side_effect=[self._balance_response(), usage]) as urlopen,
        ):
            result = dc.collect_fikra()

        if result is None:
            self.fail('Fikra collector returned no result for a synthetic key')
        self.assertEqual(result['status'], 'ok')
        metrics = result['snapshot']['metrics']
        self.assertEqual(metrics['walletUsd'], 12.34)
        self.assertEqual(metrics['paidCreditUsd'], 12.34)
        self.assertEqual(metrics['usageStatus'], 'ok')
        self.assertEqual(metrics['usageWindowDays'], 90)
        self.assertEqual(metrics['usageRequests'], 7)
        self.assertEqual(metrics['usagePromptTokens'], 1000)
        self.assertEqual(metrics['usageCompletionTokens'], 200)
        self.assertEqual(metrics['usageCacheHitTokens'], 50)
        self.assertEqual(metrics['usageTotalTokens'], 1200)
        self.assertEqual(metrics['usageCostUsd'], 0.000123)
        self.assertEqual(metrics['lastUsageDate'], '2026-01-02')
        self.assertEqual(
            [call.args[0].full_url for call in urlopen.call_args_list],
            ['https://api.fikraapi.co.ke/v1/balance', 'https://api.fikraapi.co.ke/v1/usage?days=90'],
        )

    def test_usage_report_failure_does_not_discard_a_good_wallet_reading(self):
        error = urllib.error.HTTPError(
            'https://api.fikraapi.co.ke/v1/usage?days=90', 503, 'Unavailable', Message(), None
        )
        with (
            patch.object(dc, '_load_env_key', return_value='fk_live_synthetic_test_key'),
            patch.object(dc.urllib.request, 'urlopen', side_effect=[self._balance_response(), error]),
        ):
            result = dc.collect_fikra()

        if result is None:
            self.fail('Fikra collector returned no result for a synthetic key')
        self.assertEqual(result['status'], 'ok')
        metrics = result['snapshot']['metrics']
        self.assertEqual(metrics['walletUsd'], 12.34)
        self.assertEqual(metrics['usageStatus'], 'unavailable')
        self.assertEqual(metrics['usageMessage'], 'Usage report returned HTTP 503.')

    def test_usage_totals_survive_a_wallet_endpoint_failure(self):
        wallet_error = urllib.error.HTTPError(
            'https://api.fikraapi.co.ke/v1/balance', 503, 'Unavailable', Message(), None
        )
        usage = FakeJsonResponse({
            'days': 90,
            'totals': {
                'requests': 7,
                'prompt_tokens': 1000,
                'completion_tokens': 200,
                'cache_hit_tokens': 50,
                'cost_usd': 0.000123,
            },
            'daily': [{'date': '2026-01-02'}],
        })
        with (
            patch.object(dc, '_load_env_key', return_value='fk_live_synthetic_test_key'),
            patch.object(dc.urllib.request, 'urlopen', side_effect=[wallet_error, usage]),
        ):
            result = dc.collect_fikra()

        if result is None:
            self.fail('Fikra collector returned no result for a synthetic key')
        self.assertEqual(result['status'], 'ok')
        metrics = result['snapshot']['metrics']
        self.assertIsNone(metrics['walletUsd'])
        self.assertEqual(metrics['walletStatus'], 'unavailable')
        self.assertIn('HTTP 503', metrics['walletMessage'])
        self.assertEqual(metrics['usageStatus'], 'ok')
        self.assertEqual(metrics['usageTotalTokens'], 1200)


class PersistentAuthAndMergeTest(unittest.TestCase):
    def _make_jwt(self, payload: dict) -> str:
        import base64
        header = base64.urlsafe_b64encode(json.dumps({'alg': 'RS256'}).encode()).decode().rstrip('=')
        body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip('=')
        return f'{header}.{body}.sig'

    def test_codex_oauth_auto_refreshes_expired_token_and_persists(self):
        with tempfile.TemporaryDirectory() as tmp:
            auth_path = Path(tmp) / 'auth.json'
            old_jwt = self._make_jwt({'exp': 1000, 'client_id': 'app_test', 'email': 'work@example.com'})
            new_jwt = self._make_jwt({'exp': 9999999999, 'client_id': 'app_test', 'email': 'work@example.com'})
            auth_path.write_text(json.dumps({
                'tokens': {
                    'access_token': old_jwt,
                    'refresh_token': 'rt_old',
                    'account_id': 'acct_1',
                },
            }), encoding='utf-8')

            creds = dc._discover_codex_credentials(cliproxy_dir=Path(tmp) / 'none', codex_auth_path=auth_path)
            self.assertEqual(len(creds), 1)
            self.assertTrue(dc._token_needs_refresh(creds[0]))

            refresh_resp = FakeJsonResponse({
                'access_token': new_jwt,
                'refresh_token': 'rt_new',
            })
            usage_resp = FakeJsonResponse({
                'plan_type': 'team',
                'rate_limit': {
                    'primary_window': {'used_percent': 10, 'reset_after_seconds': 3600},
                    'secondary_window': {'used_percent': 25, 'reset_after_seconds': 86400},
                },
            })
            with patch.object(dc.urllib.request, 'urlopen', side_effect=[refresh_resp, usage_resp]) as urlopen:
                result = dc._fetch_chatgpt_slot('chatgpt2', creds[0], 'Retro')

            self.assertEqual(result['status'], 'ok')
            self.assertEqual(result['snapshot']['metrics']['fiveHourRemainingPercent'], 90.0)
            self.assertEqual(result['snapshot']['metrics']['weeklyRemainingPercent'], 75.0)
            self.assertEqual(urlopen.call_args_list[0].args[0].full_url, dc.OPENAI_OAUTH_TOKEN_URL)
            saved = json.loads(auth_path.read_text(encoding='utf-8'))
            self.assertEqual(saved['tokens']['access_token'], new_jwt)
            self.assertEqual(saved['tokens']['refresh_token'], 'rt_new')

    def test_cursor_macos_encrypted_safe_storage_blob_does_not_emit_false_401(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'state.vscdb'
            conn = sqlite3.connect(str(db))
            conn.execute('CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value TEXT)')
            conn.execute('INSERT INTO ItemTable VALUES (?, ?)', ('cursorAuth/accessToken', 'cursor-safe-encrypted-blob'))
            conn.commit()
            conn.close()
            with patch.object(dc, '_find_cursor_state_db', return_value=db):
                self.assertIsNone(dc.collect_cursor())

    def test_cross_host_merge_protects_fresh_ok_readings_from_peer_failures(self):
        mac_payload = {
            'host': 'mac',
            'lastSyncAt': '2026-12-17T11:30:00Z',
            'latest': {
                'antigravity': {'provider': 'antigravity', 'capturedAt': '2026-12-17T11:30:00Z', 'status': 'ok', 'metrics': {'geminiFiveHourRemainingPercent': 95}},
            },
            'sourceStatus': {
                'antigravity': {'status': 'ok', 'attemptedAt': '2026-12-17T11:30:00Z', 'lastSuccessAt': '2026-12-17T11:30:00Z', 'host': 'mac'},
            },
        }
        hp_payload = {
            'host': 'hp',
            'lastSyncAt': '2026-12-17T11:35:00Z',
            'latest': {
                'cursor': {'provider': 'cursor', 'capturedAt': '2026-12-17T11:35:00Z', 'status': 'ok', 'metrics': {'cursorModelsUsedPercent': 80}},
            },
            'sourceStatus': {
                'cursor': {'status': 'ok', 'attemptedAt': '2026-12-17T11:35:00Z', 'lastSuccessAt': '2026-12-17T11:35:00Z', 'host': 'hp'},
                'antigravity': {'status': 'unavailable', 'attemptedAt': '2026-12-17T11:35:00Z', 'message': 'Local relay needed', 'host': 'hp'},
            },
        }
        merged = relay._merge_payloads(mac_payload, hp_payload)
        self.assertEqual(merged['sourceStatus']['antigravity']['status'], 'ok')
        self.assertEqual(merged['sourceStatus']['antigravity']['host'], 'mac')
        self.assertEqual(merged['sourceStatus']['cursor']['status'], 'ok')
        self.assertEqual(merged['sourceStatus']['cursor']['host'], 'hp')
        self.assertIn('mac', merged['hosts'])
        self.assertIn('hp', merged['hosts'])

    def test_static_whitelist_exposes_standalone_dashboard(self):
        for route in ('/', '/dashboard', '/dashboard.js', '/src/recommend.mjs'):
            self.assertIn(route, relay.STATIC_WHITELIST)
            path, _ctype = relay.STATIC_WHITELIST[route]
            self.assertTrue(path.is_file(), f'Missing static asset for {route}: {path}')


if __name__ == '__main__':
    unittest.main()
