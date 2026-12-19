<div align="center">

<img src="packaging/Brady_logo.png" alt="Brady AI Logo" width="140" />

# BRADY AI

Your personal AI assistant for Windows and Android.

<p>
  <img alt="Platform" src="https://img.shields.io/badge/Windows%20%26%20Android-111827?style=flat-square" />
  <img alt="Backend" src="https://img.shields.io/badge/Python%20%2B%20FastAPI-1e293b?style=flat-square" />
  <img alt="Frontend" src="https://img.shields.io/badge/Flutter%20UI-334155?style=flat-square" />
</p>

</div>

---

## What is Brady?

Brady is a voice and chat assistant that runs on your Windows PC and connects to your Android phone. It can open apps, handle everyday tasks, manage files and documents, remember things you tell it, and work online (Gemini), offline (Ollama), or both.

---

## What It Can Do

- **Chat and Voice:** Talk naturally or type commands. Press `Alt+Space` anytime to open Brady on Windows.
- **Background Noise Filtering:** Wake-word mode is on by default, so Brady waits until you say "Brady" and ignores nearby conversations.
- **Easy Voice Stop:** Say "Brady stop" or "Brady shutdown" to turn off the mic immediately without turning off your PC.
- **Voice Lock:** Enroll your voice so Brady only responds to you.
- **PC and Browser Control:** Open apps, visit websites, arrange windows, take screenshots, and help fill forms.
- **Files and Documents:** Read PDF, Word, Excel, and PowerPoint files, update spreadsheets, and sort or rename folders with undo support.
- **Memory and Tasks:** Keep track of notes, reminders, projects, and to-do items.
- **Safe Approvals:** Brady asks for your permission before sensitive actions like locking your PC, moving files, or running risky clicks.
- **Phone Remote Control:** Chat with Brady, check tasks, toggle the mic, and approve actions right from your phone.

---

## Quick Start

### What You Need
- Windows 10 or 11 with Python 3.12+
- A Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey) (optional if using Ollama offline)
- Flutter SDK (only needed if you want to rebuild the desktop or phone app)

### 1. Install Packages

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 2. Create a `.env` File

Create a file named `.env` in the main project folder:

```env
GEMINI_API_KEY=your_gemini_api_key
BRADY_API_TOKEN=your_random_token
BRADY_API_HOST=0.0.0.0
BRADY_API_PORT=8765
```

You can generate a random token with:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

### 3. Start Brady

Launch the desktop app (server, tray icon, hotkey, and UI):

```powershell
.\launch_brady_desktop.ps1
```

Or run in the terminal:

```powershell
python main.py
```

---

## Connect Your Phone (Tailscale)

1. Install **Tailscale** on both your PC and Android phone and sign in with the same account.
2. On your PC, run `.\setup_phone_firewall.ps1` once as Administrator.
3. Open **Brady AI** on your PC, click the **Settings** gear icon, and copy the **Tailscale URL** (starts with `http://100.`) and **API Token**.
4. Open **Brady AI** on your phone, tap **Settings**, paste both values, tap **Test**, and tap **Save**.

Your Tailscale URL stays the same even when you switch Wi-Fi or mobile data. Just keep Tailscale on and run only one Brady app on your PC at a time.

---

## Build Standalone Apps

**Windows installer** (`build_installer/output/BradyAI-Setup-2.0.0.exe`):

```powershell
.\packaging\build_installer.ps1
```

**Android APK** (`mobile/build/app/outputs/flutter-apk/app-release.apk`):

```powershell
cd mobile
flutter build apk --release
```

---

## Privacy and Safety

- Your `.env` keys, database, logs, and photos stay on your PC and are excluded from Git.
- Sensitive actions pause for your approval before running.
- Only connect over your home Wi-Fi or a private Tailscale network.

---

<div align="center">

Built with Python, FastAPI, Flutter, Gemini, and Ollama.

</div>
