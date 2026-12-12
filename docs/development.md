# Development and verification

[Quick start](../README.md) · [中文快速开始](../README.zh-CN.md)

## Repository layout

| Path | Responsibility |
| --- | --- |
| `pulsedeck/runtime.py`, `pulsedeck/desktop.py` | Local lifecycle, exclusive binding, single-instance desktop shell |
| `pulsedeck/local_usage.py`, `pulsedeck/local_quota.py` | Incremental event accounting and local quota snapshots |
| `pulsedeck/codex_rpc.py` | Read-only Reset Credits query; other account access remains blocked |
| `codex_claude_usage_web.py` | Authenticated HTTP server, report composition and startup options |
| `pulsedeck/codex_reports.py` | Shared local Codex and Reset Credits reports, plus disabled legacy entry points |
| `codex_usage.py` | Standalone CLI, terminal reports, exports and compatibility imports |
| `claude_usage.py` | Claude usage metadata and local limit snapshots |
| `claude_usage_statusline.py` | Optional limit-capture bridge |
| `claude_usage_refresher.py` | Optional macOS/POSIX refresh automation |
| `codex_radar.py`, `isambard_status.py` | Public-source collection and caching |
| `usage_common.py` | Paths, atomic JSON writes, executable discovery and TLS configuration |
| `usage_sources.py` | Source selection, independent caches and read-only diagnostics |
| `dashboard_assets.py` | Load repository-owned templates and assets |
| `templates/` | Page markup |
| `static/` | Editable CSS/JavaScript, including progressive loading and Radar |
| `test_*.py` | Standard-library regression tests |

The source files are separated for editing, then assembled into authenticated
HTML responses at startup, with no frontend build step or public filesystem route.
The browser entry uses the Python standard library. Building the Windows EXE
requires the pinned desktop dependencies in `requirements-desktop.txt`; the
finished EXE includes them. Restart after edits. Keep the checkout together;
copying only an entry-point script is insufficient.

The desktop and browser servers import `pulsedeck.codex_reports` directly.
Keep terminal formatting and menu dependencies in `codex_usage.py`. The RPC
adapter formats credit details without importing the CLI.

The HTTP coordinator bounds distinct collectors and shares simultaneous
requests for the same report, including when its cache lifetime is zero.
The source cache shares individual results across reports. Its five-minute
Reset Credits lifetime also applies to failed reads. The local file index
independently reuses the latest history breakdown after checking file metadata.

## Tests

```sh
python3 -B -m unittest discover -v
python3 -B -m unittest test_codex_usage test_usage_sources test_dashboard_refresh -v
python3 -B -m unittest test_codex_radar -v
```

Node.js on PATH enables the JavaScript regression tests. Python marks those tests
skipped when Node is missing. CI installs Node and fails if any test is skipped.
The suite uses temporary files, synthetic usage/benchmark records, mocked upstream
responses and ephemeral loopback HTTP servers; it requires no account or network service.

CI exercises Python 3.10 and 3.14 on Linux, macOS and Windows. Platform-specific
background installation is optional; the dashboard and collectors remain portable.
Cross-platform CI results only become available after pushing the workflow.

After UI changes also check a narrow browser window, language switching, keyboard
navigation, loading/failure states and reduced-motion behavior. Automated tests
cover script syntax, progressive loading, request bounds and selected rendering;
they do not establish visual correctness on every browser.

## Behavior to preserve

- CLI entry points, report keys, API authentication and source privacy boundaries.
- Codex totals reconcile per-response usage with cumulative snapshot deltas; duplicate snapshots are not summed again.
- Claude duplicate identities are counted once, including across subagent files.
- File growth, truncation, replacement and deletion invalidate/reconcile caches.
- A source cache coalesces matching work without blocking unrelated sources.
- Disabled sources never start new collection work (already-running fetches may finish); `--check` never launches clients.
- Failed disk writes retain useful live results and clean up temporary files.
- Homepage degradation totals are read without recomputing component scores; zero and missing remain distinct.
- Radar refreshes require a complete 46-configuration total panel before replacing the snapshot.
- Old IQ/RadarBench caches are never displayed; only current degradation snapshots are fallback.
- Radar cards use a fixed score/150 bar scale in both languages; zero and missing scores differ.
- Transient network retries are bounded and interruptible; invalid pages are not retried immediately.
- Radar has no history charts, metric selectors or cost/time columns; local token history has its own daily chart.
- English is the initial UI language. Both pages use the shared preference helper and support Chinese.
- Windows listeners are exclusive; default-port conflicts may fall back to an OS-assigned port.
- Core collectors raise structured errors; only the CLI prints its error messages.
