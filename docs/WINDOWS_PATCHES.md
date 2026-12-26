# Windows Compatibility & Custom Patches

This document outlines the patching architecture, policies, and list of compatibility patches maintained in SearXNG for Windows Next.

---

## 🎯 Purpose and Architecture

SearXNG upstream (`searxng/searxng`) is primarily developed for Linux/POSIX container environments. Running on Windows natively without Docker requires specific adaptations:
1. **POSIX Module Bypasses**: Substituting Unix-specific calls (`pwd`, `os.getuid`, etc.) with cross-platform fallbacks.
2. **Network & Concurrency Adjustments**: Windows-specific socket error codes (`WSAECONNRESET`, `WSAETIMEDOUT`), DNS pinning, and asyncio loop policies.
3. **GenAI Features**: Dedicated endpoints (`/api/retrieval`, `/deep_search`, `/scrape`, `json_lite`) and dedicated AI Search & Context Studio UI (`/`).

All modifications to upstream files are codified as **idempotent, atomic Python patches** in [`tools/apply-patches.py`](../tools/apply-patches.py). This ensures that upstream updates can be pulled cleanly without losing custom functionality.

---

## 🛡️ Source of Truth & Upstream Sync

- **Upstream Source**: `searxng/searxng` (official upstream)
- **Base Fork**: `mbaozi/SearXNGforWindows`
- **Sync Script**: `tools/sync-upstream.ps1` and GitHub Actions workflow `.github/workflows/upstream-sync.yml`
- **Tracked Version**: Resolved upstream commit SHA is stored in `UPSTREAM_VERSION.txt`.

### Upstream Sync Workflow

1. Fetch latest commits from `searxng/searxng` (or target ref).
2. Update `python/Lib/site-packages/searx` and related requirements.
3. Run `python tools/apply-patches.py` to re-apply all patches.
4. Run `tools/run-tests.ps1` to verify syntax and functionality.
5. Record the new commit SHA in `UPSTREAM_VERSION.txt`.

---

## 📋 Managed Patch Categories

| Severity | Description | Examples |
|---|---|---|
| **CRITICAL** | Required for server startup or UI unification on Windows | `valkeydb_pwd` (replaces Unix `pwd`), `webapp_ai_webui` (registers the unified AI-First WebUI) |
| **FEATURE** | GenAI retrieval features & rate/retry enhancements | `/scrape`, `json_lite`, `Retry-After` + CAPTCHA logging |
| **OPTIONAL** | Engine optimizations & default tuning | Default engine timeouts, Windows file paths, query-relevance boost |

---

## 🚦 Anti-Blocking Defenses (Max Resilience)

SearXNG for Windows Next layers several defenses against engine-side rate limits
(HTTP 429), IP blocks (403/405/503) and CAPTCHA/anti-bot walls (reCAPTCHA,
hCaptcha, Cloudflare Turnstile / JS challenge, DataDome, PerimeterX, Google sorry).
All of them are applied by `tools/apply-patches.py` and are active out of the box.

| Layer | What it does | Env / config |
|---|---|---|
| Browser TLS/HTTP2 fingerprint rotation | `curl_cffi` impersonates Chrome/Firefox/Safari/Edge; on 429/403 the profile is re-rolled for a single transparent retry (`network/network.py`, patch `network_resilience` v4) | automatic |
| Egress proxy pool | Round-robins outgoing engine requests across proxy URLs, penalizes blocked/dead proxies with exponential cooldown, and switches IP on 429/403/hard challenge | `config/proxy_pool.txt` (see `config/proxy_pool.example.txt`), or `SEARXNG_PROXY_POOL` / `SEARXNG_PROXY_FILE` |
| Anti-bot challenge detection | Recognizes Cloudflare, reCAPTCHA, hCaptcha, Turnstile, DataDome, PerimeterX and Google sorry pages at the network layer, suspends the engine with the CAPTCHA back-off instead of parsing junk (`network/network.py` + `network/raise_for_httperror.py`) | automatic |
| Retry-After aware suspension | Parses `Retry-After` (seconds or HTTP date), jitters it and applies to CAPTCHA/429/403 suspensions (`search/processors/online.py`) | automatic |
| Progressive 429 back-off | Escalating suspension (60s → 180s → configured) for repeated 429s without Retry-After | `search.suspended_times.*` in `config/settings.yml` |
| Per-engine pacing | Limits concurrent requests per engine and enforces a jittered minimum gap; the gap doubles on 429/CAPTCHA and decays after successes | `SEARXNG_ENGINE_CONCURRENCY` (default 2), `SEARXNG_ENGINE_MIN_GAP_MS` (default 120), `SEARXNG_ENGINE_MAX_GAP_MS` (default 2500) |
| Engine-specific fixes | Brave forced to HTTP/2, Mojeek long cooldown on IP-level 403, Qwant DataDome cookie reset, Google/Sogou CAPTCHA detection | automatic |
| Local rate limiter | `server.limiter: false` by default; `config/limiter.toml` passes localhost | `server.limiter` |
| Client-side retries | `tools/searxng_client.py` retries transient 429/502/503/504 with `Retry-After` and jittered backoff | automatic |

Quick start for IP rotation:

```bash
# Option A: file (auto-detected relative to the project root)
cp config/proxy_pool.example.txt config/proxy_pool.txt
# edit config/proxy_pool.txt and add one proxy URL per line

# Option B: environment
SEARXNG_PROXY_POOL="http://proxy1:8080,socks5h://proxy2:1080"
```

## 🛠️ Verification & Patch Commands

```powershell
# Check patch status without modifying files
.\python\python.exe tools\apply-patches.py --check

# Apply all patches with automated backup
.\python\python.exe tools\apply-patches.py

# Revert patches using backups
.\python\python.exe tools\apply-patches.py --revert

# Run test suite for patch idempotency and regression
.\python\python.exe tools\test_patches.py
```