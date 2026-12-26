# Windows client

**English** · [简体中文](windows_zh.md)

AnyDive sends mouse and keyboard input to the foreground application through Win32. Windows and macOS share the Electron interface, Pilot task loop and command validator. This guide covers Windows 11 x64.

## Installation and setup

In **Releases**, open the Windows x64 preview. Download the installer ending in `-win-x64-Setup.exe` and `SHA256SUMS.txt`. In PowerShell, run the following command in the download folder and compare the hash with the corresponding entry in the checksum file.

```powershell
Get-FileHash -Algorithm SHA256 -Path .\AnyDive-*-win-x64-Setup.exe
```

The preview is unsigned. Windows may display a publisher warning. Once you have verified the source and checksum, run the installer to install AnyDive for your account. If setup cannot open a file for writing, quit AnyDive from the tray and retry. If access remains blocked, verify the release ZIP, extract it to a new folder you can write to and run `AnyDive.exe`. Do not bypass device policy.

- Press **Ctrl + Space** or select the tray icon to show the bar. If that shortcut is taken, AnyDive tries **Alt + Space**. Settings shows the active shortcut.
- The interface defaults to English. Select **Settings → Preferences → Interface language → 简体中文** and save to switch to Simplified Chinese. Command language is independent.
- Choose a provider under **Settings → Connection**. Visual tasks send images of the current display or selected window to that provider. Check the target and visible content before submitting.

## Direct control and corrections

**Submitting a task allows immediate desktop input. Sending and deleting can happen without another AnyDive prompt.** Legacy preview preferences no longer apply. Check the recipient, focus and capture area first.

1. Open a blank document and select its window under **Entire desktop**.
2. Enter “Type Sample in the blank document, check the result and stop without saving.” Press **Enter** or select **Run**.
3. You can type a correction while the model thinks or acts. Desktop actions pause during editing. The model can keep thinking until you submit. Press **Enter** to replan using your correction, completed steps and the current screen.
4. When asked a question, choose an option or type a reply. You can submit another desktop instruction after a task finishes.

### Foreground and capture scope

**Entire desktop** uses screenshots and keyboard and mouse input, including when opening applications. AnyDive skips application discovery, installs no background service and requests no elevation. Capture protection hides the bar and annotations from model images and some screen recorders.

**Selected window**. Visual tasks send only the selected window image. Closing, minimizing, moving, resizing, losing focus or covering the click target stops the action. Select separate dialogs explicitly. Restarting restores desktop scope.

If Windows returns an empty image, the task pauses and capture stays limited to the selected window. Bring the window to the foreground, keep it visible and choose **Resume**. Some applications may still be unavailable.

Window selection limits capture and input. The application itself can still access files and the network. Use a regular application on an unlocked interactive desktop. Protected content or elevated windows may be unavailable.

### Pause and resume

Press **Esc** to pause. Choose **Resume**, type “continue” or add instructions. A second **Esc** within one second ends the session. Reopening the bar keeps the current task. In the default mode, large pointer movements can pause the task. Small bumps are tolerated. Drags and held modifiers use stricter checks. Resume or choose **End task** before switching targets. Locking Windows stops input. Resume manually after unlocking. Quitting or changing connection settings can discard the pending task. Completed actions cannot be undone automatically.

Before clicking, AnyDive checks the pointer position in physical pixels. If the pointer fails to reach the target, the client withholds the click and can take a new screenshot or pause. Some windows reject simulated input. Repeated clicks without visible progress can trigger closer inspection or a pause. The model can still select the wrong location in long tasks. Check the result before resuming, especially after submitting something.

After a connection failure, check the last visible result before resuming. The client can retry a transient request once with a fresh screenshot if no commands started streaming into execution. It keeps recent receipts, selected earlier inputs and short answers in memory. An input receipt cannot prove that a form was submitted. Changing the connection, clearing context or quitting can discard progress.

For DeepSeek and Kimi models recognized by name, Pilot detects up to 24 rectangular areas in the screenshot before compression. A center is a visual suggestion in the full view's 0–1000 coordinate system. It can miss borderless buttons or pick a decorative box. Pilot does not snap the pointer to the nearest suggestion. It checks for changes near an absolute click target before moving and observes the result before typing. This may require extra captures and model calls. If the first attempt to focus the target fails, restore the window and resume the same task.

## Trace

The bar shows live progress. After a pause, error or completion, expand **Trace** for model output, elapsed time and action counts.

| State | Meaning |
| --- | --- |
| Rejected | Validation failed. The affected line is highlighted when available. |
| Replanning | Pointer placement could not be verified. The click was withheld and the model receives a new image. |
| Executed | The listed steps completed, including waits and observations. Check the next image to verify the result. |
| Interrupted | Execution stopped. Review completed steps and partial text before resuming. |
| Answer | The model provided a text response. |

With a custom gateway, only an explicit `desktop` function call can request input in tool mode. Plain replies such as `press enter` appear as answers. If the gateway explicitly rejects tool options, AnyDive retries in text mode for that model. In text mode, a valid command batch can send input directly.

Batches have at most 16 lines. An `observe`, `inspect` or `display` ends a batch. When a reply predicts several batches, the client validates the groups, runs only the first and marks the remaining output as skipped. The next decision uses a fresh screenshot and execution receipt.

AnyDive checks the task budget after each gateway response and before sending input or requesting another turn. It counts the reported token total even when the breakdown is missing. If the total is unavailable, it adds the input and output counts. For missing counts, it reserves one token per UTF-8 byte of text and 4,096 per image. This estimate can differ from the provider's bill.

The in-memory trace shows the last 32 turns. Dismissing the answer or starting a new task clears the display. Recognized keys and addresses are masked. Commands, typed content and model replies can contain private information. Review them before sharing. See [Privacy and limits](../SECURITY.md).

## Local history

AnyDive keeps the last 50 tasks in encrypted local history by default. It falls back to memory if encryption is unavailable. History includes instructions, actions and replies. Screenshots and audio are excluded. Pause recording or clear saved history under **Settings → History**.

## Voice and connections

Text works without a microphone. For voice input, configure realtime speech in connection settings and allow microphone access for desktop apps. Audio goes to your speech provider. Transcripts and screenshots go to your vision provider, including custom gateways. Pausing may leave the microphone active. Use **Stop** to end listening.

Windows secure storage encrypts saved keys. The application stores addresses, model names and encrypted keys in your user profile. Saving a different gateway address clears its previous key. Keep personal settings, logs and screenshots of connection details out of submissions.

## Build and verification

Use Node.js 24. Run these commands in PowerShell from the repository's `anydive` directory.

```powershell
npm.cmd ci
npm.cmd run check
npm.cmd run smoke:windows
npm.cmd run smoke:win32 -- --capture-only
npm.cmd run pack:win:preview
```

- `npm.cmd start` runs the source. `dist` produces an unpacked folder, ZIP and installer under `dist`. Close any previous build using that output directory first. Without a signing certificate, artifacts are unsigned.
- `check` verifies formatting and runs automated tests. `smoke:windows` simulates services or input to test settings, task control, capture, trace and file readback. It cannot establish cloud authorization or microphone quality.
- `smoke:win32 -- --capture-only` verifies the process and capture of an isolated Electron window. Omitting `--capture-only` moves the real pointer, clicks a button located from pixels, clicks the test box, types English and Chinese and verifies that closing the target blocks further input. Use an idle interactive desktop.
- `dist\windows-preview.7\win-unpacked\AnyDive.exe --check-local-settings` checks local settings and credential readability. Provider access requires an actual request.
