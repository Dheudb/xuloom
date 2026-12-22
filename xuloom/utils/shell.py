"""Native shell identity, output decoding and cleanup for owned processes."""
import codecs
import locale
import os
from os import environ
from pathlib import Path
import re
import shlex
import subprocess
from xuloom.utils.process_guard import ProcessTerminationDenied, UnscopedTerminationDenied, reject_protected_termination


def shell_reads_stdin(argv, _depth=0):
    """Identify interpreter input, never scan stdin belonging to a normal program."""
    if not argv or _depth > 8:
        return False
    name = os.path.basename(argv[0].strip("\"'").replace('\\', '/')).lower().removesuffix('.exe')
    args = [arg.lower() for arg in argv[1:]]
    if name in {'cmd', 'powershell', 'pwsh', 'sh', 'bash', 'zsh', 'dash', 'ksh'}:
        for index, arg in enumerate(args, 1):
            if arg in {'/c', '/k', '-command', '-c', '-lc', '-ic'} and index+1 < len(argv):
                script = ' '.join(argv[index+1:])
                if script == '-':
                    return True
                try:
                    if len(script)>1 and script[0]==script[-1] and script[0] in "\"'":
                        script = script[1:-1]
                    return shell_reads_stdin(shlex.split(script, posix=False), _depth+1)
                except ValueError:
                    return False
    if name in {'powershell', 'pwsh'}:
        for flag in ('-command', '-c', '-file'):
            if flag in args:
                return args[args.index(flag)+1:] == ['-']
        return not any(arg in {'-enc', '-encodedcommand', '-commandwithargs'} for arg in args)
    if name in {'sh', 'bash', 'zsh', 'dash', 'ksh'}:
        if any(arg.startswith('-') and 'c' in arg[1:] for arg in args):
            return False
        return not any(not arg.startswith('-') and arg != '-' for arg in args)
    return name == 'cmd' and not any(arg in {'/c', '/k'} for arg in args)


def command_reads_stdin(command):
    try:
        return shell_reads_stdin(shlex.split(command or '', posix=False))
    except ValueError:
        return False


def shell_executable(*, isolated=False):
    """Match the launcher. OS isolation uses fixed interpreters regardless of host preferences."""
    if isolated:
        return "cmd.exe" if os.name == "nt" else "/bin/sh"
    selected = environ.get("XULOOM_SHELL")
    if selected:
        if not Path(selected).is_absolute():
            raise ValueError("XULOOM_SHELL must be an absolute path to a shell executable.")
        return selected
    return environ.get("COMSPEC", "cmd.exe") if os.name == "nt" else "/bin/sh"


def shell_label(*, isolated=False):
    executable = shell_executable(isolated=isolated)
    if executable == "/bin/sh":
        return executable
    return executable.replace("\\", "/").rsplit("/", 1)[-1]


def shell_kind(*, isolated=False):
    label = shell_label(isolated=isolated).rsplit("/", 1)[-1].lower().removesuffix(".exe")
    return {"powershell": "PowerShell", "pwsh": "PowerShell", "bash": "Bash",
            "sh": "Sh", "cmd": "Cmd"}.get(label, "Shell")


def shell_argv(command, executable=None):
    """One platform command contract, shared by foreground and background tools."""
    executable = executable or shell_executable()
    name = os.path.basename(executable.replace('\\', '/')).lower().removesuffix('.exe')
    if name in {'powershell', 'pwsh'}:
        import base64
        return [executable, '-NoProfile', '-NonInteractive', '-EncodedCommand',
                base64.b64encode(command.encode('utf-16-le')).decode('ascii')]
    if name == 'cmd':
        return [executable, '/d', '/s', '/c', command]
    return [executable, '-c', command]


def reject_global_process_kill(command=None, argv=None, stdin=None):
    """Reject common name/filter-wide cleanup commands, not a shell sandbox.

    Internal cancellation uses an owned process handle/PID and bypasses this
    agent-command check. Explicit PID commands cannot target the host ancestry.
    """
    def broad(tokens, depth=0):
        if depth > 8:
            raise ProcessTerminationDenied("Shell nesting exceeds the process-target check; nothing was started.")
        if not tokens:
            return False
        executable = tokens[0].strip("\"'").replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")
        arguments = " ".join(tokens[1:])
        if executable in {"killall", "pkill"}:
            return True
        if executable == "taskkill" and re.search(r"(?i)/(?:im|fi)\b", arguments):
            return True
        if executable == "stop-process" and (re.search(r"(?i)-name\b", arguments) or not re.search(r"(?i)-id\b", arguments)):
            return True
        reject_protected_termination(executable, tokens[1:])
        if executable in {"cmd", "powershell", "pwsh", "sh", "bash", "zsh", "dash", "ksh"}:
            if stdin and shell_reads_stdin(tokens):
                return scan(stdin, depth + 1)
            for index, token in enumerate(tokens[1:], 1):
                if executable in {"powershell", "pwsh"} and token.lower() in {"-enc", "-encodedcommand"}:
                    import base64
                    try:
                        script = base64.b64decode(tokens[index + 1].strip("\"'"), validate=True).decode("utf-16-le")
                    except (ValueError, IndexError, UnicodeError) as error:
                        raise ProcessTerminationDenied("Encoded shell command could not be checked; nothing was started.") from error
                    return scan(script, depth + 1)
                if token.lower() in {"/c", "/k", "-command", "-c", "-lc", "-ic"}:
                    script = " ".join(tokens[index + 1:])
                    if script == "-":
                        script = stdin or ""
                    if len(script) > 1 and script[0] == script[-1] and script[0] in "\"'":
                        script = script[1:-1]
                    return scan(script, depth + 1)
                if executable in {"powershell", "pwsh"} and token.lower() == "-file" and tokens[index + 1:] == ["-"]:
                    return scan(stdin or "", depth + 1)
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

    if (broad(list(argv)) if argv else scan(str(command or ""))) or (argv and shell_reads_stdin(argv) and scan(stdin or "")):
        raise UnscopedTerminationDenied("Name/filter-wide process termination can stop other conversations or the host. "
            "Nothing was started. Only stop an owned command using its command_id.")


def validate_native_shell(command, *, isolated=False):
    """cmd /c can silently stop at a newline inside a quoted program."""
    if command and shell_kind(isolated=isolated) == "Cmd" and ("\n" in command or "\r" in command):
        raise ValueError("Windows cmd command text cannot contain line breaks; no process was started. "
                         "Use the advanced argv option with a multiline argument, or argv=[python, '-'] and exact stdin for Python code.")


def shell_guidance(*, compact=False, isolated=False):
    kind = shell_kind(isolated=isolated)
    label = shell_label(isolated=isolated)
    if kind == "Cmd":
        if compact:
            return "Windows cmd.exe: one-line shell text, no POSIX utilities/heredocs. "
        return ("The actual shell is Windows cmd.exe. Use one-line cmd syntax. "
                "Prefer argv and UTF-8 stdin for multiline code. ")
    if kind == "PowerShell":
        return "PowerShell with no profile, non-interactive. Multiline scripts allowed. "
    if kind == "Bash":
        return "Bash (-c). Multiline shell text allowed. "
    return f"Native {label} (-c). Multiline shell text allowed. "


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
    if process is not None:
        from xuloom.utils.owned_process import stop_tree
        await stop_tree(process)
