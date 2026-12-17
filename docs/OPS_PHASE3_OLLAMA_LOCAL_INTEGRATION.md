# Phase 3 — Local Ollama Integration

**Status:** development-only provider wired into the Phase 2 governance envelope.
**Date:** 2026-12-16
**Model:** `llama3.2:latest` installed locally in Ollama 0.40.21.
**Endpoint:** `http://localhost:11434/api/chat`.

> This adds a real local model to `ops_intelligence` but does **not** add
> autonomous execution, write-capable tools, customer-facing AI, or a production
> deployment. The existing `automation` engine is unchanged. Phase 4 reuses this
> provider for one governed execution-failure analysis; see
> `docs/OPS_PHASE4_OPERATIONS_ANALYST.md`. Phase 5 does not add a provider or
> execute from the model; it adds a separately human-authorized bridge to the
> existing engine; see `docs/OPS_PHASE5_APPROVAL_AND_EXECUTION.md`.

---

## 1. Provider integration design

`ops_intelligence.providers.ollama.OllamaProvider` implements the existing
`LLMProvider` protocol exactly:

- `name = 'ollama'`
- `generate(request: ProviderRequest) -> ProviderResult`

Request mapping:

| ProviderRequest field | Ollama `/api/chat` field |
| --- | --- |
| `system_prompt` | `messages[0] = {'role': 'system', 'content': ...}` |
| `user_prompt` | `messages[1] = {'role': 'user', 'content': ...}` |
| `output_schema` | `format` (Ollama JSON-schema constrained decoding) |
| `max_output_tokens` | `options.num_predict` |
| — | `stream: false`, `options.temperature: 0` |

Result mapping:

| Ollama response field | ProviderResult field |
| --- | --- |
| `message.content` (JSON string or object) | `structured_output` (parsed and required to be an object) |
| `model` | `model_name` |
| `prompt_eval_count` | `input_tokens` (falls back to a length heuristic) |
| `eval_count` | `output_tokens` (falls back to a length heuristic) |
| — | `cost_estimate = Decimal('0')` (local inference has no external charge) |

The factory now supports exactly `'mock'` and `'ollama'`. There is no fallback
chain and no silent substitution: an unknown provider, an unreachable daemon, a
missing model, or a malformed response fails closed.

### Loopback-only guard

`OllamaProvider` parses `OLLAMA_BASE_URL` and accepts only `http` or `https`
with hostname `localhost`, `127.0.0.1`, or `::1`. Credentials, query strings and
fragments are rejected. A configuration mistake therefore cannot route prompts
to an external host.

### Error handling

All failures raise `OllamaProviderError` with a stable `code` and a static
message. Response bodies, URLs, exception text and prompt content are never
included.

| Condition | Code |
| --- | --- |
| Connect/read timeout | `ollama_timeout` |
| Daemon unreachable | `ollama_connection_error` |
| HTTP 404 (model not installed) | `ollama_model_unavailable` |
| HTTP 400 | `ollama_bad_request` |
| Other HTTP error | `ollama_http_error` |
| Invalid JSON from HTTP layer | `ollama_invalid_json` |
| Invalid JSON inside `message.content` | `ollama_invalid_json` |
| Missing/non-object message or output | `ollama_malformed_response` |
| Missing output schema | `ollama_missing_schema` |

`ops_intelligence.services.analyze_request` now records the provider's safe
`code` as `ModelInvocation.error_code` and in the audit payload instead of a
generic `ProviderFailure`. Generic exceptions still record only
`ProviderFailure`; their messages are never persisted.

---

## 2. Configuration keys

| Key | Default | Purpose |
| --- | --- | --- |
| `OPS_LLM_PROVIDER` | `mock` | Provider selected by the factory. Set to `ollama` for local use. |
| `OLLAMA_BASE_URL` | `http://localhost:11434` | Loopback-only base URL. |
| `OLLAMA_MODEL` | `llama3.2:latest` | Installed local model tag. |
| `OLLAMA_CONNECT_TIMEOUT_SECONDS` | `5` | Explicit HTTP connect timeout. |
| `OLLAMA_READ_TIMEOUT_SECONDS` | `120` | Explicit HTTP read timeout. |
| `OPS_INTELLIGENCE_ENABLED` | `False` | Deployment flag; intelligence remains off by default. |
| `OPS_INTELLIGENCE_MAX_INPUT_TOKENS` | `4000` | Pre-call input budget. |
| `OPS_INTELLIGENCE_MAX_OUTPUT_TOKENS` | `1024` | Post-call output budget. |
| `OPS_INTELLIGENCE_MAX_COST` | `0` | Cost ceiling; local Ollama reports zero. |

These are defined in `websity_project/settings.py`. No new third-party
dependency was added: `requests>=2.31.0` was already in `requirements.txt`.

---

## 3. Automated test results

New file: `ops_intelligence/test_ollama.py` (14 deterministic tests, all HTTP
mocked). Coverage includes:

- **First integration test** — a schema-constrained `/api/chat` request returning
  `{"status": "ok", "message": "Ollama is working"}`; asserts the posted
  `format`, `stream: false`, model, roles, URL and `(connect, read)` timeout.
- Factory registration of both `mock` and `ollama`, with `openai` still rejected.
- Loopback guard and credential-in-URL rejection.
- Custom explicit timeouts.
- Timeout, connection error, HTTP 404, invalid outer JSON, invalid structured
  JSON, missing message, and non-object structured output.
- Service-level test proving redaction, kill switch, budgets, audit chaining,
  safe error codes and no raw prompt persistence with the Ollama provider.
- Mock provider regression.

Commands run:

```
python manage.py check                         # 0 issues
python manage.py makemigrations --check --dry-run   # No changes detected
python manage.py test ops_common ops_tools ops_governance ops_intelligence ops_orchestrator ops_monitor
python manage.py test automation.test_access automation.test_intake automation.test_customer_errors automation.test_phase2 automation.test_execution
```

Results:

- Full `ops_*` suites: **69 tests OK** (was 53 before Phase 3).
- Automation regression: **59 tests OK**.

No network calls occur in the automated suite.

---

## 4. Real local smoke test (manual, Windows)

This uses the already-running Ollama instance. It does **not** install or
download anything and does **not** expose Ollama publicly.

### 4.1 Confirm Ollama is listening

```powershell
Invoke-RestMethod http://localhost:11434/api/tags | Select-Object -ExpandProperty models | Select-Object name
```

You should see `llama3.2:latest`. Optionally confirm constrained JSON directly:

```powershell
$body = @{
  model = "llama3.2:latest"
  stream = $false
  format = @{
    type = "object"
    properties = @{ status = @{ type = "string"; enum = @("ok") }; message = @{ type = "string" } }
    required = @("status", "message")
    additionalProperties = $false
  }
  messages = @(@{ role = "user"; content = "Return status ok and a short message." })
} | ConvertTo-Json -Depth 10
Invoke-RestMethod http://localhost:11434/api/chat -Method Post -Body $body -ContentType "application/json"
```

### 4.2 Configure the Django environment

```powershell
$env:OPS_INTELLIGENCE_ENABLED = "True"
$env:OPS_LLM_PROVIDER = "ollama"
$env:OLLAMA_BASE_URL = "http://localhost:11434"
$env:OLLAMA_MODEL = "llama3.2:latest"
$env:OLLAMA_CONNECT_TIMEOUT_SECONDS = "5"
$env:OLLAMA_READ_TIMEOUT_SECONDS = "120"
```

### 4.3 Direct provider smoke (no governance writes)

```powershell
@'
from ops_intelligence.providers.base import ProviderRequest
from ops_intelligence.providers.ollama import OllamaProvider

schema = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["ok"]},
        "message": {"type": "string", "maxLength": 200},
    },
    "required": ["status", "message"],
    "additionalProperties": False,
}
request = ProviderRequest(
    system_prompt="Return only the requested JSON object.",
    user_prompt="Confirm local Ollama is working.",
    output_schema=schema,
    max_output_tokens=128,
)
result = OllamaProvider().generate(request)
print(result.model_name, result.structured_output)
'@ | python manage.py shell
```

Expected output is similar to:

```
llama3.2:latest {'status': 'ok', 'message': 'Ollama is working'}
```

### 4.4 Governed end-to-end smoke (writes audit/invocation rows)

Use a real human manager/superuser username. This creates an active principal,
enables the kill switch, runs one request, and disables the switch again.

```powershell
@'
from django.contrib.auth import get_user_model
from ops_governance.identity import create_principal
from ops_governance.kill_switch import set_kill_switch
from ops_intelligence.services import analyze_request

manager = get_user_model().objects.get(username="YOUR_ADMIN_USERNAME")
principal, raw_token = create_principal(
    "local-ollama-smoke", scopes=["ops.propose"], is_active=True, created_by=manager
)
# raw_token is shown once. Do not paste it into logs, prompts or tickets.
set_kill_switch(enabled=True, reason="local Ollama smoke test", actor_user=manager)
try:
    result = analyze_request(
        principal=principal,
        variables={
            "tenant_label": "Local dev",
            "request_text": "Confirm the local model can return constrained JSON.",
            "context_text": "Manual smoke test; no execution is authorized.",
        },
        correlation_id="ollama-smoke",
    )
    print(result["invocation"].provider, result["invocation"].status)
    print(result["output"])
finally:
    set_kill_switch(enabled=False, reason="local Ollama smoke test complete", actor_user=manager)
'@ | python manage.py shell
```

The service validates the model output against the active versioned prompt's
schema, persists only a SHA-256 of the rendered prompt, and appends audit events.
It does **not** create a proposal or execute anything.

### 4.5 Observed result on this development machine

A read-only smoke test was executed against the already-running local daemon:

- `GET /api/tags` reported one model: `llama3.2:latest`.
- A direct constrained `POST /api/chat` returned
  `{"message": "ok", "status": "ok"}`.
- Calling `OllamaProvider().generate(...)` through `manage.py shell` returned
  `PROVIDER=llama3.2:latest` and
  `OUTPUT={'status': 'ok', 'message': 'Local Ollama is working'}`.

This was a local development check only. No proposals were created, no kill
switch was enabled for it, and no production data was sent.

### 4.6 Phase 4 governed analyst smoke

Phase 4 reuses this provider in a single governed analyst call. A separate smoke
module outside the repository used Django's disposable test database and
reported `status=analyzed`, `category=timeout`, `confidence=medium`,
`risk=low`, `provider=ollama`, `model=llama3.2:latest`, `prompt_version=1`, and a
`draft` proposal. The `AutomationExecution` count was unchanged. See
`docs/OPS_PHASE4_OPERATIONS_ANALYST.md`.

---

## 5. Security verification

| Requirement | How it holds |
| --- | --- |
| Kill switch preserved | `assert_intelligence_enabled()` runs before provider selection or any HTTP call; test confirms `requests.post` is not called when disabled. |
| Redaction preserved | `render_variables()` redacts prompt variables; service-level test asserts a secret does not appear in the posted JSON. |
| Budget preserved | Input budget checked before the call; output/cost checked after the result. Local Ollama reports zero cost. |
| Audit preserved | Success and failure events use the existing append-only hash-chained ledger; chain verified in tests. |
| No raw prompts/secrets persisted | `ModelInvocation` stores only `prompt_sha256`; no raw prompt or response body is stored. |
| No external fallback | Factory supports only `mock` and loopback `ollama`; `openai` and external URLs are rejected. |
| No public exposure | Loopback host check at provider construction; no server, view or URL is added. |
| Safe diagnostics | Provider exceptions carry static messages and stable codes; raw exception text and response bodies are discarded. |
| No autonomous execution/write tools | No changes to `ops_orchestrator`, `ops_tools`, or `automation`. |
| Deterministic CI | All automated HTTP is mocked; no Ollama installation is required to run tests. |

---

## 6. Remaining blockers / open decisions

1. **Production vendor and data-residency approval** — Ollama here is explicitly a
   local development integration only. No hosted provider is enabled.
2. **Model quality** — `llama3.2:latest` (~2 GB) is suitable for smoke tests, not
   necessarily for operational recommendations. Output remains advisory.
3. **No execution mapping** — approved proposals still do not trigger workflows.
4. **Token heuristics** — Ollama-reported counts are used when present; the
   pre-call estimate is still a `len/4` heuristic.
5. **Local hardware capacity** — concurrent requests and long-context prompts
   are not bounded by a queue; only per-request timeouts and token budgets apply.
6. **Audit anchoring and retention** remain unresolved from Phase 2.
7. **PostgreSQL concurrency** — audit chain locking was not exercised locally
   (SQLite dev DB); re-verify under PostgreSQL before any multi-worker use.
8. **Operator UI** for proposals/approvals/kill switch is still out of scope.

No files were staged, committed, or pushed.
