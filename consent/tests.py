"""Tests for the cookie-consent system.

Covers: first-visit banner markup, gating of analytics, the JSON API (accept,
reject, customize, invalid payload, method guard), the no-JS preferences page,
cookie persistence and consent expiry.
"""
import json
import time
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .constants import OPTIONAL_CATEGORY_KEYS
from .models import ConsentRecord, hash_ip


class ConsentApiTests(TestCase):
    def setUp(self):
        self.url = reverse('consent:api')

    def _post(self, payload):
        return self.client.post(
            self.url, data=json.dumps(payload), content_type='application/json',
        )

    def test_accept_all_creates_record_and_cookie(self):
        resp = self._post({'analytics': True, 'marketing': True, 'functional': True})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body['status'], 'ok')
        self.assertTrue(body['consent']['analytics'])

        record = ConsentRecord.objects.get()
        self.assertTrue(record.analytics and record.marketing and record.functional)
        self.assertEqual(record.action, 'accept_all')

        cookie = resp.cookies['owc_consent']
        self.assertFalse(cookie['httponly'])
        payload = json.loads(cookie.value)
        self.assertTrue(payload['analytics'])
        self.assertEqual(payload['id'], str(record.consent_id))

    def test_reject_non_essential(self):
        resp = self._post({'analytics': False, 'marketing': False, 'functional': False})
        self.assertEqual(resp.status_code, 200)
        record = ConsentRecord.objects.get()
        self.assertFalse(record.analytics or record.marketing or record.functional)
        self.assertEqual(record.action, 'reject_all')

    def test_customize_selection(self):
        resp = self._post({
            'analytics': True, 'marketing': False, 'functional': True, 'action': 'customize',
        })
        self.assertEqual(resp.status_code, 200)
        record = ConsentRecord.objects.get()
        self.assertTrue(record.analytics)
        self.assertFalse(record.marketing)
        self.assertTrue(record.functional)

    def test_same_consent_id_updates_in_place(self):
        first = self._post({'analytics': True}).json()['consent']['consent_id']
        self._post({'consent_id': first, 'analytics': False})
        self.assertEqual(ConsentRecord.objects.count(), 1)
        self.assertFalse(ConsentRecord.objects.get().analytics)

    def test_invalid_json_is_rejected(self):
        resp = self.client.post(self.url, data='not json', content_type='application/json')
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()['status'], 'error')

    def test_get_is_not_allowed(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)

    def test_ip_is_hashed_not_stored_raw(self):
        self._post({'analytics': True})
        record = ConsentRecord.objects.get()
        self.assertNotIn('.', record.ip_hash)
        self.assertEqual(len(record.ip_hash), 64)

    def test_authenticated_user_is_linked(self):
        user = get_user_model().objects.create_user('carl', password='x')
        self.client.force_login(user)
        self._post({'analytics': True})
        self.assertEqual(ConsentRecord.objects.get().user, user)


class ConsentModelTests(TestCase):
    def test_hash_ip_is_stable_and_salted(self):
        self.assertEqual(hash_ip('1.2.3.4'), hash_ip('1.2.3.4'))
        self.assertNotEqual(hash_ip('1.2.3.4'), hash_ip('4.3.2.1'))
        self.assertEqual(hash_ip(''), '')

    def test_expired_consent_withdraws_optional_categories(self):
        record = ConsentRecord.objects.create(
            analytics=True, marketing=True, functional=True,
            expires_at=timezone.now() - timedelta(days=1),
        )
        self.assertTrue(record.is_expired())
        self.assertTrue(record.granted('necessary'))
        for key in OPTIONAL_CATEGORY_KEYS:
            self.assertFalse(record.granted(key))

    def test_as_dict_reports_current_state(self):
        record = ConsentRecord.objects.create(analytics=True)
        data = record.as_dict()
        self.assertTrue(data['necessary'])
        self.assertTrue(data['analytics'])
        self.assertFalse(data['marketing'])


class ConsentPreferencesPageTests(TestCase):
    def test_page_renders_categories(self):
        resp = self.client.get(reverse('consent:preferences'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Strictly Necessary Cookies')
        self.assertContains(resp, 'Analytics Cookies')

    def test_post_saves_selection_and_sets_cookie(self):
        resp = self.client.post(reverse('consent:preferences'), {
            'analytics': 'on', 'functional': 'on',
        })
        self.assertEqual(resp.status_code, 302)
        record = ConsentRecord.objects.get()
        self.assertTrue(record.analytics)
        self.assertFalse(record.marketing)
        self.assertTrue(record.functional)
        self.assertIn('owc_consent', resp.cookies)

    def test_cookie_settings_redirect(self):
        resp = self.client.get(reverse('cookie_settings'))
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.url, reverse('consent:preferences'))


class ConsentIntegrationTests(TestCase):
    def test_homepage_renders_banner_and_gates_analytics(self):
        resp = self.client.get(reverse('home:home'))
        self.assertEqual(resp.status_code, 200)
        content = resp.content.decode()
        # Banner + modal surface present.
        self.assertIn('owc-consent-root', content)
        self.assertIn('owc-consent-config', content)
        # The real GA tag is NOT loaded up-front; only the consent-gated loader.
        self.assertNotIn('googletagmanager.com/gtag/js?id=', content)
        self.assertIn('OnWebAppConsent', content)
