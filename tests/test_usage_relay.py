import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import direct_collectors as dc
from scripts import format_usage_telegram as fmt
from scripts import usage_telegram_relay as relay


class UsageRelayTest(unittest.TestCase):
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


if __name__ == '__main__':
    unittest.main()
