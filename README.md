# ClairSec — Adversarial Multi-Agent FastAPI Security Research Platform

> **Final presentation guide & user manual:** [`ClairSec_Final_Presentation_Guide.pdf`](ClairSec_Final_Presentation_Guide.pdf)
> (setup, 7-minute demo, GitHub URLs to import, offline fallback, troubleshooting, panel Q&A).
> Source: [`docs/v2/GUIDE.html`](docs/v2/GUIDE.html). Developer docs: [`docs/v2/`](docs/v2/).


ClairSec is an adversarial multi-agent security research platform for FastAPI applications. It pairs an autonomous adversarial testing pipeline with an isolated runtime environment and structured evaluation.

## Quick start on Windows (no build tools needed)

1. Install **Python 3.11** (python.org, tick "Add to PATH") and **Docker Desktop** (for live scans).
2. Download `ClairSec-Windows-<version>.zip` from the
   [Releases page](https://github.com/chiragk31/ClairSec/releases/latest) and unzip it.
3. Double-click **`Start-ClairSec.bat`**. The first start installs the backend dependencies once;
   after that it opens in seconds. Closing the app stops the backend.
4. Open **Settings -> AI provider**, choose a provider, paste your API key (or use a custom base URL),
   pick a model, press **Test connection**, then **Save**. Without a key ClairSec runs in labelled
   offline demo mode.

To build the package yourself: `powershell -ExecutionPolicy Bypass -File scripts\windows\Build-WindowsRelease.ps1`
(requires Flutter >= 3.44 with Windows desktop support). Output: `dist\ClairSec-Windows-<version>.zip`.

### AI providers

Settings -> AI provider supports Anthropic, OpenAI, Google Gemini, DeepSeek, Groq, OpenRouter, Mistral,
Together, xAI, local Ollama, any **custom OpenAI-compatible base URL** (with its own API key), and an
offline demo mode. Models can be fetched from the provider or typed in. Remote providers send project
code and findings to that provider, so they require an explicit opt-in. API keys are stored in
`~/.clairsec/llm_config.json` (owner-only permissions where the OS supports it; see
[`docs/SECURITY.md`](docs/SECURITY.md) section 3a for the residual risk) and are never shown again or logged.

## Prerequisites

- **Python**: `3.11.x` (see `backend/.python-version`). Python 3.12 is not supported.
- **Flutter**: `>=3.44.0` with Dart `>=3.13.2 <4.0.0` (as recorded in `desktop/pubspec.lock`).
  Run `flutter upgrade` if your local Flutter SDK is below 3.44.0.
- **Docker**: Docker Desktop or Docker Engine running with Linux container support.
- **MongoDB**: MongoDB 7.0+ listening on `mongodb://localhost:27017` (configurable via `MONGODB_URL`).

## Architecture Overview

- `backend/`: FastAPI backend with container isolation, MongoDB persistence, and research agent orchestrators.
- `desktop/`: Flutter desktop application communicating over authenticated loopback HTTP/WebSocket with the backend.
- `docs/`: Comprehensive specifications, threat models, methodology, and phase definitions.

## Getting Started

### Backend

1. Create a Python 3.11 virtual environment:
   ```bash
   python -m venv venv
   # On Windows PowerShell:
   .\venv\Scripts\Activate.ps1
   ```
2. Install dependencies:
   ```bash
   pip install -r backend/requirements.txt
   pip install -r backend/requirements-dev.txt
   ```
3. Configure environment:
   ```bash
   cp backend/.env.example backend/.env
   # Fill in required values (MONGODB_URL, WORKSPACE_ROOT, LLM_API_KEY)
   ```
4. Run tests:
   ```bash
   cd backend
   pytest -m "not docker and not llm" -v
   ```

### Desktop

1. Verify Flutter version:
   ```bash
   flutter --version  # Must be >=3.44.0 (Dart >=3.13.2)
   ```
2. Fetch dependencies and run tests:
   ```bash
   cd desktop
   flutter pub get
   flutter analyze
   flutter test
   ```
