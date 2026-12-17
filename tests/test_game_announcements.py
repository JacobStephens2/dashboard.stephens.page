"""Run with python -m unittest discover -s tests. No external requests or mail."""
import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

settings = dict(ADMIN_PASSWORD_HASH='unit-test', SESSION_SECRET='unit-test')
for prefix in ('ARTIFACT', 'EXODUS', 'EVENT', 'SKYLAR'):
    for field in ('HOST', 'USER', 'PASS', 'NAME'):
        settings[f'{prefix}_DB_{field}'] = 'test'

with patch.dict(os.environ, settings):
    from app.main import app, nl, require_auth


class GameAnnouncements(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        app.dependency_overrides[require_auth] = lambda: None
        self.addCleanup(app.dependency_overrides.pop, require_auth)
        self.service = self.enterContext(patch.object(nl.httpx, 'AsyncClient')).return_value.__aenter__.return_value
        self.service.get.return_value.json = lambda: {
            'list': 'games', 'stats': {'confirmed': 8, 'pending': 2, 'unsubscribed': 1},
            'sends': [{'id': 17, 'subject': 'A new game', 'sent_at': 1771111111, 'recipient_count': 7}],
        }
        self.service.get.return_value.raise_for_status = lambda: None
        self.service.post.return_value.json = lambda: {'ok': True}
        self.service.post.return_value.raise_for_status = lambda: None
        self.service.post.return_value.text = 'Preview'
        self.compose = '/newsletter/compose'
        self.payload = {'subject': 'Game update', 'body_html': '<p>Play the game</p>', 'audience': 'games'}

    def test_composer_and_preview(self):
        page = self.client.get(self.compose + '?list=games')
        self.assertEqual(page.status_code, 200)
        self.assertIn('Send to Games subscribers', page.text)
        self.assertIn('A new game', page.text)
        self.assertNotIn('Load from post', page.text)
        self.assertEqual(self.service.get.call_args.kwargs['params'], {'list': 'games'})
        self.client.post(self.compose + '/preview', data=self.payload)
        self.assertEqual(self.service.post.call_args.kwargs['json']['list'], 'games')
        default = self.client.get(self.compose)
        self.assertIn('Send to blog subscribers', default.text)
        self.assertIn('Load from post', default.text)

    def test_test_email_cannot_become_broadcast(self):
        for extra in ({}, {'delivery': 'test', 'test_email': ' '}, {'delivery': 'confirmed', 'audience': 'unknown'}):
            res = self.client.post(self.compose + '/send', data={**self.payload, **extra})
            self.assertIn(res.status_code, [400, 422])
        self.service.post.assert_not_called()
        res = self.client.post(self.compose + '/send', data={
            **self.payload, 'delivery': 'test', 'test_email': 'tester@example.invalid',
        })
        self.assertTrue(res.json()['ok'])
        sent = self.service.post.call_args.kwargs['json']
        self.assertEqual(sent['test_email'], 'tester@example.invalid')
        self.assertEqual(sent['list'], 'games')

    def test_confirmed_games_only_and_no_default_list_fallback(self):
        payload = {**self.payload, 'delivery': 'confirmed'}
        res = self.client.post(self.compose + '/send', data=payload)
        self.assertTrue(res.json()['ok'])
        sent = self.service.post.call_args.kwargs['json']
        self.assertEqual((sent['list'], sent['test_email']), ('games', ''))
        self.service.post.reset_mock()
        for audience, count in [('stephens', 8), ('games', 0)]:
            self.service.get.return_value.json = lambda: {'list': audience, 'stats': {'confirmed': count}}
            res = self.client.post(self.compose + '/send', data=payload)
            self.assertFalse(res.json()['ok'])
        self.service.post.assert_not_called()
