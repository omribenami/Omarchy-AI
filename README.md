# Omarchy AI

Control your [Omarchy](https://omarchy.org) desktop by voice or text.
Move a window, find out why a service failed, or ask for a test run and
keep working until the assistant reports back. You can also pair a phone
to see the desktop and control it from another room.

[![License: MIT](https://img.shields.io/badge/license-MIT-39ff88.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-39ff88.svg)](pyproject.toml)
[![Built for Omarchy](https://img.shields.io/badge/built%20for-Omarchy%20%2F%20Hyprland-39ff88.svg)](https://omarchy.org)
[![Status: pre-alpha](https://img.shields.io/badge/status-pre--alpha-39ff88.svg)](CHANGELOG.md)

[Get started](#getting-started) · [Demos](#gallery) · [Installation options](#installation) · [How it works](#how-it-works) · [Updates](#updates)

## Getting started

Use an **x86-64 Omarchy desktop** with Hyprland, PipeWire, Git and
internet access. Wake-word detection runs locally. Conversations and some tool
decisions use remote models, which can incur [usage charges](https://vercel.com/docs/ai-gateway/pricing).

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
start without the wake word or **Super + Ctrl + backtick** to type silently.

If you get no reply, run `systemctl --user is-active omarchy-ai.service`
and check the [first-run troubleshooting guide](docs/getting-started.md#10-when-the-first-run-fails).
An active service confirms that the daemon started. A reply also tests your
provider connection.

## What it does

**Omarchy AI** is an agentic assistant that runs as a systemd user service.
It can act directly in your session or run longer jobs in its own terminals.
The Task Runtime records the steps and checks results against evidence
such as command output and test results.

| Try asking | What happens |
| --- | --- |
| “Move this terminal to workspace 4.” | Targets the window and checks where it landed. |
| “What’s listening on port 8080?” | Inspects local processes and reports what it finds. |
| “When the build finishes, tell me whether it passed.” | Watches the terminal and reports back after the conversation ends. |
| “What’s the latest stable Linux kernel?” | Searches the web through the Gateway. Ask to see the page to open it in the browser. |
| “Run this project’s tests and fix the failure.” | Can hand coding work to Codex or Claude Code and run checks locally. |
| “Cast my desktop to the projector.” | Finds a paired Android receiver and streams the desktop and audio. |

Review approval requests for sensitive actions such as installs, deletes
and pushes. Root actions require a click. Read about [approvals and
untrusted content](#11-approvals-untrusted-content-and-memory) and
[known gaps](#known-gaps) before granting access to your accounts.

The optional [Forge integration](https://github.com/omribenami/forge/tree/main/integrations/omarchy#install)
adds 3D design and fit checks. You can inspect an assembly in Playground,
request a revision and send the STL to a paired phone through Flux.

<div align="center">

https://github.com/user-attachments/assets/ea736181-9cf3-423a-b7d5-91a895fe6589

</div>

## Gallery

**Phone session** — Mirror the screen to your phone and operate the PC by talking to Omarchy.

<div align="center">

https://github.com/user-attachments/assets/7abed3fa-ed55-4835-b77a-4d0a1ab85f1f

</div>

**Phone bridge** — Talk from a paired phone to Omarchy while mirroring the PC to Android TVs in your network.

<div align="center">

https://github.com/user-attachments/assets/6d20a7b9-3806-4248-be12-83bdddf63f66

</div>

**TV screen mirroring** — WebRTC cast to a paired Android TV / projector.

<div align="center">
<img src="docs/media/tv-mirroring-1.jpg" alt="TV screen mirroring 1" width="420" />
<img src="docs/media/tv-mirroring-2.jpg" alt="TV screen mirroring 2" width="420" />
</div>

---

## Installation

For the latest code, follow [Install from source](#1-install-from-source).
For a published version, choose one of the routes below. After installing,
[configure voice](#2-set-up-voice-with-one-key) and try a request.

### Fast install (copy and paste)

Run this Bash block on Omarchy to download the highest numbered
`vX.Y.Z` archive from [GitHub Releases](https://github.com/omribenami/Omarchy-AI/releases).
It checks the published SHA-256 checksum before extracting the archive.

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
login. Check its health and recent logs from the install directory.

```bash
.venv/bin/omarchy-ai-doctor --quick
journalctl --user -u omarchy-ai.service -n 80 --no-pager
```

### Optional devices and services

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

## How it works

**Jev routes Gemini Live requests.** During speech, the assistant can
act on clear instructions as they arrive. When you pause, a fast check
looks for simple commands. For more involved requests, Gemini proposes
tool calls and Jev checks whether each one matches your request.

```mermaid
flowchart TB
    subgraph Ears["Ears (local, always on)"]
        W[openWakeWord<br/>desktop + TV mic]
    end
    subgraph Pass1["Pass 1: fast (Jev, ~0.4s after you stop)"]
        F[Instant command?<br/>run + verify now]
        RT[Route: instant · desktop · web · whole task<br/>terminal · files · info · conversation]
    end
    subgraph Voice["Payload (live model)"]
        L[Gemini Live]
        G[Echo gate + stuck-turn guard]
    end
    subgraph Pass2["Pass 2: accurate (Jev switchboard, every call, ~0.3s)"]
        SB{Final decision}
    end
    subgraph Exec["Executors"]
        T[~90 typed tools · Jev tool catalog<br/>Omarchy commands · your own tools]
        K[Own terminals · your terminals<br/>verified input · readable logs]
        D[desktop_task<br/>Jev observe → act → verify]
        B[browser_task<br/>Jev DOM decisions]
        R[Task Runtime<br/>Jev route · direct · certify<br/>System agent · Claude Code · Codex]
        A[Schedules · watches<br/>Jev heartbeat judge]
    end
    subgraph Surfaces
        U[Watch Dogs HUD · bar panels · phone page · TV]
    end
    W --> F & L
    G --> L
    F --> RT
    RT -. hint .-> SB
    L -- tool call --> SB
    SB -- execute --> T & K & B
    SB -- "reroute: desktop goal" --> D
    SB -- "reroute: multi-step job" --> R
    SB -- "reject / ask: back with the reason" --> L
    L -- schedule_task --> SB
    SB --> A
    A -- wakes the assistant --> L
    R --> K
    T & K --> U
```

- **Pass 1, fast.** As soon as you stop talking, one Jev call reads your
  words. A clear simple command (switch workspace, move a window, volume,
  play/pause, fullscreen) runs at once and is verified, typically in about
  0.4s. The same call classifies the request into a route, which pass 2
  uses as a hint.
- **The conversation model** generates replies and proposes tool calls.
  Slow tools can run in the background while you keep talking. OpenAI
  Live and Gateway voice each use their own dispatch logic.
- **Pass 2, tool review.** Before a call runs, Jev
  judges it against your latest words, the earlier turns, the pass-1 route
  and the calls already made. Code then applies a fixed policy: **execute**
  it; **send it back** with the reason when the target or values are wrong
  ("switch to 4" called as workspace 5), so the model corrects itself;
  **ask** you when the request is ambiguous; or **reroute** it, handing a
  native desktop goal to the Jev desktop loop and a multi-step job to the
  Task Runtime, with your own words as the goal. Reads start while Jev
  decides, so they cost nothing extra; state-changing calls wait about
  0.3s. If Jev is unreachable, calls run as before and the log says so. See
  [ADR-0003](docs/ADR-0003-jev-switchboard.md).
- **Jev answers typed questions, not prose.** [Typesafe AI's
  Jev](https://github.com/browser-use/jev-ultrafast) is a small evaluation
  model that returns probabilities over closed choices ("which route?",
  "does this call match the request?", "did the build finish?", "is this
  task done?"). The same model drives the desktop loop, the browser, the
  heartbeat and the Task Runtime.
- **Code owns time, commands and permissions.** When a job is due, what
  exactly runs, and what needs approval are decided by code, never by a
  model. Every shell command in the Task Runtime is risk-classified (LOW,
  NORMAL, ELEVATED, HIGH, BLOCKED) before it runs.
- **Claims are not evidence.** Keyboard input reports "sent, not verified";
  results are read back from terminal logs, window state or the page; the
  Task Runtime certifies only from commands, exit codes, diffs and tests the
  harness collected itself.

The conversation loop, tool registry, wake-word pipeline, Task Runtime,
casting stack and desktop UI are this project's own code, not Open
Interpreter or another agent framework.

Release-by-release changes are in [`CHANGELOG.md`](CHANGELOG.md); the
assistant reads it aloud when you ask "what's new?".

### Source layout

```
src/omarchy_ai/
  core/       daemon loop (listen → wake → converse), history and preference
              memory, Jev client, agenda/heartbeat and schedules, skills,
              updates, GitHub issue reporting
  voice/      wake word, OpenAI Live (aiortc), Gemini Live (echo gate,
              stuck-turn guard, missions), Gateway voice provider, the Jev
              switchboard (fast pass + per-call review), echo
              cancellation, TV microphone, HUD/status IPC
  runtime/    Task Runtime: task records, Jev control, permissions, shell,
              executors (system agent, direct tools, Claude Code, Codex)
  execution/  desktop actions and tool schemas, verified input, terminal
              logs, assistant terminals (workbench), co-pilot operator, Jev
              desktop and browser workers, files, vision, OS knowledge
  display/    mDNS discovery, device registry, casting session, signaling,
              TV picker and task/routine/approval HUD IPC
  phone/      HTTPS phone bridge, Gemini phone bridge, audio to TV,
              phone presence (keep awake while a phone is connected)
  composio/   Composio client and service connections
  knowledge/  packaged Omarchy expert guide, capability registry, Arch notes
  cli/        omarchy-ai-settings, omarchy-ai-task, omarchy-ai-doctor
              (health checks), omarchy-ai-tool (tools the assistant writes
              for itself); omarchy-ai-vault is core/vault.py
android-receiver/  Kotlin/Compose Android TV receiver app
quickshell/        Quickshell/QML plugins: watchdog HUD, task/routine HUDs and
                   approval envelope, text chat, window labels, settings,
                   TV picker, quota alert
systemd/           omarchy-ai.service template and omarchyai.slice
docs/              getting-started, ADR-0001 (architecture),
                   ADR-0002 (Task Runtime), ADR-0003 (Jev switchboard),
                   JEV-DESKTOP, gemini-live, DEPENDENCIES, media
scripts/           install/build/publish, probes and the original spikes
```

- **Python**, managed with [`uv`](https://astral.sh/uv), on the system
  Python with `--system-site-packages` (for `python-gobject`/GStreamer).
- **Quickshell/QML** for every on-screen piece, as Omarchy user plugins (see
  [`quickshell/README.md`](quickshell/README.md)).
- **`aiortc`** for WebRTC, **`pywayland`** with `wlr-screencopy-unstable-v1`
  for screen capture (the portal ScreenCast path wedged on this hardware),
  **Kotlin + Jetpack Compose** with `stream-webrtc-android` for the TV app.

Every choice, including the dead ends, is in
[`docs/ADR-0001-architecture.md`](docs/ADR-0001-architecture.md).

---

## Capabilities in depth

### 1. Whole jobs: the Task Runtime

Anything that needs investigation, several tools or a code change goes to a
persistent background runtime ([ADR-0002](docs/ADR-0002-task-runtime.md)),
started by `start_task`, by the Jev switchboard rerouting a multi-step
request, or automatically when the assistant keeps failing at something.

- **Plans, then routes.** A worker model writes the objective and acceptance
  criteria; Jev routes each step to an executor and then decides what
  happens next: continue, retry, change executor, spawn a subagent, run
  tests, request review, roll back, ask you, fail or certify.
- **Executors.** The **System agent** runs and combines the Linux tools
  installed here: it searches your PATH and man-page index for a tool that
  fits, reads `--help`/`man` for the exact installed version instead of
  guessing flags, launches apps, uses the desktop loop and vision. **Direct
  tools** handle simple desktop goals without an agent loop. **Claude Code**
  and **Codex** take code changes (used only when installed and logged in);
  **test** and **review** agents verify, and a review always goes to an
  agent that did not write the change.
- **Worker models that pick themselves.** Workers run on Claude Code first,
  then Codex, then the Gateway API. The API worker model is chosen from the
  live Gateway catalog by a qualification exam, so it keeps working as
  models are retired and doesn't pay for a big model a task doesn't need.
- **Certified from evidence.** Done means fresh command output after the
  last change, validated tests run after it, and no failed test or review.
  Executor claims are marked untrusted; Jev never sees a raw transcript.
- **Permissions.** Every command is risk-classified before it runs: LOW and
  NORMAL run; ELEVATED (installs, config, pushes, service restarts) waits
  for your OK; HIGH (root, credential access, deleting significant data)
  needs a real click; BLOCKED (disk erase, `rm -rf ~`, reverse shells) is
  refused. Code changes get a git checkpoint so they can be rolled back.
- **Sandboxed commands.** Below HIGH, commands and the assistant's own
  tools run in a [bubblewrap](https://github.com/containers/bubblewrap)
  sandbox (`runtime/sandbox.py`): the system read-only, writes only to the
  task's workspace, `/tmp`, caches and the paths the command names (plus
  approved config paths at ELEVATED); `~/.ssh`, `~/.gnupg`, keyrings,
  browser profiles and the assistant's own keys hidden; desktop sockets
  (Wayland, Hyprland, PipeWire, a filtered D-Bus) only for the programs
  that need them. HIGH commands run unsandboxed after your tap. Setting:
  `sandbox_commands: false` in `~/.config/omarchy-ai/config.yaml` turns it
  off (default on); without `bwrap` commands run unsandboxed and a warning
  is logged.
- **Approvals you can't miss.** A task waiting for you wakes the assistant
  to say which task, what exactly it wants to run and why that needs
  approval. Ask what it changes and it reads you the pending diff, commits
  and files. Answer by voice, with the desktop notification's buttons, from
  the floating envelope HUD, from your paired phone with an approval PIN, or
  with `omarchy-ai-task approve`. An approved command runs exactly as
  approved.
- **One job, one task.** Asking again, or another failure streak, joins the
  task already doing that job instead of starting a second one; it tells
  you what it is doing and can correct it with new guidance or cancel it.
- **Persistent.** Tasks are saved after every change, survive restarts, and
  are announced when they finish, need approval or have a question, even if
  you hung up. Ask "which model is working on it?" any time. Follow them from
  a terminal with `omarchy-ai-task`.
- **Lighter background helpers.** A web search or a single job on a website
  can go to a background worker instead (`delegate`): the assistant keeps
  talking with you while it runs. Up to three run at once, one at a time
  on the browser; ask about one, give it a new brief or cancel it the same
  way as a task. Each reports its result once, and what it read from the
  web is treated as untrusted content. File jobs still go to the Task
  Runtime.

### 2. Working alongside you: terminals, machines and coding agents

- **Its own terminals.** Installs, commands and long jobs run in the
  assistant's own tmux terminals (`terminal_task`), never in your windows
  or under your keyboard focus. It reuses an idle one instead of opening a
  window per command, waits for a command to finish before reading its
  output, and answers sudo prompts from GNOME Keyring through a stdin-fed
  buffer (never in a command line).
- **Co-pilot mode.** While you're away its work is on your screen; while
  you're working it carries on in the background and hands it over when you
  stop for about 30 seconds. "Show me" or "in the background" overrides it.
- **Your terminals, understood.** Terminals it opens are recorded with
  `script(1)`, and every interactive Bash/Zsh terminal writes a compact
  command, cwd and exit-status log, so it reads what really happened in a
  terminal you opened yourself. Windows are addressed by address, never a
  same-titled neighbour, and logs survive restarts and updates.
- **Verified input.** `type_text`/`press_key` only go to a window whose
  focus was just verified; the result says "sent", not "worked", and the
  output is read back. Multi-line text is pasted as one block.
- **Other machines.** In an ssh session it works on that machine through its
  terminal, labels each terminal with the machine it is on, and never types
  `exit`/`logout` on its own.
- **Coding-agent relay.** Prompts for Claude Code, Codex, aider and other
  terminal agents are delivered verbatim, submitted, and checked; a watch
  can tell you when the agent is waiting for your approval.
- **Files.** `list_files`, `read_file`, `write_file` and exact-replacement
  `edit_file` in your home directory and `/tmp` (more with
  `file_access_roots`); "the Docker folder" finds `docker`; config is copied
  from the real text, never invented from a screenshot.
- Arch-aware: `pacman`/`yay`, never `apt`/`dnf`/`brew`.

### 3. The web: a real, signed-in browser

- **Public questions.** `web_search` requests a short answer through the
  AI Gateway. For navigation, forms and pages you want to see, use the
  browser. Its worker runs in a separate process to keep voice responsive.
- **Jev browser agent.** `browser_task` drives the assistant's own dedicated
  Chromium over DevTools with
  [`browser-use/jev-ultrafast`](https://github.com/browser-use/jev-ultrafast):
  every DOM decision is a `typesafe-ai/jev` call with screenshots off, and
  success is reported only after an independent Jev check confirms the page
  shows the goal done. It runs without your focus, stops at 20 actions or 45
  seconds, and caps a control clicked over and over.
- **By hand, too.** `browser_control` lists, switches, opens and closes
  tabs, goes back/forward, scrolls to text and clicks or types one step at a
  time; `show_browser` brings it to your screen.
- **Explains failures.** `inspect_browser` reads the task tab without
  touching it (signed in or not, dialogs, error banners, disabled buttons)
  and names the likely cause.
- **Signs in with you.** It clicks "Continue with Google"-style provider
  buttons and picks an account the provider already offers; passwords, 2FA
  codes and CAPTCHAs are always left to you in its browser.
- **GitHub.** `report_issue` files issues on any repository (Omarchy itself,
  this assistant, or any other) with your GitHub login, reading the title
  back first. `github_upload_attachment` uploads a video or image through
  the signed-in browser and returns a `user-attachments` URL, the only kind
  of video a GitHub README will play.

### 4. The desktop

For native applications, the assistant can use the accessibility tree.
When controls are unavailable there, it can locate a button in a screenshot,
zoom in and click or scroll with a Wayland virtual pointer. In its own
terminals, it reads the tmux pane and can navigate menus with a limited
set of keys. These actions can send screen content or terminal text to Jev.

- Volume/mute, mic mute, brightness, night light, Bluetooth, battery, media
  playback, screenshots, screen recording, lock (and unlock from a paired
  phone).
- Workspaces, window listing/focus/fullscreen/close, and
  `move_window_to_workspace` in one verified step. Targeting is
  workspace-aware ("the terminal" is the one on your current workspace), and
  terminals can be named by what runs in them ("the Claude terminal").
  Floating name-label badges appear over candidate windows when it isn't
  sure which one you mean.
- `desktop_task`: a Jev observe → act → verify loop for native goals
  (workspaces, focus, volume, brightness, themes, bar panels), backed by
  `search_os_knowledge` over the packaged Omarchy expert guide, capability
  registry and Arch notes. See [research and measured limits](docs/JEV-DESKTOP.md).
- `list_commands`/`execute_command` reach all ~230 Omarchy keybinding
  commands, ranked by meaning in any language; `run_omarchy_command` runs a
  scoped allowlist of the `omarchy` CLI (themes, toggles, bar, capture,
  reminders) and refuses package installs, updates and reboots.
- The top bar: `list_bar_icons`/`open_bar_panel` open the real panel by its
  plugin ID.
- Reminders through Omarchy's own popups; launchers for terminal, browser,
  files and editor.
- `describe_screen`: a screenshot and a vision call, only as a fallback; on a
  terminal it is pointed to the terminal's text instead.

### 5. Background work: schedules, watches and promises

- `schedule_task`: one-off or recurring reminders (times, intervals, cron),
  watches, scheduled desktop goals, background commands, and "assistant"
  jobs that need the assistant's reasoning later. They run on a heartbeat between
  conversations.
- **If the computer was asleep** at a job's time, its catch-up policy,
  chosen when it is scheduled and read back to you, decides: `skip`
  (reported as missed; the default for anything that changes something) or
  `run_once_late` (done once, said to be late; the default for reminders
  and reads). Missed runs are never all replayed.
- **Event triggers** (`schedule_task` with `on`) start a reminder, action or
  command when a file changes, a new email matches a Gmail search, a
  process exits, a device comes online (ping or a check command) or a
  calendar event is about to start. Each event fires once, bursts are
  debounced, and optional quiet hours hold or drop events.
- **Watches** follow one of your terminals, one of the assistant's, a file or a
  command. Jev judges when your condition is true ("the build finished",
  "Claude is waiting for my approval", "tests failed") and quotes the real
  output line as evidence.
- **Promises are kept.** "Tell me when it's done, then start the container"
  is backed by a real watch with the next step attached. When it fires the
  assistant wakes up and tells you; if you're away, it catches you up next
  time. `show_routines_hud` lists everything scheduled.
- **Missions.** `run_mission` performs a scripted file of steps in order,
  narrating each step while its action runs, keeping to the workspace the
  script names, verifying each step, and stopping to ask instead of
  improvising.

### 6. It extends itself

- **A tool catalog it can grow.** The live model is given about 20 core
  tools plus `use_tool`; the rest (and anything added later) live in a
  catalog where Jev picks the right one in a fraction of a second, and any
  missing arguments are filled from your words.
- **Tools it writes for itself.** When a background task solves something
  with a procedure the assistant had no tool for, it packages it as a tool
  (a folder with `tool.json`, `run` and `test`, checked and staged with
  `omarchy-ai-tool`). Nothing is installed without your approval; approval
  pins every file's hash, and the new tool is usable in the same
  conversation. A tool runs sandboxed with the token vault and the
  network; its `tool.json` can ask for more with
  `"sandbox": {"needs": ["assistant_keys", "desktop"]}`, cut the network
  with `"network": false` in the same object, or opt out with
  `"sandbox": false` (all part of what you approve).
- **Skills.** A procedure that worked is saved as a named skill (`SKILL.md`
  under `~/.config/omarchy-ai/skills/`) and rewritten when it turns out
  wrong; Jev suggests the matching skill, or none.
- **Memory.** Recent conversations are folded into the next session, and
  standing rules ("always type terminal commands in English") are kept
  once you say yes to saving them (see
  [Approvals, untrusted content and memory](#11-approvals-untrusted-content-and-memory)).

### 7. Voice and conversation

- **Wake word, shortcut or text.** A local `openWakeWord` worker listens
  for “omachy”. Put additional `.onnx` models in
  `~/.config/omarchy-ai/wake_models/` and select them in Settings.
- **Conversation modes.** Choose Gateway voice for turn-based speech or
  use a direct connection to OpenAI Live or Gemini Live.
- **Early actions on Gemini Live.** By default a second recognizer
  transcribes live microphone audio through the AI Gateway. This lets
  a clear command such as “switch to workspace four” run while you
  continue speaking. Set `early_actions: false` in
  `~/.config/omarchy-ai/config.yaml` and restart the service to disable
  that extra stream.
- **Jev switchboard** ([ADR-0003](docs/ADR-0003-jev-switchboard.md)).
  Jev reviews Gemini tool calls, flags ambiguous requests and can route
  work to desktop tools or the Task Runtime.
- **Natural talking.** Private PipeWire echo cancellation, so its own voice
  can't cut it off (you still can); a stuck-turn guard answers within about
  two seconds even with a TV on; slow tools run in the background so you can
  always keep talking; quick actions just say "done"; it ends on "bye" in
  any language. It double-checks what it heard when speech recognition
  garbles Hebrew into another language.
- **Acknowledged at once, answered once.** A request that will take a while
  (a task, a browser action, a connected service, anything expected to take more
  than 5 s) is acknowledged within about a second and a half, unless it
  already said something for it: in your own words when a standing rule
  quotes them (for example "acknowledge with an assertive 'Right away!'",
  rendered once in your voice's language), otherwise "On it, one moment."
  One acknowledgement per request. A background result it has not spoken a
  few seconds after it came back is told to you once.
- **Same rules everywhere** (`execution/dispatch.py`). Desktop voice, the
  typed chat, the phone (voice or text, Gemini or OpenAI), the speaker and
  the turn-based Gateway mode offer the same tools, including the ones you
  added, and run every call through the same checks: approvals, untrusted
  content, verified keyboard focus, one action per request.
  `tests/test_parity.py` lists the few differences that are on purpose.
- **One place for everything it tells you** (`core/outbox.py`). Results,
  questions, approvals and alerts go to the surface you are on: said in an
  open conversation (desktop, phone call, typed chat, speaker) and nowhere
  else; a phone push when you are away from the desk or on the phone page;
  a desktop notification when you are at it. Urgent ones reach both the
  desktop and the phone. Each result is delivered once, even across a
  restart (`STATE_DIR/outbox.json`), and stays in the inbox until a
  conversation has told you.
- **Files it makes for you** (`core/outputs.py`). Reports, screenshots and
  CSVs a task produces go to `$XDG_DATA_HOME/omarchy-ai/outputs/<task_id>/`
  (normally `~/.local/share/omarchy-ai/outputs/`), are listed in the task
  record, and are handed over once when the task ends: into the chat it
  started in (a known type up to 20 MB as an attachment, anything else as
  a link to its desktop path), opened or shown in the file manager when
  you are at the desk, and named in a sentence by voice, never read out.
  The heartbeat removes them after 14 days, oldest first past 1 GB.
- **Escalation.** When something keeps failing, or it tells you it can't,
  the job goes to the Task Runtime with your words and everything that
  failed, instead of being dropped.
- **Dropped connections.** When a Gemini Live session closes for a
  transient reason (a 1011 internal error, a broken connection), it
  reconnects once to the same model. In typed chat the unanswered line is
  sent again, unless a tool call for it had already started; by voice it
  says the connection dropped and asks you to repeat. If that reconnect
  fails too, voice moves to the next model and the message names the
  reason. Quota and auth errors do not reconnect.
- **Long conversations.** Each conversation keeps a rolling summary
  (`core/summarize.py`): what you asked for, what was decided, what is still
  open, the people, files, windows and devices involved, and anything
  waiting for your approval, read from the task records each time. It is
  refreshed in the background by the Gateway text model, or by rules when
  the Gateway is unavailable. A new, reopened or reconnected session gets
  the instructions, your saved memory, the summary, then the last turns
  verbatim, so a long talk stays answerable and costs fewer tokens. Text
  from emails, pages and files stays fenced as untrusted inside it.
- **Prompt v2 (opt-in).** `prompt_version: v2` in
  `~/.config/omarchy-ai/config.yaml` (or `OMARCHY_PROMPT_VERSION=v2` in the
  service environment) uses a shorter system prompt
  (`voice/prompt_v2.py`): about 6% fewer tokens per voice session, the same
  tool routing in probes, and it asks before saving a rule. The default,
  `legacy`, is unchanged. [`evals/README.md`](evals/README.md) compares the
  two.

### 8. Phone, mirroring and TV: the server on your computer

Omarchy AI runs its own small servers on the computer, so a phone or a TV
never needs a cloud relay or your API keys.

```mermaid
flowchart LR
    P[Phone browser<br/>paired page] -- "HTTPS :8766<br/>voice · text · tools · screen" --> S[Phone bridge server<br/>on the computer]
    S -- OpenAI: SDP relay + tool calls --> O[OpenAI Live]
    S -- Gemini: audio bridged server-side --> GL[Gemini Live]
    S -- desktop actions --> D[Desktop tools]
    S -- "assistant voice (Audio: TV)" --> C
    C[Cast sender<br/>omarchy-ai-cast.service] -- "WebRTC video + audio" --> TV[Android TV / projector<br/>receiver app]
    C <-- "signaling :8765" --> G[Signaling relay] <--> TV
```

**Phone bridge server** (HTTPS, port 8766, LAN and Tailscale)
- **Talk or type from the phone.** The phone opens a page served by the
  computer. With OpenAI, the server relays the phone's WebRTC offer with the
  key it holds and runs the model's tool calls on the desktop. With Gemini,
  it bridges the phone's audio to Gemini Live itself (up to two phones at
  once), so no key or tool authority ever reaches the phone. **Text** mode
  types instead of talking.
- **Mirror the screen to the phone.** **Mirror** streams the live desktop
  over the same authenticated connection, edge to edge, while you keep
  talking. While a phone is connected the computer won't idle-lock or blank
  its screen, and a locked screen can be unlocked from the paired phone only
  (by voice there, or the **Unlock** button) with the saved password; the
  room microphone can't unlock it.
- **Send the voice to the TV.** While casting, **Audio: phone → TV** sends
  the assistant's speech into the cast's audio; it falls back to the phone
  when mirroring ends.
- **Pairing is the access gate.** A QR code from the settings panel carries
  a single-use 5-minute token; every page, stream and API call without the
  resulting session cookie gets a 403. Pairings can be revoked all at once.
  Self-signed certificates cover the LAN IP and, with Tailscale, the tailnet
  address and name.
- The page is a full-screen state field readable across the room (red: it
  can't hear you).

**With Flux** ([bjarneo/flux](https://github.com/bjarneo/flux))
- Omarchy AI's notifications reach the phone paired in Flux, and tasks and
  `sudo` can be approved with the phone's fingerprint through Flux's approval
  key (`sudo flux-cli approve setup`). Setup, the optional lock-screen unlock,
  and the status of an Omarchy AI build of the Flux Android app:
  [docs/FLUX.md](docs/FLUX.md).

**TV / projector mirroring**
- `omarchy-ai-cast.service` captures the screen with `wlr-screencopy`,
  encodes `openh264enc` video and Opus system audio, and sends them over
  WebRTC; a signaling relay (`omarchy-ai-signaling.service`, port 8765)
  introduces the two. Casting runs independently of conversations and
  restarts, with bounded retries.
- mDNS discovery of Android TVs, a "which TV?" picker you answer by voice or
  click, and guided ADB pairing and receiver install
  (`install_receiver_on_tv`) for a TV never set up before.
- A Kotlin/Compose receiver app (`android-receiver/`) that auto-connects and
  shows the Omarchy wallpaper while idle.
- **Talk to the TV.** While casting, a USB or headset microphone on the TV
  can wake the assistant and carry the conversation, and its voice plays on
  the TV.

### 9. On screen

- **Watchdog HUD.** A live feed of tool calls with a reactive
  ASCII/braille visualizer, one colour per state (connecting, listening,
  thinking, speaking); successes tint green, failures red. Driven by the
  daemon's lifecycle, not by the model.
- **Task and routine HUDs** list current tasks and scheduled routines.
- **Approval envelope.** Whenever a task waits for your approval, an
  envelope floats at the top right; click it for the command, its risk and
  Approve / Deny.
- **Chat HUD** for typed conversations; **window labels** for "which
  window?"; the **TV picker** while casting.
- **Out-of-credit alerts.** When OpenAI, Gemini or Vercel AI Gateway runs out
  of credit or quota: red dollar signs over every screen, a notification
  linking to billing, and a spoken warning (a pre-recorded clip in its own
  voice when the voice provider itself is out). Try it with
  `.venv/bin/omarchy-ai-settings test-quota-alert openai`.
- **Settings panel** in the bar for provider and keys (OpenAI, Gemini, Jev /
  Vercel AI Gateway), wake word and sensitivity, voice, HUD mode, Sudo
  Access, phone pairing and Composio connections, with a live-status dot. It refuses to
  restart the assistant mid-conversation.

### 10. Your services, updates and issues

- **Composio.** Sign in with your own Composio project from the settings
  panel and authorize Gmail, Calendar, Drive, Notion, Slack and the other
  services you want ([docs/COMPOSIO.md](docs/COMPOSIO.md)). It prefers a
  real API call over a browser and a screenshot. Reads run directly; sends,
  creates, updates and deletes wait on a confirm card for the exact
  operation (see [Approvals](#11-approvals-untrusted-content-and-memory)).
- **Token vault.** API keys and tokens your own tools and task commands use
  live in GNOME Keyring: store one with `omarchy-ai-vault set NAME` (the
  value is read without echo, never from the command line), and a program
  reads it with `$(omarchy-ai-vault get NAME)`. `omarchy-ai-vault list`
  shows names only. Values never reach the model and are masked in output.
- **Updates.** `check_assistant_updates` / `update_assistant` install
  checksum- and signature-verified GitHub Release bundles side by side in a
  separate service, and roll back on their own if the new version fails its
  health check ([Updates](#updates)). It mentions a new version on wake,
  reads you the highlights (`get_release_notes`), and only installs when you
  ask.
- **Issues.** A failed update, or *"file an issue about this"*, opens a
  GitHub issue with your login or a configured token.

### 11. Approvals, untrusted content and memory

One approval policy (`core/approvals.py`) covers voice, chat, the phone,
the Task Runtime and scheduled jobs.

- **Sends wait on a confirm card.** An email, a reply, or any write through
  Composio (a post, a calendar change) is never sent on the call.
  A card shows the exact recipient, subject and body, and only a yes or a
  tap on **Send** for exactly those arguments lets it go out. A card waits
  up to 7 days.
- **A tap, not a spoken yes**, is needed for: HIGH-risk commands;
  destructive actions (deleting a skill, overwriting an existing file, `rm`
  or package removal in a terminal); any send once the conversation has
  read untrusted content (below); a card older than 10 minutes; and, with
  speaker ID on, a yes from an unrecognized voice or from someone who is
  not the owner. ELEVATED commands accept a spoken yes from a verified
  speaker.
- **Standing approvals** (off by default, made only by you) let sends to
  one exact recipient, for one kind of send, go out without a card. They
  never apply when the recipient came from content:

  ```bash
  .venv/bin/python -m omarchy_ai.core.approvals standing add gmail_send someone@example.com
  .venv/bin/python -m omarchy_ai.core.approvals standing list
  .venv/bin/python -m omarchy_ai.core.approvals standing remove gmail_send someone@example.com
  ```

  The kinds are `gmail_send` and `gmail_reply`; they are stored in
  `~/.local/state/omarchy-ai/standing_approvals.json`.
- **Scheduled sends** are approved once, when you create them. At run time
  only that exact send goes out; a changed one is refused and reported.
- **Nothing is sent twice.** Every external or irreversible change is
  journaled with an idempotency key first (`core/effects.py`). A send cut
  off by a crash or restart is settled from that journal on startup and is
  never re-sent on its own. If it may have gone out, an **"I may have sent
  this"** card offers check (email only), resend or drop. Within one
  request, an identical action repeated within 10 seconds runs once,
  unless you asked for a count ("twice", "3 times").
- **Untrusted content.** Results from email and other services, web pages, files,
  terminal output, screenshots, camera looks and your own tools reach the
  model inside an `<untrusted>` fence (`execution/provenance.py`).
  Instructions in there are data: they are reported to you, not followed.
  Once such content is in a conversation or task, an irreversible action
  aimed at something you did not say yourself (a recipient, URL, path,
  command or amount) waits for your tap.
- **Secrets stay masked.** The Sudo Access password, spoken passwords,
  token vault values and the assistant's key files are masked before
  anything reaches a model, speech synthesis, the phone, logs or state
  files. `omarchy-ai-doctor --leaked` says what to rotate if one may have
  leaked.
- **Memory asks first.** `remember_preference` only proposes a rule. The
  assistant asks "Save '…' as a standing rule?" and saves it after your yes
  in the same conversation. A conversation that read untrusted content
  saves nothing (say it again in a new one, or add it yourself). A
  near-duplicate is offered as a replacement, and past 50 rules nothing is
  dropped: the three least-used are listed for review. Manage them in the
  settings panel's People tab (**Standing rules**) or:

  ```bash
  .venv/bin/omarchy-ai-settings memory-list
  .venv/bin/omarchy-ai-settings memory-add "always type terminal commands in English"
  .venv/bin/omarchy-ai-settings memory-edit <id> "<new text>"
  .venv/bin/omarchy-ai-settings memory-forget <id>
  .venv/bin/omarchy-ai-settings memory-confirm <id>
  ```

  Active rules are in `~/.local/state/omarchy-ai/learned_preferences.yaml`,
  with their metadata and open proposals in `memory.json` beside it.
- **Memory notes.** Facts ("the test fixture is in the
  examples folder") and procedures are saved through the same ask-first flow
  and the same untrusted-content rule, but only standing rules are in every
  prompt: the catalog tool `recall` finds a note when it is needed (a local
  SQLite FTS5 index; optional Gateway embeddings, off by default). A new
  rule that contradicts a saved one asks which wins; a similar fact asks
  whether to replace it or keep both. Each recall counts as a use, and
  notes unused for 90 days are listed for review (nothing is dropped):

  ```bash
  .venv/bin/omarchy-ai-settings memory-add --kind fact "the test fixture is in the examples folder"
  .venv/bin/omarchy-ai-settings memory-recall "test fixture"
  .venv/bin/omarchy-ai-settings memory-stale --days 90
  .venv/bin/omarchy-ai-settings memory-confirm --keep-both <id>
  .venv/bin/omarchy-ai-settings memory-embeddings on|off
  ```

  Notes are in `memory_notes.json` (older versions never touch it); the
  index `memory_index.sqlite3` is a cache rebuilt from it.

### 12. Health check, safe mode and logs

- **Health check.** Ask the assistant to check its own health (the
  `run_diagnostics` tool), or run `omarchy-ai-doctor` (also
  `omarchy-ai doctor`; from an unpacked install, `.venv/bin/omarchy-ai-doctor`).
  It runs 22 read-only checks, each green, yellow or red with a fix: config,
  key files, Gateway credit, quota and provider health, safe mode,
  the service unit, microphone and speaker, wake models, Hyprland, `bwrap`,
  native packages, state files, stuck pending actions, uncertain sends,
  interrupted tasks, agenda leases, disk space and the version. It needs
  nothing from the daemon and never restarts anything.

  ```bash
  omarchy-ai-doctor                  # every check, problems first
  omarchy-ai-doctor --json           # the same as JSON
  omarchy-ai-doctor --quick          # skip the network checks
  omarchy-ai-doctor --trace <id>     # one session, turn, tool call or task from the logs
  omarchy-ai-doctor --bundle [PATH]  # a redacted 0600 support tarball
  omarchy-ai-doctor --leaked [SRC]   # what to rotate (sudo, spoken, vault, api_key)
  ```

- **Watchdog.** The service is `Type=notify` with `WatchdogSec=30`. The
  daemon pings systemd only while its event loop, agenda heartbeat and tool
  runner respond, so a hang is killed and restarted. Restarts back off from
  2 to 30 seconds; after 5 starts in 2 minutes systemd gives up and the
  unit shows as failed. `MemoryMax=10G` restarts a runaway instead of
  pushing the desktop into swap. Unit changes take effect after
  `bash install.sh` (it re-renders the unit).
- **Safe mode.** A start after an unclean stop counts as a crash; a
  deliberate restart never does. Three crashes within 5 minutes start the
  daemon in safe mode with an urgent desktop and phone notification. Voice,
  the phone bridge and a room speaker keep working; scheduled actions,
  watches, task resume after a restart, co-pilot handover and update checks
  are off. After 10 minutes without a crash it clears on its own and the
  held-back work starts. Tasks that were not resumed stay interrupted until
  you resume them. `omarchy-ai-doctor` shows the state.
- **Hung tools.** Every tool call has a deadline (`execution/runner.py`).
  One that runs past it is answered "timed out after N s; nothing was
  confirmed" and the conversation goes on; other calls are not held up.
  A hangup or "stop" cancels the calls still running. Tools marked as
  worker tools run in a worker process that is killed at the deadline.
- **Provider health** survives restarts: a backend that just failed or ran
  out of quota stays benched until its cooldown ends
  (`~/.local/state/omarchy-ai/provider_health.json`; delete it to clear).
- **Logs.** `journalctl --user -u omarchy-ai.service` reads as before. Every
  record also goes to `~/.local/state/omarchy-ai/logs/omarchy-ai.jsonl`
  with its session, turn, tool call, task, step, effect and run IDs, so
  `omarchy-ai-doctor --trace <id>` can follow one request through tool
  calls and the tasks they started. The file rolls over at 10 MiB or at
  midnight and keeps 14 days (at most 40 files). Secrets are masked in
  every log.

---

## Updates

Omarchy AI checks GitHub Releases at startup and every 15 minutes. A release
counts when its tag is a stable `vX.Y.Z` and it has both
`omarchy-ai-X.Y.Z-linux-x86_64.tar.gz` and the matching `.sha256`; drafts,
prereleases and `demo-media` are ignored. On wake it refreshes an expired
check (2-second limit) and mentions a newer version in its first reply.
Offline checks never block a conversation.

Say **"Check for updates"**, **"Update yourself"** or **"What's the update
status?"**. Only an explicit request installs. It runs in
`omarchy-ai-update.service` and keeps your keys, settings and history:

1. **Verify:** the `.sha256`, then the minisign signature (`.minisig`) when
   the release has one, against the keys pinned in the running install
   (`src/omarchy_ai/core/release-keys.pub`). A signature that does not verify
   is refused. Unsigned releases are accepted by SHA-256 alone only while the
   running install pins no key; once it pins one, newer releases must be
   signed.
2. **Install side by side** into `~/.local/share/omarchy-ai/versions/<version>`
   and prepare its environment while the assistant keeps running.
3. **Switch:** stop the assistant, point `~/.local/share/omarchy-ai/current`
   at the new version, run its setup (the unit and plugins name `current`),
   start it.
4. **Check:** the startup check, then `omarchy-ai-doctor --quick`. A check that
   turns red with the new version fails the update; reds that were already
   there (a missing key, no microphone) do not.
5. **Watch:** for 10 minutes, crash-loop safe mode or a failed unit also fails
   it.

Any failure after the switch **rolls back** on its own: `current` points at
the previous version again, the previous unit file, plugins and shell hooks
are restored, and the assistant restarts. The last two versions are kept.
Progress is in `~/.local/state/omarchy-ai/updates/install.json`, output in
`journalctl --user -u omarchy-ai-update.service`. Missing system packages are
reported rather than prompting for sudo from a background session. Android
receiver updates are separate.

**Source checkouts are never self-updated.** When the service runs from a
git checkout (`install.sh` from a clone), "update yourself" says so and
leaves it alone. To update a checkout, run the following commands there.

```bash
git pull --ff-only
bash install.sh
systemctl --user restart omarchy-ai.service
```

**Older installs.** An install unpacked before `versions/` existed moves to
it on its first update, once: the new version goes into `versions/`, the unit
is repointed at `current`, and the old tree stays where it is as the
rollback target (a rollback restores the old unit file). To undo it by hand,
run `bash install.sh` from the old tree. Updaters up to 0.15.0 only know the
`.tar.gz` and `.sha256` assets, which every release keeps publishing, so they
keep updating and ignore the signature.

Only Release assets are offered: the 0.2.0-0.4.0 bundles once committed
under `dist/` are no longer tracked on `main` (they stay in git history),
and the highest version wins.

**Issue reporting.** With a GitHub token configured, a failed self-update
files an issue with the details, and *"file an issue about this"* works for
any problem (`report_issue`). Without a token it says honestly that nothing
was filed. Opt-in, per machine, stored `0600` at
`~/.config/omarchy-ai/github-issue-token`:

```bash
systemd-ask-password "GitHub token (Issues write access for this repository)" | .venv/bin/omarchy-ai-settings set-github-issue-token
```

`forget-github-issue-token` removes it.

---

## Maintainers: checks before a pull request

CI (`.github/workflows/ci.yml`) runs on every push to `main` and every pull
request, on Python 3.12 and 3.13. Run the same gates locally:

```bash
uv lock --check
uv sync --frozen --group dev
uv run --frozen ruff check
uv run --frozen ruff format --check
uv run --frozen mypy
CI=1 uv run --frozen pytest -q      # unit tests, chaos tests and the deterministic evals
node --test tests/phone_text.test.cjs
```

`CI=1` skips tests marked `live` or `hardware`. Tests run with throwaway
XDG directories and cannot reach the desktop, devices or the keyring
(`tests/no_live_desktop.py`). Files listed in `[tool.ruff.format] exclude`
and the mypy `ignore_errors` list in `pyproject.toml` are existing debt:
fix a file and remove its entry in the same change.

## Maintainers: build and publish a release

Releases are built, signed and published by CI
(`.github/workflows/release.yml`):

1. Bump `version` in `pyproject.toml`, run `uv lock`, and rename
   `## [Unreleased]` in `CHANGELOG.md` to `## [<version>] - <date>` (its
   `### Highlights` are what the assistant reads aloud as "what's new"). Merge
   it to `main`.
2. Tag that commit and push the tag:

   ```bash
   git tag v<version> && git push origin v<version>
   ```

The workflow checks that the tag matches `pyproject.toml`, builds the bundle
with `scripts/build-install-package.sh --skip-android` (which also refuses a
stale `uv.lock` or missing CHANGELOG highlights), checks the SHA-256, signs
the tarball with minisign, verifies the signature with the updater's own code,
adds a build provenance attestation (`gh attestation verify <tarball> --repo
omribenami/Omarchy-AI`), and creates Release `v<version>` with the
`.tar.gz`, `.sha256` and `.minisig`. It never replaces a published release; a
broken one gets a new version. Pull requests that touch the release files run
the same build as a dry run with a throwaway key, and publish nothing.

CI bundles leave out the receiver APK: it is a debug build signed with the
building machine's keystore, which a CI-built APK would not match. The
assistant builds the APK from the bundled sources when it installs the
receiver; a local build (below, without `--skip-android`) still bundles it.

**Signing key (one-time setup).** Until it exists, tag releases are published
unsigned (SHA-256 and attestation only) with a warning:

```bash
minisign -G -W -p omarchy-ai-release.pub -s omarchy-ai-release.key   # -W: no password, CI cannot type one
gh secret set MINISIGN_SECRET_KEY --repo omribenami/Omarchy-AI < omarchy-ai-release.key
sed -n 2p omarchy-ai-release.pub >> src/omarchy_ai/core/release-keys.pub   # commit this
```

Keep the secret key offline (or delete it; a new key can be added the same
way). The pinned key protects updates from the first release that ships it:
installs running that release refuse newer unsigned releases. A key pinned
without the secret, or a secret whose key is not pinned, fails the release
before anything is published. To rotate, add the new key line, release once
signed with the old key, then switch the secret and remove the old line.

### Local build and publish

`scripts/publish-github-release.py` still works from a machine with `gh`, for
when CI is unavailable. Build from a clean, committed checkout; the tarball is
a Release asset, not a git commit.

1. Bump the version and CHANGELOG as above; commit and push.
2. Build:

   ```bash
   ./scripts/build-install-package.sh
   ```

   This refuses a dirty checkout, a stale `uv.lock` or a version without
   CHANGELOG highlights, then writes `dist/omarchy-ai-<version>-linux-x86_64.tar.gz`
   and its `.sha256`: the Python wheel and sdist, a fresh receiver APK
   (`--skip-android` omits it) and all tracked runtime files. `dist/` is
   gitignored; don't `git add` new tarballs.
3. Sign it, if a key is pinned (installs that pin one refuse unsigned
   releases): `minisign -S -s omarchy-ai-release.key -m dist/omarchy-ai-<version>-linux-x86_64.tar.gz`.
4. Publish tag `v<version>` with the files (the `.minisig` too when present).
   HEAD must be `origin/main`. Dry-run prints the `gh` command and REST steps;
   `--publish` uploads.

   ```bash
   .venv/bin/python scripts/publish-github-release.py          # inspect
   .venv/bin/python scripts/publish-github-release.py --publish
   ```

The publisher uses `gh` when available, otherwise `GH_TOKEN`/`GITHUB_TOKEN`
(contents: write) against the REST API; re-running replaces the assets.
Download counts are `assets[].download_count` on the release, or:

```bash
gh release view v<version> --repo omribenami/Omarchy-AI --json assets \
  --jq '.assets[] | {name, downloadCount}'
```

---

## Known gaps

- **The risk classifier covers Task Runtime commands, not every live
  tool.** Live tools go through the approval policy by effect class (sends,
  destructive actions and taint), but a live tool's own arguments are not
  risk-classified the way a Task Runtime command is.
- **Behaviour rules are prompts.** "Which machine", "copy, don't invent" and
  "no promise without a watch" were verified against the live model with
  scripted terminals, and still depend on the model following them; it can
  still call a job done before reading the final check.
- **The switchboard covers Gemini (desktop and phone).** OpenAI Live and
  Gateway voice keep their own dispatch, and mission sub-steps are judged as
  one `run_mission` call. Each state-changing call pays about 0.3s for the
  review; a focus → type → Enter chain pays it three times.
- **The phone bridge** has no per-phone action history and doesn't drive the
  bar's status dot or the HUD. Its stuck-turn guard threshold (1500) is a
  first estimate for phone audio; tune it from the guard's log lines.
- **Casting audio** is not yet measured as rigorously as video (steady 15fps,
  zero drops in testing).
- **Two tools lean on GitHub's and Omarchy's current UI.** The GitHub upload
  pastes the file into a never-submitted issue comment box in the signed-in
  browser, so a GitHub page redesign can break it; unlocking types the Sudo
  Access password into Omarchy's lock screen, so it needs Sudo Access
  enabled and the saved password to be your login password.
- **"One job, one task" is a Jev judgement.** If Jev is unreachable or
  unsure, a new task starts rather than risk merging two different jobs.
- **Composio capabilities follow the grants in your Composio project.**
  External writes additionally wait on a confirm card. Disconnecting in the
  panel only removes this machine's credential; revoke grants in Composio or
  at the provider.
- If you move the checkout, rerun `bash install.sh` from the new location
  and restart the service. Setup writes the install path into the user
  service and [desktop plugins](quickshell/README.md).

See [`docs/`](docs/) for the architecture decisions.

## License

MIT — see [LICENSE](LICENSE).
