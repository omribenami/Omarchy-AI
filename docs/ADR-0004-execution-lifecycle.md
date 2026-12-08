# ADR-0004: Capability routing and an explicit execution/verification lifecycle

Status: implemented, 2026-11-02. Refines ADR-0002's execution loop.

## Evidence

The local task store contained 137 tasks: 16 certified, 48 unverified,
39 failed, 31 cancelled, two waiting for input, and one interrupted.
These are recorded outcomes, not a benchmark: cancellation is not failure,
and some unverified tasks had actually accomplished their requested action.

Several unrelated tasks exhibited the same failure mechanisms:

- Opening applications, dismissing notifications and casting were handed to
  external coding agents. A successful process exit was interpreted as a
  completed assignment even when the final text described unfinished work.
- External agents repeatedly reported completion without producing evidence
  the harness could use. The director could keep choosing CONTINUE until the
  task budget expired instead of obtaining a verification plan.
- Internal SYSTEM_AGENT and TEST_AGENT were excluded whenever a coding CLI
  was available, despite WorkerModel already supporting those same CLI
  subscriptions as the internal workers' reasoning backend. WORKFLOW_AGENT
  was a special exception with a different billing path.
- Background workers could not call installed personal tools through the
  normal tool runner. Invoking their CLI wrappers inside a generic command
  sandbox lost capabilities such as the credential access granted to the
  installed tool's own sandbox.
- Verification results were append-only history. An old failure could block
  a later repair, and a partial run could count as the whole verification
  plan. Checks requiring approval were silently skipped.
- Verification command strings were cut at 500 characters in worker reports
  and at 400 characters for the validator. Multi-line assertions could lose
  their decisive check or become invalid shell syntax.

## Decision

Keep Jev for capability selection, test-plan assessment and independent
certification. Put lifecycle obligations in code:

```
request -> capability-appropriate worker -> explicit report
                  |                           |
                  |                       done -> checks -> certify
                  |                                  |
                  +------ repair with failed check <-+

needs_code_change -> coding executor
needs_user        -> a specific saved question
needs_approval    -> exact saved operation, resumed after approval
```

1. **Separate capabilities from model billing.** Internal workers are eligible
   when their configured subscription/local backend is available. A per-task
   context flag prevents a permitted CLI call from silently falling through
   to a paid API. Existing task-level API fallback approval remains enforced,
   including for WORKFLOW_AGENT. Explicitly selected coding agents retain
   their selection and failover behavior.
2. **Use a structured external-worker report.** Work/implementation/diagnosis
   reports end with `OMARCHY_REPORT:` and JSON containing status, summary,
   findings, optional question and proposed verification commands. A zero
   process exit alone cannot produce DONE. Malformed reports retain the
   worker's account but return BLOCKED. Verification commands remain proposals,
   not trusted evidence. Test and review specialists retain their existing
   `TEST_COMMAND` and `VERDICT` protocols.
3. **Schedule verification deterministically.** A completed assignment with a
   valid plan runs its remaining checks; a completed assignment without enough
   evidence goes to a verifier. Certification still requires the existing
   independent evidence gates and Jev's threshold. A typed code-change handoff
   selects a coding worker instead of repeatedly assigning the same operator.
   The final work step may still be checked and certified at the step limit.
4. **Carry current evidence across handoffs.** Repair assignments receive the
   current checks, output and certification gap. Current checks are the latest
   result for each command in the current plan, after its proposal and the
   last work/change. Historic failures remain in the audit trail. All current
   planned checks must run and pass, including for tasks without code changes.
   Validation sees complete commands; oversized plans are rejected explicitly
   rather than truncated. Verification approval pauses and resumes only the
   remaining checks, without changing the completed worker step to paused.
5. **Expose typed capabilities to background workers.** `tools(query)` returns
   schemas for desktop, browser, account-read, skill/file-read and installed
   personal tools. `assistant_tool(name, args)` validates arguments and uses
   WorkContext's existing permissions, tool runner, effect records and tool
   sandbox. Runtime recursion and conversation-lifecycle tools are excluded.
   Approval stops the worker loop; resume dispatches the exact approved
   arguments before asking the model for another action.
6. **Treat provider authentication failure as availability.** A failed coding
   agent authentication attempt temporarily removes that backend from routing.
   Ordinary task failures do not mark a provider unavailable.

No certification threshold was lowered. No worker claim or coding CLI exit
code was promoted to independent proof. Permission and credential handling
continue through the existing harness.

### Worker proposal and observation contract

The system, workflow and verification workers validate each normalized action
before execution. A malformed command batch is rejected as a whole: strings
are not iterated as commands, invalid entries are not dropped, and oversized
batches are not silently truncated. Invalid action names, argument containers,
timeouts and finish reports produce a `not_run` observation with a field-level
correction. The worker can repair its proposal within the existing action and
time budgets. Tool-specific schemas and permission checks still apply.

Observations retain the action's inputs alongside its result, including in
saved checkpoints and summaries of older non-shell actions. This preserves
which tool, target or query produced an observation when a worker resumes or
its history is compacted. Existing task-store and model-boundary redaction
continues to apply. Consecutive model failure counts reset after a successful
response, so independent recovered outages do not accumulate into a task failure.

`tests/test_worker_protocol.py` exercises malformed-proposal repair without
partial execution, bounded failure, checkpoint recovery, history compaction
and recovery from separate model outages. These are deterministic protocol
tests, not a measured improvement in real-world task completion rate.

## Verification

`tests/test_execution_lifecycle.py` exercises completion without repeated
work, verification at the step limit, repair with failed-check feedback,
current-plan completeness, approval/resume, subscription-backed capability
routing, API fallback enforcement, structured reports, installed-tool
handoffs, authentication failures, and intact long verification commands.
The existing runtime, pinned-agent, recovery, policy, injection and chaos
suites remain applicable.

Final validation stayed offline, as requested:

- `CI=1 uv run --frozen pytest -q`: 2,100 passed, 217 subtests passed,
  five skipped and three expected failures; one dependency deprecation warning.
- `uv run --frozen ruff check`, `uv run --frozen mypy` (164 source files),
  `uv lock --check` and `git diff --check`: passed.
- Formatting checks passed for the 19 files changed for this fix. The full
  repository format check reports 23 unrelated files; checking their HEAD
  versions confirmed that all 23 already failed before this change.

An isolated live run using the configured worker backends produced the
correct CSV total (`19.75\n`) and independently checked it through the
harness. It then paused for API fallback approval after Claude's OAuth
refresh failed and Codex reported quota exhaustion. This establishes actual
execution and fallback behavior, not end-to-end certification or a new
success-rate claim. Live TV, browser account and household workflows still
require their own acceptance tests; they were not replayed against the
user's devices during this change.

No paid Gateway validation calls were made. The running daemon was not
restarted; it needs a restart to load these source changes.
