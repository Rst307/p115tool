"""Narrow bearer API for the existing virtual share importer."""
from collections import deque
import hashlib
import re
import secrets
import time

from fastapi import Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from .native_ui import decode
from .private_files import private_write
from .storage import parse_share


def response(status, **data):
    headers = {'Cache-Control': 'no-store'}
    if status == 401:
        headers['WWW-Authenticate'] = 'Bearer'
    if status == 429:
        headers['Retry-After'] = '60'
    return JSONResponse(data, status_code=status, headers=headers)


def digest(value):
    return hashlib.sha256(value.encode('ascii')).hexdigest()


class AIImports:
    """One key per service. Management and submission share the plugin lifecycle lock."""

    def __init__(self, service):
        self.service = service
        self.path = service.path.parent / 'ai-imports.sha256'
        self._digest = ''
        try:
            saved = self.path.read_text('ascii')
            if re.fullmatch('[0-9a-f]{64}', saved):
                self._digest = saved
        except (OSError, UnicodeError):
            pass  # Missing or unreadable credentials never enable access.
        self._tasks = {}
        self._submissions = deque()
        self._queries = deque()
        from .ai_page import PageSessions
        self.page = PageSessions(self)

    def status(self):
        cfg = self.service.config
        return {'enabled': bool(self._digest),
                'ready': bool(cfg.cookie.strip()) and not cfg.use_moviepilot_auth}

    def _replace(self, value):
        private_write(self.path, value)
        self._digest = value
        self.page.latest.clear()
        self._tasks.clear()
        self._submissions.clear()
        self._queries.clear()

    def issue(self):
        if not self.status()['ready']:
            raise ValueError('Cookie required')
        key = 'p115_' + secrets.token_urlsafe(32)
        self._replace(digest(key))
        return {**self.status(), 'key': key}

    def revoke(self):
        self._replace('')
        return self.status()

    def accepts(self, key):
        return bool(self._digest) and secrets.compare_digest(self._digest, digest(key))

    def handle(self, task_id, payload):
        if not self.status()['ready']:
            return response(409, error='COOKIE_MODE_REQUIRED')
        now = time.monotonic()
        times, limit = (self._queries, 120) if task_id is not None else (self._submissions, 10)
        while times and times[0] <= now - 60:
            times.popleft()
        if len(times) >= limit:
            return response(429, error='RATE_LIMITED')
        times.append(now)
        storage = self.service.storage
        with self.service._lock:
            tasks = {t['id']: t for t in storage.import_queue()['tasks']}
            self._tasks = {k: v for k, v in self._tasks.items() if k in tasks}
            if task_id is not None:
                if task_id not in self._tasks:
                    return response(404, error='TASK_NOT_FOUND')
                return self._progress(tasks[task_id])

            if set(payload) not in ({'link'}, {'link', 'password'}):
                return response(422, error='INVALID_SHARE')
            password = payload.get('password', '')
            try:
                code, password = parse_share(payload['link'], password)
            except ValueError:
                return response(422, error='INVALID_SHARE')
            fingerprint = digest(code + ':' + password)
            for tid, (previous, started) in reversed(self._tasks.items()):
                if previous == fingerprint:
                    state = tasks[tid]['state']
                    if state in ('RUNNING', 'QUEUED') or (state == 'DONE' and now - started < 300):
                        return self._progress(tasks[tid])
                    break
            result = storage.start('import', {'link': payload['link'], 'password': password})
            state = result['state']
            if state == 'QUEUE_FULL':
                return response(429, error='QUEUE_FULL')
            if state == 'ALREADY_QUEUED':
                # Another source or a different password owns the existing job.
                return response(409, error='SHARE_BUSY')
            if state not in ('RUNNING', 'QUEUED'):
                return response(503, error='IMPORT_UNAVAILABLE')
            tid = result['task_id']
            self._tasks[tid] = (fingerprint, now)
            return response(202, task_id=tid, state=state, done=0, failed=0)

    @staticmethod
    def _progress(task):
        data = {k: task[k] for k in ('state', 'done', 'failed', 'total', 'found', 'skipped') if k in task}
        if task.get('error'):
            allowed = ('SHARE_VIDEO_LIMIT', 'VIRTUAL_ORGANIZE_FAILED', 'START_FAILED')
            data['error'] = task['error'] if task['error'] in allowed else 'IMPORT_FAILED'
        return response(200, task_id=task['id'], **data)


def routes(plugin):
    def dispatch(service, key, task_id, payload):
        with plugin._lifecycle:
            # A slow body must not outlive a revocation, rotation or service restart.
            if plugin._service is not service or not service.ai_imports.accepts(key):
                return response(401, error='UNAUTHORIZED')
            return service.ai_imports.handle(task_id, payload)

    async def handle(request: Request):
        try:
            auth = request.headers.getlist('authorization')
            match = re.fullmatch(r'(?i:Bearer) (p115_[A-Za-z0-9_-]{43})', auth[0]) if len(auth) == 1 else None
            service = plugin._service
            if not match or not service or not service.ai_imports.accepts(match[1]):
                return response(401, error='UNAUTHORIZED')
            if request.scope.get('query_string'):
                return response(400, error='QUERY_NOT_ALLOWED')
            task_id = request.path_params.get('task_id')
            payload = None
            if request.method == 'POST':
                if request.headers.get('content-type', '').partition(';')[0].strip().lower() != 'application/json':
                    return response(415, error='JSON_REQUIRED')
                body = bytearray()
                async for chunk in request.stream():
                    if len(body) + len(chunk) > 4096:
                        return response(413, error='BODY_TOO_LARGE')
                    body.extend(chunk)
                try:
                    payload = decode(body.decode('utf-8'))
                except (ValueError, RecursionError):
                    return response(422, error='INVALID_JSON')
            return await run_in_threadpool(dispatch, service, match[1], task_id, payload)
        except Exception:
            return response(503, error='IMPORT_UNAVAILABLE')

    # Bypass the host-wide API token only for these two self-authenticating routes.
    return [{'path': path, 'endpoint': handle, 'methods': [method], 'allow_anonymous': True,
             'summary': summary} for path, method, summary in (
                 ('/ai/imports', 'POST', 'Import a 115 share with an AI key'),
                 ('/ai/imports/{task_id}', 'GET', 'Check an AI import with its AI key'))]
