"""Accidental host-termination protection, not an arbitrary-code sandbox."""
import os
from pathlib import Path
import re
import subprocess


class ProcessTerminationDenied(PermissionError):
    code = "protected_process_target"


class UnscopedTerminationDenied(PermissionError):
    code = "unscoped_process_target"


def _windows_parents():
    import ctypes
    from ctypes import wintypes as W

    class Entry(ctypes.Structure):
        _fields_ = [("size", W.DWORD), ("usage", W.DWORD), ("pid", W.DWORD),
                    ("heap", ctypes.c_size_t), ("module", W.DWORD), ("threads", W.DWORD),
                    ("parent", W.DWORD), ("priority", W.LONG), ("flags", W.DWORD), ("exe", W.WCHAR * 260)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [W.DWORD, W.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = W.HANDLE
    kernel.Process32FirstW.argtypes = kernel.Process32NextW.argtypes = [W.HANDLE, ctypes.POINTER(Entry)]
    kernel.Process32FirstW.restype = kernel.Process32NextW.restype = W.BOOL
    kernel.CloseHandle.argtypes = [W.HANDLE]
    handle = kernel.CreateToolhelp32Snapshot(2, 0)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        row = Entry(); row.size = ctypes.sizeof(row)
        parents = {}
        if not kernel.Process32FirstW(handle, ctypes.byref(row)):
            raise ctypes.WinError(ctypes.get_last_error())
        while True:
            parents[row.pid] = row.parent
            if not kernel.Process32NextW(handle, ctypes.byref(row)):
                break
        return parents
    finally:
        kernel.CloseHandle(handle)


def protected_process_ids():
    """Resolve the live engine and launcher ancestry without a persistent PID list."""
    current = os.getpid()
    parents = None
    if os.name == "nt":
        parents = _windows_parents()
    elif not Path('/proc/self/stat').exists():
        # macOS/BSD: no /proc. Query only when a termination command is requested.
        result = subprocess.run(['ps', '-axo', 'pid=,ppid='], capture_output=True, text=True,
                                check=True, timeout=2)
        parents = {int(pid): int(parent) for pid, parent in (line.split() for line in result.stdout.splitlines())}
    protected = {current, os.getppid()}
    seen = set()
    while current > 1 and current not in seen:
        seen.add(current)
        if parents is not None:
            parent = parents.get(current, 0)
        else:
            fields = Path(f'/proc/{current}/stat').read_text().rsplit(')', 1)[1].split()
            parent = int(fields[1])
        if parent <= 0:
            break
        protected.add(parent)
        current = parent
    return protected


def _protected_groups(protected):
    groups = set()
    if os.name != 'nt':
        for pid in protected:
            try:
                groups.add(os.getpgid(pid))
            except ProcessLookupError:
                pass
    return groups


def reject_protected_termination(executable, arguments):
    if executable not in {'taskkill', 'stop-process', 'spps', 'kill'}:
        return
    text = ' '.join(arguments)
    targets = []
    if executable in {'taskkill', 'stop-process', 'spps'} or re.search(r'(?i)(?:^|\s)-id\b', text):
        flag = r'/pid' if executable == 'taskkill' else r'-id'
        matches = list(re.finditer(r'(?i)(?:^|\s)' + flag + r'(?:\s+|[:=])(.+?)(?=\s+[-/][A-Za-z]|$)', text))
        for match in matches:
            values = match[1].strip().strip('"\'')
            if not re.fullmatch(r'[\d,\s]+', values):
                raise ProcessTerminationDenied('Dynamic process targets cannot be checked against the host. Nothing was started; only stop an owned command using its command_id.')
            targets.extend(int(value) for value in re.split(r'[,\s]+', values) if value)
    else:
        literal_targets = False
        skip_signal = False
        for index, argument in enumerate(arguments):
            value = argument.strip('"\'')
            if skip_signal:
                skip_signal = False
                continue
            if value == '--':
                literal_targets = True
                continue
            if not literal_targets and value in {'-s', '--signal'}:
                skip_signal = True
                continue
            if not literal_targets and value.startswith('-') and (index == 0 or not re.fullmatch(r'-\d+', value)):
                continue
            if not re.fullmatch(r'-?\d+', value):
                raise ProcessTerminationDenied('Dynamic process targets cannot be checked against the host. Nothing was started; only stop an owned command using its command_id.')
            targets.append(int(value))
    if not targets:
        raise ProcessTerminationDenied('No explicit process target could be verified. Nothing was started; only stop an owned command using its command_id.')
    try:
        protected = protected_process_ids()
        groups = _protected_groups(protected) if any(pid < -1 for pid in targets) else set()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ProcessTerminationDenied('Unable to verify the host process boundary. Nothing was started; only stop an owned command using its command_id.') from error
    if any(pid in protected or pid in {0, -1} or -pid in groups for pid in targets):
        raise ProcessTerminationDenied('This termination targets the engine host, its launcher/ancestor, or their process group. Nothing was started. Only stop an owned command using its command_id.')
