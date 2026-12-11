"""On-demand Linux sandbox health checks. No network, model or persistent state."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any

_CACHE: dict[tuple, tuple[float, dict[str, Any]]] = {}
_LOCK = threading.Lock()


def diagnose(*, run=False, refresh=False):
    from xuloom.security.execution import bwrap_argv, restricted_posix_environment
    program = shutil.which('bwrap') or 'bwrap'
    try:
        stat = Path(program).stat()
        version = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        version = None
    key = (program, version, os.getpid(), getattr(os, 'geteuid', lambda: 0)())
    with _LOCK:
        cached = _CACHE.get(key)
        if cached and not refresh and time.monotonic()-cached[0] < 60:
            return dict(cached[1])
        if not run:
            return {'checked': False, 'ok': None, 'reason': 'not_checked'}
        result = {'checked': True, 'ok': False, 'reason': 'probe_failed', 'detail': ''}
        try:
            with tempfile.TemporaryDirectory(prefix='xuloom-sandbox-probe-') as folder:
                environment = restricted_posix_environment('/tmp')
                args = bwrap_argv(['/bin/sh', '-c', 'printf XULOOM_SANDBOX_READY'],
                    workspace=folder, cwd=folder, read_roots=[], timeout_ms=None,
                    bwrap=program, environment=environment)
                completed = subprocess.run(args, capture_output=True, timeout=5, env=environment)
            if completed.returncode == 0 and completed.stdout == b'XULOOM_SANDBOX_READY':
                result.update(ok=True, reason='ready')
            else:
                detail = completed.stderr.decode('utf8', 'replace')[-1500:]
                result.update(reason='namespace_unavailable' if any(word in detail.lower() for word in
                    ('namespace', 'operation not permitted', 'permission denied')) else 'probe_failed', detail=detail)
        except FileNotFoundError:
            result.update(reason='missing_dependency')
        except subprocess.TimeoutExpired:
            result.update(reason='probe_timeout')
        except OSError as error:
            result.update(detail=str(error)[:1500])
        _CACHE.clear()
        _CACHE[key] = (time.monotonic(), result)
        return dict(result)
