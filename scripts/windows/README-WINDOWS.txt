ClairSec for Windows
====================

Adversarial multi-agent security testing for FastAPI projects.

Requirements
  - Windows 10/11 (64-bit)
  - Python 3.11 (python.org, tick "Add to PATH"). Python 3.12+ is not supported.
  - Docker Desktop, running, for live scans. Without Docker you can still use the
    built-in demo projects (Demo mode) and recorded runs.
  - Internet on first start (installs the backend dependencies once).
  - Optional: MongoDB 7+ on localhost:27017. Without it ClairSec uses temporary
    in-memory storage and shows a "TEMPORARY STORAGE" badge.

Start
  Double-click  Start-ClairSec.bat
  The first start creates a private Python environment in %LOCALAPPDATA%\ClairSec (a few minutes). After that it
  starts in seconds. Closing the app stops the backend.

AI provider
  Open Settings -> AI provider. Choose a provider, paste its API key (or set a custom
  base URL), pick a model, press Test connection, then Save. Without a key ClairSec
  runs in offline demo mode and labels results that way.

Safety
  Imported projects run only inside a hardened Docker container with no route to your
  network. Only scan projects you own or are authorised to test.

Logs
  logs\backend.log and logs\backend.err.log
