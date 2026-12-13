import base64
import hashlib
import json
import os
import sqlite3
import unittest
from contextlib import ExitStack, contextmanager
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from api.index import app
from app import auth, epub_library as lib, migrations


class MemoryDB:
    def __init__(self):
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.conn.execute("pragma foreign_keys=on")
        self.conn.execute("attach database ':memory:' as epub_private")
        for sql in dict(migrations.MIGRATIONS)[17].split(";"):
            if "create table" in sql:
                self.conn.execute(sql.replace("references epub_private.", "references "))

    def execute(self, sql, args):
        return self.conn.execute(sql.replace("%s","?").replace(" for update",""),args)

    @contextmanager
    def connect(self):
        with self.conn:
            yield self


@contextmanager
def mock_library():
    data = {}
    db = MemoryDB()

    def storage(method, path, **options):
        if path.startswith("bucket/"):
            return Mock(status_code=200, json=lambda: {"public":False})
        if method=="POST":
            data[path] = options["data"]
        if method=="DELETE":
            for prefix in options["json"]["prefixes"]:
                data.pop(path+"/"+prefix, None)
        return Mock(status_code=200,content=data.get(path,b""))

    with ExitStack() as stack:
        stack.callback(db.conn.close)
        stack.enter_context(patch.object(lib, "connect", db.connect))
        stack.enter_context(patch.object(lib, "storage", storage))
        stack.enter_context(patch.object(lib,"_supabase_conf",return_value=("https://mock.invalid","invalid")))
        stack.enter_context(patch.object(migrations,"database_url",return_value="mock"))
        yield data


class LibraryTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, {"BASE_URL":"https://local.test","OWNER_EMAIL":"reader@local.test",
            "GOOGLE_CLIENT_ID":"test","GOOGLE_CLIENT_SECRET":"test"}))
        self.storage = stack.enter_context(mock_library())
        self.client = TestClient(app,base_url="https://local.test")
        self.client.cookies.set(auth.COOKIE_NAME,auth.make_session("reader@local.test"))
        self.headers = {"origin":"https://local.test","x-epub":"1"}
        self.job = "b"*64
        self.raw = b"PK" + bytes(lib.CHUNK)
        self.digest = hashlib.sha256(self.raw).hexdigest()
        self.info = dict(name="book.epub", title="Demo", count=1, language="영어", hash=self.digest,
                         preset="horizontal-x4",settings=dict(model="claude-haiku-5-5",style="novel",notes="",glossary=""))

    def call(self, action, **data):
        return self.client.post("/api/epub-library/"+action,headers=self.headers,json=dict(job=self.job,**data))

    def upload(self, index, **opts):
        block = self.raw[index*lib.CHUNK:(index+1)*lib.CHUNK]
        return self.call("write",slot="source",index=index,size=len(self.raw),
                         digest=self.digest,data=base64.b64encode(block).decode(),**opts)

    def test_owner_origin_isolation(self):
        self.assertEqual(self.call("begin",info=self.info).status_code,200)
        self.assertEqual(json.loads(lib.handle("other@example.invalid","list",{}).body)["items"],[])
        self.headers["origin"]="https://other.invalid"
        self.assertEqual(self.call("list").status_code,403)
        self.headers["origin"]="https://local.test"
        self.client.cookies.set(auth.COOKIE_NAME,auth.make_session("guest@local.test"))
        for action in ("list","get","begin","append","write","read","remove"):
            self.assertEqual(self.call(action).status_code,403)

    def test_parts_and_progress(self):
        self.assertEqual(self.call("begin",info=self.info).status_code,200)
        self.assertEqual(self.upload(1).status_code,400)
        self.assertEqual(self.upload(0).status_code,200)
        self.assertEqual(self.call("read",slot="source",index=0).status_code,400)
        self.assertEqual(self.upload(1).status_code,200)
        self.assertEqual(self.upload(1).status_code,200)
        self.assertEqual(self.call("read",slot="../",index=0).status_code,400)
        parts = [self.call("read",slot="source",index=i).content for i in range(2)]
        self.assertEqual(b"".join(parts),self.raw)
        self.assertEqual(self.call("append",start=0,rows=[["테스트"]]).status_code,200)
        self.assertEqual(self.call("append",start=0,rows=[["다른 번역"]]).status_code,409)
        self.assertEqual(self.call("steps",start=0).json()["rows"],[["테스트"]])
        self.assertEqual(self.call("list").json()["items"][0]["done"],1)
        self.assertEqual(self.call("remove").status_code,200)
        self.assertEqual(self.storage,{})
        self.assertEqual(self.call("list").json()["items"],[])

    def test_never_upload_to_public_bucket(self):
        self.call("begin",info=self.info)
        with patch.object(lib,"storage",return_value=Mock(status_code=200,json=lambda:{"public":True})) as storage:
            self.assertEqual(self.upload(0).status_code,503)
            self.assertEqual(storage.call_count,1)
