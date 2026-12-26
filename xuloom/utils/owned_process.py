"""Live process-tree ownership; restored PIDs never acquire termination authority.

Windows starts a tiny stdlib launcher which joins its Job before running user
code. This avoids the spawn/AssignProcessToJobObject race without native wheels.
Unix uses a fresh process group. Neither backend is a security sandbox.
"""
import asyncio
import json
import os
from pathlib import Path
import signal
import shutil
import subprocess
import sys
import uuid


def _job_limits(C, W):
    class Basic(C.Structure):
        _fields_ = [('process_time', C.c_longlong), ('job_time', C.c_longlong), ('flags', W.DWORD),
                    ('minimum_ws', C.c_size_t), ('maximum_ws', C.c_size_t), ('active_processes', W.DWORD),
                    ('affinity', C.c_size_t), ('priority', W.DWORD), ('scheduling', W.DWORD)]
    class Limits(C.Structure):
        _fields_ = [('basic', Basic), ('io', C.c_ulonglong * 6), ('process_memory', C.c_size_t),
                    ('job_memory', C.c_size_t), ('peak_process_memory', C.c_size_t), ('peak_job_memory', C.c_size_t)]
    return Limits()


class WindowsJob:
    def __init__(self, name=None):
        import ctypes as C
        from ctypes import wintypes as W
        self.C, self.W = C, W
        self.api = C.WinDLL('kernel32', use_last_error=True)
        for name_, args, result in [
            ('CreateJobObjectW', [C.c_void_p, W.LPCWSTR], W.HANDLE),
            ('OpenJobObjectW', [W.DWORD, W.BOOL, W.LPCWSTR], W.HANDLE),
            ('SetInformationJobObject', [W.HANDLE, C.c_int, C.c_void_p, W.DWORD], W.BOOL),
            ('QueryInformationJobObject', [W.HANDLE, C.c_int, C.c_void_p, W.DWORD, C.c_void_p], W.BOOL),
            ('AssignProcessToJobObject', [W.HANDLE, W.HANDLE], W.BOOL),
            ('OpenProcess', [W.DWORD, W.BOOL, W.DWORD], W.HANDLE),
            ('IsProcessInJob', [W.HANDLE, W.HANDLE, C.POINTER(W.BOOL)], W.BOOL),
            ('QueryProcessCycleTime', [W.HANDLE, C.POINTER(C.c_ulonglong)], W.BOOL),
            ('GetCurrentProcess', [], W.HANDLE),
            ('TerminateJobObject', [W.HANDLE, W.UINT], W.BOOL),
            ('CloseHandle', [W.HANDLE], W.BOOL),
            ('CreateEventW', [C.c_void_p, W.BOOL, W.BOOL, W.LPCWSTR], W.HANDLE),
            ('OpenEventW', [W.DWORD, W.BOOL, W.LPCWSTR], W.HANDLE),
            ('SetEvent', [W.HANDLE], W.BOOL),
            ('WaitForSingleObject', [W.HANDLE, W.DWORD], W.DWORD),
        ]:
            function = getattr(self.api, name_)
            function.argtypes, function.restype = args, result
        self.name = name or 'Local\\XuloomCommand-' + uuid.uuid4().hex
        self.handle = self.api.OpenJobObjectW(0x1F003F, False, name) if name else self.api.CreateJobObjectW(None, self.name)
        if not self.handle:
            raise C.WinError(C.get_last_error())
        if not name:
            # JOBOBJECT_EXTENDED_LIMIT_INFORMATION: layout depends on pointer size.
            limits = _job_limits(C, W)
            limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not self.api.SetInformationJobObject(self.handle, 9, C.byref(limits), C.sizeof(limits)):
                error = C.WinError(C.get_last_error())
                self.close()
                raise error

    def active(self):
        # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION has four LARGE_INTEGERs then DWORDs.
        data = self.C.create_string_buffer(48)
        if not self.api.QueryInformationJobObject(self.handle, 1, data, len(data), None):
            raise self.C.WinError(self.C.get_last_error())
        return int.from_bytes(data.raw[40:44], 'little') > 0

    def live_cycles(self, count):
        # Job CPU updates can be coarse when a worker only gets short time
        # slices. Count changes in live cycles as progress, never as elapsed
        # milliseconds. Bound handle work and recheck membership after open.
        if not 0 < count <= 64:
            return None
        size = self.C.sizeof(self.C.c_size_t)
        data = self.C.create_string_buffer(8 + size * count)
        if not self.api.QueryInformationJobObject(self.handle, 3, data, len(data), None):
            return None
        if int.from_bytes(data.raw[4:8], "little") != count:
            return None
        total = 0
        for offset in range(8, len(data), size):
            pid = int.from_bytes(data.raw[offset:offset + size], "little")
            handle = self.api.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return None
            try:
                member = self.W.BOOL()
                cycles = self.C.c_ulonglong()
                if not self.api.IsProcessInJob(handle, self.handle, self.C.byref(member)) or not member.value:
                    return None
                if not self.api.QueryProcessCycleTime(handle, self.C.byref(cycles)):
                    return None
                total += cycles.value
            finally:
                self.api.CloseHandle(handle)
        return total

    def activity(self):
        # JobObjectBasicAndIoAccountingInformation: basic accounting followed
        # by six 64-bit IO counters. Job writes include pipes, not only files.
        data = self.C.create_string_buffer(96)
        if not self.api.QueryInformationJobObject(self.handle, 8, data, len(data), None):
            raise self.C.WinError(self.C.get_last_error())
        raw = data.raw
        cpu = int.from_bytes(raw[:8], "little") + int.from_bytes(raw[8:16], "little")
        count = int.from_bytes(raw[40:44], "little")
        sample = {"cpu_ms": cpu // 10000, "io_write_bytes": int.from_bytes(raw[80:88], "little"),
                  "live_processes": count}
        cycles = self.live_cycles(count)
        if cycles is not None:
            sample["live_cpu_cycles"] = cycles
        return sample

    def terminate(self):
        if self.handle and not self.api.TerminateJobObject(self.handle, 1):
            raise self.C.WinError(self.C.get_last_error())

    def close(self):
        if self.handle:
            self.api.CloseHandle(self.handle)
            self.handle = None


async def spawn_owned(*, argv=None, command=None, **options):
    from xuloom.utils.shell import shell_argv, process_options
    options.update(process_options())
    options.setdefault('stdin', asyncio.subprocess.DEVNULL)
    if command is not None:
        argv = shell_argv(command)
    if os.name != 'nt':
        process = await asyncio.create_subprocess_exec(*argv, **options)
        process._xuloom_group = process.pid
        return process
    executable = str(argv[0])
    argv = list(argv)
    if os.path.dirname(executable):
        target = Path(options.get('cwd') or os.getcwd()) / executable
        if not target.is_file():
            raise FileNotFoundError(2, 'Executable not found', executable)
        argv[0] = str(target.resolve())
    else:
        # Windows also searches the application and working directories. Desktop
        # users need no global Python/PATH installation to run bundled python.exe.
        system = Path(os.environ.get('SystemRoot', r'C:\Windows'))
        search = os.pathsep.join([str(Path(sys.executable).parent), str(options.get('cwd') or os.getcwd()),
                                 str(system/'System32'), str(system), (options.get('env') or os.environ).get('PATH', '')])
        resolved = shutil.which(executable, path=search)
        if not resolved:
            raise FileNotFoundError(2, 'Executable not found', executable)
        argv[0] = resolved
    job = WindowsJob()
    ready = job.api.CreateEventW(None, True, False, job.name+'-ready')
    if not ready:
        job.close()
        raise job.C.WinError(job.C.get_last_error())
    env = dict(options.pop('env', os.environ))
    native_cmd = command is not None and Path(argv[0]).stem.lower() == 'cmd'
    env['XULOOM_OWNED_ARGV'] = json.dumps({'argv': list(argv), 'command': command if native_cmd else None}, ensure_ascii=True)
    process = None
    try:
        # -I/-S: no project imports, startup hooks, dependency loading or profiles.
        process = await asyncio.create_subprocess_exec(getattr(sys, '_base_executable', sys.executable), '-I', '-S', str(Path(__file__).resolve()), job.name,
                                                       env=env, **options)
        async def wait_ready():
            while job.api.WaitForSingleObject(ready, 0) != 0:
                if process.returncode is not None:
                    raise OSError('Owned launcher exited before joining its process Job')
                await asyncio.sleep(.01)
        await asyncio.wait_for(wait_ready(), 10)
    except BaseException:
        job.terminate()
        if process is not None:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await process.wait()
        job.close()
        raise
    finally:
        job.api.CloseHandle(ready)
    process._xuloom_job = job
    return process


def _linux_members(group, proc):
    # Match both the new session and the process group. Reading bytes avoids
    # losing processes whose names are not UTF-8 or contain parentheses.
    for item in proc.iterdir():
        if not item.name.isdigit():
            continue
        try:
            fields = (item / "stat").read_bytes().rsplit(b")", 1)[1].split()
            if int(fields[2]) == group == int(fields[3]) and fields[0] not in {b"Z", b"X"}:
                yield item, fields
        except (OSError, ValueError, IndexError):
            continue


def linux_activity(group, proc):
    """Totals for live members only. Changes of membership invalidate deltas."""
    ticks = written = count = 0
    readable = True
    for item, fields in _linux_members(group, proc):
        count += 1
        ticks += int(fields[11]) + int(fields[12])
        try:
            io = dict(line.split(b": ", 1) for line in (item / "io").read_bytes().splitlines())
            written += int(io[b"write_bytes"])
        except (KeyError, OSError, ValueError):
            readable = False
    sample = {"cpu_ms": ticks * 1000 // os.sysconf("SC_CLK_TCK"), "live_processes": count}
    if readable:
        sample["io_write_bytes"] = written
    return sample


async def tree_activity(process):
    """Best effort only. A missing measurement never establishes inactivity."""
    job = getattr(process, "_xuloom_job", None)
    group = getattr(process, "_xuloom_group", None)
    try:
        if job:
            return job.activity()
        if group and sys.platform.startswith("linux"):
            return await asyncio.to_thread(linux_activity, group, Path("/proc"))
    except (OSError, ValueError, IndexError):
        pass
    return {}


def tree_active(process):
    if process.returncode is None:
        return True
    job = getattr(process, '_xuloom_job', None)
    if job:
        return job.active()
    group = getattr(process, '_xuloom_group', None)
    if not group:
        return False
    # killpg(0) also sees zombies. They cannot execute and must not keep a task
    # alive indefinitely in containers whose PID 1 does not reap promptly.
    if sys.platform.startswith('linux'):
        return any(_linux_members(group, Path("/proc")))
    result = subprocess.run(['ps', '-axo', 'pgid=,stat='], capture_output=True, text=True, check=True, timeout=2)
    return any(int(pid) == group and not state.startswith(('Z', 'X'))
               for pid, state in (line.split()[:2] for line in result.stdout.splitlines()))


def release_tree(process):
    job = getattr(process, '_xuloom_job', None)
    if job:
        job.close()
        process._xuloom_job = None
    process._xuloom_group = None


async def stop_tree(process):
    if getattr(process, 'stdin', None):
        process.stdin.close()
    job = getattr(process, '_xuloom_job', None)
    if job:
        job.terminate()
    elif getattr(process, '_xuloom_group', None):
        try:
            os.killpg(process._xuloom_group, signal.SIGKILL)
        except ProcessLookupError:
            pass
    elif process.returncode is None:
        # Compatibility for subprocesses created outside spawn_owned.
        if os.name == 'nt':
            executable = str(Path(os.environ.get('SystemRoot', r'C:\Windows'))/'System32/taskkill.exe')
            killer = await asyncio.create_subprocess_exec(executable, '/PID', str(process.pid), '/T', '/F',
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
            await killer.wait()
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.wait()
    # Process.wait() may wait for an inherited pipe from a process outside
    # the owned group. Watch the true exit status and leave pipe drainage to
    # the caller, which enforces its own deadline and preserves partial logs.
    while process.returncode is None:
        await asyncio.sleep(.02)
    # Job termination is asynchronous; do not report cancellation before every
    # owned process has actually stopped. No persisted PID is consulted.
    while tree_active(process):
        await asyncio.sleep(.02)
    release_tree(process)


def _windows_launcher():
    job = WindowsJob(sys.argv[1])
    if not job.api.AssignProcessToJobObject(job.handle, job.api.GetCurrentProcess()):
        raise job.C.WinError(job.C.get_last_error())
    ready = job.api.OpenEventW(2, False, job.name+'-ready')
    if not ready or not job.api.SetEvent(ready):
        raise job.C.WinError(job.C.get_last_error())
    job.api.CloseHandle(ready)
    # Only the host retains a Job handle, so host death also cleans up the tree.
    job.close()
    payload = json.loads(os.environ.pop('XULOOM_OWNED_ARGV'))
    argv, command = payload['argv'], payload['command']
    try:
        # cmd uses its own quoting grammar, not the CRT argv quoting used by
        # list2cmdline. Preserve Python's native shell transport for command text.
        child = subprocess.Popen(command if command is not None else argv,
                                 shell=command is not None, executable=argv[0] if command is not None else None,
                                 stdin=sys.stdin.buffer, stdout=sys.stdout.buffer, stderr=sys.stderr.buffer,
                                 creationflags=subprocess.CREATE_NO_WINDOW)
    except OSError as error:
        print(f'Process launch failed: {error}', file=sys.stderr, flush=True)
        return 127
    return child.wait()


if __name__ == '__main__':
    raise SystemExit(_windows_launcher())
