# OnWebApp Release Readiness — Governed Operations (Phases 2–5.1)

**Date:** 2026-12-17  
**Release decision:** **BLOCKED for enablement/deployment; proposed staging manifest only**  
**Repository state:** dirty working tree and dirty index; no commit, push, staging change, reset, clean, stash, restore, deployment, or production change was performed by this audit.

This document defines a conservative, reviewable manifest for the explicit OnWebApp OPS work (Phases 2–5.1). It does **not** deploy, enable, migrate production, or claim PostgreSQL concurrency success. All `git add` commands at the end are **proposals for a human to review and run**, not commands that were executed.

An earlier inventory captured 275 unstaged entries; the final preflight immediately before this report captured **556**. This report uses the final capture. No action in this audit caused or removed those changes.

---

## 1. Executive summary

| Item | Result |
| --- | --- |
| Proposed release scope | 68 `ops_*` files, 7 OPS design/runbook docs, 4 minimal automation dependency files, `websity_project/settings.py`, and this report |
| Current index | 24 pre-existing staged entries; cannot produce an approved-only commit without index surgery, which was not performed |
| Protected UI files | Not modified by this work; pre-existing statuses preserved |
| Static checks | `manage.py check`: clean; `makemigrations --check --dry-run`: `No changes detected` |
| Deterministic tests | OPS: 120 found, 110 passed, 0 failed, 10 skipped. Automation full: 208 found, 193 passed, 0 failed, 15 skipped |
| PostgreSQL proof | **Not passed.** Combined gated suites: 17 found, 0 passed, 0 failed, 17 skipped |
| Enablement | `OPS_EXECUTION_ENABLED=False` and `OPS_INTELLIGENCE_ENABLED=False` must remain false until gates and human signoff pass |
| Safety confirmation | No Git index operation, discard, reset, commit, push, force push, clean, stash, deployment, or production migration was performed |

**Do not enable Phase 5 execution from this report.** The PostgreSQL staging runbook and explicit human authorization are still required.

---

## 2. Mandatory read-only preflight (final capture)

Captured under `C:\Users\meyssa\AppData\Local\Temp\opencode\onwebapp-release-audit\final\` (raw commands, stats, name-status lists, untracked list, and generated `inventory_appendix.md`).

| Command | Result |
| --- | --- |
| `git status --short` | 385 lines; untracked directories collapsed by Git |
| `git status` | 402 lines; `On branch main`, ahead of `origin/main` by 1 commit |
| `git diff --cached --stat` | 24 files changed, 1931 insertions(+), 265 deletions(-) |
| `git diff --stat` | 313 files changed, 7273 insertions(+), 25367 deletions(-) |
| `git diff --cached --name-status` | 24 staged entries |
| `git diff --name-status` | 556 unstaged entries |
| `git ls-files --others --exclude-standard` | 956 untracked files |
| `git branch --show-current` | `main` |
| `git remote -v` | `origin https://github.com/ochi-mayssa/onwebapp.git` for fetch and push |
| `git log -5 --oneline` | `59cd830 feat(rpa): finalize secure internal automation operations`; `d9461db update entrepriseAutomations`; `7373403 update entrepriseAutomation`; `8be873c update entreprises`; `3b68e34 update entreprise` |
| `git rev-list --left-right --count origin/main...HEAD` | `0 1` |

Post-report read-only recheck (`status_short_post_doc.txt` and `untracked_post_doc.txt` in the same folder): `git status --short` had 387 lines and `git ls-files --others --exclude-standard` had 958 entries. The only differences from the final pre-report capture are the two new untracked paths `docs/ONWEBAPP_RELEASE_READINESS.md` and `static/img/section.jpeg`. Protected-file statuses were unchanged. `static/img/section.jpeg` appeared between captures; no Git operation in this audit created, staged, modified, or deleted it, and it is excluded (§4.5).

Deleted but not staged: 8 CSS files. Modified in both staged and unstaged states: 3 files.

### 2.1 Files modified in both states

| File | Status | Disposition |
| --- | --- | --- |
| `projects/templates/projects/admin_dashboard.html` | `MM` | Excluded; pre-existing staged RPA link plus unstaged UI edits |
| `templates/automation/workflow-vs-workload-automation.html` | `MM` | Excluded; protected UI file |
| `websity_project/settings.py` | `MM` | Included with an explicit mixed-file caveat in §3.4 |

---

## 3. Proposed included manifest

### 3.1 OPS runtime/test packages — 68 files

These are the untracked Phase 2–5.1 packages. They contain the governed intelligence layer, tools/registry, governance/kill switch/audit chain, monitoring, proposals/approvals/bridge/execution policy, and their tests.

```text
ops_common/__init__.py
ops_common/apps.py
ops_common/enums.py
ops_common/exceptions.py
ops_common/identifiers.py
ops_common/schema.py
ops_governance/__init__.py
ops_governance/apps.py
ops_governance/audit.py
ops_governance/context.py
ops_governance/identity.py
ops_governance/kill_switch.py
ops_governance/migrations/0001_initial.py
ops_governance/migrations/__init__.py
ops_governance/models.py
ops_governance/policies.py
ops_governance/tests.py
ops_intelligence/__init__.py
ops_intelligence/agent.py
ops_intelligence/apps.py
ops_intelligence/budgets.py
ops_intelligence/migrations/0001_initial.py
ops_intelligence/migrations/__init__.py
ops_intelligence/models.py
ops_intelligence/prompts.py
ops_intelligence/providers/__init__.py
ops_intelligence/providers/base.py
ops_intelligence/providers/factory.py
ops_intelligence/providers/mock.py
ops_intelligence/providers/ollama.py
ops_intelligence/redaction.py
ops_intelligence/schemas.py
ops_intelligence/services.py
ops_intelligence/test_ollama.py
ops_intelligence/test_operations_analyst.py
ops_intelligence/tests.py
ops_monitor/__init__.py
ops_monitor/apps.py
ops_monitor/interfaces.py
ops_monitor/migrations/0001_initial.py
ops_monitor/migrations/0002_initial.py
ops_monitor/migrations/__init__.py
ops_monitor/models.py
ops_monitor/services.py
ops_monitor/tests.py
ops_orchestrator/__init__.py
ops_orchestrator/apps.py
ops_orchestrator/bridge.py
ops_orchestrator/execution_policy.py
ops_orchestrator/migrations/0001_initial.py
ops_orchestrator/migrations/0002_phase5_execution_bridge.py
ops_orchestrator/migrations/__init__.py
ops_orchestrator/models.py
ops_orchestrator/services.py
ops_orchestrator/test_execution_bridge.py
ops_orchestrator/test_postgres_concurrency.py
ops_orchestrator/tests.py
ops_tools/__init__.py
ops_tools/adapters/__init__.py
ops_tools/adapters/automation_ops.py
ops_tools/adapters/crm.py
ops_tools/adapters/execution_failures.py
ops_tools/adapters/monitoring.py
ops_tools/apps.py
ops_tools/builtin.py
ops_tools/contracts.py
ops_tools/registry.py
ops_tools/tests.py
```

Reliability change included here: `ops_orchestrator/services.py::expire_proposal()` (lines 461–488) now uses `transaction.atomic()` and `select_for_update()`, re-reads the locked row, and applies status/expiry checks to that locked row. `ops_orchestrator/tests.py::test_expire_does_not_overwrite_approval_from_a_stale_snapshot` covers the stale-snapshot case. `save_result` was not changed.

### 3.2 OPS design and runbook docs — 7 files

```text
docs/OPS_PHASE2_GOVERNED_INTELLIGENCE.md
docs/OPS_PHASE3_OLLAMA_LOCAL_INTEGRATION.md
docs/OPS_PHASE4_OPERATIONS_ANALYST.md
docs/OPS_PHASE5_1_POSTGRES_STAGING_RUNBOOK.md
docs/OPS_PHASE5_1_RELIABILITY_AUDIT.md
docs/OPS_PHASE5_APPROVAL_AND_EXECUTION.md
docs/OPS_PHASE5_IMPLEMENTATION_PLAN.md
```

### 3.3 Minimal automation dependency closure — 4 files

These are required by the OPS authorization groups, migration graph, and model state. No staged automation hardening is included by this proposal.

```text
automation/access.py
automation/models.py
automation/migrations/0007_automationrequest_history_automationrequest_source_and_more.py
automation/migrations/0008_rpa_access_groups.py
```

Reasons:

- `automation/access.py` defines `RPA Operators`, `RPA Approvers`, `RPA Managers`, and the `can_operate` / `can_approve` / `can_manage` / `has_rpa_access` helpers used by `ops_orchestrator/bridge.py` and `ops_governance/kill_switch.py`.
- `automation/models.py` matches migration `0007` (`source`, `source_reference`, `history`, index, and `log_event`).
- `automation/migrations/0007...` is required by `automation/migrations/0008...`.
- `automation/migrations/0008_rpa_access_groups.py` creates the three dedicated groups and deliberately does not backfill staff membership.

`requirements.txt` is tracked and clean. Required packages are already declared: `Django==5.0.6`, `celery`, `redis`, `requests`, `cryptography`, `psycopg2-binary`, `dj-database-url`, and `playwright>=1.48,<2.0`. No OpenAI dependency or external fallback is present.

### 3.4 Mixed settings file — 1 file, with caveat

```text
websity_project/settings.py
```

`websity_project/settings.py` is `MM`:

- **Already staged before this audit:** the Beat entry `recover-stale-automation-executions-every-5-minutes` → `automation.recover_stale_executions`.
- **Unstaged:** registration of the six OPS apps and the Phase 2–5 configuration flags/bounds.

A plain `git add websity_project/settings.py` stages **both** hunks. This audit did not split or rewrite the file. Human review must decide whether the pre-existing Beat hunk belongs in the same commit. If it is kept, its staged dependencies (`automation/tasks.py` and `automation/management/commands/requeue_stale_executions.py`) must also be approved; otherwise Beat would reference a task absent from the committed code. Those dependencies are pre-existing staged work and are not authored by this OPS work.

### 3.5 This report — 1 file

```text
docs/ONWEBAPP_RELEASE_READINESS.md
```

**Proposed included total:** 68 + 7 + 4 + 1 + 1 = **81 files**.

---

## 4. Excluded files — all other Appendix A paths

Complete raw capture: `C:\Users\meyssa\AppData\Local\Temp\opencode\onwebapp-release-audit\final\inventory_appendix.md`. Paths below are shown exactly as captured by Git; quoted non-ASCII paths preserve the captured escaping.

### 4.1 Protected files — not modified or staged by this work

| File | Final status | Reason |
| --- | --- | --- |
| `templates/base.html` | ` M` | Protected UI template; pre-existing change preserved |
| `templates/home/index.html` | ` M` | Protected UI template; pre-existing change preserved |
| `templates/_nav_auth_menus.html` | `??` | Protected UI template; pre-existing untracked file preserved |
| `templates/automation/workflow-vs-workload-automation.html` | `MM` | Protected UI template; mixed staged/unstaged pre-existing work preserved |
| `static/css/styles.css` | `??` | Protected stylesheet; pre-existing untracked file preserved |

### 4.2 Already-staged pre-existing work — 23 excluded paths

These entries are already in the index. This audit did not stage, unstage, or alter them. They are excluded from the proposed explicit adds; `websity_project/settings.py` is the only staged file included, under the §3.4 caveat.

```text
.dockerignore
Dockerfile
Dockerfile.browser
automation/execution/action_state.py
automation/execution/engine.py
automation/fixtures/browser_demo_fixture.html
automation/management/commands/automation_healthcheck.py
automation/management/commands/requeue_stale_executions.py
automation/tasks.py
automation/test_action_safety.py
automation/test_container_security.py
automation/test_healthcheck.py
automation/test_reliability.py
docker-compose.automation.prod.yml
docs/AUTOMATION_DEPLOYMENT.md
docs/AUTOMATION_PRODUCTION_DEPLOYMENT.md
docs/BROWSER_AUTOMATION.md
docs/DEPLOYMENT_CHECKLIST.md
docs/PHASE5_PRODUCTION_READINESS.md
projects/templates/projects/admin_dashboard.html
templates/admin/base_site.html
templates/automation/workflow-vs-workload-automation.html
workload/templatetags/workload_tags.py
```

Reason by category: staged container/deployment hardening and docs, staged automation reliability tests/tasks, staged admin-navigation UI, and protected/mixed UI. None was authored by this audit. Because the index is already populated, a commit made without explicit human index management would include these files.

### 4.3 Unstaged pre-existing work — 554 excluded paths

Included from the unstaged set are only `automation/models.py` and `websity_project/settings.py` (§3.3, §3.4). Every other unstaged path is excluded. Reasons by category: UI/template/marketing work, chatbot/community/CRM/documents/projects/rpa_dashboard/seo/social/users/workload templates, pre-existing automation UI/tests/redaction changes, deleted CSS assets, generated index artifacts, and the mixed protected/mixed UI files. None was authored or modified by this audit.

<details>
<summary>554 excluded unstaged paths</summary>

```text
.chatbot_index/index-6.pkl
automation/security/redaction.py
automation/templates/automation/admin_queue.html
automation/templates/automation/automation_detail.html
automation/templates/automation/billing_dashboard.html
automation/templates/automation/execution_history.html
automation/templates/automation/internal/dashboard.html
automation/templates/automation/my_automations.html
automation/templates/automation/request_detail.html
automation/templates/automation/request_form.html
automation/test_execution.py
automation/test_phase2.py
automation/urls.py
automation/views.py
branding/templates/branding/analytics/base.html
branding/templates/branding/analytics/collections.html
branding/templates/branding/analytics/overview.html
branding/templates/branding/analytics/staff.html
branding/templates/branding/analytics/timeline.html
branding/templates/branding/base.html
branding/templates/branding/client_messages.html
branding/templates/branding/client_profile.html
branding/templates/branding/client_project_progress.html
branding/templates/branding/collection_detail.html
branding/templates/branding/concepts/analysis.html
branding/templates/branding/concepts/compare.html
branding/templates/branding/concepts/create.html
branding/templates/branding/concepts/decisions.html
branding/templates/branding/concepts/detail.html
branding/templates/branding/concepts/edit.html
branding/templates/branding/concepts/list.html
branding/templates/branding/concepts/refinements.html
branding/templates/branding/concepts/sessions.html
branding/templates/branding/dashboard.html
branding/templates/branding/designer/adobe.html
branding/templates/branding/designer/calendar.html
branding/templates/branding/designer/collection_confirm_delete.html
branding/templates/branding/designer/collection_detail.html
branding/templates/branding/designer/collection_form.html
branding/templates/branding/designer/collection_list.html
branding/templates/branding/designer/collection_template_detail.html
branding/templates/branding/designer/collection_template_form.html
branding/templates/branding/designer/collection_templates.html
branding/templates/branding/designer/comments.html
branding/templates/branding/designer/draft_detail.html
branding/templates/branding/designer/drafts.html
branding/templates/branding/designer/feedback_detail.html
branding/templates/branding/designer/feedback_requests.html
branding/templates/branding/designer/figma.html
branding/templates/branding/designer/handoff_detail.html
branding/templates/branding/designer/handoffs.html
branding/templates/branding/designer/knowledge_base.html
branding/templates/branding/designer/knowledge_detail.html
branding/templates/branding/designer/library.html
branding/templates/branding/designer/notes.html
branding/templates/branding/designer/peer_review_detail.html
branding/templates/branding/designer/peer_reviews.html
branding/templates/branding/designer/resources.html
branding/templates/branding/designer/showcase.html
branding/templates/branding/designer/showcase_detail.html
branding/templates/branding/designer/slack.html
branding/templates/branding/designer/templates.html
branding/templates/branding/designer/time_tracking.html
branding/templates/branding/designer/tools_brand_check.html
branding/templates/branding/designer/tools_color.html
branding/templates/branding/designer/tools_fonts.html
branding/templates/branding/designer/tools_organizer.html
branding/templates/branding/designer_dashboard.html
branding/templates/branding/feedback_list.html
branding/templates/branding/kanban.html
branding/templates/branding/landing.html
branding/templates/branding/my_requests.html
branding/templates/branding/notifications.html
branding/templates/branding/questionnaire/add_question.html
branding/templates/branding/questionnaire/analytics.html
branding/templates/branding/questionnaire/answers.html
branding/templates/branding/questionnaire/bulk_add.html
branding/templates/branding/questionnaire/create.html
branding/templates/branding/questionnaire/decisions.html
branding/templates/branding/questionnaire/detail.html
branding/templates/branding/questionnaire/edit.html
branding/templates/branding/questionnaire/edit_question.html
branding/templates/branding/questionnaire/list.html
branding/templates/branding/questionnaire/profile.html
branding/templates/branding/questionnaire/suggest.html
branding/templates/branding/questionnaire/template_create.html
branding/templates/branding/questionnaire/templates_list.html
branding/templates/branding/request_detail.html
branding/templates/branding/request_edit.html
branding/templates/branding/submitted.html
branding/templates/branding/supervisor/designer_detail.html
branding/templates/branding/supervisor/team.html
branding/templates/branding/supervisor_dashboard.html
branding/templates/branding/team_designer_dashboard.html
branding/templates/branding/test_email.html
branding/templates/branding/unified_dashboard.html
branding/templates/branding/wizard.html
branding/templates/branding/workflow/dashboard.html
branding/templates/branding/workflow/project.html
chatbot/models.py
chatbot/tests.py
chatbot/tests_handoff.py
community/templates/community/base_community.html
community/templates/community/brand_assist.html
community/templates/community/dashboard.html
community/templates/community/home.html
community/templates/community/package_selection.html
community/templates/community/project_detail.html
community/templates/community/website_building.html
community/templates/community/website_intake.html
community/templates/community/wizard/base_wizard.html
community/templates/community/wizard/enterprise_03_business_project.html
community/templates/community/wizard/enterprise_04_design.html
community/templates/community/wizard/enterprise_05_features.html
community/templates/community/wizard/enterprise_06_seo.html
community/templates/community/wizard/enterprise_07_content.html
community/templates/community/wizard/enterprise_08_estimate.html
community/templates/community/wizard/enterprise_09_addons.html
community/templates/community/wizard/enterprise_10_workspace.html
community/templates/community/wizard/essential_03_business.html
community/templates/community/wizard/essential_04_project.html
community/templates/community/wizard/essential_05_payment.html
community/templates/community/wizard/essential_06_workspace.html
community/templates/community/wizard/step_01_welcome.html
community/templates/community/wizard/step_02_package.html
community/templates/community/wizard/step_03_business_project.html
community/templates/community/wizard/step_04_design.html
community/templates/community/wizard/step_05_features.html
community/templates/community/wizard/step_06_estimate_summary.html
community/templates/community/wizard/step_07_addons.html
community/templates/community/wizard/step_08_workspace.html
crm/templates/crm/customer_detail.html
crm/templates/crm/customer_list.html
crm/templates/crm/dashboard.html
dashboard_inquiry/templates/dashboard_inquiry/quote.html
dashboard_inquiry/templates/dashboard_inquiry/success.html
digital_presence/templates/digital_presence/content.html
digital_presence/templates/digital_presence/keywords.html
digital_presence/templates/digital_presence/overview.html
digital_presence/templates/digital_presence/reports.html
digital_presence/templates/digital_presence/seo.html
digital_presence/templates/digital_presence/social_media.html
documents/templates/documents/admin_detail.html
documents/templates/documents/admin_form.html
documents/templates/documents/admin_list.html
documents/templates/documents/billing_form.html
documents/templates/documents/billing_list.html
documents/templates/documents/client_detail.html
documents/templates/documents/client_list.html
documents/templates/documents/settings.html
forum/static/forum/css/forum.css
forum/templates/forum/base_forum.html
forum/templates/forum/category.html
forum/templates/forum/events.html
forum/templates/forum/home.html
forum/templates/forum/job_form.html
forum/templates/forum/jobs.html
forum/templates/forum/leaderboard.html
forum/templates/forum/moderation.html
forum/templates/forum/my_posts.html
forum/templates/forum/post_detail.html
forum/templates/forum/post_form.html
forum/templates/forum/report_form.html
forum/templates/forum/search.html
forum/templates/forum/showcase.html
forum/templates/forum/tag.html
forum/templates/forum/user_profile.html
home/models.py
home/tests_rpa.py
home/urls.py
operations/templates/operations/dashboard.html
platform_app/static/platform/css/site.css
platform_app/templates/platform/base_platform.html
platform_app/templates/platform/dashboard.html
platform_legacy/static/platform/css/site.css
platform_legacy/templates/platform/base_platform.html
platform_monitoring/templates/platform_monitoring/automation_status.html
platform_monitoring/templates/platform_monitoring/hub.html
platform_monitoring/templates/platform_monitoring/section.html
platform_monitoring/templates/platform_monitoring/seo.html
platform_monitoring/templates/platform_monitoring/seo_links.html
projects/templates/projects/admin_consultations.html
projects/templates/projects/admin_dashboard.html
projects/templates/projects/admin_kanban.html
projects/templates/projects/admin_project_dashboard.html
projects/templates/projects/admin_team_management.html
projects/templates/projects/dashboard.html
projects/templates/projects/platform_dashboard.html
projects/templates/projects/project_detail.html
projects/templates/projects/team_dashboard.html
projects/templates/projects/workflow_dashboard_admin.html
root_dashboard/templates/root_dashboard/command_center.html
root_dashboard/templates/root_dashboard/operations_center.html
rpa_dashboard/templates/rpa_dashboard/dashboard.html
rpa_dashboard/templates/rpa_dashboard/internal_execution_detail.html
rpa_dashboard/templates/rpa_dashboard/internal_execution_form.html
rpa_dashboard/templates/rpa_dashboard/internal_execution_list.html
rpa_dashboard/templates/rpa_dashboard/internal_workflow_detail.html
rpa_dashboard/templates/rpa_dashboard/internal_workflow_list.html
rpa_dashboard/templates/rpa_dashboard/legacy_dashboard.html
rpa_dashboard/templates/rpa_dashboard/operations_base.html
rpa_dashboard/test_phase4.py
rpa_dashboard/tests.py
rpa_dashboard/views.py
seo_analyzer/templates/seo_analyzer/dashboard.html
seo_analyzer/templates/seo_analyzer/executive_kpi_dashboard.html
services/templates/social_media/dashboard.html
social_proof/templates/social_proof/dashboard.html
static/css/branding.css
static/css/chatbot.css
static/css/landing-system.css
static/css/main.css
static/css/theme.css
static/img/dev.jpg
templates/Design/UI Design.html
templates/Design/UX Design.html
templates/SEO/seo-homePage.html
templates/_admin_navbar.html
templates/_services_dropdown.html
templates/_software_dropdown.html
templates/automation/RPA & BPA.html
templates/automation/automationhome.html
templates/automation/enterpriseautomation.html
templates/automation/rpa_solutions.html
templates/automation/workflow-vs-workload-automation.html
templates/base.html
templates/blog/article_form.html
templates/blog/articles.html
templates/blog/delete_confirm.html
templates/blog/index.html
templates/blog/manage_articles.html
templates/blog/manage_posts.html
templates/blog/post_form.html
templates/campaigns/compose.html
templates/campaigns/confirm.html
templates/campaigns/detail.html
templates/campaigns/history.html
templates/chatbot/_call_center_styles.html
templates/chatbot/call_center.html
templates/chatbot/call_center_chat.html
templates/chatbot/call_center_chats.html
templates/chatbot/call_center_detail.html
templates/chatbot/search.html
templates/contact/contact.html
templates/home/about.html
templates/home/api_docs.html
templates/home/index.html
templates/home/privacy.html
templates/home/terms.html
templates/home/testimonials.html
templates/integration/integration homepage.html
templates/payments/checkout_success.html
templates/payments/plans.html
templates/projects/admin_kanban.html
templates/projects/admin_project_detail.html
templates/projects/dashboard.html
templates/projects/platform_dashboard.html
templates/projects/project_detail.html
templates/projects/team_member_projects.html
templates/registration/check_email.html
templates/registration/login.html
templates/registration/onboarding.html
templates/registration/verification_result.html
templates/registration/verify_code.html
templates/services/API.html
templates/services/admin_api_request_detail.html
templates/services/admin_api_requests.html
templates/services/api_request.html
templates/services/api_request_success.html
templates/services/competitor_tracking.html
templates/services/crm_integration.html
templates/services/engagement_analytics.html
templates/services/erp-service.html
templates/services/erp_integration.html
templates/services/erpnext_dashboard.html
templates/services/finance_billing.html
templates/services/hr_operations.html
templates/services/industrial_automation.html
templates/services/market_analysis_tools.html
templates/services/payment_automation.html
templates/services/platform_monitoring.html
templates/services/predictive_maintenance.html
templates/services/seo_analytics.html
templates/services/seo_performance_dashboard.html
templates/services/service_detail.html
templates/services/social_media_tracking.html
templates/services/social_tracking.html
templates/services/system_integration.html
templates/software/dashboard_development.html
templates/software/ecommerce_development.html
templates/software/home.html
templates/software/mobile_development.html
templates/users/api_requests_list.html
templates/users/dashboard.html
templates/users/notification_preferences.html
templates/users/profile_dashboard.html
templates/users/profile_edit.html
websity_project/urls.py
workload/templates/workload/alert_list.html
workload/templates/workload/base_workload.html
workload/templates/workload/dashboard.html
workload/templates/workload/monitoring.html
workload/templates/workload/policy_form.html
workload/templates/workload/policy_list.html
workload/templates/workload/resource_form.html
workload/templates/workload/resource_list.html
workload/templates/workload/team_form.html
workload/templates/workload/team_list.html
workload/templates/workload/work_item_detail.html
workload/templates/workload/work_item_form.html
workload/templates/workload/work_item_list.html
```

</details>

### 4.4 Untracked browser profiles — 841 excluded files

All files under `.chromeprofile/` (426) and `.edgeprofile/` (415) are local browser-profile artifacts. They are excluded as runtime/session data, not source. They were not added, deleted, cleaned, or modified by this audit. See the raw Appendix A capture for the complete path list.

### 4.5 Other untracked paths — 38 excluded files

Included from the untracked set are the 68 OPS files, 7 OPS docs, `automation/access.py`, and the two automation migrations listed in §3. Every other non-profile untracked path is excluded, including `static/img/section.jpeg`, which appeared between the final pre-report capture and the post-report recheck and was left untouched:

```text
AUTONOMOUS_OPERATIONS_ARCHITECTURE_AUDIT.md
RPA_AUDIT_REPORT.md
automation/intake.py
automation/test_access.py
automation/test_customer_errors.py
automation/test_intake.py
chatbot/migrations/0007_chatlead_converted_request.py
community_top.png
home/migrations/0007_rpaconsultationrequest_converted_request.py
static/css/styles.css
static/img/Audit SEO technique futuriste et analytique.png
static/img/Automatisationmoder.png
"static/img/Composition SEO _ cr\303\251er avec intention de recherche.png"
static/img/Concept.png
static/img/Espace.png
static/img/Extraction.png
static/img/Flux.png
"static/img/Illustration d\342\200\231automatisation des tests web.png"
static/img/Infographie SEO on-page futuriste.png
static/img/Infographie SEO.png
"static/img/Intelligence des mots-cl\303\251s SEO.png"
static/img/Notre approch.png
static/img/Robot.png
static/img/Smartphone.png
static/img/section.jpeg
"static/img/Tableau de bord d\342\200\231audit SEO futuriste.png"
static/img/Tableau de bord.png
static/img/Validez.png
static/img/apparence.png
static/img/dev.png
"static/img/\303\211cosyst\303\250me.png"
static/vid/hero.mp4
templates/_nav_auth_menus.html
templates/nav/_company_links.html
templates/nav/_resources_links.html
templates/nav/_software_links.html
templates/nav/_solutions_links.html
templates/nav/_technology_links.html
```

Reason by category: pre-existing audit reports, automation intake/tests not required for OPS runtime, chatbot/home migrations that are reverse dependents rather than OPS dependencies, protected stylesheet/nav template, static media, and unrelated nav partials.

### 4.6 Deleted files — 8 excluded paths

These deletions are pre-existing and unstaged. They were not created or removed by this audit.

```text
forum/static/forum/css/forum.css
platform_app/static/platform/css/site.css
platform_legacy/static/platform/css/site.css
static/css/branding.css
static/css/chatbot.css
static/css/landing-system.css
static/css/main.css
static/css/theme.css
```

---

## 5. Verification performed

All verification commands used `.\.venv\Scripts\python.exe` from the repository root and were read-only with respect to Git.

| Command | Exit | Result |
| --- | --- | --- |
| `manage.py check` | 0 | `System check identified no issues (0 silenced).` |
| `manage.py makemigrations --check --dry-run` | 0 | `No changes detected` |
| `manage.py test ops_common ops_tools ops_governance ops_intelligence ops_orchestrator ops_monitor -v 1` | 0 | `Found 120 test(s).` / `Ran 120 tests in 78.644s` / `OK (skipped=10)` → **110 passed, 0 failed, 10 skipped** |
| `manage.py test automation -v 1` | 0 | `Found 208 test(s).` / `Ran 208 tests in 103.352s` / `OK (skipped=15)` → **193 passed, 0 failed, 15 skipped** |
| `manage.py test automation.test_access automation.test_intake automation.test_customer_errors automation.test_execution automation.test_phase2 -v 1` | 0 | `Found 59 test(s).` / `Ran 59 tests in 44.451s` / `OK` → **59 passed, 0 failed, 0 skipped** |
| `manage.py test ops_orchestrator.test_postgres_concurrency automation.test_postgres_integration -v 1` | 0 | `Found 17 test(s).` / `Ran 17 tests in 0.000s` / `OK (skipped=17)` → **0 passed, 0 failed, 17 skipped** |

The 10 skipped OPS tests are `ops_orchestrator/test_postgres_concurrency.py`; 7 of the automation skips are `automation/test_postgres_integration`. **PostgreSQL concurrency did not pass.** `OK (skipped=N)` is not a PostgreSQL result.

Non-failing output observed: `onwebapp.W001` email configuration warning during test runs and WeasyPrint native-library warnings on Windows (`libgobject-2.0-0`). Standalone `manage.py check` was clean.

Local configuration at verification time:

```text
DJANGO_ENV=''
DEBUG=True
DATABASE_URL_SET=False
DB_ENGINE='django.db.backends.sqlite3'
USE_CELERY=False
AUTOMATION_EXECUTION_MODE='inline'
AUTOMATION_BROWSER_QUEUE='browser'
AUTOMATION_BROWSER_WORKER=False
OPS_EXECUTION_ENABLED=False
OPS_INTELLIGENCE_ENABLED=False
CELERY_BROKER_CONFIGURED=True
```

---

## 6. Security findings

### 6.1 Human authorization and boundary controls

- Proposal requesters must be authenticated, active humans; AI service principals are not Django users and cannot approve.
- `ops_orchestrator/services.py` requires `can_approve()`, blocks self-approval, enforces one decision per approver, and uses governance approval thresholds with a conservative floor.
- `ops_orchestrator/bridge.py` requires `can_operate()`, `is_global_manager()`, explicit matching `tenant_id`, `assert_execution_enabled()`, and a strict compiled-plan check before dispatch.
- Approval never enqueues directly. Dispatch is the only Phase 5 path calling `automation.execution.engine.enqueue_workflow_execution`.
- The kill switch gates **Phase 5 dispatch only**. It does not cancel already-running browser/workflow operations and does not gate Celery workers directly; workers consume the existing automation queue.
- Any error reading the kill switch fails closed.

### 6.2 Strict execution surface

- `save_result` was not changed. It accepts only `data` and `refs`, rejects sensitive keys recursively, caps results at `DEFAULT_MAX_RESULT_BYTES = 64 * 1024`, and performs only an in-memory result merge.
- Phase 5 narrows this further: only `execution_failure_analysis` is executable, only `save_result` is allowed, `refs` must be empty, `additionalProperties` is false, and parameters are rebuilt server-side from redacted, verified proposal metadata.
- Model-selected action, workflow, URL, and parameters are never accepted.
- `ExecutionIntent.proposal`, `ExecutionIntent.execution_key`, and `ExecutionDispatch.intent` provide one-to-one/unique identity. `UNCERTAIN` dispatch is recorded and never auto-replayed.

### 6.3 Intelligence/provider controls

- Supported providers are only `mock` and loopback-only `ollama`; any other provider name fails closed. There is no fallback chain and no external hosted provider.
- Ollama allows only `http`/`https` with loopback hosts (`localhost`, `127.0.0.1`, `::1`). Connection errors carry stable codes and static messages; response bodies, prompts, and exception details are not logged or audited.
- Redaction is applied before model input, logs, and audit payloads. Audit payloads are capped at 16 KiB.

### 6.4 Audit integrity

- `ops_governance/audit.py` redacts before persistence; `AuditEvent` stores `sequence`, `payload_hash`, `previous_hash`, and `event_hash`.
- `AuditQuerySet` refuses `update()`, `delete()`, `bulk_create()`, and `bulk_update()`.
- `verify_chain()` recomputes the chain without mutating data.
- Limitation: immutability is application-level and hash-chained. There is no external anchor and no database-level append-only enforcement; a privileged actor with direct database access could still alter rows.

### 6.5 Secrets and configuration

- `.env.example` is the only tracked `.env*` file and is clean; no untracked `.env` files were found.
- No hardcoded production secret was found in OPS code. The development `SECRET_KEY` fallback is guarded by production checks.
- Production settings reject SQLite, `DEBUG=True`, missing `SECRET_KEY`, explicit-host failures, non-HTTPS `SITE_URL`, missing credential encryption key, non-Celery execution mode, and missing broker URL.
- Network-level egress enforcement remains a deployment responsibility; application SSRF checks cannot fully prevent DNS rebinding or non-HTTP socket egress.

---

## 7. Migration findings

Observed graph:

- `ops_governance/0001_initial` depends on the swappable auth user model.
- `ops_intelligence/0001_initial` depends on `ops_governance/0001_initial`.
- `ops_orchestrator/0001_initial` depends on governance, intelligence, `crm 0005`, and auth.
- `ops_orchestrator/0002_phase5_execution_bridge` depends on `automation 0008`, `crm 0005`, `ops_orchestrator/0001`, and auth.
- `ops_monitor/0002_initial` depends on `ops_monitor/0001_initial` and `ops_orchestrator/0001_initial`.
- `automation/0008_rpa_access_groups` depends on `automation/0007...` and auth.

Forward OPS operations are additive: `CreateModel`, `AddField`, `AddIndex`, and `AddConstraint`. No forward `RemoveField`, `DeleteModel`, or `DropTable` was found. `automation/0008` has a reverse function that deletes the groups it created; its forward operation only creates them. Membership is not backfilled.

`automation/0007` does **not** depend on the untracked `chatbot/0007` or `home/0007` migrations; those are reverse dependents and are excluded. `automation/models.py` matches the included migration state. `makemigrations --check --dry-run` reported `No changes detected`.

No production or development database was migrated by this audit.

---

## 8. Deployment requirements before enablement

1. Run `docs/OPS_PHASE5_1_POSTGRES_STAGING_RUNBOOK.md` against a disposable PostgreSQL 16 database only.
2. Require `ops_orchestrator.test_postgres_concurrency`: `Found 10 test(s)`, `OK`, `skipped=0`.
3. Require `automation.test_postgres_integration`: `Found 7 test(s)`, `OK`, `skipped=0`.
4. Re-run `manage.py check` and `makemigrations --check --dry-run`.
5. Use PostgreSQL in the real deployment; SQLite is local/test-only.
6. Production must set `DJANGO_ENV=production`, `DEBUG=False`, explicit `ALLOWED_HOSTS`, HTTPS `SITE_URL`, `SECRET_KEY`, `AUTOMATION_CREDENTIAL_ENCRYPTION_KEY`, `CELERY_BROKER_URL`, `USE_CELERY=True`, and `AUTOMATION_EXECUTION_MODE=celery`.
7. Run private Redis, one standard Celery worker, one isolated `browser-worker` on `AUTOMATION_BROWSER_QUEUE`, and exactly one Beat instance running `automation.recover_stale_executions` every 300 seconds.
8. Grant RPA group membership explicitly; migration `0008` does not backfill staff.
9. Keep `OPS_EXECUTION_ENABLED=False` and `OPS_INTELLIGENCE_ENABLED=False` until every gate and explicit human signoff pass. Only then enable the human-controlled `KillSwitch`.
10. Enforce network egress, private artifacts, non-root `10001:10001` runtime identity, and a dedicated one-off migration job. Web/worker/beat/browser processes must not migrate on start.
11. Accept the stated limitations: uncertain dispatch is never auto-replayed; the kill switch does not cancel running work; audit integrity is application-level only.

No deployment, service start, broker/worker check, Playwright execution, Beat observation, or crash injection was performed here.

---

## 9. Commit grouping proposal (not executed)

Group the proposed adds conceptually as:

1. OPS package implementation and tests (68 files).
2. OPS design/runbook docs plus this readiness report (8 files).
3. Minimal automation dependency closure (4 files).
4. `websity_project/settings.py` (1 mixed file; requires explicit human decision on the pre-existing Beat hunk and its staged dependencies).

Because the index already contains 24 pre-existing staged entries, a commit made from the current index would include them unless a human explicitly manages the index outside this audit. No unstage/reset was performed here.

---

## 10. Remaining blockers

1. **PostgreSQL verification is blocked locally:** 17 gated tests skipped; no PostgreSQL concurrency claim is made.
2. **Human signoff is required** before enabling OPS flags or the kill switch.
3. **Dirty index conflict:** 24 pre-existing staged entries prevent an approved-only commit from the current index without human index management.
4. **Mixed settings file:** staging `websity_project/settings.py` folds in a pre-existing Beat hunk whose task/dependencies are also pre-existing staged work.
5. **Protected/mixed UI files remain untouched** and must not be included without separate explicit approval.
6. **Live topology is unverified:** Celery, Redis, Playwright/browser worker, Beat, and crash injection were not exercised.
7. **Audit integrity limitation** must be accepted: application-level hash chain only, no external anchor or database-level append-only guarantee.

---

## 11. Final safety confirmation

- No `git add .`, `git add -A`, `git add`, `git stage`, `git reset`, `git reset --hard`, `git clean`, `git stash`, `git checkout --`, `git restore`, commit, push, force push, deployment, discard, or file-change-to-clean-status operation was performed.
- No protected UI file was modified or staged by this work; pre-existing statuses were preserved.
- No production database, environment, broker, worker, or deployment was changed.
- The only repository file intentionally created by this audit is `docs/ONWEBAPP_RELEASE_READINESS.md`. The separate untracked `static/img/section.jpeg` appeared between captures; it was left untouched and is excluded from the proposed manifest.
- The commands below are proposals only. A human must review status and diffs, decide how to handle the pre-existing index, and run them explicitly if approved.

### Proposed explicit `git add <file>` commands — DO NOT RUN WITHOUT APPROVAL

```bash
# Group 1: OPS package implementation and tests
git add ops_common/__init__.py
git add ops_common/apps.py
git add ops_common/enums.py
git add ops_common/exceptions.py
git add ops_common/identifiers.py
git add ops_common/schema.py
git add ops_governance/__init__.py
git add ops_governance/apps.py
git add ops_governance/audit.py
git add ops_governance/context.py
git add ops_governance/identity.py
git add ops_governance/kill_switch.py
git add ops_governance/migrations/0001_initial.py
git add ops_governance/migrations/__init__.py
git add ops_governance/models.py
git add ops_governance/policies.py
git add ops_governance/tests.py
git add ops_intelligence/__init__.py
git add ops_intelligence/agent.py
git add ops_intelligence/apps.py
git add ops_intelligence/budgets.py
git add ops_intelligence/migrations/0001_initial.py
git add ops_intelligence/migrations/__init__.py
git add ops_intelligence/models.py
git add ops_intelligence/prompts.py
git add ops_intelligence/providers/__init__.py
git add ops_intelligence/providers/base.py
git add ops_intelligence/providers/factory.py
git add ops_intelligence/providers/mock.py
git add ops_intelligence/providers/ollama.py
git add ops_intelligence/redaction.py
git add ops_intelligence/schemas.py
git add ops_intelligence/services.py
git add ops_intelligence/test_ollama.py
git add ops_intelligence/test_operations_analyst.py
git add ops_intelligence/tests.py
git add ops_monitor/__init__.py
git add ops_monitor/apps.py
git add ops_monitor/interfaces.py
git add ops_monitor/migrations/0001_initial.py
git add ops_monitor/migrations/0002_initial.py
git add ops_monitor/migrations/__init__.py
git add ops_monitor/models.py
git add ops_monitor/services.py
git add ops_monitor/tests.py
git add ops_orchestrator/__init__.py
git add ops_orchestrator/apps.py
git add ops_orchestrator/bridge.py
git add ops_orchestrator/execution_policy.py
git add ops_orchestrator/migrations/0001_initial.py
git add ops_orchestrator/migrations/0002_phase5_execution_bridge.py
git add ops_orchestrator/migrations/__init__.py
git add ops_orchestrator/models.py
git add ops_orchestrator/services.py
git add ops_orchestrator/test_execution_bridge.py
git add ops_orchestrator/test_postgres_concurrency.py
git add ops_orchestrator/tests.py
git add ops_tools/__init__.py
git add ops_tools/adapters/__init__.py
git add ops_tools/adapters/automation_ops.py
git add ops_tools/adapters/crm.py
git add ops_tools/adapters/execution_failures.py
git add ops_tools/adapters/monitoring.py
git add ops_tools/apps.py
git add ops_tools/builtin.py
git add ops_tools/contracts.py
git add ops_tools/registry.py
git add ops_tools/tests.py

# Group 2: OPS docs and this report
git add docs/OPS_PHASE2_GOVERNED_INTELLIGENCE.md
git add docs/OPS_PHASE3_OLLAMA_LOCAL_INTEGRATION.md
git add docs/OPS_PHASE4_OPERATIONS_ANALYST.md
git add docs/OPS_PHASE5_1_POSTGRES_STAGING_RUNBOOK.md
git add docs/OPS_PHASE5_1_RELIABILITY_AUDIT.md
git add docs/OPS_PHASE5_APPROVAL_AND_EXECUTION.md
git add docs/OPS_PHASE5_IMPLEMENTATION_PLAN.md
git add docs/ONWEBAPP_RELEASE_READINESS.md

# Group 3: minimal automation dependency closure
git add automation/access.py
git add automation/models.py
git add automation/migrations/0007_automationrequest_history_automationrequest_source_and_more.py
git add automation/migrations/0008_rpa_access_groups.py

# Group 4: mixed file — stages both the pre-existing Beat hunk and OPS config
# Requires explicit human approval of the Beat hunk/dependencies.
git add websity_project/settings.py

# Read-only review after any approved staging:
# git diff --cached --name-status
# git diff --cached --stat
```

**End state requested:** stop at human review. Do not commit, push, deploy, or enable OPS execution from this document.
