"""Owned, bounded initial selector work. This module has no persistence path."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from math import ceil
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import time
from threading import Event, RLock

LOCAL_DISPATCH_INTERVAL = 0.25
LOCAL_EMPTY_RETRY_SECONDS = 2
DEFAULT_DISPATCH_INTERVAL = 6
MAX_OUTPUT = 4 * 1024 * 1024
MAX_PROGRESS = 128 * 1024
STOP_REASONS = frozenset({'elapsed', 'request_limit', 'byte_limit', 'response_limit', 'row_limit',
                          'rate_limited', 'output_limit', 'child_failed', 'invalid_result'})


def local_connectors():
    """Only the VPS pair has local connector caches and their own shared request limits."""
    return (os.getenv('BANKONE_BASE_URL', '').strip().removesuffix('/') == 'http://127.0.0.1:3101'
            and os.getenv('BANKTWO_BASE_URL', '').strip().removesuffix('/') == 'http://127.0.0.1:3102')


class SelectorJobStopped(Exception):
    def __init__(self, reason):
        self.reason = reason if reason in STOP_REASONS else 'child_failed'
        super().__init__(self.reason)


class SelectorJobControl:
    initial_selector_budget = True

    def __init__(self, deadline, *, clock=None, sleep=None, dispatch_interval=None):
        self.deadline = deadline
        self.clock = clock or time.monotonic
        self._lock = RLock()
        self._stopped = Event()
        self._stop_reason = None
        self.sleep = sleep or self._stopped.wait
        self._first_dispatch = None
        if dispatch_interval is None:
            dispatch_interval = LOCAL_DISPATCH_INTERVAL if local_connectors() else DEFAULT_DISPATCH_INTERVAL
        self.dispatch_interval = dispatch_interval
        self.next_dispatch = 0.0
        self.requests = self.bytes = self.rows = 0

    def share_dispatch(self):
        """Enable shared cancellation and return the first-dispatch signal."""
        self._first_dispatch = Event()
        return self._first_dispatch

    def stop(self, reason):
        if self._first_dispatch is None:
            raise SelectorJobStopped(reason)
        with self._lock:
            self._stop_reason = self._stop_reason or reason
            self._stopped.set()
            raise SelectorJobStopped(self._stop_reason)

    def remaining(self):
        if self._stopped.is_set():
            raise SelectorJobStopped(self._stop_reason)
        remaining = self.deadline - self.clock()
        if remaining <= 0:
            self.stop('elapsed')
        return remaining

    def before_request(self):
        while True:
            with self._lock:
                remaining = self.remaining()
                if self.requests >= 12:
                    self.stop('request_limit')
                delay = self.next_dispatch - self.clock()
                if delay <= 0:
                    self.requests += 1
                    self.next_dispatch = self.clock() + self.dispatch_interval
                    if self._first_dispatch is not None:
                        self._first_dispatch.set()
                    return remaining
                if delay >= remaining:
                    self.stop('elapsed')
            self.sleep(delay)

    def consume_bytes(self, count):
        with self._lock:
            self.remaining()
            self.bytes += count
            if self.bytes > 4 * 1024 * 1024:
                self.stop('byte_limit')

    def consume_rows(self, count):
        with self._lock:
            self.remaining()
            self.rows += count
            if self.rows > 5000:
                self.stop('row_limit')


def scope_key(request):
    scope = str(request['scope']).strip()
    return (scope, int(request.get('year', 2000)) if scope != 'years' else 0,
            str(request.get('make', '')).strip().casefold() if scope == 'models' else '',
            str(request.get('region', 'US')).strip().upper() if scope != 'years' else '')


class SelectorAdmission:
    """Process-global admission, independent of caller-controlled idempotency keys."""
    def __init__(self, *, clock=None):
        self.clock, self.lock = clock or time.monotonic, RLock()
        self.local = local_connectors()
        # A make refresh and the brand's car and truck models can overlap.
        self.limit = 3 if self.local else 1
        self.active = {}
        self.next_attempt = 0.0
        self.cooldowns = {}

    def acquire(self, request):
        key = scope_key(request)
        with self.lock:
            now = self.clock()
            self.cooldowns = {k: v for k, v in self.cooldowns.items() if v > now}
            if (len(self.active) >= self.limit or key in self.active
                    or now < self.next_attempt or key in self.cooldowns):
                return None
            token = (object(), key)
            self.active[key] = token
            return token

    def release(self, token, *, complete, rate_limited=False, empty_progress=False):
        with self.lock:
            key = token[1]
            if self.active.get(key) is not token:
                raise RuntimeError('selector admission ownership mismatch')
            now = self.clock()
            # A successful peer finishing later must not reset a global backoff.
            if not self.local or rate_limited:
                self.next_attempt = now + DEFAULT_DISPATCH_INTERVAL
            if not complete:
                retry_empty = self.local and empty_progress and not rate_limited
                self.cooldowns[key] = now + (LOCAL_EMPTY_RETRY_SECONDS if retry_empty else 30)
            del self.active[key]

    def retry_after_ms(self, request):
        key = scope_key(request)
        with self.lock:
            available = max(self.next_attempt, self.cooldowns.get(key, 0.0))
            now = self.clock()
            if len(self.active) >= self.limit or key in self.active:
                if not self.local:
                    return None
                available = max(available, now + LOCAL_DISPATCH_INTERVAL)
            return max(1, ceil((available - now) * 1000))


ADMISSION = SelectorAdmission()


def _decode_result(encoded):
    try:
        result = json.loads(encoded)
        if not isinstance(result, dict):
            raise ValueError()
        if set(result) == {'stopped'}:
            raise SelectorJobStopped(result['stopped'])
        if (set(result) != {'rows', 'complete', 'provenance', 'missing_scopes'}
                or type(result['complete']) is not bool
                or not isinstance(result['rows'], list) or len(result['rows']) > 5000
                or not isinstance(result['provenance'], list)
                or not isinstance(result['missing_scopes'], list)):
            raise ValueError()
        return result
    except (ValueError, TypeError):
        raise SelectorJobStopped('invalid_result') from None


def run_owned(request, absolute_deadline, *, command=None, on_progress=None):
    """Bound IPC and reap only our process group, including resolver stalls.

    command is a Python-only fixture seam; it is never accepted from HTTP input.
    stderr is discarded rather than accumulating or exposing supplier diagnostics.
    """
    encoded = json.dumps({'request': request, 'deadline': absolute_deadline,
                          'progress': on_progress is not None}, separators=(',', ':')).encode()
    if len(encoded) > 16384:
        raise SelectorJobStopped('invalid_result')
    if time.monotonic() >= absolute_deadline:
        raise SelectorJobStopped('elapsed')
    # pytest/launchers may add the loaded source root only to parent sys.path.
    # Bind children to that same root, independent of the inherited cwd/path.
    child_env = dict(os.environ)
    source_root = str(Path(__file__).resolve().parent.parent)
    child_env['PYTHONPATH'] = source_root + (
        os.pathsep + child_env['PYTHONPATH'] if child_env.get('PYTHONPATH') else '')
    child_env['PYTHONDONTWRITEBYTECODE'] = '1'
    process = subprocess.Popen(command or [sys.executable, '-c', 'from autodata_ingestion.selector_job import _main; _main()'],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, start_new_session=True, env=child_env)
    output = bytearray()
    progress_bytes = 0
    progress_writer = ThreadPoolExecutor(max_workers=1) if on_progress is not None else None
    try:
        # Both pipes are nonblocking; even a child that never reads stdin is bounded.
        os.set_blocking(process.stdin.fileno(), False)
        os.set_blocking(process.stdout.fileno(), False)
        offset = 0
        with selectors.DefaultSelector() as events:
            events.register(process.stdin, selectors.EVENT_WRITE, 'in')
            events.register(process.stdout, selectors.EVENT_READ, 'out')
            while events.get_map():
                remaining = absolute_deadline - time.monotonic()
                if remaining <= 0:
                    raise SelectorJobStopped('elapsed')
                for key, _ in events.select(remaining):
                    if key.data == 'in':
                        try:
                            offset += os.write(key.fd, encoded[offset:])
                        except BrokenPipeError:
                            offset = len(encoded)
                        if offset == len(encoded):
                            events.unregister(key.fileobj)
                            key.fileobj.close()
                    else:
                        block = os.read(key.fd, min(65536, MAX_OUTPUT + 1 - len(output)))
                        if not block:
                            events.unregister(key.fileobj)
                            continue
                        # Partial records use newline framing. The final result
                        # keeps its own output budget and is read through EOF.
                        while progress_writer is not None and b'\n' in block:
                            line, _, block = block.partition(b'\n')
                            output.extend(line)
                            progress_bytes += len(output) + 1
                            if progress_bytes > MAX_PROGRESS:
                                raise SelectorJobStopped('output_limit')
                            progress = _decode_result(output)
                            output.clear()
                            if (progress['complete'] or not progress['provenance']
                                    or (not progress['rows'] and request.get('scope') != 'years')):
                                raise SelectorJobStopped('invalid_result')
                            if time.monotonic() >= absolute_deadline:
                                raise SelectorJobStopped('elapsed')
                            progress_writer.submit(on_progress, progress)
                        output.extend(block)
                        if len(output) > MAX_OUTPUT:
                            raise SelectorJobStopped('output_limit')
        try:
            code = process.wait(timeout=max(.001, absolute_deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise SelectorJobStopped('elapsed') from None
        if code != 0:
            raise SelectorJobStopped('child_failed')
        if time.monotonic() >= absolute_deadline:
            raise SelectorJobStopped('elapsed')
        return _decode_result(output)
    finally:
        # Kill even after a nominal exit: a descendant may still own a pipe/socket.
        try:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=2)
            if not process.stdin.closed:
                process.stdin.close()
            process.stdout.close()
        finally:
            # Keep database waits off the pipe reader and reap the child
            # before waiting for progress writes. Final persistence follows.
            if progress_writer is not None:
                progress_writer.shutdown()


def _main():
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024,) * 2)
    resource.setrlimit(resource.RLIMIT_CPU, (22, 22))
    resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    try:
        envelope = json.loads(sys.stdin.buffer.read(16385))
        request = envelope['request']
        control = SelectorJobControl(float(envelope['deadline']))
        control.remaining()
        from .catalog_service import CatalogRequest, _resolve_initial_catalog
        if request['scope'] not in {'years', 'makes', 'models'}:
            raise ValueError()
        model = CatalogRequest(int(request.get('year', 2000)), str(request.get('make', 'unknown')),
                               'unknown', str(request.get('region', 'US')), scope=request['scope'])
        progress_remaining = MAX_PROGRESS

        def emit_progress(result):
            nonlocal progress_remaining
            control.remaining()
            encoded = json.dumps({
                'rows': list(result.rows), 'complete': False,
                'provenance': list(result.provenance), 'missing_scopes': list(result.missing_scopes),
            }, separators=(',', ':')).encode() + b'\n'
            if len(encoded) <= progress_remaining:
                sys.stdout.buffer.write(encoded)
                sys.stdout.buffer.flush()
                progress_remaining -= len(encoded)

        resolved = _resolve_initial_catalog(
            model, control, on_progress=emit_progress if envelope.get('progress') else None,
        )
        control.remaining()
        result = {'rows': list(resolved.rows), 'complete': resolved.complete,
                  'provenance': list(resolved.provenance), 'missing_scopes': list(resolved.missing_scopes)}
        encoded = json.dumps(result, separators=(',', ':')).encode()
        if len(encoded) > MAX_OUTPUT:
            raise SelectorJobStopped('output_limit')
        sys.stdout.buffer.write(encoded)
    except SelectorJobStopped as error:
        sys.stdout.write(json.dumps({'stopped': error.reason}))
    except Exception:
        sys.stdout.write('{"stopped":"child_failed"}')


if __name__ == '__main__':
    _main()
