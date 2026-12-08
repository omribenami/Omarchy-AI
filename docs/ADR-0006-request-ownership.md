# ADR-0006: Direct execution and supervised specialist missions

Status: implemented, 2026-12-04. Refines ADR-0002 and ADR-0004.

## Problem

The user reports that everyday requests too often become background tasks
investigating why the assistant failed. The implementation encouraged this:
the fast router equated several steps with a whole task, the failure detector
started tasks automatically, and tool descriptions told the assistant to
announce a background handoff. Choosing an agent in a tool call was ignored
unless the user's text named it. Final spoken results used a 500-character
notification preview, and corrections only reached automatically escalated
tasks, not missions selected by the live model.

## Request map

These categories describe supported requests, not measured frequencies.
`voice/request_policy.py` supplies the same taxonomy to the fast router and
both prompt versions.

| Kind | Examples | Owner and execution | Completion evidence |
| --- | --- | --- | --- |
| Instant action | Volume, workspace, pause playback | Assistant, direct tool | Returned state |
| Desktop/app workflow | Arrange windows, change theme, operate a panel | Assistant, desktop tools | Observed requested state |
| Browser work | Search, navigate, fill a form, download a bill | Assistant, browser tools | Page/result/download inspected |
| Connected service | Email, calendar, account documents | Assistant, service tools | Service result and confirmation when required |
| Home device | Lights, climate, locks, TV, camera snapshot | Assistant, installed device tools | Correct device's actual state |
| Scheduled work/watch | Reminder, scheduled action, watch a terminal or camera | Scheduler, explicitly deferred | Saved schedule, then the observed outcome |
| Terminal work | Run a known command, read logs, relay text to an open agent | Assistant, terminal tools | Fresh output from that terminal |
| File work | Find, read, edit or process a file | Assistant, file tools or existing commands | Actual output checked |
| Information/research | Explain, look up, compare, inspect status | Assistant, available reading/search tools | Answer with supporting evidence |
| Ordinary workflow | Several available tools across apps | Assistant, continues the steps | Original requested result checked |
| Specialist engineering | Repair code, implement a capability, complex engineering investigation | Supervised Codex/Claude or capability-appropriate runtime executor | Runtime checks and certification |
| Conversation | Discussion without a request to act | Assistant | Relevant answer |

## Decisions

1. Multiple steps or a failure alone never justify automatic delegation.
   A `whole_task` fast route must also pass an independent specialist question
   at 0.9 confidence. Missing or uncertain answers become an ordinary workflow.
   The switchboard cannot invent a task reroute without an eligible call,
   a confident specialist route, and no action chain already started.
2. Automatic failure, dispute and empty-claim detection sends recovery back
   to the assistant. It does not launch another process to diagnose the failure.
   `start_task` also rejects old automatic escalation briefs at its boundary.
   The assistant can deliberately create a specialist mission with the original
   goal, completed steps, constraints and evidence when it actually needs one.
3. The assistant may select Codex or Claude. An explicit user selection wins;
   existing runtime availability checks and failover remain authoritative.
   Mission CLI commands use `codex exec --yolo` and
   `claude -p --dangerously-skip-permissions` by default, including automatic
   routing, failover, testing and review. This does not turn a worker's claim
   into verified success or authorize unrelated operations. Internal
   reasoning-only model calls remain separate from mission executors.
4. The existing runtime monitors processes, handles stalls and recovery,
   collects evidence, and verifies completion. A supervision listener reports
   the actual executor and meaningful stage changes to the originating open
   conversation. Identical progress is suppressed; changed progress is limited
   to once per 45 seconds. Progress never wakes an unrelated conversation.
   Queued progress is discarded if the task settles or changes executor.
5. Final result delivery includes the worker's answer and artifacts, fenced
   as untrusted data with the existing password redaction, instead of only the
   notification preview. The assistant
   must answer the original request, with verification status and limitations.
   Large results are explicitly bounded at 12,000 characters with a task-status
   retrieval instruction. Result acknowledgements and the existing outbox
   deduplication prevent unchanged results from being repeatedly announced.
6. Missions started through `start_task` or `run_skill` are tracked by the live
   conversation too. Later corrections reach the same task. Cancellation and
   taking work back use the existing stop path. Closed conversations retain
   task cards and the existing pending-result/outbox delivery.

## Verification

`tests/test_request_ownership.py` covers the complexity gate, direct recovery,
agent selection, launch flags for every mission role, shared prompts, progress
throttling and routing, complete result delivery and acknowledgement. Existing
runtime lifecycle, stall, failover, correction, approval and injection tests
cover the underlying execution mechanisms. Tests use isolated state and fake
services; they do not execute tasks on the live desktop.

This changes policy and delivery, not a measured real-world success rate.
An unavailable service, missing user input or required approval remains an
honest blocker. Deployment requires reloading the daemon after validation.
