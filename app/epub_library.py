"""Owner-only EPUB history. Metadata and steps in Postgres, binary parts in private Storage."""
import base64
import hashlib
import json
import re
import time

import requests
from fastapi.responses import Response

from app import epub_translate, migrations
from app.store import _supabase_conf

CHUNK = 2 * 1024 * 1024
BUCKET = "oneaigen-epub-private"
DIGEST = re.compile("[0-9a-f]{64}")
SLOT = re.compile("source|(?:original|horizontal)-(?:original|compact|x4)")


class Invalid(Exception):
    pass


def check(condition):
    if not condition:
        raise Invalid()


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def connect():
    import psycopg
    return psycopg.connect(migrations.database_url(), connect_timeout=7, prepare_threshold=None)


def storage(method, path, **kwargs):
    url, key = _supabase_conf()
    headers = {"apikey": key}
    if not key.startswith("sb_secret_"):
        headers["Authorization"] = "Bearer " + key
    headers.update(kwargs.pop("headers", {}))
    return requests.request(method, url + "/storage/v1/" + path, headers=headers,
                            timeout=(5, 25), allow_redirects=False, **kwargs)


def private_bucket():
    result = storage("GET", "bucket/" + BUCKET)
    if result.status_code in (400, 404) and str(result.json().get("statusCode", result.status_code)) in ("400","404"):
        storage("POST", "bucket", json={"id": BUCKET, "name": BUCKET, "public": False})
        result = storage("GET", "bucket/" + BUCKET)
    if result.status_code != 200 or result.json().get("public") is not False:
        raise RuntimeError("Private bucket unavailable")


def validate_info(info):
    check(isinstance(info, dict) and len(encode(info).encode()) <= 14000)
    for k, limit in (("name", 512), ("title", 512), ("language", 80), ("hash", 64)):
        check(isinstance(info.get(k), str) and 0 < len(info[k]) <= limit)
    check(DIGEST.fullmatch(info["hash"]) and info["name"].lower().endswith(".epub"))
    check(type(info.get("count")) is int and 1 <= info["count"] <= 500000)
    check(isinstance(info.get("japaneseOnly",False),bool))
    s = info.get("settings")
    check(isinstance(s, dict) and s.get("model") in (*epub_translate.MODELS, epub_translate.model()))
    check(s.get("style") in (*epub_translate.STYLES, "legacy"))
    for k, limit in (("glossary", 1200), ("notes", 500)):
        check(isinstance(s.get(k), str) and len(s[k]) <= limit)
    check(isinstance(info.get("preset"), str) and SLOT.fullmatch(info["preset"]) and info["preset"] != "source")


def descriptor(row):
    job, info, files, done, updated = row
    return dict(job=job, info=json.loads(info), files=json.loads(files), done=done, updated=updated)


def transfer(action, body, record, prefix):
    slot, i = body.get("slot"), body.get("index")
    check(isinstance(slot, str) and SLOT.fullmatch(slot) and type(i) is int and i >= 0)
    files = record["files"]
    path = f"object/{BUCKET}/{prefix}/{slot}/{i}"
    if action == "read":
        check(slot in files and i < files[slot]["parts"] and files[slot]["complete"])
        result = storage("GET", path)
        if result.status_code != 200:
            raise RuntimeError()
        return Response(result.content, media_type="application/octet-stream",
                        headers={"Cache-Control":"private, no-store", "X-Content-Type-Options":"nosniff"})
    size, digest = body.get("size"), body.get("digest")
    check(type(size) is int and 0 < size <= (80 if slot == "source" else 200)*1024*1024)
    check(isinstance(digest, str) and DIGEST.fullmatch(digest))
    if slot == "source":
        check(digest == record["info"]["hash"])
    else:
        check(record["done"] == record["info"]["count"])
    parts = (size+CHUNK-1)//CHUNK
    check(i < parts and isinstance(body.get("data"), str))
    raw = base64.b64decode(body["data"], validate=True)
    check(len(raw) == min(CHUNK, size-i*CHUNK))
    current = files.get(slot)
    if current and current["digest"] == digest and i < current["received"]:
        return None
    if i == 0:
        check(not current or not current["complete"])
        current = dict(digest=digest, size=size, parts=parts, received=0, complete=False)
    check(current and current["digest"] == digest and current["size"] == size and current["received"] == i)
    private_bucket()
    result = storage("POST", path, data=raw,
                     headers={"Content-Type":"application/octet-stream", "x-upsert":"true", "cache-control":"max-age=0"})
    if result.status_code not in (200, 201):
        raise RuntimeError()
    current["received"] += 1
    current["complete"] = current["received"] == parts
    files[slot] = current
    if slot != "source" and current["complete"]:
        record["info"]["preset"] = slot


def execute(db, email, action, body):
    columns = "select job,info,files,done,updated_at from epub_private.library where email=%s"
    if action == "list":
        offset = body.get("offset", 0)
        check(type(offset) is int and 0 <= offset <= 1000000)
        rows = db.execute(columns+" order by updated_at desc,job limit 31 offset %s", (email,offset)).fetchall()
        return epub_translate.reply(200, items=[descriptor(r) for r in rows[:30]], more=len(rows)>30)
    job = body.get("job")
    check(isinstance(job,str) and DIGEST.fullmatch(job))
    ids = (email, job)
    now = int(time.time()*1000)
    if action == "begin":
        validate_info(body.get("info"))
        db.execute("insert into epub_private.library(email,job,info,updated_at) values (%s,%s,%s,%s) "
                   "on conflict(email,job) do nothing", (*ids,encode(body["info"]),now))
    row = db.execute(columns+" and job=%s for update", ids).fetchone()
    if not row:
        return epub_translate.reply(404, error="삭제되었거나 찾을 수 없는 번역 기록입니다.")
    record = descriptor(row)
    prefix = hashlib.sha256(email.encode()).hexdigest()+"/"+job
    if action in ("begin", "get"):
        return epub_translate.reply(200, item=record)
    if action == "remove":
        paths = [f"{prefix}/{slot}/{i}" for slot, f in record["files"].items() for i in range(f["received"])]
        if paths and storage("DELETE", "object/"+BUCKET, json={"prefixes":paths}).status_code not in (200,204):
            raise RuntimeError()
        db.execute("delete from epub_private.library where email=%s and job=%s", ids)
        return epub_translate.reply(200, removed=True)
    if action in ("write", "read"):
        result = transfer(action, body, record, prefix)
        if result is not None:
            return result
    elif action in ("steps","append"):
        start = body.get("start")
        check(type(start) is int and 0 <= start <= record["done"])
        if action == "steps":
            rows = db.execute("select body from epub_private.steps where email=%s and job=%s "
                              "and idx>=%s order by idx limit 20", (*ids,start)).fetchall()
            return epub_translate.reply(200, rows=[json.loads(r[0]) for r in rows])
        check(record["files"].get("source",{}).get("complete"))
        rows = body.get("rows")
        check(isinstance(rows,list) and 1 <= len(rows) <= 20 and start+len(rows) <= record["info"]["count"])
        if start != record["done"]:
            return epub_translate.reply(409,error="다른 기기의 진행 기록이 있습니다. 서재에서 다시 열어 주세요.")
        for group in rows:
            check(isinstance(group,list) and 1 <= len(group) <= 48 and len(encode(group).encode()) <= 96000)
            check(all(isinstance(t,str) and t.strip() for t in group))
            db.execute("insert into epub_private.steps(email,job,idx,body) values (%s,%s,%s,%s)",
                       (*ids,record["done"],encode(group)))
            record["done"] += 1
    else:
        raise Invalid()
    db.execute("update epub_private.library set info=%s,files=%s,done=%s,updated_at=%s where email=%s and job=%s",
               (encode(record["info"]),encode(record["files"]),record["done"],now,*ids))
    record["updated"] = now
    return epub_translate.reply(200, item=record)


def handle(email, action, body):
    if not migrations.database_url() or not _supabase_conf():
        return epub_translate.reply(503,error="비공개 서재 연결 설정을 확인해 주세요.")
    try:
        with connect() as db:
            return execute(db,email,action,body)
    except (Invalid, ValueError, TypeError):
        return epub_translate.reply(400,error="서재 기록 또는 파일 형식을 확인해 주세요.")
    except Exception:
        return epub_translate.reply(503,error="비공개 서재에 연결하지 못했습니다. 저장 공간과 연결 상태를 확인해 주세요.")
