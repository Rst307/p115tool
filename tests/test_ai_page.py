import re
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import test_ai_imports as fixtures
from p115tool.ai_imports import AIImports
from p115tool.ai_page import COOKIE, TTL


PATH = '/ai/page'
ORIGIN = 'https://mp.example'
HEADERS = {'origin': ORIGIN, 'x-p115-page': '1', 'sec-fetch-site': 'same-origin'}


class PageTests(unittest.TestCase):
    issue = fixtures.AIImportTests.issue
    wait = fixtures.AIImportTests.wait

    def setUp(self):
        fixtures.AIImportTests.setUp(self)
        self.issue()
        self.web = self.browser()

    def browser(self):
        web = TestClient(self.client.app, base_url=ORIGIN, headers=HEADERS)
        self.addCleanup(web.close)
        return web

    def login(self, web=None):
        result = (web or self.web).post(PATH, json={'op':'login', 'key':self.key})
        self.assertEqual(result.json(), {'signed_in': True})
        self.assertNotIn(self.key, result.text + str(result.headers))
        return result

    def signed(self, web=None):
        return (web or self.web).post(PATH, json={'op':'status'}).json()['signed_in']

    def test_page_nonce_and_no_secrets(self):
        page = self.web.get(PATH)
        self.assertEqual(page.status_code, 200)
        self.assertIn('虚拟加剧', page.text)
        self.assertNotIn(self.key, page.text)
        self.assertNotIn('mock-cookie', page.text)
        self.assertNotIn('localStorage', page.text)
        nonce = re.search(r'<script nonce="([^"]+)">', page.text)[1]
        self.assertIn('nonce-' + nonce, page.headers['content-security-policy'])
        self.assertNotIn(nonce, self.web.get(PATH).text)
        self.assertEqual(page.headers['x-frame-options'], 'DENY')
        self.assertEqual(page.headers['cache-control'], 'no-store')
        self.assertEqual(self.web.get(PATH + '?key=x').status_code, 400)

    def test_cookie_scope_restart_and_logout_invalidates_copied_cookie(self):
        self.assertFalse(self.signed())
        result = self.login()
        for flag in ('Secure','HttpOnly','SameSite=strict','Path=/ai/page','Max-Age='+str(TTL)):
            self.assertIn(flag, result.headers['set-cookie'])
        raw = self.web.cookies.get(COOKIE)
        self.assertTrue(self.signed())
        self.assertNotIn(raw, str(self.service.query('SELECT * FROM ai_page_sessions')))
        self.service.ai_imports = AIImports(self.service)
        self.assertTrue(self.signed())
        self.assertEqual(self.web.post(fixtures.URL, json=fixtures.BODY).status_code, 401)
        self.assertEqual(self.web.post(PATH, json={'op':'logout'}).json(), {'signed_in':False})
        self.assertFalse(self.signed())
        self.web.cookies.set(COOKIE, raw)
        self.assertFalse(self.signed())

    def test_expiry_rotation_and_admin_revocation(self):
        self.login()
        self.service.query('UPDATE ai_page_sessions SET expires=1')
        self.assertFalse(self.signed())
        self.login()
        self.issue()
        self.assertFalse(self.signed())
        self.login()
        other = self.browser()
        self.login(other)
        self.admin = False
        action = {'action':'revoke_ai_sessions'}
        self.assertEqual(self.client.post('/native/action', json=action).status_code, 403)
        self.assertTrue(self.signed())
        self.admin = True
        self.assertTrue(self.client.post('/native/action', json=action).json()['enabled'])
        self.assertFalse(self.signed())
        self.assertFalse(self.signed(other))
        self.login()
        self.client.post('/native/action', json={'action':'revoke_ai_key'})
        self.assertFalse(self.signed())

    def test_reject_forged_origin_and_privileged_operations(self):
        body = {'op':'import', **fixtures.BODY}
        self.assertEqual(self.web.post(PATH, json=body).status_code, 401)
        self.login()
        for headers in ({'origin':'https://other.example'}, {'origin':'http://mp.example'},
                        {'sec-fetch-site':'cross-site'}, {'x-p115-page':''}):
            self.assertEqual(self.web.post(PATH, headers=headers, json=body).status_code, 403)
        self.assertEqual(self.client.post(PATH, json=body).status_code, 403)
        self.assertEqual(self.web.post(PATH, content='bad').status_code, 415)
        for payload in ({**body, 'auto_upgrade':True}, {'op':'delete'}, {'op':'issue_ai_key'},
                        {'op':'task', 'task_id':1}, {'op':'status', 'key':self.key}):
            self.assertEqual(self.web.post(PATH, json=payload).status_code, 422)
        for content, status in [(b'x'*4097,413),(b'{"op":"status","op":"login"}',422)]:
            self.assertEqual(self.web.post(PATH, content=content, headers={'content-type':'application/json'}).status_code, status)
        self.assertEqual(self.drive.reads, 0)

    def test_virtual_import_restores_only_own_latest_and_hides_secrets(self):
        self.login()
        result = self.web.post(PATH, json={'op':'import', **fixtures.BODY})
        self.assertEqual(result.status_code, 202)
        self.wait()
        task_id = result.json()['task_id']
        self.assertEqual(self.web.post(PATH, json={'op':'status'}).json()['task_id'], task_id)
        other = self.browser()
        self.login(other)
        self.assertIsNone(other.post(PATH, json={'op':'status'}).json()['task_id'])
        result = self.web.post(PATH, json={'op':'task','task_id':task_id})
        self.assertEqual(result.json()['state'], 'DONE')
        self.assertEqual(result.json()['done'], 1)
        for secret in ('mock-cookie', 'externalsample', 'x7qz', self.key, 'Show'):
            self.assertNotIn(secret, result.text)
        self.assertEqual(self.service.query('SELECT kind FROM resource_storage', one=True)['kind'], 'VIRTUAL')
        repeat = self.client.post(fixtures.URL, json=fixtures.BODY, headers=self.headers)
        self.assertEqual(repeat.json(), result.json())
        self.assertEqual(self.drive.reads, 1)

    def test_session_cap_and_invalid_login_limit(self):
        self.login()
        for _ in range(10):
            self.login(self.browser())
        self.assertFalse(self.signed())
        for _ in range(20):
            self.assertEqual(self.web.post(PATH, json={'op':'login','key':'wrong'}).status_code, 401)
        self.assertEqual(self.web.post(PATH, json={'op':'login','key':'wrong'}).status_code, 429)
        with patch('p115tool.ai_page.time.time', return_value=3000000000):
            self.login()
