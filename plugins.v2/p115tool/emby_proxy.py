"""Built-in local Emby 302 reverse proxy that resolves p115Tool STRM links locally."""
from __future__ import annotations

from contextlib import asynccontextmanager
import asyncio
from collections import OrderedDict
from hashlib import sha256
import json
import re
import threading
import time
from urllib.parse import quote, urlsplit

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route

from .api import PlaybackResolver, TOKEN_RE, _playback_scope
from .models import PLUGIN_VERSION

try:
    from app.log import logger
except ModuleNotFoundError:
    import logging
    logger = logging.getLogger('p115tool.emby_proxy')

HOP_BY_HOP = frozenset({
    'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
    'proxy-connection', 'te', 'trailer', 'trailers', 'transfer-encoding', 'upgrade', 'host',
})
PLAYBACK_INFO_RE = re.compile(r'^(?:/emby)?/Items/([^/]+)/PlaybackInfo$', re.IGNORECASE)
STREAM_RE = re.compile(r'^(?:/emby)?/Videos/([^/]+)/(?:stream(?:\.[^/]+)?|original(?:\.[^/]+)?)$', re.IGNORECASE)
SOURCE_CACHE_TTL = 30.0
SOURCE_CACHE_MAX = 2048
PLAYBACK_LOOKUP_TIMEOUT = 5.0
PROGRESS_RE = re.compile(r'^(?:/emby)?/Sessions/Playing/Progress/?$', re.IGNORECASE)
AUTH_HEADERS = ('x-emby-token', 'x-mediabrowser-token', 'x-emby-authorization', 'authorization')
AUTH_QUERY = frozenset({'api_key', 'x-emby-token', 'x-mediabrowser-token'})


class EpisodeProgress:
    """Bind progress to the exact source and duration returned by Emby."""

    def __init__(self, service):
        self.service = service
        self.sessions = OrderedDict()

    def remember(self, item_id, payload, tokens):
        session = payload.get('PlaySessionId')
        if not isinstance(session, str) or not 0 < len(session) <= 256:
            return
        key = (item_id, session)
        self.sessions.pop(key, None)
        sources = payload['MediaSources']
        if not 1 <= len(sources) <= 64:
            return
        entries = {}
        for source in sources:
            if not isinstance(source, dict):
                return
            source_id = str(source.get('Id') or '')
            if source_id in entries or (not source_id and len(sources) > 1):
                return
            entries[source_id] = (tokens.get(source_id), source.get('RunTimeTicks'))
        if len(sources) == 1 and tokens.get(''):
            entries[''] = next(iter(entries.values()))
        self.sessions[key] = (time.monotonic() + 6 * 3600, entries)
        if len(self.sessions) > 256:
            self.sessions.popitem(last=False)

    def report(self, body):
        if len(body) > 65536:
            return
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            return
        if not isinstance(data, dict) or data.get('IsPaused', False) is not False:
            return
        session = data.get('PlaySessionId')
        if not isinstance(session, str) or data.get('PlayMethod') == 'Transcode':
            return
        key = (str(data.get('ItemId')), session)
        record = self.sessions.get(key)
        if not record:
            return
        expires, entries = record
        if time.monotonic() >= expires:
            self.sessions.pop(key)
            return
        token, duration = entries.get(str(data.get('MediaSourceId') or ''), (None, None))
        position = data.get('PositionTicks')
        if (token and type(duration) is int and type(position) is int and duration > 0
                and duration * 4 <= position * 5 <= duration * 5):
            if self.service.prefetch_next(token):
                self.sessions.pop(key, None)


def extract_plugin_token(path_value, playback_prefix, public_path=''):
    """Return the p115Tool playback token if path_value is a plugin /play/{token} URL."""
    if not isinstance(path_value, str) or not path_value:
        return None
    try:
        parsed = urlsplit(path_value.strip())
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            return None
    except ValueError:
        return None
    prefix = playback_prefix.rstrip('/') + '/play/'
    # Also recognize STRMs generated before a MoviePilot base path was configured.
    for candidate in (prefix, public_path.rstrip('/') + prefix):
        if parsed.path.startswith(candidate):
            token = parsed.path[len(candidate):]
            if TOKEN_RE.fullmatch(token):
                return token
    return None


def _filter_headers(headers, extra_drop=()):
    drop = set(HOP_BY_HOP).union(extra_drop)
    raw = [(name.lower(), value) for name, value in headers.raw]
    for name, value in raw:
        if name == b'connection':
            drop.update(field.strip().lower() for field in value.decode('latin-1').split(','))
    return [(name, value) for name, value in raw if name.decode('latin-1') not in drop]


def _auth_context(request):
    headers = [(name, val) for name in AUTH_HEADERS for val in request.headers.getlist(name)]
    params = [(name.lower(), val) for name, val in request.query_params.multi_items()
              if name.lower() in AUTH_QUERY or name.lower() == 'userid']
    if not headers and not any(name in AUTH_QUERY and value for name, value in params):
        return None, headers, params
    return sha256(repr((headers, params)).encode()).digest(), headers, params


def _buffered_response(upstream, *, decoded):
    drop = ('content-encoding', 'content-length') if decoded else ()
    headers = _filter_headers(upstream.headers, drop)
    response = Response(upstream.content, status_code=upstream.status_code)
    if any(name == b'content-length' for name, _ in headers):
        response.raw_headers.clear()
    response.raw_headers += headers
    return response


def build_proxy_app(service, emby_url, direct_path=False, upstream_client=None):
    """Build the Starlette ASGI app for local Emby 302 proxying."""
    base_url = httpx.URL(emby_url.rstrip('/'))
    base_path = base_url.raw_path.rstrip(b'/')
    route_mount = base_url.path.rstrip('/')
    playback_prefix = service.config.playback_prefix
    public_path = urlsplit(service.config.public_url).path
    source_tokens = {}      # ((item_id, auth), media_source_id or '') -> (token, expires_at)
    pending_lookups = {}
    progress = (EpisodeProgress(service) if service.config.emby_prefetch_next
                and not service.config.use_moviepilot_auth and service.config.temp_cid else None)

    def upstream_url(path, query=b''):
        if base_path and (path == base_path or path.startswith(base_path + b'/')):
            mounted = path
        elif base_path.lower().endswith(b'/emby') and (path.lower() + b'/').startswith(b'/emby/'):
            mounted = base_path[:-5] + path
        else:
            mounted = base_path + path
        return base_url.copy_with(raw_path=mounted + (b'?' + query if query else b''))

    def route_path(request):
        path = request.scope['path']
        if route_mount and path.startswith(route_mount + '/'):
            return path[len(route_mount):]
        return path

    def forward_request(request, body, *, timeout=None, identity=False):
        path = request.scope.get('raw_path') or quote(request.scope['path']).encode('ascii')
        url = upstream_url(path, request.scope['query_string'])
        headers = _filter_headers(request.headers, ('accept-encoding',) if identity else ())
        if identity:
            headers.append((b'accept-encoding', b'identity'))
        extensions = {'timeout': httpx.Timeout(timeout).as_dict()} if timeout is not None else None
        # Building directly avoids attaching cookies collected from other clients.
        return httpx.Request(request.method, url, headers=headers, content=body, extensions=extensions)

    def remember_token(context, media_source_id, token):
        now = time.monotonic()
        key = (context, media_source_id)
        if context[1] is None:
            return
        if not token:
            source_tokens.pop(key, None)
            return
        if len(source_tokens) >= SOURCE_CACHE_MAX and key not in source_tokens:
            for k in [k for k, v in source_tokens.items() if now >= v[1]]:
                source_tokens.pop(k, None)
            if len(source_tokens) >= SOURCE_CACHE_MAX:
                oldest = min(source_tokens.items(), key=lambda item: item[1][1])[0]
                source_tokens.pop(oldest, None)
        source_tokens[key] = (token, now + SOURCE_CACHE_TTL)

    def lookup_token(context, media_source_id):
        entry = source_tokens.get((context, media_source_id))
        if entry and time.monotonic() < entry[1]:
            return entry[0]
        return None

    def remember_sources(context, sources, *, allow_default=True):
        tokens = {}
        default = None
        for source in sources:
            if not isinstance(source, dict):
                continue
            source_id = str(source.get('Id') or '')
            token = extract_plugin_token(source.get('Path'), playback_prefix, public_path)
            if source_id:
                tokens[source_id] = token
            if len(sources) == 1:
                default = token
        if allow_default:
            tokens[''] = default
        for source_id, token in tokens.items():
            remember_token(context, source_id, token)
        return tokens

    async def resolve_upstream_item_token(client, context, media_source_id, request, params, headers):
        """Fallback lookup against local Emby when a client hits /Videos/.../stream directly."""
        # Only coalesce simultaneous reads with the same credentials and player scope.
        prefix = '/emby' if route_path(request).lower().startswith('/emby/') else ''
        key = (context, media_source_id, _playback_scope(request), prefix)
        task = pending_lookups.get(key)
        if task is None:
            path = f'{prefix}/Items/{quote(context[0], safe="")}/PlaybackInfo'.encode('ascii')
            task = asyncio.create_task(fetch_item_token(client, context, media_source_id, path, params, headers))
            pending_lookups[key] = task
            task.add_done_callback(lambda finished: pending_lookups.pop(key, None))
        return await asyncio.shield(task)

    async def fetch_item_token(client, context, media_source_id, path, params, headers):
        try:
            req = httpx.Request('GET', upstream_url(path), params=params, headers=headers,
                                extensions={'timeout': httpx.Timeout(PLAYBACK_LOOKUP_TIMEOUT).as_dict()})
            resp = await client.send(req, follow_redirects=False)
            if resp.status_code != 200:
                return None
            data = resp.json()
        except (httpx.HTTPError, ValueError):
            return None
        sources = data.get('MediaSources') if isinstance(data, dict) and not data.get('ErrorCode') else None
        if isinstance(sources, list) and sources:
            return remember_sources(context, sources).get(media_source_id)
        return None

    async def handle_playback_info(request: Request, client: httpx.AsyncClient, item_id: str):
        body = await request.body()
        try:
            upstream = await client.send(forward_request(request, body, identity=True), follow_redirects=False)
        except httpx.ReadTimeout:
            if request.method != 'GET':
                raise
            # POST can open a stream. Retry only the read-only PlaybackInfo GET.
            logger.info(f'[v{PLUGIN_VERSION}] 115 Emby本地代理：PlaybackInfo GET 读取超时，重试一次')
            req = forward_request(request, body, timeout=PLAYBACK_LOOKUP_TIMEOUT, identity=True)
            upstream = await client.send(req, follow_redirects=False)
        content_type = upstream.headers.get('content-type', '')
        if upstream.status_code != 200 or 'json' not in content_type.lower():
            return _buffered_response(upstream, decoded=True)

        try:
            payload = upstream.json()
        except (ValueError, RecursionError):
            return _buffered_response(upstream, decoded=True)

        sources = payload.get('MediaSources') if isinstance(payload, dict) and not payload.get('ErrorCode') else None
        if isinstance(sources, list):
            auth, _, _ = _auth_context(request)
            selected = any(key.lower() == 'mediasourceid' and value for key, value in request.query_params.multi_items())
            if body:
                try:
                    options = json.loads(body)
                except (ValueError, RecursionError):
                    options = None
                # The request body can select a different playback user from the URL.
                if not isinstance(options, dict) or any(k.lower() == 'userid' for k in options):
                    auth = None
                selected = selected or not isinstance(options, dict) or any(
                    key.lower() == 'mediasourceid' and value for key, value in options.items())
            tokens = remember_sources((item_id, auth), sources, allow_default=not selected)
            if progress:
                progress.remember(item_id, payload, tokens)

        return _buffered_response(upstream, decoded=True)

    async def handle_stream(request: Request, client: httpx.AsyncClient, item_id: str):
        started = time.monotonic()
        params = request.query_params.multi_items()
        sources = {value for key, value in params if key.lower() == 'mediasourceid'}
        non_static = any(key.lower() == 'static' and value.lower() in ('false', '0') for key, value in params)
        auth, auth_headers, auth_params = _auth_context(request)
        if len(sources) > 1 or non_static or auth is None:
            return await forward_streaming(request, client)
        media_source_id = next(iter(sources), '')
        context = (item_id, auth)
        token = lookup_token(context, media_source_id)
        if not token:
            token = await resolve_upstream_item_token(client, context, media_source_id, request, auth_params, auth_headers)
        if not token:
            return await forward_streaming(request, client)
        lookup_ms = (time.monotonic() - started) * 1000
        ua = request.headers.get('user-agent', '')
        if len(ua) > 1024 or any(ord(c) < 32 for c in ua):
            return Response(status_code=400, content='Invalid request')
        status, location, elapsed = await request.app.state.playback_resolver.resolve(service, token, ua, request)
        if status != 302:
            logger.warning(f'[v{PLUGIN_VERSION}] 115 Emby本地代理：stream 302取链失败，回退至Emby上游')
            return await forward_streaming(request, client)
        total = (time.monotonic() - started) * 1000
        logger.info(f'[v{PLUGIN_VERSION}] 115 Emby本地代理：stream 302直链返回，'
                    f'映射={lookup_ms:.1f}ms，解析={elapsed:.1f}ms，总耗时={total:.1f}ms')
        return Response(
            status_code=302,
            headers={
                'Location': location,
                'Cache-Control': 'no-store',
                'Referrer-Policy': 'no-referrer',
                'Server-Timing': (f'p115-emby-proxy;dur={total:.1f}, emby-lookup;dur={lookup_ms:.1f}, '
                                  f'p115-resolve;dur={elapsed:.1f}'),
            },
        )

    async def forward_streaming(request: Request, client: httpx.AsyncClient):
        body = await request.body()
        upstream = await client.send(forward_request(request, body), stream=True, follow_redirects=False)
        if (progress and request.method == 'POST' and PROGRESS_RE.fullmatch(route_path(request))
                and 200 <= upstream.status_code < 300):
            try:
                progress.report(body)
            except Exception:
                logger.warning('115 下一集预转存调度失败，保留 Emby 原始响应')
        if upstream.is_stream_consumed:
            return _buffered_response(upstream, decoded='content-encoding' in upstream.headers)

        async def iterator():
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            finally:
                await upstream.aclose()

        response = StreamingResponse(iterator(), status_code=upstream.status_code)
        response.raw_headers = _filter_headers(upstream.headers)
        return response

    async def dispatch_proxy(request: Request):
        client = request.app.state.client
        path = route_path(request)
        pb_match = PLAYBACK_INFO_RE.match(path)
        if pb_match and request.method in ('GET', 'POST'):
            started = time.monotonic()
            try:
                response = await handle_playback_info(request, client, pb_match.group(1))
                elapsed = (time.monotonic() - started) * 1000
                response.headers.append('Server-Timing', f'emby-info;dur={elapsed:.1f}')
                logger.info(f'115 Emby本地代理：PlaybackInfo 状态={response.status_code}，耗时={elapsed:.1f}ms')
                return response
            except httpx.HTTPError as exc:
                timed_out = isinstance(exc, httpx.TimeoutException)
                status = 504 if timed_out else 502
                elapsed = (time.monotonic() - started) * 1000
                logger.warning(
                    f'[v{PLUGIN_VERSION}] 115 Emby本地代理：PlaybackInfo转发失败，'
                    f'方法={request.method}，状态={status}，耗时={elapsed:.0f}ms，异常={type(exc).__name__}'
                )
                return Response(status_code=status,
                                content='Emby upstream timed out' if timed_out else 'Emby upstream unavailable')
        stream_match = STREAM_RE.match(path)
        if stream_match and request.method in ('GET', 'HEAD'):
            try:
                return await handle_stream(request, client, stream_match.group(1))
            except httpx.HTTPError as exc:
                logger.warning(f'115 Emby本地代理：stream转发Emby失败，异常={type(exc).__name__}')
                return Response(status_code=502, content='Emby upstream unavailable')
        try:
            return await forward_streaming(request, client)
        except httpx.HTTPError as exc:
            logger.warning(f'115 Emby本地代理：连接上游Emby失败，异常={type(exc).__name__}')
            return Response(status_code=502, content='Emby upstream unavailable')

    @asynccontextmanager
    async def lifespan(starlette_app):
        starlette_app.state.playback_resolver = PlaybackResolver()
        if upstream_client is not None:
            starlette_app.state.client = upstream_client
            owns_client = False
        else:
            starlette_app.state.client = httpx.AsyncClient(
                follow_redirects=False,
                timeout=httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0),
            )
            owns_client = True
        try:
            yield
        finally:
            tasks = list(pending_lookups.values())
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            del starlette_app.state.playback_resolver
            if owns_client:
                await starlette_app.state.client.aclose()

    methods = ['GET', 'POST', 'PUT', 'DELETE', 'PATCH', 'HEAD', 'OPTIONS']
    app = Starlette(
        routes=[
            Route('/', dispatch_proxy, methods=methods),
            Route('/{path:path}', dispatch_proxy, methods=methods),
        ],
        lifespan=lifespan,
    )
    return app


class EmbyProxyServer:
    """Runs the local Emby 302 proxy server in a background daemon thread."""

    def __init__(self, service):
        self.service = service
        self.config = service.config
        self._server = None
        self._thread = None
        self._ready = threading.Event()
        self._error = None

    def start(self):
        if not self.config.emby_proxy_enabled or not self.config.emby_url:
            return
        app = build_proxy_app(
            self.service,
            self.config.emby_url,
            direct_path=self.config.emby_proxy_direct_path,
        )
        uv_config = uvicorn.Config(
            app,
            host='0.0.0.0',
            port=self.config.emby_proxy_port,
            log_level='error',
            access_log=False,
            log_config=None,
        )
        self._server = uvicorn.Server(uv_config)
        # Never install signal handlers from a background thread.
        self._server.install_signal_handlers = lambda: None
        self._thread = threading.Thread(target=self._run, name='p115tool-emby-proxy', daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3.0)

    def _run(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            async def serve():
                startup_task = asyncio.create_task(self._wait_started())
                try:
                    await self._server.serve()
                finally:
                    startup_task.cancel()
            loop.run_until_complete(serve())
        except Exception as exc:
            self._error = type(exc).__name__
            logger.warning(
                f'115 Emby本地代理启动失败：端口={self.config.emby_proxy_port}，异常={self._error}'
            )
        finally:
            self._ready.set()
            loop.close()

    async def _wait_started(self):
        while not getattr(self._server, 'started', False) and not getattr(self._server, 'should_exit', False):
            await asyncio.sleep(0.05)
        if getattr(self._server, 'started', False):
            logger.info(f'[v{PLUGIN_VERSION}] 115 Emby本地代理已启动：监听端口={self.config.emby_proxy_port}')
        self._ready.set()

    def close(self):
        server = self._server
        thread = self._thread
        if server is not None:
            server.should_exit = True
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        self._server = None
        self._thread = None
