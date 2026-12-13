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

    def send(self, texts=None, **settings):
        return self.client.post("/api/epub-translate", headers=self.headers,
                                json={"texts":texts or ["こんにちは","日本語"], "glossary":"花 = 꽃", **settings})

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

    def test_auto_detect_mixed_languages(self):
        self.answer([{"id":i,"text":"안녕"} for i in range(4)])
        texts = ["Hello","Bonjour","こんにちは","你好"]
        self.assertEqual(self.send(texts,style="novel").status_code,200)
        payload = self.upstream.call_args.kwargs["json"]
        self.assertIn("Detect the source language",payload["system"])
        self.assertIn("Preserve existing Korean",payload["system"])
        data = json.loads(payload["messages"][0]["content"])
        self.assertEqual([x["text"] for x in data["excerpts"]],texts)

    def test_repair_preserves_only_unambiguous_results(self):
        for cause, rows in [
            ("missing", []),
            ("blank", [{"id":1,"text":" \n"}]),
            ("duplicate_id", [{"id":1,"text":"A"},{"id":1,"text":"B"}]),
            ("invalid_id", [{"id":20,"text":"A"}]),
            ("invalid_xml", [{"id":1,"text":"\x01"}]),
        ]:
            self.answer([{"id":0,"text":"번역문비밀"}]+rows)
            with self.assertLogs("app.epub_translate",level="WARNING") as logs:
                response = self.send(["원문비밀","Morning"],style="novel",batch=3,notes="요청비밀")
            self.assertEqual(response.status_code,502)
            data = response.json()
            self.assertEqual(data["cause"],cause)
            self.assertEqual(data["partial"],["번역문비밀",None])
            self.assertFalse(data["split"])
            self.assertIn(data["reference"],data["error"])
            self.assertIn(data["reference"],logs.output[0])
            self.assertIn('"batch":3',logs.output[0])
            for value in ("비밀","dummy-never-send","Morning","花"):
                self.assertNotIn(value,logs.output[0])

    def test_different_stop_causes(self):
        for stop, cause, retry in [
            ("refusal","refusal",False), ("max_tokens","max_tokens",True),
            ("model_context_window_exceeded","model_context_window_exceeded",True),
            ("private","unknown_stop",False), ("end_turn","invalid_format",True)
        ]:
            self.answer([])
            self.upstream.return_value.json.return_value={
                "stop_reason":stop, "usage":{"output_tokens":8192},
                "content":[{"type":"text","text":"private"}]}
            with self.assertLogs("app.epub_translate") as logs:
                data=self.send().json()
            self.assertEqual(data["cause"],cause)
            self.assertNotIn("private",json.dumps(data)+logs.output[0])
            self.assertEqual(data.get("split",False),retry)
            self.assertIn('"output_tokens":8192',logs.output[0])
            if retry:
                self.assertEqual(data["partial"],[None,None])

    def test_timeout_requires_explicit_retry(self):
        import requests
        self.upstream.side_effect=requests.Timeout("private")
        with self.assertLogs("app.epub_translate") as logs:
            data=self.send().json()
        self.assertEqual(data["cause"],"timeout")
        self.assertTrue(data["split"])
        self.assertNotIn("private",logs.output[0])
        self.assertEqual(self.upstream.call_count,1)

    def test_models_styles_and_continuity(self):
        self.answer([{"id":0,"text":"안녕!"}])
        for model, style, hint in [
            ("claude-sonnet-5-5","novel","소설"),
            ("claude-haiku-5-5","nonfiction","전문 용어"),
            ("claude-opus-5-5","dialogue","말버릇"),
            ("claude-sonnet-5-5","faithful","모호함"),
        ]:
            res = self.send(["こんにちは"], model=model, style=style,
                            notes="친구에게는 반말", previous="어제 잘 잤어?")
            self.assertEqual(res.status_code,200)
            payload = self.upstream.call_args.kwargs["json"]
            self.assertEqual(payload["model"],model)
            self.assertIn(hint,payload["system"])
            self.assertNotIn("친구에게는 반말",payload["system"])
            data = json.loads(payload["messages"][0]["content"])
            self.assertEqual(data["previous_ko"],"어제 잘 잤어?")
            self.assertEqual(data["style_notes"],"친구에게는 반말")
            self.assertEqual(len(data["excerpts"]),1)

    def test_unknown_settings_never_call_claude(self):
        for settings in ({"model":"unsupported"}, {"model":[]}, {"style":"unknown"}, {"style":{}},
                         {"notes":"가"*501,"style":"novel"}, {"previous":"나"*501,"style":"novel"}):
            self.assertEqual(self.send(**settings).status_code,400)
        self.upstream.assert_not_called()

    def test_server_default_and_previous_client(self):
        self.answer([{"id":0,"text":"안녕!"}])
        with patch.dict(os.environ, {"EPUB_CLAUDE_MODEL":"custom-default"}):
            self.assertEqual(self.send(["こんにちは"]).status_code,200)
            payload = self.upstream.call_args.kwargs["json"]
            self.assertEqual(payload["model"],"custom-default")
            self.assertNotIn("previous_ko",payload["messages"][0]["content"])

    def test_limits_and_unconfigured(self):
        self.assertEqual(self.send(["日"*4001]).status_code,400)
        self.assertEqual(self.send(["日"]*49).status_code,400)
        os.environ.pop("ANTHROPIC_API_KEY")
        self.assertEqual(self.send().status_code,503)
        self.upstream.assert_not_called()
