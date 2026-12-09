"""Native shell identity, output decoding and cleanup for owned processes."""
import asyncio
import codecs
import locale
import os
import re
import shlex
import signal
import subprocess


def reject_global_process_kill(command=None, argv=None):
    """Reject common name/filter-wide cleanup commands, not a shell sandbox.

    Internal cancellation uses an owned process handle/PID and bypasses this
    agent-command check. Explicit PID commands remain ordinary tool calls.
    """
    def broad(tokens, depth=0):
        if not tokens or depth > 8:
            return False
        executable = tokens[0].strip("\"'").replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")
        arguments = " ".join(tokens[1:])
        if executable in {"killall", "pkill"}:
            return True
        if executable == "taskkill":
            return bool(re.search(r"(?i)/(?:im|fi)\b", arguments))
        if executable == "stop-process":
            return bool(re.search(r"(?i)-name\b", arguments)) or not re.search(r"(?i)-id\b", arguments)
        if executable in {"cmd", "powershell", "pwsh", "sh", "bash"}:
            for index, token in enumerate(tokens[1:], 1):
                if token.lower() in {"/c", "/k", "-command", "-c"}:
                    script = " ".join(tokens[index + 1:])
                    if len(script) > 1 and script[0] == script[-1] and script[0] in "\"'":
                        script = script[1:-1]
                    return scan(script, depth + 1)
        return False

    def scan(text, depth=0):
        try:
            lexer = shlex.shlex(text, posix=False, punctuation_chars=";&|\n")
            lexer.whitespace_split = True
            lexer.commenters = ""
            group = []
            for token in lexer:
                if token and all(char in ";&|\n" for char in token):
                    if broad(group, depth):
                        return True
                    group = []
                else:
                    group.append(token)
            return broad(group, depth)
        except ValueError:
            return False  # Invalid shell quoting is handled by the real shell.

    if broad(list(argv)) if argv else scan(str(command or "")):
        raise PermissionError("Name/filter-wide process termination can stop other conversations or the host. "
            "Nothing was started. Stop your own job with command_tool action=cancel and its command_id.")


def validate_native_shell(command):
    """cmd /c can silently stop at a newline inside a quoted program."""
    if os.name == "nt" and command and ("\n" in command or "\r" in command):
        raise ValueError("Windows cmd command text cannot contain line breaks; no process was started. "
                         "Use command_tool argv with a multiline argument, or argv=[python, '-'] and exact stdin for Python code.")


def shell_guidance(*, compact=False):
    if os.name == "nt":
        if compact:
            return "Windows cmd.exe: one-line shell text, no POSIX utilities/heredocs. Multiline code: argv or UTF-8 stdin. "
        return ("The actual shell is Windows cmd.exe, NOT Bash or PowerShell. Use cmd syntax; "
                "mkdir -p, heredocs and Unix quoting are not supported. "
                "Prefer command_tool with argv and UTF-8 stdin for multiline code. ")
    if compact:
        return "Native /bin/sh; multiline shell text allowed. Use argv/stdin for literal code. "
    return "Commands use the native /bin/sh shell. Prefer command_tool argv for exact arguments. "


def process_options():
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def output_encoding(data, *, final=False):
    if data.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    if data.startswith(codecs.BOM_UTF16_LE):
        return "utf-16-le"
    if data.startswith(codecs.BOM_UTF16_BE):
        return "utf-16-be"
    try:
        codecs.getincrementaldecoder("utf-8")("strict").decode(data, final=final)
        return "utf-8"
    except UnicodeDecodeError:
        if os.name == "nt":
            import ctypes
            for page in (ctypes.windll.kernel32.GetConsoleOutputCP(), ctypes.windll.kernel32.GetOEMCP(),
                         ctypes.windll.kernel32.GetACP()):
                if page and page != 65001:
                    encoding = "cp" + str(page)
                    try:
                        codecs.getincrementaldecoder(encoding)("strict").decode(data, final=final)
                        return encoding
                    except (UnicodeError, LookupError):
                        pass
        return locale.getpreferredencoding(False) or "utf-8"


def decode_output(data):
    return data.decode(output_encoding(data, final=True), errors="replace")


async def terminate_process_tree(process):
    if process is None or process.returncode is not None:
        return
    if os.name == "nt":
        killer = await asyncio.create_subprocess_exec("taskkill", "/PID", str(process.pid), "/T", "/F",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW)
        await killer.wait()
        if process.returncode is None:
            try: process.kill()
            except ProcessLookupError: pass
    else:
        try: os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError: pass
    await process.wait()
