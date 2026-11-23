"""Playwright session lifecycle and browser action primitives.

Browser automation is deliberately confined to a dedicated Celery worker. Each
execution receives a fresh, in-memory browser context; there is no persistent
profile, cookie jar, storage state or shared page between executions/customers.
Playwright is imported lazily so web processes and management commands do not
need browser binaries installed.
"""

from __future__ import annotations

import logging
import time
from types import SimpleNamespace
from typing import Any, Iterable, Mapping

from django.conf import settings
from django.db import DatabaseError

from ..models import AutomationExecution, BrowserDomainAllowlist
from ..security.ssrf import OutboundRequestBlocked, validate_browser_url
from .errors import ActionError

logger = logging.getLogger('automation')

BROWSER_ACTION_TYPES = frozenset({
    'navigate',
    'wait',
    'click',
    'fill',
    'extract',
    'screenshot',
    'save_result',
})

DEFAULT_NAVIGATION_TIMEOUT = 15.0
DEFAULT_ACTION_TIMEOUT = 10.0
DEFAULT_VIEWPORT_WIDTH = 1280
DEFAULT_VIEWPORT_HEIGHT = 720
DEFAULT_MAX_EXTRACT_FIELDS = 25
DEFAULT_MAX_TEXT_CHARS = 4_000
DEFAULT_MAX_VALUES_PER_FIELD = 50

try:  # Playwright is optional in web/test environments.
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
except ImportError:  # pragma: no cover - exercised when Playwright is absent
    class PlaywrightError(Exception):
        """Fallback type used only when Playwright is not installed."""

    class PlaywrightTimeoutError(PlaywrightError):
        """Fallback timeout type used only when Playwright is not installed."""


def load_playwright() -> SimpleNamespace:
    """Load the supported synchronous Python API at execution time."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise ActionError(
            'Playwright is not installed in this worker image.',
            code='browser_unavailable',
        ) from exc
    return SimpleNamespace(sync_playwright=sync_playwright)


def _setting_bool(name: str, default: bool = False) -> bool:
    value = getattr(settings, name, default)
    if isinstance(value, bool):
        return value
    return str(value).lower() in ('1', 'true', 'yes', 'on')


def _setting_float(name: str, default: float, *, minimum: float = 0.1) -> float:
    try:
        return max(minimum, float(getattr(settings, name, default)))
    except (TypeError, ValueError):
        return float(default)


def _setting_int(name: str, default: int, *, minimum: int = 1) -> int:
    try:
        return max(minimum, int(getattr(settings, name, default)))
    except (TypeError, ValueError):
        return int(default)


def browser_dispatch_allowed() -> bool:
    """True when browser workflows may be accepted for execution."""
    mode = str(getattr(settings, 'AUTOMATION_EXECUTION_MODE', 'inline')).lower()
    if mode == 'celery':
        return True
    # Explicit local development escape hatch; never enabled by production defaults.
    return bool(settings.DEBUG and _setting_bool('AUTOMATION_ALLOW_INLINE_BROWSER', False))


def workflow_uses_browser_actions(config: Any) -> bool:
    if not isinstance(config, dict):
        return False
    steps = config.get('steps')
    if steps is None and isinstance(config.get('action'), dict):
        steps = [config['action']]
    if not isinstance(steps, list):
        return False
    return any(
        isinstance(step, Mapping) and step.get('type') in BROWSER_ACTION_TYPES
        for step in steps
    )


class BrowserSession:
    """One isolated browser session owned by one execution attempt."""

    def __init__(self, context: Any, allowed_domains: Iterable[Any]):
        self.context = context
        self.execution = context.execution
        self.customer = context.customer
        self.allowed_domains = list(allowed_domains)
        self.sensitive_selectors: set[str] = set()
        self.blocked_requests: list[str] = []
        self.downloads_blocked = 0
        self._playwright_cm: Any = None
        self._playwright: Any = None
        self._browser: Any = None
        self._browser_context: Any = None
        self._page: Any = None
        self._closed = True

    # -- lifecycle ---------------------------------------------------------

    def _require_browser_worker(self) -> None:
        if _setting_bool('AUTOMATION_BROWSER_WORKER', False):
            return
        # Only a deliberately configured local development process may run a
        # browser inline. Production defaults reject it.
        if settings.DEBUG and _setting_bool('AUTOMATION_ALLOW_INLINE_BROWSER', False):
            return
        raise ActionError(
            'Browser automation is only available in the dedicated browser worker.',
            code='browser_worker_required',
        )

    def _require_internal_execution(self) -> None:
        workflow = getattr(self.context, 'workflow', None)
        execution_context = getattr(self.execution, 'execution_context', None)
        if (
            execution_context != AutomationExecution.CONTEXT_INTERNAL
            or not getattr(workflow, 'managed_internally', False)
            or self.customer is None
        ):
            raise ActionError(
                'Browser automation is restricted to staff-managed internal RPA.',
                code='browser_internal_only',
            )

    def start(self) -> 'BrowserSession':
        self._require_browser_worker()
        self._require_internal_execution()
        if not self.allowed_domains:
            raise ActionError(
                'No active browser domains are allowlisted for this client.',
                code='browser_domain_not_allowed',
            )

        playwright_api = load_playwright()
        try:
            self._playwright_cm = playwright_api.sync_playwright()
            self._playwright = self._playwright_cm.__enter__()
            browser_name = str(getattr(settings, 'AUTOMATION_PLAYWRIGHT_BROWSER', 'chromium')).lower()
            if browser_name != 'chromium':
                raise ActionError(
                    'Only the Chromium Playwright browser is approved in this deployment.',
                    code='browser_configuration_error',
                )
            self._browser = self._playwright.chromium.launch(
                headless=_setting_bool('AUTOMATION_BROWSER_HEADLESS', True),
                args=self._launch_args(),
            )
            self._browser_context = self._browser.new_context(
                accept_downloads=False,
                service_workers='block',
                permissions=[],
                viewport={
                    'width': _setting_int('AUTOMATION_BROWSER_VIEWPORT_WIDTH', DEFAULT_VIEWPORT_WIDTH),
                    'height': _setting_int('AUTOMATION_BROWSER_VIEWPORT_HEIGHT', DEFAULT_VIEWPORT_HEIGHT),
                },
                device_scale_factor=1,
                color_scheme='light',
                reduced_motion='reduce',
                locale='en-US',
                timezone_id='UTC',
            )
            self._browser_context.set_default_timeout(
                _setting_float('AUTOMATION_BROWSER_ACTION_TIMEOUT_SECONDS', DEFAULT_ACTION_TIMEOUT) * 1000
            )
            self._browser_context.set_default_navigation_timeout(
                _setting_float('AUTOMATION_BROWSER_NAVIGATION_TIMEOUT_SECONDS', DEFAULT_NAVIGATION_TIMEOUT) * 1000
            )
            # Register the guard before creating the page so no request from
            # page initialisation can bypass validation.
            self._browser_context.route('**/*', self._route_handler)
            self._page = self._browser_context.new_page()
            if self._page is not None:
                self._page.on('download', self._on_download)
            self._closed = False
            return self
        except ActionError:
            self.close()
            raise
        except PlaywrightError as exc:
            self.close()
            raise ActionError(
                f'Browser could not be started ({exc.__class__.__name__}).',
                code='browser_start_failed',
            ) from exc
        except Exception:
            self.close()
            logger.exception('Unexpected browser session startup failure')
            raise ActionError('Browser could not be started.', code='browser_start_failed')

    def _launch_args(self) -> list[str]:
        args = [
            '--disable-dev-shm-usage',
            '--disable-background-networking',
            '--disable-extensions',
            '--disable-sync',
            '--disable-gpu',
            '--no-first-run',
            '--no-default-browser-check',
            '--disable-features=Translate,MediaRouter,BackForwardCache',
        ]
        heap_mb = _setting_int('AUTOMATION_BROWSER_JS_HEAP_MB', 256, minimum=64)
        args.append(f'--js-flags=--max-old-space-size={heap_mb}')
        # Deliberately no --remote-debugging-port: browser debugging is never exposed.
        return args

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for closer in (
            lambda: self._page and self._page.close(),
            lambda: self._browser_context and self._browser_context.close(),
            lambda: self._browser and self._browser.close(),
        ):
            try:
                closer()
            except Exception:  # pragma: no cover - cleanup must never raise
                logger.debug('Browser cleanup warning', exc_info=True)
        if self._playwright_cm is not None:
            try:
                self._playwright_cm.__exit__(None, None, None)
            except Exception:  # pragma: no cover - cleanup must never raise
                logger.debug('Playwright driver cleanup warning', exc_info=True)
        self._page = None
        self._browser_context = None
        self._browser = None
        self._playwright = None
        self._playwright_cm = None

    # -- request policy ----------------------------------------------------

    def validate_url(self, url: str) -> str:
        try:
            return validate_browser_url(url, self.allowed_domains)
        except OutboundRequestBlocked as exc:
            raise ActionError(
                'Browser destination was blocked by the client network policy.',
                code='browser_url_blocked',
            ) from exc

    def _route_handler(self, route: Any) -> None:
        """Revalidate every request, including redirects and subresources."""
        try:
            request = route.request
            self.validate_url(request.url)
        except ActionError:
            self.blocked_requests.append('blocked')
            try:
                route.abort()
            except Exception:  # pragma: no cover - page may already be closing
                pass
            return
        try:
            route.continue_()
        except Exception:  # pragma: no cover - page may already be closing
            pass

    def _on_download(self, download: Any) -> None:
        self.downloads_blocked += 1
        try:
            download.cancel()
        except Exception:  # pragma: no cover - download may already be gone
            pass

    def ensure_active(self) -> None:
        """Stop promptly if the engine deadline passed or the job was cancelled."""
        deadline = getattr(self.context, 'deadline', None)
        if deadline is not None and time.monotonic() > float(deadline):
            raise ActionError('Browser execution exceeded its time limit.', code='browser_timeout')
        try:
            status = (
                AutomationExecution.objects
                .filter(pk=self.execution.pk)
                .values_list('status', flat=True)
                .first()
            )
        except DatabaseError:
            return
        if status in {'cancelled', 'timed_out', 'succeeded', 'failed'}:
            raise ActionError('Browser execution is no longer active.', code='browser_cancelled')

    # -- primitives --------------------------------------------------------

    def goto(self, url: str, *, wait_until: str = 'domcontentloaded', timeout: float) -> dict[str, Any]:
        self.ensure_active()
        clean_url = self.validate_url(url)
        try:
            response = self.page.goto(
                clean_url,
                wait_until=wait_until,
                timeout=int(timeout * 1000),
            )
        except PlaywrightTimeoutError as exc:
            raise ActionError('Browser navigation timed out.', code='browser_timeout', retryable=True) from exc
        except PlaywrightError as exc:
            raise ActionError(
                f'Browser navigation failed ({exc.__class__.__name__}).',
                code='browser_navigation_failed',
                retryable=True,
            ) from exc

        self.ensure_active()
        final_url = self.page.url
        # A redirect can occur before the route guard is installed or be served
        # from a cache; revalidate the landed URL before any data is extracted.
        self.validate_url(final_url)
        status = int(getattr(response, 'status', 0) or 0)
        if status >= 400:
            raise ActionError(f'Browser returned HTTP {status}.', code='browser_http_error')
        return {
            'url': final_url,
            'http_status': status or None,
            'title': (self.page.title() or '')[:500],
        }

    def wait_for(self, selector: str, *, state: str = 'visible', timeout: float) -> dict[str, Any]:
        self.ensure_active()
        try:
            self.page.locator(selector).first.wait_for(state=state, timeout=int(timeout * 1000))
        except PlaywrightTimeoutError as exc:
            raise ActionError(
                'Browser selector did not appear before the timeout.',
                code='browser_selector_not_found',
            ) from exc
        except PlaywrightError as exc:
            raise ActionError(
                f'Browser wait failed ({exc.__class__.__name__}).',
                code='browser_action_failed',
            ) from exc
        return {'selector': selector, 'state': state, 'matched': True}

    def click(self, selector: str, *, timeout: float) -> dict[str, Any]:
        self.ensure_active()
        try:
            self.page.locator(selector).first.click(timeout=int(timeout * 1000))
        except PlaywrightTimeoutError as exc:
            raise ActionError(
                'Browser click target was not found or was not actionable.',
                code='browser_selector_not_found',
            ) from exc
        except PlaywrightError as exc:
            raise ActionError(
                f'Browser click failed ({exc.__class__.__name__}).',
                code='browser_action_failed',
            ) from exc
        return {'selector': selector, 'clicked': True}

    def fill(
        self,
        selector: str,
        value: str,
        *,
        timeout: float,
        sensitive: bool = False,
    ) -> dict[str, Any]:
        self.ensure_active()
        try:
            self.page.locator(selector).first.fill(value, timeout=int(timeout * 1000))
        except PlaywrightTimeoutError as exc:
            raise ActionError(
                'Browser fill target was not found or was not editable.',
                code='browser_selector_not_found',
            ) from exc
        except PlaywrightError as exc:
            raise ActionError(
                f'Browser fill failed ({exc.__class__.__name__}).',
                code='browser_action_failed',
            ) from exc
        if sensitive:
            self.sensitive_selectors.add(selector)
        return {'selector': selector, 'filled': True, 'sensitive': sensitive}

    def extract(self, fields: list[dict[str, Any]], *, timeout: float) -> list[dict[str, Any]]:
        self.ensure_active()
        max_chars = _setting_int('AUTOMATION_BROWSER_MAX_TEXT_CHARS', DEFAULT_MAX_TEXT_CHARS, minimum=100)
        max_values = _setting_int(
            'AUTOMATION_BROWSER_MAX_VALUES_PER_FIELD',
            DEFAULT_MAX_VALUES_PER_FIELD,
            minimum=1,
        )
        extracted: list[dict[str, Any]] = []
        for field in fields:
            name = field['name']
            selector = field['selector']
            item: dict[str, Any] = {'name': name, 'selector': selector, 'found': False}
            try:
                locator = self.page.locator(selector)
                if field.get('multiple'):
                    locator.first.wait_for(state='attached', timeout=int(timeout * 1000))
                    raw_values = locator.all_inner_texts()[:max_values] if field['type'] == 'text' else [
                        locator.nth(index).get_attribute(field['attribute'])
                        for index in range(min(locator.count(), max_values))
                    ]
                    values = [self._clean_value(value, max_chars) for value in raw_values]
                    values = [value for value in values if value is not None]
                    item['value'] = values
                    item['found'] = bool(values)
                else:
                    target = locator.first
                    target.wait_for(state='attached', timeout=int(timeout * 1000))
                    raw_value = (
                        target.inner_text()
                        if field['type'] == 'text'
                        else target.get_attribute(field['attribute'])
                    )
                    value = self._clean_value(raw_value, max_chars)
                    item['value'] = value
                    item['found'] = value is not None
                if not item['found']:
                    item['error'] = 'selector_not_found'
            except PlaywrightTimeoutError:
                item['value'] = [] if field.get('multiple') else None
                item['error'] = 'selector_not_found'
            except PlaywrightError as exc:
                item['value'] = [] if field.get('multiple') else None
                item['error'] = f'browser_error:{exc.__class__.__name__}'
            extracted.append(item)
        return extracted

    @staticmethod
    def _clean_value(value: Any, max_chars: int) -> str | None:
        if value is None:
            return None
        text = str(value)
        if not text.strip():
            return None
        return text[:max_chars]

    def redact_sensitive_fields(self) -> None:
        """Clear credential-injected fields and password inputs before evidence capture."""
        selectors = list(self.sensitive_selectors) + ["input[type='password']"]
        if not self._page:
            return
        script = """(elements) => {
            for (const element of elements) {
                try {
                    if ('value' in element) element.value = '';
                    if (element.isContentEditable) element.textContent = '';
                } catch (error) {}
            }
        }"""
        for selector in selectors:
            try:
                self._page.eval_on_selector_all(selector, script)
            except PlaywrightError:  # pragma: no cover - selector may be gone
                continue

    def screenshot(self, *, full_page: bool, timeout: float) -> bytes:
        self.ensure_active()
        self.redact_sensitive_fields()
        try:
            return self.page.screenshot(
                type='png',
                full_page=bool(full_page),
                animations='disabled',
                timeout=int(timeout * 1000),
            )
        except PlaywrightTimeoutError as exc:
            raise ActionError('Browser screenshot timed out.', code='browser_timeout') from exc
        except PlaywrightError as exc:
            raise ActionError(
                f'Browser screenshot failed ({exc.__class__.__name__}).',
                code='browser_action_failed',
            ) from exc

    @property
    def page(self) -> Any:
        if self._page is None or self._closed:
            raise ActionError('Browser session is not active.', code='browser_session_closed')
        return self._page


def get_browser_session(context: Any) -> BrowserSession:
    """Return the execution-owned session, creating it once per attempt."""
    runtime = getattr(context, 'runtime', None)
    if runtime is None:
        raise ActionError('Browser action has no execution runtime.', code='browser_session_closed')
    session = runtime.get('browser_session')
    if session is None:
        allowed = BrowserDomainAllowlist.policy_for_customer(context.customer)
        session = BrowserSession(context, allowed).start()
        runtime['browser_session'] = session
    return session


def cleanup_action_runtime(context: Any) -> None:
    """Close browser resources and discard per-attempt state."""
    runtime = getattr(context, 'runtime', None)
    if not runtime:
        return
    session = runtime.pop('browser_session', None)
    if session is not None:
        session.close()
    runtime.clear()
