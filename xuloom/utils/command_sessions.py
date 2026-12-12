"""Owned command processes with UTF-8 stdin and lossless, paged disk output."""
import asyncio
import codecs
import json
import logging
import os
import time
import uuid
from pathlib import Path
from xuloom.utils.shell import output_encoding, reject_global_process_kill, validate_native_shell, shell_reads_stdin, command_reads_stdin
from xuloom.utils.owned_process import spawn_owned, tree_active, release_tree, stop_tree
from xuloom.utils.process_guard import ProcessTerminationDenied


class CommandStartError(OSError):
    """A launch failed before a process existed, so there is nothing to replay."""

    def __init__(self, code, detail):
        super().__init__(detail)
        self.code = code


class CommandInputDeliveryError(ValueError):
    def __init__(self, identity, detail):
        super().__init__(detail)
        self.identity = identity


class CommandSessions:
    OUTPUT_LIMIT = 50 * 1024 * 1024
    OUTPUT_DRAIN_TIMEOUT = 2
    RUNTIME_FIELDS = frozenset({"process", "monitor", "input_lock", "sandbox_launch", "_output_notification_at", "_shell_input"})

    def __init__(self, root, on_status=None):
        self.root = Path(root).resolve()
        self.records = {}
        self.on_status = on_status
        self.execution_sandbox = None

    def _get(self, identity, owner):
        row = self.records.get(identity)
        if not row or row["owner"] != owner:
            raise ValueError("Unknown command in this agent session")
        return row

    async def start(self, *, argv=None, command=None, cwd, owner, stdin=None, keep_stdin_open=False, timeout_ms=None):
        if bool(argv) == bool(command):
            raise ValueError("Provide either argv or command")
        if argv and (not isinstance(argv, (list, tuple)) or not all(isinstance(v, str) and "\x00" not in v for v in argv)):
            raise ValueError("argv must contain strings without NUL")
        if timeout_ms is not None and (isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or timeout_ms <= 0):
            raise ValueError("timeout_ms must be a positive integer or null")
        try:
            reject_global_process_kill(command=command, argv=argv, stdin=stdin)
        except ProcessTerminationDenied as error:
            raise CommandStartError(error.code, str(error)) from error
        try:
            validate_native_shell(command)
        except ValueError as error:
            raise CommandStartError("unsupported_multiline_shell", str(error)) from error
        if not Path(cwd).is_dir():
            raise CommandStartError("working_directory_unavailable", "The requested working directory is not an accessible directory.")
        self.root.mkdir(parents=True, exist_ok=True)
        identity = "cmd-" + uuid.uuid4().hex
        options = {"cwd": cwd, "stdin": asyncio.subprocess.PIPE, "stdout": asyncio.subprocess.PIPE,
                   "stderr": asyncio.subprocess.PIPE, "env": {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}}
        launch = None
        try:
            if self.execution_sandbox and self.execution_sandbox.enabled:
                launch = self.execution_sandbox.prepare(argv=argv, command=command, cwd=cwd, timeout_ms=timeout_ms)
                if launch.environment is not None:
                    options["env"] = launch.environment
                process = await spawn_owned(argv=launch.argv, **options)
            else:
                process = await spawn_owned(argv=argv, command=command, **options)
        except OSError as error:
            if launch:
                launch.close()
            code = "executable_not_found" if isinstance(error, FileNotFoundError) else "process_launch_denied" if isinstance(error, PermissionError) else "process_launch_error"
            if not Path(cwd).is_dir():
                code = "working_directory_unavailable"
            raise CommandStartError(code, str(error)) from error
        except BaseException:
            if launch:
                launch.close()
            raise
        row = {"id": identity, "owner": owner, "cwd": str(Path(cwd).resolve()), "argv": argv,
               "command": command, "status": "running", "exit_code": None, "started_at": int(time.time() * 1000),
               "last_output_at": None, "stdout_bytes": 0, "stderr_bytes": 0,
               "stdin_open": True, "process": process, "input_lock": asyncio.Lock(), "sandbox_launch": launch}
        self.records[identity] = row
        async def pump(stream, name):
            size = 0
            killer = None
            try:
                with (self.root / (identity + "." + name)).open("wb") as output:
                    while True:
                        chunk = await stream.read(65536)
                        if not chunk:
                            break
                        if killer is not None:
                            continue  # Drain the pipe while the owned process tree is stopping.
                        if size + len(chunk) > self.OUTPUT_LIMIT:
                            row["status"] = "output_limit"
                            killer = asyncio.create_task(self._kill(row))
                            continue
                        output.write(chunk)
                        output.flush()
                        size += len(chunk)
                        row[name + "_bytes"] = size
                        row["last_output_at"] = int(time.time() * 1000)
                        if row["last_output_at"] - row.get("_output_notification_at", 0) >= 1000:
                            row["_output_notification_at"] = row["last_output_at"]
                            self._notify(row)
            except OSError as error:
                row["status"] = "storage_error"
                row["output_error"] = str(error)
                killer = killer or asyncio.create_task(self._kill(row))
                while await stream.read(65536):
                    pass
            finally:
                if killer:
                    await killer
        pumps = [asyncio.create_task(pump(process.stdout, "stdout")), asyncio.create_task(pump(process.stderr, "stderr"))]
        async def wait_exit():
            # Process.wait() may wait for inherited pipes after the actual child has exited.
            while tree_active(process):
                if process.returncode is not None:
                    row.setdefault("root_exited_at", int(time.time() * 1000))
                    row["root_exit_code"] = process.returncode
                await asyncio.sleep(.05)
        async def monitor():
            try:
                await asyncio.wait_for(wait_exit(), None if timeout_ms is None else timeout_ms / 1000)
            except asyncio.TimeoutError:
                row["status"] = "timed_out"
                await self._kill(row)
            except asyncio.CancelledError:
                row["status"] = "interrupted"
                await self._kill(row)
                raise
            finally:
                try:
                    failures = await asyncio.wait_for(asyncio.gather(*pumps, return_exceptions=True), self.OUTPUT_DRAIN_TIMEOUT)
                except asyncio.TimeoutError:
                    failures = []
                    row["output_complete"] = False
                    row["output_error"] = "The process exited but inherited output pipes did not close; output may be incomplete."
                    if row["status"] == "running":
                        row["status"] = "output_incomplete"
                    transport = getattr(process, "_transport", None)
                    if transport is not None:
                        transport.close()
                if any(isinstance(error, BaseException) for error in failures):
                    row["status"] = "storage_error"
                    row["output_error"] = "; ".join(str(error) for error in failures if isinstance(error, BaseException))
                release_tree(process)
                row["exit_code"] = process.returncode
                row["stdin_open"] = False
                if row["status"] == "running":
                    row["status"] = "completed" if process.returncode == 0 else "failed"
                row["finished_at"] = int(time.time() * 1000)
                if launch:
                    launch.close()
                    if launch.cleanup_issues:
                        row["cleanup_issues"] = launch.cleanup_issues
                try:
                    self._save(row)
                except OSError as error:
                    row["status"] = "storage_error"
                    row["persistence_error"] = str(error)
        row["monitor"] = asyncio.create_task(monitor())
        try:
            await self.write(identity, owner, stdin or "", eof=not keep_stdin_open)
        except (ValueError, OSError, asyncio.TimeoutError) as error:
            await self.cancel(identity, owner)
            raise CommandInputDeliveryError(identity, str(error)) from error
        except BaseException:
            await self.cancel(identity, owner)
            raise
        try:
            self._save(row)
        except BaseException:
            await self.cancel(identity, owner)
            raise
        return identity

    async def _kill(self, row):
        process = row["process"]
        if row.get("sandbox_launch"):
            row["sandbox_launch"].cancel()
        await stop_tree(process)

    async def write(self, identity, owner, text="", eof=False):
        row = self._get(identity, owner)
        async with row["input_lock"]:
            if row["status"] != "running" or not row["stdin_open"]:
                raise ValueError("Command stdin is closed")
            stream = row["process"].stdin
            if text and (shell_reads_stdin(row.get("argv")) or command_reads_stdin(row.get("command"))):
                candidate = row.get("_shell_input", "") + text
                if len(candidate) > 1024 * 1024:
                    raise ValueError("Shell input check exceeds 1 MiB; use an explicit script file instead.")
                reject_global_process_kill(argv=row.get("argv"), command=row.get("command"), stdin=candidate)
                row["_shell_input"] = candidate
            try:
                if text:
                    stream.write(text.encode("utf-8"))
                    await asyncio.wait_for(stream.drain(), 30)
                if eof:
                    stream.close()
                    row["stdin_open"] = False
            except (BrokenPipeError, ConnectionResetError):
                row["stdin_open"] = False
                if text:
                    raise ValueError("Command exited before accepting stdin")

    async def poll(self, identity, owner, wait_ms=0):
        row = self._get(identity, owner)
        task = row.get("monitor")
        if task and not task.done() and (wait_ms is None or wait_ms):
            await asyncio.wait([task], timeout=None if wait_ms is None else wait_ms / 1000)
        return self.snapshot(row)

    def read(self, identity, owner, stream="stdout", offset=0, max_bytes=4000):
        if stream not in {"stdout", "stderr"} or offset < 0 or max_bytes < 4:
            raise ValueError("Invalid output stream, offset or page size")
        row = self._get(identity, owner)
        path = self.root / (identity + "." + stream)
        size = path.stat().st_size if path.exists() else 0
        if offset > size:
            raise ValueError("Output offset exceeds current output size")
        data = b""
        encoding = "utf-8"
        if path.exists():
            with path.open("rb") as handle:
                encoding = output_encoding(handle.read(65536))
                handle.seek(offset)
                data = handle.read(max_bytes)
        decoder = codecs.getincrementaldecoder(encoding)("replace")
        terminal = row["status"] != "running" and offset + len(data) == size
        text = decoder.decode(data, final=terminal)
        if offset == 0 and encoding.startswith("utf-16") and text.startswith("\ufeff"):
            text = text[1:]
        consumed = len(data) - len(decoder.getstate()[0])
        return {"stream": stream, "encoding": encoding, "text": text, "offset": offset, "next_offset": offset + consumed,
                "total_bytes": size, "eof": row["status"] != "running" and offset + consumed == size,
                "has_more": offset + consumed < size}

    def feedback(self, identity, owner, snapshot, stream="stdout", offset=0, max_bytes=4000):
        self._get(identity, owner)
        sizes = {name: (self.root / (identity + "." + name)).stat().st_size
                 if (self.root / (identity + "." + name)).exists() else 0 for name in ("stdout", "stderr")}
        snapshot["streams"] = {name: {"total_bytes": size} for name, size in sizes.items()}
        snapshot["output"] = self.read(identity, owner, stream, offset, max_bytes)
        argv = snapshot.get("argv") or []
        arguments = [arg for index, arg in enumerate(argv[1:], 1)
                     if argv[index - 1] not in {"-c", "/c", "/C", "-Command", "-EncodedCommand"}]
        if snapshot.get("status") == "failed" and any(
            arg in {"|", "||", "&&", ";", ">", ">>", "<", "2>&1", "2>"}
            or (not any(char.isspace() for char in arg) and ("*" in arg or "?" in arg)) for arg in arguments
        ):
            snapshot["shell_syntax_hint"] = (
                "argv passed every argument literally; pipes, redirects and globs were not expanded. "
                "If shell syntax was intended, use command with the complete shell text. "
                "This process already ran: inspect its result before retrying."
            )
        if stream != "stderr" and sizes["stderr"]:
            # Keep control JSON on stdout intact. A bounded tail exposes the
            # actual exception instead of requiring another diagnostic call.
            snapshot["stderr"] = self._tail(identity, owner, "stderr", sizes["stderr"], max_bytes)
        if (snapshot.get("status") in {"failed", "error", "cancelled", "interrupted", "timed_out",
                "output_limit", "storage_error", "output_incomplete"} and sizes["stdout"] and
                (stream != "stdout" or snapshot["output"]["has_more"])):
            # Redirection (2>&1), or the program itself, can put the exception on
            # stdout. Preserve the requested page; expose a bounded real EOF tail.
            snapshot["stdout_tail"] = self._tail(identity, owner, "stdout", sizes["stdout"], min(max_bytes, 4000))
        return snapshot

    def _tail(self, identity, owner, stream, size, max_bytes):
        start = max(0, size - max_bytes)
        with (self.root / (identity + "." + stream)).open("rb") as handle:
            prefix = handle.read(4)
            if prefix.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
                start += start % 2
                if start:
                    handle.seek(start)
                    unit = int.from_bytes(handle.read(2), 'little' if prefix.startswith(codecs.BOM_UTF16_LE) else 'big')
                    if 0xDC00 <= unit <= 0xDFFF:
                        start += 2  # Do not begin with the low half of a surrogate pair.
            elif start:
                handle.seek(start)
                for byte in handle.read(3):
                    if byte & 0xC0 != 0x80:
                        break
                    start += 1
        return self.read(identity, owner, stream, start, max(4, size - start))

    async def cancel(self, identity, owner):
        row = self._get(identity, owner)
        if row.get("process") and tree_active(row["process"]):
            if row["status"] == "running":
                row["status"] = "cancelled"
            await self._kill(row)
        if row.get("monitor"):
            await asyncio.shield(row["monitor"])
        return self.snapshot(row)

    @staticmethod
    def snapshot(row):
        result = {k: v for k, v in row.items() if k not in CommandSessions.RUNTIME_FIELDS}
        now = row.get("finished_at") or int(time.time() * 1000)
        started = row.get("started_at", now)
        result["activity"] = {"elapsed_ms": max(0, now - started),
            "output_idle_ms": max(0, now - (row.get("last_output_at") or started)),
            "output_bytes": row.get("stdout_bytes", 0) + row.get("stderr_bytes", 0), "progress": "unknown"}
        return result

    def _notify(self, row):
        if self.on_status:
            try:
                snapshot = self.snapshot(row)
                self.on_status({k: snapshot[k] for k in ("id", "owner", "status", "exit_code", "started_at", "last_output_at", "activity") if k in snapshot})
            except Exception as error:
                row["notification_error"] = str(error)

    def _save(self, row):
        from xuloom.core.storage import atomic_json
        try:
            atomic_json(self.root / (row["id"] + ".json"), self.snapshot(row))
        except OSError as error:
            row["status"] = "storage_error"
            row["persistence_error"] = str(error)
            raise
        self._notify(row)

    def restore(self):
        if not self.root.exists():
            return
        for path in self.root.glob("cmd-*.json"):
            try:
                row = json.loads(path.read_text(encoding="utf-8"))
                if (not isinstance(row, dict) or row.get("id") != path.stem
                        or len(path.stem) != 36 or any(c not in "0123456789abcdef" for c in path.stem[4:])
                        or not isinstance(row.get("owner"), str) or not row["owner"]
                        or not isinstance(row.get("status"), str) or type(row.get("started_at")) is not int
                        or any(row.get(key) is not None and type(row[key]) is not int
                               for key in ("finished_at", "last_output_at", "exit_code"))):
                    raise ValueError("Malformed command receipt")
                # Saved identifiers are evidence only, never live process authority.
                row = {key: value for key, value in row.items() if key not in self.RUNTIME_FIELDS}
                if row.get("status") == "running":
                    row["status"] = "interrupted"
                row.setdefault("last_output_at", None)
                for stream in ("stdout", "stderr"):
                    output = self.root / (row["id"] + "." + stream)
                    stat = output.stat() if output.is_file() else None
                    row[stream + "_bytes"] = stat.st_size if stat else 0
                    if stat and stat.st_size:
                        row["last_output_at"] = max(row["last_output_at"] or 0, int(stat.st_mtime * 1000))
                row["stdin_open"] = False
                self.records[row["id"]] = row
            except (ValueError, OSError):
                logging.getLogger(__name__).warning("Skipping unreadable command receipt %s; original retained", path.name)
                continue

    def has_active(self, owner=None):
        return any((owner is None or row["owner"] == owner) and
                   (row.get("process") and tree_active(row["process"]) or
                    row.get("monitor") and not row["monitor"].done()) for row in self.records.values())

    async def close(self, owner=None):
        results = await asyncio.gather(*(self.cancel(row["id"], row["owner"]) for row in list(self.records.values())
            if (owner is None or row["owner"] == owner) and
            (row.get("process") and tree_active(row["process"]) or row.get("monitor") and not row["monitor"].done())), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
