"""Create the Phase 3 'Website Data Collection Bot' demo workflow.

The command never executes the workflow and never approves its version. An
operator must verify authorization for the target site, add/confirm the
client-scoped allowlist entry, and approve the immutable version through the
existing staff workflow before an internal execution can be queued.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Max

from automation.models import AutomationWorkflow, BrowserDomainAllowlist, WorkflowVersion
from automation.security.ssrf import is_ip_literal, normalise_hostname
from crm.models import Customer


class Command(BaseCommand):
    help = 'Seed an unapproved, client-scoped Website Data Collection Bot workflow.'

    def add_arguments(self, parser):
        parser.add_argument('--customer-id', type=int, required=True)
        parser.add_argument('--start-url', required=True)
        parser.add_argument('--domain', help='Hostname to allowlist; defaults to the start URL hostname.')
        parser.add_argument('--title', default='Website Data Collection Bot')
        parser.add_argument(
            '--confirm-authorized',
            action='store_true',
            help='Required acknowledgement that the client authorized this website.',
        )

    def handle(self, *args, **options):
        if not options['confirm_authorized']:
            raise CommandError('Pass --confirm-authorized only for websites the client has approved.')

        customer = Customer.objects.filter(pk=options['customer_id']).first()
        if customer is None:
            raise CommandError('Customer does not exist.')

        start_url = (options['start_url'] or '').strip()
        parsed = urlsplit(start_url)
        if parsed.scheme.lower() not in {'http', 'https'} or not parsed.hostname:
            raise CommandError('--start-url must be an absolute http(s) URL.')
        if parsed.username or parsed.password:
            raise CommandError('--start-url must not contain credentials.')

        try:
            url_hostname = normalise_hostname(parsed.hostname)
        except ValueError as exc:
            raise CommandError('Invalid hostname in --start-url.') from exc
        if is_ip_literal(url_hostname):
            raise CommandError('--start-url must use a DNS hostname, not an IP address.')

        domain = options.get('domain') or url_hostname
        try:
            allowed_hostname = normalise_hostname(domain)
        except ValueError as exc:
            raise CommandError('Invalid --domain.') from exc
        if is_ip_literal(allowed_hostname):
            raise CommandError('--domain must be a DNS hostname, not an IP address.')
        if url_hostname != allowed_hostname and not url_hostname.endswith(f'.{allowed_hostname}'):
            raise CommandError('--start-url hostname must be the allowed domain or one of its subdomains.')

        config = {
            'steps': [
                {
                    'type': 'navigate',
                    'config': {
                        'url': start_url,
                        'wait_for': {'selector': 'h1', 'state': 'visible'},
                    },
                },
                {
                    'type': 'wait',
                    'config': {'selector': '#records .data-row', 'state': 'visible'},
                },
                {
                    'type': 'extract',
                    'config': {
                        'fields': [
                            {
                                'name': 'page_title',
                                'selector': '#page-title',
                                'type': 'text',
                                'required': True,
                            },
                            {
                                'name': 'records',
                                'selector': '#records .data-row',
                                'type': 'text',
                                'multiple': True,
                                'required': True,
                            },
                        ],
                    },
                },
                {
                    'type': 'save_result',
                    'config': {
                        'data': {
                            'workflow': 'Website Data Collection Bot',
                            'summary': 'Structured fields collected from the authorized page.',
                        },
                        'refs': {
                            'title': 'extract.page_title',
                            'records': 'extract.records',
                        },
                    },
                },
                {
                    'type': 'screenshot',
                    'config': {'full_page': True, 'name': 'website-data-collection.png'},
                },
            ],
        }

        with transaction.atomic():
            allowlist_entry, _ = BrowserDomainAllowlist.objects.get_or_create(
                customer=customer,
                hostname=allowed_hostname,
                defaults={
                    'include_subdomains': True,
                    'is_active': True,
                    'notes': 'Created by Website Data Collection Bot demo seed.',
                },
            )
            workflow = AutomationWorkflow.objects.create(
                customer=customer,
                title=options['title'],
                description=f'Collects authorized fields from {allowed_hostname}.',
                status='active',
                trigger='manual',
                managed_internally=True,
                config=config,
            )
            next_number = (
                WorkflowVersion.objects.filter(workflow=workflow)
                .aggregate(Max('version_number'))['version_number__max'] or 0
            ) + 1
            version = WorkflowVersion.objects.create(
                workflow=workflow,
                version_number=next_number,
                config=config,
                change_log='Phase 3 Website Data Collection Bot demo.',
                approved=False,
            )

        self.stdout.write(self.style.SUCCESS(
            f'Created workflow #{workflow.pk} with unapproved version v{version.version_number}.'
        ))
        self.stdout.write(
            f'Allowlist entry #{allowlist_entry.pk}: {allowlist_entry.hostname} '
            f'(subdomains={allowlist_entry.include_subdomains}).'
        )
        self.stdout.write('Review and approve the version in the internal RPA UI before execution.')
