/*
 * OnWebApp Cookie Consent Manager
 * -------------------------------------------------------------------------
 * A dependency-free, privacy-first consent layer for the public site.
 *
 *  - Reads its contract (cookie name, policy version, expiry, endpoints) from
 *    a `#owc-consent-config` json_script rendered by base.html, so nothing is
 *    duplicated between Python and JavaScript.
 *  - Persists the decision in a first-party, non-HttpOnly cookie so scripts can
 *    be gated on every page load without a network round-trip.
 *  - Gates non-essential scripts: integrations register via
 *    `OnWebAppConsent.whenGranted(category, fn)` and only run once granted.
 *  - Records an audit trail server-side via the consent API (best-effort).
 *
 * Public API (window.OnWebAppConsent):
 *   get()                 -> {necessary, analytics, marketing, functional, ...}
 *   isGranted(cat)        -> boolean
 *   hasConsent()          -> boolean   (a valid, non-expired decision exists)
 *   whenGranted(cat, fn)  -> run fn now if granted, otherwise when granted
 *   subscribe(fn)         -> notified on every change
 *   acceptAll() / rejectNonEssential() / save({analytics,...}) / reset()
 *   openPreferences() / closePreferences()
 */
(function (window, document) {
    'use strict';

    /* ---- configuration ---------------------------------------------------- */
    function readConfig() {
        var el = document.getElementById('owc-consent-config');
        if (!el) { return {}; }
        try { return JSON.parse(el.textContent || '{}') || {}; } catch (e) { return {}; }
    }

    var CONFIG = readConfig();
    var COOKIE_NAME = CONFIG.cookieName || 'owc_consent';
    var VERSION = String(CONFIG.version || '1');
    var EXPIRY_DAYS = parseInt(CONFIG.expiryDays, 10) || 180;
    var OPTIONAL = (Array.isArray(CONFIG.optionalCategories) && CONFIG.optionalCategories.length)
        ? CONFIG.optionalCategories.slice()
        : ['analytics', 'marketing', 'functional'];
    var API_URL = CONFIG.apiUrl || '';
    var DAY_MS = 24 * 60 * 60 * 1000;

    /* ---- cookie helpers --------------------------------------------------- */
    function setCookie(name, value, days) {
        var expires = '';
        if (days) {
            var d = new Date();
            d.setTime(d.getTime() + days * DAY_MS);
            expires = '; expires=' + d.toUTCString();
        }
        var secure = (window.location.protocol === 'https:') ? '; Secure' : '';
        document.cookie = name + '=' + value + expires + '; path=/; SameSite=Lax' + secure;
    }

    function getCookie(name) {
        var key = name + '=';
        var parts = document.cookie ? document.cookie.split('; ') : [];
        for (var i = 0; i < parts.length; i++) {
            if (parts[i].indexOf(key) === 0) {
                return decodeURIComponent(parts[i].slice(key.length));
            }
        }
        return null;
    }

    /* ---- state ------------------------------------------------------------ */
    function readState() {
        var raw = getCookie(COOKIE_NAME);
        if (!raw) { return null; }
        var s;
        try { s = JSON.parse(raw); } catch (e) { return null; }
        if (!s || typeof s !== 'object') { return null; }
        if (String(s.v) !== VERSION) { return null; }                       // policy changed
        if (s.ts && (Date.now() - Number(s.ts)) > EXPIRY_DAYS * DAY_MS) { return null; }  // expired
        return s;
    }

    var state = readState();
    var pending = {};      // category -> [callbacks] awaiting consent
    var listeners = [];    // change subscribers

    function isGranted(category) {
        if (category === 'necessary') { return true; }
        if (!state) { return false; }
        return state[category] === true;
    }

    function currentSelection() {
        var sel = { necessary: true };
        OPTIONAL.forEach(function (key) { sel[key] = !!(state && state[key]); });
        return sel;
    }

    function publicState() {
        var out = {
            necessary: true,
            version: VERSION,
            hasConsent: !!state,
            consentId: state ? state.id : null
        };
        OPTIONAL.forEach(function (key) { out[key] = isGranted(key); });
        return out;
    }

    function generateId() {
        if (window.crypto && typeof window.crypto.randomUUID === 'function') {
            return window.crypto.randomUUID();
        }
        return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, function (c) {
            var r = Math.random() * 16 | 0;
            var v = c === 'x' ? r : (r & 0x3 | 0x8);
            return v.toString(16);
        });
    }

    function writeCookie() {
        setCookie(COOKIE_NAME, encodeURIComponent(JSON.stringify(state)), EXPIRY_DAYS);
    }

    function csrfToken() {
        var input = document.querySelector('#owc-consent-root [name="csrfmiddlewaretoken"]');
        if (input && input.value) { return input.value; }
        return getCookie('csrftoken') || '';
    }

    function postToServer(action) {
        if (!API_URL || !window.fetch) { return; }
        var body = JSON.stringify({
            consent_id: state.id,
            analytics: !!state.analytics,
            marketing: !!state.marketing,
            functional: !!state.functional,
            action: action || 'customize'
        });
        try {
            window.fetch(API_URL, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': csrfToken(),
                    'X-Requested-With': 'XMLHttpRequest'
                },
                credentials: 'same-origin',
                body: body,
                keepalive: true
            }).then(function (r) { return r.ok ? r.json() : null; })
              .then(function (data) {
                  if (data && data.consent && data.consent.consent_id && state) {
                      state.id = data.consent.consent_id;
                      writeCookie();
                  }
              })
              .catch(function () { /* offline: the cookie already holds the decision */ });
        } catch (e) { /* never let the audit call break the page */ }
    }

    /* ---- handler registry ------------------------------------------------- */
    function safeCall(fn) {
        try { fn(); } catch (e) { if (window.console) { console.debug('consent handler error', e); } }
    }

    function flushPending() {
        Object.keys(pending).forEach(function (cat) {
            if (!isGranted(cat)) { return; }
            var queue = pending[cat] || [];
            pending[cat] = [];
            queue.forEach(safeCall);
        });
    }

    function whenGranted(category, fn) {
        if (typeof fn !== 'function') { return; }
        if (isGranted(category)) { safeCall(fn); return; }
        (pending[category] = pending[category] || []).push(fn);
    }

    function subscribe(fn) {
        if (typeof fn === 'function') { listeners.push(fn); }
    }

    function emitChange() {
        var detail = publicState();
        listeners.forEach(function (fn) { safeCall(function () { fn(detail); }); });
        try {
            document.dispatchEvent(new CustomEvent('onwebapp:consent-change', { detail: detail }));
        } catch (e) { /* CustomEvent unsupported: listeners above still ran */ }
    }

    /* ---- persistence ------------------------------------------------------ */
    function commit(selection, action) {
        var id = (state && state.id) || generateId();
        state = { v: VERSION, ts: Date.now(), id: id, necessary: true };
        OPTIONAL.forEach(function (key) { state[key] = !!selection[key]; });

        writeCookie();
        flushPending();
        postToServer(action);
        emitChange();
    }

    function deriveAction(selection) {
        var granted = OPTIONAL.filter(function (key) { return !!selection[key]; });
        if (granted.length === OPTIONAL.length) { return 'accept_all'; }
        if (granted.length === 0) { return 'reject_all'; }
        return 'customize';
    }

    /* ---- UI --------------------------------------------------------------- */
    var ui = { root: null, banner: null, modal: null, lastFocused: null };

    function collectToggles() {
        if (!ui.modal) { return []; }
        return Array.prototype.slice.call(ui.modal.querySelectorAll('[data-owc-category]'));
    }

    function syncToggles(selection) {
        collectToggles().forEach(function (input) {
            var key = input.getAttribute('data-owc-category');
            if (input.disabled) { input.checked = true; return; }
            input.checked = !!selection[key];
        });
    }

    function readToggles() {
        var selection = { necessary: true };
        OPTIONAL.forEach(function (key) { selection[key] = false; });
        collectToggles().forEach(function (input) {
            var key = input.getAttribute('data-owc-category');
            if (OPTIONAL.indexOf(key) !== -1) { selection[key] = !!input.checked; }
        });
        return selection;
    }

    function showBanner() {
        if (!ui.banner) { return; }
        ui.banner.hidden = false;
        ui.banner.classList.add('owc-visible');
    }

    function hideBanner() {
        if (!ui.banner) { return; }
        ui.banner.classList.remove('owc-visible');
        ui.banner.hidden = true;
    }

    function openPreferences() {
        if (ui.modal) {
            syncToggles(currentSelection());
            ui.lastFocused = document.activeElement;
            ui.modal.hidden = false;
            ui.modal.classList.add('owc-visible');
            ui.modal.setAttribute('aria-hidden', 'false');
            document.body.classList.add('owc-modal-open');
            var first = ui.modal.querySelector('[data-owc-category], button, [href], input');
            if (first) { first.focus(); }
            document.addEventListener('keydown', onModalKeydown, true);
        } else {
            window.location.href = CONFIG.preferencesUrl || '/cookies/';
        }
    }

    function closePreferences() {
        if (!ui.modal) { return; }
        ui.modal.classList.remove('owc-visible');
        ui.modal.hidden = true;
        ui.modal.setAttribute('aria-hidden', 'true');
        document.body.classList.remove('owc-modal-open');
        document.removeEventListener('keydown', onModalKeydown, true);
        if (ui.lastFocused && typeof ui.lastFocused.focus === 'function') { ui.lastFocused.focus(); }
    }

    function onModalKeydown(e) {
        if (e.key === 'Escape') { e.preventDefault(); closePreferences(); return; }
        if (e.key !== 'Tab' || !ui.modal) { return; }
        var focusables = ui.modal.querySelectorAll(
            'a[href], button:not([disabled]), input:not([disabled]), [tabindex]:not([tabindex="-1"])'
        );
        if (!focusables.length) { return; }
        var first = focusables[0];
        var last = focusables[focusables.length - 1];
        if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
        else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    }

    function acceptAll() {
        var selection = { necessary: true };
        OPTIONAL.forEach(function (key) { selection[key] = true; });
        commit(selection, 'accept_all');
        hideBanner();
        closePreferences();
    }

    function rejectNonEssential() {
        var selection = { necessary: true };
        OPTIONAL.forEach(function (key) { selection[key] = false; });
        commit(selection, 'reject_all');
        hideBanner();
        closePreferences();
    }

    function saveSelection(selection) {
        commit(selection, deriveAction(selection));
        hideBanner();
        closePreferences();
    }

    function reset() {
        state = null;
        setCookie(COOKIE_NAME, '', -1);
        showBanner();
    }

    function bindActions(root) {
        root.addEventListener('click', function (e) {
            var trigger = e.target.closest ? e.target.closest('[data-owc-action]') : null;
            if (!trigger || !root.contains(trigger)) { return; }
            var action = trigger.getAttribute('data-owc-action');
            if (action === 'accept-all') { e.preventDefault(); acceptAll(); }
            else if (action === 'reject') { e.preventDefault(); rejectNonEssential(); }
            else if (action === 'customize') { e.preventDefault(); openPreferences(); }
            else if (action === 'save') { e.preventDefault(); saveSelection(readToggles()); }
            else if (action === 'close') { e.preventDefault(); closePreferences(); }
        });
    }

    function initUI() {
        ui.root = document.getElementById('owc-consent-root');
        if (!ui.root) { return; }
        ui.banner = ui.root.querySelector('[data-owc-banner]');
        ui.modal = ui.root.querySelector('[data-owc-modal]');

        bindActions(ui.root);
        syncToggles(currentSelection());
        collectToggles().forEach(function (input) {
            input.addEventListener('change', function () {
                if (input.closest && input.closest('.owc-category')) {
                    input.closest('.owc-category').classList.toggle('owc-on', !!input.checked);
                }
            });
        });

        // Any persistent "Cookie Settings" trigger (e.g. the footer link).
        Array.prototype.slice.call(document.querySelectorAll('[data-cookie-settings]'))
            .forEach(function (el) {
                el.addEventListener('click', function (ev) { ev.preventDefault(); openPreferences(); });
            });

        var onPrefsPage = document.body.classList.contains('owc-prefs-page');
        if (state) { hideBanner(); }
        else if (!onPrefsPage) { showBanner(); }
    }

    /* ---- public API ------------------------------------------------------- */
    window.OnWebAppConsent = {
        version: VERSION,
        get: publicState,
        hasConsent: function () { return !!state; },
        isGranted: isGranted,
        whenGranted: whenGranted,
        subscribe: subscribe,
        acceptAll: acceptAll,
        rejectNonEssential: rejectNonEssential,
        save: saveSelection,
        reset: reset,
        openPreferences: openPreferences,
        closePreferences: closePreferences
    };

    function init() {
        initUI();
        flushPending();
        emitChange();
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})(window, document);
