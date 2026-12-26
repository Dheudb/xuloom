# Visual control on macOS

**English** · [简体中文](vision_zh.md)

Enable Vision with the official OpenAI connection. AnyDive plans from images without app launch mappings, control trees or OCR. It captures no images while idle in text mode. Text on screen cannot authorize actions.

## First request and waits

At startup the main process can read the saved key asynchronously when official Vision is enabled. An unused prefetched key expires after 90 seconds. Typing can start an authenticated WebSocket handshake without capturing a screen, sending text or requesting inference. A direct submission can connect while capturing the first frame. Stopping, changing settings or disabling Vision cancels warmup. Keychain can still prompt for access.

The model can batch predictable inputs for the same target. Each batch returns a fresh frame. An `observe` after input waits up to 250 ms. Immediately after `sleep` or `wait` it just captures a frame. For longer delays use an explicit wait. A standalone `observe` keeps the requested interval.

## Visual protocol

- Responses uses a persistent connection with `store=false`. Every 12 turns the client rebuilds context from the request, 12 recent text records and a current image. HTTPS fallback after disconnection is limited to requests whose execution has not started. Reconnecting never automatically replays completed commands. Different call IDs can still express the same intent.
- Desktop commands are plain text, one per line, with JSON-quoted strings. Local validation is the default. Test server grammar constraints with `ANYDIVE_DSL_GRAMMAR=lark`. A single-field function call provides compatibility. Streaming custom tools can execute complete leading `move`, `scroll`, `sleep` and annotation lines early. Remaining actions wait for full validation, including call ID and prefix checks. Preview, wrapped function calls and HTTPS disable early execution.
- Both axes run from 0 to 1000 relative to the upper-left corner of the current display. `display N` selects display N. `inspect X,Y,W,H` adds a high-resolution crop to the full frame. Each image includes pointer position and timestamps in milliseconds on the process monotonic clock.
- `move` and `drag` support `fast`, `balanced` and `deliberate`. Duration grows logarithmically with distance. The client smooths the path. Balance `down`, `up`, `keydown` and `keyup` or use `release`. Both `paste` and `type` inject Unicode and preserve the clipboard.
- `observe` waits and captures a new image. `sleep` takes milliseconds and `wait` an absolute time. Each wait is limited to five seconds. Annotations include `label`, `box`, `highlight`, `circle`, `line`, `arrow` and `clear`. The next decision uses the updated screen.
- `delete` with a quoted description marks the next destructive action. Coordinates alone cannot establish what a button deletes. Declining stops the remaining actions. Stop automation before switching to sensitive windows.

## Performance data

Preferences groups the last 200 turns in this process by model, effort and tier. P50 and P95 describe turn duration. Startup spans receipt of the text request to first capture, including client readiness. Connection time counts only the remaining wait. Write time ends at the local socket callback. Stages may overlap. First output and action readiness use streaming events and are unavailable over HTTPS. Token checks happen after responses, so the final request can exceed the budget. Standard price estimates cover short-context GPT-6.1 Sol input, cached input and output. Refer to your provider's published pricing and invoice for actual costs.

## Verification and signing

Run `npm run check` and `npm run smoke`. The `npm run pack:mac` script uses `ANYDIVE_SIGN_IDENTITY` or a unique Developer ID Application identity and saves its fingerprint in `dist/.anydive-identity`. An unavailable configured identity stops the build. If no identity exists and the prior build was ad hoc signed, the script continues with ad hoc signing. Updates can require new permissions. The script leaves certificates, trust and TCC unchanged.

After installation, run `node scripts/check-mac-access.js --frame --stream` to check capture and cropping. Diagnostics report dimensions, source and timing only. The optional `--test-openai-dsl` launch flag checks tool responses and receipts using saved official API settings and a generated white frame. It consumes API credits and cannot execute the returned actions.
