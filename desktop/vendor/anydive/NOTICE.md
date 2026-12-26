# AnyDive 0.1.0

**English** · [简体中文](NOTICE_zh.md)

AnyDive is an independent derivative of two MIT-licensed projects. The combined copyright notices and permission terms are in [LICENSE](LICENSE).

| Source revision | Material used |
| --- | --- |
| [Opensky · 02b34a4](https://github.com/saadkamal/opensky/tree/02b34a43c2823c25ea7e3ffc92b19bca15911d7c) | Electron shell, desktop adapters, providers, localization, control review, tests, documentation and packaging. Copyright (c) 2026 Saad Kamal and Opensky contributors. |
| [Freefall · e927745](https://github.com/walidboulanouar/freefall/tree/e92774592e0f7502c630040acdf3fe2df6da1872) | Selected algorithms ported from Python to JavaScript. Copyright (c) 2026 Freefall contributors. |

## Freefall adaptations

- `src/freefall/safety/gate.py` → `app/freefall/safety.js` and `plan.js`. A subset of the shell input checks, key combinations, text checks and dry-run verdicts operates on the desktop action schema. The original model-based risk scorer and held-key state machine are absent.
- `src/freefall/capture/gate.py` → `app/freefall/change.js` and `app/gemini.js`. Compare 96 × 60 grayscale thumbnails using mean absolute difference. Electron handles image decoding. Byte-identical frames still use Opensky’s existing shortcut.
- `src/freefall/brain/loop.py` → `app/controls/guard.js`. Adapt the repeated-turn safeguard to individual actions with little screen progress. Keep the original exact-match retry protection and approval-time screen comparison.
- `src/freefall/redact.py` → `app/freefall/redact.js`. Scrub common credential patterns in model errors and bound the scan.
- `src/freefall/instant.py` → `app/commands.js`. Explicit notch units and repeat-distance commands. A completed local scroll expires after 15 seconds.

AnyDive uses its own application identifier, settings directory and icon. There is no upstream release feed or signing identity. Local service protocol fields remain compatible with Opensky. The desktop app accepts legacy environment settings when the corresponding ANYDIVE_* settings are absent.

The macOS packaging step removes user-specific build paths from the staged Tesseract WebAssembly modules and Koffi native module before signing. Installed dependencies remain unchanged.
