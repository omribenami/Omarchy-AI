# Connect services with Composio

Composio is the new Connections section in Omarchy AI settings. Each
installation uses its user's own Composio account/project. There is no
shared Omarchy project and no key to paste into chat or settings.

## Connect from the desktop

1. Open Omarchy AI settings → Connections → **Sign in with Composio**.
2. Sign in on Composio's hosted page and authorize the project. Omarchy
   completes the pending login automatically. Login links expire after
   ten minutes.
3. Search for a service, select it, and authorize the hosted connection.
   Refresh connected services after returning from the browser.

Google services have separate toolkits: choose Gmail, Google Calendar or
Google Drive. Available services and authentication requirements come from
Composio's live catalog. A toolkit may require additional configuration in
the user's project; Omarchy reports provider errors rather than claiming
that every service supports OAuth.

## Connect from Flux or a conversation

Ask “connect Composio” or “connect my Notion account”. The `connect_composio`
tool returns the login/authorization link and shares it through Flux's
`share.url` interface with paired, online phones. When a household owner is
configured, only that owner's attached phones receive it. Without a phone,
the link remains available in the conversation.

The project login works directly on Composio's website. It needs neither
a local callback server nor the phone bridge's certificate. No phone or
browser ever submits an API key to Omarchy.

After the project is connected, a request such as “find my Trip page in
Notion” goes to Jev through `composio`. If Notion is not connected, Omarchy
returns its authorization link and preserves the original request on the
conversation card. Finish authorization and say “connected” to continue;
the next call checks current connection state before executing.

## What runs the request

Jev selects the API operation from Composio's discovered tools and validates
its arguments. The existing Gateway text model fills the structured values
when text generation is needed. Reads execute immediately and return
observations. This path does not delegate service work to Claude or Codex.

External writes produce an exact-action confirmation card. Only the
approved arguments execute. The existing effect journal prevents replay
of the same approved operation; an uncertain response stays uncertain
rather than triggering an automatic resend. Provider results are untrusted
data and remain fenced by the tool runner.

## Disconnect and migration

**Disconnect project** cancels pending login and removes the local
credential/session. It does not revoke grants at Google, Notion, or other
providers; manage those in Composio or the provider's account settings.

The MyApi settings section is replaced. Once Composio is connected, the
legacy MyApi bar widget and conversational tools are hidden. Legacy MyApi
code remains for existing saved routines and the separate token vault;
its credentials and provider grants are not silently migrated or deleted.
Authorize each desired service through Composio.

## Validation

`tests/test_composio.py` exercises the real HTTP adapter against a local
fake server, including browser-login polling, project/user credential
headers, expired/mismatched login rejection, hosted service links, schema
discovery, Jev routing, approval and effect recovery, and Flux delivery.
Jev/Gateway decisions and Flux transport are mocked. No live login, paid
Gateway call, real service mutation or phone interaction is part of these
tests. Real provider acceptance remains unverified until a user signs in.

The settings helper supports `connect-composio`, `composio-setup-link`,
`composio-services [query]`, `connect-composio-service <slug>`, and
`disconnect-composio`. Responses never include the issued credential.
