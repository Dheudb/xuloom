# Linux sandbox local acceptance — 2026-12-11

Environment: Ubuntu 22.04 x86_64, bubblewrap 0.6.1, CPython 3.12.16. Run as ordinary user chenbenteng in a dedicated test directory; no model providers or research tasks invoked.

- `test_execution_backends` + `test_linux_sandbox_diagnostics`: 22 tests, zero skips. Production file worker, command sessions and Python REPL; writable workspace, hidden outside input, symlink escape blocked, runtime write denied, host loopback unreachable, credential environment absent from `/proc`, cancellation of owned descendants, real launch self-check and failure classification.
- Baseline v0.2.42 with the new credential-environment and prompt-cancellation tests: both fail. Candidate passes. A launch-path check also fails on the old Windows-only runtime/edition assumptions and passes after the platform fix.
- Linux hidden desktop: Electron 44.7.0, non-root + Xvfb, Chromium sandbox retained. Real backend probe, forced refresh, default host mode, explicit workspace selection and return to host verified via the normal desktop bridge.
- Windows focused isolation/command regression: 33 tests passed, seven native Linux skips. Full/Core build, desktop logic and whole-suite results are retained in the packaged release validation receipt.

Default isolation remains off. Tool processes stay offline; host-side model transport is a separate boundary. Probe data is an in-memory 60-second cache, not a new persistent service or state store. No default Prompt or model calls added. The package builder is build-time code only.

This certifies the tested Linux host, not every kernel/container policy. macOS has no physical-machine acceptance in this round. Full local regression and installed-package validation must pass before publication; exact commit and file hashes are recorded by the release tooling.
