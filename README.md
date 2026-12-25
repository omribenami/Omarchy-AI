# Omarchy AI

Omarchy AI is a voice and text assistant for the [Omarchy](https://omarchy.org)
desktop on Hyprland. Ask it to move a window, inspect a failing service or watch a
build while you work. It runs as a systemd user service on your computer
and connects to remote models for conversation and tool decisions.

[![License: MIT](https://img.shields.io/badge/license-MIT-39ff88.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-39ff88.svg)](pyproject.toml)
[![Built for Omarchy](https://img.shields.io/badge/built%20for-Omarchy%20%2F%20Hyprland-39ff88.svg)](https://omarchy.org)
[![Status: pre-alpha](https://img.shields.io/badge/status-pre--alpha-39ff88.svg)](CHANGELOG.md)

[Get started](#getting-started) · [Demos](#gallery) · [Architecture](#architecture) · [Permissions](#permissions-and-privacy) · [Installation](#installation) · [Troubleshooting](#troubleshooting) · [Updates](#updates)

## Getting started

For desktop voice you need **x86-64 Omarchy**, PipeWire, Git, internet
access and a microphone. Wake-word detection runs locally. Model requests
can incur [usage charges](https://vercel.com/docs/ai-gateway/pricing).
Read [how your data is used](#permissions-and-privacy) before connecting
private accounts.

### 1. Install from source

Run these commands as your normal desktop user in a folder you plan to
keep. The service runs from the checkout. The installer may ask for sudo
to install missing Arch packages and restarts the Omarchy shell to load
the plugins.

```bash
git clone https://github.com/omribenami/Omarchy-AI.git
cd Omarchy-AI
bash install.sh
systemctl --user enable --now omarchy-ai.service
```

Prefer a packaged install? Use the [release installer](#fast-install-copy-and-paste)
or [OmaStore](#omastore). If your package repository offers
`omarchy pkg add omarchy-ai`, follow the [package setup](#omarchy-package)
for its separate activation steps ([package proposal](https://github.com/omacom/omarchy-pkgs/pull/1196)).

### 2. Set up voice with one key

1. Open [Vercel AI Gateway → API Keys](https://vercel.com/d?to=%2F%5Bteam%5D%2F%7E%2Fai-gateway%2Fapi-keys&title=AI+Gateway+API+Keys)
   and select **Create key**. Copy the key when it appears.
2. Open **Omarchy AI** on the right of the bar. Change **Conversation model**
   from **OpenAI Live** to **Gateway voice**.
3. Paste the **Vercel AI Gateway key** and select **Save & restart**.
   If your release has separate buttons, select **Save key**, then apply
   the pending changes.

Gateway voice uses the key for speech, replies and Jev, the model that
chooses desktop and browser actions. Direct OpenAI Live and Gemini Live
connections use their own provider keys. Jev still needs the Gateway key.

<details>
<summary>Set the key from a terminal instead</summary>

From the checkout or unpacked release, use a hidden prompt to keep the
key out of shell history. For a system package, omit `.venv/bin/`.

```bash
systemd-ask-password "Vercel AI Gateway key" | .venv/bin/omarchy-ai-settings set-vercel-gateway-api-key
.venv/bin/omarchy-ai-settings set provider omarchy
.venv/bin/omarchy-ai-settings restart
```

The settings helper stores the key in
`~/.config/omarchy-ai/vercel-ai-gateway-key` with owner-only permissions
(`0600`). Keep this file private.

</details>

### 3. Try a request

Say **omachy** (oh-MAH-chee), wait for the chime, then ask *“What time is
it?”* Say **bye** to end the conversation. Press **Super + backtick** to
start without the wake word.

For silent desktop chat, switch to **Gemini Live**, save a Google AI
Studio key and press **Super + Ctrl + backtick**. See the [mode table](#which-mode-should-i-use)
for phone and speaker support.

If you get no reply, run `systemctl --user is-active omarchy-ai.service`
and check the [first-run troubleshooting guide](docs/getting-started.md#10-when-the-first-run-fails).
An active service confirms that the daemon started. A reply also tests your
provider connection.

## What it does

| Try asking | How Omarchy AI handles it |
| --- | --- |
| “Move this terminal to workspace 4.” | Identifies the window, moves it through Hyprland and checks the workspace. |
| “What’s listening on port 8080?” | Runs a local inspection command and reads the output. |
| “Tell me when this build finishes.” | Sets a watch on the terminal so you can leave the conversation. |
| “What’s the latest stable Linux kernel?” | Looks up a public answer through the Gateway. Ask to see the release page to open it in Chromium. |
| “Fix the failing test in this project.” | Can start a supervised task, hand work to a configured coding agent and check the result. |
| “Cast my desktop to the projector.” | Finds an Android receiver and starts a WebRTC stream. |

## Gallery

**Desktop demo**

https://github.com/user-attachments/assets/ea736181-9cf3-423a-b7d5-91a895fe6589

**Desktop mirroring on Android TV**

<div align="center">
<img src="docs/media/tv-mirroring-1.jpg" alt="Omarchy desktop mirrored on a TV" width="420" />
<img src="docs/media/tv-mirroring-2.jpg" alt="Second view of an Android TV cast" width="420" />
</div>

## Architecture

The desktop hosts the conversation sessions, the phone bridge and the
tools. The diagram shows which modes each device can use and what
happens when the model requests an action.

```mermaid
flowchart TB
    accTitle: Omarchy AI conversation and tool routing
    accDescr: Desktop voice supports all three modes. Chat and room speakers use Gemini, while phone calls use Gemini or OpenAI. Tools share one dispatcher for direct actions, tasks and scheduled work.
    chat["Desktop chat<br/>or room speaker"]
    phone["Paired phone<br/>HTTPS bridge"]
    desktop["Desktop voice<br/>Wake word or shortcut"]
    gemini["Gemini Live<br/>Jev switchboard"]
    openai["OpenAI Live<br/>WebRTC"]
    gateway["Gateway voice<br/>Turn-based speech"]
    tools["omarchy-ai.service<br/>Shared tool dispatch"]
    direct["Direct actions<br/>Apps, browser, shell"]
    tasks["Task Runtime<br/>Workers and checks"]
    agenda["Agenda<br/>Schedules and watches"]
    reply["Tool result<br/>to the conversation"]
    outbox["Outbox<br/>Conversation or notification"]
    chat --> gemini
    phone --> gemini & openai
    desktop --> gemini & openai & gateway
    gemini & openai & gateway --> tools
    tools --> direct & tasks & agenda
    direct --> reply
    tasks & agenda --> outbox
    classDef core fill:#143744,stroke:#257689,color:#fff
    classDef work fill:#e0f2ed,stroke:#298071,color:#113b35
    classDef surface fill:#eff3fa,stroke:#7387a4,color:#172f4f
    class tools,reply,outbox core
    class direct,tasks,agenda work
    class desktop,chat,phone,gemini,openai,gateway surface
```

### How a request runs

1. **Start a conversation.** The [daemon](src/omarchy_ai/core/daemon.py)
   runs in your desktop session. A local [wake-word worker](src/omarchy_ai/voice/wake_process.py)
   listens for “omachy”. The keyboard shortcut skips wake detection.
   Quickshell provides settings, chat, status and approval controls.
2. **Choose an action.** The conversation model can answer directly or
   request tools. In Gemini sessions the [Jev switchboard](src/omarchy_ai/voice/switchboard.py)
   checks proposed calls against the request and can ask for clarification
   or choose a different tool. Jev also helps desktop and browser tools
   select controls.
3. **Run the tool.** The three modes share a [registry and dispatcher](src/omarchy_ai/execution/dispatch.py).
   For ordinary model calls, [InputGuard](src/omarchy_ai/execution/verified_input.py)
   checks approvals, the source of arguments, keyboard focus and duplicate
   actions. [ToolRunner](src/omarchy_ai/execution/runner.py) handles deadlines,
   cancellation and worker processes.
4. **Return the result.** Direct tools report to the conversation.
   Background jobs can finish after you hang up. The [outbox](src/omarchy_ai/core/outbox.py)
   routes results, questions and alerts to an active conversation,
   desktop notification or phone push.

### Which mode should I use?

| Conversation model | Desktop | Paired phone | Credentials |
| --- | --- | --- | --- |
| **Gateway voice** | Speech in turns | WebRTC to OpenAI | Gateway key for desktop voice, separate OpenAI key for phone calls |
| **OpenAI Live** | Realtime voice | WebRTC to OpenAI with session setup on the desktop | OpenAI key |
| **Gemini Live** | Realtime voice, typed chat and optional room speakers | Desktop bridges the call to Gemini | Google AI Studio key for direct Gemini access |

Keep the Gateway key configured in all three modes for Jev and Gateway tools
such as web search. **OpenAI Live** is the [default](src/omarchy_ai/config.py).
The quick start selects **Gateway voice** so you can try desktop voice with
one key. A Gemini reply model inside Gateway voice still uses the Gateway
voice path. For desktop text chat, select **Gemini Live** itself.

**Gemini audio and early actions.** During a Gemini voice session,
[early actions](src/omarchy_ai/voice/early.py) can send a second audio
stream to the Gateway for live transcription. This is enabled by default.
Selected commands can run before you finish speaking, using their own
checks outside the normal input guard. To disable the extra stream, set
`early_actions: false` in `~/.config/omarchy-ai/config.yaml` and restart
the service. Gemini voice also supports [fallback models](src/omarchy_ai/voice/fallback.py),
including a realtime model through the Gateway when its key is available.

### Direct actions and background work

A request can take several steps and stay in the conversation. For example,
“find the failing service and show me its logs” can use terminal tools from
start to finish. If a step fails, the assistant can retry or ask for help.
[Request ownership](docs/ADR-0006-request-ownership.md) explains when to
hand work to a specialist.

| Work | Implementation |
| --- | --- |
| Windows and apps | [Desktop tools](src/omarchy_ai/execution/desktop_jev.py) inspect Hyprland and application controls. [Screen interaction](src/omarchy_ai/execution/screen_jev.py) can locate visible controls in a screenshot and use a Wayland virtual pointer. |
| Terminals and files | The [workbench](src/omarchy_ai/execution/workbench.py) manages tmux sessions. The [terminal controller](src/omarchy_ai/execution/terminal_jev.py) reads pane text and sends menu keys. [File tools](src/omarchy_ai/execution/files.py) read and edit files within allowed roots. |
| Search and browsing | [Web search](src/omarchy_ai/execution/web_search.py) answers public questions. A separate [browser worker](src/omarchy_ai/execution/browser_process.py) drives Chromium for navigation, forms and page inspection. |
| Reminders and watches | The [agenda](src/omarchy_ai/core/agenda.py) tracks scheduled actions and conditions. A one-time camera watch ends across matching cameras after its first alert. Camera access requires a configured integration. |
| Engineering tasks | The [Task Runtime](src/omarchy_ai/runtime/service.py) records goals, assigns work, collects evidence and checks completion. It can use Codex or Claude Code when configured. The lighter `delegate` worker handles research and browser jobs. |

Use `omarchy-ai-task list` to see tasks and `omarchy-ai-task executors` to
inspect available workers. A task can finish with an unverified result.
Review the reported checks and any changed files before relying on it.
See [execution and verification](docs/ADR-0004-execution-lifecycle.md).

### Memory, skills and custom tools

- **[Memory](src/omarchy_ai/core/memory.py)** lets you confirm a standing
  preference for future conversations. Saved facts and procedures are
  retrieved on demand. Run `.venv/bin/omarchy-ai-settings memory-list`
  from the install directory to review records.
- **[Skills](src/omarchy_ai/core/skills.py)** are reusable procedures stored
  as `SKILL.md` files under `~/.config/omarchy-ai/skills/`. You can ask
  to save one, and the runtime can learn one from a verified task.
- **[Custom tools](src/omarchy_ai/execution/user_tools.py)** add executable
  actions to the registry. Run `omarchy-ai-tool format` to see the expected
  files. Review the code and requested access before approving installation.

### Optional devices and integrations

- **Phone.** The [phone bridge](src/omarchy_ai/phone/server.py) is off by
  default. It serves the paired page over HTTPS on TCP 8766. Phone
  mirroring sends a sequence of PNG frames over HTTPS. Voice calls use
  WebRTC. The desktop keeps the provider keys.
- **Android TV or projector.** [Casting](src/omarchy_ai/execution/actions/casting.py)
  uses ADB for device setup, a [WebSocket relay](src/omarchy_ai/display/signaling.py)
  on TCP 8765 for signaling and a separate `omarchy-ai-cast.service`
  for the [GStreamer sender](scripts/spike_cast_sender.py). Media travels
  directly to the [Android receiver](android-receiver/) over WebRTC.
  The signaling relay has no authentication. Keep it on a trusted network.
- **Room speakers.** An [ESPHome voice satellite](docs/voice-satellite.md)
  streams microphone audio to the desktop for wake detection. It requires
  Gemini mode and compatible hardware.
- **Connected services.** [Composio](docs/COMPOSIO.md) connects accounts
  such as Gmail, Calendar and Slack. Writes use confirmation cards.
  [Flux](docs/FLUX.md) can forward notifications to a paired Android phone. The optional
  [Forge integration](https://github.com/omribenami/forge/tree/main/integrations/omarchy#install)
  adds 3D design and assembly previews.

## Permissions and privacy

Omarchy AI runs with your desktop account’s access. Review which accounts,
directories and devices you connect.

- **Approvals depend on the operation.** The [approval policy](src/omarchy_ai/core/approvals.py)
  considers the action, argument sources and identity. Some actions run
  immediately. Others need confirmation or are blocked. The Task Runtime
  applies an additional [command risk check](src/omarchy_ai/runtime/permissions.py).
  High-risk task commands require a tap. Sudo Access is off by default.
- **Check worker permissions.** The [command sandbox](src/omarchy_ai/runtime/sandbox.py)
  uses bubblewrap when enabled and available. High-risk commands run
  outside it after approval. The [coding executors](src/omarchy_ai/runtime/executors/coding_agents.py)
  launch Codex with `--yolo` and Claude Code with
  `--dangerously-skip-permissions`. Those flags bypass the coding tools’
  own approval prompts. Use a workspace you trust.
- **Model inputs can include private content.** Depending on the request,
  providers may receive speech, text, screenshots, web pages, terminal
  output or file contents. Inspect logs and support bundles before sharing.
- **Local data persists.** Settings and provider keys live under
  `~/.config/omarchy-ai/`. Conversation history, task state and logs use
  `~/.local/state/omarchy-ai/`. [Task outputs](src/omarchy_ai/core/outputs.py)
  go under `~/.local/share/omarchy-ai/outputs/` and are subject to cleanup.
  Save a separate copy of files you want to keep. These paths follow XDG
  overrides.

## Installation

For the latest code, follow [Install from source](#1-install-from-source).
For a published version, choose one of the routes below. After installing,
[configure voice](#2-set-up-voice-with-one-key) and try a request.

### Fast install (copy and paste)

This Bash block selects the highest `vX.Y.Z` tag among the 100 most recent
[GitHub Releases](https://github.com/omribenami/Omarchy-AI/releases).
It checks the published SHA-256 checksum before extracting the archive.
This initial install checks only the checksum. The [built-in updater](#updates)
also supports signature verification.

```bash
(
set -euo pipefail
mkdir -p "$HOME/.local/share/omarchy-ai-releases"
cd "$HOME/.local/share/omarchy-ai-releases"
# Highest numbered vX.Y.Z GitHub Release (skips demo-media and non-version tags).
version="$(curl -fsSL "https://api.github.com/repos/omribenami/Omarchy-AI/releases?per_page=100" \
  | grep -o '"tag_name": *"v[0-9]*\.[0-9]*\.[0-9]*"' | grep -o '[0-9]*\.[0-9]*\.[0-9]*' \
  | sort -V | tail -1)"
[ -n "$version" ] || { echo "Could not find an Omarchy AI release" >&2; exit 1; }
echo "Installing Omarchy AI $version"
package="omarchy-ai-${version}-linux-x86_64.tar.gz"
base="https://github.com/omribenami/Omarchy-AI/releases/download/v${version}"
curl -fL "$base/$package" -o "$package"
curl -fL "$base/$package.sha256" -o "$package.sha256"
sha256sum -c "$package.sha256"
tar -xzf "$package"
cd "omarchy-ai-${version}-linux-x86_64"
bash install.sh
systemctl --user enable omarchy-ai.service
systemctl --user restart omarchy-ai.service
)
```

Keep the extracted folder under `~/.local/share/omarchy-ai-releases/`.
For a manual install, download the matching `.tar.gz` and `.sha256` assets
from the same release and follow the [archive steps](docs/getting-started.md#release-archive).

### OmaStore

Open **Omarchy AI** in [OmaStore](https://github.com/KitsuneSemCalda/OmaStore).
On first launch, [the launcher](bin/omarchy-ai) runs setup in the extracted
release, enables the user service and opens a conversation. Leave the
terminal open until setup finishes.

### Omarchy package

If the package is available in your repository, run
`omarchy pkg add omarchy-ai`. This route installs under `/opt/omarchy-ai`
and leaves the service disabled. Follow the [package instructions](docs/getting-started.md#omarchy-package)
to install the panel and shortcuts, save the key, run `omarchy-ai` once
to copy the wake model and enable the service.

### What the installer changes

[install.sh](install.sh) checks [native dependencies](docs/DEPENDENCIES.md)
and runs [setup](scripts/setup.sh). Setup creates a `.venv` with access to
the system GStreamer bindings, syncs the locked Python dependencies with
`uv` and installs the wake models, command launchers, desktop plugins,
terminal integration and shortcuts. It preserves existing settings and keys
in `~/.config/omarchy-ai/`. Let setup create the environment on a fresh clone.

If `npm` is available, setup also installs `agent-desktop` for in-app controls.
The installer writes the user service and its resource slice. The
`systemctl --user enable --now` step starts the service and enables it at
login. See [Troubleshooting](#troubleshooting) for service and log checks.

### Connect a device or account

- **Phone** — In **Connections**, enable phone access, apply the change
  and choose **Pair a phone**. The [pairing guide](docs/getting-started.md#7-pair-a-phone)
  covers LAN and Tailscale access over TCP 8766.
- **TV or projector** — Casting uses TCP 8765 for signaling. The Android
  build tools are only needed to build the receiver. CI releases include
  its source. To build manually, run `mise install` in `android-receiver/`,
  then `mise exec -- ./gradlew :app:assembleDebug`.
- **Connected accounts** — Add [Composio](docs/COMPOSIO.md) in **Connections**.
  To store a token for a custom tool, run `.venv/bin/omarchy-ai-vault set "example service"`
  and enter it at the prompt.

The installer leaves firewall rules alone. Limit network access to trusted
devices. For a desktop-only setup you can skip all three options.

### Uninstall

For a checkout, release archive or OmaStore install, run
`bash scripts/uninstall.sh` from the install directory. It stops and disables
the user service and removes the user unit, resource slice and terminal
hooks. Your settings, keys, plugins, shortcuts and project files remain.
See [complete removal instructions](docs/getting-started.md#11-uninstall)
for desktop cleanup and system package removal.

---

## Troubleshooting

| Symptom | Check |
| --- | --- |
| No wake chime | Try **Super + backtick**. If that works, check the microphone and the active wake models under **Voice**. |
| A conversation starts and immediately ends | Confirm that the selected mode has the right key. With only a Gateway key, use **Gateway voice** on the desktop. |
| The chat panel opens but cannot send | Select **Gemini Live** and configure its Google AI Studio key. |
| The phone pairs but calls fail | Check the phone column in the [mode table](#which-mode-should-i-use). Pairing and model access are separate. |
| A background task stops | Check `omarchy-ai-task list` and the approval panel. After repeated crashes, [safe mode](src/omarchy_ai/core/health.py) can suspend background work. |

Run these from the checkout or extracted release. The quick check skips
network requests. Omit `--quick` to include them.

```bash
.venv/bin/omarchy-ai-doctor --quick
systemctl --user status omarchy-ai.service
journalctl --user -u omarchy-ai.service -n 80 --no-pager
```

Use `omarchy-ai-doctor --trace` with a session, tool call or task ID to
follow one request. The [first-run guide](docs/getting-started.md#10-when-the-first-run-fails)
covers common errors and missing plugins.

## Updates

**Source checkout.** Update from the same folder you installed from.
The built-in updater leaves Git checkouts alone.

```bash
git pull --ff-only
bash install.sh
systemctl --user restart omarchy-ai.service
```

**Release install.** Ask “Check for updates” to see what is available,
then “Update yourself” to install. The [updater](src/omarchy_ai/core/updates.py)
checks the archive checksum and requires a valid signature when a signing
key is pinned. It prepares the new version alongside the current one,
switches the service and checks its health. If the new version fails those
checks, the updater attempts to restore the previous install.

Follow progress with `journalctl --user -u omarchy-ai-update.service -f`.
Android receiver updates run separately. See the [changelog](CHANGELOG.md)
for release notes.

## Development

Start with the [repository guide](AGENTS.md), the [architecture decisions](docs/)
and the [behavior evaluations](evals/README.md). The [CI workflow](.github/workflows/ci.yml)
runs on Python 3.12 and 3.13. To run the checks locally, use a development
checkout and select one of those versions.

```bash
export UV_PYTHON=3.13
uv lock --check
uv sync --frozen --group dev
uv run --frozen ruff check
uv run --frozen ruff format --check
uv run --frozen mypy
CI=1 uv run --frozen pytest -q
node --test tests/phone_text.test.cjs
```

`CI=1` skips live services and hardware. The suite includes
[dispatch parity](tests/test_parity.py), [request ownership](tests/test_request_ownership.py)
and [crash recovery](tests/chaos/) tests. To apply QML edits to the live
shell, run `bash scripts/install-plugins.sh` from the checkout.

<details>
<summary>Build and publish a release</summary>

The [release workflow](.github/workflows/release.yml) publishes version
tags. Bump `version` in `pyproject.toml`, run `uv lock` and add the matching
version section and **Highlights** to `CHANGELOG.md` in the same change.
After merging to `main`, tag that commit with the matching `vX.Y.Z` and
push the tag.

CI builds the archive with `bash scripts/build-install-package.sh --skip-android`,
checks the checksum, signs with minisign when configured and adds a build
attestation. The receiver APK uses the building machine’s debug keystore,
so CI ships the receiver source and leaves the APK build to the installing
machine.

Keep the private signing key outside the checkout. The workflow uses the
`MINISIGN_SECRET_KEY` repository secret and checks it against the public
keys in [release-keys.pub](src/omarchy_ai/core/release-keys.pub). To rotate
keys, publish the new public key in a release signed by the old key before
switching the secret.

For a local build, start from a clean checkout and run
`bash scripts/build-install-package.sh`. The archive and checksum go in
`dist/`. Sign the archive with the matching release key before publishing.
Run `.venv/bin/python scripts/publish-github-release.py` to inspect the plan.
Adding `--publish` uploads the assets and can replace existing ones.

</details>

## License

[MIT](LICENSE)
