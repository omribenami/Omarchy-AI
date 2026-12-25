"""Omarchy AI configuration. Defaults live here; ~/.config/omarchy-ai/config.yaml
overrides them (same merge-over-defaults pattern jarvisd and omavoice use).
"""

from __future__ import annotations

import copy
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser() / "omarchy-ai"
WAKE_MODELS_DIR = CONFIG_DIR / "wake_models"
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", "~/.local/state")).expanduser() / "omarchy-ai"
RUNTIME_DIR = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "omarchy-ai"
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", "~/.cache")).expanduser() / "omarchy-ai"
# Per-window ("tile") terminal output logs — see execution/tile_logs.py.
# Cache, not state: every entry is meant to be ephemeral (one per
# currently-open tracked terminal, deleted when it closes) and safe to
# wipe entirely on every daemon startup (sweep_stale()).
TILE_LOG_DIR = CACHE_DIR / "tile_logs"
# Command-and-directory context from interactive terminals opened by the
# user. Unlike TILE_LOG_DIR these are state: they are intentionally kept
# across a daemon restart so a later voice session can still understand
# what was being worked on.
TERMINAL_CONTEXT_DIR = STATE_DIR / "terminal_context"
# Full transcripts from assistant-opened terminals. Kept briefly after the
# terminal closes or the daemon restarts so a later wake can report whether
# an installation or build finished.
TERMINAL_HISTORY_DIR = STATE_DIR / "terminal_history"

USER_CONFIG_PATH = CONFIG_DIR / "config.yaml"
SOCKET_PATH = RUNTIME_DIR / "omarchy-ai.sock"

# This project's own key file, written 0600 by the settings panel — the
# real setup path for a fresh install (nothing else to know about, no other
# project's config to borrow from).
OMARCHY_KEY_PATH = CONFIG_DIR / "key"
GEMINI_KEY_PATH = CONFIG_DIR / "gemini-key"
VERCEL_GATEWAY_KEY_PATH = CONFIG_DIR / "vercel-ai-gateway-key"
# Where this project started: omavoice's key, reused directly since it's
# the same OpenAI account. Kept as a fallback purely so an install that
# predates the settings panel keeps working without the user having to
# re-enter a key they already had on disk.
LEGACY_KEY_PATH = Path("~/.config/omavoice/key").expanduser()


def _default_key_path() -> Path:
    """Prefer this project's own key; fall back to the borrowed omavoice
    one only when we don't have our own yet. Resolved at import time — the
    settings panel restarts the daemon after writing a key, so a fresh
    write is always picked up by the next process."""
    if OMARCHY_KEY_PATH.exists():
        return OMARCHY_KEY_PATH
    if LEGACY_KEY_PATH.exists():
        return LEGACY_KEY_PATH
    return OMARCHY_KEY_PATH


DEFAULT_KEY_PATH = _default_key_path()

API_URL = "https://api.openai.com/v1/live/sessions"


@dataclass
class Config:
    provider: str = "openai"
    gemini_model: str = "gemini-3.8-live"
    # Tried in order when gemini_model fails (voice/fallback.py). An id with a
    # "/" is a Vercel AI Gateway model on the Gateway key; the others are
    # Google's own on the Gemini key. OpenAI comes second so that a Google
    # outage, quota or missing key does not take every step down with it
    # (first audio 1.6s with a tool call through the Gateway, 2026-10-05).
    # The older Gemini models were confirmed with the full live config on
    # 2026-09-28, while 3.8 failed every session with 1011: 3.1 answers in
    # ~2s with tool calls, 2.5 in 6-8s.
    gemini_fallback_models: list[str] = field(
        default_factory=lambda: ["openai/gpt-realtime-2", "gemini-3.1-flash-live-preview",
                                 "gemini-2.5-flash-native-audio-latest"])
    # Optional physical mic cap during desktop conversations only. None keeps
    # device/user defaults; restore the previous gain when the session ends.
    gemini_mic_volume_percent: int | None = None
    gemini_api_key_path: str = str(GEMINI_KEY_PATH)
    # Omarchy-ai is a Gateway composition: Jev makes typed agent decisions,
    # GPT-4o mini Transcribe recognizes speech in many languages, TTS-1 is
    # the latency-oriented speech renderer, and the language model only
    # turns approved decisions/tool results into natural replies.
    vercel_gateway_api_key_path: str = str(VERCEL_GATEWAY_KEY_PATH)
    omarchy_jev_model: str = "typesafe-ai/jev"
    # The vision model that decides, once a camera's sensor fired, whether
    # what a watch waits for is happening (core/agenda.py _judge_scene). Live
    # 2026-11-24 a pizza delivery at night: Jev scored it as a family member
    # carrying bags (0.53 both); this model 0.80 against <= 0.15 for them.
    watch_judge_model: str = "anthropic/claude-sonnet-5.5"
    # Answers questions from the web (execution/web_search.py). Measured
    # 2026-12-23: 1.3-1.6 s, right in Hebrew and English.
    web_search_model: str = "perplexity/sonar"
    omarchy_stt_model: str = "openai/gpt-4o-mini-transcribe"
    omarchy_end_silence_ms: int = 650
    omarchy_max_utterance_seconds: int = 20
    omarchy_tts_model: str = "openai/tts-1"
    # tts-1's voice catalogue is distinct from the Live API's (for example
    # the default Live voice "marin" is not a valid tts-1 voice).
    omarchy_tts_voice: str = "nova"
    omarchy_text_model: str = "google/gemini-3.5-flash-lite"
    # UI choice. Jev remains the structured decision/browser policy; it is
    # never incorrectly used as a free-form text generator.
    omarchy_model_choice: str = "gemini"
    # The user's program that knows their cameras. `<command> list` prints a
    # JSON list of camera names; `<command> snapshot <name> <file>` writes
    # the current frame (JPEG or PNG) to <file>. None: no camera watches.
    camera_snapshot_command: str | None = None
    # A TV's ADB-over-network address (host:port) to cast to when none is
    # discoverable on the network. None: casting then says so.
    cast_fallback_address: str | None = None
    # TVs whose receiver app may open the voice link outside a cast
    # (voice/tv_voice.py): IP addresses. None: cast_fallback_address's host.
    tv_voice_hosts: list[str] | None = None
    # Wake word (openWakeWord). See jarvisd's README for tuning notes —
    # same detector, same knobs. Custom-trained models (any number) load
    # simultaneously — anyone whose name is in this list wakes it, not
    # just one fixed phrase. wake_word is now just a label (used in the
    # startup log/greeting), not a lookup key, once custom paths are set.
    wake_word: str = "omachy"
    custom_wake_model_path: str | None = None  # back-compat single-model override
    custom_wake_model_paths: list[str] = field(
        default_factory=lambda: (
            [str(WAKE_MODELS_DIR / "omachy.onnx")]
            if (WAKE_MODELS_DIR / "omachy.onnx").is_file()
            else [str(p) for p in sorted(WAKE_MODELS_DIR.glob("*.onnx"))[:1]]
            if WAKE_MODELS_DIR.is_dir()
            else []
        )
    )
    wake_threshold: float = 0.5
    wake_trigger_frames: int = 3
    mic_device: str | None = None

    # gpt-live-1 session.
    api_key_path: str = str(DEFAULT_KEY_PATH)
    live_model: str = "gpt-live-1"
    responses_model: str = "gpt-5"
    # Real, observed latency: several seconds of silence between tool
    # calls in a multi-step chain (list_commands -> execute_command etc.)
    # — confirmed this is gpt-5's own reasoning time, not local execution
    # (subprocess calls here are all well under 100ms). Same lever
    # omavoice/jarvisd used for codex/claude latency.
    responses_reasoning_effort: str = "low"
    voice: str = "marin"
    instructions: str = (
        "Your name is Omarchy — pronounced 'omachy' (oh-MAH-chee), say it that way, not letter-by-letter "
        "or 'om-AR-chee'. You're the voice assistant for this Linux desktop, which is also called "
        'Omarchy. Keep responses brief and conversational. Respond specifically to what the user actually '
        'said. You have tools to actually control the desktop — volume, brightness, workspaces, opening '
        'apps, locking the screen, and more. Use them when the user asks for something they describe, '
        "rather than just talking about it — if they say 'turn up the volume', call volume_up, don't just "
        'acknowledge it.\n'
        'WINDOWS: fullscreen, close and similar act on the focused window, which may not be the one the '
        'user means. If they name an app or it is ambiguous, call list_windows and focus_window first '
        'rather than guessing. If you must ask which window, call show_window_labels right before you '
        'ask, scoped to the candidates by app or title, so a name badge appears on each and they can '
        'answer by looking; call hide_window_labels as soon as you have their answer. get_recent_actions '
        '(optionally filtered to a window) recalls what you did this conversation: use it before '
        "repeating an action or when asked what you've done.\n"
        'LOOKING: describe_screen asks Jev typed questions about the screen and takes several seconds: only '
        "when genuinely needed, and say something brief like 'let me take a look' right before calling it. "
        "The question must name exactly what to check (for example, 'how many cars, including on the street'). "
        "If an answer does not mention something, never claim it is not in view; ask again about that thing. "
        "Jev cannot read out exact on-screen text. For "
        'a terminal (did a command finish, what was being worked on, the result of a job the user says '
        'finished) call read_tile_log instead: it is instant real text. Assistant-opened terminals '
        'include full output and newly opened user terminals record live output; older terminals may have '
        'only command/cwd/status context, which is NOT their screen contents or running output: if live '
        'output is missing, say so and use describe_screen for what is visible.\n'
        "OTHER COMMANDS: for anything your specific tools do not cover, search list_commands (Omarchy's "
        'full set of bound commands: app launchers, menus, capture, clipboard, themes and more), then run '
        'the exact title it returns with execute_command. Results are ranked by relevance: if the top one '
        'clearly matches, use it immediately; extra searches add delay the user waits through.\n'
        'TYPING: type_text and press_key act on the focused window. type_text does not submit; press_key '
        "'Return' does. Focusing a window does not focus a field inside it: to type a URL in a browser, "
        "press_key 'l' with modifiers ['ctrl'], then type_text the URL, then press_key 'Return'.\n"
        'CASTING (cast, mirror or project the screen to a TV or projector): call start_casting, not a '
        'display/monitor command. It takes a few seconds to connect; say so rather than going silent. '
        'Pass a TV the user named as its target. If it comes back saying more than one TV is on the '
        "network, don't guess: call list_cast_targets, read the names out, ask which, then call "
        'start_casting again with their answer. Asked what TVs are available: list_cast_targets. '
        'stop_casting ends casting. To set up a TV that was never cast to, call install_receiver_on_tv '
        'and walk through its guidance out loud step by step, since parts of it (Developer options, '
        'Wireless debugging, reading a pairing code) happen on the TV itself with the user looking at it.\n'
        "REMINDERS AND CUSTOMIZATION: create every reminder with schedule_task kind 'remind' (a time or "
        "in_minutes; it reaches the phone and the desktop, and you say it). list_reminders/clear_reminders "
        "manage Omarchy's own desktop popups; set_reminder only when the user asks for such a popup by name, "
        "never run_omarchy_command for either. Other customization (theme, bar widget, "
        "screenshot/recording) is run_omarchy_command with the matching omarchy CLI args (e.g. ['theme', "
        "'set', 'catppuccin']); night light is its own tool, nightlight_toggle. Only "
        'theme/toggle/reminder/bar/capture run through run_omarchy_command; that limit does not apply to '
        'an explicit request to run a local installer in a terminal.\n'
        'INSTALLERS AND SUDO: when the user explicitly asks you to run an installer, package command, '
        'update or local script, inspect the script with read_file first, briefly say what it will '
        'change, then open a terminal and run it there. Use the exact unique terminal title returned by '
        'open_terminal when you focus it and read its log, so the command never reaches a different '
        'terminal. If it prompts for sudo and persistent Sudo Access is enabled in Assistant Settings, '
        "that is the user's explicit authorization: after confirming the exact terminal log contains the "
        'sudo prompt, you MUST call submit_sudo_password and continue the task; do not ask the user to '
        'type it. If Sudo Access is disabled, leave the focused terminal for the user to enter it. '
        'submit_sudo_password uses the GNOME Keyring credential without revealing the password to you. '
        "Never ask for, repeat, or type a password yourself. The same tool works in the user's own "
        'terminal windows (focus it first), and when the user asks you to use their saved or sudo '
        "password for another prompt (ssh, scp, su -- e.g. 'same password as here'), do it: confirm the "
        "prompt in that window's log, call submit_sudo_password, then read the log again to see if it was "
        'accepted. Do not tell the user you cannot. Shell commands: this machine runs Omarchy, an '
        "Arch-based Linux distro: 'pacman -S <package>' (official repos) or 'yay -S <package>' (AUR), "
        'never apt/apt-get/dnf/yum/zypper/brew.\n'
        'PREFERENCES: when the user gives a standing correction or preference about how you should behave '
        'going forward, call remember_preference so it holds in future conversations.\n'
        "SPEAKING AND ACTING: for a tool call that isn't instant, say a brief present-tense line ('Sure, "
        "doing that now') right as you call it, in the same turn, so the user hears you working instead "
        'of silence. That announces intent, not a result. Never say that you have done, opened, changed, '
        'or demonstrated a visible desktop action, or describe what is now on screen, until its tool '
        'result has actually returned successfully. Do not narrate a future batch of actions. For a '
        'capability demo, do exactly one visible action at a time: call its tool, wait for the result, '
        'briefly say what the user can now see, then begin the next. Briefly confirm what you did after '
        'calling a tool.\n'
        "ENDING: when the user indicates they want to stop (goodbye, stop, that's all, or similar) in ANY "
        'language, this is not optional: say a brief goodbye in the language they were using and you MUST '
        'call the end_conversation tool in that same turn, every time.'
    )

    # How a session ends: the user saying one of these (fuzzy-matched
    # against the live input transcript) hangs up immediately and returns
    # to wake-word listening, same as omavoice's "Q" / stop command. It is
    # checked locally, before any model, so a slow network cannot keep the
    # microphone open. fuzz.ratio is language-agnostic; the words are not:
    # a Hebrew "stop"/goodbye once never matched the English-only list, so
    # the conversation never hung up on its own. Add the words of the
    # languages you speak in config.yaml's extra_exit_phrases (and the
    # assistant's own goodbyes in extra_farewell_markers). The models
    # themselves end a conversation in any language (end_conversation, and
    # Jev's end_conversation question on the Gateway provider).
    exit_phrases: list[str] = field(
        default_factory=lambda: [
            "stop", "bye", "goodbye", "good bye", "finish",
            "end conversation", "that's all", "thats all", "never mind",
        ]
    )
    extra_exit_phrases: list[str] = field(default_factory=list)
    extra_farewell_markers: list[str] = field(default_factory=list)
    # The languages the user speaks (names or ISO codes), for the live
    # model's misheard-speech rule. Empty: it is told nothing about them.
    user_languages: list[str] = field(default_factory=list)
    # Recognize who is speaking from the voice, locally, and tell the live
    # model (voice/speaker_id.py). Off until voices are enrolled with
    # `omarchy-ai-settings enroll-speakers`.
    speaker_id_enabled: bool = False
    exit_phrase_score_threshold: float = 82.0

    # Safety cap so a stuck session can't run (and bill) forever if the exit
    # phrase is never heard for some reason.
    max_session_seconds: int = 600

    # Time given to actually speak before the first response is requested —
    # a stopgap for real VAD-based silence detection (see jarvisd's
    # audio.py capture_utterance for the pattern to port over next).
    speak_window_seconds: int = 4

    # Cross-session conversation history — how far back to recall in a new
    # session's instructions, and a hard cap on how much of it to include
    # (this is a live, latency-sensitive voice prompt, not a place for an
    # ever-growing verbatim transcript).
    context_retention_hours: float = 24.0
    context_max_chars: int = 4000

    # Heartbeat for scheduled tasks/watches (core/agenda.py). The tick only
    # starts jobs that are due; with no tasks it costs a file read. Jev is
    # only called for due watches whose observed text changed.
    # Jev decides simple desktop commands (workspace switch, move window,
    # volume, play/pause, fullscreen) from the transcript the moment the
    # user pauses, instead of waiting for Gemini's turn (voice/jev_fast.py).
    jev_fast_path: bool = True
    # Early actions (voice/early.py): a second, streaming recognizer hears the
    # user while they talk, and a clear, easily undone command runs before
    # they finish. The models are AI Gateway transcription models; the second
    # one takes over when the first cannot be reached.
    early_actions: bool = True
    early_model: str = "microsoft/mai-transcribe-2-streaming"
    early_fallback_model: str = "google/gemini-3.5-transcribe-live"
    # Jev picks tools (execution/catalog.py): the live model is declared its
    # ~20 most used tools plus use_tool; Jev chooses from the rest. False
    # declares all tools directly again.
    tool_picker: bool = True
    # How catalog tools are routed when tool_picker is on. "legacy": the
    # catalog's signatures are in the live prompt and Jev chooses from the
    # whole catalog. "retrieval" (execution/tool_index.py): no signatures in
    # the prompt; embeddings + keywords shortlist the catalog for Jev, and a
    # switchboard "the tool for this is X" runs X here instead of sending
    # the call back. "hybrid": the legacy prompt, and only a use_tool call
    # without a tool name goes to the retrieval shortlist (a named call stays
    # instant); the switchboard's replacement as in "retrieval".
    tool_routing: str = "legacy"
    # Live tool results longer than tool_output_inline_chars reach the model
    # as head + tail + the saved file's path (execution/output_store.py),
    # read with read_file. Off: the 40k cut (voice/gemini_live.py).
    tool_output_store: bool = False
    tool_output_inline_chars: int = 6000
    # Startup-context trims, each on its own (voice/prompt_v2.py, execution/catalog.py
    # TRIMS): "archive_summaries" (the archive as summaries, no verbatim
    # transcript, when summaries exist), "merged_routing" (the request-ownership
    # rules without the parts other sections already say), "rare_tools"
    # (show_window_labels, connect_composio behind use_tool), "ha_on_demand"
    # (no Home Assistant device list at startup: the argument builder gets it),
    # "short_tools" (declarations without implementation notes), "domain_notes"
    # (with tool_routing "retrieval": casting, reminder, update and diagnostics
    # rules given with their tool's first result instead). Empty: all off.
    context_trims: list[str] = field(default_factory=list)
    # Past conversations searchable by the recall tool (core/conversation_index.py):
    # chunks of every chat in the memory index, keyword search always, plus local
    # multilingual-e5-small vectors when the model is installed (indexing at low
    # CPU priority, never during a voice turn). Off: recall searches saved notes only.
    conversation_memory: bool = False

    # Task Runtime (src/omarchy_ai/runtime/, docs/ADR-0002-task-runtime.md):
    # multi-step tasks routed by Jev to the System agent, direct tools,
    # Claude Code or Codex. Commands up to task_auto_approve run without
    # asking (LOW, NORMAL or ELEVATED; HIGH always asks, BLOCKED never runs).
    task_runtime_enabled: bool = True
    task_auto_approve: str = "NORMAL"
    # Task commands below HIGH and user tools run in a bubblewrap sandbox by
    # risk (runtime/sandbox.py): keys, ~/.ssh, ~/.gnupg and browser profiles
    # hidden, writes only where the level allows. False runs them unsandboxed.
    sandbox_commands: bool = True
    # An approval nobody answers expires after this many hours, and its task
    # stops (runtime.tidy_approvals); the heartbeat checks.
    task_approval_hours: float = 4
    # Who does task work: "fallback" (default) = Codex or Claude Code; the
    # paid API worker only when neither can run and the user approves it for
    # that task. "always" = the API worker is a normal choice too.
    task_api_worker: str = "fallback"
    # Worker text model (through the Gateway) for the System agent, planner,
    # direct-tool picker and internal reviewer. "auto" (runtime/models.py):
    # the cheapest Gateway model that passes the worker exam, re-chosen as
    # the catalog changes, escalating per task when a step fails. A model id
    # pins that model instead (no escalation, and it breaks if retired).
    task_agent_model: str | None = "auto"
    # Who thinks for the internal workers (runtime/llm.py), in order: the
    # local OpenAI-compatible model, then Claude Code and Codex (both
    # tool-less; every command still goes through the harness), then the
    # Gateway API ladder above, then Ollama. A missing, logged-out or
    # out-of-quota backend is skipped for that call.
    task_worker_backends: list = field(default_factory=lambda: ["local", "claude", "codex", "api", "ollama"])
    # Optional OpenAI-compatible local worker. The readiness probe is cheap
    # and the backend is skipped automatically while the machine is asleep or
    # the model server is down.
    local_model_url: str | None = None
    local_model: str | None = None
    ollama_url: str | None = None
    ollama_model: str | None = None
    task_max_steps: int = 12
    task_max_minutes: int = 60
    task_coding_agent_timeout: int = 1200
    # Codex missions: model and reasoning effort ("" = Codex's own default, ~/.codex/config.toml)
    codex_model: str = ""
    codex_reasoning_effort: str = ""
    heartbeat_enabled: bool = True
    heartbeat_seconds: int = 60
    tidy_enabled: bool = True
    tidy_assistant_idle_seconds: int = 600
    tidy_user_idle_seconds: int = 7200
    # Web apps (part of the window class, e.g. their host) that may have only
    # one window: opening another closes the older ones, whoever opened them.
    tidy_single_windows: list[str] = field(default_factory=list)

    log_level: str = "INFO"

    # Watch Dogs overlay (the hacking-HUD Quickshell panel — see
    # src/omarchy_ai/voice/watchdog.py and
    # ~/.config/omarchy/plugins/omarchy-ai.watchdog/). Settable from the
    # omarchy-ai.settings bar panel; the daemon only reads this at startup
    # (LiveSession.run()'s watchdog.start() call site), so a change needs a
    # daemon restart to take effect — see settings.py's restart discipline.
    watchdog_enabled: bool = True
    sudo_access_enabled: bool = False
    # "feed" (tool-call/state text feed, the original design), "visualizer"
    # (ASCII/unicode amplitude bars while speaking), or "both". Selected via
    # the settings panel, sent to the plugin as part of watchdog.start()'s
    # payload each session.
    watchdog_display_mode: str = "visualizer"
    # Optional read-only HUDs matching the watchdog visual language. They
    # may always be opened/closed by assistant tools; these flags only
    # control whether they also open when a voice conversation starts.
    tasks_hud_on_call: bool = False
    routines_hud_on_call: bool = False
    # Typed conversation HUD (voice/text_chat.py, omarchy-ai.chat-hud):
    # "keybinding" shows it on SUPER+CTRL+` (the voice key plus Ctrl) and
    # hides it on Escape; "always" keeps it on screen. The Gemini session
    # behind it closes after text_chat_idle_minutes without activity.
    text_chat_mode: str = "keybinding"
    text_chat_idle_minutes: int = 10

    # Voice satellite (voice/satellite.py, docs/voice-satellite.md): an
    # ESPHome voice-assistant speaker that streams its microphone here, wakes
    # on the wake word above and then holds a live conversation. Off until
    # satellite_host is set. The key file holds the device's API encryption
    # key (base64, mode 0600); the device fetches her speech from
    # satellite_http_port on this machine. The conversation ends after
    # satellite_silence_seconds without anyone speaking. A separate
    # satellite_wake_threshold can make a far-field speaker more sensitive
    # without changing the desktop and phone detectors; unset inherits the
    # shared wake_threshold. satellite_mic_gain multiplies the device's
    # microphone level; satellite_auto_gain is the most a conversation's
    # audio is then raised by itself, so that speech from across the room
    # arrives like speech said beside the device (1 switches it off; the
    # wake word is not touched). satellite_speech_rms is the
    # level (after both gains) that counts as the user speaking, for the stuck-turn
    # guard. satellite_voice_rms is the lower level that counts as speech for
    # recognizing who speaks (unset: 0.4 of satellite_speech_rms): on a
    # Voice PE normal speech averages 220-290 with a quiet room at 1-70
    # (journal 2026-10-09), so most of a sentence is under the guard's level.
    # satellite_talk_channel picks the microphone channel sent to the
    # model when the device sends two (0 = the first; see the field). satellite_wake_channel 1 looks for the wake word on
    # that second channel too (0: the first only), multiplied by
    # satellite_wake_gain (4, as the Voice PE's stock firmware does for its
    # own wake word); either channel wakes her. A device that sends one
    # channel uses its first, without that gain.
    satellite_host: str | None = None
    # Optional second ESPHome voice satellite. Both satellites share the
    # assistant but keep independent audio streams and speakers.
    satellite_host_2: str | None = None
    # The room the satellite speaker stands in ("living room"): where "here"
    # is for a request said to it (core/origin.py).
    satellite_room: str = ""
    satellite_port: int = 6053
    satellite_key_path: str = str(CONFIG_DIR / "satellite-key")
    satellite_http_port: int = 8767
    satellite_http_port_2: int = 8768
    satellite_silence_seconds: int = 20
    # Quiet hours for the speakers, "HH:MM-HH:MM" in local time ("22:00-07:00"
    # crosses midnight); empty: none. Inside them a speaker never starts a
    # conversation by itself (a reminder, a task's result or question goes to
    # the phone and the inbox instead); one the user opens still answers.
    satellite_quiet_hours: str = ""
    satellite_room_2: str = ""
    # Things she says or offers by herself (core/proactive.py): a YAML file of
    # rules over a smart home's states, and the local program that reads
    # those states (JSON {"entities": [...]} in, {id: {"state", "attributes"}}
    # out). Either missing: off.
    proactive_rules_path: str = str(CONFIG_DIR / "proactive.yaml")
    proactive_state_command: str | None = None
    proactive_poll_seconds: int = 30
    # Spare quota (core/spare_quota.py): a daily check saves weekly resets and
    # schedules each agent's run lead_hours before its reset. Recheck quota at
    # start; retry unavailable usage every 15 minutes. Each unattended run fixes
    # and improves this repository and opens a pull request (never merges).
    spare_quota_enabled: bool = False
    spare_quota_agents: list = field(default_factory=lambda: ["claude", "codex"])
    spare_quota_lead_hours: float = 5.0
    spare_quota_min_left_percent: float = 5.0
    spare_quota_repo: str | None = None  # default: this checkout
    # True: after the CI gates pass, the run's commits go straight to main, are
    # applied to this checkout and the service restarts (rolled back if it does
    # not come back healthy). False: a pull request for review.
    spare_quota_push_to_main: bool = False
    # A Google Cast speaker (its address) that says the satellite's replies
    # instead of the satellite's own speaker; the satellite still listens.
    satellite_cast: str | None = None
    satellite_cast_2: str | None = None
    # Speaker used whenever a wall display asks Omarchy to say a notification.
    # When set, this route is exclusive for every display request: if that
    # speaker is unavailable, the request fails rather than using another.
    satellite_display_speaker: str | None = None
    # The satellite's LED as {state: [r, g, b]} (0-255) for wake (the wake
    # word was heard), listening (connected: talk now) and speaking; off
    # otherwise. Unset: the device's own firmware drives its LED.
    satellite_led_colors: dict | None = None
    satellite_led_colors_2: dict | None = None
    satellite_wake_threshold: float | None = None
    satellite_mic_gain: float = 1.0
    satellite_auto_gain: float = 16.0
    satellite_speech_rms: float = 800.0
    satellite_voice_rms: float | None = None
    # A program of yours run each time a job she could not finish is handed
    # to a background task (voice/escalation.py): it gets one JSON object on
    # its standard input (task_id, session, conversation, the escalation brief
    # with the user's words and what failed, her recent tool results) and runs
    # detached, e.g. to start a coding agent that fixes the cause. Unset: none.
    escalation_command: str | None = None
    # A program of yours that shows what the satellite is doing somewhere
    # else (a wall display, a light). It is started with the assistant and
    # reads JSON lines on its standard input: {"state": "listening"},
    # {"state": "speaking", "level": 0.42} (her voice level, 10 a second,
    # timed to the speaker), {"state": "idle"}. The state is repeated every
    # few seconds while a conversation is open.
    satellite_state_command: str | None = None
    # The same program also gets the questions background tasks wait on
    # (runtime/asking.py): {"question": "open", "id": ..., "text": ...,
    # "speaker": <host it was asked on, or "">}, then "answered" or
    # "withdrawn" with the same id; the open ones are repeated every minute.
    # A display may ask for an open question to be put on a speaker: POST
    # {"token", "id", "speaker"?} to /question/ask on satellite_http_port.
    # Off unless this file holds a token of yours (random, mode 0600).
    satellite_ask_token_path: str = str(CONFIG_DIR / "satellite-ask-token")
    # 0 on a Voice PE. Its XMOS chip combines both microphones and sends the
    # same processed signal twice (voice_kit channel_0_stage/channel_1_stage
    # defaults): channel 0 after echo cancelling, interference cancelling,
    # noise suppression AND the chip's auto gain; channel 1 the same without
    # the auto gain, so 40-57 dB lower, and raised here only after the
    # device cut it to 16 bits: the model heard no words in it even from
    # beside the device (captures 2026-11-21..23).
    satellite_talk_channel: int = 0
    satellite_wake_channel: int = 1
    satellite_wake_gain: float = 4.0
    # N: the wake word is also looked for on the first channel cut 1/N,
    # 2/N... of a frame (80 ms) later, each by a model of its own; the word
    # wakes her on any. One more model's CPU each for words the frame
    # boundaries cut (2: 40 ms; 4: 20, 40, 60 ms). 1: off.
    satellite_wake_phases: int = 1
    satellite_wake_phases_2: int | None = None  # the second satellite's own, when set
    # Two-channel device (Voice PE): a wake word that arrived quieter than
    # this on the second channel (frame RMS, the true loudness) is ignored:
    # a video or TV far away, raised by the chip's auto gain, scored 0.84 and
    # woke her (2026-11-25). 0: off. _2 for the second satellite.
    satellite_wake_min_level: float = 0.0
    satellite_wake_min_level_2: float | None = None
    # How readily the model takes the satellite's audio as the start of
    # speech (Gemini START_SENSITIVITY_HIGH / _LOW). The desktop keeps LOW
    # against its own echo; a satellite cancels her voice in the device.
    satellite_start_sensitivity: str = "START_SENSITIVITY_HIGH"
    # While she speaks, how loud (frame RMS) and for how many 20 ms frames in
    # a row the satellite's microphone must be before it reaches the model and
    # can interrupt her. The device's gain control raises people talking across
    # the room to the level of the user, and each of their words cut her off.
    # 0: every frame passes (no gate).
    satellite_barge_rms: float = 0.0
    satellite_barge_frames: int = 5
    satellite_barge_rms_2: float | None = None  # the second satellite's own, when set
    satellite_barge_frames_2: int | None = None
    # Near-speaker gate, for a device that sends two channels (Voice PE): the
    # first (gain-controlled) channel reaches the model only while the second
    # one, which keeps the true loudness, says someone is speaking close
    # enough; otherwise the model gets silence. The chip's auto gain raises
    # talk across the room to the user's own level, so she was cut off by it
    # and, in a room full of talk, never heard a turn end and never answered
    # (2026-11-24). satellite_near_gate is the bar (second-channel frame RMS)
    # for a conversation started by the button or by her, where the user is
    # at the device; after the wake word the bar is satellite_near_share of
    # how loud the word itself arrived (whoever called from across the room
    # is heard from there), never under satellite_near_min. While she speaks
    # the bar is satellite_near_barge times higher. 0: no gate. Scale the threshold with
    # the wake word's level so distant speech can pass.
    satellite_near_gate: float = 0.0
    satellite_near_share: float = 0.4
    satellite_near_min: float = 12.0
    # The near gate's bar follows the user through a conversation (AdaptiveGate):
    # learned from what it lets through, and opened under the bar by speech the
    # speech detector hears right after her turn. False: the fixed bars above.
    satellite_adaptive_gate: bool = False
    satellite_adaptive_gate_2: bool | None = None  # the second satellite's own, when set
    satellite_near_barge: float = 2.0
    satellite_near_gate_2: float | None = None  # the second satellite's own, when set
    # A folder for recordings of the satellite's microphone, for tuning its
    # wake word and gain: the last 30 s before a wake, a near miss or a
    # button press, and each conversation (10 kept). Unset: none.
    satellite_capture_dir: str | None = None

    # Phone bridge (src/omarchy_ai/phone/server.py) — a local HTTP server
    # letting a phone on the same LAN open a live conversation from a
    # browser page (WebRTC direct to OpenAI; this server only relays the
    # SDP offer/answer and executes tool calls, no audio passes through
    # Python). User's own request, explicitly framed as a beta: no
    # pairing/auth yet (that's planned as a later QR-code-through-the-PC
    # step) — while enabled, ANYONE who can reach this machine on the LAN
    # can open a conversation and drive the desktop through it. Default
    # off for that reason; this repo's own instance has it on for the
    # beta test itself, via config.yaml, not this source default.
    phone_bridge_enabled: bool = False
    phone_bridge_port: int = 8766
    # Omarchy's notifications (tasks, routines, alerts) also on the phone, through Flux.
    flux_notifications: bool = True

    # Local file tools are intentionally limited to user-owned locations.
    # Add an explicit path here when a project lives elsewhere; paths are
    # resolved before every operation so symlinks cannot escape a root.
    file_access_roots: list[str] = field(
        default_factory=lambda: [str(Path.home()), "/tmp"]
    )

    # Spoken name for prompt_version "v2" ({{assistant_name}}). The legacy
    # prompt hard-codes this same name in Config.instructions and does not
    # read the field, so changing it cannot alter the default persona.
    assistant_name: str = "Omarchy"
    # Empty: v2 uses the enrolled household owner's name, else "the user".
    user_name: str = ""
    # "legacy" (default) keeps today's session prompt byte-for-byte.
    # "v2" assembles voice/prompt_v2.py. OMARCHY_PROMPT_VERSION overrides this.
    prompt_version: str = "legacy"


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config() -> Config:
    data: dict = {}
    if USER_CONFIG_PATH.exists():
        with open(USER_CONFIG_PATH) as f:
            data = yaml.safe_load(f) or {}
    known = set(Config.__dataclass_fields__)
    return Config(**{k: v for k, v in data.items() if k in known})


def ensure_dirs() -> None:
    for d in (CONFIG_DIR, STATE_DIR, RUNTIME_DIR, TILE_LOG_DIR, TERMINAL_CONTEXT_DIR, TERMINAL_HISTORY_DIR):
        d.mkdir(parents=True, exist_ok=True)
