import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import httpx
from starlette.testclient import TestClient

from p115tool.config import Config
from p115tool.emby_proxy import build_proxy_app
from p115tool.models import DownloadLink, RemoteFile
from p115tool.service import Service
from test_emby_proxy import FakeService, TOKEN


class Drive:
    def __init__(self):
        self.calls = []
        self.files = {}
        self.timeout = None
        self.hook = lambda *args: None
        self.ids = iter(range(100, 200))

    def directory_path(self, cid):
        return '/tmp'

    def create_temp_directory(self, parent, name):
        cid = str(next(self.ids))
        self.files[cid] = RemoteFile(cid, name, 0, '', parent, is_dir=True)
        return cid

    def receive_to_temp(self, code, password, fid, cid):
        self.hook('receive', cid)
        self.calls.append(('receive', fid))
        if self.timeout:
            raise TimeoutError()
        file_id = str(next(self.ids))
        self.files[file_id] = RemoteFile(file_id, f'S01E{int(fid):02d}.mkv', 100, 'B'*40, cid, 'fixture')

    def stat(self, fid):
        return self.files[fid]

    def list_files(self, cid):
        self.calls.append(('list', cid))
        return [file for file in self.files.values() if file.parent_id == cid]

    def normal_link(self, code, ua):
        self.calls.append(('normal_link', ua))
        return DownloadLink('https://cdn.115.com/mock', {})

    def close(self):
        pass


class ProxyTests(unittest.TestCase):
    def test_simultaneous_lookup_and_timing(self):
        async def exercise():
            queries = []
            async def handler(request):
                queries.append(request.url.path)
                await asyncio.sleep(.05)
                return httpx.Response(200, json={'MediaSources': [
                    {'Id': 'a', 'Path': 'http://mp/api/v1/plugin/P115Tool/play/' + TOKEN}]})
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as upstream:
                app = build_proxy_app(FakeService(), 'http://emby', upstream_client=upstream)
                async with app.router.lifespan_context(app), httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app), base_url='http://proxy',
                        headers={'X-Emby-Token': 'fixture'}) as client:
                    path = '/emby/Videos/42/stream?MediaSourceId=a&PlaySessionId=session'
                    responses = await asyncio.gather(client.head(path), client.get(path))
                    self.assertEqual(queries, ['/emby/Items/42/PlaybackInfo'])
                    for response in responses:
                        self.assertEqual(response.status_code, 302)
                        self.assertIn('emby-lookup;dur=', response.headers['server-timing'])
        asyncio.run(exercise())


class EpisodeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Config.from_dict(dict(enabled=True, data_dir=tmp.name,
            strm_dir=str(Path(tmp.name)/'strm'), temp_cid='90', emby_prefetch_next=True))
        self.drive = Drive()
        self.service = Service(self.config, self.drive)
        self.addCleanup(self.service.close)
        self.config.emby_proxy_enabled = True
        self.current = self.episode(1)
        self.next = self.episode(2)
        self.episode(3)

    def episode(self, number, identity=None):
        mid = f'v_{number}'
        name = f'S01E{number:02d}.mkv'
        token = self.service.register(RemoteFile(mid, name, 100, 'B'*40), name)
        self.service.write_output(mid, name, token)
        self.service.query("INSERT INTO resource_storage(media_id,kind,stage,share_code,share_fid) "
                           "VALUES(?,'VIRTUAL','READY','external1',?)", (mid,str(number)))
        self.service.query("INSERT INTO virtual_editions VALUES(?,?,?,'[]')",
                           (mid,mid,identity or f'tv:19:1:{number}|'))
        return token

    def test_proxy_prefetch_after_accepted_progress(self):
        code = 403
        def handler(request):
            if request.url.path.endswith('PlaybackInfo'):
                return httpx.Response(200, json={'PlaySessionId':'session','MediaSources':[
                    {'Id':'a','RunTimeTicks':1000,'Path':self.config.playback_url(self.current)}]})
            return httpx.Response(code)
        upstream = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        app = build_proxy_app(self.service, 'http://emby', upstream_client=upstream)
        started, release = threading.Event(), threading.Event()
        def hook(op, cid):
            if op == 'receive':
                started.set()
                if not release.wait(3):
                    raise TimeoutError()
        self.drive.hook = hook
        with TestClient(app) as client, patch.object(self.service, 'prefetch_next',
                wraps=self.service.prefetch_next) as submit:
            response = client.post('/emby/Items/42/PlaybackInfo')
            self.assertIn('emby-info', response.headers['server-timing'])
            def report(**extra):
                data = dict(ItemId='42', PlaySessionId='session', MediaSourceId='a', PositionTicks=800)
                return client.post('/emby/Sessions/Playing/Progress', json={**data, **extra})
            self.assertEqual(report().status_code, 403)
            code = 204
            for kwargs in [dict(PositionTicks=799), dict(IsPaused=True), dict(ItemId='43'),
                           dict(MediaSourceId='b'), dict(PlaySessionId='other'),dict(PositionTicks=True)]:
                self.assertEqual(report(**kwargs).status_code, 204)
            submit.assert_not_called()
            try:
                self.assertEqual(report().status_code, 204)
                self.assertTrue(started.wait(2))
                report()
                submit.assert_called_once_with(self.current)
            finally:
                release.set()
        self.assertTrue(self.service.play(self.next, 'player'))
        self.assertEqual([c for c in self.drive.calls if c[0]=='receive'], [('receive','2')])
        self.assertEqual(sum(c[0]=='normal_link' for c in self.drive.calls), 1)
        self.assertIsNone(self.service.storage.copy('v_3'))

    def test_disabled_native_and_ambiguous_skip(self):
        self.assertFalse(Config().emby_prefetch_next)
        with self.assertRaises(ValueError):
            Config.from_dict({'emby_prefetch_next': 'false'})
        for field, value in [('emby_prefetch_next', False), ('use_moviepilot_auth', True),
                             ('temp_cid',''), ('emby_proxy_enabled',False)]:
            with patch.object(self.config, field, value):
                self.assertFalse(self.service.prefetch_next(self.current))
        self.episode(4, 'tv:19:1:2|')
        self.assertFalse(self.service.storage.playback.prepare_next(self.current))
        self.assertEqual(self.drive.calls, [])

    def test_unknown_checkpoint_and_changed_output_are_preserved(self):
        self.drive.timeout = 'receive'
        with self.assertRaises(RuntimeError):
            self.service.storage.playback.prepare_next(self.current)
        self.assertFalse(self.service.storage.playback.prepare_next(self.current))
        self.assertEqual(self.service.storage.copy('v_2')['stage'], 'RECEIVE_UNKNOWN')
        self.assertEqual(self.drive.calls.count(('receive','2')), 1)
        Path(self.service.storage.row('v_3')['strm_path']).write_text('changed')
        self.assertFalse(self.service.storage.playback.prepare_next(self.next))
        self.assertIsNone(self.service.storage.copy('v_3'))

    def test_overlapping_root_reads_only(self):
        playback = self.service.storage.playback
        started, release = threading.Event(), threading.Event()
        def root(cid):
            started.set()
            self.assertTrue(release.wait(3))
            return '/temp'
        self.drive.temporary_root_path = Mock(side_effect=root)
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(playback.create_copy_folder, 'v_1', '90')
            self.assertTrue(started.wait(1))
            try:
                second = pool.submit(playback.create_copy_folder, 'v_2', '90')
                with self.assertRaises(TimeoutError):
                    second.result(.1)
            finally:
                release.set()
            self.assertNotEqual(first.result()['folder_cid'], second.result()['folder_cid'])
        self.drive.temporary_root_path.assert_called_once()
        playback.create_copy_folder('v_3', '90')
        self.assertEqual(self.drive.temporary_root_path.call_count, 2)

    def test_concurrent_first_play_reuses_check_but_independent_play_reads_again(self):
        started, release = threading.Event(), threading.Event()
        def hook(op, cid):
            started.set()
            self.assertTrue(release.wait(3))
        self.drive.hook = hook
        with ThreadPoolExecutor(2) as pool:
            probe = pool.submit(self.service.play, self.current, 'probe')
            self.assertTrue(started.wait(2))
            try:
                player = pool.submit(self.service.play, self.current, 'player')
                with self.assertRaises(TimeoutError):
                    player.result(.1)
            finally:
                release.set()
            self.assertEqual(probe.result(), player.result())
        self.assertEqual([c[0] for c in self.drive.calls], ['receive','list','normal_link','normal_link'])
        self.service.play(self.current, 'later')
        self.assertEqual(sum(c[0]=='list' for c in self.drive.calls), 2)
