# Command wire feedback — 2026-12-09

Two observed gaps: compact default schemas dropped platform execution guidance; merged failed output could omit the true exception after the first 4000 bytes. Neither finding makes model-authored scientific/code errors framework defects.

The fix restores a compact host-specific command contract and attaches an actual bounded stdout EOF tail for failures, retaining independent stderr and primary byte cursors. Spilled receipt metadata keeps up to 600 characters from each stream. No shell rewriting, command replay, new dependencies, global prompt, default model request, or independent persistent state was added.

Eight new local regressions use the production engine, actual owned subprocesses, fake adapters and native OpenAI SDK/SSE MockTransport. Before the fix, five assertions failed and one test errored; the successful-output control passed. The additional one-byte failure-tail regression also failed before its boundary fix. After the fix all eight pass, including restored UTF-8/UTF-16 emoji tails and separate large stdout/stderr diagnostics. The expanded affected suite initially passed 88 tests; the additional one-byte regression is included in clean release validation.

Publication validation is recorded against the clean release commit in the packaged RELEASE.json and local build receipts, including lint/type checks, relevant Python modules, desktop logic, hidden window tests and actual bundled Python checks for Full/Core. These are offline framework checks, not new remote-model or scientific scores. macOS/Linux execution was not retested on physical hosts in this change; platform projection is covered locally.

Live benchmark workers are not restarted or patched in memory. Only future workers select tested source through the existing routing boundary, keeping concurrency two. The installed v0.2.35 resources remain intact while the live coordinator requires that baseline; release archives contain v0.2.36 independently.
