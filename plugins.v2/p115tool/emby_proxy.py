"""Built-in local Emby 302 reverse proxy that resolves p115Tool STRM links locally."""
from __future__ import annotations

from contextlib import asynccontextmanager
import asyncio
from collections import OrderedDict
import json
import re
import threading
import time
from urllib.parse import urlsplit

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
    'te', 'trailers', 'transfer-encoding', 'upgrade', 'host', 'content-length',
})
PLAYBACK_INFO_RE = re.compile(r'^(?:/emby)?/Items/([^/]+)/PlaybackInfo$', re.IGNORECASE)
STREAM_RE = re.compile(r'^(?:/emby)?/Videos/([^/]+)/(?:stream(?:\.[^/]+)?|original(?:\.[^/]+)?)$', re.IGNORECASE)
SOURCE_CACHE_TTL = 1800.0
SOURCE_CACHE_MAX = 2048
PLAYBACK_LOOKUP_TIMEOUT = 5.0
PROGRESS_RE = re.compile(r'^(?:/emby)?/Sessions/Playing/Progress/?$', re.IGNORECASE)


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


def extract_plugin_token(path_value, playback_prefix):
    """Return the p115Tool playback token if path_value is a plugin /play/{token} URL."""
    if not isinstance(path_value, str) or not path_value:
        return None
    parsed = urlsplit(path_value.strip())
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        return None
    prefix = playback_prefix.rstrip('/') + '/play/'
    if not parsed.path.startswith(prefix):
        return None
    token = parsed.path[len(prefix):]
    return token if TOKEN_RE.fullmatch(token) else None


def _filter_headers(headers, extra_drop=()):
    drop = HOP_BY_HOP | frozenset(h.lower() for h in extra_drop)
    return [(k, v) for k, v in headers.items() if k.lower() not in drop]


def build_proxy_app(service, emby_url, direct_path=False, upstream_client=None):
    """Build the Starlette ASGI app for local Emby 302 proxying."""
    base_url = emby_url.rstrip('/')
    playback_prefix = service.config.playback_prefix
    source_tokens = {}      # (item_id, media_source_id or '') -> (token, expires_at)
    pending_lookups = {}
    progress = (EpisodeProgress(service) if service.config.emby_prefetch_next
                and not service.config.use_moviepilot_auth and service.config.temp_cid else None)

    def remember_token(item_id, media_source_id, token):
        now = time.monotonic()
        key = (item_id, media_source_id)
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

    def lookup_token(item_id, media_source_id):
        entry = source_tokens.get((item_id, media_source_id))
        if entry and time.monotonic() < entry[1]:
            return entry[0]
        return None

    def remember_sources(item_id, sources, *, allow_default=True):
        tokens = {}
        default = None
        for source in sources:
            if not isinstance(source, dict):
                continue
            source_id = str(source.get('Id') or '')
            token = extract_plugin_token(source.get('Path'), playback_prefix)
            if source_id:
                remember_token(item_id, source_id, token)
                tokens[source_id] = token
            if len(sources) == 1:
                default = token
        if allow_default:
            remember_token(item_id, '', default)
            tokens[''] = default
        return tokens

    async def resolve_upstream_item_token(client, item_id, media_source_id, request):
        """Fallback lookup against local Emby when a client hits /Videos/.../stream directly."""
        auth_headers = {}
        for name in ('x-emby-token', 'x-mediabrowser-token', 'x-emby-authorization', 'authorization'):
            val = request.headers.get(name)
            if val:
                auth_headers[name] = val
        params = {'Fields': 'Path,MediaSources'}
        for key in ('api_key', 'X-Emby-Token', 'x-emby-token'):
            val = request.query_params.get(key)
            if val:
                params['api_key'] = val
                break
        if 'api_key' not in params and not auth_headers:
            return None
        # Only coalesce simultaneous reads with the same credentials and player scope.
        key = (item_id, media_source_id, _playback_scope(request),
               tuple(params.items()), tuple(auth_headers.items()))
        task = pending_lookups.get(key)
        if task is None:
            task = asyncio.create_task(fetch_item_token(client, item_id, media_source_id, params, auth_headers))
            pending_lookups[key] = task
            task.add_done_callback(lambda finished: pending_lookups.pop(key, None))
        return await asyncio.shield(task)

    async def fetch_item_token(client, item_id, media_source_id, params, auth_headers):
        try:
            resp = await client.get(f'{base_url}/emby/Items/{item_id}', params=params, headers=auth_headers,
                                    timeout=PLAYBACK_LOOKUP_TIMEOUT)
            if resp.status_code != 200:
                return None
            data = resp.json()
        except (httpx.HTTPError, ValueError):
            return None
        sources = data.get('MediaSources') if isinstance(data, dict) else None
        if isinstance(sources, list) and sources:
            return remember_sources(item_id, sources).get(media_source_id)
        if not media_source_id and isinstance(data, dict):
            tok = extract_plugin_token(data.get('Path'), playback_prefix)
            if tok:
                remember_token(item_id, '', tok)
                return tok
        return None

    async def handle_playback_info(request: Request, client: httpx.AsyncClient, item_id: str):
        target_url = base_url + request.url.path
        if request.url.query:
            target_url += '?' + request.url.query
        req_headers = _filter_headers(request.headers, extra_drop=('accept-encoding',))
        req_headers.append(('accept-encoding', 'identity'))
        body = await request.body()
        try:
            upstream = await client.request(request.method, target_url, headers=req_headers, content=body)
        except httpx.ReadTimeout:
            if request.method != 'GET':
                raise
            # POST can open a stream. Retry only the read-only PlaybackInfo GET.
            logger.info(f'[v{PLUGIN_VERSION}] 115 Emby本地代理：PlaybackInfo GET 读取超时，重试一次')
            upstream = await client.request('GET', target_url, headers=req_headers, content=body,
                                            timeout=PLAYBACK_LOOKUP_TIMEOUT)
        content_type = upstream.headers.get('content-type', '')
        if upstream.status_code != 200 or 'json' not in content_type.lower():
            resp_headers = _filter_headers(upstream.headers, extra_drop=('content-encoding',))
            return Response(content=upstream.content, status_code=upstream.status_code, headers=dict(resp_headers))

        try:
            payload = upstream.json()
        except Exception:
            resp_headers = _filter_headers(upstream.headers, extra_drop=('content-encoding',))
            return Response(content=upstream.content, status_code=upstream.status_code, headers=dict(resp_headers))

        sources = payload.get('MediaSources') if isinstance(payload, dict) else None
        if isinstance(sources, list):
            selected = any(key.lower() == 'mediasourceid' and value for key, value in request.query_params.multi_items())
            if body and not selected:
                try:
                    options = json.loads(body)
                except ValueError:
                    options = None
                selected = not isinstance(options, dict) or any(
                    key.lower() == 'mediasourceid' and value for key, value in options.items())
            tokens = remember_sources(item_id, sources, allow_default=not selected)
            if progress:
                progress.remember(item_id, payload, tokens)

        resp_headers = dict(_filter_headers(upstream.headers, extra_drop=('content-encoding', 'content-length')))
        resp_headers['content-type'] = 'application/json; charset=utf-8'
        return Response(content=upstream.content, status_code=upstream.status_code, headers=resp_headers)

    async def handle_stream(request: Request, client: httpx.AsyncClient, item_id: str):
        started = time.monotonic()
        params = request.query_params.multi_items()
        sources = {value for key, value in params if key.lower() == 'mediasourceid'}
        non_static = any(key.lower() == 'static' and value.lower() in ('false', '0') for key, value in params)
        if len(sources) > 1 or non_static:
            return await forward_streaming(request, client)
        media_source_id = next(iter(sources), '')
        token = lookup_token(item_id, media_source_id)
        if not token:
            token = await resolve_upstream_item_token(client, item_id, media_source_id, request)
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
        target_url = base_url + request.url.path
        if request.url.query:
            target_url += '?' + request.url.query
        req_headers = _filter_headers(request.headers)
        body = await request.body()
        req = client.build_request(request.method, target_url, headers=req_headers, content=body)
        upstream = await client.send(req, stream=True)
        if (progress and request.method == 'POST' and PROGRESS_RE.fullmatch(request.url.path)
                and 200 <= upstream.status_code < 300):
            try:
                progress.report(body)
            except Exception:
                logger.warning('115 下一集预转存调度失败，保留 Emby 原始响应')
        resp_headers = dict(_filter_headers(upstream.headers))
        if upstream.is_stream_consumed:
            return Response(content=upstream.content, status_code=upstream.status_code, headers=resp_headers)

        async def iterator():
            try:
                async for chunk in upstream.aiter_raw():
                    yield chunk
            finally:
                await upstream.aclose()

        return StreamingResponse(iterator(), status_code=upstream.status_code, headers=resp_headers)

    async def dispatch_proxy(request: Request):
        client = request.app.state.client
        path = request.url.path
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
