# Execution and recovery contract

`QueryEngine.run()` returns `RunResult`; `submit_message()` emits the same receipt in the final event's `result`. Callers display `text` and inspect `ok`, `reason`, `persisted` and `execution_reason`. Text is not a completion protocol.

`RunResult.status` groups expected stops into `waiting_input`, `waiting_approval`, `busy`, `budget_exhausted` (including cost and turn limits) and `blocked`. The precise cause remains in `reason`. For consumers of the old three-state protocol, `legacy_status` preserves `completed`, `cancelled` and `crashed`. Worker registry rows use that protocol while the nested receipt carries both fields. For older saved receipts, fall back to `status` when `legacy_status` is absent.

`completed` requires both normal model-loop termination and a successful final checkpoint. Other reasons include `budget_exhausted`, `turn_limit`, `cancelled`, `api_error`, `stream_interrupted`, `tool_input_error`, `tool_protocol_error`, `workflow_incomplete`, `session_busy`, `session_conflict` and `persistence_error`. If the model finishes but the checkpoint fails, `execution_reason` preserves `completed`, while `ok=false` and `reason=persistence_error` prevent a success acknowledgement. Empty delegated results also fail explicitly.

Receipts include `session_id`, `agent_id` and `user_message_id`, populated by code. A delegated receipt's session is its owning conversation. Subagent transcript and parent registry writes must succeed before completion is announced. Failed registry writes restore the previous in-memory row. CLI, desktop, verification and planning consume the same engine receipt.

This is harness completion, not scientific acceptance. A successful receipt does not certify that a paper was read in full, a dependency was satisfied or a scientific result was validated. Domain runtimes retain those checks and their existing job/attempt records. This change adds no second domain scheduler and does not modify private Taiyi skills.

## Execution and permissions

Streaming and batched calls enter `core/tool_execution.py`, which invokes the same `PermissionManager.authorize()` for built-in tools, REPL and MCP. Mode-specific tool visibility remains an additional restriction, not an authorization grant.

Connected MCP tools enter the existing latent catalog in both CLI and desktop. `tool_search_tool` discovers and activates their detailed schemas for subsequent requests; activation does not authorize execution. Explicit role allowlists can load the specified tools directly. Desktop reload replaces connection wrappers while retaining activation for surviving names, and disabling removes both active and latent entries. Registration rejects conflicts with built-in active or latent tools before changing either catalog.

MCP arguments are validated locally against their declared JSON Schema before authorization or remote invocation, including nested constraints and local references. Direct wrapper calls validate as well. Invalid schemas/dialects fail explicitly; schema validation never fetches external reference URLs. Unresolvable references require a self-contained server schema. Validation errors use the existing input-repair receipt and omit argument values.

Plan mode disallows arbitrary REPL, command and MCP execution. Its narrow plan-file exception resolves the real target path. Full Access changes default approvals; it does not override explicit deny/ask rules or Plan restrictions. Matching explicit denies outrank asks, which outrank allows. The desktop bridge preserves mandatory asks even when Full Access is selected while a request is pending.

Before executing a tool, the engine saves its intent in the existing session metadata. After execution it saves the full tool receipt before notifying the UI. Atomic writes retry transient Windows sharing locks for a bounded period; persistent errors remain failures with the previous checkpoint preserved. Current-turn receipts are retained even for batches exceeding the recent-activity preview size. Recovery reuses receipts already saved for the same human turn, tool-call ID and arguments. Reusing an ID with different arguments is rejected.

If a process exits between intent and receipt or a handler is cancelled, the engine uses the read-only classification saved at dispatch, after hooks and argument normalization. A confirmed read-only interruption leaves no approval requirement for later writes. A missing classification or possible mutation keeps the effect uncertain. Read-only inspection remains available. A new mutation requires explicit approval even under Full Access. Inspect external state first because interruption cannot undo changes.

Approving an unrelated operation leaves the interrupted call protected. A separately approved retry with a new ID can close one unambiguous matching intent after success. Matching checks the tool, original inputs and effective inputs. The checkpoint records the original call as interrupted and the retry as successful. If saving fails, both possible effects remain uncertain.

When a summary replaces history, the engine marks receipts already represented in that history in the same checkpoint. Reload and resume keep these receipts for duplicate detection without injecting their full output again. A failed checkpoint restores the previous history and receipt flags together. For older checkpoints, only matching evidence in the session's registered conversation archives can suppress an otherwise missing result. Missing archives leave recovery conservative.

Before dispatching a mutation, the engine rechecks uncertain operations after hooks and authorization. A newly uncertain operation during approval triggers one fresh permission check. Further changes during that check block dispatch. Read-only inspection remains available.

While any public `engine.agents()` call is outstanding, `load_session()` raises `SessionBusyError`. Completion, failure and cancellation release the guard. User messages and settlement requests share a serialized mailbox update that checks capacity and the current queue before writing.

## Engine and desktop shutdown

CLI, desktop and programmatic callers use `QueryEngine.aclose()` for the same resource lifecycle. Concurrent close calls share one cleanup task; cancelling an awaiting caller does not cancel that cleanup. Closing stops active work and owned commands before the final checkpoint, then attempts all model-client, browser, LSP and MCP cleanup. A failed stop, checkpoint or cleanup raises an error and retains the root writer lease. After the cause is resolved, another `aclose()` retries; successful repeated closes do not repeat resource disposal. A child engine closes only its own command group and never releases the parent's lease or shared services.

A closing or closed engine rejects new model turns, authorized tools and worker launches before their side effects. A completed close cannot reacquire a lease by calling `persist_session_state()`. Create a fresh engine to resume. `stop` remains a cancellation operation and does not retire the engine, so the existing continue/edit flow remains available.

The desktop transport requests `shutdown` and waits for `{ "closed": true }` before ending stdin. A missing or non-boolean confirmation also fails the request. A shutdown error preserves the application window and unsent draft, reports the failure and permits retry; it is not treated as successful app exit. Normal EOF cleanup uses the same engine close path. Windows acceptance holds a real checkpoint handle without delete sharing to verify the full error/retain/release/retry/restart sequence without repeating a model request.

## Complete tool output

Built-in and MCP outputs use the existing `serialize_tool_result()` and session artifact directory. Oversized content is atomically archived in full. Inline results identify the archive, original size, preview size and truncation, with instructions to read more. Archive failure returns an error and keeps the original content instead of silently discarding it.

MCP text, non-text blocks and structured content are preserved in the complete result. Non-text data is serialized rather than automatically claiming that the selected model can interpret it. `file_read_tool` supports existing line pagination and bounded Unicode `char_offset`/`char_limit` pagination for very long single-line data. This uses the existing file-reading tool rather than a separate MCP paging service.

## Reproducible validation

Run from the repository root:

```powershell
python -m unittest discover -s tests -v
.\.venv-mcp\Scripts\python.exe -m unittest discover -s tests -v
```

The second command is this checkout's Python 3.12 environment with the optional MCP dependency; Python 3.9 runs skip unsupported MCP integration checks. Desktop tests run in isolated profiles with hidden windows. For an installed build, set `XULOOM_TEST_EXECUTABLE` to the stable executable and leave `XULOOM_PYTHON` unset.

| Audit items | Production changes and regression evidence |
| --- | --- |
| 1, 2, 7 | `run_result.py`, engine termination paths and agent transcript checks; `test_execution_contract.py`, `test_subagent_completion.py` |
| 3, 4, 8 | Permission precedence, Plan guard and desktop mandatory-ask handling; `test_permission_modes.py`, `test_execution_contract.py`, desktop permissions E2E |
| 5, 9 | Full MCP output and common archiving; long Unicode text, image and structured-tail markers, archive failure and exact paging round-trip in `test_execution_contract.py` |
| 6 | Extracted engine tool execution and receipts as functions/data; removed unused fork runner and duplicate tool-completion path; no additional manager/state machine |
| 10 | Machine-populated receipt bindings and the domain acceptance boundary documented above |
| 11 | `test_agent_faults.py`: six real worker lifecycles with deterministic model stand-ins, simultaneous start, mixed completion/API error/cancellation, exactly one terminal notification, followup, capacity release and owner shutdown |
| 12 | `test_crash_recovery.py`: actual subprocess exits after durable intent, after side effect and after saved result but before notification; recovery verifies no repeated side effect |
| 13 | `test_provider_contract.py`: actual OpenAI/Anthropic SDKs parse local HTTP/SSE fixtures for parallel calls, fragmented arguments, 429 retry, usage extras and output-limit continuation; lifecycle tests check provider/endpoint inheritance |
| 14 | Python 3.9 and 3.12 full suites, frontend build/unit tests and hidden source/installed Electron E2E; see the local validation record |

These are deterministic framework and protocol tests. They do not establish universal compatibility with every remote gateway or unattended scientific long-run reliability. A1.5 remote validation was explicitly excluded by the user. No private API credential is required by these tests.

## Command activity and local long-task acceptance

For PDFs, `pages` selects PDF pages; `offset/limit` always selects extracted **text lines**, matching text-file reads. Returned line ranges and continuation offsets refer to that extraction, including page headings. Text line windows may be combined with `pages`; keep that selection unchanged when following its returned cursor. Image delivery uses `pages` and rejects line parameters. On native document transports, requesting a text line window selects text extraction. PDF failures are structured `ok=false / is_error=true` receipts, preserved in model results, events and checkpoints. This replaces the earlier ambiguous interpretation of PDF `offset/limit` as page numbers; callers needing page selection should use `pages`. Text character pages cap oversized integer limits at 4000 and return the actual cursor.

On Windows, raw shell `command` strings containing CR/LF are rejected before a process starts, with `unsupported_multiline_shell` and `executed=false`. This also covers the legacy shell/background entry points. cmd may otherwise ignore a quoted program's later lines yet exit 0. Use literal `argv` for a multiline program argument or `argv=[python, "-"]` with UTF-8 stdin; neither path is rewritten. POSIX shell multiline input remains supported. Successful process exit still does not establish domain delivery or correctness.

The compact model-facing command contract preserves the foreground default, `command_id` requirements, stdin writes and the distinction between a response wait and a process deadline. Oversized integer `wait_ms` hints are capped at 120000 per response; agent `timeout_ms` hints are capped at 60000 and do not limit worker lifetime. Missing/null command waits still await foreground exit, zero explicitly yields, and `timeout_ms` on a command remains its independent optional runtime deadline. Invalid values and missing target IDs remain errors; cancellation never guesses which command to stop.

An identical text replacement is an explicit unchanged receipt only after the normal prior-read and version checks and confirmation that the exact target exists. It does not write, create a revision or emit a file-change event. Unknown names are not executed through fuzzy matching: repair suggestions may consider matching fields of currently eligible tools, while disabled tools and roles remain unavailable. These changes update tool contracts and error handling, without adding a global prompt or model supervisor.

Owned command snapshots expose `last_output_at` and `activity` (`elapsed_ms`, `output_idle_ms`, `output_bytes`, and `progress="unknown"`). Standard output/error pumps update activity; existing capability events deliver bounded updates. The desktop shows elapsed and quiet time with a local timer, without model polling. Silence and CPU activity do not establish useful task progress or a deadlock. No automatic timeout is added.

On restoration, existing output files provide recorded byte counts and output times; a previously running command remains interrupted, not reattached or replayed. Artifact and stage evidence continues to come from existing file/tool receipts; the application does not scan the whole workspace in the background.

`tests/test_long_task_integration.py` exercises real commands through the engine, explicit Stop delivery checks, repeated compaction and actual child-agent failure/restart. `tests/test_long_task_wire.py` uses a loopback HTTP/SSE server with the native SDK and real summary requests to exercise truncated streams and two compactions before restart. `desktop/tests/long-task.e2e.cjs` covers the hidden desktop command display and owned cancellation. These are deterministic local acceptance checks, not evidence of live-model scientific success.

## Foreground waiting and cosmetic compatibility

Omitted/null `command_tool.wait_ms` waits in code for foreground exit. An explicit zero yields immediately; a positive value bounds this response only. Open stdin yields by default for interaction. Durable new input or stop can wake the wait, preserving the same owned command ID. Cancelling a wait does not replay or replace its command; owned cancellation still uses the existing stop path.

Ordinary model calls accept only a unique exposed tool-name variant differing by case/underscores, and exact command actions surrounded by formatting characters. The original identity remains the receipt/replay key. Authorization, hooks, review scope and tool modes still use the registered handler. Literal sequence/continuation operations require exact names and action values. No shell program or argument list is inferred from an arbitrary string.

Historical projection and its recovery guarantees are described in [memory and compaction](memory-and-compaction.md). Full transcripts remain the source for forensic inspection; model-visible old receipts are references to evidence, not fresh execution.

History projection preserves real tool-call IDs, names and arguments, plus paired result envelopes/error flags. It never replaces an assistant tool call with receipt prose. If a text-only completion fabricates the host archive format for a call absent from the transcript, existing protocol repair rejects that completion and asks for a real native call. The fabricated text is retained as protocol-error evidence; it is never decoded into executable arguments or a replay. Quoted examples, user-supplied literals and references to genuine history remain ordinary text. This narrow protocol check does not establish domain delivery; explicit acceptance still uses existing Stop hooks/workflows.

## Empty-end recovery

A normal provider stop without visible text or a tool call is not completion. The engine checkpoints the original empty response and its private reasoning state, adds a short host continuation observation, and asks for the next step in the same task. Completed tool receipts stay in history and are not replayed. Recovery uses existing messages/transitions and `model_retry` events; it adds no default system-prompt paragraph or separate recovery store.

Repeated empty ends back off for 1, 2, 4, 8, 16 and then 30 seconds, without a new attempt cap. Stop and durable user input wake the wait. Existing turn, token and cost budgets still gate the next request. Failed checkpoints stop before another request. Normal answers, explicit refusal/content filtering, stream interruptions and permission denials retain their separate handling; this is not an acceptance rule for a research report.

The raw transcript keeps the response empty. A wire-only host marker allows plain OpenAI reasoning state to accompany its original connection/model on the next request; it is not presented as the model's answer. Native/signed state is not converted into answer text. Refusal deltas are visible provider output, not an empty answer to retry.

## Compact shell contract and failure tails

The actual default Full/Core tool schema retains the host shell boundary, not only the detailed discoverable definition. Windows uses one-line cmd.exe shell text with no assumed POSIX utilities/heredoc; literal multiline programs use argv or UTF-8 stdin. POSIX retains native /bin/sh multiline behavior. This is a short tool contract, not an extra system-prompt paragraph or automatic command translation.

Failed command feedback adds `stdout_tail` when the requested stdout page has more bytes or the caller requested stderr. This reads at most 4000 bytes from the actual existing output-file end (also bounded by the requested byte limit), including errors redirected through `2>&1`. The primary output page and its cursor stay unchanged. Separate stderr stays separate. UTF-8 continuation bytes and UTF-16 surrogate pairs are aligned at the start of tail pages.

When a large receipt is archived, inline diagnostic metadata retains the last 600 characters of each available stderr/stdout tail. Complete receipts retain the bounded tail plus the requested page; owned output files remain the source for further pages. Successful long output gains no failure tail. Restart reads existing files and does not persist a second diagnostic store or replay commands. These diagnostics expose observed failures, not a guarantee of a valid research result.

## Host process termination boundary

Main and ordinary child agents share pre-launch termination checks. `taskkill /PID`, PowerShell `Stop-Process -Id` / `spps`, and POSIX `kill` cannot target the engine process, its launcher/ancestors, or their process groups. PID lists, common nested shell wrappers, PowerShell EncodedCommand, and shell scripts passed through stdin are checked before launch. Name/filter-wide termination remains rejected. Dynamic PID expressions, excessively nested wrappers and failed ancestry lookup are rejected rather than guessed; use the existing owned `command_id` cancellation API.

Command feedback uses `protected_process_target` and `executed=false`. No process or command record is created by a rejected start. The failure receipt is preserved through the ordinary tool pipeline, so the parent/child can continue and retain completed work. Legacy foreground/background entry points use the same check; internal owned-handle cancellation bypasses agent command parsing and remains available. Unrelated explicit literal PID termination and read-only process inspection are retained.

The current ancestry is resolved only for termination commands: Windows uses the Toolhelp process snapshot, Linux reads /proc stat, and macOS/BSD uses a bounded ps query. There is no persistent PID registry or periodic scanning. This is accidental termination protection at supported command entry points, not a security sandbox for arbitrary interpreted programs, script files, plugins, external MCP services or untrusted code. Strong separation still requires the existing system execution isolation. Linux/macOS parsing and lookup branches have local tests; this release does not claim new physical macOS validation.

## Edit alignment and explicit text decoding

Fuzzy edit candidates with the same consistent line-anchor alignment are one target, even when their scan windows have different padding. Independent aligned locations, including overlapping real occurrences, remain ambiguous. Similarity thresholds are unchanged; this does not guess an absent old_string or perform a mutation on an uncertain match. A following line separator outside old_string remains outside the replacement. Actual CRLF is normalized for comparison; literal backslash escapes in source are not interpreted as line endings.

Text reads accept an optional encoding, defaulting to strict utf-8. Supported codecs are utf-8, utf-8-sig, ascii, gbk, cp936, gb18030, cp1252 and latin-1. Other codecs are explicitly rejected; the byte-based sparse line index requires ASCII-compatible newlines. This is not automatic encoding detection or error-replacement decoding. Line and character pages use the selected codec without rewriting source bytes; decoding failures report text_decode_error and do not record a new observed version. Line-range deduplication distinguishes codecs while retaining default range keys for old UTF-8 checkpoints.

A successful explicit line read records the current physical byte hash. Existing-file writes still require a prior read and unchanged bytes inside the mutation queue. A caller may deliberately rewrite in UTF-8 using the ordinary complete-write tool; original bytes remain in existing revision storage. Stale writes and actual duplicate edit locations stay rejected. FileEdit remains a UTF-8 text editor; explicit legacy-codec inspection does not silently change its write encoding. No separate recovery database or automatic model call is added.

## Shared platform execution and live ownership

CommandSessions, foreground BashTool and legacy background tasks use one stdlib-only spawn/stop backend. Command text keeps the existing native defaults (cmd on Windows; /bin/sh on POSIX); explicit argv remains literal. Shell argument construction is centralized, with native cmd quoting and encoded PowerShell command arguments. Ordinary program stdin remains data; supported interpreter stdin, including implicit and subsequent/split writes, is checked before delivery. These checks are accidental host-termination protection, not arbitrary-code isolation.

On Windows a minimal isolated Python launcher joins a kill-on-close Job before starting user code. A named event confirms attachment before the caller receives a live handle; cancellation cannot race an empty Job. The host retains the only Job handle, so host death terminates its members. The launcher adds a small per-command startup cost but no package dependency or model request. Job membership is retained after root exit until descendants stop. POSIX commands use a new session/process group, ignoring zombies when observing completion. Linux uses /proc; macOS/BSD uses bounded ps. Programs deliberately escaping the POSIX process group require system isolation for stronger containment. Restored records never acquire live termination authority from stored PIDs.

## Observed-file consistency

Read cache and write leases use resolved, normcase paths. Successful character pages record a stable full-file hash and version without claiming that every line was shown; failed or changing reads do not authorize mutations. Legacy saved cache keys are canonicalized on load. A changed symlink target does not inherit the previous target's read permission.

Text edits compare normalized line endings while publishing edits back into the original text, preserving its BOM and untouched mixed separators. File writes and undo copies validate the expected version immediately before publication, after revision preparation, temporary writes and fsync, and on Windows sharing-violation retries. Detected conflicts leave external bytes intact and return failure; create-only publication still cannot replace a competing file. Existing per-file OS leases coordinate cooperating harness writers. These are optimistic checks: an uncooperative writer can still race the final check/rename gap, so this is not a universal filesystem compare-and-swap transaction. No default prompt, dependency, model call or independent persistent registry is added.

## Long-task boundary checks

Local child messages are persisted in the existing parent registry before waking the child's existing input event. A foreground command wait yields its live command ID; the process is not cancelled or restarted. The next model boundary consumes and durably acknowledges the message, then clears the event. Waiting for owned child workers also yields to a delegated message. Before starting a tool, including after approval returns, actual pending parent instructions defer the old call. A settlement-only nudge still allows the current operation to finish safely. The send receipt rechecks worker liveness after saving; a worker that ended during the save requires explicit followup, with its queued message retained. Remote workers keep their existing transport inbox.

Cancellation is checked after final memory extraction and before the completion checkpoint. A late stop preserves generated text and tool receipts but returns `cancelled`, not `completed`.

Every request, including truncated-output recovery and fallback-model requests, respects the existing model output limit (`XULOOM_MODEL_MAX_OUTPUT_TOKENS` or the model limit table), in addition to remaining context and explicit task/delegation budgets. This does not add a cumulative retry or task time limit. The model table is not provider capability discovery: unknown models still require accurate configuration.

Command output cursors count bytes. `has_more=false` while `status=running` means there are currently no more bytes, not that the command finished. Use the same command ID to wait. Success requires `status=completed` and `exit_code=0`; reading complete JSON also requires every output page. These rules apply equally to Windows and POSIX commands.


## Five-pass lifecycle and recovery review

Cancelling `run()` or abandoning an active `submit_message()` consumer drains the same owned work as explicit stop, including foreground and background commands. Cleanup retains the busy boundary; it does not target unrelated host processes. A stop already draining that run is not awaited recursively from the cancelled run itself.

Command restoration validates saved identifiers and timestamp fields, skips malformed receipts with a diagnostic, and keeps the original files. Valid history still loads. Runtime process, monitor, lock and sandbox-launch objects are excluded from restoration; a saved running command becomes interrupted and never acquires authority to kill a stored PID.

Cancelling a child before its coroutine starts awaits an asynchronous cancellation-receipt callback. Receipt failures propagate through cancel/close; IDs with unsettled or failed receipts cannot be relaunched. Batch admission checks every ID before allocating any new worker. This uses transient task bookkeeping, not another persistent queue.

Reactive context-overflow recovery stages belong to one consecutive failure incident. A successful model response resets them; a later overflow can recover again. Continuous overflow still exhausts the existing staged recovery. Completed tools are not replayed, and existing cost/token budgets remain enforced.

## Continuation and worker delivery

The engine checks storage acknowledgements before continuing from grouped tool results, delegated messages and recovery requests for empty output, truncation or invalid tool calls. A rejected checkpoint ends the run with `persistence_error`. A write that already took effect on disk remains in place. Inspect existing effects before resuming. A worker only acknowledges a settlement nudge after saving the reply.

Cancellation covers workers waiting for a slot and workers cancelled before their first coroutine step. Until the callback and its write settle, the runtime withholds the cancellation report and blocks ID reuse. Final synthesis waits for pending writes. A failed write blocks completion, and an explicit cancel or close retries only that receipt. A failed child cleanup still allows the owner to drain its shell and active turn.

When changing sessions, live tasks, unresolved cancellation writes and open worker transports block the switch. A successful switch creates fresh runtime delivery queues and keeps the target session's saved worker registry. For `wait` and `resume_queue`, send either one `agent_id` or a nonempty `agent_ids` list. Omit both to select all eligible workers. Only never-started queued work is eligible for queue recovery.

Context compaction checks the active model's window on fallback. Native Responses state remains bound to the original model. A cyclic exception chain cannot keep the fallback error scan running indefinitely.

## Notebook edit targets

Read the notebook first. Replace and delete require an existing cell ID or a zero-based index string. To append, use `edit_mode=insert` with the last cell as the target and supply `cell_type`. Omitting the ID on insert places the new cell first. Converting a code cell to Markdown drops its execution count and outputs. Move any embedded attachments before converting a Markdown cell to code.

## Resuming compacted work

A summary checkpoint keeps the latest actual task and, if newer, its last steering message. When these fall outside the retained tail, they stay before the summary boundary in the local transcript. This preserves task IDs, review scope and receipt ownership across restarts without sending a second copy of the original message blocks. The existing summary references include the current task even when the session began with another task. Recovery uses real messages and never treats text in a summary as user authorization.

A native Responses worker followup restores the opaque context, compaction record and calibration. It validates the backend, route and anchor before replacing the saved worker transcript. A failed validation stops that invocation.

For an idle queued worker, `send` reports `awaiting_resume=true` and `requires_followup=false`. Use `resume_queue` to run the original assignment with its pending messages. A new followup clears the prior invocation's result and receipt in the active registry. A result check or cancellation of a never-submitted or closed worker stays local.

The engine checkpoints delivered team and background messages before sampling. Late cancellation keeps the generated response with a cancelled run status. A local exception while handling an existing assistant message returns `execution_error` and leaves paired tool results intact. An unpaired tool request may be removed without truncating unrelated history. Recording I/O errors return `persistence_error` after usage accounting. Neither path triggers model fallback.

## Tool ownership during streaming and recovery

OpenAI Chat streams can interleave argument fragments. An incomplete earlier call holds back later calls until assembly finishes. At the end of a stream, each missing call ID gets a local identifier shared by the assistant block and its result. Invalid JSON still follows normal validation. Concurrent requests with an ID already in use on the same engine do not start a second handler.

The stream reader, usage accounting and turn loop each own the tool tasks until handoff. Cancellation or an escaping exception cancels outstanding sibling coroutines and waits for their cleanup. Tools can already have changed files or contacted external systems. Cancellation cannot undo those effects.

The existing tool checkpoint distinguishes preparation from execution. Failure to save intent prevents dispatch. A failed receipt write restores the previous receipt list, keeps possible mutations uncertain and defers any dependent native continuation. On recovery, saved owner IDs and input digests must match the corresponding call. A legacy receipt without owner metadata can only match a unique call ID. Missing results join their original assistant's result group. A matching stream interruption notice already carries the saved result, so resuming does not copy that result into another recovery notice.

The provider request includes only calls paired with results in the immediately following result batch. Completed siblings survive an incomplete batch. When a batch repeats a call ID, only the first call and its corresponding result are sent to the provider. A later human message or assistant turn ends matching, even when the same call ID appears again. This filtering leaves saved history intact. Native continuations check the root declaration within the current human turn and verify ownership, argument digests and receipt evidence for each completed step before advancing.
