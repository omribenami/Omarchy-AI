# ADR-0005: Personal Composio connections with Jev execution

Status: implemented, 2026-11-02.

## Decision

Replace the MyApi settings surface with personal Composio browser sign-in
and service connections. Keep the existing Jev decision path and the
application's tool runner, approvals, identities and effect journal.

Composio issues credentials after hosted browser authorization. Omarchy
uses the project-scoped login flow exposed by the official Composio client
(`POST /api/v3.1/cli/create-session`, `GET /api/v3.1/cli/get-session`), with
source `Omarchy AI`. The app polls only the session it created, validates
its identity and expiry, and never accepts a credential from a URL callback.
These are Composio's CLI login endpoints, not a generic third-party OAuth
authorization-code grant. They may require maintenance as that client
contract evolves.

Contract checked against `@composio/client` **0.1.0-alpha.76**,
`src/resources/cli/cli.ts`, and the official CLI browser-login implementation.
This avoids installing the CLI or modifying the user's existing CLI login.
The only new process is a bounded Python login poller, whose argv contains
no credential or login token. Disconnect cancels pending completion.

Project keys use `x-api-key`. If Composio returns a user credential, it uses
`x-user-api-key` and the authenticated member identity returned by
`auth/session/info`; it is never mislabeled as a project key. The credential
and session are saved atomically with mode 0600 under the private Composio
directory, hidden from task sandboxes and covered by secret redaction.

Sessions use REST v3.1. Composio Instant billing, remote workbench execution
and generic proxy execution are disabled. Jev chooses among discovered
app tools; arbitrary Composio meta tools cannot bypass Omarchy's execution
or approval path. The full schema is fetched when search returns a partial
one. Provider HTTP success alone does not establish tool success.

Hosted per-service links come from the scoped session's `/link` endpoint.
Flux uses its public `share.url` protocol, not a notification containing an
inert URL. Unknown or ambiguous service names return choices. An initiated
authorization is never called an active connection.

The household owner boundary remains the same as MyApi. Existing MyApi
routines and vault consumers remain compatible; new conversations use
Composio after sign-in. Credentials and service grants are not transferable
between the two providers, so migration requires user authorization.

## Sources

- [Composio authentication and credential headers](https://docs.composio.dev/reference/authenticating-to-composio)
- [Official browser-login implementation](https://github.com/ComposioHQ/composio/blob/next/ts/packages/cli/src/effects/browser-login.ts)
- [Create a session](https://docs.composio.dev/reference/api-reference/tool-router/postToolRouterSession)
- [Authorize a service](https://docs.composio.dev/reference/api-reference/tool-router/postToolRouterSessionBySessionIdLink)
- [Discover tools](https://docs.composio.dev/reference/api-reference/tool-router/postToolRouterSessionBySessionIdSearch)
- [Execute an app tool](https://docs.composio.dev/reference/api-reference/tool-router/postToolRouterSessionBySessionIdExecute)

See [setup and offline validation](COMPOSIO.md). Live authorization and
provider acceptance are deliberately not claimed by the fake-server tests.
