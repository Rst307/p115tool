import asyncio
import json
import socket
import threading
import unittest

import httpx
from starlette.testclient import TestClient

from p115tool.config import Config
from p115tool.emby_proxy import EmbyProxyServer, build_proxy_app, extract_plugin_token

TOKEN = 'AbCdEfGhIjKlMnOpQrStUvWxYz0123456789'
DIRECT_LINK = 'https://cdn.115cdn.net/direct/video.mkv?t=123'
EMBY_AUTH = {'X-Emby-Token': 'fixture-auth'}


class FakeService:
    def __init__(self, fail=False):
        self.config = Config.from_dict({'emby_proxy_enabled': False})
        self.calls = []
        self.fail = fail

    def play(self, token, ua):
        self.calls.append((token, ua))
        if self.fail:
            raise RuntimeError('upstream failure')
        return DIRECT_LINK


class EmbyProxyTests(unittest.TestCase):
    def test_config_validation_for_emby_proxy(self):
        cfg = Config.from_dict({
            'emby_proxy_enabled': True,
            'emby_url': 'http://192.168.0.2:8096/',
            'emby_proxy_port': '8095',
            'emby_proxy_direct_path': True,
        })
        self.assertTrue(cfg.emby_proxy_enabled)
        self.assertEqual(cfg.emby_url, 'http://192.168.0.2:8096')
        self.assertEqual(cfg.emby_proxy_port, 8095)
        self.assertTrue(cfg.emby_proxy_direct_path)

        with self.assertRaises(ValueError):
            Config.from_dict({'emby_proxy_enabled': True, 'emby_url': ''})
        with self.assertRaises(ValueError):
            Config.from_dict({'emby_proxy_enabled': True, 'emby_url': 'http://192.168.0.2:8096', 'emby_proxy_port': 80})
        with self.assertRaises(ValueError):
            Config.from_dict({'emby_proxy_enabled': True, 'emby_url': 'ftp://192.168.0.2:8096'})

    def test_extract_plugin_token(self):
        self.assertEqual(
            extract_plugin_token(f'http://192.168.0.2:3000/api/v1/plugin/P115Tool/play/{TOKEN}', '/api/v1/plugin/P115Tool'),
            TOKEN,
        )
        self.assertIsNone(extract_plugin_token('/media/movies/local.mkv', '/api/v1/plugin/P115Tool'))
        self.assertIsNone(extract_plugin_token('http://192.168.0.2:3000/other/path', '/api/v1/plugin/P115Tool'))

    def test_playback_info_replaces_plugin_path_and_stream_redirects(self):
        service = FakeService()

        def handler(request: httpx.Request):
            if request.url.path == '/emby/Items/42/PlaybackInfo':
                return httpx.Response(200, json={
                    'MediaSources': [
                        {
                            'Id': 'ms-1',
                            'Path': f'http://192.168.0.2:3000/api/v1/plugin/P115Tool/play/{TOKEN}',
                        },
                        {
                            'Id': 'ms-local',
                            'Path': '/data/movies/local.mkv',
                        },
                    ],
                })
            if request.url.path == '/emby/Videos/99/stream':
                return httpx.Response(200, content=b'local-video-bytes', headers={'content-type': 'video/x-matroska'})
            if request.url.path == '/emby/System/Info/Public':
                return httpx.Response(200, json={'ServerName': 'HomeEmby'})
            return httpx.Response(404)

        upstream = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        app = build_proxy_app(service, 'http://192.168.0.2:8096', direct_path=True, upstream_client=upstream)

        with TestClient(app, headers=dict(EMBY_AUTH)) as client:
            # 1. Normal Emby request passes through transparently.
            info = client.get('/emby/System/Info/Public')
            self.assertEqual(info.status_code, 200)
            self.assertEqual(info.json(), {'ServerName': 'HomeEmby'})

            # 2. PlaybackInfo records MediaSource tokens immediately without calling 115 or blocking.
            pb = client.post('/emby/Items/42/PlaybackInfo', headers={'User-Agent': 'SenPlayer/2.0'})
            self.assertEqual(pb.status_code, 200)
            sources = pb.json()['MediaSources']
            self.assertEqual(sources[0]['Path'], f'http://192.168.0.2:3000/api/v1/plugin/P115Tool/play/{TOKEN}')
            self.assertEqual(sources[1]['Path'], '/data/movies/local.mkv')
            self.assertEqual(service.calls, [])

            # 3. /Videos/42/stream redirects directly to 115 CDN using cached MediaSource token.
            with self.assertLogs('p115tool.emby_proxy', level='INFO') as logs:
                stream = client.get(
                    '/emby/Videos/42/stream?MediaSourceId=ms-1',
                    headers={'User-Agent': 'Infuse/8.0'},
                    follow_redirects=False,
                )
            self.assertEqual(stream.status_code, 302)
            self.assertEqual(stream.headers['location'], DIRECT_LINK)
            self.assertEqual(service.calls, [(TOKEN, 'Infuse/8.0')])
            self.assertNotIn(TOKEN, '\n'.join(logs.output))
            self.assertNotIn(DIRECT_LINK, '\n'.join(logs.output))

            # 4. Local non-STRM video stream passes through transparently.
            local_stream = client.get('/emby/Videos/99/stream', headers={'User-Agent': 'Infuse/8.0'})
            self.assertEqual(local_stream.status_code, 200)
            self.assertEqual(local_stream.content, b'local-video-bytes')

    def test_playback_info_does_not_contend_and_stream_head_relays_to_get(self):
        service = FakeService()
        lan_url = f'http://192.168.0.2:3000/api/v1/plugin/P115Tool/play/{TOKEN}'

        def handler(request: httpx.Request):
            if request.url.path == '/emby/Items/42/PlaybackInfo':
                return httpx.Response(200, json={'MediaSources': [{'Id': 'ms-1', 'Path': lan_url}]})
            return httpx.Response(404)

        upstream = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        app = build_proxy_app(service, 'http://192.168.0.2:8096', direct_path=False, upstream_client=upstream)
        with TestClient(app, headers=dict(EMBY_AUTH)) as client:
            # PlaybackInfo uses API UA and passes through immediately without calling service.play.
            pb = client.post('/emby/Items/42/PlaybackInfo', headers={'User-Agent': 'SenPlayer-API/2.0'})
            self.assertEqual(pb.status_code, 200)
            self.assertEqual(pb.json()['MediaSources'][0]['Path'], lan_url)
            self.assertEqual(service.calls, [])

            # Player stream HEAD resolves once with player UA, then GET reuses it with 0 extra calls.
            head = client.head(
                '/emby/Videos/42/stream?MediaSourceId=ms-1',
                headers={'User-Agent': 'SenPlayer-MPV/2.0'},
                follow_redirects=False,
            )
            stream = client.get(
                '/emby/Videos/42/stream?MediaSourceId=ms-1',
                headers={'User-Agent': 'SenPlayer-MPV/2.0'},
                follow_redirects=False,
            )
        self.assertEqual(head.status_code, 302)
        self.assertEqual(stream.status_code, 302)
        self.assertEqual(stream.headers['location'], DIRECT_LINK)
        self.assertEqual(service.calls, [(TOKEN, 'SenPlayer-MPV/2.0')])

    def test_playback_info_failure_keeps_original_path(self):
        service = FakeService(fail=True)
        lan_url = f'http://192.168.0.2:3000/api/v1/plugin/P115Tool/play/{TOKEN}'

        def handler(request: httpx.Request):
            return httpx.Response(200, json={'MediaSources': [{'Id': 'ms-1', 'Path': lan_url}]})

        upstream = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        app = build_proxy_app(service, 'http://192.168.0.2:8096', direct_path=True, upstream_client=upstream)
        with TestClient(app, headers=dict(EMBY_AUTH)) as client:
            pb = client.post('/emby/Items/42/PlaybackInfo', headers={'User-Agent': 'SenPlayer/2.0'})
        self.assertEqual(pb.status_code, 200)
        self.assertEqual(pb.json()['MediaSources'][0]['Path'], lan_url)

    def test_playback_info_get_retries_one_upstream_read_timeout(self):
        service = FakeService()
        requests = []
        payload = {'PlaySessionId': 'from-emby', 'MediaSources': []}

        def handler(request):
            requests.append(request)
            if len(requests) == 1:
                raise httpx.ReadTimeout('fixture timeout', request=request)
            return httpx.Response(200, json=payload)

        upstream = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with TestClient(build_proxy_app(service, 'http://emby.test', upstream_client=upstream),
                        headers=dict(EMBY_AUTH)) as client:
            response = client.get('/emby/Items/42/PlaybackInfo?UserId=fixture', headers={'X-Emby-Token': 'fixture-auth'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), payload)
        self.assertEqual([(r.method, r.url.params['UserId'], r.headers['X-Emby-Token']) for r in requests],
                         [('GET', 'fixture', 'fixture-auth')] * 2)
        self.assertLessEqual(requests[1].extensions['timeout']['read'], 5)
        self.assertEqual(service.calls, [])

    def test_persistent_playback_info_timeout_is_504_with_bounded_retries(self):
        service = FakeService()
        requests = []
        auth = 'fixture-private-emby-auth'

        def handler(request):
            requests.append(request.method)
            raise httpx.ReadTimeout(auth, request=request)

        upstream = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with TestClient(build_proxy_app(service, 'http://emby.test', upstream_client=upstream),
                        headers=dict(EMBY_AUTH)) as client:
            for method, expected in (('POST', ['POST']), ('GET', ['GET', 'GET'])):
                with self.subTest(method=method), self.assertLogs('p115tool.emby_proxy', level='WARNING') as logs:
                    requests.clear()
                    response = client.request(method, '/emby/Items/42/PlaybackInfo', headers={'X-Emby-Token': auth})
                    self.assertEqual(response.status_code, 504)
                    self.assertEqual(requests, expected)
                    self.assertIn('ReadTimeout', logs.output[0])
                    self.assertIn('耗时=', logs.output[0])
                    self.assertNotIn(auth, logs.output[0] + response.text)

    def test_explicit_local_version_does_not_use_another_sources_115_link(self):
        service = FakeService()
        lan_url = f'http://moviepilot.test/api/v1/plugin/P115Tool/play/{TOKEN}'
        payload = {'Path': lan_url, 'MediaSources': [
            {'Id': 'cloud', 'Path': lan_url}, {'Id': 'local', 'Path': '/movies/local.mkv'},
        ]}

        def handler(request):
            if request.url.path in ('/emby/Items/42/PlaybackInfo', '/emby/Items/42'):
                return httpx.Response(200, json=payload)
            return httpx.Response(200, content=b'local-video')

        upstream = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with TestClient(build_proxy_app(service, 'http://emby.test', upstream_client=upstream),
                        headers=dict(EMBY_AUTH)) as client:
            for when in ('before-playback-info', 'after-playback-info'):
                with self.subTest(when=when):
                    local = client.get('/emby/Videos/42/stream?MediaSourceId=local',
                                       headers={'X-Emby-Token': 'fixture-auth'}, follow_redirects=False)
                    self.assertEqual(local.status_code, 200)
                    self.assertEqual(local.content, b'local-video')
                    self.assertEqual(service.calls, [])
                client.get('/emby/Items/42/PlaybackInfo')
            unspecified = client.get('/emby/Videos/42/stream', follow_redirects=False)
            cloud = client.get('/emby/Videos/42/stream?MEDIASOURCEID=cloud&Static=true', follow_redirects=False)
        self.assertEqual(unspecified.status_code, 200)
        self.assertEqual(cloud.status_code, 302)
        self.assertEqual(cloud.headers['location'], DIRECT_LINK)
        self.assertEqual(len(service.calls), 1)

    def test_explicit_transcoding_request_is_forwarded_to_emby(self):
        service = FakeService()
        lan_url = f'http://moviepilot.test/api/v1/plugin/P115Tool/play/{TOKEN}'

        def handler(request):
            if request.url.path.endswith('/PlaybackInfo'):
                return httpx.Response(200, json={'MediaSources': [{'Id': 'cloud', 'Path': lan_url}]})
            return httpx.Response(200, content=b'emby-transcode')

        upstream = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with TestClient(build_proxy_app(service, 'http://emby.test', upstream_client=upstream),
                        headers=dict(EMBY_AUTH)) as client:
            client.get('/emby/Items/42/PlaybackInfo')
            response = client.get('/emby/Videos/42/stream.mp4?MediaSourceId=cloud&Static=false', follow_redirects=False)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'emby-transcode')
        self.assertEqual(service.calls, [])

    def test_proxy_preserves_prefix_encoded_path_and_headers_on_passthrough(self):
        service = FakeService()
        seen = []

        def handler(request):
            seen.append((request.url.raw_path, request.headers))
            return httpx.Response(200, content=b'ok', headers=[
                ('Set-Cookie', 'one=1'), ('Set-Cookie', 'two=2'),
                ('Connection', 'X-Hop'), ('X-Hop', 'removed'),
            ])

        upstream = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        app = build_proxy_app(service, 'http://emby.test/library/emby/', upstream_client=upstream)
        with TestClient(app) as client:
            response = client.get('/emby/Items/a%2Fb?x=a%2Fb&x=c', headers={
                'Connection': 'X-Private', 'X-Private': 'removed',
            })
            client.cookies.clear()
            client.get('/library/emby/System/Info/Public')
        self.assertEqual(seen[0][0], b'/library/emby/Items/a%2Fb?x=a%2Fb&x=c')
        self.assertNotIn('x-private', seen[0][1])
        self.assertEqual(seen[1][0], b'/library/emby/System/Info/Public')
        self.assertNotIn('cookie', seen[1][1])
        self.assertEqual(response.headers.get_list('set-cookie'), ['one=1', 'two=2'])
        self.assertNotIn('x-hop', response.headers)

    def test_cached_playback_info_requires_the_same_emby_credentials(self):
        service = FakeService()
        lan_url = service.config.playback_url(TOKEN)

        def handler(request):
            if request.headers.get('x-emby-token') != EMBY_AUTH['X-Emby-Token']:
                return httpx.Response(401)
            return httpx.Response(200, json={'MediaSources': [{'Id': 'cloud', 'Path': lan_url}]})

        upstream = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        app = build_proxy_app(service, 'http://emby.test', upstream_client=upstream)
        with TestClient(app, follow_redirects=False) as client:
            self.assertEqual(client.get('/emby/Items/42/PlaybackInfo', headers=EMBY_AUTH).status_code, 200)
            stream = '/emby/Videos/42/stream?MediaSourceId=cloud'
            for headers in ({}, {'X-Emby-Token': 'other-fixture'}):
                self.assertEqual(client.get(stream, headers=headers).status_code, 401)
            self.assertEqual(service.calls, [])
            self.assertEqual(client.get(stream, headers=EMBY_AUTH).headers['location'], DIRECT_LINK)

    def test_cold_stream_uses_authenticated_playback_info_and_moviepilot_base_path(self):
        service = FakeService()
        service.config = Config.from_dict({'public_url': 'http://moviepilot.test/mp'})
        lan_url = service.config.playback_url(TOKEN)

        def handler(request):
            self.assertEqual(request.method, 'GET')
            self.assertEqual(request.url.path, '/emby/Items/42/PlaybackInfo')
            self.assertEqual(request.url.params['api_key'], 'fixture')
            self.assertEqual(request.url.params['userid'], 'user')
            return httpx.Response(200, json={'MediaSources': [{'Id': 'cloud', 'Path': lan_url}]})

        upstream = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        app = build_proxy_app(service, 'http://emby.test/emby', upstream_client=upstream)
        with TestClient(app, follow_redirects=False) as client:
            response = client.get('/Videos/42/original.mkv?MediaSourceId=cloud&API_KEY=fixture&UserId=user')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['location'], DIRECT_LINK)

    def test_overlapping_stream_head_and_get_share_one_link_lookup(self):
        self.assert_overlapping_stream_lookups('session-a', expected_calls=1)

    def test_overlapping_streams_in_different_sessions_use_separate_link_lookups(self):
        self.assert_overlapping_stream_lookups('session-b', expected_calls=2)

    def assert_overlapping_stream_lookups(self, get_session, *, expected_calls):
        service = FakeService()
        lan_url = f'http://moviepilot.test/api/v1/plugin/P115Tool/play/{TOKEN}'
        path = '/emby/Videos/42/stream'
        original_play = service.play

        async def exercise():
            loop = asyncio.get_running_loop()
            head_resolving = asyncio.Event()
            get_entered = asyncio.Event()
            release = threading.Event()

            def play(token, ua):
                loop.call_soon_threadsafe(head_resolving.set)
                if not release.wait(4):
                    raise TimeoutError('Fixture lookup was not released')
                return original_play(token, ua)

            service.play = play
            upstream = httpx.AsyncClient(transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={'MediaSources': [{'Id': 'ms-1', 'Path': lan_url}]})))
            app = build_proxy_app(service, 'http://emby.test', upstream_client=upstream)

            async def observed(scope, receive, send):
                if scope['method'] == 'GET' and scope['path'] == path:
                    get_entered.set()
                await app(scope, receive, send)

            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=observed), base_url='http://proxy.test',
                headers={**EMBY_AUTH, 'User-Agent': 'Player fixture'},
            ) as client:
                await client.post('/emby/Items/42/PlaybackInfo')
                head = asyncio.create_task(client.head(path, params={'PlaySessionId': 'session-a'}))
                try:
                    await asyncio.wait_for(head_resolving.wait(), 2)
                    get = asyncio.create_task(client.get(path, params={'playsessionid': get_session}))
                    await asyncio.wait_for(get_entered.wait(), 2)
                finally:
                    release.set()
                for response in await asyncio.gather(head, get):
                    self.assertEqual(response.status_code, 302)
                    self.assertEqual(response.headers['location'], DIRECT_LINK)
                self.assertEqual(service.calls, [(TOKEN, 'Player fixture')] * expected_calls)
                self.assertEqual((await client.get(path, params={'PlaySessionId': get_session})).status_code, 302)
                self.assertEqual(len(service.calls), expected_calls + 1)

        asyncio.run(exercise())

    def test_proxy_server_starts_and_closes_cleanly(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]

        service = FakeService()
        service.config = Config.from_dict({
            'emby_proxy_enabled': True,
            'emby_url': 'http://127.0.0.1:1',
            'emby_proxy_port': port,
        })
        server = EmbyProxyServer(service)
        server.start()
        try:
            self.assertIsNotNone(server._server)
            self.assertTrue(server._server.started)
        finally:
            server.close()
        self.assertIsNone(server._server)


if __name__ == '__main__':
    unittest.main()
