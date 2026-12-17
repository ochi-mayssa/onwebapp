from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from ops_common.enums import ActorType
from ops_common.exceptions import (
    AuditEventImmutable,
    KillSwitchBlocked,
    PrincipalAuthenticationError,
)
from ops_governance.audit import record_event, verify_chain
from ops_governance.identity import (
    authenticate,
    create_principal,
    grant_scope,
    revoke_scope,
    set_active,
)
from ops_governance.kill_switch import is_intelligence_enabled, set_kill_switch
from ops_governance.models import ApprovalPolicy, AuditEvent, KillSwitch
from ops_governance.policies import required_approvals_for

User = get_user_model()


class IdentityIsolationTests(TestCase):
    def test_principal_is_not_a_django_privileged_user(self):
        principal, raw_token = create_principal('ops-ai')
        self.assertFalse(principal.is_staff)
        self.assertFalse(principal.is_superuser)
        self.assertFalse(principal.is_authenticated)
        self.assertNotIn(raw_token, principal.token_hash)
        self.assertTrue(raw_token.startswith(principal.token_prefix))

    def test_authentication_requires_an_active_principal(self):
        principal, raw_token = create_principal('ops-ai')
        with self.assertRaises(PrincipalAuthenticationError):
            authenticate(raw_token)

        set_active(principal, True)
        self.assertEqual(authenticate(raw_token).pk, principal.pk)

    def test_bad_token_is_rejected(self):
        create_principal('ops-ai', is_active=True)
        with self.assertRaises(PrincipalAuthenticationError):
            authenticate('ops_deadbeef_not-a-real-token')

    def test_scopes_are_explicit_and_expire(self):
        principal, _ = create_principal('ops-ai', is_active=True, scopes=['crm.read'])
        self.assertIn('crm.read', principal.active_scope_codes())
        self.assertNotIn('automation.read', principal.active_scope_codes())

        grant_scope(
            principal, 'automation.read', expires_at=timezone.now() - timedelta(minutes=1)
        )
        self.assertNotIn('automation.read', principal.active_scope_codes())

        revoke_scope(principal, 'crm.read')
        self.assertNotIn('crm.read', principal.active_scope_codes())


class KillSwitchTests(TestCase):
    def setUp(self):
        self.manager = User.objects.create_superuser('manager', 'm@example.com', 'secret123')
        self.regular = User.objects.create_user('regular', 'r@example.com', 'secret123')

    def test_default_is_disabled_and_fail_safe(self):
        self.assertFalse(KillSwitch.load().is_enabled)
        with override_settings(OPS_INTELLIGENCE_ENABLED=True):
            self.assertFalse(is_intelligence_enabled())

    def test_only_a_human_manager_can_change_the_switch(self):
        with self.assertRaises(KillSwitchBlocked):
            set_kill_switch(enabled=True, reason='test', actor_user=self.regular)

        set_kill_switch(enabled=True, reason='approved window', actor_user=self.manager)
        self.assertTrue(KillSwitch.load().is_enabled)

    def test_both_setting_and_switch_are_required(self):
        set_kill_switch(enabled=True, reason='approved window', actor_user=self.manager)
        with override_settings(OPS_INTELLIGENCE_ENABLED=False):
            self.assertFalse(is_intelligence_enabled())
        with override_settings(OPS_INTELLIGENCE_ENABLED=True):
            self.assertTrue(is_intelligence_enabled())

    def test_switch_changes_are_audited(self):
        set_kill_switch(enabled=True, reason='approved window', actor_user=self.manager)
        self.assertTrue(AuditEvent.objects.filter(event_type='kill_switch.changed').exists())


class AuditImmutabilityTests(TestCase):
    def test_chain_is_append_only_and_verifiable(self):
        first = record_event(event_type='test.one', action='one', payload={'a': 1})
        second = record_event(event_type='test.two', action='two', payload={'b': 'café'})
        self.assertEqual(first.sequence, 1)
        self.assertEqual(second.sequence, 2)
        self.assertEqual(second.previous_hash, first.event_hash)
        ok, reason = verify_chain()
        self.assertTrue(ok, reason)

    def test_existing_event_cannot_be_saved_again(self):
        event = record_event(event_type='test.one', action='one')
        event.action = 'tampered'
        with self.assertRaises(AuditEventImmutable):
            event.save()

    def test_event_cannot_be_deleted(self):
        event = record_event(event_type='test.one', action='one')
        with self.assertRaises(AuditEventImmutable):
            event.delete()
        with self.assertRaises(AuditEventImmutable):
            AuditEvent.objects.all().delete()

    def test_queryset_mutations_are_blocked(self):
        record_event(event_type='test.one', action='one')
        with self.assertRaises(AuditEventImmutable):
            AuditEvent.objects.all().update(action='tampered')
        with self.assertRaises(AuditEventImmutable):
            AuditEvent.objects.bulk_create([])

    def test_payload_secrets_are_redacted_before_storage(self):
        event = record_event(
            event_type='test.secret',
            action='test',
            payload={'api_key': 'sk_live_should_not_persist', 'note': 'token=abc123'},
        )
        stored = str(event.payload)
        self.assertNotIn('sk_live_should_not_persist', stored)
        self.assertNotIn('abc123', stored)


class ApprovalPolicyTests(TestCase):
    def test_defaults_and_floor(self):
        self.assertEqual(required_approvals_for('low'), 1)
        self.assertEqual(required_approvals_for('medium'), 1)
        self.assertEqual(required_approvals_for('high'), 2)
        self.assertEqual(required_approvals_for('critical'), 2)

        ApprovalPolicy.objects.create(risk_class='critical', required_approvals=1)
        self.assertEqual(required_approvals_for('critical'), 2)
