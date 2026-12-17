from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from automation.models import AutomationExecution
from ops_common.enums import ApprovalDecision, ProposalStatus
from ops_common.exceptions import ApprovalError
from ops_governance.identity import create_principal
from ops_orchestrator.models import ApprovalRecord, OperationalProposal
from ops_orchestrator.services import (
    create_proposal,
    expire_proposal,
    record_decision,
    submit_proposal,
    withdraw_proposal,
)

User = get_user_model()


def make_proposal(requester, risk_class='high'):
    return create_proposal(
        title='Investigate failed runs',
        summary='Read the failure codes and suggest a review step.',
        intent='investigate_failures',
        risk_class=risk_class,
        reversible=True,
        confidence=0.4,
        requested_by_human=requester,
        steps=[{'order': 1, 'action': 'review', 'description': 'Review the failed runs.'}],
        evidence=[{'source': 'automation', 'reference': 'execution:1'}],
        correlation_id='corr-1',
    )


class ProposalLifecycleTests(TestCase):
    def setUp(self):
        self.requester = User.objects.create_user('requester', 'req@example.com', 'secret123')
        self.approver1 = User.objects.create_superuser('approver1', 'a1@example.com', 'secret123')
        self.approver2 = User.objects.create_superuser('approver2', 'a2@example.com', 'secret123')
        self.outsider = User.objects.create_user('outsider', 'out@example.com', 'secret123')

    def test_draft_to_submitted_to_approved_requires_two_for_high_risk(self):
        proposal = make_proposal(self.requester)
        self.assertEqual(proposal.status, 'draft')
        self.assertEqual(proposal.approvals_required, 2)

        submit_proposal(proposal, self.requester)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, 'submitted')
        self.assertIsNotNone(proposal.submitted_at)

        record_decision(proposal, self.approver1, 'approve')
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, 'submitted')

        record_decision(proposal, self.approver2, 'approve')
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, 'approved')
        self.assertEqual(proposal.approved_by_id, self.approver2.pk)
        self.assertIsNotNone(proposal.decided_at)

    def test_low_risk_needs_one_approval(self):
        proposal = make_proposal(self.requester, risk_class='low')
        submit_proposal(proposal, self.requester)
        record_decision(proposal, self.approver1, 'approve')
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, 'approved')

    def test_rejection_is_terminal_and_recorded(self):
        proposal = make_proposal(self.requester)
        submit_proposal(proposal, self.requester)
        record_decision(proposal, self.approver1, 'reject', reason='Too risky')
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, 'rejected')
        self.assertEqual(proposal.rejected_by_id, self.approver1.pk)
        self.assertEqual(proposal.rejection_reason, 'Too risky')

    def test_withdraw_by_requester(self):
        proposal = make_proposal(self.requester)
        submit_proposal(proposal, self.requester)
        withdraw_proposal(proposal, self.requester)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, 'withdrawn')

    def test_only_draft_can_be_submitted(self):
        proposal = make_proposal(self.requester)
        submit_proposal(proposal, self.requester)
        with self.assertRaises(ApprovalError):
            submit_proposal(proposal, self.requester)

    def test_approval_does_not_execute_anything(self):
        before = AutomationExecution.objects.count()
        proposal = make_proposal(self.requester, risk_class='low')
        submit_proposal(proposal, self.requester)
        record_decision(proposal, self.approver1, 'approve')
        self.assertEqual(AutomationExecution.objects.count(), before)


class ApprovalAuthorizationTests(TestCase):
    def setUp(self):
        self.requester = User.objects.create_user('requester', 'req@example.com', 'secret123')
        self.approver = User.objects.create_superuser('approver', 'ap@example.com', 'secret123')
        self.outsider = User.objects.create_user('outsider', 'out@example.com', 'secret123')
        self.proposal = make_proposal(self.requester)
        submit_proposal(self.proposal, self.requester)

    def test_user_without_approval_role_is_denied(self):
        with self.assertRaises(ApprovalError):
            record_decision(self.proposal, self.outsider, 'approve')

    def test_requester_cannot_approve_own_proposal(self):
        # A superuser requester is otherwise authorized, so the self-approval
        # rule is what blocks this.
        requester = User.objects.create_superuser('selfapprover', 'self@example.com', 'secret123')
        proposal = make_proposal(requester)
        submit_proposal(proposal, requester)
        with self.assertRaises(ApprovalError):
            record_decision(proposal, requester, 'approve')

    def test_ai_principal_cannot_approve(self):
        principal, _ = create_principal('ops-ai', is_active=True, scopes=['ops.propose'])
        with self.assertRaises(ApprovalError):
            record_decision(self.proposal, principal, 'approve')

    def test_same_human_cannot_decide_twice(self):
        record_decision(self.proposal, self.approver, 'approve')
        with self.assertRaises(ApprovalError):
            record_decision(self.proposal, self.approver, 'approve')
        self.assertEqual(
            ApprovalRecord.objects.filter(proposal=self.proposal, approver=self.approver).count(), 1
        )

    def test_decision_requires_submitted_status(self):
        proposal = make_proposal(self.requester)
        with self.assertRaises(ApprovalError):
            record_decision(proposal, self.approver, 'approve')

    def test_approval_record_identifies_actual_human(self):
        record = record_decision(self.proposal, self.approver, 'approve')
        self.assertEqual(record.approver_user_id_snapshot, self.approver.pk)
        self.assertEqual(record.approver_username, 'approver')
        self.assertTrue(record.is_approval)


class ProposalExpirationRaceTests(TestCase):
    def setUp(self):
        self.requester = User.objects.create_user('expiry-requester', 'expiry-req@example.com', 'secret123')
        self.approver = User.objects.create_superuser('expiry-approver', 'expiry-ap@example.com', 'secret123')

    def test_expire_does_not_overwrite_approval_from_a_stale_snapshot(self):
        proposal = make_proposal(self.requester, risk_class='low')
        future = timezone.now() + timedelta(minutes=5)
        OperationalProposal.objects.filter(pk=proposal.pk).update(expires_at=future)
        submit_proposal(proposal, self.requester)

        # Simulate a worker that read the row before a human approved it and
        # whose local clock now sees the deadline as passed. The locked re-read
        # must use the database values, not this stale snapshot.
        stale = OperationalProposal.objects.get(pk=proposal.pk)
        stale.expires_at = timezone.now() - timedelta(seconds=1)

        record_decision(
            OperationalProposal.objects.get(pk=proposal.pk),
            self.approver,
            ApprovalDecision.APPROVE,
        )

        result = expire_proposal(stale)
        result.refresh_from_db()
        self.assertEqual(result.status, ProposalStatus.APPROVED)
        self.assertNotEqual(result.status, ProposalStatus.EXPIRED)
        self.assertEqual(
            ApprovalRecord.objects.filter(proposal=proposal, decision=ApprovalDecision.APPROVE).count(),
            1,
        )
