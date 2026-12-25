<div align="center">

<img src="packaging/Brady_logo.png" alt="Brady AI Logo" width="140" />

# BRADY AI — v3

Your real-time personal AI companion for Windows and Android.

<p>
  <img alt="Version" src="https://img.shields.io/badge/release-v3.0.0-0f172a?style=flat-square" />
  <img alt="Platform" src="https://img.shields.io/badge/Windows%20%26%20Android-111827?style=flat-square" />
  <img alt="Backend" src="https://img.shields.io/badge/Python%20%2B%20FastAPI-1e293b?style=flat-square" />
  <img alt="Frontend" src="https://img.shields.io/badge/Flutter%20UI-334155?style=flat-square" />
</p>

</div>

---

## What's New in v3

- **Real-Time Gemini Live Voice & Multilingual Support:** Streaming voice conversations with `en-IN` / Telugu / Hindi / code-switching transcription hints, live chat captions (`turn_delta`), context-window compression, improved echo gating, and local Whisper fallback.
- **Faster, Smarter Desktop Control:**
  - Set-of-Mark (`SoM`) 1-call clicking with ScreenSeekeR-style zoom refinement and `<50 ms` media/tab hotkeys.
  - **Direct Browser Tab Control (CDP + UIA):** List, switch, close, and click browser tabs (`tools/browser_tabs.py`) without redundant screenshots or opening duplicate apps/tabs.
  - **Task-State Working Memory & Loop Breaker (`core/task_state.py`):** Semantic 2-strike retry protection, escalation hints, and 60-second duplicate outgoing-message blocking.
  - **Smart Permissions:** Frictionless playback/navigation/app-launch actions while gating sensitive sends, forwards, subscriptions, payments, deletions, submits, file moves, and PC power actions.
- **Phase 3 Capabilities:**
  - **Progressive Skill Crystallization (`core/skills.py`):** Save and replay verified parameterized multi-step workflows with zero LLM tokens.
  - **Brady Recall Lite (`core/recall_lite.py`):** Zero-video SQLite FTS5 work timeline with strict sensitive-window blocking and auto-retention pruning.
  - **Hybrid FTS5 Memory (`memory/fts_memory.py`):** BM25 search with bi-temporal history (`valid_from` / `valid_to` / `superseded_by`) and `LIKE` fallback.
  - **Teaching Mode (`tools/teaching_mode.py`):** Click-through numbered callout steps rendered on the transparent desktop overlay (with screen-edge border disabled by default).
  - **Disk Bloat Analyzer & Duplicate Finder (`tools/file_tools.py`):** Fast size-grouping + partial/full SHA-256 read-only scans.
  - **Flight Recorder & Traces (`GET /traces/recent`):** Latency stats (avg / p95), error counts, loop blocks, approval counts, and automatic audit log pruning.
  - **Remote PC Peek & Virtual Trackpad (`GET /desktop/peek`, `POST /desktop/trackpad`):** Privacy-blacked screen snapshots with tap, scroll, and guarded typing from your phone.
- **Desktop & Android App Upgrades:**
  - **Adaptive Glass UI** (Auto / Obsidian / Pearl), floating desktop widget, Spotlight quick bar (`Alt+Space`), and custom Brady sloth launcher icon on Android.
  - **Real QR Pairing:** Scannable QR image with URL switcher chips (Tailscale / LAN / hotspot), **1-Paste Pairing JSON**, and in-app Android **camera QR scanner** (`mobile_scanner`).
  - **Native File Attachments (Desktop + Android):** Built-in OS file picker (`file_picker`) with inline staged attachment chips, 20 MB guard, and quote-stripping path paste fallback.
  - **Background Tasks Sheet (`|||`):** Tap `|||` with text to queue a job immediately, or tap with an empty box to view and launch background tasks.
  - **Mobile Bounds Fix:** Full `SafeArea` edge-to-edge handling and responsive two-row voice control bar for narrow phones.

---

## What It Can Do

- **Chat & Voice:** Real-time Gemini Live voice or typed chat. Press `Alt+Space` anytime on Windows; press `Esc Esc` or move the mouse/keyboard to take back control immediately.
- **Voice Lock:** Neural speaker verification (`CAM++` / fallback) plus wake-word gating ("Brady").
- **PC, Browser & Paint Control:** Launch/focus apps, manage browser tabs, snap/tile windows, analyze screens, generate/trace artwork in MS Paint, and automate UI controls safely.
- **Files & Office Docs:** Read PDF, Word, Excel, and PowerPoint files, build styled `.docx` web digests, analyze disk usage, find duplicate files, and sort or batch-rename folders with full undo history.
- **Memory, Reminders & Skills:** Searchable long-term memories (add/edit/forget), scheduled reminders with snooze/ack, crystallized skills, and searchable Recall Lite timeline.
- **Phone Companion App:** Chat, attach files, trigger voice, peek/control your PC screen, inspect memories/skills/traces, approve sensitive actions, and pair in one scan.

---

## Quick Start

### Requirements
- Windows 10 or 11 with Python 3.12+
- A Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey) (optional if running Ollama offline)
- Flutter SDK (only required to rebuild the Desktop or Android apps)

### 1. Install Python Dependencies

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 2. Configure `.env`

Create `.env` in the repository root:

```env
GEMINI_API_KEY=your_gemini_api_key
BRADY_API_TOKEN=your_random_token
BRADY_API_HOST=0.0.0.0
BRADY_API_PORT=8765
```

Generate a strong token:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

### 3. Run Brady

Launch the full desktop app (FastAPI core, tray host, floating widget, hotkey, and Flutter Studio):

```powershell
.\launch_brady_desktop.ps1
```

Or run the CLI / core directly:

```powershell
python main.py
```

*(Optional)* Launch Brave/Chrome/Edge with CDP bridge enabled for ultra-fast browser tab & element actions:

```powershell
powershell -ExecutionPolicy Bypass -File .\packaging\launch_browser_cdp.ps1
```

---

## Connect Your Android Phone (QR or Tailscale)

1. Install **Tailscale** on both your PC and Android phone (or connect on the same trusted Wi-Fi).
2. Run `.\setup_phone_firewall.ps1` once as Administrator on your PC.
3. On **Brady Desktop**, tap the **QR icon** in the Chat bar (or **Settings → Show Pairing QR**) and choose your preferred URL chip (Tailscale preferred).
4. On **Brady Mobile**, open **Settings → Scan QR from Brady Desktop**, scan the code, and tap **Save**.
   *(Alternatively, tap **Copy JSON** on PC and paste it into **Paste Pairing JSON** on your phone.)*

---

## Build Standalone Installers

**Windows Desktop Installer** (`build_installer/output/BradyAI-Setup-2.0.0.exe`):

```powershell
powershell -ExecutionPolicy Bypass -File .\packaging\build_installer.ps1
```

*(Use `-SkipPyInstaller` when only Flutter UI files changed, or `-SkipUi` when only Python files changed.)*

**Android Release APK** (`mobile/build/app/outputs/flutter-apk/app-release.apk`):

```powershell
cd mobile
flutter build apk --release
```

---

## Repository Structure

| Path | Description |
| --- | --- |
| `agent/` | Main `BradyBrain` orchestrator and tool registrations |
| `config/` | Settings, prompts, and runtime preferences |
| `core/` | Agent loop, safety engine, `TaskStateLedger`, `SkillStore`, `RecallLite`, tool packs |
| `database/` | SQLite schema (`schema.sql`) |
| `intelligence/` | Gemini Live voice, Whisper STT, TTS, fast router, frame stream, local VLM hybrid client |
| `interfaces/` | FastAPI REST/WebSocket server (`api/`) and Windows host/widget/overlay (`windows_node/`) |
| `memory/` | Pooled SQLite access, CRUD, FTS5 hybrid search, bi-temporal helpers, audit pruning |
| `mobile/` | Flutter Windows Desktop & Android client (UI, QR scanner, file picker, Android widget) |
| `packaging/` | PyInstaller spec, Inno Setup installer script, icon generator, CDP launcher |
| `personalization/` | Preference learning and pending approval management |
| `tools/` | Browser tabs (CDP), UIA, GUI, screen vision, Paint, file/disk/duplicate, web digest, teaching mode |
| `tests/` | Automated unit, integration, safety, voice, and Phase 3 regression tests |

---

## Privacy & Safety

- `.env`, databases (`*.db*`), runtime preferences, logs, captures, ML weights, build artifacts, and installer binaries (`.exe` / `.apk`) are excluded from Git via `.gitignore` and blocked from PyInstaller bundles by the privacy guard.
- Private windows (password managers, incognito, banking, `.env`) are blacked out in screen snapshots and excluded from Recall Lite.
- Irreversible or external actions pause for explicit user approval before running.

---

<div align="center">

Built with Python, FastAPI, Flutter, Gemini, and Ollama.

</div>
