import json
import os
import unittest
from unittest.mock import patch, Mock

from fastapi.testclient import TestClient
from app import auth
from api.index import app


class EpubTranslationTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"BASE_URL":"https://local.test", "GOOGLE_CLIENT_ID":"test",
                       "GOOGLE_CLIENT_SECRET":"test", "OWNER_EMAIL":"owner@local.test",
                       "ANTHROPIC_API_KEY":"dummy-never-send"})
        env.start()
        self.addCleanup(env.stop)
        self.client = TestClient(app, base_url="https://local.test")
        self.client.cookies.set(auth.COOKIE_NAME, auth.make_session("owner@local.test"))
        self.headers = {"origin":"https://local.test","x-epub":"1"}
        mock = patch("app.epub_translate.requests.post")
        self.upstream = mock.start()
        self.addCleanup(mock.stop)

    def send(self, texts=None):
        return self.client.post("/api/epub-translate", headers=self.headers,
                                json={"texts":texts or ["こんにちは","日本語"], "glossary":"花 = 꽃"})

    def answer(self, rows):
        self.upstream.return_value = Mock(status_code=200)
        self.upstream.return_value.json.return_value = {"stop_reason":"end_turn",
            "content":[{"type":"text","text":json.dumps({"translations":rows})}]}

    def test_owner_and_same_origin_only(self):
        self.headers["origin"]="https://external.test"
        self.assertEqual(self.send().status_code,403)
        self.headers["origin"]="https://local.test"
        self.client.cookies.set(auth.COOKIE_NAME,auth.make_session("guest@local.test"))
        self.assertEqual(self.send().status_code,403)
        self.assertEqual(self.client.get("/epub-translate").status_code,403)
        self.upstream.assert_not_called()

    def test_order_and_privacy(self):
        self.answer([{"id":1,"text":"일본어"},{"id":0,"text":"안녕하세요"}])
        page=self.client.get("/epub-translate")
        self.assertEqual(page.status_code,200)
        self.assertNotIn("dummy-never-send",page.text)
        self.assertEqual(self.send().json(),{"translations":["안녕하세요","일본어"]})
        opts=self.upstream.call_args.kwargs
        self.assertEqual(opts["headers"]["x-api-key"],"dummy-never-send")
        self.assertIn("花 = 꽃",opts["json"]["messages"][0]["content"])

    def test_no_partial_or_untrusted_errors(self):
        self.answer([{"id":1,"text":"일본어"},{"id":1,"text":"일본어"}])
        self.assertEqual(self.send().status_code,502)
        self.upstream.return_value=Mock(status_code=429,text="private")
        response=self.send()
        self.assertEqual(response.status_code,429)
        self.assertNotIn("private",response.text)

    def test_limits_and_unconfigured(self):
        self.assertEqual(self.send(["日"*4001]).status_code,400)
        self.assertEqual(self.send(["日"]*49).status_code,400)
        os.environ.pop("ANTHROPIC_API_KEY")
        self.assertEqual(self.send().status_code,503)
        self.upstream.assert_not_called()
