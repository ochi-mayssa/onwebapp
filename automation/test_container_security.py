"""Static checks for the production container-security boundaries.

These tests inspect the Dockerfiles and the production Compose file. They do not
build images or start containers; a live Docker/Compose run is still required
for runtime verification. They intentionally fail closed so that a future edit
cannot silently re-grant payment/email secrets to services that do not use them,
run application containers as root, or move migrations back into the default
image start command.

The expected sets below are derived from actual code usage:

* Stripe is used by web views, the automation billing API/webhook and the staff
  health dashboard. No Celery task uses it, so it is web-only.
* Resend/SMTP is used by the standard worker's email tasks and by web views. The
  browser worker never sends email, and Beat only publishes scheduled tasks.
* ``migrate`` and ``beat`` load Django/Celery settings (production fails fast at
  import without the core settings) but never execute web or email code.
* ``CELERY_RESULT_BACKEND`` defaults to the broker, so Beat/migrate do not need
  it; web, worker and browser keep it because they run Celery tasks.
* ``REDIS_URL`` defaults to the broker for cache/channel layers. Beat/migrate and
  the browser worker do not need an explicit cache database.
"""

from __future__ import annotations

import unittest
from pathlib import Path

from django.test import SimpleTestCase
from django.conf import settings

try:  # PyYAML is installed transitively via drf-spectacular.
    import yaml
except ImportError:  # pragma: no cover - defensive: skip YAML checks, keep text checks.
    yaml = None


BASE_DIR = Path(__file__).resolve().parent.parent
DOCKERFILE_PATH = BASE_DIR / 'Dockerfile'
BROWSER_DOCKERFILE_PATH = BASE_DIR / 'Dockerfile.browser'
COMPOSE_PATH = BASE_DIR / 'docker-compose.automation.prod.yml'
DOCKERIGNORE_PATH = BASE_DIR / '.dockerignore'

RUNTIME_UID_GID = '10001:10001'
ARTIFACT_ROOT = '/var/lib/onwebapp/automation-artifacts'

EXPECTED_SERVICES = frozenset({
    'postgres',
    'redis',
    'artifact-init',
    'migrate',
    'web',
    'worker',
    'browser-worker',
    'beat',
})

DJANGO_CORE_ENV = frozenset({
    'DJANGO_ENV',
    'DEBUG',
    'SECRET_KEY',
    'ALLOWED_HOSTS',
    'SITE_URL',
})
DATABASE_ENV = frozenset({'DATABASE_URL'})
CELERY_BROKER_ENV = frozenset({'USE_CELERY', 'CELERY_BROKER_URL'})
CELERY_RESULT_ENV = frozenset({'CELERY_RESULT_BACKEND'})
CELERY_FULL_ENV = CELERY_BROKER_ENV | CELERY_RESULT_ENV
AUTOMATION_CORE_ENV = frozenset({
    'AUTOMATION_EXECUTION_MODE',
    'AUTOMATION_CREDENTIAL_ENCRYPTION_KEY',
})
STRIPE_ENV = frozenset({
    'STRIPE_SECRET_KEY',
    'STRIPE_PUBLISHABLE_KEY',
    'STRIPE_WEBHOOK_SECRET',
    'AUTOMATION_STRIPE_WEBHOOK_SECRET',
})
EMAIL_ENV = frozenset({
    'RESEND_API_KEY',
    'EMAIL_HOST',
    'EMAIL_HOST_USER',
    'EMAIL_HOST_PASSWORD',
})
WEB_HTTP_ENV = frozenset({
    'CSRF_TRUSTED_ORIGINS',
    'TRUSTED_PROXY_SSL',
    'SECURE_SSL_REDIRECT',
    'SECURE_HSTS_SECONDS',
    'SECURE_HSTS_INCLUDE_SUBDOMAINS',
    'SECURE_HSTS_PRELOAD',
})

# Environment that is shared by every Django process. Production settings fail
# at import without these, so they cannot be removed per service.
REQUIRED_DJANGO_INFRA_ENV = DJANGO_CORE_ENV | DATABASE_ENV | CELERY_BROKER_ENV | AUTOMATION_CORE_ENV

# Control plane: migrations and Beat. No payment, email, cache, artifact or
# browser settings. They only need to boot Django/Celery and reach PostgreSQL.
CONTROL_ENV_ALLOWLIST = REQUIRED_DJANGO_INFRA_ENV

# Web: full application surface (HTTP, Stripe, email, automation API).
WEB_ENV_ALLOWLIST = (
    REQUIRED_DJANGO_INFRA_ENV
    | CELERY_RESULT_ENV
    | WEB_HTTP_ENV
    | STRIPE_ENV
    | EMAIL_ENV
    | frozenset({
        'REDIS_URL',
        'AUTOMATION_ARTIFACT_ROOT',
        'AUTOMATION_BROWSER_QUEUE',
        'AUTOMATION_BROWSER_WORKER',
        'AUTOMATION_ALLOW_PRIVATE_OUTBOUND',
        'AUTOMATION_ALLOW_INLINE_BROWSER',
        'AUTOMATION_CLIENT_REPORTS_ENABLED',
        'AUTOMATION_INTERNAL_REQUIRE_SUBSCRIPTION',
    })
)

# Standard worker: automation execution + email tasks. No Stripe, CSRF/proxy/HSTS
# or client-reporting flags; those are only consumed by web views.
WORKER_ENV_ALLOWLIST = (
    REQUIRED_DJANGO_INFRA_ENV
    | CELERY_RESULT_ENV
    | EMAIL_ENV
    | frozenset({
        'REDIS_URL',
        'AUTOMATION_ARTIFACT_ROOT',
        'AUTOMATION_BROWSER_QUEUE',
        'AUTOMATION_BROWSER_WORKER',
        'AUTOMATION_ALLOW_PRIVATE_OUTBOUND',
        'AUTOMATION_ALLOW_INLINE_BROWSER',
        'AUTOMATION_INTERNAL_REQUIRE_SUBSCRIPTION',
    })
)

# Browser worker: execution + Playwright only.
BROWSER_ENV_ALLOWLIST = (
    REQUIRED_DJANGO_INFRA_ENV
    | CELERY_RESULT_ENV
    | frozenset({
        'AUTOMATION_ARTIFACT_ROOT',
        'AUTOMATION_BROWSER_QUEUE',
        'AUTOMATION_BROWSER_WORKER',
        'AUTOMATION_ALLOW_PRIVATE_OUTBOUND',
        'AUTOMATION_ALLOW_INLINE_BROWSER',
        'AUTOMATION_INTERNAL_REQUIRE_SUBSCRIPTION',
        'PLAYWRIGHT_BROWSERS_PATH',
    })
)

BROWSER_ENV_FORBIDDEN = (
    STRIPE_ENV
    | EMAIL_ENV
    | WEB_HTTP_ENV
    | frozenset({
        'REDIS_URL',
        'AUTOMATION_CLIENT_REPORTS_ENABLED',
    })
)

CONTROL_ENV_FORBIDDEN = (
    STRIPE_ENV
    | EMAIL_ENV
    | WEB_HTTP_ENV
    | CELERY_RESULT_ENV
    | frozenset({
        'REDIS_URL',
        'AUTOMATION_ARTIFACT_ROOT',
        'AUTOMATION_BROWSER_QUEUE',
        'AUTOMATION_BROWSER_WORKER',
        'AUTOMATION_ALLOW_PRIVATE_OUTBOUND',
        'AUTOMATION_ALLOW_INLINE_BROWSER',
        'AUTOMATION_CLIENT_REPORTS_ENABLED',
        'AUTOMATION_INTERNAL_REQUIRE_SUBSCRIPTION',
    })
)


def _read(path: Path) -> str:
    return path.read_text(encoding='utf-8')


def _command_text(service: dict) -> str:
    command = service.get('command')
    if isinstance(command, (list, tuple)):
        return ' '.join(str(part) for part in command)
    return str(command or '')


def _volume_targets(service: dict) -> list[str]:
    return [str(volume) for volume in service.get('volumes') or []]


@unittest.skipUnless(yaml is not None, 'PyYAML is required for Compose checks.')
class ComposeSecurityTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        with COMPOSE_PATH.open(encoding='utf-8') as handle:
            cls.compose = yaml.safe_load(handle)
        cls.services = cls.compose['services']

    def _environment(self, name: str) -> dict:
        return self.services[name].get('environment') or {}

    def test_compose_configuration_is_structurally_valid(self):
        self.assertEqual(self.compose.get('name'), 'onwebapp-automation-prod')
        self.assertEqual(set(self.services), set(EXPECTED_SERVICES))
        self.assertIn('automation', self.compose.get('networks') or {})
        for volume in ('postgres_data', 'redis_data', 'artifact_data'):
            self.assertIn(volume, self.compose.get('volumes') or {})

        for name, service in self.services.items():
            self.assertTrue(
                service.get('image') or service.get('build'),
                f'{name} must define an image or build context',
            )
            self.assertIn(
                'automation',
                service.get('networks') or [],
                f'{name} must join the private automation network',
            )
            for key, value in (service.get('environment') or {}).items():
                self.assertIsInstance(
                    value,
                    str,
                    f'{name}.{key} must be a string environment value',
                )

    def test_each_service_receives_only_its_allowlisted_environment(self):
        expected = {
            'migrate': CONTROL_ENV_ALLOWLIST,
            'beat': CONTROL_ENV_ALLOWLIST,
            'web': WEB_ENV_ALLOWLIST,
            'worker': WORKER_ENV_ALLOWLIST,
            'browser-worker': BROWSER_ENV_ALLOWLIST,
        }
        for name, allowlist in expected.items():
            actual = set(self._environment(name))
            self.assertEqual(
                actual,
                set(allowlist),
                f'{name} environment drifted from its allowlist: '
                f'extra={sorted(actual - set(allowlist))} '
                f'missing={sorted(set(allowlist) - actual)}',
            )

    def test_artifact_init_receives_no_application_environment(self):
        self.assertFalse(
            self.services['artifact-init'].get('environment'),
            'artifact-init must not receive application environment or secrets',
        )

    def test_required_django_database_broker_and_automation_settings_are_present(self):
        for name in ('migrate', 'web', 'worker', 'beat', 'browser-worker'):
            environment = self._environment(name)
            missing = REQUIRED_DJANGO_INFRA_ENV - set(environment)
            self.assertFalse(missing, f'{name} is missing required settings: {sorted(missing)}')

            self.assertEqual(environment['USE_CELERY'], 'True')
            self.assertEqual(environment['AUTOMATION_EXECUTION_MODE'], 'celery')
            self.assertIn('False', environment['DEBUG'])
            self.assertIn('production', environment['DJANGO_ENV'])
            self.assertTrue(environment['SECRET_KEY'])
            self.assertTrue(environment['ALLOWED_HOSTS'])
            self.assertIn('SITE_URL', environment['SITE_URL'])
            self.assertTrue(environment['DATABASE_URL'].startswith('postgresql://'))
            self.assertTrue(environment['CELERY_BROKER_URL'].startswith('redis://'))
            self.assertTrue(environment['AUTOMATION_CREDENTIAL_ENCRYPTION_KEY'])

    def test_result_backend_is_only_given_to_task_running_services(self):
        for name in ('web', 'worker', 'browser-worker'):
            self.assertIn('CELERY_RESULT_BACKEND', self._environment(name))
        for name in ('migrate', 'beat'):
            self.assertNotIn(
                'CELERY_RESULT_BACKEND',
                self._environment(name),
                f'{name} does not run tasks and can use the broker default',
            )

    def test_web_receives_the_full_application_environment(self):
        environment = self._environment('web')
        for group in (STRIPE_ENV, EMAIL_ENV, WEB_HTTP_ENV):
            missing = group - set(environment)
            self.assertFalse(missing, f'web is missing expected settings: {sorted(missing)}')
        self.assertEqual(environment['AUTOMATION_BROWSER_WORKER'], 'False')
        self.assertIn('AUTOMATION_CLIENT_REPORTS_ENABLED', environment)
        self.assertIn('REDIS_URL', environment)

    def test_worker_receives_email_but_not_payment_or_web_only_settings(self):
        environment = self._environment('worker')
        self.assertFalse(
            EMAIL_ENV - set(environment),
            'worker executes email tasks and needs Resend/SMTP settings',
        )
        leaked = (STRIPE_ENV | WEB_HTTP_ENV | frozenset({'AUTOMATION_CLIENT_REPORTS_ENABLED'})) & set(environment)
        self.assertFalse(leaked, f'worker received web-only settings: {sorted(leaked)}')
        self.assertEqual(environment['AUTOMATION_BROWSER_WORKER'], 'False')
        self.assertIn('AUTOMATION_INTERNAL_REQUIRE_SUBSCRIPTION', environment)

    def test_migrate_and_beat_do_not_receive_application_secrets(self):
        for name in ('migrate', 'beat'):
            environment = self._environment(name)
            leaked = CONTROL_ENV_FORBIDDEN & set(environment)
            self.assertFalse(
                leaked,
                f'{name} received secrets/settings it does not use: {sorted(leaked)}',
            )
            for key in environment:
                self.assertFalse(
                    key.startswith(('STRIPE_', 'EMAIL_', 'RESEND_', 'AWS_')),
                    f'forbidden secret prefix exposed to {name}: {key}',
                )

    def test_browser_worker_does_not_receive_payment_or_email_secrets(self):
        environment = set(self._environment('browser-worker'))
        leaked = BROWSER_ENV_FORBIDDEN & environment
        self.assertFalse(leaked, f'forbidden secrets exposed to browser worker: {sorted(leaked)}')
        for key in environment:
            self.assertFalse(
                key.startswith(('STRIPE_', 'EMAIL_', 'RESEND_', 'AWS_')),
                f'forbidden secret prefix exposed to browser worker: {key}',
            )

    def test_browser_worker_keeps_only_required_execution_settings(self):
        environment = self._environment('browser-worker')
        self.assertEqual(environment['AUTOMATION_BROWSER_WORKER'], 'True')
        self.assertEqual(environment['AUTOMATION_EXECUTION_MODE'], 'celery')
        self.assertEqual(environment['AUTOMATION_ARTIFACT_ROOT'], ARTIFACT_ROOT)
        self.assertEqual(environment['PLAYWRIGHT_BROWSERS_PATH'], '/opt/ms-playwright')
        self.assertIn('AUTOMATION_INTERNAL_REQUIRE_SUBSCRIPTION', environment)
        for required in (
            'SECRET_KEY',
            'ALLOWED_HOSTS',
            'SITE_URL',
            'DATABASE_URL',
            'CELERY_BROKER_URL',
            'AUTOMATION_CREDENTIAL_ENCRYPTION_KEY',
        ):
            self.assertIn(required, environment)

    def test_required_secrets_use_fail_fast_compose_interpolation(self):
        compose_text = _read(COMPOSE_PATH)
        for variable in (
            'SECRET_KEY',
            'ALLOWED_HOSTS',
            'SITE_URL',
            'POSTGRES_PASSWORD',
            'REDIS_PASSWORD',
            'AUTOMATION_CREDENTIAL_ENCRYPTION_KEY',
        ):
            self.assertIn(
                f'${{{variable}:?',
                compose_text,
                f'{variable} must fail fast when unset',
            )

    def test_compose_file_contains_no_obvious_literal_secret_values(self):
        compose_text = _read(COMPOSE_PATH)
        for marker in ('sk_live_', 'sk_test_', 'whsec_', '-----BEGIN'):
            self.assertNotIn(marker, compose_text, f'literal secret marker found: {marker}')

    def test_all_application_containers_run_as_the_dedicated_non_root_user(self):
        for name in ('migrate', 'web', 'worker', 'beat', 'browser-worker'):
            self.assertEqual(
                self.services[name].get('user'),
                RUNTIME_UID_GID,
                f'{name} must run as the shared non-root UID/GID',
            )

    def test_migrations_and_initialization_are_a_dedicated_step(self):
        migrate = _command_text(self.services['migrate'])
        self.assertIn('manage.py migrate --noinput', migrate)
        self.assertIn('initialize_onwebapp --skip-migrate', migrate)
        self.assertIn('migrate', self.services['migrate'].get('profiles') or [])

        for name in ('web', 'worker', 'beat', 'browser-worker'):
            command = _command_text(self.services[name])
            self.assertNotIn('manage.py migrate', command, f'{name} must not migrate on start')
            self.assertNotIn('initialize_onwebapp', command, f'{name} must not initialize on start')

    def test_browser_artifacts_stay_private_and_writable_only_where_needed(self):
        browser_volumes = _volume_targets(self.services['browser-worker'])
        self.assertIn(
            f'{ARTIFACT_ROOT}',
            [volume.split(':')[1] if volume.count(':') >= 1 else volume for volume in browser_volumes],
        )
        self.assertFalse(
            any(volume.endswith(':ro') and ARTIFACT_ROOT in volume for volume in browser_volumes),
            'browser worker needs write access to its private artifact root',
        )

        worker_volumes = _volume_targets(self.services['worker'])
        self.assertTrue(
            any(ARTIFACT_ROOT in volume and volume.endswith(':ro') for volume in worker_volumes),
            'standard worker must mount artifacts read-only',
        )

        artifact_init = self.services['artifact-init']
        init_command = _command_text(artifact_init)
        self.assertIn('chown 10001:10001', init_command)
        self.assertIn('chmod 0750', init_command)

    def test_browser_worker_hardening_is_retained(self):
        browser = self.services['browser-worker']
        self.assertTrue(browser.get('read_only'))
        self.assertIn('ALL', browser.get('cap_drop') or [])
        self.assertIn('no-new-privileges:true', browser.get('security_opt') or [])
        self.assertTrue(
            any('/tmp' in tmpfs for tmpfs in browser.get('tmpfs') or []),
            'browser worker needs a writable private /tmp',
        )

    def test_beat_service_and_recovery_schedule_are_present(self):
        self.assertIn('beat', self.services)
        self.assertIn('beat', _command_text(self.services['beat']))
        tasks = {entry['task'] for entry in settings.CELERY_BEAT_SCHEDULE.values()}
        self.assertIn('automation.recover_stale_executions', tasks)


class DockerfileSecurityTests(SimpleTestCase):
    def setUp(self):
        self.dockerfile = _read(DOCKERFILE_PATH)

    def test_runtime_user_is_a_dedicated_fixed_non_root_identity(self):
        self.assertIn('groupadd --gid 10001 appuser', self.dockerfile)
        self.assertIn('useradd --create-home --uid 10001 --gid 10001 appuser', self.dockerfile)
        self.assertIn('USER appuser', self.dockerfile)
        self.assertNotIn('USER root', self.dockerfile)

    def test_collectstatic_runs_after_dropping_root(self):
        user_index = self.dockerfile.index('USER appuser')
        collectstatic_index = self.dockerfile.index('RUN python manage.py collectstatic')
        self.assertLess(
            user_index,
            collectstatic_index,
            'collectstatic must run as the non-root runtime user',
        )

    def test_runtime_writable_paths_are_owned_by_the_runtime_user(self):
        for path in ('/app/staticfiles', '/app/media', '/app/private_media', ARTIFACT_ROOT):
            self.assertIn(path, self.dockerfile)
        self.assertIn('chown -R appuser:appuser', self.dockerfile)
        self.assertIn(f'chmod 0750 {ARTIFACT_ROOT}', self.dockerfile)
        self.assertIn('COPY --chown=appuser:appuser . .', self.dockerfile)

    def test_default_command_does_not_migrate_or_initialize(self):
        cmd_lines = [
            line for line in self.dockerfile.splitlines()
            if line.strip().startswith('CMD ')
        ]
        self.assertEqual(len(cmd_lines), 1)
        cmd = cmd_lines[0]
        self.assertIn('gunicorn', cmd)
        self.assertNotIn('manage.py migrate', cmd)
        self.assertNotIn('initialize_onwebapp', cmd)

    def test_browser_image_keeps_the_same_non_root_identity(self):
        browser = _read(BROWSER_DOCKERFILE_PATH)
        self.assertIn('groupadd --gid 10001 appuser', browser)
        self.assertIn('useradd --create-home --uid 10001 --gid 10001 appuser', browser)
        self.assertIn('USER appuser', browser)

    def test_build_context_excludes_secrets_and_private_artifacts(self):
        ignored = {
            line.strip()
            for line in _read(DOCKERIGNORE_PATH).splitlines()
            if line.strip() and not line.lstrip().startswith('#')
        }
        for required in ('.env', 'db.sqlite3', 'media', 'private_media', 'staticfiles'):
            self.assertIn(
                required,
                ignored,
                f'{required} must not be baked into the image build context',
            )
