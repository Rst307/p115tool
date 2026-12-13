import asyncio
import json
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from p115tool import P115Tool
from p115tool.ai_imports import AIImports, routes
from p115tool.config import Config
from p115tool.models import RemoteFile
from p115tool.service import Service


LINK = 'https://115.com/s/externalsample'
BODY = {'link': LINK, 'password': 'x7qz'}
URL = '/ai/imports'


class ReadOnlyDrive:
    def __init__(self):
        self.reads = 0

    def share_files(self, code, password, cid):
        self.reads += 1
        if (code, password) != ('externalsample', 'x7qz'):
            raise ValueError('PRIVATE UPSTREAM ' + password)
        yield RemoteFile('7', 'Show.S01E01.mkv', 100, 'A' * 40)

    def close(self):
        pass


class AIImportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Config.from_dict(dict(enabled=True, cookie='mock-cookie', data_dir=tmp.name,
                                            strm_dir=str(Path(tmp.name) / 'strm'), public_url='http://mp:3000'))
        self.plugin = P115Tool()
        self.drive = ReadOnlyDrive()
        self.service = self.plugin._service = Service(self.config, self.drive,
            virtual_organizer=lambda path: '电视剧/Show/' + path)
        self.addCleanup(self.service.close)
        self.admin = True

        async def auth():
            return types.SimpleNamespace(is_active=True, is_superuser=self.admin)

        app = FastAPI()
        with patch('p115tool.native_ui.import_module', return_value=types.SimpleNamespace(get_current_active_superuser_async=auth)):
            for route in self.plugin.get_api():
                app.add_api_route(route['path'], route['endpoint'], methods=route['methods'],
                                  dependencies=route.get('dependencies', []))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def issue(self):
        result = self.client.post('/native/action', json={'action': 'issue_ai_key'})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.headers['cache-control'], 'no-store')
        self.key = result.json()['key']
        self.headers = {'Authorization': 'Bearer ' + self.key}
        return self.headers

    def wait(self):
        worker = self.service.storage._thread
        if worker:
            worker.join(5)
        self.assertFalse(self.service.storage.busy)

    def test_disabled_admin_only_rotation_persistence_and_revoke(self):
        self.assertFalse(self.service.ai_imports.status()['enabled'])
        dummy = {'authorization': 'Bearer p115_' + 'a' * 43}
        for headers in ({}, dummy):
            self.assertEqual(self.client.post(URL, content='bad', headers=headers).status_code, 401)
        self.admin = False
        for action in ('issue_ai_key', 'revoke_ai_key'):
            self.assertEqual(self.client.post('/native/action', json={'action': action}).status_code, 403)
        self.admin = True
        old = self.issue()
        self.assertNotIn(self.key, self.service.ai_imports.path.read_text())
        status = self.client.post('/native/data', json={'kind': 'ai_imports'})
        self.assertEqual(status.json(), {'ready': True, 'enabled': True})
        self.assertTrue(AIImports(self.service).accepts(self.key))
        self.issue()
        self.assertEqual(self.client.post(URL, headers=old, json=BODY).status_code, 401)
        self.assertEqual(self.client.post(URL, headers=[*self.headers.items(), *old.items()], json=BODY).status_code, 401)
        self.client.post('/native/action', json={'action': 'revoke_ai_key'})
        self.assertFalse(AIImports(self.service).accepts(self.key))
        self.assertEqual(self.client.post(URL, headers=self.headers, json=BODY).status_code, 401)
        self.assertFalse(self.drive.reads)

    def test_virtual_import_and_replay_return_only_counts(self):
        first = self.client.post(URL, headers=self.issue(), json=BODY)
        self.assertEqual(first.status_code, 202)
        self.wait()
        tid = first.json()['task_id']
        result = self.client.get(URL + '/' + tid, headers=self.headers)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json(), dict(state='DONE', task_id=tid, total=1, done=1, failed=0, found=1, skipped=0))
        self.assertEqual(result.headers['cache-control'], 'no-store')
        row = self.service.query('SELECT kind, strm_path, token FROM resource_storage JOIN strm_files ON media_id=file_id', one=True)
        self.assertEqual(row['kind'], 'VIRTUAL')
        self.assertIn(row['token'], Path(row['strm_path']).read_text())
        replay = self.client.post(URL, headers=self.headers, json={'link': LINK + '?password=x7qz'})
        self.assertEqual(replay.json(), result.json())
        self.assertEqual(self.drive.reads, 1)
        for secret in (self.key, 'mock-cookie', row['token'], 'externalsample', 'x7qz', 'Show'):
            self.assertNotIn(secret, first.text + result.text)
        self.service.storage.clear_import_history()
        self.assertEqual(self.client.get(URL + '/' + tid, headers=self.headers).status_code, 404)

    def test_queued_dedup_and_task_ownership(self):
        with patch.object(self.service, '_worker', types.SimpleNamespace(is_alive=lambda: True)):
            tid = self.service.storage.start('import', BODY)['task_id']
            self.assertEqual(self.client.get(URL + '/' + tid, headers=self.issue()).status_code, 404)
            collision = self.client.post(URL, headers=self.headers, json=BODY)
            self.assertEqual(collision.json(), {'error': 'SHARE_BUSY'})
            payload = {'link': LINK + '2'}
            queued = self.client.post(URL, headers=self.headers, json=payload).json()
            self.assertEqual(queued['state'], 'QUEUED')
            again = self.client.post(URL, headers=self.headers, json=payload).json()
            self.assertEqual(again, queued)
            self.assertEqual(self.service.storage.import_queue()['pending'], 2)
            self.assertEqual(self.client.get(URL + '/' + queued['task_id'], headers=self.issue()).status_code, 404)

    def test_invalid_body_and_privileged_fields_never_enqueue(self):
        self.issue()
        for payload in ({}, {**BODY, 'action': 'cleanup'}, {**BODY, 'auto_upgrade': True},
                        {'link': 'http://localhost/s/externalsample'}, {'link': 1},
                        {**BODY, 'link': LINK + '?password=bad1'}, {**BODY, 'password': None}):
            result = self.client.post(URL, headers=self.headers, json=payload)
            self.assertEqual(result.status_code, 422)
            self.assertNotIn('x7qz', result.text)
        self.assertEqual(self.client.post(URL + '?key=test', headers=self.headers, json=BODY).status_code, 400)
        self.assertEqual(self.client.post(URL, headers=self.headers, content='test').status_code, 415)
        headers = {**self.headers, 'Content-Type': 'application/json'}
        for body, status in [(b'{"link":"x","link":"y"}', 422), (b'\xff', 422), (b'x'*4097, 413)]:
            self.assertEqual(self.client.post(URL, headers=headers, content=body).status_code, status)
        self.assertEqual(self.drive.reads, 0)

    def test_cookie_pause_queue_full_and_rate_limit(self):
        self.issue()
        with patch.object(self.config, 'use_moviepilot_auth', True):
            self.assertEqual(self.client.post(URL, json=BODY, headers=self.headers).status_code, 409)
        with patch.object(self.service.storage, 'start', return_value={'state':'QUEUE_FULL'}):
            for _ in range(10):
                self.assertEqual(self.client.post(URL, json=BODY, headers=self.headers).json()['error'], 'QUEUE_FULL')
        result = self.client.post(URL, json=BODY, headers=self.headers)
        self.assertEqual(result.status_code, 429)
        self.assertEqual(result.json()['error'], 'RATE_LIMITED')
        self.assertEqual(self.client.get(URL + '/unknown', headers=self.headers).status_code, 404)
        self.assertFalse(self.drive.reads)

    def test_failure_is_sanitized(self):
        queued = self.client.post(URL, headers=self.issue(), json={**BODY, 'password':'bad1'})
        self.wait()
        task = self.client.get(URL + '/' + queued.json()['task_id'], headers=self.headers)
        self.assertEqual(task.json()['state'], 'FAILED')
        self.assertEqual(task.json()['error'], 'IMPORT_FAILED')
        self.assertNotIn('bad1', task.text)
        self.assertNotIn('PRIVATE', task.text)

    def test_revocation_while_reading_body(self):
        self.issue()

        async def receive():
            self.service.ai_imports.revoke()
            return {'type':'http.request', 'body': json.dumps(BODY).encode()}

        req = Request({'type':'http', 'method':'POST', 'headers':[
            (b'authorization', self.headers['Authorization'].encode()), (b'content-type', b'application/json')]}, receive)
        result = asyncio.run(routes(self.plugin)[0]['endpoint'](req))
        self.assertEqual(result.status_code, 401)
        self.assertFalse(self.drive.reads)
