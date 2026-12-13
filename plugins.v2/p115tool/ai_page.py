"""Same-origin web client for the two AI import operations."""
from collections import deque
import hashlib
import json
from pathlib import Path
import re
import secrets
import time

from fastapi import Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse, JSONResponse

from .native_ui import decode

COOKIE = '__Secure-p115-import'
TTL = 30 * 86400
PAGE = Path(__file__).with_name('web') / 'ai.html'
TOKEN = re.compile(r'[a-zA-Z0-9_-]{43}')
KEY = re.compile(r'p115_[a-zA-Z0-9_-]{43}')
TASK = re.compile(r'[a-f0-9]{32}')


def reply(status=200, **fields):
    headers = {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'}
    if status == 429:
        headers['Retry-After'] = '60'
    return JSONResponse(fields, status_code=status, headers=headers)


def render():
    nonce = secrets.token_urlsafe(24)
    policy = (f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
              "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
    return HTMLResponse(PAGE.read_text('utf-8').replace('__NONCE__', nonce), headers={
        'Content-Security-Policy': policy, 'Cache-Control': 'no-store',
        'X-Content-Type-Options': 'nosniff', 'X-Frame-Options': 'DENY',
        'Referrer-Policy': 'no-referrer', 'X-Robots-Tag': 'noindex, nofollow',
    })


class PageSessions:
    """All calls run under the plugin lifecycle lock, including key rotation."""

    def __init__(self, imports):
        self.imports = imports
        self.service = imports.service
        self.failures = deque()
        self.latest = {}

    def revoke_all(self):
        self.service.query('DELETE FROM ai_page_sessions')
        self.latest.clear()
        return self.imports.status()

    def _hash(self, origin, token):
        # A changed API key or origin invalidates even a restored session database.
        return hashlib.sha256(f'{self.imports._digest}\n{origin}\n{token}'.encode()).hexdigest()

    def _login(self, payload, origin, path, previous):
        now = int(time.time())
        while self.failures and self.failures[0] <= now - 60:
            self.failures.popleft()
        if len(self.failures) >= 20:
            return reply(429, error='RATE_LIMITED')
        key = payload.get('key')
        if (set(payload) != {'op', 'key'} or not isinstance(key, str)
                or not KEY.fullmatch(key) or not self.imports.accepts(key)):
            self.failures.append(now)
            return reply(401, error='INVALID_KEY')
        if not self.imports.status()['ready']:
            return reply(409, error='COOKIE_MODE_REQUIRED')
        token = secrets.token_urlsafe(32)
        with self.service.transaction() as db:
            db.execute('DELETE FROM ai_page_sessions WHERE expires<=? OR token_hash=?', (now, previous))
            db.execute('INSERT INTO ai_page_sessions VALUES(?,?)', (self._hash(origin, token), now + TTL))
            db.execute('DELETE FROM ai_page_sessions WHERE rowid NOT IN '
                       '(SELECT rowid FROM ai_page_sessions ORDER BY rowid DESC LIMIT 10)')
            active = {row[0] for row in db.execute('SELECT token_hash FROM ai_page_sessions')}
        self.latest = {k:v for k,v in self.latest.items() if k in active}
        result = reply(signed_in=True)
        result.set_cookie(COOKIE, token, max_age=TTL, path=path, secure=True, httponly=True, samesite='strict')
        return result

    def dispatch(self, payload, origin, path, token):
        op = payload.get('op')
        sid = self._hash(origin, token) if TOKEN.fullmatch(token) else ''
        if op == 'login':
            return self._login(payload, origin, path, sid)
        if payload == {'op': 'logout'}:
            self.service.query('DELETE FROM ai_page_sessions WHERE token_hash=?', (sid,))
            self.latest.pop(sid, None)
            result = reply(signed_in=False)
            result.delete_cookie(COOKIE, path=path, secure=True, httponly=True, samesite='strict')
            return result
        valid = bool(sid and self.imports.status()['enabled'] and self.service.query(
            'SELECT 1 FROM ai_page_sessions WHERE token_hash=? AND expires>?', (sid, time.time()), one=True))
        if payload == {'op': 'status'}:
            return reply(signed_in=valid, task_id=self.latest.get(sid) if valid else None)
        if not valid:
            return reply(401, error='SESSION_EXPIRED')
        if op == 'import' and set(payload) in ({'op', 'link'}, {'op', 'link', 'password'}):
            result = self.imports.handle(None, {k:v for k,v in payload.items() if k != 'op'})
            if result.status_code in (200, 202):
                self.latest[sid] = json.loads(result.body)['task_id']
            return result
        if op == 'task' and set(payload) == {'op', 'task_id'}:
            tid = payload['task_id']
            if isinstance(tid, str) and TASK.fullmatch(tid):
                return self.imports.handle(tid, None)
        return reply(422, error='INVALID_REQUEST')


def routes(plugin):
    def dispatch(service, *args):
        with plugin._lifecycle:
            if not service or plugin._service is not service:
                return reply(503, error='IMPORT_UNAVAILABLE')
            return service.ai_imports.page.dispatch(*args)

    async def page(request: Request):
        try:
            if request.scope.get('query_string'):
                return reply(400, error='QUERY_NOT_ALLOWED')
            if request.method == 'GET':
                return await run_in_threadpool(render)
            if request.method != 'POST':
                return reply(405, error='INVALID_REQUEST')
            # Require the browser's HTTPS origin. Proxies must preserve the public Host.
            h = request.headers
            origin = 'https://' + h.get('host', '')
            if (len(h.getlist('host')) != 1 or h.getlist('origin') != [origin]
                    or h.get('sec-fetch-site', 'same-origin') != 'same-origin'
                    or h.getlist('x-p115-page') != ['1']):
                return reply(403, error='INVALID_ORIGIN')
            if h.get('content-type', '').partition(';')[0].strip().lower() != 'application/json':
                return reply(415, error='JSON_REQUIRED')
            service = plugin._service
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > 4096:
                    return reply(413, error='BODY_TOO_LARGE')
                body.extend(chunk)
            try:
                payload = decode(body.decode('utf-8'))
            except (ValueError, RecursionError):
                return reply(422, error='INVALID_JSON')
            return await run_in_threadpool(dispatch, service, payload, origin, request.url.path,
                                           request.cookies.get(COOKIE, ''))
        except Exception:
            return reply(503, error='IMPORT_UNAVAILABLE')

    return [{'path':'/ai/page', 'methods':['GET', 'POST'], 'endpoint':page,
             'summary':'115 virtual import page', 'allow_anonymous':True}]
