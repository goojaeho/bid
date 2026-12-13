"""Vercel 서버리스 엔트리포인트: 나라장터 실시간 검색 웹.

DB 없이 요청 시마다 나라장터 OpenAPI를 직접 호출한다.
Vercel 프로젝트 환경변수에 G2B_SERVICE_KEY 설정 필요.
"""
from __future__ import annotations

import html
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote, unquote
from zoneinfo import ZoneInfo

sys.path.append(str(Path(__file__).resolve().parent.parent))

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

import json

from fastapi.responses import RedirectResponse

from fastapi import Body

from app import (auth, english, genie, gmail, gov_sources, kakao, meetings,
                 migrations, places, routines, searches, store, summarize,
                 todos, trends)
from app.g2b_client import CATEGORIES, G2BApiError, G2BClient
from app.webui import icon, layout

KST = ZoneInfo("Asia/Seoul")

app = FastAPI(title="나라장터 입찰공고 검색")

migrations.run()  # DATABASE_URL 설정 시 콜드스타트에서 자동 마이그레이션


@app.middleware("http")
async def strip_vercel_rewrite_prefix(request: Request, call_next):
    # Vercel 리라이트가 경로를 /api/index로 바꿔 전달하는 경우 원래 경로로 복원
    path = request.scope.get("path", "")
    if path == "/api/index" or path.startswith("/api/index/"):
        path = path[len("/api/index"):] or "/"
        request.scope["path"] = path

    # 대표 주소(BASE_URL)가 아닌 호스트로 들어오면 대표 주소로 통일
    # (쿠키/OAuth 콜백이 한 호스트에서만 동작하도록)
    # 다른 서비스가 같은 도메인의 다른 호스트를 쓸 수 있으므로,
    # 우리 것이 확실한 호스트 — 배포 미리보기(*.vercel.app)와
    # 대표 주소가 www일 때의 apex — 만 넘긴다.
    host = request.headers.get("host", "").split(":")[0].lower()
    canonical = auth.base_url().split("//", 1)[-1].split("/")[0].lower()
    apex = canonical[4:] if canonical.startswith("www.") else None
    if (host and host != canonical
            and (host == apex or host.endswith(".vercel.app"))):
        query = str(request.url.query)
        target = f"{auth.base_url()}{path}" + (f"?{query}" if query else "")
        return RedirectResponse(target, status_code=308)
    return await call_next(request)


def user_of(request: Request) -> str | None:
    return auth.read_session(request.cookies.get(auth.COOKIE_NAME))


def gate(request: Request):
    """로그인 강제. GOOGLE_CLIENT_ID 미설정 시에는 통과(설정 전 단계)."""
    if not auth.enabled():
        return None
    if user_of(request):
        return None
    return RedirectResponse("/login", status_code=302)

DAY_CHOICES = [1, 3, 7, 14, 30]


def esc(v) -> str:
    return html.escape(str(v)) if v else ""


def fmt_amount(v) -> str:
    try:
        return f"{int(float(v)):,}"
    except (TypeError, ValueError):
        return "-"


def get_service_key() -> str | None:
    key = os.environ.get("G2B_SERVICE_KEY", "").strip()
    if not key:
        return None
    return unquote(key) if "%" in key else key


SORT_CHOICES = {
    "latest": "공고일 최신순",
    "deadline": "마감 임박순",
    "amount": "금액 높은순",
}

MAX_QUERY_GROUPS = 3  # 나라장터 API 호출 수 제한을 위한 OR 그룹 상한 (입찰공고에만 적용)

# 추천 검색 키워드 (환경변수로 변경 가능)
RECOMMEND_BID = os.environ.get("RECOMMEND_KEYWORDS_BID", "소프트웨어,AI,정보시스템")
RECOMMEND_GOV = os.environ.get(
    "RECOMMEND_KEYWORDS_GOV",
    "기술개발,R&D,글로벌,수출,투자,IR,AI,사업화,소프트웨어",
)

# 사용자별 빠른 검색: 칩 목록 로드 + 현재 조건 저장 (bid/gov 공용)
QUICK_JS = """<script>
(function () {
  var slot = document.getElementById("quick-user");
  var saveBtn = document.getElementById("quick-save");
  if (!slot || !saveBtn) return;
  var page = slot.dataset.page;

  function load() {
    fetch("/api/searches?page=" + page).then(function (r) { return r.json(); })
      .then(function (d) {
        if (!d.ok) return;
        slot.innerHTML = "";
        d.items.forEach(function (it) {
          var a = document.createElement("a");
          a.className = "chip chip-user";
          a.href = "/" + page + "?" + new URLSearchParams(it.params).toString();
          a.title = Object.keys(it.params).map(function (k) {
            return k + "=" + it.params[k];
          }).join(", ");
          var t = document.createElement("span");
          t.textContent = it.label;
          a.appendChild(t);
          var x = document.createElement("button");
          x.type = "button";
          x.className = "chip-x";
          x.textContent = "\\u00d7";
          x.title = "삭제";
          x.addEventListener("click", function (e) {
            e.preventDefault();
            e.stopPropagation();
            if (!confirm('"' + it.label + '" 빠른 검색을 삭제할까요?')) return;
            fetch("/api/searches/" + it.id + "/delete", { method: "POST" })
              .then(load);
          });
          a.appendChild(x);
          slot.appendChild(a);
        });
      }).catch(function () {});
  }

  saveBtn.addEventListener("click", function () {
    var params = {};
    new FormData(saveBtn.closest("form")).forEach(function (v, k) {
      if (String(v).trim() !== "") params[k] = String(v);
    });
    if (!params.q && !params.org && !params.src && !params.region) {
      alert("저장할 검색 조건(키워드·기관 등)을 먼저 입력해주세요.");
      return;
    }
    var label = prompt("빠른 검색 이름을 입력하세요", params.q || "");
    if (!label || !label.trim()) return;
    fetch("/api/searches", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ page: page, label: label.trim(), params: params }),
    }).then(function (r) { return r.json(); }).then(function (d) {
      if (!d.ok) { alert(d.error || "저장에 실패했습니다."); return; }
      load();
    }).catch(function () { alert("네트워크 오류 — 다시 시도해주세요."); });
  });

  load();
})();
</script>"""


def parse_query(q: str) -> list[list[str]]:
    """검색어 파싱: 쉼표 = OR, 공백 = AND.

    'AI 바우처,콘텐츠' → [['ai', '바우처'], ['콘텐츠']]
    """
    groups = []
    for part in q.split(","):
        terms = [t.lower() for t in part.split() if t.strip()]
        if terms:
            groups.append(terms)
    return groups


def query_match(text: str, groups: list[list[str]]) -> bool:
    """OR 그룹 중 하나라도, 그룹 내 모든 단어가 포함되면 매칭."""
    if not groups:
        return True
    t = (text or "").lower()
    return any(all(term in t for term in group) for group in groups)


def render(params: dict, body: str) -> str:
    cat_options = '<option value="">전체 구분</option>' + "".join(
        f'<option value="{c}"{" selected" if c == params["cat"] else ""}>{c}</option>'
        for c in CATEGORIES
    )
    day_options = "".join(
        f'<option value="{d}"{" selected" if d == params["days"] else ""}>최근 {d}일</option>'
        for d in DAY_CHOICES
    )
    sort_options = "".join(
        f'<option value="{k}"{" selected" if k == params["sort"] else ""}>{v}</option>'
        for k, v in SORT_CHOICES.items()
    )
    min_amt = params["min_amt"] if params["min_amt"] is not None else ""
    max_amt = params["max_amt"] if params["max_amt"] is not None else ""
    form = f"""<form method="get" action="/bid" class="card">
  <div class="row">
    <span class="quick-label">빠른 검색</span>
    <a class="chip" href="/bid?q={quote(RECOMMEND_BID)}&days=7"
       title="추천 키워드: {esc(RECOMMEND_BID)}">{icon("star", 13)} {esc(RECOMMEND_BID.replace(",", " · "))}</a>
    <span id="quick-user" data-page="bid" class="quick-slot"></span>
    <button type="button" id="quick-save" class="chip chip-save"
            title="현재 검색 조건을 빠른 검색으로 저장">{icon("plus", 13)} 저장</button>
  </div>
  <div class="row">
    <input type="text" name="q" value="{esc(params['q'])}" placeholder="키워드 — 쉼표(,)는 또는, 공백은 그리고 (예: 소프트웨어,홍보)">
    <select name="cat">{cat_options}</select>
    <select name="days">{day_options}</select>
    <button type="submit">검색</button>
  </div>
  <div class="row">
    <input type="text" name="org" value="{esc(params['org'])}" placeholder="기관명 (예: 학교, 서울시)" class="org">
    <input type="number" name="min_amt" value="{min_amt}" placeholder="최소금액(만원)" min="0" class="amt">
    <span class="tilde">~</span>
    <input type="number" name="max_amt" value="{max_amt}" placeholder="최대금액(만원)" min="0" class="amt">
    <select name="sort">{sort_options}</select>
  </div>
</form>""" + QUICK_JS
    return layout("나라장터 입찰공고 검색", "입찰공고 검색", "/bid", form + body,
                  user=params.get("_user"),
                  admin=auth.is_admin(params.get("_user")))


def _amount_of(item: dict) -> int | None:
    try:
        return int(float(item.get("presmptPrce")))
    except (TypeError, ValueError):
        return None


def apply_filters(
    items: list[tuple[str, dict]],
    org: str,
    min_amt: int | None,
    max_amt: int | None,
) -> list[tuple[str, dict]]:
    """기관명 포함 검색 + 추정가격 범위(만원 단위 입력 → 원 환산) 필터."""
    result = []
    min_won = min_amt * 10000 if min_amt else None
    max_won = max_amt * 10000 if max_amt else None
    for category, it in items:
        if org:
            names = f"{it.get('dminsttNm') or ''} {it.get('ntceInsttNm') or ''}"
            if org not in names:
                continue
        if min_won is not None or max_won is not None:
            amount = _amount_of(it)
            if amount is None:
                continue
            if min_won is not None and amount < min_won:
                continue
            if max_won is not None and amount > max_won:
                continue
        result.append((category, it))
    return result


def sort_items(
    items: list[tuple[str, dict]], sort: str
) -> list[tuple[str, dict]]:
    if sort == "deadline":
        # 마감일 빠른순, 마감일 없는 공고는 뒤로
        return sorted(
            items, key=lambda x: (not x[1].get("bidClseDt"), x[1].get("bidClseDt") or "")
        )
    if sort == "amount":
        return sorted(items, key=lambda x: _amount_of(x[1]) or -1, reverse=True)
    return sorted(items, key=lambda x: x[1].get("bidNtceDt") or "", reverse=True)


def d_day_badge(close: str | None, today) -> str:
    """마감일 문자열('YYYY-MM-DD ...')로 D-day 배지 HTML 생성."""
    if not close:
        return ""
    try:
        close_date = datetime.strptime(str(close)[:10], "%Y-%m-%d").date()
    except ValueError:
        return ""
    diff = (close_date - today).days
    if diff < 0:
        return '<span class="dd past">마감</span>'
    if diff == 0:
        return '<span class="dd hot">오늘</span>'
    cls = "hot" if diff <= 3 else ("warn" if diff <= 7 else "cool")
    return f'<span class="dd {cls}">D-{diff}</span>'


def render_rows(items: list[tuple[str, dict]]) -> str:
    today = datetime.now(KST).date()
    rows = []
    for category, it in items:
        url = it.get("bidNtceDtlUrl") or it.get("bidNtceUrl") or ""
        title = esc(it.get("bidNtceNm"))
        link = f'<a href="{esc(url)}" target="_blank">{title}</a>' if url else title
        cat_cls = f"cat-{category}" if category in CATEGORIES else "cat-default"
        close = it.get("bidClseDt")
        payload = esc(json.dumps({
            "t": it.get("bidNtceNm") or "",
            "u": url,
            "s": f"나라장터·{category}",
            "o": it.get("dminsttNm") or "",
            "on": it.get("ntceInsttNm") or "",
            "b": str(it.get("bidNtceDt") or "")[:10],
            "e": str(close or "")[:10],
            "amt": fmt_amount(it.get("presmptPrce")) + "원" if _amount_of(it) else "",
            "ai": 0,
        }, ensure_ascii=False))
        rows.append(
            f'<tr class="xrow" data-item="{payload}" title="클릭하면 상세 정보가 열립니다">'
            '<td class="nowrap"><button type="button" class="row-fav" title="즐겨찾기">☆</button></td>'
            f'<td class="nowrap"><span class="cat {cat_cls}">{category}</span></td>'
            f'<td class="title-cell">{link}</td>'
            f'<td class="nowrap">{esc(it.get("dminsttNm"))}</td>'
            f'<td class="date">{esc(str(it.get("bidNtceDt") or "")[:16])}</td>'
            f'<td class="date">{esc(str(close or "")[:16])}{d_day_badge(close, today)}</td>'
            f'<td class="num" data-v="{_amount_of(it) if _amount_of(it) is not None else -1}">'
            f'{fmt_amount(it.get("presmptPrce"))}</td>'
            "</tr>"
        )
    return (
        '<div class="table-wrap"><table><thead><tr>'
        "<th>저장</th><th>구분</th><th>공고명</th><th>수요기관</th>"
        "<th>공고일</th><th>마감일</th><th>추정가격(원)</th>"
        "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>"
    )


@app.get("/bid", response_class=HTMLResponse)
def search(
    request: Request,
    q: str = Query("", max_length=100),
    cat: str = Query(""),
    days: str = Query("7"),
    org: str = Query("", max_length=50),
    min_amt: str = Query(""),
    max_amt: str = Query(""),
    sort: str = Query("latest"),
):
    redirect = gate(request)
    if redirect:
        return redirect
    days = int(days) if days.isdigit() and int(days) in DAY_CHOICES else 7
    min_amt = int(min_amt) if min_amt.strip().isdigit() else None
    max_amt = int(max_amt) if max_amt.strip().isdigit() else None
    sort = sort if sort in SORT_CHOICES else "latest"
    params = {
        "q": q, "cat": cat, "days": days, "org": org,
        "min_amt": min_amt, "max_amt": max_amt, "sort": sort,
        "_user": user_of(request),
    }
    # 첫 방문(쿼리 없음)에는 검색하지 않는다 — 즉시 로딩
    if not request.query_params:
        return render(params,
            '<p class="meta">검색 조건을 입력하고 검색 버튼을 눌러주세요. '
            "키워드 없이 검색하면 기간 내 전체 공고가 조회됩니다.</p>")
    key = get_service_key()
    if not key:
        return render(params,
            '<p class="error">G2B_SERVICE_KEY가 설정되지 않았습니다. '
            "Vercel 프로젝트 Settings → Environment Variables에 "
            "공공데이터포털에서 발급받은 키를 추가한 뒤 재배포하세요.</p>")

    now = datetime.now(KST)
    bgn = (now - timedelta(days=days)).strftime("%Y%m%d%H%M")
    end = now.strftime("%Y%m%d%H%M")
    categories = [cat] if cat in CATEGORIES else CATEGORIES

    client = G2BClient(key)
    groups = parse_query(q)[:MAX_QUERY_GROUPS]
    # OR 그룹별로 가장 긴 단어를 API 검색어로 쓰고, 나머지 조건은 로컬에서 거른다
    api_terms = [max(g, key=len) for g in groups] or [None]

    def fetch(category: str, term: str | None):
        result = client.fetch_page(
            category, bgn, end, num_of_rows=100,
            bid_ntce_nm=term, timeout=20,
        )
        return category, result

    items: list[tuple[str, dict]] = []
    seen: set[tuple[str, str]] = set()
    total = 0
    errors = []
    jobs = [(c, t) for c in categories for t in api_terms]
    with ThreadPoolExecutor(max_workers=min(8, len(jobs))) as pool:
        for future in [pool.submit(fetch, c, t) for c, t in jobs]:
            try:
                category, result = future.result()
                total += result["total_count"]
                for it in result["items"]:
                    dedup_key = (str(it.get("bidNtceNo")), str(it.get("bidNtceOrd")))
                    if dedup_key in seen:
                        continue
                    seen.add(dedup_key)
                    if query_match(it.get("bidNtceNm") or "", groups):
                        items.append((category, it))
            except G2BApiError as e:
                if str(e) not in errors:
                    errors.append(str(e))
            except Exception as e:  # 네트워크 오류 등 — 같은 유형은 한 번만 표시
                if "Timeout" in type(e).__name__:
                    msg = "나라장터 API 응답이 지연되고 있습니다. 잠시 후 다시 검색해주세요."
                else:
                    msg = f"{type(e).__name__}: {e}"
                if msg not in errors:
                    errors.append(msg)

    fetched = len(items)
    items = apply_filters(items, org.strip(), min_amt, max_amt)
    items = sort_items(items, sort)

    parts = []
    if errors:
        parts.append(f'<p class="error">{esc("; ".join(errors))}</p>')
    if items:
        shown = len(items)
        notes = []
        if shown < fetched:
            notes.append(f"조회 {fetched:,}건 중 필터 적용 후 {shown:,}건")
        else:
            notes.append(f"검색 결과 {shown:,}건")
        if total > fetched:
            notes.append(f"전체 {total:,}건 중 업무구분별 최신 100건까지 조회")
        parts.append(f'<p class="meta">{" · ".join(notes)}</p>')
        parts.append(render_rows(items))
    elif not errors:
        parts.append(
            '<p class="meta">검색 결과가 없습니다. 기간을 늘리거나 키워드·필터를 조정해보세요.</p>'
        )

    return render(params, "".join(parts))


GOV_REGIONS = ["대구", "경북", "부산", "전국"]
GOV_SORTS = {"deadline": "마감 임박순", "latest": "등록일 최신순"}
GOV_STATES = {"ing": "접수중만", "all": "전체 보기"}


def _gov_form(params: dict) -> str:
    src_options = '<option value="">전체 출처</option>' + "".join(
        f'<option value="{s}"{" selected" if s == params["src"] else ""}>{s}</option>'
        for s in gov_sources.SOURCES
    )
    region_options = '<option value="">전체 지역</option>' + "".join(
        f'<option value="{r}"{" selected" if r == params["region"] else ""}>{r}</option>'
        for r in GOV_REGIONS
    )
    state_options = "".join(
        f'<option value="{k}"{" selected" if k == params["state"] else ""}>{v}</option>'
        for k, v in GOV_STATES.items()
    )
    sort_options = "".join(
        f'<option value="{k}"{" selected" if k == params["sort"] else ""}>{v}</option>'
        for k, v in GOV_SORTS.items()
    )
    return f"""<form method="get" action="/gov" class="card">
  <div class="row">
    <span class="quick-label">빠른 검색</span>
    <a class="chip" href="/gov?q={quote(RECOMMEND_GOV)}&state=ing&sort=deadline"
       title="추천 키워드: {esc(RECOMMEND_GOV)}">{icon("star", 13)} {esc(RECOMMEND_GOV.replace(",", " · "))}</a>
    <span id="quick-user" data-page="gov" class="quick-slot"></span>
    <button type="button" id="quick-save" class="chip chip-save"
            title="현재 검색 조건을 빠른 검색으로 저장">{icon("plus", 13)} 저장</button>
  </div>
  <div class="row">
    <input type="text" name="q" value="{esc(params['q'])}" placeholder="키워드 — 쉼표(,)는 또는, 공백은 그리고 (예: AI,콘텐츠)">
    <select name="src">{src_options}</select>
    <select name="region">{region_options}</select>
  </div>
  <div class="row">
    <select name="state">{state_options}</select>
    <select name="sort">{sort_options}</select>
    <button type="submit">검색</button>
  </div>
</form>""" + QUICK_JS


def _gov_rows(items: list[dict]) -> str:
    today = datetime.now(KST).date()
    rows = []
    for it in items:
        title = esc(it["title"])
        link = f'<a href="{esc(it["url"])}" target="_blank">{title}</a>' if it["url"] else title
        period = ""
        if it["begin"] or it["end"]:
            period = f'{esc(it["begin"] or "")} ~ {esc(it["end"] or "")}'
        elif it["status"]:
            period = esc(it["status"])
        payload = esc(json.dumps({
            "t": it["title"], "u": it["url"] or "", "s": it["source"],
            "o": it["org"], "r": it["region"],
            "b": it["begin"] or "", "e": it["end"] or "", "st": it["status"],
            "tg": it.get("target") or "", "mt": it.get("method") or "",
            "sm": it.get("summary") or "", "ct": it.get("contact") or "",
            "ai": 1,
        }, ensure_ascii=False))
        rows.append(
            f'<tr class="xrow" data-item="{payload}" title="클릭하면 상세 정보가 열립니다">'
            '<td class="nowrap"><button type="button" class="row-fav" title="즐겨찾기">☆</button></td>'
            f'<td class="nowrap"><span class="cat src-{it["source"]}">{it["source"]}</span></td>'
            f'<td class="title-cell">{link}</td>'
            f'<td class="nowrap">{esc(it["org"])}</td>'
            f'<td class="nowrap">{esc(it["region"])}</td>'
            f'<td class="date">{period}{d_day_badge(it["end"], today)}</td>'
            f'<td class="date">{esc(it["reg_date"] or "-")}</td>'
            "</tr>"
        )
    return (
        '<div class="table-wrap"><table><thead><tr>'
        "<th>저장</th><th>출처</th><th>공고명</th><th>기관</th><th>지역</th>"
        "<th>접수기간</th><th>등록일</th>"
        "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>"
    )


@app.get("/gov", response_class=HTMLResponse)
def gov(
    request: Request,
    q: str = Query("", max_length=100),
    src: str = Query(""),
    region: str = Query(""),
    state: str = Query("ing"),
    sort: str = Query("deadline"),
):
    redirect = gate(request)
    if redirect:
        return redirect
    state = state if state in GOV_STATES else "ing"
    sort = sort if sort in GOV_SORTS else "deadline"
    params = {"q": q, "src": src, "region": region, "state": state, "sort": sort}
    # 첫 방문(쿼리 없음)에는 수집하지 않는다 — 즉시 로딩
    if not request.query_params:
        return layout("정부과제 검색", "정부과제·지원사업 검색", "/gov",
            _gov_form(params)
            + '<p class="meta">검색 조건을 선택하고 검색 버튼을 눌러주세요. '
            "8개 출처(기업마당·K-Startup·NIPA·KOCCA·DIP·대구/경북/부산TP)를 실시간으로 수집합니다.</p>",
            user=user_of(request), admin=auth.is_admin(user_of(request)))

    names = [src] if src in gov_sources.SOURCES else list(gov_sources.SOURCES)
    items: list[dict] = []
    errors: list[str] = []
    with ThreadPoolExecutor(max_workers=len(names)) as pool:
        futures = {pool.submit(gov_sources.fetch_source, n): n for n in names}
        for future, name in futures.items():
            try:
                items.extend(future.result())
            except Exception as e:
                errors.append(f"{name}: {type(e).__name__}")

    today = datetime.now(KST).date().isoformat()
    groups = parse_query(q)
    if groups:
        items = [it for it in items
                 if query_match(f'{it["title"]} {it["org"]}', groups)]
    if region:
        items = [it for it in items
                 if region in it["region"] or region in it["title"]]
    if state == "ing":
        items = [it for it in items
                 if (it["end"] and it["end"] >= today)
                 or (not it["end"] and it["status"] != "마감")]

    if sort == "latest":
        items.sort(key=lambda x: x["reg_date"] or "", reverse=True)
    else:
        items.sort(key=lambda x: (x["end"] is None, x["end"] or ""))

    parts = []
    if errors:
        parts.append(f'<p class="error">일부 출처 수집 실패: {esc(", ".join(errors))}</p>')
    missing_keys = []
    if not os.environ.get("BIZINFO_API_KEY", "").strip() and (not src or src == "기업마당"):
        missing_keys.append("기업마당(BIZINFO_API_KEY)")
    if not os.environ.get("KSTARTUP_API_KEY", "").strip() and (not src or src == "K-Startup"):
        missing_keys.append("K-Startup(KSTARTUP_API_KEY)")
    if missing_keys:
        parts.append(
            f'<p class="meta">환경변수 미설정으로 제외된 출처: {esc(", ".join(missing_keys))}</p>'
        )
    if items:
        parts.append(f'<p class="meta">검색 결과 {len(items):,}건 · 출처 {len(names)}곳 실시간 수집</p>')
        parts.append(_gov_rows(items))
    else:
        parts.append('<p class="meta">검색 결과가 없습니다. 키워드·필터를 조정해보세요.</p>')

    return layout("정부과제 검색", "정부과제·지원사업 검색", "/gov",
                  _gov_form(params) + "".join(parts), user=user_of(request),
                  admin=auth.is_admin(user_of(request)))


# ------------------------------------------------------------ 카카오 알림

def _notify_keywords() -> list[str]:
    raw = os.environ.get("NOTIFY_KEYWORDS", "")
    return [k.strip() for k in raw.split(",") if k.strip()]


def collect_new_notices(keywords: list[str]) -> list[dict]:
    """최근 1일 신규 공고 중 키워드 매칭 건 수집 (정부과제 + 나라장터)."""
    since = (datetime.now(KST) - timedelta(days=1)).date().isoformat()
    matched: list[dict] = []

    def hit(title: str) -> bool:
        t = (title or "").lower()
        return any(k.lower() in t for k in keywords)

    # 정부과제 8개 출처
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(gov_sources.fetch_source, n): n
                   for n in gov_sources.SOURCES}
        for future in futures:
            try:
                for it in future.result():
                    recent = (it["reg_date"] or it["begin"] or "") >= since
                    if recent and hit(it["title"]):
                        matched.append({"title": it["title"], "source": it["source"]})
            except Exception:
                continue

    # 나라장터 최근 1일
    key = get_service_key()
    if key:
        client = G2BClient(key)
        now = datetime.now(KST)
        bgn = (now - timedelta(days=1)).strftime("%Y%m%d%H%M")
        end = now.strftime("%Y%m%d%H%M")
        for category in CATEGORIES:
            try:
                result = client.fetch_page(category, bgn, end, num_of_rows=100)
                for it in result["items"]:
                    if hit(it.get("bidNtceNm") or ""):
                        matched.append({"title": it.get("bidNtceNm"), "source": f"나라장터·{category}"})
            except Exception:
                continue
    return matched


def build_notify_message(matched: list[dict]) -> str:
    lines = [f"[OneAIGen] 신규 공고 {len(matched)}건"]
    for m in matched[:4]:
        title = m["title"][:38] + ("…" if len(m["title"]) > 38 else "")
        lines.append(f"· {title} ({m['source']})")
    if len(matched) > 4:
        lines.append(f"…외 {len(matched) - 4}건")
    return "\n".join(lines)


@app.get("/notify")
def notify(request: Request):
    secret = os.environ.get("CRON_SECRET", "").strip()
    if secret:
        auth = request.headers.get("authorization", "")
        if auth != f"Bearer {secret}" and request.query_params.get("secret") != secret:
            return {"ok": False, "error": "unauthorized"}

    keywords = _notify_keywords()
    if not keywords:
        return {"ok": False, "error": "NOTIFY_KEYWORDS 환경변수가 비어 있습니다 (예: 홍보,AI)"}
    matched = collect_new_notices(keywords)
    if not matched:
        return {"ok": True, "matched": 0, "sent": False}
    try:
        kakao.send_memo(build_notify_message(matched))
    except kakao.KakaoError as e:
        return {"ok": False, "matched": len(matched), "error": str(e)}
    return {"ok": True, "matched": len(matched), "sent": True}


def _fmt_done_at(raw: str | None) -> str:
    if not raw:
        return ""
    try:
        return datetime.fromisoformat(raw).astimezone(KST).strftime("%m/%d %H:%M")
    except (ValueError, TypeError):
        return ""


TODO_JS = """<script>
function todoPost(url, body) {
  return fetch(url, { method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body || {}) })
    .then(function (r) { return r.json(); })
    .then(function (d) {
      if (!d.ok) { alert(d.error || "오류가 발생했습니다."); return; }
      location.reload();
    });
}
document.addEventListener("change", function (e) {
  var cb = e.target.closest(".todo-check");
  if (!cb || !cb.dataset.id) return;
  fetch("/api/todos/" + cb.dataset.id + "/toggle", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: "{}",
  }).then(function (r) { return r.json(); }).then(function (d) {
    if (!d.ok) {
      alert(d.error || "오류가 발생했습니다.");
      cb.checked = !cb.checked;
      return;
    }
    var li = cb.closest("li");
    if (li) li.querySelectorAll(".tt").forEach(function (t) {
      t.classList.toggle("tdone", cb.checked);
    });
  }).catch(function () { cb.checked = !cb.checked; });
});
document.querySelectorAll(".todo-del").forEach(function (btn) {
  btn.addEventListener("click", function () {
    if (confirm("삭제할까요?")) todoPost("/api/todos/" + btn.dataset.id + "/delete");
  });
});
document.querySelectorAll(".todo-act[data-due]").forEach(function (btn) {
  btn.addEventListener("click", function () {
    todoPost("/api/todos/" + btn.dataset.id + "/update", { due_date: btn.dataset.due });
  });
});
document.querySelectorAll(".todo-sub").forEach(function (btn) {
  btn.addEventListener("click", function () {
    var li = btn.closest("li");
    var next = li.nextElementSibling;
    if (next && next.classList.contains("sub-input-row")) {
      next.querySelector("input").focus();
      return;
    }
    var row = document.createElement("li");
    row.className = "sub-row sub-input-row";
    row.innerHTML = '<span class="sub-mark">&#8627;</span>'
      + '<input type="text" maxlength="200" placeholder="하위 업무 입력 후 Enter — 연속 추가 가능 (날짜 인식: 내일까지 등)">'
      + '<button type="button" class="todo-act sub-close">닫기</button>';
    li.after(row);
    var input = row.querySelector("input");
    var added = 0;
    function close() {
      if (added) location.reload(); else row.remove();
    }
    function submit() {
      var v = input.value.trim();
      if (!v) { close(); return; }
      input.disabled = true;
      fetch("/api/todos", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title: v,
          parent_id: parseInt(btn.dataset.id, 10),
          area: btn.dataset.area,
        }),
      }).then(function (r) { return r.json(); }).then(function (d) {
        input.disabled = false;
        if (!d.ok) { alert(d.error || "오류가 발생했습니다."); return; }
        added++;
        var doneLi = document.createElement("li");
        doneLi.className = "sub-row";
        var shownTitle = (d.todo && d.todo.title) || v;
        var dueNote = (d.todo && d.todo.due_date) ? ' <span class="done-at">' + escHtml(d.todo.due_date) + "</span>" : "";
        var cbHtml = (d.todo && d.todo.id) ? '<input type="checkbox" class="todo-check" data-id="' + d.todo.id + '">' : "";
        doneLi.innerHTML = '<span class="sub-mark">&#8627;</span>' + cbHtml + '<span class="tt">' + escHtml(shownTitle) + "</span>" + dueNote;
        row.before(doneLi);
        input.value = "";
        input.focus();
      }).catch(function () { input.disabled = false; });
    }
    input.addEventListener("keydown", function (e) {
      if (e.key === "Enter") { e.preventDefault(); submit(); }
      if (e.key === "Escape") close();
    });
    row.querySelector(".sub-close").addEventListener("click", close);
    input.focus();
  });
});
document.querySelectorAll(".todo-edit").forEach(function (btn) {
  btn.addEventListener("click", function () {
    var t = prompt("할 일 수정:", btn.dataset.title);
    if (t && t.trim()) todoPost("/api/todos/" + btn.dataset.id + "/update", { title: t.trim() });
  });
});
var form = document.getElementById("todo-form");
if (form) form.addEventListener("submit", function (e) {
  e.preventDefault();
  var title = document.getElementById("t-title").value.trim();
  if (!title) return;
  var due = document.getElementById("t-due").value;
  var cal = document.getElementById("t-cal").checked;
  if (cal && due) {
    var nd = new Date(due); nd.setDate(nd.getDate() + 1);
    var d2 = nd.toISOString().slice(0, 10).replace(/-/g, "");
    window.open("https://calendar.google.com/calendar/render?action=TEMPLATE"
      + "&text=" + encodeURIComponent("[할일] " + title)
      + "&dates=" + due.replace(/-/g, "") + "/" + d2, "_blank");
  }
  todoPost("/api/todos", {
    title: title,
    due: due,
    priority: parseInt(document.getElementById("t-pri").value, 10),
    category: document.getElementById("t-cat").value.trim(),
    area: document.getElementById("t-area").value,
  });
});
</script>"""


def _pri_dot(p) -> str:
    p = p if p in (1, 2, 3) else 2
    return f'<span class="pri pri-{p}" title="우선순위 {todos.PRIORITIES[p]}"></span>'


def _area_chip(t: dict) -> str:
    area = t.get("area") if t.get("area") in todos.AREAS else "work"
    area_icon = icon("briefcase", 11) if area == "work" else icon("leaf", 11)
    label = todos.AREAS[area]
    cat = (t.get("category") or "").strip()
    text = f"{area_icon} {esc(cat)}" if cat else f"{area_icon} {label}"
    return f'<span class="area-chip area-{area}">{text}</span>'


def _todo_cal_link(t: dict) -> str:
    due = t.get("due_date")
    if not due:
        return ""
    try:
        nd = (datetime.fromisoformat(due).date() + timedelta(days=1)).strftime("%Y%m%d")
    except ValueError:
        return ""
    url = ("https://calendar.google.com/calendar/render?action=TEMPLATE"
           f"&text={quote('[할일] ' + t['title'])}"
           f"&dates={due.replace('-', '')}/{nd}")
    return f'<a class="todo-act" href="{esc(url)}" target="_blank" title="구글 캘린더에 추가">{icon("calendar", 13)}</a>'


def _todo_row(t: dict, today_iso: str, done: bool = False,
              is_child: bool = False, sub_count: int = 0) -> str:
    today_d = datetime.fromisoformat(today_iso).date()
    tomorrow = (today_d + timedelta(days=1)).isoformat()
    actions = ""
    badge = ""
    if not done:
        due = t.get("due_date")
        if due != today_iso:
            actions += (f'<button type="button" class="todo-act" data-due="{today_iso}" '
                        f'data-id="{t["id"]}">오늘</button>')
        if due != tomorrow:
            actions += (f'<button type="button" class="todo-act" data-due="{tomorrow}" '
                        f'data-id="{t["id"]}">내일로</button>')
        actions += _todo_cal_link(t)
        if not is_child and not t.get("parent_id"):
            area = t.get("area") if t.get("area") in todos.AREAS else "work"
            actions += (f'<button type="button" class="todo-act todo-sub" '
                        f'data-id="{t["id"]}" data-area="{area}" '
                        f'title="하위 업무 추가">{icon("plus", 12)} 하위</button>')
        actions += (f'<button type="button" class="todo-act todo-edit" data-id="{t["id"]}" '
                    f'data-title="{esc(t["title"])}">{icon("pencil", 12)}</button>')
        actions += (f'<button type="button" class="todo-del" data-id="{t["id"]}" '
                    f'title="삭제">{icon("x", 14)}</button>')
        badge = d_day_badge(t.get("due_date"), today_d) if t.get("due_date") else ""
    title_cls = "tt tdone" if done else "tt"
    done_at = (f'<span class="done-at">{_fmt_done_at(t.get("done_at"))}</span>'
               if done else "")
    child_mark = (f'<span class="sub-mark">{icon("corner-down-right", 13)}</span>'
                  if is_child else "")
    sub_chip = (f'<span class="area-chip" style="background:var(--fill);color:var(--sub)">'
                f'하위 {sub_count}</span>' if sub_count else "")
    li_cls = ' class="sub-row"' if is_child else ""
    return (
        f'<li{li_cls}>{child_mark}<input type="checkbox" class="todo-check" data-id="{t["id"]}"'
        f'{" checked" if done else ""}>'
        f'{_pri_dot(t.get("priority"))}'
        f'<span class="{title_cls}">{esc(t["title"])}</span>'
        f"{_area_chip(t)}{sub_chip}{badge}{done_at}"
        f'<span style="display:flex;gap:4px;flex-shrink:0">{actions}</span></li>'
    )


def _todo_tree_rows(items: list[dict], all_pending: list[dict], today_iso: str) -> str:
    """뷰에 해당하는 항목들을 상위-하위 트리로 렌더링.

    - 상위 항목 아래에 (뷰와 무관하게) 미완료 하위 업무를 함께 표시
    - 상위가 뷰에 없는 하위 항목은 ↳ 표시와 함께 단독 렌더링
    """
    children_map: dict[int, list[dict]] = {}
    for t in all_pending:
        pid = t.get("parent_id")
        if pid:
            children_map.setdefault(pid, []).append(t)

    shown_child_ids = set()
    rows = []
    for t in items:
        if t.get("parent_id"):
            continue  # 하위는 상위 아래에서 처리
        children = children_map.get(t["id"], [])
        rows.append(_todo_row(t, today_iso, sub_count=len(children)))
        for c in children:
            rows.append(_todo_row(c, today_iso, is_child=True))
            shown_child_ids.add(c["id"])
    # 상위가 이 뷰에 없는 하위 항목은 단독 표시
    for t in items:
        if t.get("parent_id") and t["id"] not in shown_child_ids:
            rows.append(_todo_row(t, today_iso, is_child=True))
    return "".join(rows)


def _home_content(data: dict, st: dict, email: str = "") -> str:
    """메인 대시보드: 통계 타일 + 업무/개인 누적 차트 + 오늘 할 일 요약."""
    today_iso = datetime.now(KST).date().isoformat()
    tiles = "".join([
        f'<div class="stat-tile"><div class="num">{st["today"]:,}</div>'
        f'<div class="lbl">오늘 완료 · 업무 {st["today_work"]} · 개인 {st["today_personal"]}</div></div>',
        f'<div class="stat-tile"><div class="num">{st["week"]:,}</div>'
        f'<div class="lbl">이번 주 완료 · 업무 {st["week_work"]} · 개인 {st["week_personal"]}</div></div>',
        f'<div class="stat-tile"><div class="num">{st["month"]:,}</div>'
        f'<div class="lbl">이번 달 완료</div></div>',
        f'<div class="stat-tile"><div class="num">{st["pending"]:,}</div>'
        f'<div class="lbl">대기 중</div></div>',
    ])

    max_total = max([d["work"] + d["personal"] for d in st["daily"]] + [1])
    cols = []
    for i, d in enumerate(st["daily"]):
        hw = int(d["work"] / max_total * 100)
        hp = int(d["personal"] / max_total * 100)
        segs = ""
        if hp:
            segs += f'<div class="bar-seg personal" style="height:{max(hp,2)}%"></div>'
        if hw and hp:
            segs += '<div class="bar-gap"></div>'
        if hw:
            cls = "bar-seg work" + ("" if hp else " first")
            segs += f'<div class="{cls}" style="height:{max(hw,2)}%"></div>'
        if not segs:
            segs = '<div class="bar zero" style="height:2%"></div>'
        label = d["label"] if (i % 2 == 1 or i == len(st["daily"]) - 1) else ""
        cols.append(
            f'<div class="bar-col" title="{d["label"]} · 업무 {d["work"]} · 개인 {d["personal"]}">'
            f'<div style="display:flex;flex-direction:column;justify-content:flex-end;'
            f'width:100%;max-width:26px;height:100%">{segs}</div>'
            f'<span class="bar-lbl">{label}</span></div>'
        )
    chart = (
        '<div class="card"><b style="font-size:0.92rem">최근 14일 완료 추이</b>'
        f'<div class="bars">{"".join(cols)}</div>'
        '<div class="legend">'
        '<span><span class="dot" style="background:#3182f6"></span>업무</span>'
        '<span><span class="dot" style="background:#0e9384"></span>개인</span>'
        "</div></div>"
    )

    pending_items = data["pending"]
    today_count = sum(1 for t in pending_items
                      if t.get("due_date") and t["due_date"] <= today_iso)
    rows = "".join(_todo_row(t, today_iso, is_child=bool(t.get("parent_id")))
                   for t in pending_items[:12]) or \
        '<li><span class="meta">대기 중인 할 일이 없습니다.</span></li>'
    more = (f'<li><span class="meta">외 {len(pending_items) - 12}건 — '
            '할 일 관리에서 전체 보기</span></li>'
            if len(pending_items) > 12 else "")
    today_card = f"""<div class="card">
  <div class="row" style="justify-content:space-between">
    <b style="font-size:0.92rem">할 일 ({len(pending_items)}{f" · 오늘 마감 {today_count}" if today_count else ""})</b>
    <a href="/todo" style="font-size:0.84rem;font-weight:700">할 일 관리 →</a>
  </div>
  <ul class="todo-list" style="margin-top:6px">{rows}{more}</ul>
</div>"""

    mail_card = ""
    try:
        acct = gmail.first_account()
        if acct:
            mc = gmail.counts(acct)
            if mc["reply"] or mc["schedule"]:
                parts = []
                if mc["reply"]:
                    parts.append(f'답장 필요 <b style="color:var(--red)">{mc["reply"]}건</b>')
                if mc["schedule"]:
                    parts.append(f'일정 감지 <b style="color:var(--accent)">{mc["schedule"]}건</b>')
                mail_card = (
                    '<div class="card"><div class="row" style="justify-content:space-between">'
                    f'<span style="font-size:0.92rem">{icon("mail", 15)} 메일 · {" · ".join(parts)}</span>'
                    '<a href="/mail" style="font-size:0.84rem;font-weight:700">메일 보기 →</a>'
                    "</div></div>"
                )
    except Exception:
        pass
    routine_line = ""
    try:
        rc = routines.counts(email) if email else {"total": 0}
        if rc.get("total"):
            pct = int(100 * rc["done"] / rc["total"])
            routine_line = (
                '<div class="card"><div class="row" style="justify-content:space-between">'
                f'<span style="font-size:0.92rem">{icon("list-checks", 15)} 오늘의 루틴 '
                f'<b>{rc["done"]}/{rc["total"]}</b>'
                f'<span class="rt-bar" style="display:inline-block;width:70px;height:6px;'
                'background:var(--fill);border-radius:3px;vertical-align:middle;margin-left:8px;'
                f'overflow:hidden"><span style="display:block;height:6px;width:{pct}%;'
                'background:var(--green);border-radius:3px"></span></span></span>'
                '<a href="/todo" style="font-size:0.84rem;font-weight:700">체크하러 가기 →</a>'
                "</div></div>"
            )
    except Exception:
        pass
    return (f'<div class="stat-row">{tiles}</div>{routine_line}{mail_card}'
            f"{today_card}{chart}{TODO_JS}")


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    redirect = gate(request)
    if redirect:
        return redirect
    # 기존 북마크(/?q=...)는 쿼리 유지한 채 입찰 페이지로
    if request.query_params:
        return RedirectResponse(f"/bid?{request.query_params}", status_code=302)
    user = user_of(request)
    if not auth.is_admin(user):
        return RedirectResponse("/bid", status_code=302)
    if not todos.enabled():
        return layout("메인", icon("house", 20) + " 내 작업 공간", "/",
            '<div class="card"><p class="error">Supabase가 설정되지 않았습니다. '
            "SUPABASE_URL / SUPABASE_SERVICE_KEY 환경변수를 확인하세요.</p></div>",
            user=user, admin=True)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            data_f = pool.submit(todos.list_todos, user)
            rows_f = pool.submit(todos.stats_rows, user)
            data = data_f.result()
            st = todos.compute_stats(rows_f.result(), len(data["pending"]))
        content = _home_content(data, st, email=user)
    except store.StoreError as e:
        content = (f'<div class="card"><p class="error">{esc(str(e))}</p>'
                   '<p class="meta">Supabase SQL Editor에서 todos 테이블을 만들었는지 확인하세요.</p></div>')
    return layout("메인", icon("house", 20) + " 내 작업 공간", "/", content, user=user, admin=True)


def _admin_user(request: Request) -> str | None:
    user = user_of(request)
    return user if (user and auth.is_admin(user)) else None


TODO_VIEWS = {"all": "전체", "today": "오늘", "upcoming": "예정", "done": "완료"}
TODO_AREA_TABS = {"": "전체", "work": icon("briefcase", 13) + " 업무", "personal": icon("leaf", 13) + " 개인"}


def _seg(base: str, options: dict, current: str, keep: dict) -> str:
    links = []
    for value, label in options.items():
        qs = "&".join(f"{k}={quote(str(v))}" for k, v in {**keep, base: value}.items())
        on = ' class="on"' if value == current else ""
        links.append(f'<a href="/todo?{qs}"{on}>{label}</a>')
    return f'<div class="seg">{"".join(links)}</div>'


def _routine_card(view: dict) -> str:
    """오늘의 루틴 체크리스트 (할 일 페이지 상단)."""
    rows = []
    for it in view["items"]:
        # 할 일 행과 같은 규칙: 영역 아이콘 + (분류 있으면 분류) 칩 하나로 통일
        chip = _area_chip({"area": it["area"], "category": it["category"]})
        goal = f'<span class="meta" style="margin:0">{esc(it["goal"])}</span>' if it["goal"] else ""
        streak = (f'<span class="rt-streak"{"" if it["streak"] else " hidden"} '
                  f'title="연속 수행"> {icon("flame", 11)}'
                  f'<span class="n">{it.get("streak_text") or it["streak"]}</span></span>')
        if it.get("weekly_goal"):
            wk_cls = "rt-week done" if it.get("goal_met") else "rt-week"
            week = (f'<span class="{wk_cls}" title="이번 주 달성">'
                    f'주 {it["week_done"]}/{it["week_planned"]}회</span>')
        else:
            week = (f'<span class="meta" style="margin:0">주 {it["week_done"]}/{it["week_planned"]}</span>'
                    if it["week_planned"] > 1 else "")
        li_cls = ' class="rt-done"' if it["done"] else ""
        checked = " checked" if it["done"] else ""
        tt_cls = "tt tdone" if it["done"] else "tt"
        rows.append(
            f'<li data-rid="{it["id"]}"{li_cls}>'
            f'<input type="checkbox" class="todo-check rt-check"{checked}>'
            f'<span class="{tt_cls}">{esc(it["title"])}</span>'
            f'{chip}{goal}{streak}{week}</li>'
        )
    if not rows:
        rows.append('<li><span class="meta">오늘 예정된 루틴이 없습니다. '
                    '[루틴 관리]에서 추가해보세요.</span></li>')
    pct = int(100 * view["done"] / view["total"]) if view["total"] else 0
    bar = (f'<span class="rt-bar"><span style="width:{pct}%"></span></span>'
           if view["total"] else "")
    return f"""<div class="card" id="rt-card">
  <div class="row" style="justify-content:space-between">
    <b style="font-size:0.92rem">오늘의 루틴
      <span id="rt-count" class="meta" style="margin:0">{view["done"]}/{view["total"]}</span>
      {bar}</b>
    <button type="button" id="rt-manage" class="todo-act">루틴 관리</button>
  </div>
  <ul class="todo-list" id="rt-list" style="margin-top:6px">{"".join(rows)}</ul>
  <div id="rt-panel" hidden></div>
</div>"""


ROUTINE_JS = """<style>
  .rt-streak { display: inline-flex; align-items: center; gap: 2px;
               font-size: 0.78rem; font-weight: 700; color: var(--orange);
               white-space: nowrap; }
  .rt-streak[hidden] { display: none; }
  .rt-streak .ic { vertical-align: 0; }
  .rt-week { font-size: 0.76rem; font-weight: 700; color: var(--accent);
             background: var(--accent-soft); border-radius: 6px; padding: 1px 7px;
             white-space: nowrap; }
  .rt-week.done { color: var(--green); background: var(--green-soft); }
  .rt-repeat { display: inline-flex; align-items: center; gap: 6px; flex-wrap: wrap; }
  .rt-bar { display: inline-block; width: 70px; height: 6px; background: var(--fill);
            border-radius: 3px; vertical-align: middle; margin-left: 6px; overflow: hidden; }
  .rt-bar > span { display: block; height: 6px; background: var(--green); border-radius: 3px; }
  #rt-list li.rt-done .tt { color: var(--muted); text-decoration: line-through; }
  #rt-panel { border-top: 1px solid var(--line); margin-top: 10px; padding-top: 12px; }
  .wd-pick { display: inline-flex; gap: 4px; flex-wrap: wrap; }
  .wd-pick button { background: var(--fill); border: none; color: var(--sub);
                    border-radius: 8px; width: 34px; height: 32px; padding: 0;
                    font-size: 0.82rem; font-weight: 700; cursor: pointer; }
  .wd-pick button.on { background: var(--accent); color: #fff; }
  .rt-row { display: flex; align-items: center; gap: 8px; padding: 8px 2px;
            border-bottom: 1px solid #f4f5f7; font-size: 0.88rem; flex-wrap: wrap; }
  .rt-row:last-child { border-bottom: none; }
  .rt-row .n { flex: 1; min-width: 120px; }
  .rt-row input[type=text] { font-size: 0.84rem; padding: 7px 10px; }
  .rt-row select { font-size: 0.84rem; padding: 7px 10px; min-width: 90px; }
</style>
<script>
(function () {
  var list = document.getElementById("rt-list");
  if (!list) return;
  var panel = document.getElementById("rt-panel");
  var WD = ["월", "화", "수", "목", "금", "토", "일"];

  function post(url, body) {
    return fetch(url, { method: "POST", headers: { "Content-Type": "application/json" },
                        body: JSON.stringify(body || {}) }).then(function (r) { return r.json(); });
  }
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }

  // ---------- 오늘 체크
  list.addEventListener("change", function (e) {
    var box = e.target.closest(".rt-check");
    if (!box) return;
    var li = box.closest("li[data-rid]");
    if (!li) return;
    var done = box.checked;
    li.classList.toggle("rt-done", done);
    var tt = li.querySelector(".tt");
    if (tt) tt.classList.toggle("tdone", done);
    post("/api/routines/" + li.dataset.rid + "/check", { done: done })
      .then(function (d) {
        if (!d.ok) { alert(d.error || "저장 실패"); box.checked = !done; return; }
        refreshToday();
      });
  });

  function refreshToday() {
    fetch("/api/routines/today").then(function (r) { return r.json(); })
      .then(function (d) {
        if (!d.ok) return;
        var c = document.getElementById("rt-count");
        if (c) c.textContent = d.view.done + "/" + d.view.total;
        var bar = document.querySelector(".rt-bar > span");
        if (bar) bar.style.width = (d.view.total ? Math.round(100 * d.view.done / d.view.total) : 0) + "%";
        d.view.items.forEach(function (it) {
          var li = list.querySelector('li[data-rid="' + it.id + '"]');
          if (!li) return;
          var s = li.querySelector(".rt-streak");
          if (s) {
            s.hidden = !it.streak;
            var n = s.querySelector(".n");
            if (n) n.textContent = it.streak_text || it.streak;
          }
          var wk = li.querySelector(".rt-week");
          if (wk && it.weekly_goal) {
            wk.textContent = "주 " + it.week_done + "/" + it.week_planned + "회";
            wk.classList.toggle("done", !!it.goal_met);
          }
        });
      }).catch(function () {});
  }

  // ---------- 루틴 관리
  var open = false;
  document.getElementById("rt-manage").addEventListener("click", function () {
    open = !open;
    panel.hidden = !open;
    if (open) renderPanel();
  });

  function weekdayPicker(initial) {
    var wrap = el("span", "wd-pick");
    var picked = {};
    String(initial || "0123456").split("").forEach(function (d) { picked[d] = true; });
    WD.forEach(function (label, i) {
      var b = el("button", picked[i] ? "on" : "", label);
      b.type = "button";
      b.addEventListener("click", function () {
        picked[i] = !picked[i];
        b.classList.toggle("on", !!picked[i]);
      });
      wrap.appendChild(b);
    });
    wrap.getValue = function () {
      return Object.keys(picked).filter(function (k) { return picked[k]; }).sort().join("");
    };
    wrap.setValue = function (days) {
      picked = {};
      String(days || "").split("").forEach(function (d) { picked[d] = true; });
      Array.prototype.forEach.call(wrap.children, function (b, i) {
        b.classList.toggle("on", !!picked[i]);
      });
    };
    return wrap;
  }

  // 반복 방식 선택기: [요일 지정] 또는 [주 N회]
  function repeatPicker(weekdays, weeklyGoal) {
    var wrap = el("span", "rt-repeat");
    var mode = document.createElement("select");
    [["days", "요일 지정"], ["count", "주 N회"]].forEach(function (o) {
      var op = document.createElement("option");
      op.value = o[0];
      op.textContent = o[1];
      mode.appendChild(op);
    });
    mode.value = weeklyGoal > 0 ? "count" : "days";
    var days = weekdayPicker(weekdays || "0123456");
    var quick = el("span", "");
    [["매일", "0123456"], ["평일", "01234"], ["주말", "56"]].forEach(function (q) {
      var b = el("button", "todo-act", q[0]);
      b.type = "button";
      b.style.marginRight = "4px";
      b.addEventListener("click", function () { days.setValue(q[1]); });
      quick.appendChild(b);
    });
    var count = document.createElement("select");
    for (var n = 1; n <= 7; n++) {
      var op = document.createElement("option");
      op.value = String(n);
      op.textContent = "주 " + n + "회";
      count.appendChild(op);
    }
    count.value = String(weeklyGoal > 0 ? weeklyGoal : 3);
    function sync() {
      var isCount = mode.value === "count";
      days.style.display = isCount ? "none" : "";
      quick.style.display = isCount ? "none" : "";
      count.style.display = isCount ? "" : "none";
    }
    mode.addEventListener("change", sync);
    [mode, days, quick, count].forEach(function (e) { wrap.appendChild(e); });
    sync();
    wrap.getValue = function () {
      return mode.value === "count"
        ? { weekly_goal: parseInt(count.value, 10), weekdays: "0123456" }
        : { weekly_goal: 0, weekdays: days.getValue() };
    };
    return wrap;
  }

  function renderPanel() {
    panel.innerHTML = "";
    // 추가 폼
    var form = el("div", "");
    var r1 = el("div", "row");
    var title = el("input", "");
    title.type = "text";
    title.placeholder = "루틴 이름 (예: 운동 30분)";
    title.maxLength = 100;
    title.style.cssText = "flex:1;min-width:150px";
    var area = areaSelect("personal");
    var cat = el("input", "");
    cat.type = "text";
    cat.placeholder = "분류 (운동·공부)";
    cat.style.cssText = "flex:0 1 150px;min-width:110px";
    var goal = el("input", "");
    goal.type = "text";
    goal.placeholder = "목표 (30분)";
    goal.style.cssText = "flex:0 1 120px;min-width:90px";
    r1.appendChild(title);
    r1.appendChild(area);
    r1.appendChild(cat);
    r1.appendChild(goal);
    form.appendChild(r1);
    var r2 = el("div", "row");
    var picker = repeatPicker("0123456", 0);
    r2.appendChild(picker);
    var add = el("button", "", "루틴 추가");
    add.type = "button";
    add.addEventListener("click", function () {
      if (!title.value.trim()) { alert("루틴 이름을 입력해주세요."); return; }
      add.disabled = true;
      var rep = picker.getValue();
      post("/api/routines", {
        title: title.value, area: area.value, category: cat.value,
        goal: goal.value, weekdays: rep.weekdays, weekly_goal: rep.weekly_goal,
      }).then(function (d) {
        add.disabled = false;
        if (!d.ok) { alert(d.error || "추가 실패"); return; }
        location.reload();
      });
    });
    r2.appendChild(add);
    form.appendChild(r2);
    panel.appendChild(form);

    // 전체 목록
    var listBox = el("div", "");
    listBox.style.marginTop = "10px";
    panel.appendChild(listBox);
    fetch("/api/routines").then(function (r) { return r.json(); }).then(function (d) {
      if (!d.ok) { listBox.textContent = d.error || "오류"; return; }
      if (!d.items.length) {
        listBox.appendChild(el("p", "meta", "등록된 루틴이 없습니다."));
        return;
      }
      d.items.forEach(function (rt) {
        listBox.appendChild(routineRow(rt));
      });
    }).catch(function () {});
  }

  function areaSelect(value) {
    var sel = document.createElement("select");
    [["personal", "개인"], ["work", "업무"]].forEach(function (o) {
      var op = document.createElement("option");
      op.value = o[0];
      op.textContent = o[1];
      if (o[0] === value) op.selected = true;
      sel.appendChild(op);
    });
    return sel;
  }

  function routineRow(rt) {
    var row = el("div", "rt-row");
    showView();

    function showView() {
      row.innerHTML = "";
      var name = el("span", "n", rt.title
        + (rt.category ? " · " + rt.category : "")
        + (rt.goal ? " · " + rt.goal : ""));
      row.appendChild(name);
      row.appendChild(el("span", "meta", rt.weekdays_label));
      var edit = el("button", "todo-act", "수정");
      edit.type = "button";
      edit.addEventListener("click", showEdit);
      row.appendChild(edit);
      var del = el("button", "link-btn", "삭제");
      del.type = "button";
      del.addEventListener("click", function () {
        if (!confirm('"' + rt.title + '" 루틴과 기록을 삭제할까요?')) return;
        post("/api/routines/" + rt.id + "/delete").then(function () { location.reload(); });
      });
      row.appendChild(del);
    }

    function showEdit() {
      row.innerHTML = "";
      var title = el("input", "");
      title.type = "text";
      title.value = rt.title;
      title.maxLength = 100;
      title.placeholder = "루틴 이름";
      title.style.cssText = "flex:1;min-width:140px";
      var area = areaSelect(rt.area);
      var cat = el("input", "");
      cat.type = "text";
      cat.value = rt.category || "";
      cat.placeholder = "분류";
      cat.style.cssText = "flex:0 1 120px;min-width:90px";
      var goal = el("input", "");
      goal.type = "text";
      goal.value = rt.goal || "";
      goal.placeholder = "목표";
      goal.style.cssText = "flex:0 1 100px;min-width:80px";
      var picker = repeatPicker(rt.weekdays, rt.weekly_goal || 0);
      var save = el("button", "todo-act", "저장");
      save.type = "button";
      save.addEventListener("click", function () {
        if (!title.value.trim()) { alert("루틴 이름을 입력해주세요."); return; }
        save.disabled = true;
        var rep = picker.getValue();
        post("/api/routines/" + rt.id + "/update", {
          title: title.value, area: area.value, category: cat.value,
          goal: goal.value, weekdays: rep.weekdays, weekly_goal: rep.weekly_goal,
        }).then(function (res) {
          save.disabled = false;
          if (!res.ok) { alert(res.error || "저장 실패"); return; }
          location.reload();
        });
      });
      var cancel = el("button", "link-btn", "취소");
      cancel.type = "button";
      cancel.addEventListener("click", showView);
      [title, area, cat, goal, picker, save, cancel].forEach(function (e) {
        row.appendChild(e);
      });
      title.focus();
    }

    return row;
  }
})();
</script>"""


@app.get("/todo", response_class=HTMLResponse)
def todo_page(request: Request, area: str = Query(""), view: str = Query("all")):
    redirect = gate(request)
    if redirect:
        return redirect
    user = user_of(request)
    if not auth.is_admin(user):
        return RedirectResponse("/bid", status_code=302)
    area = area if area in ("work", "personal") else ""
    view = view if view in TODO_VIEWS else "all"
    today_iso = datetime.now(KST).date().isoformat()

    if not todos.enabled():
        return layout("할 일", icon("list-checks", 20) + " 할 일", "/todo",
            '<div class="card"><p class="error">Supabase가 설정되지 않았습니다.</p></div>',
            user=user, admin=True)
    try:
        data = todos.list_todos(user)
    except store.StoreError as e:
        return layout("할 일", icon("list-checks", 20) + " 할 일", "/todo",
            f'<div class="card"><p class="error">{esc(str(e))}</p>'
            '<p class="meta">Supabase에서 todos 테이블 확장 쿼리를 실행했는지 확인하세요.</p></div>',
            user=user, admin=True)

    pending = [t for t in data["pending"] if not area or t.get("area") == area]
    done = [t for t in data["done"] if not area or t.get("area") == area]
    today_items = [t for t in pending if t.get("due_date") and t["due_date"] <= today_iso]
    upcoming = [t for t in pending if t.get("due_date") and t["due_date"] > today_iso]

    view_counts = {"today": len(today_items), "upcoming": len(upcoming),
                   "all": len(pending), "done": len(done)}
    view_labels = {k: f"{v} {view_counts[k]}" for k, v in TODO_VIEWS.items()}

    area_seg = _seg("area", TODO_AREA_TABS, area, {"view": view})
    view_seg = _seg("view", view_labels, view, {"area": area})

    try:  # 루틴 조회 실패가 할 일 화면을 막지 않도록
        rt_view = routines.today_view(user)
        if area:
            rt_view = dict(rt_view, items=[i for i in rt_view["items"]
                                           if i["area"] == area])
            rt_view["total"] = len(rt_view["items"])
            rt_view["done"] = sum(1 for i in rt_view["items"] if i["done"])
        routine_card = _routine_card(rt_view)
    except store.StoreError:
        routine_card = ""

    default_area = area or "work"
    form = f"""<form id="todo-form" class="card">
  <div class="row">
    <input type="text" id="t-title" placeholder="할 일 입력 — '보고서 금요일까지'처럼 쓰면 마감일 자동 인식" maxlength="200" autocomplete="off">
    <button type="submit">추가</button>
  </div>
  <div class="row">
    <select id="t-area">
      <option value="work"{" selected" if default_area == "work" else ""}>업무</option>
      <option value="personal"{" selected" if default_area == "personal" else ""}>개인</option>
    </select>
    <input type="text" id="t-cat" placeholder="카테고리 (예: 제안서, 운동)" style="flex:0 1 180px;min-width:130px">
    <input type="date" id="t-due" title="마감일">
    <select id="t-pri">
      <option value="1">우선순위 높음</option>
      <option value="2" selected>우선순위 보통</option>
      <option value="3">우선순위 낮음</option>
    </select>
    <label style="display:flex;align-items:center;gap:6px;font-size:0.84rem;color:var(--muted)">
      <input type="checkbox" id="t-cal" style="width:16px;height:16px;accent-color:var(--accent)">{icon("calendar", 14)} 캘린더에도 추가
    </label>
  </div>
</form>"""

    if view == "today":
        rows = _todo_tree_rows(today_items, pending, today_iso) or \
            '<li><span class="meta">오늘 마감인 할 일이 없습니다. 🎉</span></li>'
        body = f'<div class="card"><ul class="todo-list">{rows}</ul></div>'
    elif view == "upcoming":
        groups = []
        current_due = None
        for t in upcoming:
            if t["due_date"] != current_due:
                current_due = t["due_date"]
                d = datetime.fromisoformat(current_due).date()
                groups.append(f'</ul><p class="due-group">{d.month}/{d.day} ({["월","화","수","목","금","토","일"][d.weekday()]})</p><ul class="todo-list">')
            groups.append(_todo_row(t, today_iso, is_child=bool(t.get("parent_id"))))
        inner = "".join(groups)[5:] if groups else '<span class="meta">예정된 할 일이 없습니다.</span>'
        body = f'<div class="card">{inner}</ul></div>'
    elif view == "done":
        rows = "".join(_todo_row(t, today_iso, done=True) for t in done) or \
            '<li><span class="meta">완료한 할 일이 없습니다.</span></li>'
        body = f'<div class="card"><ul class="todo-list">{rows}</ul></div>'
    else:  # all
        rows = _todo_tree_rows(pending, pending, today_iso) or \
            '<li><span class="meta">할 일이 없습니다. 위에서 추가해보세요!</span></li>'
        body = f'<div class="card"><ul class="todo-list">{rows}</ul></div>'

    content = (f'<div class="row" style="margin-bottom:12px;justify-content:space-between">'
               f"{area_seg}{view_seg}</div>{form}{routine_card}{body}{TODO_JS}{ROUTINE_JS}")
    return layout("할 일 관리", icon("list-checks", 20) + " 할 일", "/todo", content, user=user, admin=True)


@app.post("/api/todos")
def api_todo_add(request: Request, body: dict = Body(...)):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        created = todos.add_todo(
            user,
            str(body.get("title", "")),
            area=str(body.get("area", "work")),
            category=str(body.get("category", "")),
            due_date=str(body.get("due")) if body.get("due") else None,
            priority=body.get("priority") if isinstance(body.get("priority"), int) else 2,
            parent_id=body.get("parent_id") if isinstance(body.get("parent_id"), int) else None,
        )
        return {"ok": True, "todo": created}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/todos/{todo_id}/update")
def api_todo_update(request: Request, todo_id: int, body: dict = Body(...)):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        todos.update_todo(user, todo_id, body)
        return {"ok": True}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/todos/{todo_id}/toggle")
def api_todo_toggle(request: Request, todo_id: int):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        todos.toggle_todo(user, todo_id)
        return {"ok": True}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/todos/{todo_id}/delete")
def api_todo_delete(request: Request, todo_id: int):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        todos.delete_todo(user, todo_id)
        return {"ok": True}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


# ------------------------------------------------- 루틴 (매일 반복 항목)

@app.get("/api/routines/today")
def api_routines_today(request: Request):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        return {"ok": True, "view": routines.today_view(user)}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/routines")
def api_routines_list(request: Request):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        items = routines.list_routines(user)
        for it in items:
            it["weekdays_label"] = routines.weekdays_label(
                it.get("weekdays", ""), it.get("weekly_goal") or 0)
        return {"ok": True, "items": items}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/routines")
def api_routine_add(request: Request, body: dict = Body(...)):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        item = routines.add_routine(
            user, str(body.get("title") or ""),
            area=str(body.get("area") or "personal"),
            category=str(body.get("category") or ""),
            weekdays=body.get("weekdays") or "0123456",
            goal=str(body.get("goal") or ""),
            weekly_goal=body.get("weekly_goal") or 0)
        return {"ok": True, "item": item}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/routines/{routine_id}/update")
def api_routine_update(request: Request, routine_id: int, body: dict = Body(...)):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        routines.update_routine(user, routine_id, body)
        return {"ok": True}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/routines/{routine_id}/delete")
def api_routine_delete(request: Request, routine_id: int):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        routines.delete_routine(user, routine_id)
        return {"ok": True}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/routines/{routine_id}/check")
def api_routine_check(request: Request, routine_id: int, body: dict = Body(...)):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        routines.set_log(user, routine_id, routines.today_kst(),
                         bool(body.get("done")))
        return {"ok": True}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


def _owner_email() -> str:
    """알림 대상 계정 (OWNER_EMAIL 또는 ADMIN_EMAILS 첫 번째)."""
    owner = os.environ.get("OWNER_EMAIL", "").strip()
    if owner:
        return owner
    admins = [e.strip() for e in os.environ.get("ADMIN_EMAILS", "").split(",")
              if e.strip()]
    return admins[0] if admins else ""


@app.get("/api/routines/notify")
@app.post("/api/routines/notify")
def api_routines_notify(request: Request, slot: str = Query("morning"),
                        key: str = Query("")):
    """Vercel Cron에서 호출 — 아침 루틴 안내 / 저녁 미완료 리마인드."""
    # Vercel Cron은 CRON_SECRET이 설정돼 있으면 Bearer 헤더를 붙여 호출한다.
    # (미설정 시에는 x-vercel-cron 헤더로 식별 — 카톡 발송만 하는 저위험 엔드포인트)
    secret = os.environ.get("CRON_SECRET", "").strip()
    if secret:
        auth_header = request.headers.get("authorization", "")
        from_vercel = request.headers.get("x-vercel-cron", "")
        if key != secret and auth_header != f"Bearer {secret}" and not from_vercel:
            return {"ok": False, "error": "권한이 없습니다."}
    email = _owner_email()
    if not email:
        return {"ok": False, "error": "ADMIN_EMAILS가 설정되지 않았습니다."}
    try:
        view = routines.today_view(email)
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}
    items = view["items"]
    if not items:
        return {"ok": True, "sent": False, "reason": "오늘 루틴 없음"}

    if slot == "evening":
        left = [i for i in items if not i["done"] and not i.get("goal_met")]
        if not left:
            return {"ok": True, "sent": False, "reason": "모두 완료"}
        lines = [
            f"· {i['title']}"
            + (f" ({i['goal']})" if i["goal"] else "")
            + (f" [주 {i['week_done']}/{i['week_planned']}회]"
               if i.get("weekly_goal") else "")
            for i in left[:10]
        ]
        text = (f"[루틴] 오늘 {view['done']}/{view['total']} 완료 — 아직 "
                f"{len(left)}개 남았어요\n" + "\n".join(lines))
    else:
        lines = []
        for i in items[:10]:
            mark = "✅" if (i["done"] or i.get("goal_met")) else "·"
            streak = f" 🔥{i.get('streak_text') or i['streak']}" if i["streak"] else ""
            goal = f" ({i['goal']})" if i["goal"] else ""
            wk = (f" [주 {i['week_done']}/{i['week_planned']}회]"
                  if i.get("weekly_goal") else "")
            lines.append(f"{mark} {i['title']}{goal}{wk}{streak}")
        text = (f"[오늘의 루틴] {len(items)}개\n" + "\n".join(lines))
    try:
        kakao.send_memo(text, link_url=f"{auth.base_url()}/todo",
                        button="루틴 체크하기")
        return {"ok": True, "sent": True, "count": len(items)}
    except Exception as e:  # 카카오 토큰 만료 등 — 크론이 죽지 않게
        return {"ok": False, "error": str(e)[:200]}


PDF_PAGE = """<div class="pdf-studio">
  <div class="pdf-main">
    <div id="drop-zone">
      <p style="margin:0 0 6px;font-weight:800;font-size:1.05rem">PDF를 여기로 끌어다 놓으세요</p>
      <p class="meta" style="margin:0">또는 클릭해서 파일 선택 — 여러 개 가능 · 파일은 서버로 전송되지 않습니다</p>
    </div>
    <div id="edit-grid" class="pdf-grid"></div>
    <p class="meta" id="edit-hint" hidden>페이지 클릭 = 선택 · 드래그 = 순서 이동 · 더블클릭/돋보기 = 크게 보기</p>
  </div>
  <aside class="pdf-panel">
    <input type="file" id="edit-file" accept="application/pdf,.pdf" multiple style="display:none">
    <button type="button" id="edit-add" style="width:100%">+ PDF 파일 추가</button>
    <div id="file-list"></div>
    <div id="edit-count" class="meta" style="margin:0"></div>
    <div id="edit-tools" hidden>
      <div class="panel-h">편집</div>
      <button type="button" id="edit-save-sel" class="tool-btn">선택만 저장</button>
      <button type="button" id="edit-del-sel" class="tool-btn">선택 삭제 후 저장</button>
      <button type="button" id="edit-rotate" class="tool-btn">선택 회전 90°</button>
      <button type="button" id="edit-save-all" class="tool-btn">전체 저장 (병합)</button>
      <button type="button" id="edit-split-zip" class="tool-btn">한 페이지씩 분할 (zip)</button>
      <div class="panel-h">압축</div>
      <select id="pdf-preset" class="tool-sel">
        <option value="/screen">고압축 (화면 공유용)</option>
        <option value="/ebook" selected>균형 (이메일 첨부용 추천)</option>
        <option value="/printer">고화질 (인쇄용)</option>
      </select>
      <button type="button" id="edit-compress" class="tool-btn tool-primary">압축해서 저장</button>
      <p class="meta" style="margin:4px 0 0">첫 압축 시 엔진(16MB)을 한 번 내려받습니다. 현재 작업 공간 전체(순서·회전·삭제 반영)가 압축됩니다.</p>
    </div>
    <div id="edit-status"></div>
    <div id="edit-result"></div>
  </aside>
</div>
<div id="viewer" hidden>
  <div class="viewer-top">
    <span id="viewer-num">- / -</span>
    <span class="viewer-tools">
      <button type="button" id="viewer-zout" title="축소">−</button>
      <span id="viewer-zoom">100%</span>
      <button type="button" id="viewer-zin" title="확대">+</button>
      <button type="button" id="viewer-close" title="닫기 (ESC)">✕</button>
    </span>
  </div>
  <div class="viewer-body" id="viewer-body"><canvas id="viewer-canvas"></canvas></div>
  <button type="button" id="viewer-prev" class="viewer-nav" title="이전 (←)">‹</button>
  <button type="button" id="viewer-next" class="viewer-nav" title="다음 (→)">›</button>
</div>
<style>
  .pdf-studio { display: flex; gap: 16px; align-items: flex-start; }
  .pdf-main { flex: 1; min-width: 0; }
  .pdf-panel { width: 252px; flex-shrink: 0; background: var(--card);
               border-radius: var(--r-lg); box-shadow: var(--shadow); padding: 16px;
               position: sticky; top: 16px; display: flex; flex-direction: column; gap: 8px; }
  .panel-h { font-size: 0.75rem; font-weight: 800; color: var(--muted);
             margin: 10px 0 2px; letter-spacing: 0.03em; }
  .tool-btn { width: 100%; text-align: left; background: var(--fill); color: var(--sub);
              border: none; border-radius: 10px; padding: 9px 12px; font-size: 0.86rem;
              font-weight: 700; cursor: pointer; }
  .tool-btn:hover { background: var(--accent-soft); color: var(--accent); }
  .tool-btn.tool-primary { background: var(--accent); color: #fff; }
  .tool-btn.tool-primary:hover { background: var(--accent-dark); }
  .tool-sel { width: 100%; }
  .file-row { display: flex; align-items: center; gap: 6px; font-size: 0.8rem;
              color: var(--sub); padding: 3px 2px; }
  .file-row i { width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; }
  .file-row .fn { flex: 1; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
  .file-row button { border: none; background: none; color: var(--muted); cursor: pointer;
                     padding: 0 4px; font-size: 0.9rem; line-height: 1; }
  .file-row button:hover { color: var(--red); background: none; }
  #drop-zone { border: 2px dashed var(--line); border-radius: var(--r-lg);
               padding: 84px 20px; text-align: center; cursor: pointer;
               background: var(--card); transition: border-color 0.12s, background 0.12s; }
  #drop-zone:hover { border-color: var(--accent); }
  #drop-zone[hidden] { display: none; }
  body.dragging #drop-zone { display: block !important; border-color: var(--accent);
                             background: var(--accent-soft); margin-bottom: 14px; }
  #viewer { position: fixed; inset: 0; z-index: 1000; background: rgba(25,31,40,0.93);
            display: flex; flex-direction: column; }
  #viewer[hidden] { display: none; }
  .viewer-top { display: flex; justify-content: space-between; align-items: center;
                padding: 12px 18px; color: #fff; font-size: 0.9rem; flex-shrink: 0; }
  .viewer-tools { display: inline-flex; align-items: center; gap: 8px; }
  .viewer-top button { background: rgba(255,255,255,0.14); border: none; color: #fff;
                       border-radius: 8px; padding: 6px 13px; font-size: 0.95rem;
                       cursor: pointer; line-height: 1; }
  .viewer-top button:hover { background: rgba(255,255,255,0.28); }
  #viewer-zoom { min-width: 46px; text-align: center; color: rgba(255,255,255,0.8); }
  .viewer-body { flex: 1; overflow: auto; display: flex; padding: 0 64px 24px; }
  #viewer-canvas { margin: auto; background: #fff; border-radius: 4px;
                   box-shadow: 0 8px 40px rgba(0,0,0,0.5); }
  .viewer-nav { position: fixed; top: 50%; transform: translateY(-50%); z-index: 1001;
                background: rgba(255,255,255,0.14); color: #fff; border: none;
                width: 44px; height: 68px; font-size: 1.7rem; border-radius: 10px;
                cursor: pointer; padding: 0; }
  .viewer-nav:hover { background: rgba(255,255,255,0.3); }
  #viewer-prev { left: 10px; }
  #viewer-next { right: 10px; }
  .zoom-btn { position: absolute; top: 10px; right: 10px; border: none; cursor: pointer;
              background: rgba(25,31,40,0.55); color: #fff; border-radius: 6px;
              width: 24px; height: 22px; padding: 0; display: flex;
              align-items: center; justify-content: center; opacity: 0; transition: opacity 0.12s; }
  .pdf-tile:hover .zoom-btn { opacity: 1; }
  .zoom-btn:hover { background: var(--accent); }
  .pdf-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(140px, 1fr));
              gap: 10px; }
  .pdf-tile { position: relative; border: 2px solid var(--line); border-radius: 10px;
              padding: 6px 6px 4px; cursor: pointer; background: var(--card); user-select: none; }
  .pdf-tile.sel { border-color: var(--accent); box-shadow: 0 0 0 3px rgba(49,130,246,0.15); }
  .pdf-tile.drag-over { border-style: dashed; border-color: var(--accent); }
  .pdf-tile canvas { width: 100%; display: block; border-radius: 6px; background: #fff;
                     min-height: 80px; }
  .pdf-tile .pn { position: absolute; top: 10px; left: 10px; background: rgba(25,31,40,0.65);
                  color: #fff; font-size: 0.7rem; font-weight: 700; border-radius: 6px;
                  padding: 1px 7px; }
  .pdf-tile.sel .pn { background: var(--accent); }
  .pdf-tile .tag { display: flex; align-items: center; gap: 5px; margin-top: 5px;
                   font-size: 0.68rem; color: var(--muted); overflow: hidden;
                   white-space: nowrap; text-overflow: ellipsis; }
  .pdf-tile .tag i { width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; }
  @media (max-width: 900px) {
    .pdf-studio { flex-direction: column-reverse; }
    .pdf-panel { width: auto; position: static; }
  }
  @media (max-width: 720px) {
    .viewer-body { padding: 0 10px 16px; }
    .viewer-nav { width: 36px; height: 56px; font-size: 1.4rem; }
    #drop-zone { padding: 56px 16px; }
    .pdf-grid { grid-template-columns: repeat(auto-fill, minmax(120px, 1fr)); }
  }
</style>
<script src="https://cdn.jsdelivr.net/npm/pdfjs-dist@3.11.174/build/pdf.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/pdf-lib@1.17.1/dist/pdf-lib.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/fflate@0.8.2/umd/index.js"></script>
<script>
(function () {
  if (window.pdfjsLib) {
    pdfjsLib.GlobalWorkerOptions.workerSrc =
      "https://cdn.jsdelivr.net/npm/pdfjs-dist@3.11.174/build/pdf.worker.min.js";
  }
  var GS_CDN = "https://cdn.jsdelivr.net/npm/@jspawn/ghostscript-wasm@0.0.2/";
  var gsWorkerCode = [
    'importScripts("' + GS_CDN + 'gs.js");',
    'self.onmessage = function (e) {',
    '  var buf = e.data.buf, preset = e.data.preset;',
    '  Module({ noInitialRun: true,',
    '    locateFile: function (f) { return "' + GS_CDN + '" + f; },',
    '    print: function (t) {',
    '      var m = /^Page ([0-9]+)/.exec(t);',
    '      if (m) postMessage({ type: "page", page: +m[1] });',
    '    },',
    '    printErr: function () {} })',
    '  .then(function (gs) {',
    '    gs.FS.writeFile("in.pdf", new Uint8Array(buf));',
    '    var code = gs.callMain(["-sDEVICE=pdfwrite", "-dCompatibilityLevel=1.5",',
    '      "-dPDFSETTINGS=" + preset, "-dNOPAUSE", "-dBATCH",',
    '      "-sOutputFile=out.pdf", "in.pdf"]);',
    '    if (code !== 0) { postMessage({ type: "error", message: "압축 실패 (코드 " + code + ")" }); return; }',
    '    var out = gs.FS.readFile("out.pdf");',
    '    postMessage({ type: "done", out: out.buffer }, [out.buffer]);',
    '  })',
    '  .catch(function (err) { postMessage({ type: "error", message: String(err) }); });',
    '};',
  ].join("\\n");

  var DOC_COLORS = ["#3182f6", "#05a06d", "#e8720c", "#8345d6", "#d6479c", "#0c8599"];
  var docs = [];   // {name, lib, js, color, pageCount, removed}
  var pages = [];  // {doc, page, rot, sel}
  var grid = document.getElementById("edit-grid");
  var statusEl = document.getElementById("edit-status");
  var resultEl = document.getElementById("edit-result");
  var tools = document.getElementById("edit-tools");
  var countEl = document.getElementById("edit-count");
  var fileEl = document.getElementById("edit-file");
  var dropZone = document.getElementById("drop-zone");
  var fileListEl = document.getElementById("file-list");
  var busy = false;

  function mb(n) { return (n / 1048576).toFixed(2) + " MB"; }
  function setStatus(msg, isError) {
    statusEl.innerHTML = msg
      ? '<p class="' + (isError ? "error" : "meta") + '" style="margin:6px 0 0">' + msg + "</p>" : "";
  }
  function showDownload(blob, filename, label) {
    resultEl.innerHTML = '<div class="ai-sum" style="margin-top:8px;padding:10px 12px">'
      + "<div>" + label + "</div>"
      + '<a class="btn-outline dl" style="display:inline-block;margin-top:8px;padding:7px 16px">내려받기</a></div>';
    var a = resultEl.querySelector("a.dl");
    a.href = URL.createObjectURL(blob);
    a.download = filename;
  }
  function updateCount() {
    var sel = pages.filter(function (p) { return p.sel; }).length;
    countEl.textContent = pages.length
      ? "총 " + pages.length + "페이지" + (sel ? " · " + sel + "장 선택됨" : "") : "";
    tools.hidden = !pages.length;
    dropZone.hidden = !!pages.length;
    document.getElementById("edit-hint").hidden = !pages.length;
  }
  function renderFileList() {
    fileListEl.innerHTML = "";
    docs.forEach(function (d, idx) {
      if (d.removed) return;
      var row = document.createElement("div");
      row.className = "file-row";
      var dot = document.createElement("i");
      dot.style.background = d.color;
      row.appendChild(dot);
      var fn = document.createElement("span");
      fn.className = "fn";
      fn.textContent = d.name + " (" + d.pageCount + "p)";
      fn.title = d.name;
      row.appendChild(fn);
      var x = document.createElement("button");
      x.type = "button";
      x.textContent = "×";
      x.title = "이 파일 제거";
      x.addEventListener("click", function () {
        d.removed = true;
        pages = pages.filter(function (p) { return p.doc !== idx; });
        renderGrid();
        renderFileList();
      });
      row.appendChild(x);
      fileListEl.appendChild(row);
    });
  }

  // ---------- 썸네일 렌더 (보일 때만)
  var observer = new IntersectionObserver(function (entries) {
    entries.forEach(function (en) {
      if (!en.isIntersecting) return;
      observer.unobserve(en.target);
      renderThumb(en.target);
    });
  }, { rootMargin: "200px" });

  function renderThumb(tile) {
    var en = tile._page;
    if (!en) return;
    var key = en.doc + ":" + en.page + ":" + en.rot;
    if (tile._rendered === key) return;
    tile._rendered = key;
    docs[en.doc].js.getPage(en.page + 1).then(function (p) {
      var base = p.getViewport({ scale: 1 });
      var vp = p.getViewport({ scale: 280 / base.width,
                               rotation: (base.rotation + en.rot) % 360 });
      var canvas = tile.querySelector("canvas");
      canvas.width = vp.width;
      canvas.height = vp.height;
      return p.render({ canvasContext: canvas.getContext("2d"), viewport: vp }).promise;
    }).catch(function () {});
  }

  function makeTile(en) {
    var tile = document.createElement("div");
    tile.className = "pdf-tile";
    tile.draggable = true;
    tile._page = en;
    var canvas = document.createElement("canvas");
    tile.appendChild(canvas);
    var pn = document.createElement("span");
    pn.className = "pn";
    tile.appendChild(pn);
    var tag = document.createElement("span");
    tag.className = "tag";
    var dot = document.createElement("i");
    dot.style.background = docs[en.doc].color;
    tag.appendChild(dot);
    tag.appendChild(document.createTextNode(docs[en.doc].name));
    tile.appendChild(tag);
    var zb = document.createElement("button");
    zb.type = "button";
    zb.className = "zoom-btn";
    zb.title = "크게 보기 (더블클릭도 가능)";
    zb.innerHTML = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" '
      + 'stroke="currentColor" stroke-width="2.4" stroke-linecap="round" '
      + 'stroke-linejoin="round"><circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/></svg>';
    zb.addEventListener("click", function (ev) {
      ev.stopPropagation();
      openViewer(pages.indexOf(en));
    });
    tile.appendChild(zb);
    tile.addEventListener("dblclick", function () { openViewer(pages.indexOf(en)); });
    tile.addEventListener("click", function () {
      en.sel = !en.sel;
      tile.classList.toggle("sel", en.sel);
      updateCount();
    });
    tile.addEventListener("dragstart", function (ev) {
      ev.dataTransfer.setData("text/plain", String(pages.indexOf(en)));
      ev.dataTransfer.effectAllowed = "move";
    });
    tile.addEventListener("dragover", function (ev) {
      ev.preventDefault();
      tile.classList.add("drag-over");
    });
    tile.addEventListener("dragleave", function () { tile.classList.remove("drag-over"); });
    tile.addEventListener("drop", function (ev) {
      ev.preventDefault();
      ev.stopPropagation();
      tile.classList.remove("drag-over");
      var from = +ev.dataTransfer.getData("text/plain");
      var to = pages.indexOf(en);
      if (isNaN(from) || from === to) return;
      var moved = pages.splice(from, 1)[0];
      pages.splice(to, 0, moved);
      renderGrid();
    });
    return tile;
  }

  function renderGrid() {
    grid.innerHTML = "";
    pages.forEach(function (en, i) {
      var tile = makeTile(en);
      tile.classList.toggle("sel", !!en.sel);
      tile.querySelector(".pn").textContent = i + 1;
      grid.appendChild(tile);
      observer.observe(tile);
    });
    updateCount();
  }

  // ---------- 파일 추가 (버튼·드롭 공용)
  function addFiles(files) {
    if (!files.length) return;
    setStatus("PDF 읽는 중…");
    resultEl.innerHTML = "";
    var chain = Promise.resolve();
    files.forEach(function (file) {
      chain = chain.then(function () {
        return file.arrayBuffer().then(function (buf) {
          var bytes = new Uint8Array(buf);
          return PDFLib.PDFDocument.load(bytes).then(function (lib) {
            // pdf.js는 버퍼를 가져가므로 복사본 전달
            return pdfjsLib.getDocument({ data: bytes.slice() }).promise.then(function (js) {
              var idx = docs.length;
              docs.push({ name: file.name.replace(/\.pdf$/i, ""), lib: lib, js: js,
                          color: DOC_COLORS[idx % DOC_COLORS.length],
                          pageCount: lib.getPageCount(), removed: false });
              for (var i = 0; i < lib.getPageCount(); i++) {
                pages.push({ doc: idx, page: i, rot: 0, sel: false });
              }
            });
          });
        }).catch(function (err) {
          setStatus(/encrypt/i.test(String(err))
            ? '"' + file.name + '" — 암호가 걸린 PDF입니다. 암호를 해제한 뒤 사용해주세요.'
            : '"' + file.name + '" 읽기 실패: ' + err, true);
          throw err;
        });
      });
    });
    chain.then(function () { setStatus(""); }).catch(function () {})
      .then(function () { renderGrid(); renderFileList(); });
  }
  document.getElementById("edit-add").addEventListener("click", function () { fileEl.click(); });
  dropZone.addEventListener("click", function () { fileEl.click(); });
  fileEl.addEventListener("change", function () {
    var files = Array.prototype.slice.call(fileEl.files || []);
    fileEl.value = "";
    addFiles(files);
  });

  // ---------- 폴더에서 드래그&드롭
  function hasFiles(e) {
    return e.dataTransfer
      && Array.prototype.indexOf.call(e.dataTransfer.types, "Files") !== -1;
  }
  var dragDepth = 0;
  document.addEventListener("dragenter", function (e) {
    if (!hasFiles(e)) return;
    dragDepth++;
    document.body.classList.add("dragging");
  });
  document.addEventListener("dragleave", function (e) {
    if (!hasFiles(e)) return;
    dragDepth--;
    if (dragDepth <= 0) { dragDepth = 0; document.body.classList.remove("dragging"); }
  });
  document.addEventListener("dragover", function (e) {
    if (hasFiles(e)) e.preventDefault();
  });
  document.addEventListener("drop", function (e) {
    if (!hasFiles(e)) return;
    e.preventDefault();
    dragDepth = 0;
    document.body.classList.remove("dragging");
    var files = Array.prototype.slice.call(e.dataTransfer.files).filter(function (f) {
      return f.type === "application/pdf" || /\.pdf$/i.test(f.name);
    });
    if (!files.length) { setStatus("PDF 파일만 넣을 수 있습니다.", true); return; }
    addFiles(files);
  });

  // ---------- 저장 (pdf-lib로 조립)
  function buildPdf(list, onProgress) {
    return PDFLib.PDFDocument.create().then(function (out) {
      var chain = Promise.resolve();
      list.forEach(function (en, i) {
        chain = chain.then(function () {
          if (onProgress) onProgress(i + 1, list.length);
          return out.copyPages(docs[en.doc].lib, [en.page]).then(function (c) {
            var p = c[0];
            if (en.rot) {
              p.setRotation(PDFLib.degrees((p.getRotation().angle + en.rot) % 360));
            }
            out.addPage(p);
          });
        });
      });
      return chain.then(function () { return out.save(); });
    });
  }
  function baseName() {
    var live = docs.filter(function (d) { return !d.removed; });
    if (!live.length) return "문서";
    return live.length === 1 ? live[0].name : live[0].name + "_외" + (live.length - 1) + "건";
  }
  function saveList(list, filename) {
    if (!list.length) { alert("페이지를 먼저 선택해주세요."); return; }
    if (busy) return;
    busy = true;
    buildPdf(list, function (k, n) { setStatus(k + " / " + n + " 페이지 처리 중…"); })
      .then(function (bytes) {
        busy = false;
        setStatus("");
        showDownload(new Blob([bytes], { type: "application/pdf" }), filename,
          "<b>" + list.length + "페이지</b> PDF 저장 완료");
      }).catch(function (err) { busy = false; setStatus("저장 실패: " + err, true); });
  }

  document.getElementById("edit-save-sel").addEventListener("click", function () {
    saveList(pages.filter(function (p) { return p.sel; }), baseName() + "_선택.pdf");
  });
  document.getElementById("edit-del-sel").addEventListener("click", function () {
    var keep = pages.filter(function (p) { return !p.sel; });
    if (keep.length === pages.length) { alert("삭제할 페이지를 먼저 선택해주세요."); return; }
    saveList(keep, baseName() + "_편집.pdf");
  });
  document.getElementById("edit-save-all").addEventListener("click", function () {
    var live = docs.filter(function (d) { return !d.removed; });
    saveList(pages.slice(), live.length > 1 ? baseName() + "_병합.pdf" : baseName() + "_편집.pdf");
  });
  document.getElementById("edit-rotate").addEventListener("click", function () {
    var sel = pages.filter(function (p) { return p.sel; });
    if (!sel.length) { alert("회전할 페이지를 먼저 선택해주세요."); return; }
    sel.forEach(function (p) { p.rot = (p.rot + 90) % 360; });
    renderGrid();
  });
  document.getElementById("edit-split-zip").addEventListener("click", function () {
    if (!pages.length || busy) return;
    busy = true;
    var files = {};
    var pad = String(pages.length).length;
    var i = 0;
    function next() {
      if (i >= pages.length) {
        setStatus("zip 압축 중…");
        var zipped = fflate.zipSync(files, { level: 0 });
        busy = false;
        setStatus("");
        showDownload(new Blob([zipped], { type: "application/zip" }),
          baseName() + "_분할.zip", "<b>" + pages.length + "개</b> PDF로 분할 완료");
        return;
      }
      setStatus((i + 1) + " / " + pages.length + " 페이지 분할 중…");
      buildPdf([pages[i]]).then(function (bytes) {
        var num = String(i + 1);
        while (num.length < pad) num = "0" + num;
        files[baseName() + "_" + num + ".pdf"] = new Uint8Array(bytes);
        i++;
        setTimeout(next, 0);
      }).catch(function (err) { busy = false; setStatus("분할 실패: " + err, true); });
    }
    next();
  });

  // ---------- 압축 (작업 공간 전체 → Ghostscript)
  document.getElementById("edit-compress").addEventListener("click", function () {
    if (!pages.length || busy) return;
    busy = true;
    resultEl.innerHTML = "";
    var preset = document.getElementById("pdf-preset").value;
    var start = Date.now(), lastPage = 0, timer = null;
    function tick(prefix) {
      var sec = Math.round((Date.now() - start) / 1000);
      setStatus(prefix + " · " + sec + "초 경과");
    }
    buildPdf(pages.slice(), function (k, n) { setStatus("압축용 PDF 조립 중… " + k + "/" + n); })
      .then(function (bytes) {
        var origSize = bytes.byteLength;
        tick("압축 엔진 로딩 중…");
        timer = setInterval(function () {
          tick(lastPage ? lastPage + "페이지 처리 중…" : "압축 엔진 로딩 중…");
        }, 1000);
        var worker = new Worker(URL.createObjectURL(
          new Blob([gsWorkerCode], { type: "text/javascript" })));
        worker.onmessage = function (e) {
          var d = e.data;
          if (d.type === "page") { lastPage = d.page; return; }
          clearInterval(timer);
          busy = false;
          worker.terminate();
          if (d.type === "error") { setStatus(d.message, true); return; }
          var outBlob = new Blob([d.out], { type: "application/pdf" });
          var saved = 100 * (1 - outBlob.size / origSize);
          setStatus("");
          showDownload(outBlob, baseName() + "_압축.pdf",
            "<b>" + mb(origSize) + "</b> → <b>" + mb(outBlob.size) + "</b><br>"
            + (saved > 0 ? saved.toFixed(0) + "% 절감" : "절감 없음"));
        };
        worker.onerror = function (err) {
          clearInterval(timer);
          busy = false;
          setStatus("엔진 오류: " + (err.message || err), true);
        };
        worker.postMessage({ buf: bytes.buffer, preset: preset }, [bytes.buffer]);
      })
      .catch(function (err) {
        if (timer) clearInterval(timer);
        busy = false;
        setStatus("압축 실패: " + err, true);
      });
  });

  // ---------- 뷰어 (크게 보기)
  var viewer = document.getElementById("viewer");
  var viewerBody = document.getElementById("viewer-body");
  var viewerCanvas = document.getElementById("viewer-canvas");
  var vIdx = 0, vZoom = 1, vToken = 0;

  function openViewer(i) {
    if (i < 0 || i >= pages.length) return;
    vIdx = i;
    vZoom = 1;
    viewer.hidden = false;
    renderView();
  }
  function closeViewer() { viewer.hidden = true; }

  function renderView() {
    var en = pages[vIdx];
    if (!en) return;
    document.getElementById("viewer-num").textContent = (vIdx + 1) + " / " + pages.length;
    document.getElementById("viewer-zoom").textContent = Math.round(vZoom * 100) + "%";
    var token = ++vToken;
    docs[en.doc].js.getPage(en.page + 1).then(function (p) {
      var base = p.getViewport({ scale: 1 });
      var rot = (base.rotation + en.rot) % 360;
      var shape = p.getViewport({ scale: 1, rotation: rot });
      var fit = Math.min((viewerBody.clientWidth - 40) / shape.width,
                         (viewerBody.clientHeight - 24) / shape.height);
      var dpr = window.devicePixelRatio || 1;
      var vp = p.getViewport({ scale: Math.max(fit, 0.1) * vZoom * dpr, rotation: rot });
      if (token !== vToken) return;
      viewerCanvas.width = vp.width;
      viewerCanvas.height = vp.height;
      viewerCanvas.style.width = (vp.width / dpr) + "px";
      viewerCanvas.style.height = (vp.height / dpr) + "px";
      return p.render({ canvasContext: viewerCanvas.getContext("2d"), viewport: vp }).promise;
    }).catch(function () {});
  }

  function viewerStep(delta) {
    if (!pages.length) return;
    vIdx = (vIdx + delta + pages.length) % pages.length;
    renderView();
  }
  function viewerZoom(delta) {
    vZoom = Math.min(3, Math.max(0.5, vZoom + delta));
    renderView();
  }
  document.getElementById("viewer-prev").addEventListener("click", function () { viewerStep(-1); });
  document.getElementById("viewer-next").addEventListener("click", function () { viewerStep(1); });
  document.getElementById("viewer-zin").addEventListener("click", function () { viewerZoom(0.25); });
  document.getElementById("viewer-zout").addEventListener("click", function () { viewerZoom(-0.25); });
  document.getElementById("viewer-close").addEventListener("click", closeViewer);
  viewerBody.addEventListener("click", function (e) {
    if (e.target === viewerBody) closeViewer();  // 배경 클릭 = 닫기
  });
  document.addEventListener("keydown", function (e) {
    if (viewer.hidden) return;
    if (e.key === "Escape") closeViewer();
    else if (e.key === "ArrowLeft") viewerStep(-1);
    else if (e.key === "ArrowRight") viewerStep(1);
    else if (e.key === "+" || e.key === "=") viewerZoom(0.25);
    else if (e.key === "-") viewerZoom(-0.25);
    else return;
    e.preventDefault();
  });
})();
</script>"""


READER_DIR = Path(__file__).resolve().parent.parent / "static" / "reader"
READER_ASSETS = {
    "epub-ko.js": "application/javascript",
    "epub-ko.css": "text/css",
    "jszip-3.10.1.min.js": "application/javascript",
    "app.js": "application/javascript",
    "library.js": "application/javascript",
    "styles.css": "text/css",
}


@app.get("/reader", response_class=HTMLResponse)
def reader_page(request: Request):
    redirect = gate(request)
    if redirect:
        return redirect
    user = user_of(request)
    if not auth.is_owner(user):
        return RedirectResponse("/bid", status_code=302)
    content = ('<iframe src="/reader/app" title="이북 리더" '
               'style="width:100%;height:calc(100vh - 150px);min-height:620px;'
               'border:1px solid var(--line);border-radius:12px;background:#fff"></iframe>')
    return layout("이북 리더", icon("book-open", 20) + " 이북 리더", "/reader",
                  content, user=user, admin=auth.is_admin(user))


@app.get("/reader/app")
def reader_app(request: Request):
    redirect = gate(request)
    if redirect:
        return redirect
    if not auth.is_owner(user_of(request)):
        return RedirectResponse("/bid", status_code=302)
    return FileResponse(READER_DIR / "index.html", media_type="text/html")


@app.get("/reader/{asset}")
def reader_asset(asset: str):
    if asset not in READER_ASSETS:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    return FileResponse(READER_DIR / asset, media_type=READER_ASSETS[asset])


@app.post("/api/logs")
def reader_logs(body: dict = Body(...)):
    return {"ok": True}  # 리더 진단 로그는 수집하지 않음 (호환용 무동작 응답)


def _owner_user(request: Request) -> str | None:
    user = user_of(request)
    return user if (user and auth.is_owner(user)) else None


@app.get("/epub-translate", response_class=HTMLResponse)
def epub_translate_page(request: Request):
    from app import epub_translate
    user = _owner_user(request)
    if not user or not auth.enabled():
        return gate(request) or HTMLResponse("소유자 계정이 필요합니다.", status_code=403)
    content = (READER_DIR / "epub-ko.html").read_text(encoding="utf-8")
    content = content.replace("__LIBRARY__", "yes")
    content = content.replace("__MODEL__", html.escape(epub_translate.model()))
    content = content.replace("__READY__", "yes" if os.getenv("ANTHROPIC_API_KEY", "").strip() else "no")
    return HTMLResponse(layout("EPUB 번역", "EPUB 번역", "/epub-translate",
                              content, user=user, admin=auth.is_admin(user)),
                        headers={"Cache-Control": "no-store"})


@app.post("/api/epub-translate")
def epub_translate_batch(request: Request, body: dict = Body(...)):
    from app import epub_translate
    if not auth.enabled() or not _owner_user(request):
        return epub_translate.reply(403, error="소유자 계정으로 다시 로그인해 주세요.")
    if request.headers.get("origin") != auth.base_url() or request.headers.get("x-epub") != "1":
        return epub_translate.reply(403, error="사이트의 기본 주소에서 다시 열어 주세요.")
    return epub_translate.translate(body)


@app.post("/api/epub-library/{action}")
def epub_library_action(request: Request, action: str, body: dict = Body(...)):
    from app import epub_library, epub_translate
    user = _owner_user(request)
    if (not user or not auth.enabled() or request.headers.get("origin") != auth.base_url()
            or request.headers.get("x-epub") != "1"):
        return epub_translate.reply(403, error="소유자 계정으로 다시 로그인해 주세요.")
    return epub_library.handle(user.lower(), action, body)


@app.get("/jarvis", response_class=HTMLResponse)
def jarvis_page(request: Request):
    user = _owner_user(request)
    if not user:
        return HTMLResponse("소유자 계정으로 로그인해주세요.", status_code=403)
    from app.jarvis_ui import CONTENT
    return layout("자비스", "자비스", "/jarvis", CONTENT, user=user, admin=True)


@app.post("/api/jarvis/command")
def jarvis_command(request: Request, body: dict = Body(...)):
    user = _owner_user(request)
    if not user:
        return JSONResponse({"ok": False, "message": "권한이 없습니다."}, status_code=403)
    origin = request.headers.get("origin")
    if origin and origin.rstrip("/") != str(request.base_url).rstrip("/"):
        return JSONResponse({"ok": False, "message": "허용되지 않은 요청입니다."}, status_code=403)
    text = body.get("text")
    if not isinstance(text, str) or not text.strip() or len(text) > 250:
        return JSONResponse({"ok": False, "message": "명령을 1~250자로 입력해주세요."}, status_code=400)
    from app import jarvis
    try:
        return jarvis.command(user, text)
    except (store.StoreError, ValueError):
        return JSONResponse({"ok": False, "message": "저장소 연결 또는 날짜를 확인해주세요. 할 일 화면에서 등록 여부를 확인한 뒤 다시 시도해주세요."}, status_code=400)


@app.post("/api/translations/jobs")
def reader_translation_job(request: Request, body: dict = Body(...)):
    user = _owner_user(request)
    if not user:
        return JSONResponse({"error": "권한이 없습니다."}, status_code=403)
    job_id = str(body.get("jobId", "")).strip()[:100]
    paragraphs = body.get("paragraphs") or []
    if not job_id or not isinstance(paragraphs, list) or not paragraphs:
        return JSONResponse({"error": "잘못된 요청입니다."}, status_code=400)
    try:
        translated = summarize.gemini_translate_paragraphs(paragraphs[:300])
        result = {"schemaVersion": 1, "jobId": job_id, "paragraphs": translated}
        todos._request(
            "POST", "reader_jobs",
            json={"job_id": job_id, "email": user, "result": result},
            headers={"Prefer": "resolution=merge-duplicates"},
        )
    except (summarize.SummarizeError, store.StoreError) as e:
        return JSONResponse({"error": str(e)}, status_code=500)
    return {"jobFile": f"{job_id}.json", "resultFile": f"{job_id}.json"}


@app.get("/api/translations/results/{job_id}")
def reader_translation_result(request: Request, job_id: str):
    user = _owner_user(request)
    if not user:
        return JSONResponse({"error": "권한이 없습니다."}, status_code=403)
    try:
        rows = todos._request(
            "GET", "reader_jobs",
            params={"select": "result", "job_id": f"eq.{job_id}",
                    "email": f"eq.{user}"},
        ).json()
    except store.StoreError as e:
        return JSONResponse({"error": str(e)}, status_code=500)
    if not rows:
        return JSONResponse({"error": "not ready"}, status_code=404)
    return rows[0]["result"]


GENIE_PAGE = """<div class="genie-wrap">
  <aside class="card genie-side">
    <button type="button" id="genie-new" class="genie-new-btn">+ 새 대화</button>
    <div id="genie-list" class="genie-list"></div>
  </aside>
  <div class="card genie-main">
    <div id="genie-log" style="flex:1;overflow-y:auto;display:flex;flex-direction:column;gap:12px;padding:4px 2px">
      <div class="genie-msg ai">무엇이든 물어보세요! 🧞</div>
    </div>
    <form id="genie-form" class="row" style="margin-top:12px">
      <input type="text" id="genie-input" placeholder="질문 입력 후 Enter" autocomplete="off" maxlength="4000">
      <button type="submit" id="genie-send">보내기</button>
    </form>
    <div id="genie-usage" class="meta" style="margin:8px 2px 0">오늘 사용량 불러오는 중…</div>
  </div>
</div>
<style>
  .genie-wrap { display: flex; gap: 14px; height: calc(100vh - 170px); min-height: 520px; }
  .genie-side { width: 210px; flex-shrink: 0; display: flex; flex-direction: column;
                gap: 8px; overflow: hidden; }
  .genie-main { flex: 1; min-width: 0; display: flex; flex-direction: column; }
  .genie-new-btn { width: 100%; padding: 9px; border: none;
                   background: var(--accent-soft); color: var(--accent); border-radius: 10px;
                   cursor: pointer; font-size: 0.88rem; font-weight: 700; }
  .genie-list { flex: 1; overflow-y: auto; display: flex; flex-direction: column; gap: 2px; }
  .genie-item { display: flex; align-items: center; gap: 4px; padding: 7px 8px;
                border-radius: 8px; cursor: pointer; font-size: 0.85rem; color: var(--text); }
  .genie-item:hover { background: var(--fill); }
  .genie-item.active { background: var(--accent-soft); color: var(--accent); font-weight: 600; }
  .genie-item .t { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .genie-item .del { border: none; background: none; color: var(--muted); cursor: pointer;
                     padding: 2px 4px; border-radius: 4px; font-size: 0.85rem; line-height: 1; }
  .genie-item .del:hover { color: var(--red); background: var(--red-soft); }
  .genie-msg { max-width: 82%; padding: 10px 14px; border-radius: 14px;
               font-size: 0.93rem; white-space: pre-wrap; word-break: break-word; }
  .genie-msg.user { align-self: flex-end; background: var(--accent); color: #fff;
                    border-bottom-right-radius: 4px; }
  .genie-msg.ai { align-self: flex-start; background: var(--fill); color: var(--text);
                  border-bottom-left-radius: 4px; }
  .genie-msg.loading { color: var(--muted); }
  @media (max-width: 720px) {
    .genie-wrap { flex-direction: column; height: auto; }
    .genie-side { width: auto; max-height: 180px; }
    .genie-main { min-height: 480px; }
  }
</style>
<script>
(function () {
  var log = document.getElementById("genie-log");
  var form = document.getElementById("genie-form");
  var input = document.getElementById("genie-input");
  var sendBtn = document.getElementById("genie-send");
  var listEl = document.getElementById("genie-list");
  var newBtn = document.getElementById("genie-new");
  var chatId = null;
  var usageEl = document.getElementById("genie-usage");

  function renderUsage(u) {
    if (!u) return;
    var pct = u.limit ? Math.min(100, Math.round(100 * u.requests / u.limit)) : 0;
    usageEl.innerHTML = "오늘 Gemini 사용: <b>" + u.requests.toLocaleString() + "회</b> / "
      + u.limit.toLocaleString() + "회 한도 · 남음 <b>" + u.remaining.toLocaleString() + "회</b>"
      + " · 토큰 " + u.tokens.toLocaleString()
      + ' <span style="display:inline-block;width:90px;height:6px;background:var(--line);border-radius:3px;vertical-align:middle;margin-left:6px">'
      + '<span style="display:block;width:' + pct + '%;height:6px;border-radius:3px;background:'
      + (pct >= 90 ? "var(--red)" : pct >= 70 ? "#f5a623" : "var(--accent)") + '"></span></span>'
      + " (지니·AI요약·번역 합산, 자정 기준 근사치)";
  }
  fetch("/api/genie/usage").then(function (r) { return r.json(); })
    .then(function (d) { if (d.ok) renderUsage(d.usage); })
    .catch(function () {});

  function addMsg(text, cls) {
    var div = document.createElement("div");
    div.className = "genie-msg " + cls;
    div.textContent = text;
    log.appendChild(div);
    log.scrollTop = log.scrollHeight;
    return div;
  }

  function resetLog() {
    log.innerHTML = "";
    addMsg("무엇이든 물어보세요! 🧞", "ai");
  }

  function markActive() {
    var items = listEl.querySelectorAll(".genie-item");
    for (var i = 0; i < items.length; i++) {
      items[i].classList.toggle("active", items[i].dataset.id === String(chatId));
    }
  }

  function loadChats() {
    fetch("/api/genie/chats").then(function (r) { return r.json(); })
      .then(function (d) {
        if (!d.ok) return;
        listEl.innerHTML = "";
        d.chats.forEach(function (c) {
          var row = document.createElement("div");
          row.className = "genie-item";
          row.dataset.id = String(c.id);
          var t = document.createElement("span");
          t.className = "t";
          t.textContent = c.title || "(제목 없음)";
          var del = document.createElement("button");
          del.type = "button";
          del.className = "del";
          del.textContent = "×";
          del.title = "대화 삭제";
          del.addEventListener("click", function (e) {
            e.stopPropagation();
            if (!confirm("이 대화를 삭제할까요?")) return;
            fetch("/api/genie/chats/" + c.id + "/delete", { method: "POST" })
              .then(function () {
                if (String(chatId) === String(c.id)) { chatId = null; resetLog(); }
                loadChats();
              });
          });
          row.appendChild(t);
          row.appendChild(del);
          row.addEventListener("click", function () { openChat(c.id); });
          listEl.appendChild(row);
        });
        markActive();
      }).catch(function () {});
  }

  function openChat(id) {
    fetch("/api/genie/chats/" + id).then(function (r) { return r.json(); })
      .then(function (d) {
        if (!d.ok) { alert(d.error || "대화를 불러오지 못했습니다."); return; }
        chatId = d.chat.id;
        log.innerHTML = "";
        (d.chat.messages || []).forEach(function (m) {
          addMsg(m.text, m.role === "user" ? "user" : "ai");
        });
        markActive();
        input.focus();
      }).catch(function () {});
  }

  newBtn.addEventListener("click", function () {
    chatId = null;
    resetLog();
    markActive();
    input.focus();
  });

  form.addEventListener("submit", function (e) {
    e.preventDefault();
    var q = input.value.trim();
    if (!q || sendBtn.disabled) return;
    input.value = "";
    addMsg(q, "user");
    var wait = addMsg("생각 중…", "ai loading");
    sendBtn.disabled = true;
    fetch("/api/genie", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ chat_id: chatId, text: q }),
    }).then(function (r) { return r.json(); }).then(function (d) {
      sendBtn.disabled = false;
      if (!d.ok) { wait.textContent = "오류: " + (d.error || "실패"); return; }
      wait.classList.remove("loading");
      wait.textContent = d.reply;
      renderUsage(d.usage);
      var isNew = !chatId;
      if (d.chat_id) chatId = d.chat_id;
      if (isNew) loadChats(); else markActive();
      log.scrollTop = log.scrollHeight;
      input.focus();
    }).catch(function () {
      sendBtn.disabled = false;
      wait.textContent = "네트워크 오류 — 다시 시도해주세요.";
    });
  });
  loadChats();
  input.focus();
})();
</script>"""


@app.get("/genie", response_class=HTMLResponse)
def genie_page(request: Request):
    redirect = gate(request)
    if redirect:
        return redirect
    user = user_of(request)
    if not auth.is_owner(user):
        return RedirectResponse("/bid", status_code=302)
    return layout("지니", icon("sparkles", 20) + " 지니", "/genie",
                  GENIE_PAGE, user=user, admin=auth.is_admin(user))


@app.post("/api/genie")
def genie_api(request: Request, body: dict = Body(...)):
    user = _owner_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    text = str(body.get("text") or "").strip()
    if not text:
        return {"ok": False, "error": "질문이 비어 있습니다."}
    chat_id = body.get("chat_id")
    email = user
    messages: list = []
    if chat_id:
        try:
            messages = genie.get_chat(email, int(chat_id)).get("messages") or []
        except (store.StoreError, ValueError) as e:
            return {"ok": False, "error": str(e)}
    messages.append({"role": "user", "text": text[:8000]})
    try:
        reply = summarize.gemini_chat(messages)
    except summarize.SummarizeError as e:
        return {"ok": False, "error": str(e)}
    messages.append({"role": "model", "text": reply})
    try:  # 저장에 실패해도 답변은 표시한다
        if chat_id:
            genie.save_messages(email, int(chat_id), messages)
        elif genie.enabled():
            chat_id = genie.create_chat(email, text, messages)
    except store.StoreError:
        pass
    return {"ok": True, "reply": reply, "chat_id": chat_id,
            "usage": summarize.usage_today()}


@app.get("/api/genie/chats")
def genie_chats_api(request: Request):
    user = _owner_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        return {"ok": True, "chats": genie.list_chats(user)}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/genie/chats/{chat_id}")
def genie_chat_detail(request: Request, chat_id: int):
    user = _owner_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        return {"ok": True, "chat": genie.get_chat(user, chat_id)}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/genie/chats/{chat_id}/delete")
def genie_chat_delete(request: Request, chat_id: int):
    user = _owner_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        genie.delete_chat(user, chat_id)
        return {"ok": True}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


# ------------------------------------------------- 스피킹 (영어 회화 학습)

@app.post("/api/english/chat")
def english_chat_api(request: Request, body: dict = Body(...)):
    user = _owner_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    text = str(body.get("text") or "").strip()
    session_id = body.get("session_id")
    try:
        if session_id:
            sess = english.get_session(user, int(session_id))
        else:
            sess = english.create_session(user, str(body.get("scenario") or ""))
            session_id = sess["id"]
        messages = sess.get("messages") or []
        if text:
            messages.append({"role": "user", "text": text[:2000]})
        persona = english.SCENARIOS[sess["scenario"]]["persona"]
        reply = summarize.gemini_english_chat(persona, messages)
        messages.append({"role": "model", "text": reply})
        english.save_session(user, int(session_id), messages=messages)
        return {"ok": True, "session_id": session_id, "reply": reply,
                "usage": summarize.usage_today()}
    except (store.StoreError, summarize.SummarizeError, ValueError) as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/english/finish")
def english_finish_api(request: Request, body: dict = Body(...)):
    user = _owner_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        sess = english.get_session(user, int(body.get("session_id") or 0))
        messages = sess.get("messages") or []
        if not any(m.get("role") == "user" for m in messages):
            return {"ok": False, "error": "아직 대화가 없습니다. 한 마디라도 해보세요!"}
        feedback = summarize.gemini_english_feedback(messages)
        english.save_session(user, sess["id"], feedback=feedback)
        return {"ok": True, "feedback": feedback}
    except (store.StoreError, summarize.SummarizeError, ValueError) as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/english/home")
def english_home_api(request: Request):
    user = _owner_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        rows = english.recent_sessions(user)
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}
    week_ago = datetime.now(KST) - timedelta(days=7)
    week = 0
    for r in rows:
        try:
            if datetime.fromisoformat(r["created_at"]) >= week_ago:
                week += 1
        except (ValueError, TypeError):
            continue
    reco = english.recommend_scenario([r["scenario"] for r in rows])
    sc = english.SCENARIOS[reco]
    recent = [{"id": r["id"], "scenario": r["scenario"],
               "title": english.SCENARIOS.get(r["scenario"], {}).get("title", r["scenario"]),
               "level": r["level"], "date": str(r["created_at"])[:10],
               "has_feedback": bool(r.get("feedback"))}
              for r in rows[:8]]
    return {"ok": True,
            "streak": english.compute_streak([r["created_at"] for r in rows]),
            "week": week,
            "recommend": {"key": reco, "title": sc["title"], "desc": sc["desc"],
                          "level": sc["level"]},
            "recent": recent}


@app.get("/api/english/sessions/{session_id}")
def english_session_api(request: Request, session_id: int):
    user = _owner_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        return {"ok": True, "session": english.get_session(user, session_id)}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/english/polish")
def english_polish_api(request: Request, body: dict = Body(...)):
    user = _owner_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    text = str(body.get("text") or "").strip()
    if len(text) < 20:
        return {"ok": False, "error": "초안을 조금 더 길게 써주세요 (20자 이상)."}
    try:
        return {"ok": True, **summarize.gemini_polish_script(text),
                "usage": summarize.usage_today()}
    except summarize.SummarizeError as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/english/scripts")
def english_scripts_api(request: Request):
    user = _owner_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        return {"ok": True, "items": english.list_scripts(user)}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/english/scripts")
def english_script_add_api(request: Request, body: dict = Body(...)):
    user = _owner_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    sentences = body.get("sentences") or []
    if not isinstance(sentences, list) or not sentences:
        return {"ok": False, "error": "저장할 문장이 없습니다."}
    try:
        item = english.save_script(user, str(body.get("title") or ""),
                                   str(body.get("source") or ""), sentences)
        return {"ok": True, "item": item}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/english/scripts/{script_id}/delete")
def english_script_delete_api(request: Request, script_id: int):
    user = _owner_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        english.delete_script(user, script_id)
        return {"ok": True}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/english/cards")
def english_cards_api(request: Request, due: str = Query("")):
    user = _owner_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        return {"ok": True, "items": english.list_cards(user, due_only=due == "1")}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/english/cards")
def english_card_add_api(request: Request, body: dict = Body(...)):
    user = _owner_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        item = english.add_card(user, str(body.get("front") or ""),
                                str(body.get("back") or ""),
                                str(body.get("note") or ""))
        return {"ok": True, "item": item}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/english/cards/{card_id}/review")
def english_card_review_api(request: Request, card_id: int, body: dict = Body(...)):
    user = _owner_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        result = english.review_card(user, card_id, bool(body.get("ok")))
        return {"ok": True, **result}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/english/cards/{card_id}/delete")
def english_card_delete_api(request: Request, card_id: int):
    user = _owner_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        english.delete_card(user, card_id)
        return {"ok": True}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


ENGLISH_PAGE_TMPL = """<div class="seg eng-seg" id="eng-tabs">
  <a href="#" data-tab="home" class="on">오늘의 연습</a>
  <a href="#" data-tab="talk">롤플레이</a>
  <a href="#" data-tab="pitch">내 피치</a>
  <a href="#" data-tab="cards">표현 카드</a>
</div>

<div id="pane-home" class="eng-pane">
  <div class="eng-stats">
    <div class="card eng-stat"><div class="n" id="eng-streak">-</div><div class="l">연속 학습일</div></div>
    <div class="card eng-stat"><div class="n" id="eng-week">-</div><div class="l">이번 주 연습</div></div>
  </div>
  <div class="card" id="eng-reco"><div class="meta">오늘의 추천 불러오는 중…</div></div>
  <div class="card"><h3 class="eng-h">최근 연습</h3><div id="eng-recent" class="meta">기록이 없습니다.</div></div>
</div>

<div id="pane-talk" class="eng-pane" hidden>
  <div id="talk-pick">
    <div class="meta">시나리오를 고르면 AI가 역할을 맡아 영어로 먼저 말을 겁니다. 🎤 버튼으로 말하거나 텍스트로 답하세요.</div>
    __SCENARIO_CARDS__
  </div>
  <div id="talk-chat" hidden>
    <div class="card talk-card">
      <div class="row talk-head">
        <b id="talk-title"></b>
        <span class="talk-tools">
          <label class="meta"><input type="checkbox" id="talk-tts" checked> AI 음성 읽기</label>
          <button type="button" id="talk-finish" class="chip chip-save">연습 종료 · 피드백 받기</button>
        </span>
      </div>
      <div id="talk-goals" class="meta"></div>
      <div id="talk-log" class="talk-log"></div>
      <form id="talk-form" class="row">
        <button type="button" id="talk-mic" class="mic-btn" title="누르고 영어로 말하세요">MIC</button>
        <input type="text" id="talk-input" placeholder="영어로 입력 후 Enter (또는 마이크)" autocomplete="off" maxlength="2000">
        <button type="submit" id="talk-send">보내기</button>
      </form>
      <div id="talk-hint" class="meta"></div>
    </div>
  </div>
  <div id="talk-fb" hidden></div>
</div>

<div id="pane-pitch" class="eng-pane" hidden>
  <div class="card">
    <h3 class="eng-h">새 피치 스크립트</h3>
    <div class="meta">한국어(또는 영어 초안)로 쓰면 AI가 말하기 좋은 비즈니스 영어 문장으로 다듬어줍니다.</div>
    <textarea id="pitch-src" rows="5" placeholder="예: 안녕하세요, 저희는 AI 기반 콘텐츠 제작 서비스를 만드는 회사입니다. 주요 고객은..."></textarea>
    <div class="row"><button type="button" id="pitch-polish">영어로 다듬기</button><span id="pitch-status" class="meta"></span></div>
    <div id="pitch-preview" hidden></div>
  </div>
  <div class="card"><h3 class="eng-h">내 스크립트</h3><div id="pitch-list" class="meta">불러오는 중…</div></div>
  <div id="pitch-practice"></div>
</div>

<div id="pane-cards" class="eng-pane" hidden>
  <div class="card"><h3 class="eng-h">오늘의 복습</h3><div id="card-review"><div class="meta">불러오는 중…</div></div></div>
  <div class="card">
    <h3 class="eng-h">카드 추가</h3>
    <div class="row"><input type="text" id="card-front" placeholder="앞면 — 상황·뜻 (예: 가격 문의에 답할 때)" maxlength="300"></div>
    <div class="row"><input type="text" id="card-back" placeholder="뒷면 — 영어 표현 (예: Our pricing starts at $99 a month.)" maxlength="300"></div>
    <div class="row"><input type="text" id="card-note" placeholder="메모 (선택)" maxlength="300"><button type="button" id="card-add">추가</button></div>
  </div>
  <div class="card"><h3 class="eng-h">전체 카드</h3><div id="card-list" class="meta">불러오는 중…</div></div>
</div>

<style>
  .eng-seg { margin-bottom: 14px; }
  .eng-h { margin: 0 0 8px; font-size: 1rem; }
  .eng-pane .card { margin-bottom: 14px; }
  .eng-stats { display: flex; gap: 12px; }
  .eng-stat { flex: 1; text-align: center; }
  .eng-stat .n { font-size: 1.7rem; font-weight: 800; color: var(--accent); }
  .eng-stat .l { color: var(--muted); font-size: 0.82rem; }
  .scn-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(210px, 1fr)); gap: 10px; }
  .scn { text-align: left; background: var(--fill); border: 1px solid transparent; border-radius: 12px;
         padding: 12px 14px; cursor: pointer; color: var(--text); font-weight: 400; }
  .scn:hover { border-color: var(--accent); background: var(--accent-soft); }
  .scn b { display: block; margin-bottom: 4px; }
  .scn span { color: var(--muted); font-size: 0.82rem; }
  .talk-card { display: flex; flex-direction: column; height: calc(100vh - 240px); min-height: 440px; }
  .talk-head { justify-content: space-between; margin-bottom: 6px; }
  .talk-tools { display: inline-flex; align-items: center; gap: 10px; }
  .talk-log { flex: 1; overflow-y: auto; display: flex; flex-direction: column; gap: 12px; padding: 4px 2px; }
  .mic-btn { background: var(--card); color: var(--accent); border: 2px solid var(--accent);
             border-radius: 999px; width: 46px; height: 42px; padding: 0; font-size: 0.7rem; font-weight: 800; }
  .mic-btn.rec { background: var(--red); border-color: var(--red); color: #fff; animation: engpulse 1s infinite; }
  @keyframes engpulse { 50% { opacity: 0.6; } }
  .genie-msg { max-width: 82%; padding: 10px 14px; border-radius: 14px;
               font-size: 0.93rem; white-space: pre-wrap; word-break: break-word; }
  .genie-msg.user { align-self: flex-end; background: var(--accent); color: #fff;
                    border-bottom-right-radius: 4px; }
  .genie-msg.ai { align-self: flex-start; background: var(--fill); color: var(--text);
                  border-bottom-left-radius: 4px; }
  .genie-msg.loading { color: var(--muted); }
  .genie-msg.said-check b { font-weight: 800; }
  .fb-sec { margin: 10px 0; }
  .fb-sec h4 { margin: 0 0 6px; font-size: 0.92rem; }
  .fb-item { background: var(--fill); border-radius: 8px; padding: 9px 12px; margin-bottom: 6px; font-size: 0.88rem; }
  .fb-item .orig { color: var(--red); text-decoration: line-through; }
  .fb-item .fixed { color: var(--green); font-weight: 700; }
  .fb-item .why { color: var(--muted); font-size: 0.82rem; }
  .sent-row { display: flex; align-items: flex-start; gap: 8px; padding: 9px 4px; border-bottom: 1px solid #f4f5f7; }
  .sent-row .txt { flex: 1; }
  .sent-row .en { font-weight: 600; }
  .sent-row .ko { color: var(--muted); font-size: 0.82rem; }
  .sent-row .res { font-size: 0.82rem; margin-top: 3px; }
  .sent-btn { background: var(--accent-soft); color: var(--accent); border: none;
              border-radius: 8px; padding: 5px 9px; font-size: 0.78rem; font-weight: 700; flex-shrink: 0; }
  .sent-btn.rec { background: var(--red); color: #fff; }
  .flash { text-align: center; padding: 18px 10px; }
  .flash .front { font-size: 1.05rem; font-weight: 700; margin-bottom: 12px; }
  .flash .back { font-size: 1.1rem; color: var(--accent); font-weight: 800; margin: 10px 0; }
  .flash .note { color: var(--muted); font-size: 0.85rem; }
  .miss { color: var(--red); font-weight: 800; }
  .hit { color: var(--green); }
  textarea { width: 100%; border: 1px solid transparent; background: var(--fill); border-radius: 10px;
             padding: 10px 12px; font: inherit; margin-bottom: 8px; box-sizing: border-box; }
  .card-row { display: flex; align-items: center; gap: 8px; padding: 7px 2px; border-bottom: 1px solid #f4f5f7; font-size: 0.88rem; }
  .card-row .box-chip { background: var(--accent-soft); color: var(--accent); border-radius: 6px; padding: 2px 7px; font-size: 0.75rem; font-weight: 700; flex-shrink: 0; }
  .card-row .fb { flex: 1; min-width: 0; }
  @media (max-width: 720px) { .talk-card { height: auto; } .talk-log { height: 50vh; } }
</style>
<script>
var SCN = __SCENARIO_JSON__;
(function () {
  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }
  function post(url, body) {
    return fetch(url, { method: "POST", headers: { "Content-Type": "application/json" },
                        body: JSON.stringify(body || {}) }).then(function (r) { return r.json(); });
  }

  // ---------- 음성 (TTS / STT)
  function speak(text) {
    if (!window.speechSynthesis) return;
    speechSynthesis.cancel();
    var u = new SpeechSynthesisUtterance(text);
    u.lang = "en-US";
    u.rate = 0.95;
    var vs = speechSynthesis.getVoices().filter(function (v) { return v.lang.indexOf("en") === 0; });
    if (vs.length) u.voice = vs[0];
    speechSynthesis.speak(u);
  }
  var Rec = window.SpeechRecognition || window.webkitSpeechRecognition;
  function listen(onResult, btn) {
    if (!Rec) { alert("이 브라우저는 음성 인식을 지원하지 않습니다. 크롬을 사용해주세요."); return; }
    var r = new Rec();
    r.lang = "en-US";
    r.interimResults = false;
    r.maxAlternatives = 1;
    btn.classList.add("rec");
    r.onresult = function (e) { onResult(e.results[0][0].transcript); };
    r.onend = function () { btn.classList.remove("rec"); };
    r.onerror = function () { btn.classList.remove("rec"); };
    r.start();
  }

  // ---------- 탭 전환
  var tabs = $("eng-tabs");
  tabs.addEventListener("click", function (e) {
    var a = e.target.closest("a[data-tab]");
    if (!a) return;
    e.preventDefault();
    tabs.querySelectorAll("a").forEach(function (x) { x.classList.toggle("on", x === a); });
    ["home", "talk", "pitch", "cards"].forEach(function (t) {
      $("pane-" + t).hidden = t !== a.dataset.tab;
    });
    if (a.dataset.tab === "home") loadHome();
    if (a.dataset.tab === "pitch") loadScripts();
    if (a.dataset.tab === "cards") loadCards();
  });
  function goTab(name) {
    tabs.querySelector('a[data-tab="' + name + '"]').click();
  }

  // ---------- 홈 (오늘의 연습)
  function loadHome() {
    fetch("/api/english/home").then(function (r) { return r.json(); }).then(function (d) {
      if (!d.ok) { $("eng-reco").innerHTML = '<div class="meta">' + (d.error || "오류") + "</div>"; return; }
      $("eng-streak").textContent = d.streak + "일";
      $("eng-week").textContent = d.week + "회";
      var reco = $("eng-reco");
      reco.innerHTML = "";
      reco.appendChild(el("h3", "eng-h", "오늘의 추천 연습"));
      var b = el("div", "meta", "Level " + d.recommend.level + " · " + d.recommend.desc);
      var title = el("div", "", "");
      var strong = el("b", "", d.recommend.title);
      title.appendChild(strong);
      reco.appendChild(title);
      reco.appendChild(b);
      var btn = el("button", "", "바로 시작");
      btn.type = "button";
      btn.style.marginTop = "8px";
      btn.addEventListener("click", function () { goTab("talk"); startScenario(d.recommend.key); });
      reco.appendChild(btn);
      var rc = $("eng-recent");
      rc.innerHTML = "";
      if (!d.recent.length) { rc.textContent = "아직 연습 기록이 없습니다. 오늘 첫 연습을 시작해보세요!"; return; }
      d.recent.forEach(function (s) {
        var row = el("div", "card-row");
        row.appendChild(el("span", "box-chip", "L" + s.level));
        row.appendChild(el("span", "fb", s.title + " · " + s.date));
        if (s.has_feedback) {
          var v = el("button", "sent-btn", "피드백 보기");
          v.type = "button";
          v.addEventListener("click", function () {
            fetch("/api/english/sessions/" + s.id).then(function (r) { return r.json(); })
              .then(function (d2) {
                if (!d2.ok || !d2.session.feedback) return;
                goTab("talk");
                $("talk-pick").hidden = true;
                $("talk-chat").hidden = true;
                showFeedback(d2.session.feedback);
              });
          });
          row.appendChild(v);
        }
        rc.appendChild(row);
      });
    }).catch(function () {});
  }

  // ---------- 롤플레이
  var sessionId = null;
  var talkLog = $("talk-log");
  function addTalk(text, cls) {
    var div = el("div", "genie-msg " + cls, text);
    talkLog.appendChild(div);
    talkLog.scrollTop = talkLog.scrollHeight;
    return div;
  }
  window.startScenario = startScenario;
  function startScenario(key) {
    var sc = SCN[key];
    if (!sc) return;
    sessionId = null;
    $("talk-pick").hidden = true;
    $("talk-fb").hidden = true;
    $("talk-chat").hidden = false;
    $("talk-title").textContent = "L" + sc.level + " · " + sc.title;
    $("talk-goals").textContent = "이런 표현을 써보세요: " + sc.goals.join("  |  ");
    talkLog.innerHTML = "";
    var wait = addTalk("상대가 말을 준비하고 있어요…", "ai loading");
    post("/api/english/chat", { scenario: key }).then(function (d) {
      if (!d.ok) { wait.textContent = "오류: " + (d.error || "실패"); return; }
      sessionId = d.session_id;
      wait.classList.remove("loading");
      wait.textContent = d.reply;
      if ($("talk-tts").checked) speak(d.reply);
      $("talk-input").focus();
    }).catch(function () { wait.textContent = "네트워크 오류"; });
  }
  document.querySelectorAll(".scn").forEach(function (b) {
    b.addEventListener("click", function () { startScenario(b.dataset.key); });
  });
  $("talk-form").addEventListener("submit", function (e) {
    e.preventDefault();
    sendTalk($("talk-input").value.trim());
  });
  function sendTalk(q) {
    if (!q || !sessionId || $("talk-send").disabled) return;
    $("talk-input").value = "";
    addTalk(q, "user");
    var wait = addTalk("…", "ai loading");
    $("talk-send").disabled = true;
    post("/api/english/chat", { session_id: sessionId, text: q }).then(function (d) {
      $("talk-send").disabled = false;
      if (!d.ok) { wait.textContent = "오류: " + (d.error || "실패"); return; }
      wait.classList.remove("loading");
      wait.textContent = d.reply;
      if ($("talk-tts").checked) speak(d.reply);
      $("talk-input").focus();
    }).catch(function () { $("talk-send").disabled = false; wait.textContent = "네트워크 오류"; });
  }
  $("talk-mic").addEventListener("click", function () {
    listen(function (text) { $("talk-input").value = text; sendTalk(text); }, $("talk-mic"));
  });
  $("talk-finish").addEventListener("click", function () {
    if (!sessionId) return;
    if (window.speechSynthesis) speechSynthesis.cancel();
    $("talk-finish").disabled = true;
    $("talk-hint").textContent = "피드백을 만들고 있어요… (몇 초 걸립니다)";
    post("/api/english/finish", { session_id: sessionId }).then(function (d) {
      $("talk-finish").disabled = false;
      $("talk-hint").textContent = "";
      if (!d.ok) { alert(d.error || "피드백 실패"); return; }
      $("talk-chat").hidden = true;
      showFeedback(d.feedback);
    }).catch(function () { $("talk-finish").disabled = false; $("talk-hint").textContent = ""; });
  });
  function showFeedback(fb) {
    var box = $("talk-fb");
    box.hidden = false;
    box.innerHTML = "";
    var card = el("div", "card");
    card.appendChild(el("h3", "eng-h", "연습 피드백"));
    if (fb.corrections && fb.corrections.length) {
      var sec = el("div", "fb-sec");
      sec.appendChild(el("h4", "", "교정"));
      fb.corrections.forEach(function (c) {
        var it = el("div", "fb-item");
        it.appendChild(el("div", "orig", c.original || ""));
        it.appendChild(el("div", "fixed", c.fixed || ""));
        it.appendChild(el("div", "why", c.why || ""));
        sec.appendChild(it);
      });
      card.appendChild(sec);
    }
    if (fb.expressions && fb.expressions.length) {
      var sec2 = el("div", "fb-sec");
      sec2.appendChild(el("h4", "", "이럴 땐 이렇게 — 바로 쓰는 표현"));
      fb.expressions.forEach(function (x) {
        var it = el("div", "fb-item");
        it.appendChild(el("div", "why", x.ko || ""));
        it.appendChild(el("div", "fixed", x.en || ""));
        var save = el("button", "sent-btn", "카드로 저장");
        save.type = "button";
        save.style.marginTop = "5px";
        save.addEventListener("click", function () {
          post("/api/english/cards", { front: x.ko || "", back: x.en || "" })
            .then(function (d) {
              if (d.ok) { save.textContent = "저장됨 ✓"; save.disabled = true; }
              else alert(d.error || "저장 실패");
            });
        });
        it.appendChild(save);
        sec2.appendChild(it);
      });
      card.appendChild(sec2);
    }
    if (fb.good && fb.good.length) {
      var sec3 = el("div", "fb-sec");
      sec3.appendChild(el("h4", "", "잘한 점"));
      fb.good.forEach(function (g) { sec3.appendChild(el("div", "fb-item", "👍 " + g)); });
      card.appendChild(sec3);
    }
    var again = el("button", "", "다른 연습 하기");
    again.type = "button";
    again.addEventListener("click", function () {
      box.hidden = true;
      $("talk-pick").hidden = false;
    });
    card.appendChild(again);
    box.appendChild(card);
    box.scrollIntoView({ behavior: "smooth" });
  }

  // ---------- 내 피치
  var pendingScript = null;
  $("pitch-polish").addEventListener("click", function () {
    var text = $("pitch-src").value.trim();
    $("pitch-status").textContent = "다듬는 중… (몇 초 걸립니다)";
    $("pitch-polish").disabled = true;
    post("/api/english/polish", { text: text }).then(function (d) {
      $("pitch-polish").disabled = false;
      $("pitch-status").textContent = "";
      if (!d.ok) { alert(d.error || "실패"); return; }
      pendingScript = { title: d.title, source: text, sentences: d.sentences };
      var pv = $("pitch-preview");
      pv.hidden = false;
      pv.innerHTML = "";
      pv.appendChild(el("h4", "eng-h", "미리보기 — " + (d.title || "새 스크립트")));
      d.sentences.forEach(function (s) {
        var row = el("div", "sent-row");
        var t = el("div", "txt");
        t.appendChild(el("div", "en", s.en));
        t.appendChild(el("div", "ko", s.ko));
        row.appendChild(t);
        pv.appendChild(row);
      });
      var save = el("button", "", "저장하고 연습하기");
      save.type = "button";
      save.style.marginTop = "10px";
      save.addEventListener("click", function () {
        post("/api/english/scripts", pendingScript).then(function (d2) {
          if (!d2.ok) { alert(d2.error || "저장 실패"); return; }
          pv.hidden = true;
          $("pitch-src").value = "";
          loadScripts();
          openScript(d2.item);
        });
      });
      pv.appendChild(save);
    }).catch(function () { $("pitch-polish").disabled = false; $("pitch-status").textContent = "네트워크 오류"; });
  });

  function loadScripts() {
    fetch("/api/english/scripts").then(function (r) { return r.json(); }).then(function (d) {
      var list = $("pitch-list");
      list.innerHTML = "";
      if (!d.ok) { list.textContent = d.error || "오류"; return; }
      if (!d.items.length) { list.textContent = "저장된 스크립트가 없습니다."; return; }
      d.items.forEach(function (s) {
        var row = el("div", "card-row");
        var open = el("a", "fb", "");
        open.href = "#";
        open.textContent = s.title + " (" + (s.sentences || []).length + "문장)";
        open.addEventListener("click", function (e) { e.preventDefault(); openScript(s); });
        row.appendChild(open);
        var d1 = el("button", "link-btn", "삭제");
        d1.type = "button";
        d1.addEventListener("click", function () {
          if (!confirm('"' + s.title + '" 스크립트를 삭제할까요?')) return;
          post("/api/english/scripts/" + s.id + "/delete").then(function () {
            $("pitch-practice").innerHTML = "";
            loadScripts();
          });
        });
        row.appendChild(d1);
        list.appendChild(row);
      });
    }).catch(function () {});
  }

  function norm(s) {
    return s.toLowerCase().replace(/[^a-z0-9' ]+/g, " ").split(/\\s+/).filter(Boolean);
  }
  function compare(target, said) {
    var a = norm(target), b = norm(said);
    var hit = {};
    var used = {};
    a.forEach(function (w, i) {
      for (var j = 0; j < b.length; j++) {
        if (!used[j] && b[j] === w) { used[j] = true; hit[i] = true; break; }
      }
    });
    var n = Object.keys(hit).length;
    var pct = a.length ? Math.round(100 * n / a.length) : 0;
    var html = a.map(function (w, i) {
      return '<span class="' + (hit[i] ? "hit" : "miss") + '">' + w + "</span>";
    }).join(" ");
    return { pct: pct, html: html };
  }

  function openScript(s) {
    var box = $("pitch-practice");
    box.innerHTML = "";
    var card = el("div", "card");
    card.appendChild(el("h3", "eng-h", "연습 — " + s.title));
    card.appendChild(el("div", "meta", "듣기로 원어민 발음을 듣고, 말하기로 따라 말해보세요. 초록=말한 단어, 빨강=빠뜨린 단어"));
    (s.sentences || []).forEach(function (sent) {
      var row = el("div", "sent-row");
      var t = el("div", "txt");
      t.appendChild(el("div", "en", sent.en));
      t.appendChild(el("div", "ko", sent.ko || ""));
      var res = el("div", "res");
      t.appendChild(res);
      var play = el("button", "sent-btn", "듣기");
      play.type = "button";
      play.addEventListener("click", function () { speak(sent.en); });
      var say = el("button", "sent-btn", "말하기");
      say.type = "button";
      say.addEventListener("click", function () {
        listen(function (text) {
          var c = compare(sent.en, text);
          res.innerHTML = "일치율 <b>" + c.pct + "%</b> · " + c.html +
            '<br><span class="meta">내 발화: ' + text + "</span>";
        }, say);
      });
      row.appendChild(play);
      row.appendChild(say);
      row.appendChild(t);
      card.appendChild(row);
    });
    box.appendChild(card);
    card.scrollIntoView({ behavior: "smooth" });
  }

  // ---------- 표현 카드
  var dueQueue = [];
  function loadCards() {
    fetch("/api/english/cards?due=1").then(function (r) { return r.json(); }).then(function (d) {
      if (!d.ok) { $("card-review").innerHTML = '<div class="meta">' + (d.error || "오류") + "</div>"; return; }
      dueQueue = d.items;
      nextCard();
    }).catch(function () {});
    fetch("/api/english/cards").then(function (r) { return r.json(); }).then(function (d) {
      var list = $("card-list");
      list.innerHTML = "";
      if (!d.ok) { list.textContent = d.error || "오류"; return; }
      if (!d.items.length) { list.textContent = "카드가 없습니다. 롤플레이 피드백에서 저장하거나 직접 추가해보세요."; return; }
      d.items.forEach(function (c) {
        var row = el("div", "card-row");
        row.appendChild(el("span", "box-chip", "상자" + c.box));
        row.appendChild(el("span", "fb", c.front + " → " + c.back));
        var d1 = el("button", "link-btn", "삭제");
        d1.type = "button";
        d1.addEventListener("click", function () {
          post("/api/english/cards/" + c.id + "/delete").then(loadCards);
        });
        row.appendChild(d1);
        list.appendChild(row);
      });
    }).catch(function () {});
  }
  function nextCard() {
    var box = $("card-review");
    box.innerHTML = "";
    if (!dueQueue.length) {
      box.innerHTML = '<div class="meta">오늘 복습할 카드를 모두 끝냈어요! 🎉</div>';
      return;
    }
    var c = dueQueue[0];
    var f = el("div", "flash");
    f.appendChild(el("div", "meta", "남은 카드 " + dueQueue.length + "장 · 상자" + c.box));
    f.appendChild(el("div", "front", c.front));
    var reveal = el("button", "", "정답 보기");
    reveal.type = "button";
    reveal.addEventListener("click", function () {
      reveal.remove();
      f.appendChild(el("div", "back", c.back));
      if (c.note) f.appendChild(el("div", "note", c.note));
      var play = el("button", "sent-btn", "듣기");
      play.type = "button";
      play.addEventListener("click", function () { speak(c.back); });
      f.appendChild(play);
      var btns = el("div", "row");
      btns.style.justifyContent = "center";
      btns.style.marginTop = "12px";
      var again = el("button", "", "다시 (오늘 또)");
      again.type = "button";
      again.style.background = "var(--red)";
      var good = el("button", "", "알겠음");
      good.type = "button";
      [[again, false], [good, true]].forEach(function (pair) {
        pair[0].addEventListener("click", function () {
          post("/api/english/cards/" + c.id + "/review", { ok: pair[1] }).then(function () {
            dueQueue.shift();
            if (!pair[1]) dueQueue.push(c);
            nextCard();
          });
        });
        btns.appendChild(pair[0]);
      });
      f.appendChild(btns);
    });
    f.appendChild(reveal);
    box.appendChild(f);
  }
  $("card-add").addEventListener("click", function () {
    post("/api/english/cards", {
      front: $("card-front").value, back: $("card-back").value, note: $("card-note").value,
    }).then(function (d) {
      if (!d.ok) { alert(d.error || "추가 실패"); return; }
      $("card-front").value = $("card-back").value = $("card-note").value = "";
      loadCards();
    });
  });

  loadHome();
  if (window.speechSynthesis) speechSynthesis.getVoices();  // 보이스 목록 예열
})();
</script>"""


def _english_page() -> str:
    groups = []
    for lv, name in english.LEVELS.items():
        cards = "".join(
            f'<button type="button" class="scn" data-key="{key}">'
            f'<b>{esc(sc["title"])}</b><span>{esc(sc["desc"])}</span></button>'
            for key, sc in english.SCENARIOS.items() if sc["level"] == lv
        )
        groups.append(
            f'<div class="card"><h3 class="eng-h">Level {lv} · {name}</h3>'
            f'<div class="scn-grid">{cards}</div></div>'
        )
    scn_json = json.dumps(
        {k: {"title": v["title"], "level": v["level"], "desc": v["desc"],
             "goals": v["goals"]} for k, v in english.SCENARIOS.items()},
        ensure_ascii=False)
    return (ENGLISH_PAGE_TMPL
            .replace("__SCENARIO_CARDS__", "".join(groups))
            .replace("__SCENARIO_JSON__", scn_json))


@app.get("/english", response_class=HTMLResponse)
def english_page(request: Request):
    redirect = gate(request)
    if redirect:
        return redirect
    user = user_of(request)
    if not auth.is_owner(user):
        return RedirectResponse("/bid", status_code=302)
    return layout("스피킹 연습", icon("mic", 20) + " 스피킹", "/english",
                  _english_page(), user=user, admin=auth.is_admin(user))


@app.get("/api/genie/usage")
def genie_usage(request: Request):
    if not _owner_user(request):
        return {"ok": False, "error": "권한이 없습니다."}
    return {"ok": True, "usage": summarize.usage_today()}


@app.get("/pdf", response_class=HTMLResponse)
def pdf_page(request: Request):
    redirect = gate(request)
    if redirect:
        return redirect
    user = user_of(request)
    if not auth.is_admin(user):
        return RedirectResponse("/bid", status_code=302)
    return layout("PDF 도구", icon("download", 20) + " PDF 도구", "/pdf",
                  PDF_PAGE, user=user, admin=True)


# ------------------------------------------------- 이미지 도구 (AI 업스케일·변환)

IMAGE_PAGE = """<div class="img-studio">
  <div class="img-main">
    <div id="img-drop">
      <p style="margin:0 0 6px;font-weight:800;font-size:1.05rem">이미지를 여기로 끌어다 놓으세요</p>
      <p class="meta" style="margin:0">또는 클릭해서 선택 (JPG·PNG·WebP) · 파일은 서버로 전송되지 않습니다</p>
    </div>
    <div id="img-view" hidden>
      <div class="img-box"><span class="img-tag">원본</span><img id="img-orig"></div>
      <div class="img-box" id="img-result-box" hidden>
        <span class="img-tag" id="img-result-tag">결과</span><img id="img-result">
      </div>
    </div>
  </div>
  <aside class="img-panel">
    <input type="file" id="img-file" accept="image/png,image/jpeg,image/webp" style="display:none">
    <button type="button" id="img-pick" style="width:100%">이미지 선택</button>
    <div id="img-info" class="meta" style="margin:0"></div>
    <div id="img-tools" hidden>
      <div class="panel-h">AI 업스케일 (선명하게 확대)</div>
      <select id="up-scale" class="tool-sel">
        <option value="2">2배 확대</option>
        <option value="4">4배 확대</option>
      </select>
      <button type="button" id="up-run" class="tool-btn tool-primary">업스케일 실행</button>
      <p class="meta" style="margin:2px 0 0">첫 사용 시 AI 모델(약 1MB)을 한 번 내려받습니다.
      큰 이미지는 수십 초 걸릴 수 있어요 — 탭을 닫지 마세요.</p>
      <div class="panel-h">변환 · 용량 줄이기</div>
      <select id="cv-format" class="tool-sel">
        <option value="image/jpeg">JPG로 변환</option>
        <option value="image/webp">WebP로 변환 (용량 최소)</option>
        <option value="image/png">PNG로 변환</option>
      </select>
      <label class="meta" style="margin:0">품질 <span id="cv-qv">85</span>%
        <input type="range" id="cv-q" min="40" max="98" value="85" style="width:100%;padding:0;background:none;border:none">
      </label>
      <input type="number" id="cv-max" class="tool-sel" placeholder="최대 크기 px (선택, 예: 1920)" min="100">
      <button type="button" id="cv-run" class="tool-btn">변환하기</button>
    </div>
    <div id="img-status"></div>
    <div id="img-out"></div>
  </aside>
</div>
<style>
  .img-studio { display: flex; gap: 16px; align-items: flex-start; }
  .img-main { flex: 1; min-width: 0; }
  .img-panel { width: 252px; flex-shrink: 0; background: var(--card);
               border-radius: var(--r-lg); box-shadow: var(--shadow); padding: 16px;
               position: sticky; top: 16px; display: flex; flex-direction: column; gap: 8px; }
  #img-drop { border: 2px dashed var(--line); border-radius: var(--r-lg);
              padding: 84px 20px; text-align: center; cursor: pointer;
              background: var(--card); transition: border-color 0.12s, background 0.12s; }
  #img-drop:hover { border-color: var(--accent); }
  #img-drop[hidden] { display: none; }
  body.dragging #img-drop { display: block !important; border-color: var(--accent);
                            background: var(--accent-soft); margin-bottom: 14px; }
  #img-view { display: flex; flex-direction: column; gap: 14px; }
  #img-view[hidden] { display: none; }
  .img-box { background: var(--card); border-radius: var(--r-lg); box-shadow: var(--shadow);
             padding: 12px; position: relative; overflow: auto; }
  .img-box img { max-width: 100%; display: block; border-radius: 8px; }
  .img-tag { position: absolute; top: 20px; left: 20px; background: rgba(25,31,40,0.65);
             color: #fff; font-size: 0.72rem; font-weight: 700; border-radius: 6px;
             padding: 2px 8px; z-index: 2; }
  @media (max-width: 900px) {
    .img-studio { flex-direction: column-reverse; }
    .img-panel { width: auto; position: static; }
  }
</style>
<script src="https://cdn.jsdelivr.net/npm/@tensorflow/tfjs@4.22.0/dist/tf.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/upscaler@1.0.0/dist/browser/umd/upscaler.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/@upscalerjs/esrgan-slim@1.0.0/dist/umd/models/esrgan-slim/src/x2/index.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/@upscalerjs/esrgan-slim@1.0.0/dist/umd/models/esrgan-slim/src/x4/index.min.js"></script>
<script>
(function () {
  var current = null;  // { file, img(HTMLImage), name }
  var busy = false;

  function $(id) { return document.getElementById(id); }
  function mb(n) {
    return n >= 1048576 ? (n / 1048576).toFixed(2) + " MB" : Math.round(n / 1024) + " KB";
  }
  function setStatus(msg, isError) {
    $("img-status").innerHTML = msg
      ? '<p class="' + (isError ? "error" : "meta") + '" style="margin:6px 0 0">' + msg + "</p>" : "";
  }
  function showOut(blobOrUrl, filename, label) {
    var url = typeof blobOrUrl === "string" ? blobOrUrl : URL.createObjectURL(blobOrUrl);
    $("img-out").innerHTML = '<div class="ai-sum" style="margin-top:8px;padding:10px 12px">'
      + "<div>" + label + "</div>"
      + '<a class="btn-outline dl" style="display:inline-block;margin-top:8px;padding:7px 16px">내려받기</a></div>';
    var a = $("img-out").querySelector("a.dl");
    a.href = url;
    a.download = filename;
    var r = $("img-result");
    r.src = url;
    $("img-result-box").hidden = false;
  }

  function loadFile(file) {
    if (!file) return;
    if (!/^image\\/(png|jpeg|webp)$/.test(file.type)) {
      setStatus("JPG·PNG·WebP 이미지만 지원합니다.", true);
      return;
    }
    var img = new Image();
    img.onload = function () {
      current = { file: file, img: img, name: file.name.replace(/\\.[a-z]+$/i, "") };
      $("img-orig").src = img.src;
      $("img-drop").hidden = true;
      $("img-view").hidden = false;
      $("img-tools").hidden = false;
      $("img-result-box").hidden = true;
      $("img-out").innerHTML = "";
      setStatus("");
      $("img-info").textContent = file.name + " · " + img.naturalWidth + "×"
        + img.naturalHeight + " · " + mb(file.size);
    };
    img.onerror = function () { setStatus("이미지를 읽지 못했습니다.", true); };
    img.src = URL.createObjectURL(file);
  }

  $("img-pick").addEventListener("click", function () { $("img-file").click(); });
  $("img-drop").addEventListener("click", function () { $("img-file").click(); });
  $("img-file").addEventListener("change", function () {
    loadFile(this.files && this.files[0]);
    this.value = "";
  });

  function hasFiles(e) {
    return e.dataTransfer
      && Array.prototype.indexOf.call(e.dataTransfer.types, "Files") !== -1;
  }
  var dragDepth = 0;
  document.addEventListener("dragenter", function (e) {
    if (!hasFiles(e)) return;
    dragDepth++;
    document.body.classList.add("dragging");
  });
  document.addEventListener("dragleave", function (e) {
    if (!hasFiles(e)) return;
    dragDepth--;
    if (dragDepth <= 0) { dragDepth = 0; document.body.classList.remove("dragging"); }
  });
  document.addEventListener("dragover", function (e) { if (hasFiles(e)) e.preventDefault(); });
  document.addEventListener("drop", function (e) {
    if (!hasFiles(e)) return;
    e.preventDefault();
    dragDepth = 0;
    document.body.classList.remove("dragging");
    loadFile(e.dataTransfer.files && e.dataTransfer.files[0]);
  });

  // ---------- AI 업스케일
  var upscalers = {};
  $("up-run").addEventListener("click", function () {
    if (!current || busy) return;
    if (!window.Upscaler || !window.tf) {
      setStatus("AI 엔진을 불러오지 못했습니다. 새로고침 후 다시 시도해주세요.", true);
      return;
    }
    var scale = $("up-scale").value;
    var model = scale === "4" ? window.ESRGANSlim4x : window.ESRGANSlim2x;
    busy = true;
    $("up-run").disabled = true;
    setStatus("AI 모델 준비 중…");
    var start = Date.now();
    try {
      if (!upscalers[scale]) upscalers[scale] = new Upscaler({ model: model });
      upscalers[scale].upscale(current.img, {
        patchSize: 64,
        padding: 2,
        progress: function (p) {
          setStatus("업스케일 중… " + Math.round(p * 100) + "% · "
            + Math.round((Date.now() - start) / 1000) + "초");
        },
      }).then(function (src) {
        busy = false;
        $("up-run").disabled = false;
        setStatus("");
        $("img-result-tag").textContent = scale + "배 업스케일";
        showOut(src, current.name + "_x" + scale + ".png",
          "<b>" + (current.img.naturalWidth * scale) + "×"
          + (current.img.naturalHeight * scale) + "</b> 업스케일 완료 ("
          + Math.round((Date.now() - start) / 1000) + "초)");
      }).catch(function (err) {
        busy = false;
        $("up-run").disabled = false;
        setStatus("업스케일 실패: " + err, true);
      });
    } catch (err) {
      busy = false;
      $("up-run").disabled = false;
      setStatus("업스케일 실패: " + err, true);
    }
  });

  // ---------- 변환·용량 줄이기
  $("cv-q").addEventListener("input", function () { $("cv-qv").textContent = this.value; });
  $("cv-run").addEventListener("click", function () {
    if (!current || busy) return;
    var format = $("cv-format").value;
    var q = (+$("cv-q").value) / 100;
    var maxPx = parseInt($("cv-max").value, 10) || 0;
    var img = current.img;
    var w = img.naturalWidth, h = img.naturalHeight;
    if (maxPx && Math.max(w, h) > maxPx) {
      var ratio = maxPx / Math.max(w, h);
      w = Math.round(w * ratio);
      h = Math.round(h * ratio);
    }
    var canvas = document.createElement("canvas");
    canvas.width = w;
    canvas.height = h;
    var ctx = canvas.getContext("2d");
    if (format === "image/jpeg") {  // JPG는 투명 배경이 검게 되므로 흰색으로
      ctx.fillStyle = "#fff";
      ctx.fillRect(0, 0, w, h);
    }
    ctx.drawImage(img, 0, 0, w, h);
    canvas.toBlob(function (blob) {
      if (!blob) { setStatus("변환 실패", true); return; }
      var ext = { "image/jpeg": "jpg", "image/webp": "webp", "image/png": "png" }[format];
      var saved = 100 * (1 - blob.size / current.file.size);
      $("img-result-tag").textContent = ext.toUpperCase() + " 변환";
      showOut(blob, current.name + "." + ext,
        "<b>" + mb(current.file.size) + "</b> → <b>" + mb(blob.size) + "</b>"
        + (saved > 0 ? " (" + saved.toFixed(0) + "% 절감)" : "")
        + "<br>" + w + "×" + h);
      setStatus("");
    }, format, q);
  });
})();
</script>"""


@app.get("/image", response_class=HTMLResponse)
def image_page(request: Request):
    redirect = gate(request)
    if redirect:
        return redirect
    user = user_of(request)
    if not auth.is_admin(user):
        return RedirectResponse("/bid", status_code=302)
    return layout("이미지 도구", icon("image", 20) + " 이미지 도구", "/image",
                  IMAGE_PAGE, user=user, admin=True)


# ------------------------------------------------- 회의록 (녹음 → 자동 회의록)

MEETING_PAGE = """<div id="mt-setup">
  <p class="meta">모드를 선택하면 바로 녹음이 시작됩니다. 녹음 중에는 이 브라우저 탭을 닫지 마세요 —
  소리는 10분 단위로 잘라 자동 전사되고, 종료하면 회의록이 만들어집니다. (크롬 권장)</p>
  <div class="mt-modes">
    <button type="button" class="mt-mode" data-mode="offline">
      <b>오프라인 회의</b>
      <span>노트북 마이크로 녹음합니다. 노트북을 테이블 가운데에 두세요.</span>
    </button>
    <button type="button" class="mt-mode" data-mode="online">
      <b>온라인 회의</b>
      <span>회의 소리 + 내 마이크를 함께 녹음합니다.<br>
      · 구글밋·줌 웹: 공유 창에서 그 <b>탭</b> 선택 + "탭 오디오 공유" 체크<br>
      · 줌·팀즈 앱: <b>전체 화면</b> 선택 + "시스템 오디오도 공유" 체크</span>
    </button>
  </div>
</div>
<div class="card" id="mt-rec" hidden>
  <div class="row" style="justify-content:space-between">
    <span style="display:inline-flex;align-items:center;gap:12px">
      <span class="mt-dot"></span><b id="mt-time" style="font-variant-numeric:tabular-nums">00:00</b>
      <span id="mt-level-wrap"><span id="mt-level"></span></span>
    </span>
    <span style="display:inline-flex;gap:8px">
      <button type="button" id="mt-pause" class="chip chip-save">일시정지</button>
      <button type="button" id="mt-stop">종료하고 회의록 만들기</button>
    </span>
  </div>
  <div id="mt-progress" class="meta" style="margin:8px 0 0"></div>
</div>
<div id="mt-status"></div>
<div id="mt-result"></div>
<div class="card"><h3 class="eng-h">지난 회의록</h3><div id="mt-list" class="meta">불러오는 중…</div></div>
<style>
  .mt-modes { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-top: 12px; }
  .mt-mode { text-align: left; background: var(--card); border: 2px solid var(--line);
             border-radius: var(--r-lg); padding: 18px; cursor: pointer; color: var(--text);
             font-weight: 400; box-shadow: var(--shadow); }
  .mt-mode:hover { border-color: var(--accent); background: #f7faff; }
  .mt-mode > b { display: block; font-size: 1.02rem; margin-bottom: 6px; }
  .mt-mode span { color: var(--muted); font-size: 0.84rem; line-height: 1.6; }
  .mt-mode span b { color: var(--sub); }
  .mt-dot { width: 10px; height: 10px; border-radius: 50%; background: var(--red);
            animation: mtblink 1.2s infinite; }
  #mt-rec.paused .mt-dot { animation: none; background: var(--muted); }
  @keyframes mtblink { 50% { opacity: 0.3; } }
  #mt-level-wrap { display: inline-block; width: 90px; height: 8px; background: var(--fill);
                   border-radius: 4px; overflow: hidden; }
  #mt-level { display: block; height: 8px; width: 0; background: var(--green);
              transition: width 0.1s linear; }
  .mt-sec h4 { margin: 14px 0 6px; font-size: 0.92rem; }
  .mt-sec li { margin-bottom: 4px; font-size: 0.9rem; }
  .mt-row { display: flex; align-items: center; gap: 8px; padding: 8px 2px;
            border-bottom: 1px solid #f4f5f7; font-size: 0.9rem; }
  .mt-row:last-child { border-bottom: none; }
  .mt-row .t { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis;
               white-space: nowrap; cursor: pointer; color: var(--text); font-weight: 600; }
  .mt-row .t:hover { color: var(--accent); }
  .mt-badge { background: var(--fill); color: var(--sub); border-radius: 6px;
              padding: 2px 8px; font-size: 0.72rem; font-weight: 700; flex-shrink: 0; }
  @media (max-width: 720px) { .mt-modes { grid-template-columns: 1fr; } }
</style>
<script>
(function () {
  var CHUNK_SECONDS = 600;  // 10분 단위 전사
  var meetingId = null;
  var recording = false, paused = false;
  var recorder = null, mixedStream = null, rawStreams = [];
  var audioCtx = null, analyser = null;
  var elapsed = 0, partSeconds = 0, tickTimer = null;
  var uploadChain = Promise.resolve();
  var partsTotal = 0, partsDone = 0, partsFail = 0;
  var audioParts = [];

  function $(id) { return document.getElementById(id); }
  function setStatus(msg, isError) {
    $("mt-status").innerHTML = msg
      ? '<p class="' + (isError ? "error" : "meta") + '">' + msg + "</p>" : "";
  }
  function fmt(s) {
    var m = Math.floor(s / 60), sec = s % 60;
    var h = Math.floor(m / 60); m = m % 60;
    function p(n) { return (n < 10 ? "0" : "") + n; }
    return (h ? h + ":" : "") + p(m) + ":" + p(sec);
  }
  function progress() {
    var parts = [];
    if (partsTotal) parts.push(partsDone + "/" + partsTotal + " 조각 전사 완료");
    if (partsFail) parts.push(partsFail + "개 실패");
    $("mt-progress").textContent = parts.join(" · ");
  }

  function startMeeting(mode) {
    setStatus("");
    $("mt-result").innerHTML = "";
    var mic;
    navigator.mediaDevices.getUserMedia({ audio: true }).then(function (m) {
      mic = m;
      if (mode === "offline") return null;
      return navigator.mediaDevices.getDisplayMedia({ video: true, audio: true });
    }).then(function (disp) {
      if (mode === "online") {
        if (!disp.getAudioTracks().length) {
          disp.getTracks().forEach(function (t) { t.stop(); });
          mic.getTracks().forEach(function (t) { t.stop(); });
          throw new Error("소리 공유가 꺼져 있습니다. 공유 창에서 '탭 오디오 공유' 또는 '시스템 오디오도 공유'를 체크해주세요.");
        }
        rawStreams = [mic, disp];
      } else {
        rawStreams = [mic];
      }
      audioCtx = new (window.AudioContext || window.webkitAudioContext)();
      var dest = audioCtx.createMediaStreamDestination();
      analyser = audioCtx.createAnalyser();
      analyser.fftSize = 256;
      rawStreams.forEach(function (s) {
        if (!s.getAudioTracks().length) return;
        var src = audioCtx.createMediaStreamSource(new MediaStream(s.getAudioTracks()));
        src.connect(dest);
        src.connect(analyser);
      });
      mixedStream = dest.stream;
      return fetch("/api/meetings/start", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode: mode }),
      }).then(function (r) { return r.json(); });
    }).then(function (d) {
      if (!d) return;
      if (!d.ok) throw new Error(d.error || "시작 실패");
      meetingId = d.meeting.id;
      recording = true;
      paused = false;
      elapsed = 0;
      partSeconds = 0;
      partsTotal = partsDone = partsFail = 0;
      audioParts = [];
      uploadChain = Promise.resolve();
      $("mt-setup").hidden = true;
      $("mt-rec").hidden = false;
      $("mt-rec").classList.remove("paused");
      startRecorder();
      tickTimer = setInterval(tick, 1000);
      levelLoop();
      progress();
    }).catch(function (err) {
      setStatus(String(err.message || err), true);
      cleanupStreams();
    });
  }

  function startRecorder() {
    recorder = new MediaRecorder(mixedStream,
      { mimeType: "audio/webm;codecs=opus", audioBitsPerSecond: 32000 });
    var blobs = [];
    recorder.ondataavailable = function (e) { if (e.data && e.data.size) blobs.push(e.data); };
    recorder.onstop = function () {
      var blob = new Blob(blobs, { type: "audio/webm" });
      if (blob.size > 4000) {
        audioParts.push(blob);
        queueUpload(blob);
      }
      if (recording) startRecorder();  // 다음 10분 조각
    };
    recorder.start();
  }

  function queueUpload(blob) {
    partsTotal++;
    progress();
    uploadChain = uploadChain.then(function () {
      return fetch("/api/meetings/" + meetingId + "/chunk", {
        method: "POST", headers: { "Content-Type": "audio/webm" }, body: blob,
      }).then(function (r) { return r.json(); }).then(function (d) {
        if (d.ok) partsDone++; else partsFail++;
        progress();
      }).catch(function () { partsFail++; progress(); });
    });
  }

  function tick() {
    if (paused) return;
    elapsed++;
    partSeconds++;
    $("mt-time").textContent = fmt(elapsed);
    if (partSeconds >= CHUNK_SECONDS && recorder && recorder.state === "recording") {
      partSeconds = 0;
      recorder.stop();  // onstop에서 업로드 + 다음 조각 시작
    }
  }

  function levelLoop() {
    if (!recording || !analyser) return;
    var buf = new Uint8Array(analyser.frequencyBinCount);
    analyser.getByteFrequencyData(buf);
    var sum = 0;
    for (var i = 0; i < buf.length; i++) sum += buf[i];
    $("mt-level").style.width = Math.min(100, (sum / buf.length) * 1.6) + "%";
    requestAnimationFrame(levelLoop);
  }

  function cleanupStreams() {
    rawStreams.forEach(function (s) { s.getTracks().forEach(function (t) { t.stop(); }); });
    rawStreams = [];
    if (audioCtx) { audioCtx.close().catch(function () {}); audioCtx = null; }
  }

  $("mt-pause") && $("mt-pause").addEventListener("click", function () {
    if (!recorder) return;
    if (paused) {
      recorder.resume();
      paused = false;
      $("mt-pause").textContent = "일시정지";
      $("mt-rec").classList.remove("paused");
    } else {
      recorder.pause();
      paused = true;
      $("mt-pause").textContent = "다시 시작";
      $("mt-rec").classList.add("paused");
    }
  });

  $("mt-stop").addEventListener("click", function () {
    if (!recording) return;
    recording = false;
    clearInterval(tickTimer);
    $("mt-stop").disabled = true;
    if (recorder && recorder.state !== "inactive") recorder.stop();
    cleanupStreams();
    setStatus("남은 조각을 전사하고 회의록을 만드는 중… (조각당 30초~1분)");
    // 마지막 onstop 업로드가 체인에 붙을 시간을 준 뒤 대기
    setTimeout(function () {
      uploadChain.then(function () {
        return fetch("/api/meetings/" + meetingId + "/finish", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ duration_sec: elapsed }),
        }).then(function (r) { return r.json(); });
      }).then(function (d) {
        $("mt-stop").disabled = false;
        $("mt-rec").hidden = true;
        $("mt-setup").hidden = false;
        if (!d.ok) { setStatus("회의록 생성 실패: " + (d.error || "") + " — 목록에서 다시 시도할 수 있습니다.", true); loadList(); return; }
        setStatus("");
        renderMinutes(d.minutes, d.transcript, elapsed, audioParts);
        loadList();
      });
    }, 800);
  });

  window.addEventListener("beforeunload", function (e) {
    if (recording) { e.preventDefault(); e.returnValue = ""; }
  });

  document.querySelectorAll(".mt-mode").forEach(function (b) {
    b.addEventListener("click", function () { startMeeting(b.dataset.mode); });
  });

  // ---------- 회의록 렌더/다운로드
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }
  function minutesMd(m, transcript, dur) {
    var L = [];
    L.push("# " + (m.title || "회의록"));
    if (dur) L.push("녹음 시간: " + fmt(dur));
    if (m.attendees && m.attendees.length) L.push("참석: " + m.attendees.join(", "));
    function sec(title, items) {
      if (!items || !items.length) return;
      L.push("", "## " + title);
      items.forEach(function (s) { L.push("- " + s); });
    }
    sec("주요 논의", m.summary);
    sec("결정 사항", m.decisions);
    if (m.action_items && m.action_items.length) {
      L.push("", "## 액션 아이템");
      m.action_items.forEach(function (a) {
        L.push("- [ ] " + a.task + (a.owner ? " (담당: " + a.owner + ")" : "")
          + (a.due ? " (기한: " + a.due + ")" : ""));
      });
    }
    if (transcript) L.push("", "## 전체 스크립트", "", transcript);
    return L.join("\\n");
  }
  function renderMinutes(m, transcript, dur, parts) {
    var box = $("mt-result");
    box.innerHTML = "";
    var card = el("div", "card");
    card.appendChild(el("h3", "eng-h", m.title || "회의록"));
    if (m.attendees && m.attendees.length) {
      card.appendChild(el("div", "meta", "참석: " + m.attendees.join(", ")
        + (dur ? " · 녹음 " + fmt(dur) : "")));
    }
    function listSec(title, items, checkbox) {
      if (!items || !items.length) return;
      var sec = el("div", "mt-sec");
      sec.appendChild(el("h4", "", title));
      var ul = el("ul", "");
      ul.style.margin = "0";
      ul.style.paddingLeft = "20px";
      items.forEach(function (s) { ul.appendChild(el("li", "", s)); });
      sec.appendChild(ul);
      card.appendChild(sec);
    }
    listSec("주요 논의", m.summary);
    listSec("결정 사항", m.decisions);
    if (m.action_items && m.action_items.length) {
      listSec("액션 아이템", m.action_items.map(function (a) {
        return a.task + (a.owner ? " — " + a.owner : "") + (a.due ? " (" + a.due + ")" : "");
      }));
    }
    if (transcript) {
      var det = document.createElement("details");
      det.style.marginTop = "12px";
      var sm = document.createElement("summary");
      sm.textContent = "전체 스크립트 보기";
      sm.style.cursor = "pointer";
      sm.className = "meta";
      det.appendChild(sm);
      var pre = el("div", "", transcript);
      pre.style.whiteSpace = "pre-wrap";
      pre.style.fontSize = "0.85rem";
      pre.style.marginTop = "8px";
      det.appendChild(pre);
      card.appendChild(det);
    }
    var btns = el("div", "row");
    btns.style.marginTop = "14px";
    var dl = el("button", "chip chip-save", "회의록 .md 내려받기");
    dl.type = "button";
    dl.addEventListener("click", function () {
      var blob = new Blob([minutesMd(m, transcript, dur)], { type: "text/markdown" });
      var a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = (m.title || "회의록") + ".md";
      a.click();
    });
    btns.appendChild(dl);
    (parts || []).forEach(function (blob, i) {
      var ab = el("button", "chip chip-save",
        "녹음 파일 " + (parts.length > 1 ? (i + 1) + " " : "") + "내려받기");
      ab.type = "button";
      ab.addEventListener("click", function () {
        var a = document.createElement("a");
        a.href = URL.createObjectURL(blob);
        a.download = (m.title || "회의") + (parts.length > 1 ? "_" + (i + 1) : "") + ".webm";
        a.click();
      });
      btns.appendChild(ab);
    });
    card.appendChild(btns);
    box.appendChild(card);
    card.scrollIntoView({ behavior: "smooth" });
  }

  // ---------- 지난 회의록
  function loadList() {
    fetch("/api/meetings").then(function (r) { return r.json(); }).then(function (d) {
      var list = $("mt-list");
      list.innerHTML = "";
      if (!d.ok) { list.textContent = d.error || "오류"; return; }
      if (!d.items.length) { list.textContent = "아직 회의록이 없습니다."; return; }
      d.items.forEach(function (mt) {
        var row = el("div", "mt-row");
        row.appendChild(el("span", "mt-badge", mt.mode === "online" ? "온라인" : "오프라인"));
        var t = el("span", "t", (mt.title || "(제목 없음)") + " · " + String(mt.created_at).slice(0, 10)
          + (mt.duration_sec ? " · " + fmt(mt.duration_sec) : ""));
        t.addEventListener("click", function () {
          fetch("/api/meetings/" + mt.id).then(function (r) { return r.json(); })
            .then(function (d2) {
              if (!d2.ok) return;
              renderMinutes(d2.meeting.minutes || {}, d2.meeting.transcript,
                            d2.meeting.duration_sec, []);
            });
        });
        row.appendChild(t);
        var del = el("button", "link-btn", "삭제");
        del.type = "button";
        del.addEventListener("click", function () {
          if (!confirm("이 회의록을 삭제할까요?")) return;
          fetch("/api/meetings/" + mt.id + "/delete", { method: "POST" }).then(loadList);
        });
        row.appendChild(del);
        $("mt-list").appendChild(row);
      });
    }).catch(function () {});
  }
  loadList();
})();
</script>"""


@app.get("/meeting", response_class=HTMLResponse)
def meeting_page(request: Request):
    redirect = gate(request)
    if redirect:
        return redirect
    user = user_of(request)
    if not auth.is_admin(user):
        return RedirectResponse("/bid", status_code=302)
    return layout("회의록", icon("audio-lines", 20) + " 회의록", "/meeting",
                  MEETING_PAGE, user=user, admin=True)


@app.post("/api/meetings/start")
def meeting_start_api(request: Request, body: dict = Body(...)):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        row = meetings.create_meeting(user, str(body.get("mode") or "offline"))
        return {"ok": True, "meeting": row}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/meetings/{meeting_id}/chunk")
async def meeting_chunk_api(request: Request, meeting_id: int):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    data = await request.body()
    if not data or len(data) < 2000:  # 무음에 가까운 빈 조각은 건너뜀
        return {"ok": True, "skipped": True}
    mime = request.headers.get("content-type") or "audio/webm"
    try:
        text = summarize.gemini_transcribe_audio(data, mime)
        meetings.append_transcript(user, meeting_id, text)
        return {"ok": True, "chars": len(text)}
    except (store.StoreError, summarize.SummarizeError) as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/meetings/{meeting_id}/finish")
def meeting_finish_api(request: Request, meeting_id: int, body: dict = Body(...)):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        m = meetings.get_meeting(user, meeting_id)
        transcript = (m.get("transcript") or "").strip()
        if len(transcript) < 30:
            return {"ok": False,
                    "error": "전사된 내용이 거의 없습니다. 마이크/소리 공유 상태를 확인해주세요."}
        minutes = summarize.gemini_minutes(transcript)
        meetings.finish_meeting(user, meeting_id, minutes.get("title") or "회의록",
                                minutes, int(body.get("duration_sec") or 0))
        return {"ok": True, "minutes": minutes, "transcript": transcript}
    except (store.StoreError, summarize.SummarizeError) as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/meetings")
def meetings_list_api(request: Request):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        return {"ok": True, "items": meetings.list_meetings(user)}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/meetings/{meeting_id}")
def meeting_detail_api(request: Request, meeting_id: int):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        return {"ok": True, "meeting": meetings.get_meeting(user, meeting_id)}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/meetings/{meeting_id}/delete")
def meeting_delete_api(request: Request, meeting_id: int):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        meetings.delete_meeting(user, meeting_id)
        return {"ok": True}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


# ------------------------------------------------- 메일 (Gmail 분석)

MAIL_CONNECT_CARD = """<div class="card" style="text-align:center;padding:44px 20px">
  <p style="margin:0 0 8px;font-weight:800;font-size:1.05rem">회사 Gmail 연동이 필요합니다</p>
  <p class="meta" style="margin:0 0 20px">회사 구글 계정을 한 번 연동하면 새 메일을 AI가 분석해<br>
  답장 필요·일정·할일을 자동으로 정리해드립니다. (메일은 읽기 전용으로만 접근)</p>
  <a href="/gmail/connect"><button type="button">회사 구글 계정 연동하기</button></a>
</div>"""

MAIL_ENV_CARD = """<div class="card"><p class="error" style="margin:0">
메일 연동용 환경변수(GOOGLE_MAIL_CLIENT_ID / GOOGLE_MAIL_CLIENT_SECRET)가 아직 설정되지 않았습니다.
설정 방법은 안내를 참고하세요.</p></div>"""

MAIL_PAGE = """<div class="row" style="margin-bottom:12px">
  <span class="seg" id="mail-cats">
    <a href="#" data-cat="" class="on">전체</a>
    <a href="#" data-cat="reply_needed">답장 필요</a>
    <a href="#" data-cat="schedule">일정</a>
    <a href="#" data-cat="fyi">참고</a>
  </span>
  <button type="button" id="mail-refresh" class="chip chip-save">새 메일 확인</button>
  <span id="mail-info" class="meta" style="margin:0">__ACCOUNT__</span>
  <a href="/gmail/disconnect" class="meta" style="margin-left:auto"
     onclick="return confirm('Gmail 연동을 해제할까요?')">연동 해제</a>
</div>
<div id="mail-status"></div>
<div class="card"><div id="mail-list" class="meta">불러오는 중…</div></div>
<style>
  .ml-row { padding: 12px 4px; border-bottom: 1px solid #f4f5f7; cursor: pointer; }
  .ml-row:last-child { border-bottom: none; }
  .ml-row:hover { background: #f7f9fb; }
  .ml-head { display: flex; align-items: center; gap: 8px; }
  .ml-cat { border-radius: 6px; padding: 2px 8px; font-size: 0.72rem; font-weight: 700; flex-shrink: 0; }
  .ml-cat.reply_needed { background: var(--red-soft); color: var(--red); }
  .ml-cat.schedule { background: var(--accent-soft); color: var(--accent); }
  .ml-cat.fyi { background: var(--fill); color: var(--sub); }
  .ml-cat.promo { background: var(--fill); color: var(--muted); }
  .ml-sender { font-weight: 700; font-size: 0.88rem; color: var(--text);
               white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 180px; }
  .ml-subject { flex: 1; min-width: 0; font-size: 0.9rem; color: var(--text);
                white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .ml-date { color: var(--muted); font-size: 0.78rem; white-space: nowrap; }
  .ml-sum { color: var(--sub); font-size: 0.84rem; margin: 5px 0 0 0; }
  .ml-detail { background: #f7f9fb; border-radius: 10px; padding: 12px 14px; margin-top: 10px;
               font-size: 0.86rem; cursor: default; }
  .ml-detail .row { margin-top: 8px; }
  .ml-done { opacity: 0.55; }
  @media (max-width: 720px) {
    .ml-head { flex-wrap: wrap; }
    .ml-sender { max-width: 140px; }
    .ml-subject { flex-basis: 100%; order: 5; white-space: normal; }
  }
</style>
<script>
(function () {
  var listEl = document.getElementById("mail-list");
  var cat = "";

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }
  function post(url, body) {
    return fetch(url, { method: "POST", headers: { "Content-Type": "application/json" },
                        body: JSON.stringify(body || {}) }).then(function (r) { return r.json(); });
  }
  function setStatus(msg, isError) {
    document.getElementById("mail-status").innerHTML = msg
      ? '<p class="' + (isError ? "error" : "meta") + '">' + msg + "</p>" : "";
  }
  var CATS = { reply_needed: "답장 필요", schedule: "일정", fyi: "참고", promo: "광고성" };

  function load() {
    fetch("/api/mail" + (cat ? "?cat=" + cat : "")).then(function (r) { return r.json(); })
      .then(function (d) {
        listEl.innerHTML = "";
        if (!d.ok) { listEl.textContent = d.error || "오류"; return; }
        if (!d.items.length) {
          listEl.textContent = "표시할 메일이 없습니다. [새 메일 확인]을 눌러보세요.";
          return;
        }
        d.items.forEach(function (m) { listEl.appendChild(row(m)); });
      }).catch(function () {});
  }

  function row(m) {
    var r = el("div", "ml-row" + (m.status === "done" ? " ml-done" : ""));
    var head = el("div", "ml-head");
    head.appendChild(el("span", "ml-cat " + m.category, CATS[m.category] || m.category));
    head.appendChild(el("span", "ml-sender", (m.sender || "").split("<")[0].trim() || m.sender));
    head.appendChild(el("span", "ml-subject", m.subject || "(제목 없음)"));
    head.appendChild(el("span", "ml-date", (m.received_at || "").slice(5, 16).replace("T", " ")));
    r.appendChild(head);
    if (m.summary) r.appendChild(el("p", "ml-sum", m.summary));
    var detail = null;
    r.addEventListener("click", function () {
      if (detail) { detail.remove(); detail = null; return; }
      detail = buildDetail(m);
      r.appendChild(detail);
    });
    return r;
  }

  function buildDetail(m) {
    var d = el("div", "ml-detail");
    d.addEventListener("click", function (e) { e.stopPropagation(); });
    if (m.schedule && m.schedule.date) {
      var s = m.schedule;
      d.appendChild(el("div", "", "일정: " + (s.title || "") + " — " + s.date
        + (s.time ? " " + s.time : "") + (s.location ? " @ " + s.location : "")));
    }
    (m.tasks || []).forEach(function (t) { d.appendChild(el("div", "meta", "할 일: " + t)); });
    var btns = el("div", "row");
    var open = el("a", "chip chip-save", "Gmail에서 열기");
    open.href = "https://mail.google.com/mail/u/0/#all/" + (m.thread_id || m.gmail_id);
    open.target = "_blank";
    btns.appendChild(open);
    if (m.schedule && m.schedule.date) {
      var cal = el("button", "chip chip-save", "캘린더 등록");
      cal.type = "button";
      cal.addEventListener("click", function () {
        cal.disabled = true;
        post("/api/mail/" + m.id + "/calendar").then(function (r) {
          cal.disabled = false;
          if (!r.ok) { alert(r.error || "등록 실패"); return; }
          cal.textContent = "등록됨 ✓";
          if (r.link) window.open(r.link, "_blank");
        });
      });
      btns.appendChild(cal);
    }
    (m.tasks || []).forEach(function (t) {
      var b = el("button", "chip chip-save", "할일로 추가: " + t.slice(0, 20) + (t.length > 20 ? "…" : ""));
      b.type = "button";
      b.addEventListener("click", function () {
        b.disabled = true;
        post("/api/mail/" + m.id + "/task", { text: t }).then(function (r) {
          b.disabled = false;
          if (!r.ok) { alert(r.error || "추가 실패"); return; }
          b.textContent = "추가됨 ✓";
        });
      });
      btns.appendChild(b);
    });
    var done = el("button", "chip chip-save", "처리함");
    done.type = "button";
    done.addEventListener("click", function () {
      post("/api/mail/" + m.id + "/dismiss").then(load);
    });
    btns.appendChild(done);
    d.appendChild(btns);
    return d;
  }

  document.getElementById("mail-cats").addEventListener("click", function (e) {
    var a = e.target.closest("a[data-cat]");
    if (!a) return;
    e.preventDefault();
    cat = a.dataset.cat;
    this.querySelectorAll("a").forEach(function (x) { x.classList.toggle("on", x === a); });
    load();
  });

  document.getElementById("mail-refresh").addEventListener("click", function () {
    var btn = this;
    btn.disabled = true;
    setStatus("새 메일 확인·분석 중…");
    post("/api/mail/refresh").then(function (d) {
      btn.disabled = false;
      if (!d.ok) { setStatus(d.error || "동기화 실패", true); return; }
      setStatus(d.new ? "새 메일 " + d.new + "건 분석 완료" : "새 메일이 없습니다.");
      load();
    }).catch(function () { btn.disabled = false; setStatus("네트워크 오류", true); });
  });

  load();
})();
</script>"""


@app.get("/mail", response_class=HTMLResponse)
def mail_page(request: Request):
    redirect = gate(request)
    if redirect:
        return redirect
    user = user_of(request)
    if not auth.is_admin(user):
        return RedirectResponse("/bid", status_code=302)
    if not gmail.enabled():
        content = MAIL_ENV_CARD
    else:
        acct = gmail.first_account()
        content = (MAIL_PAGE.replace("__ACCOUNT__", esc(acct))
                   if acct else MAIL_CONNECT_CARD)
    return layout("메일", icon("mail", 20) + " 메일", "/mail",
                  content, user=user, admin=True)


@app.get("/gmail/connect")
def gmail_connect(request: Request):
    if not _admin_user(request):
        return RedirectResponse("/login", status_code=302)
    if not gmail.enabled():
        return RedirectResponse("/mail", status_code=302)
    import secrets
    from app import desktop_auth
    nonce = secrets.token_hex(32)
    state = desktop_auth.seal("mail-oauth", {"email": _admin_user(request), "nonce": nonce}, 600)
    response = RedirectResponse(gmail.connect_url(state), status_code=302)
    response.set_cookie("oag_mail_state", nonce, max_age=600, httponly=True, secure=True, samesite="lax")
    return response


@app.get("/gmail/callback")
def gmail_callback(request: Request, code: str = Query(""), state: str = Query("")):
    if not _admin_user(request):
        return RedirectResponse("/login", status_code=302)
    if not code:
        return RedirectResponse("/mail", status_code=302)
    from app import desktop_auth, desktop_service
    try:
        linked = desktop_auth.read(state, "mail-oauth")
        if linked.get("email") != _admin_user(request) or linked.get("nonce") != request.cookies.get("oag_mail_state"):
            raise ValueError()
    except ValueError:
        return HTMLResponse("Google 연결 요청이 만료됐어요. 사이트에서 다시 연결해주세요.", status_code=400)
    try:
        email = gmail.handle_callback(code)
        try:
            gmail.start_watch(email)
        except gmail.GmailError:
            pass  # 푸시 토픽 미설정이어도 연동은 유지 (수동 새로고침)
        desktop_service.poll_mail()
    except (gmail.GmailError, store.StoreError, summarize.SummarizeError) as e:
        return HTMLResponse(layout("메일", "메일", "/mail",
                                   f'<div class="card"><p class="error">연동 실패: {esc(str(e))}</p></div>',
                                   user=user_of(request), admin=True))
    return RedirectResponse("/mail", status_code=302)


@app.get("/gmail/disconnect")
def gmail_disconnect(request: Request):
    user = _admin_user(request)
    if user:
        try:
            acct = gmail.first_account()
            if acct:
                gmail.disconnect(acct)
        except store.StoreError:
            pass
    return RedirectResponse("/mail", status_code=302)


@app.get("/api/mail")
def mail_list_api(request: Request, cat: str = Query("")):
    if not _admin_user(request):
        return {"ok": False, "error": "권한이 없습니다."}
    acct = gmail.first_account()
    if not acct:
        return {"ok": False, "error": "Gmail이 연동되어 있지 않습니다."}
    try:
        return {"ok": True, "items": gmail.list_items(acct, cat)}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/mail/refresh")
def mail_refresh_api(request: Request):
    if not _admin_user(request):
        return {"ok": False, "error": "권한이 없습니다."}
    acct = gmail.first_account()
    if not acct:
        return {"ok": False, "error": "Gmail이 연동되어 있지 않습니다."}
    try:
        result = gmail.sync(acct)
        return {"ok": True, **result}
    except (gmail.GmailError, store.StoreError, summarize.SummarizeError) as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/mail/push")
async def mail_push_api(request: Request, key: str = Query("")):
    """Google Pub/Sub 푸시 수신 — 항상 200 (재시도 폭주 방지)."""
    if not gmail.push_secret() or key != gmail.push_secret():
        return {"ok": False}
    try:
        body = await request.json()
        data = (body.get("message") or {}).get("data") or ""
        import base64 as _b64
        payload = json.loads(_b64.urlsafe_b64decode(data + "=" * (-len(data) % 4)))
        acct = (payload.get("emailAddress") or "").lower()
        if acct and gmail.connected(acct):
            gmail.sync(acct)
    except Exception:  # 실패해도 200 — 다음 푸시/새로고침에서 보정
        pass
    return {"ok": True}


@app.post("/api/mail/{item_id}/calendar")
def mail_calendar_api(request: Request, item_id: int):
    if not _admin_user(request):
        return {"ok": False, "error": "권한이 없습니다."}
    acct = gmail.first_account()
    if not acct:
        return {"ok": False, "error": "Gmail이 연동되어 있지 않습니다."}
    try:
        item = gmail.get_item(acct, item_id)
        if not item.get("schedule"):
            return {"ok": False, "error": "이 메일에서 감지된 일정이 없습니다."}
        link = gmail.add_calendar_event(
            acct, item["schedule"],
            description=f"{item.get('subject', '')} — 메일에서 등록")
        return {"ok": True, "link": link}
    except (gmail.GmailError, store.StoreError) as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/mail/{item_id}/task")
def mail_task_api(request: Request, item_id: int, body: dict = Body(...)):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    text = str(body.get("text") or "").strip()
    if not text:
        return {"ok": False, "error": "할 일 내용이 비어 있습니다."}
    try:
        todos.add_todo(user, text, area="work", category="메일")
        return {"ok": True}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/mail/{item_id}/dismiss")
def mail_dismiss_api(request: Request, item_id: int):
    if not _admin_user(request):
        return {"ok": False, "error": "권한이 없습니다."}
    acct = gmail.first_account()
    if not acct:
        return {"ok": False, "error": "Gmail이 연동되어 있지 않습니다."}
    try:
        gmail.set_status(acct, item_id, "dismissed")
        return {"ok": True}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


# ------------------------------------------------- 트렌드 (쇼츠·릴스 분석기)

TRENDS_SETUP = """<div class="card"><p class="error" style="margin:0 0 8px">
유튜브 API 키(YOUTUBE_API_KEY)가 아직 설정되지 않았습니다.</p>
<p class="meta" style="margin:0">
1. <a href="https://console.cloud.google.com/apis/library/youtube.googleapis.com" target="_blank">
Google Cloud 콘솔</a>에서 기존 프로젝트(oneaigen-mail) 선택 → <b>YouTube Data API v3</b> 사용 설정<br>
2. 사용자 인증 정보 → <b>API 키</b> 만들기 → 키 복사<br>
3. Vercel 환경변수 <b>YOUTUBE_API_KEY</b>에 붙여넣고 Redeploy<br>
무료 한도는 하루 10,000단위이고, 이 기능은 1회 수집에 약 500단위만 씁니다.</p></div>"""

TRENDS_PAGE = """<div class="row" style="margin-bottom:12px;justify-content:space-between">
  <div class="seg" id="tr-tabs">
  <a href="#" data-tab="feed" class="on">트렌드</a>
  <a href="#" data-tab="report">AI 리포트</a>
  <a href="#" data-tab="idea">콘텐츠 아이디어</a>
  <a href="#" data-tab="ref">레퍼런스 분석</a>
  </div>
  <div class="seg" id="tr-region">
    <a href="#" data-region="KR" class="on">🇰🇷 한국</a>
    <a href="#" data-region="GLOBAL">🌍 글로벌</a>
  </div>
</div>

<div id="pane-feed">
  <div class="card">
    <div class="row" style="justify-content:space-between">
      <span id="tr-kws" class="quick-slot"></span>
      <span style="display:inline-flex;gap:8px;align-items:center">
        <select id="tr-sort" style="font-size:0.84rem;padding:7px 10px">
          <option value="speed">지금 터지는 순 (시간당 조회수)</option>
          <option value="viral">바이럴 지수 순 (구독자 대비)</option>
          <option value="views">조회수 순</option>
        </select>
        <button type="button" id="tr-collect">새로 수집</button>
      </span>
    </div>
    <div class="row" style="margin-top:8px">
      <button type="button" id="tr-suggest" class="chip chip-save">AI 키워드 추천</button>
      <input type="text" id="tr-newkw" placeholder="직접 추가 (예: IR, 전시회)"
             maxlength="100" style="flex:1;min-width:150px">
      <button type="button" id="tr-addkw" class="chip chip-save">추가</button>
      <span id="tr-last" class="meta" style="margin:0"></span>
    </div>
    <p class="meta" style="margin:6px 0 0">키워드를 안 넣어도 한국 인기 쇼츠는 자동으로 모읍니다.
    키워드를 추가하면 그 주제까지 같이 추적해요.</p>
    <div id="tr-suggest-box"></div>
    <div id="tr-status"></div>
  </div>
  <div id="tr-grid" class="tr-grid"></div>
</div>

<div id="pane-report" hidden>
  <div class="card">
    <div class="row" style="justify-content:space-between">
      <b style="font-size:0.95rem">AI 트렌드 리포트</b>
      <button type="button" id="tr-makereport">다시 분석</button>
    </div>
    <p class="meta" style="margin:6px 0 0">탭을 열면 최신 수집분으로 자동 분석합니다 —
    뜨는 주제·반복되는 훅·포맷을 모아 보여줍니다.</p>
  </div>
  <div id="tr-report"></div>
</div>

<div id="pane-idea" hidden>
  <div class="card">
    <div class="row" style="justify-content:space-between">
      <b style="font-size:0.95rem">내 채널</b>
      <button type="button" id="ch-add" class="chip chip-save">+ 채널 추가</button>
    </div>
    <p class="meta" style="margin:6px 0 8px">운영 중인 채널의 포맷을 적어두면,
    그 틀 안에서만 기획안을 뽑습니다 — 유행 밈을 그대로 따라 하지 않고 훅·서사 구조만 빌려옵니다.</p>
    <div id="ch-list"></div>
    <textarea id="tr-note" rows="2" placeholder="공통 메모 (선택) — 피해야 할 소재, 타깃, 톤앤매너 등"></textarea>
    <div class="row">
      <button type="button" id="ch-save" class="chip chip-save">채널 정보 저장</button>
      <button type="button" id="tr-makeidea">트렌드 반영 기획안 받기</button>
      <span id="ch-status" class="meta" style="margin:0"></span>
    </div>
  </div>
  <div id="tr-ideas"></div>
</div>

<div id="pane-ref" hidden>
  <div class="card">
    <b style="font-size:0.95rem">레퍼런스 영상 분석</b>
    <p class="meta" style="margin:6px 0 8px">인스타 릴스·틱톡·쇼츠 링크를 넣으면 훅과 구성을 분해합니다.
    (인스타는 비공개라 메모를 같이 적어주면 정확해집니다)</p>
    <div class="row">
      <input type="text" id="ref-url" placeholder="영상 URL 붙여넣기" style="flex:1;min-width:200px">
    </div>
    <div class="row">
      <input type="text" id="ref-note" placeholder="메모 (선택) — 영상 내용·자막을 적으면 더 정확해집니다" style="flex:1;min-width:200px">
      <button type="button" id="ref-run">분석하기</button>
    </div>
    <div id="ref-status"></div>
  </div>
  <div id="ref-list"></div>
</div>

<style>
  .tr-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(230px, 1fr)); gap: 12px; }
  .tr-card { background: var(--card); border-radius: var(--r-lg); box-shadow: var(--shadow);
             overflow: hidden; display: flex; flex-direction: column; }
  .tr-card img { width: 100%; aspect-ratio: 16/9; object-fit: cover; display: block; background: var(--fill); }
  .tr-body { padding: 10px 12px 12px; display: flex; flex-direction: column; gap: 4px; }
  .tr-title { font-size: 0.88rem; font-weight: 700; color: var(--text); line-height: 1.4;
              display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
  .tr-ch { color: var(--muted); font-size: 0.76rem; }
  .tr-nums { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 2px; }
  .tr-badge { font-size: 0.72rem; font-weight: 700; border-radius: 6px; padding: 2px 7px;
              background: var(--fill); color: var(--sub); white-space: nowrap; }
  .tr-badge.hot { background: var(--red-soft); color: var(--red); }
  .tr-badge.viral { background: var(--accent-soft); color: var(--accent); }
  .tr-kw { font-size: 0.7rem; color: var(--muted); }
  .tr-sec { margin-bottom: 14px; }
  .tr-sec h4 { margin: 0 0 6px; font-size: 0.92rem; }
  .tr-item { background: var(--fill); border-radius: 10px; padding: 10px 12px;
             margin-bottom: 6px; font-size: 0.87rem; }
  .tr-item b { color: var(--text); }
  .tr-item .sub { color: var(--sub); font-size: 0.82rem; }
  .idea-card { background: var(--card); border-radius: var(--r-lg); box-shadow: var(--shadow);
               padding: 16px 18px; margin-bottom: 12px; }
  .idea-card h4 { margin: 0 0 6px; font-size: 1rem; }
  .idea-card ol { margin: 6px 0 0; padding-left: 20px; font-size: 0.87rem; color: var(--sub); }
  .ref-card { background: var(--card); border-radius: var(--r-lg); box-shadow: var(--shadow);
              padding: 14px 16px; margin-bottom: 12px; display: flex; gap: 12px; }
  .ref-card img { width: 90px; border-radius: 8px; object-fit: cover; flex-shrink: 0; }
  @media (max-width: 720px) {
    .tr-grid { grid-template-columns: repeat(auto-fill, minmax(150px, 1fr)); gap: 8px; }
    .ref-card img { width: 64px; }
  }
</style>
<script>
(function () {
  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }
  function post(url, body) {
    return fetch(url, { method: "POST", headers: { "Content-Type": "application/json" },
                        body: JSON.stringify(body || {}) }).then(function (r) { return r.json(); });
  }
  function num(n) {
    n = n || 0;
    if (n >= 10000) return Math.round(n / 1000) / 10 + "만";
    if (n >= 1000) return Math.round(n / 100) / 10 + "천";
    return String(n);
  }
  function setStatus(id, msg, isError) {
    var box = $(id);
    if (box) box.innerHTML = msg
      ? '<p class="' + (isError ? "error" : "meta") + '" style="margin:8px 0 0">' + msg + "</p>" : "";
  }

  // ---------- 지역 (한국 / 글로벌)
  var region = localStorage.getItem("tr_region") || "KR";
  function applyRegionUI() {
    $("tr-region").querySelectorAll("a").forEach(function (a) {
      a.classList.toggle("on", a.dataset.region === region);
    });
    $("tr-newkw").placeholder = region === "GLOBAL"
      ? "직접 추가 (예: AI tools, startup)" : "직접 추가 (예: IR, 전시회)";
  }
  function qs(extra) {
    return "region=" + region + (extra || "");
  }
  $("tr-region").addEventListener("click", function (e) {
    var a = e.target.closest("a[data-region]");
    if (!a) return;
    e.preventDefault();
    region = a.dataset.region;
    try { localStorage.setItem("tr_region", region); } catch (err) {}
    applyRegionUI();
    activeKw = "";
    autoTried = false;
    reportTried = false;
    $("tr-suggest-box").innerHTML = "";
    setStatus("tr-status", "");
    loadKeywords();
    loadFeed();
    if (!$("pane-report").hidden) loadReport();
  });

  // ---------- 탭
  $("tr-tabs").addEventListener("click", function (e) {
    var a = e.target.closest("a[data-tab]");
    if (!a) return;
    e.preventDefault();
    this.querySelectorAll("a").forEach(function (x) { x.classList.toggle("on", x === a); });
    ["feed", "report", "idea", "ref"].forEach(function (t) {
      $("pane-" + t).hidden = t !== a.dataset.tab;
    });
    if (a.dataset.tab === "report") loadReport();
    if (a.dataset.tab === "idea") loadIdeas();
    if (a.dataset.tab === "ref") loadRefs();
  });

  // ---------- 키워드
  var activeKw = "";
  function loadKeywords() {
    fetch("/api/trends/keywords?" + qs()).then(function (r) { return r.json(); })
      .then(function (d) {
        var box = $("tr-kws");
        box.innerHTML = "";
        var all = el("a", "chip" + (activeKw ? "" : " chip-user"), "전체");
        all.href = "#";
        all.addEventListener("click", function (e) {
          e.preventDefault();
          activeKw = "";
          loadKeywords();
          loadFeed();
        });
        box.appendChild(all);
        if (!d.ok) return;
        d.items.forEach(function (k) {
          var chip = el("a", "chip chip-user" + (activeKw === k.keyword ? " on" : ""));
          chip.href = "#";
          if (activeKw === k.keyword) chip.style.cssText = "background:var(--accent-soft);color:var(--accent)";
          chip.appendChild(el("span", "", k.keyword));
          var x = el("button", "chip-x", "\\u00d7");
          x.type = "button";
          x.title = "키워드 삭제";
          x.addEventListener("click", function (ev) {
            ev.preventDefault();
            ev.stopPropagation();
            if (!confirm('"' + k.keyword + '" 키워드를 삭제할까요?')) return;
            post("/api/trends/keywords/" + k.id + "/delete").then(loadKeywords);
          });
          chip.appendChild(x);
          chip.addEventListener("click", function (e) {
            e.preventDefault();
            activeKw = k.keyword;
            loadKeywords();
            loadFeed();
          });
          box.appendChild(chip);
        });
      }).catch(function () {});
  }
  $("tr-addkw").addEventListener("click", function () {
    var v = $("tr-newkw").value.trim();
    if (!v) return;
    post("/api/trends/keywords", { keyword: v, region: region }).then(function (d) {
      if (!d.ok) { alert(d.error || "추가 실패"); return; }
      $("tr-newkw").value = "";
      loadKeywords();
    });
  });

  // ---------- 피드
  var autoTried = false;
  function loadFeed() {
    var sort = $("tr-sort").value;
    fetch("/api/trends/videos?" + qs("&sort=" + sort
      + (activeKw ? "&keyword=" + encodeURIComponent(activeKw) : "")))
      .then(function (r) { return r.json(); })
      .then(function (d) {
        var grid = $("tr-grid");
        grid.innerHTML = "";
        if (!d.ok) { setStatus("tr-status", d.error, true); return; }
        $("tr-last").textContent = d.last ? "마지막 수집: " + String(d.last).slice(0, 16).replace("T", " ") : "";
        // 처음이거나 6시간 넘었으면 알아서 새로 모은다
        if ((!d.items.length || d.stale) && !autoTried) {
          autoTried = true;
          collectNow(true);
          return;
        }
        if (!d.items.length) {
          grid.innerHTML = '<p class="meta">수집된 영상이 없습니다. [새로 수집]을 눌러주세요.</p>';
          return;
        }
        d.items.forEach(function (v) {
          var card = el("div", "tr-card");
          var a = document.createElement("a");
          a.href = "https://www.youtube.com/shorts/" + v.video_id;
          a.target = "_blank";
          if (v.thumb) {
            var img = document.createElement("img");
            img.src = v.thumb;
            img.loading = "lazy";
            a.appendChild(img);
          }
          card.appendChild(a);
          var body = el("div", "tr-body");
          var t = el("a", "tr-title", v.title);
          t.href = a.href;
          t.target = "_blank";
          body.appendChild(t);
          body.appendChild(el("span", "tr-ch", v.channel
            + (v.channel_subs ? " · 구독 " + num(v.channel_subs) : "")));
          var nums = el("div", "tr-nums");
          nums.appendChild(el("span", "tr-badge", "조회 " + num(v.views)));
          nums.appendChild(el("span", "tr-badge hot", "시간당 " + num(v.vph)));
          nums.appendChild(el("span", "tr-badge viral", "x" + v.viral));
          body.appendChild(nums);
          if (v.keyword) body.appendChild(el("span", "tr-kw", "#" + v.keyword));
          card.appendChild(body);
          grid.appendChild(card);
        });
      }).catch(function () {});
  }
  $("tr-sort").addEventListener("change", loadFeed);
  function collectNow(auto) {
    var b = $("tr-collect");
    b.disabled = true;
    setStatus("tr-status", (auto ? "최신 트렌드를 자동으로 모으는 중" : "유튜브에서 수집 중") + "… (10~20초)");
    return post("/api/trends/collect", { region: region }).then(function (d) {
      b.disabled = false;
      if (!d.ok) { setStatus("tr-status", d.error || "수집 실패", true); return; }
      setStatus("tr-status", "새 영상 " + d.saved + "건 수집 완료"
        + (d.errors && d.errors.length ? " · " + d.errors.join(" / ") : ""));
      loadFeed();
    }).catch(function () { b.disabled = false; setStatus("tr-status", "네트워크 오류", true); });
  }
  $("tr-collect").addEventListener("click", function () { collectNow(false); });

  // ---------- AI 키워드 추천
  $("tr-suggest").addEventListener("click", function () {
    var b = this;
    b.disabled = true;
    var box = $("tr-suggest-box");
    box.innerHTML = '<p class="meta">지금 뜨는 소재에서 키워드를 뽑는 중… (10~20초)</p>';
    post("/api/trends/suggest", { region: region })
      .then(function (d) {
        b.disabled = false;
        if (!d.ok) { box.innerHTML = '<p class="error">' + (d.error || "실패") + "</p>"; return; }
        box.innerHTML = "";
        function group(title, items) {
          if (!items || !items.length) return;
          var wrap = el("div", "");
          wrap.style.marginTop = "8px";
          wrap.appendChild(el("div", "meta", title));
          var row = el("div", "quick-slot");
          items.forEach(function (it) {
            var chip = el("button", "chip chip-save", "+ " + it.keyword);
            chip.type = "button";
            chip.title = it.why || "";
            chip.addEventListener("click", function () {
              chip.disabled = true;
              post("/api/trends/keywords", { keyword: it.keyword, region: region })
                .then(function (res) {
                if (!res.ok) { alert(res.error || "추가 실패"); chip.disabled = false; return; }
                chip.textContent = it.keyword + " 추가됨 ✓";
                loadKeywords();
              });
            });
            row.appendChild(chip);
          });
          wrap.appendChild(row);
          box.appendChild(wrap);
        }
        group("지금 쇼츠에서 뜨는 키워드", d.trending);
        group("우리 사업에 맞는 추적 키워드", d.for_us);
      }).catch(function () { b.disabled = false; });
  });

  // ---------- AI 리포트
  function renderReport(rep) {
    var box = $("tr-report");
    box.innerHTML = "";
    if (!rep) { box.innerHTML = '<p class="meta">아직 리포트가 없습니다. [리포트 생성]을 눌러주세요.</p>'; return; }
    var card = el("div", "card");
    if (rep.data.takeaway) {
      var top = el("p", "", rep.data.takeaway);
      top.style.cssText = "font-weight:700;margin:0 0 12px";
      card.appendChild(top);
    }
    function section(title, items, render) {
      if (!items || !items.length) return;
      var sec = el("div", "tr-sec");
      sec.appendChild(el("h4", "", title));
      items.forEach(function (it) { sec.appendChild(render(it)); });
      card.appendChild(sec);
    }
    section("뜨는 주제", rep.data.themes, function (t) {
      var d = el("div", "tr-item");
      d.appendChild(el("b", "", t.title || ""));
      if (t.why) d.appendChild(el("div", "sub", t.why));
      if (t.examples && t.examples.length) d.appendChild(el("div", "sub", "예: " + t.examples.join(" / ")));
      return d;
    });
    section("반복되는 훅", rep.data.hooks, function (h) {
      var d = el("div", "tr-item");
      d.appendChild(el("b", "", h.pattern || ""));
      if (h.example) d.appendChild(el("div", "sub", "예: " + h.example));
      return d;
    });
    section("포맷", rep.data.formats, function (f) {
      var d = el("div", "tr-item");
      d.appendChild(el("b", "", f.name || ""));
      if (f.note) d.appendChild(el("div", "sub", f.note));
      return d;
    });
    card.appendChild(el("p", "meta", "생성: " + String(rep.created_at || "").slice(0, 16).replace("T", " ")));
    box.appendChild(card);
  }
  var reportTried = false;
  function loadReport() {
    fetch("/api/trends/report?" + qs()).then(function (r) { return r.json(); })
      .then(function (d) {
        if (!d.ok) return;
        if (!d.report && !reportTried) {  // 아직 리포트가 없으면 알아서 분석
          reportTried = true;
          makeReport(true);
          return;
        }
        renderReport(d.report);
      }).catch(function () {});
  }
  function makeReport(auto) {
    var b = $("tr-makereport");
    b.disabled = true;
    $("tr-report").innerHTML = '<p class="meta">'
      + (auto ? "최신 수집분으로 자동 분석 중" : "분석 중") + "… (10~20초)</p>";
    return post("/api/trends/report", { region: region }).then(function (d) {
      b.disabled = false;
      if (!d.ok) { $("tr-report").innerHTML = '<p class="error">' + (d.error || "실패") + "</p>"; return; }
      renderReport(d.report);
    }).catch(function () { b.disabled = false; });
  }
  $("tr-makereport").addEventListener("click", function () { makeReport(false); });

  // ---------- 아이디어
  function renderIdeas(rep) {
    var box = $("tr-ideas");
    box.innerHTML = "";
    if (!rep || !rep.data || !rep.data.ideas) {
      box.innerHTML = '<p class="meta">아직 생성된 아이디어가 없습니다.</p>';
      return;
    }
    rep.data.ideas.forEach(function (idea) {
      var card = el("div", "idea-card");
      if (idea.channel) {
        var badge = el("span", "chip chip-user", idea.channel);
        badge.style.cssText = "font-size:0.74rem;padding:3px 10px";
        card.appendChild(badge);
      }
      card.appendChild(el("h4", "", idea.title || ""));
      if (idea.hook) {
        var hk = el("div", "", "훅: " + idea.hook);
        hk.style.cssText = "color:var(--accent);font-weight:700;font-size:0.88rem";
        card.appendChild(hk);
      }
      if (idea.outline && idea.outline.length) {
        var ol = document.createElement("ol");
        idea.outline.forEach(function (o) { ol.appendChild(el("li", "", o)); });
        card.appendChild(ol);
      }
      if (idea.why) card.appendChild(el("p", "meta", idea.why));
      if (idea.cta) card.appendChild(el("p", "meta", "CTA: " + idea.cta));
      var add = el("button", "chip chip-save", "할 일로 추가");
      add.type = "button";
      add.addEventListener("click", function () {
        add.disabled = true;
        post("/api/todos", { title: "[쇼츠] " + idea.title, area: "work",
                             category: "콘텐츠" }).then(function (d) {
          add.disabled = false;
          add.textContent = d.ok ? "추가됨 ✓" : "추가 실패";
        });
      });
      card.appendChild(add);
      box.appendChild(card);
    });
  }
  // ---------- 내 채널 등록
  var SEED_CHANNELS = [
    { name: "dollypop.ai", url: "https://www.instagram.com/dollypop.ai", format: "" },
    { name: "whileshesout.tv", url: "https://www.instagram.com/whileshesout.tv", format: "" }
  ];
  function channelRow(ch) {
    var row = el("div", "row");
    row.style.marginTop = "6px";
    var name = el("input", "");
    name.type = "text";
    name.placeholder = "채널 이름 (예: dollypop.ai)";
    name.value = (ch && ch.name) || "";
    name.style.cssText = "flex:0 1 180px;min-width:130px";
    var fmt = el("input", "");
    fmt.type = "text";
    fmt.placeholder = "포맷 한 줄 (예: AI로 만든 가상 인물이 하루를 보여주는 세로 영상)";
    fmt.value = (ch && ch.format) || "";
    fmt.style.cssText = "flex:1;min-width:200px";
    var url = el("input", "");
    url.type = "text";
    url.placeholder = "채널 URL";
    url.value = (ch && ch.url) || "";
    url.style.cssText = "flex:0 1 200px;min-width:140px";
    var del = el("button", "link-btn", "삭제");
    del.type = "button";
    del.addEventListener("click", function () { row.remove(); });
    [name, fmt, url, del].forEach(function (e) { row.appendChild(e); });
    row.getValue = function () {
      return { name: name.value, format: fmt.value, url: url.value };
    };
    return row;
  }
  function loadProfile() {
    fetch("/api/trends/profile").then(function (r) { return r.json(); })
      .then(function (d) {
        if (!d.ok) return;
        var box = $("ch-list");
        box.innerHTML = "";
        var chans = (d.profile && d.profile.channels) || [];
        if (!chans.length) chans = SEED_CHANNELS;
        chans.forEach(function (ch) { box.appendChild(channelRow(ch)); });
        $("tr-note").value = (d.profile && d.profile.note) || "";
      }).catch(function () {});
  }
  $("ch-add").addEventListener("click", function () {
    $("ch-list").appendChild(channelRow(null));
  });
  function saveProfile() {
    var rows = Array.prototype.slice.call($("ch-list").children);
    var channels = rows.map(function (r) { return r.getValue(); })
      .filter(function (c) { return c.name || c.format; });
    return post("/api/trends/profile", { channels: channels, note: $("tr-note").value })
      .then(function (d) {
        $("ch-status").textContent = d.ok ? "저장됨 ✓" : (d.error || "저장 실패");
        return d;
      });
  }
  $("ch-save").addEventListener("click", saveProfile);

  function loadIdeas() {
    loadProfile();
    fetch("/api/trends/ideas").then(function (r) { return r.json(); })
      .then(function (d) { if (d.ok) renderIdeas(d.report); }).catch(function () {});
  }
  $("tr-makeidea").addEventListener("click", function () {
    var b = this;
    b.disabled = true;
    $("tr-ideas").innerHTML = '<p class="meta">채널 포맷에 맞춰 기획 중… (10~20초)</p>';
    saveProfile().then(function () {
      return post("/api/trends/ideas", { region: region });
    }).then(function (d) {
      b.disabled = false;
      if (!d.ok) { $("tr-ideas").innerHTML = '<p class="error">' + (d.error || "실패") + "</p>"; return; }
      renderIdeas(d.report);
    }).catch(function () { b.disabled = false; });
  });

  // ---------- 레퍼런스
  function renderRefs(items) {
    var box = $("ref-list");
    box.innerHTML = "";
    if (!items.length) { box.innerHTML = '<p class="meta">분석한 레퍼런스가 없습니다.</p>'; return; }
    items.forEach(function (rf) {
      var card = el("div", "ref-card");
      if (rf.thumb) {
        var img = document.createElement("img");
        img.src = rf.thumb;
        img.loading = "lazy";
        card.appendChild(img);
      }
      var body = el("div", "");
      body.style.cssText = "flex:1;min-width:0";
      var link = el("a", "", rf.title || rf.url);
      link.href = rf.url;
      link.target = "_blank";
      link.style.cssText = "font-weight:700;font-size:0.9rem";
      body.appendChild(link);
      body.appendChild(el("div", "meta", rf.platform));
      var a = rf.analysis || {};
      if (a.hook) body.appendChild(el("div", "tr-item", "훅: " + a.hook));
      (a.structure || []).forEach(function (s, i) {
        body.appendChild(el("div", "meta", (i + 1) + ". " + s));
      });
      (a.why_works || []).forEach(function (s) {
        body.appendChild(el("div", "meta", "· 통하는 이유: " + s));
      });
      (a.apply || []).forEach(function (s) {
        body.appendChild(el("div", "meta", "→ 적용: " + s));
      });
      var del = el("button", "link-btn", "삭제");
      del.type = "button";
      del.addEventListener("click", function () {
        post("/api/trends/refs/" + rf.id + "/delete").then(loadRefs);
      });
      body.appendChild(del);
      card.appendChild(body);
      box.appendChild(card);
    });
  }
  function loadRefs() {
    fetch("/api/trends/refs").then(function (r) { return r.json(); })
      .then(function (d) { if (d.ok) renderRefs(d.items); }).catch(function () {});
  }
  $("ref-run").addEventListener("click", function () {
    var url = $("ref-url").value.trim();
    if (!url) { alert("영상 URL을 입력해주세요."); return; }
    var b = this;
    b.disabled = true;
    setStatus("ref-status", "분석 중…");
    post("/api/trends/refs", { url: url, note: $("ref-note").value }).then(function (d) {
      b.disabled = false;
      if (!d.ok) { setStatus("ref-status", d.error || "실패", true); return; }
      setStatus("ref-status", "");
      $("ref-url").value = "";
      $("ref-note").value = "";
      loadRefs();
    }).catch(function () { b.disabled = false; setStatus("ref-status", "네트워크 오류", true); });
  });

  applyRegionUI();
  loadKeywords();
  loadFeed();
})();
</script>"""


@app.get("/trends", response_class=HTMLResponse)
def trends_page(request: Request):
    redirect = gate(request)
    if redirect:
        return redirect
    user = user_of(request)
    if not auth.is_admin(user):
        return RedirectResponse("/bid", status_code=302)
    content = TRENDS_PAGE if trends.enabled() else TRENDS_SETUP
    return layout("트렌드", icon("trending", 20) + " 쇼츠 트렌드", "/trends",
                  content, user=user, admin=True)


@app.get("/api/trends/videos")
def api_trends_videos(request: Request, sort: str = Query("speed"),
                      keyword: str = Query(""), region: str = Query("KR")):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        return {"ok": True,
                "items": trends.list_videos(user, keyword, sort, region=region),
                "last": trends.last_collected(user, region),
                "stale": trends.needs_refresh(user, region=region)}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/trends/suggest")
def api_trends_suggest(request: Request, body: dict = Body(...)):
    """수집된 인기 쇼츠 + 회사 정보 → 추적할 키워드 추천."""
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    region = str(body.get("region") or "KR")
    try:
        profile = trends.profile_text(trends.get_profile(user))
        if trends.needs_refresh(user, region=region):
            trends.collect(user, region=region)
        videos = trends.recent_for_ai(user, region=region)
        data = summarize.gemini_keyword_suggestions(
            videos, profile, trends.region_label(region))
        trends.save_report(user, "suggest", data)
        return {"ok": True, **data}
    except (trends.TrendError, store.StoreError, summarize.SummarizeError) as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/trends/collect")
def api_trends_collect(request: Request, body: dict = Body(default={})):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    region = str((body or {}).get("region") or "KR")
    try:
        return {"ok": True, **trends.collect(user, region=region)}
    except (trends.TrendError, store.StoreError) as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/trends/keywords")
def api_trends_keywords(request: Request, region: str = Query("KR")):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        return {"ok": True, "items": trends.list_keywords(user, region)}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/trends/keywords")
def api_trends_keyword_add(request: Request, body: dict = Body(...)):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        return {"ok": True, "item": trends.add_keyword(
            user, str(body.get("keyword") or ""),
            str(body.get("region") or "KR"))}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/trends/keywords/{keyword_id}/delete")
def api_trends_keyword_delete(request: Request, keyword_id: int):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        trends.delete_keyword(user, keyword_id)
        return {"ok": True}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


def _report_kind(region: str) -> str:
    return "report_global" if str(region).upper() == "GLOBAL" else "report"


@app.get("/api/trends/report")
def api_trends_report_get(request: Request, region: str = Query("KR")):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        return {"ok": True,
                "report": trends.latest_report(user, _report_kind(region))}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/trends/report")
def api_trends_report_make(request: Request, body: dict = Body(default={})):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    region = str((body or {}).get("region") or "KR")
    try:
        videos = trends.recent_for_ai(user, region=region)
        data = summarize.gemini_trend_report(videos, trends.region_label(region))
        return {"ok": True,
                "report": trends.save_report(user, _report_kind(region), data)}
    except (store.StoreError, summarize.SummarizeError) as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/trends/ideas")
def api_trends_ideas_get(request: Request):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        return {"ok": True, "report": trends.latest_report(user, "ideas")}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/trends/ideas")
def api_trends_ideas_make(request: Request, body: dict = Body(...)):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    region = str(body.get("region") or "KR")
    try:
        profile = trends.profile_text(trends.get_profile(user))
        report = trends.latest_report(user, _report_kind(region))
        trend = report["data"] if report else None
        if not trend:
            videos = trends.recent_for_ai(user, region=region)
            trend = summarize.gemini_trend_report(videos,
                                                  trends.region_label(region))
            trends.save_report(user, _report_kind(region), trend)
        ideas = summarize.gemini_content_ideas(trend, profile)
        saved = trends.save_report(user, "ideas",
                                   {"ideas": ideas, "region": region})
        return {"ok": True, "report": saved}
    except (store.StoreError, summarize.SummarizeError) as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/trends/profile")
def api_trends_profile_get(request: Request):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        return {"ok": True, "profile": trends.get_profile(user)}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/trends/profile")
def api_trends_profile_save(request: Request, body: dict = Body(...)):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        saved = trends.save_profile(user, body.get("channels") or [],
                                    str(body.get("note") or ""))
        return {"ok": True, "profile": saved}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/trends/refs")
def api_trends_refs(request: Request):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        return {"ok": True, "items": trends.list_refs(user)}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/trends/refs")
def api_trends_ref_add(request: Request, body: dict = Body(...)):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    url = str(body.get("url") or "").strip()
    if not url.startswith("http"):
        return {"ok": False, "error": "올바른 영상 URL을 입력해주세요."}
    note = str(body.get("note") or "").strip()
    try:
        meta = trends.fetch_oembed(url)
        info = (f"플랫폼: {meta.get('platform')}\n제목: {meta.get('title')}\n"
                f"채널/작성자: {meta.get('author')}\nURL: {url}\n메모: {note}")
        if not meta.get("title") and not note:
            return {"ok": False,
                    "error": "이 링크는 공개 정보를 가져올 수 없습니다. 메모에 영상 내용을 적어주세요."}
        analysis = summarize.gemini_reference_analysis(info)
        return {"ok": True, "item": trends.save_ref(user, url, meta, analysis)}
    except (store.StoreError, summarize.SummarizeError) as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/trends/refs/{ref_id}/delete")
def api_trends_ref_delete(request: Request, ref_id: int):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        trends.delete_ref(user, ref_id)
        return {"ok": True}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


# ------------------------------------------------- 맛집 (카카오맵)

PLACES_SETUP_CARD = """<div class="card"><p class="error" style="margin:0 0 8px">
카카오맵 키(KAKAO_JS_KEY)가 아직 설정되지 않았습니다.</p>
<p class="meta" style="margin:0">
1. <a href="https://developers.kakao.com" target="_blank">카카오 개발자 콘솔</a> → 내 애플리케이션 → (기존 앱) → 앱 키에서 <b>JavaScript 키</b> 복사<br>
2. 같은 앱의 플랫폼 → Web에 <b>__BASE_URL__</b> 도메인이 등록돼 있는지 확인 (없으면 추가)<br>
3. Vercel 환경변수 <b>KAKAO_JS_KEY</b>에 붙여넣고 Redeploy</p></div>"""

PLACES_PAGE = """<div class="pl-studio">
  <div class="pl-main" style="position:relative">
    <div id="pl-map"></div>
    <button type="button" id="pl-loc" title="내 위치로 이동">◎ 내 위치</button>
  </div>
  <aside class="pl-panel">
    <div class="row" style="gap:6px">
      <input type="text" id="pl-q" placeholder="가게 이름·지역으로 검색" style="flex:1;min-width:0">
      <button type="button" id="pl-search">검색</button>
    </div>
    <div class="row" style="gap:6px;margin-top:0">
      <button type="button" class="pl-cat chip chip-save" data-code="FD6">주변 밥집·맛집</button>
      <button type="button" class="pl-cat chip chip-save" data-code="CE7">주변 카페</button>
    </div>
    <div id="pl-results"></div>
    <div class="seg" id="pl-tabs" style="width:100%;justify-content:stretch">
      <a href="#" data-tab="wish" class="on" style="flex:1;text-align:center">가고싶은 곳</a>
      <a href="#" data-tab="visited" style="flex:1;text-align:center">가봤던 곳</a>
    </div>
    <select id="pl-sort" style="width:100%;font-size:0.82rem;padding:7px 10px">
      <option value="latest">최신 저장순</option>
      <option value="rating">별점 높은순</option>
      <option value="name">이름순</option>
    </select>
    <div class="meta" style="margin:0;font-size:0.74rem">
      지도 핀: <span style="color:#05a06d;font-weight:800">●</span> 가고싶은 곳 ·
      <span style="color:#f04452;font-weight:800">●</span> 가봤던 곳</div>
    <div id="pl-list" class="meta">불러오는 중…</div>
  </aside>
</div>
<div id="place-viewer" hidden>
  <div class="pv-box">
    <div class="pv-head">
      <b id="pv-title"></b>
      <span>
        <a id="pv-open" href="#" target="_blank">새 탭에서 열기</a>
        <button type="button" id="pv-close" title="닫기 (ESC)">✕</button>
      </span>
    </div>
    <iframe id="pv-frame" src="about:blank"></iframe>
  </div>
</div>
<style>
  .pl-studio { display: flex; gap: 16px; align-items: stretch; }
  .pl-main { flex: 1; min-width: 0; }
  #pl-map { width: 100%; height: calc(100vh - 170px); min-height: 480px;
            border-radius: var(--r-lg); background: var(--fill); box-shadow: var(--shadow); }
  #pl-loc { position: absolute; top: 12px; right: 12px; z-index: 5;
            background: var(--card); color: var(--sub); border: none;
            border-radius: 10px; padding: 8px 13px; font-size: 0.82rem; font-weight: 700;
            box-shadow: 0 2px 8px rgba(25,31,40,0.18); cursor: pointer; }
  #pl-loc:hover { color: var(--accent); background: var(--card); }
  .pl-panel { width: 300px; flex-shrink: 0; background: var(--card);
              border-radius: var(--r-lg); box-shadow: var(--shadow); padding: 14px;
              display: flex; flex-direction: column; gap: 10px;
              max-height: calc(100vh - 170px); }
  #pl-results { display: none; flex-direction: column; gap: 2px; max-height: 220px;
                overflow-y: auto; border-bottom: 1px solid var(--line); padding-bottom: 8px; }
  #pl-results.show { display: flex; }
  .pl-res { padding: 8px; border-radius: 8px; cursor: pointer; font-size: 0.85rem; }
  .pl-res:hover { background: var(--fill); }
  .pl-res b { display: block; }
  .pl-res span { color: var(--muted); font-size: 0.76rem; }
  .pl-res button { float: right; padding: 4px 10px; font-size: 0.75rem; border-radius: 7px; }
  #pl-list { flex: 1; overflow-y: auto; margin: 0; }
  .pl-item { padding: 10px 6px; border-bottom: 1px solid #f4f5f7; cursor: pointer; }
  .pl-item:last-child { border-bottom: none; }
  .pl-item:hover { background: #f7f9fb; }
  .pl-item b { font-size: 0.9rem; color: var(--text); }
  .pl-item .cat { margin-left: 6px; }
  .pl-item .addr { color: var(--muted); font-size: 0.76rem; margin-top: 2px; }
  .pl-stars { color: #f5a623; font-size: 0.85rem; letter-spacing: 1px; }
  .pl-meta { color: var(--sub); font-size: 0.8rem; margin-top: 3px; }
  .pl-edit { background: #f7f9fb; border-radius: 10px; padding: 10px; margin-top: 8px;
             cursor: default; }
  .pl-edit .row { margin-top: 6px; }
  .pl-edit input { font-size: 0.84rem; padding: 7px 10px; }
  .star-btn { background: none; border: none; font-size: 1.3rem; cursor: pointer;
              padding: 0 2px; color: #d5d9e2; }
  .star-btn.on { color: #f5a623; }
  .pl-small { font-size: 0.76rem; padding: 5px 10px; border-radius: 7px; }
  .map-bubble { position: relative; background: #fff; color: #191f28;
                border: 1px solid #d5d9e2; border-radius: 10px; padding: 9px 26px 9px 12px;
                font-size: 12px; line-height: 1.5; max-width: 230px; width: max-content;
                box-shadow: 0 4px 14px rgba(25,31,40,0.18); word-break: keep-all; }
  .map-bubble::after { content: ""; position: absolute; left: 50%; bottom: -7px;
                       margin-left: -7px; border-width: 7px 7px 0; border-style: solid;
                       border-color: #fff transparent transparent; }
  .map-bubble a { color: #3182f6; font-weight: 700; }
  .map-bubble .mb-x { position: absolute; top: 4px; right: 6px; cursor: pointer;
                      color: #8b95a1; font-weight: 700; font-size: 13px; }
  #place-viewer { position: fixed; inset: 0; z-index: 1000; background: rgba(25,31,40,0.55);
                  display: flex; align-items: center; justify-content: center; }
  #place-viewer[hidden] { display: none; }
  .pv-box { width: min(480px, 94vw); height: min(760px, 92vh); background: var(--card);
            border-radius: var(--r-lg); overflow: hidden; display: flex;
            flex-direction: column; box-shadow: 0 12px 48px rgba(0,0,0,0.35); }
  .pv-head { display: flex; justify-content: space-between; align-items: center;
             padding: 10px 14px; border-bottom: 1px solid var(--line); flex-shrink: 0; }
  .pv-head b { font-size: 0.92rem; overflow: hidden; text-overflow: ellipsis;
               white-space: nowrap; }
  .pv-head a { font-size: 0.78rem; font-weight: 700; margin-right: 10px; }
  .pv-head button { background: var(--fill); border: none; color: var(--sub);
                    border-radius: 8px; padding: 5px 11px; cursor: pointer; }
  #pv-frame { flex: 1; width: 100%; border: none; }
  @media (max-width: 900px) {
    .pl-studio { flex-direction: column; }
    #pl-map { height: 42vh; min-height: 280px; }
    .pl-panel { width: auto; max-height: none; }
    #pl-list { max-height: 50vh; }
  }
</style>
<script src="https://dapi.kakao.com/v2/maps/sdk.js?appkey=__KAKAO_KEY__&libraries=services&autoload=false"></script>
<script>
(function () {
  var map = null, ps = null, info = null;
  var tempMarker = null, myMarkers = [];
  var tab = "wish";
  var items = [];

  function $(id) { return document.getElementById(id); }
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }
  function post(url, body) {
    return fetch(url, { method: "POST", headers: { "Content-Type": "application/json" },
                        body: JSON.stringify(body || {}) }).then(function (r) { return r.json(); });
  }
  function stars(n) { return "★★★★★".slice(0, n || 0) + "☆☆☆☆☆".slice(0, 5 - (n || 0)); }

  window.openPlace = function (url, name) {
    if (!url) return;
    url = url.replace(/^http:/, "https:");
    document.getElementById("pv-title").textContent = name || "가게 상세";
    document.getElementById("pv-open").href = url;
    document.getElementById("pv-frame").src = url;
    document.getElementById("place-viewer").hidden = false;
    return false;
  };
  function closePlace() {
    document.getElementById("place-viewer").hidden = true;
    document.getElementById("pv-frame").src = "about:blank";
  }
  document.getElementById("pv-close").addEventListener("click", closePlace);
  document.getElementById("place-viewer").addEventListener("click", function (e) {
    if (e.target === this) closePlace();
  });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape" && !document.getElementById("place-viewer").hidden) closePlace();
  });

  if (!window.kakao || !kakao.maps) {
    $("pl-map").innerHTML = '<p class="error" style="margin:14px">카카오맵을 불러오지 못했습니다. ' +
      '카카오 개발자 콘솔의 Web 플랫폼에 이 도메인이 등록돼 있는지 확인해주세요.</p>';
    return;
  }

  var myPos = null, myDot = null;
  function locate(pan) {
    if (!navigator.geolocation || !map) return;
    navigator.geolocation.getCurrentPosition(function (pos) {
      myPos = new kakao.maps.LatLng(pos.coords.latitude, pos.coords.longitude);
      if (!myDot) {
        myDot = new kakao.maps.CustomOverlay({
          position: myPos, zIndex: 3,
          content: '<div style="width:14px;height:14px;border-radius:50%;' +
                   'background:#3182f6;border:3px solid #fff;' +
                   'box-shadow:0 0 6px rgba(49,130,246,.6)"></div>',
        });
        myDot.setMap(map);
      } else {
        myDot.setPosition(myPos);
      }
      if (pan) { map.setLevel(5); map.panTo(myPos); }
    }, function () {
      if (pan) alert("위치 권한이 꺼져 있어 내 위치를 가져올 수 없습니다. 브라우저 주소창의 위치 권한을 허용해주세요.");
    }, { enableHighAccuracy: true, timeout: 7000, maximumAge: 60000 });
  }

  window.closeBubble = function () { if (info) info.setMap(null); };
  function openBubble(pos, innerHtml) {
    if (!info) return;
    info.setContent('<div class="map-bubble">'
      + '<span class="mb-x" onclick="closeBubble()">✕</span>' + innerHtml + "</div>");
    info.setPosition(pos);
    info.setMap(map);
  }

  kakao.maps.load(function () {
    map = new kakao.maps.Map($("pl-map"),
      { center: new kakao.maps.LatLng(35.8714, 128.6014), level: 5 });  // 기본: 대구
    ps = new kakao.maps.services.Places();
    info = new kakao.maps.CustomOverlay({ zIndex: 5, yAnchor: 1.35, clickable: true });
    kakao.maps.event.addListener(map, "click", window.closeBubble);
    loadMine();
    locate(true);  // 위치 허용 시 현재 위치로 이동
  });
  document.getElementById("pl-loc").addEventListener("click", function () { locate(true); });

  // ---------- 검색 (키워드·주변 카테고리 공용)
  var resMarkers = [];
  function clearResMarkers() {
    resMarkers.forEach(function (m) { m.setMap(null); });
    resMarkers = [];
  }
  function renderResults(data, status) {
    var box = $("pl-results");
    box.innerHTML = "";
    box.classList.add("show");
    clearResMarkers();
    if (status !== kakao.maps.services.Status.OK || !data.length) {
      box.appendChild(el("div", "meta", "검색 결과가 없습니다."));
      return;
    }
    data.slice(0, 15).forEach(function (p) {
        var row = el("div", "pl-res");
        var save = el("button", "", "저장");
        save.type = "button";
        save.addEventListener("click", function (ev) {
          ev.stopPropagation();
          save.disabled = true;
          post("/api/places", {
            name: p.place_name, address: p.road_address_name || p.address_name,
            lat: p.y, lng: p.x, category: (p.category_name || "").split(">").pop().trim(),
            phone: p.phone, place_url: p.place_url,
          }).then(function (d) {
            save.disabled = false;
            if (!d.ok) { alert(d.error || "저장 실패"); return; }
            save.textContent = "저장됨";
            box.classList.remove("show");
            $("pl-q").value = "";
            loadMine();
          });
        });
        row.appendChild(save);
        row.appendChild(el("b", "", p.place_name));
        var sub = [(p.category_name || "").split(">").pop().trim(),
                   p.phone, p.distance ? Math.round(p.distance) + "m" : ""]
          .filter(Boolean).join(" · ");
        if (sub) row.appendChild(el("span", "", sub));
        row.appendChild(el("span", "", (p.road_address_name || p.address_name || "")));
        if (p.place_url) {
          var more = el("a", "", "상세보기 (사진·리뷰) →");
          more.href = "#";
          more.style.cssText = "display:block;font-size:0.76rem;font-weight:700;margin-top:2px";
          more.addEventListener("click", function (ev) {
            ev.preventDefault();
            ev.stopPropagation();
            openPlace(p.place_url, p.place_name);
          });
          row.appendChild(more);
        }
      row.addEventListener("click", function () { showTemp(p); });
      box.appendChild(row);
      var mk = new kakao.maps.Marker({
        map: map, position: new kakao.maps.LatLng(p.y, p.x), opacity: 0.85,
      });
      kakao.maps.event.addListener(mk, "click", function () { showTemp(p); });
      resMarkers.push(mk);
    });
    showTemp(data[0]);
  }
  function doSearch() {
    var q = $("pl-q").value.trim();
    if (!q || !ps) return;
    var opts = myPos ? { location: myPos } : {};
    ps.keywordSearch(q, renderResults, opts);
  }
  document.querySelectorAll(".pl-cat").forEach(function (b) {
    b.addEventListener("click", function () {
      if (!ps || !map) return;
      ps.categorySearch(b.dataset.code, renderResults, {
        bounds: map.getBounds(),  // 지금 화면에 보이는 영역 기준
      });
    });
  });
  function showTemp(p) {
    var pos = new kakao.maps.LatLng(p.y, p.x);
    if (tempMarker) tempMarker.setMap(null);
    tempMarker = new kakao.maps.Marker({ map: map, position: pos });
    map.panTo(pos);
    var infoHtml = "<b>" + p.place_name + "</b>";
    var infoSub = [(p.category_name || "").split(">").pop().trim(), p.phone]
      .filter(Boolean).join(" · ");
    if (infoSub) infoHtml += "<br>" + infoSub;
    if (p.place_url) {
      infoHtml += '<br><a href="#" data-u="' + p.place_url + '" data-n="'
        + String(p.place_name || "").replace(/["<>]/g, "") + '" '
        + 'onclick="return openPlace(this.dataset.u, this.dataset.n)">'
        + "상세보기 (사진·리뷰) →</a>";
    }
    openBubble(pos, infoHtml);
  }
  $("pl-search").addEventListener("click", doSearch);
  $("pl-q").addEventListener("keydown", function (e) {
    if (e.key === "Enter") { e.preventDefault(); doSearch(); }
  });

  // ---------- 내 목록
  function loadMine() {
    fetch("/api/places").then(function (r) { return r.json(); }).then(function (d) {
      if (!d.ok) { $("pl-list").textContent = d.error || "오류"; return; }
      items = d.items;
      renderList();
      renderMarkers();
    }).catch(function () {});
  }

  var pinCache = {};
  function pinImage(color) {
    if (pinCache[color]) return pinCache[color];
    var svg = '<svg xmlns="http://www.w3.org/2000/svg" width="30" height="40" viewBox="0 0 30 40">'
      + '<path d="M15 0C6.7 0 0 6.7 0 15c0 10.5 15 25 15 25s15-14.5 15-25C30 6.7 23.3 0 15 0z" fill="'
      + color + '" stroke="#fff" stroke-width="1.5"/>'
      + '<circle cx="15" cy="15" r="5.5" fill="#fff"/></svg>';
    pinCache[color] = new kakao.maps.MarkerImage(
      "data:image/svg+xml;charset=utf-8," + encodeURIComponent(svg),
      new kakao.maps.Size(30, 40), { offset: new kakao.maps.Point(15, 40) });
    return pinCache[color];
  }

  function renderMarkers() {
    myMarkers.forEach(function (m) { m.setMap(null); });
    myMarkers = [];
    if (!map) return;
    items.forEach(function (p) {
      if (!p.lat || !p.lng) return;
      var marker = new kakao.maps.Marker({
        map: map, position: new kakao.maps.LatLng(p.lat, p.lng),
        image: pinImage(p.status === "visited" ? "#f04452" : "#05a06d"),
      });
      kakao.maps.event.addListener(marker, "click", function () {
        openBubble(marker.getPosition(), "<b>" + p.name + "</b>"
          + (p.status === "visited" ? "<br>" + stars(p.rating)
             + (p.menu ? "<br>" + p.menu : "") : "<br>가보고 싶은 곳")
          + (p.place_url ? '<br><a href="#" data-u="' + p.place_url + '" data-n="'
             + String(p.name || "").replace(/["<>]/g, "") + '" '
             + 'onclick="return openPlace(this.dataset.u, this.dataset.n)">'
             + "상세보기 (사진·리뷰) →</a>" : ""));
      });
      myMarkers.push(marker);
    });
  }

  function renderList() {
    var list = $("pl-list");
    list.innerHTML = "";
    var subset = items.filter(function (p) { return p.status === tab; });
    var sort = $("pl-sort").value;
    if (sort === "rating") {
      subset = subset.slice().sort(function (a, b) {
        return (b.rating || 0) - (a.rating || 0);
      });
    } else if (sort === "name") {
      subset = subset.slice().sort(function (a, b) {
        return String(a.name).localeCompare(String(b.name), "ko");
      });
    }
    if (!subset.length) {
      list.textContent = tab === "wish"
        ? "저장된 곳이 없습니다. 위에서 검색해 추가해보세요."
        : "아직 다녀온 곳이 없습니다.";
      return;
    }
    subset.forEach(function (p) { list.appendChild(item(p)); });
  }

  function item(p) {
    var row = el("div", "pl-item");
    var head = el("div", "");
    head.appendChild(el("b", "", p.name));
    if (p.category) head.appendChild(el("span", "cat " + "cat-default", p.category));
    row.appendChild(head);
    if (p.status === "visited") {
      var meta = el("div", "pl-meta");
      meta.innerHTML = '<span class="pl-stars">' + stars(p.rating) + "</span>"
        + (p.visited_at ? ' · ' + p.visited_at : "");
      row.appendChild(meta);
      if (p.menu) row.appendChild(el("div", "pl-meta", "먹은 것: " + p.menu));
      if (p.note) row.appendChild(el("div", "pl-meta", p.note));
    }
    if (p.address) row.appendChild(el("div", "addr", p.address));
    var edit = null;
    row.addEventListener("click", function () {
      if (p.lat && p.lng && map) {
        map.panTo(new kakao.maps.LatLng(p.lat, p.lng));
      }
      if (edit) { edit.remove(); edit = null; return; }
      edit = buildEdit(p);
      row.appendChild(edit);
    });
    return row;
  }

  function buildEdit(p) {
    var box = el("div", "pl-edit");
    box.addEventListener("click", function (e) { e.stopPropagation(); });
    var rating = p.rating || 0;
    var starRow = el("div", "");
    var starBtns = [];
    for (var i = 1; i <= 5; i++) (function (n) {
      var b = el("button", "star-btn" + (n <= rating ? " on" : ""), "★");
      b.type = "button";
      b.addEventListener("click", function () {
        rating = n;
        starBtns.forEach(function (sb, idx) { sb.classList.toggle("on", idx < n); });
      });
      starBtns.push(b);
      starRow.appendChild(b);
    })(i);
    box.appendChild(starRow);
    var menu = el("input", "");
    menu.type = "text";
    menu.placeholder = "먹은 메뉴 (예: 등심 2인, 된장찌개)";
    menu.value = p.menu || "";
    var mr = el("div", "row"); mr.appendChild(menu); box.appendChild(mr);
    var note = el("input", "");
    note.type = "text";
    note.placeholder = "한줄평 (선택)";
    note.value = p.note || "";
    var nr = el("div", "row"); nr.appendChild(note); box.appendChild(nr);
    var btns = el("div", "row");
    var save = el("button", "pl-small", p.status === "wish" ? "다녀왔어요! 기록 저장" : "기록 수정");
    save.type = "button";
    save.addEventListener("click", function () {
      post("/api/places/" + p.id + "/update", {
        status: "visited", rating: rating, menu: menu.value, note: note.value,
      }).then(function (d) {
        if (!d.ok) { alert(d.error || "저장 실패"); return; }
        loadMine();
      });
    });
    btns.appendChild(save);
    if (p.status === "visited") {
      var back = el("button", "pl-small chip-save", "가고싶은 곳으로");
      back.type = "button";
      back.addEventListener("click", function () {
        post("/api/places/" + p.id + "/update", { status: "wish" }).then(loadMine);
      });
      btns.appendChild(back);
    }
    if (p.place_url) {
      var link = el("a", "pl-small chip chip-save", "상세보기 (사진·리뷰)");
      link.href = "#";
      link.addEventListener("click", function (ev) {
        ev.preventDefault();
        openPlace(p.place_url, p.name);
      });
      btns.appendChild(link);
    }
    var del = el("button", "link-btn", "삭제");
    del.type = "button";
    del.addEventListener("click", function () {
      if (!confirm('"' + p.name + '" 을(를) 삭제할까요?')) return;
      post("/api/places/" + p.id + "/delete").then(loadMine);
    });
    btns.appendChild(del);
    box.appendChild(btns);
    return box;
  }

  document.getElementById("pl-sort").addEventListener("change", renderList);
  document.getElementById("pl-tabs").addEventListener("click", function (e) {
    var a = e.target.closest("a[data-tab]");
    if (!a) return;
    e.preventDefault();
    tab = a.dataset.tab;
    this.querySelectorAll("a").forEach(function (x) { x.classList.toggle("on", x === a); });
    renderList();
  });
})();
</script>"""


@app.get("/places", response_class=HTMLResponse)
def places_page(request: Request):
    redirect = gate(request)
    if redirect:
        return redirect
    user = user_of(request)
    if not auth.is_admin(user):
        return RedirectResponse("/bid", status_code=302)
    js_key = os.environ.get("KAKAO_JS_KEY", "").strip()
    content = (PLACES_PAGE.replace("__KAKAO_KEY__", js_key)
               if js_key
               else PLACES_SETUP_CARD.replace("__BASE_URL__", auth.base_url()))
    return layout("맛집", icon("utensils", 20) + " 맛집", "/places",
                  content, user=user, admin=True)


@app.get("/api/places")
def places_list_api(request: Request):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        return {"ok": True, "items": places.list_places(user)}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/places")
def places_add_api(request: Request, body: dict = Body(...)):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        return {"ok": True, "item": places.add_place(user, body)}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/places/{place_id}/update")
def places_update_api(request: Request, place_id: int, body: dict = Body(...)):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        places.update_place(user, place_id, body)
        return {"ok": True}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/places/{place_id}/delete")
def places_delete_api(request: Request, place_id: int):
    user = _admin_user(request)
    if not user:
        return {"ok": False, "error": "권한이 없습니다."}
    try:
        places.delete_place(user, place_id)
        return {"ok": True}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.get("/login", response_class=HTMLResponse)
def login_page():
    if not auth.enabled():
        content = ('<div class="card"><p class="error">구글 로그인이 아직 설정되지 않았습니다. '
                   "Vercel 환경변수에 GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET을 추가하세요.</p></div>")
    else:
        content = f"""<div class="card" style="text-align:center;padding:56px 24px;max-width:420px;margin:9vh auto 0">
  <p style="margin:0 0 10px;font-weight:800;font-size:1.5rem;letter-spacing:-0.02em">One<b style="color:var(--accent)">AI</b>Gen</p>
  <p style="margin:0 0 4px;font-weight:700">회사 전용 서비스입니다</p>
  <p class="meta" style="margin:0 0 28px">구글 계정으로 로그인해주세요.</p>
  <a href="{auth.login_url()}"><button type="button" style="padding:13px 32px;font-size:1rem;border-radius:12px">Google 계정으로 로그인</button></a>
</div>"""
    return layout("로그인", "로그인", "", content)


@app.get("/auth/callback")
def auth_callback(code: str = Query(""), state: str = Query("")):
    if state.startswith("desktop."):
        from app import desktop_auth
        try:
            desktop_auth.read(state.removeprefix("desktop."), "state")
            if not code:
                raise ValueError("로그인이 취소됐어요. 앱에서 다시 로그인해주세요.")
            email = auth.handle_callback(code)
            target = desktop_auth.finish(state, email)
            return RedirectResponse(target, status_code=302, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
        except (ValueError, auth.AuthError):
            return HTMLResponse("앱 로그인을 완료하지 못했습니다. 앱에서 다시 시도하고 소유자 계정을 선택해주세요.", status_code=400)
    if not code:
        return RedirectResponse("/login", status_code=302)
    try:
        email = auth.handle_callback(code)
    except auth.AuthError as e:
        return HTMLResponse(layout("로그인 실패", "로그인",
            "", f'<div class="card"><p class="error">{esc(str(e))}</p></div>'))
    if not auth.allowed(email):
        return HTMLResponse(layout("접근 거부", "로그인", "",
            f'<div class="card"><p class="error">{esc(email)} 계정은 접근 권한이 없습니다. '
            "관리자에게 문의하세요.</p></div>"))
    response = RedirectResponse("/", status_code=302)
    response.set_cookie(
        auth.COOKIE_NAME, auth.make_session(email),
        max_age=auth.SESSION_MAX_AGE, httponly=True, secure=True, samesite="lax",
    )
    return response


@app.get("/logout")
def logout():
    response = RedirectResponse("/login", status_code=302)
    response.delete_cookie(auth.COOKIE_NAME)
    return response


@app.post("/api/desktop/start")
def desktop_start(body: dict = Body(...)):
    from app import desktop_auth
    try:
        url = desktop_auth.start(int(body.get("port", 0)), str(body.get("nonce", "")), str(body.get("challenge", "")))
        return JSONResponse({"url": url}, headers={"Cache-Control": "no-store"})
    except (ValueError, TypeError):
        return JSONResponse({"message": "앱 로그인 요청 또는 서버 설정을 확인해주세요."}, status_code=400)


@app.post("/api/desktop/token")
def desktop_token(body: dict = Body(...)):
    from app import desktop_auth
    try:
        token = desktop_auth.exchange(body.get("code", ""), body.get("verifier", ""))
        return JSONResponse({"token": token}, headers={"Cache-Control": "no-store"})
    except ValueError:
        return JSONResponse({"message": "앱 로그인을 다시 진행해주세요."}, status_code=401)


@app.post("/api/desktop/service")
def desktop_service_api(request: Request, body: dict = Body(...)):
    from app import desktop_auth, desktop_service
    user = desktop_auth.owner(request.headers.get("authorization", ""))
    if not user:
        return JSONResponse({"ok": False, "message": "앱에서 다시 로그인해주세요."}, status_code=401)
    try:
        result = desktop_service.dispatch(user, body.get("op"), body)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except (gmail.GmailError, store.StoreError, ValueError, TypeError, KeyError):
        return JSONResponse({"ok": False, "message": "사이트의 Google 연결·권한 또는 요청 내용을 확인해주세요. 처리 결과가 불확실하면 다시 실행하기 전에 사이트를 확인해주세요."}, status_code=400)


@app.post("/api/desktop/command")
def desktop_command(request: Request, body: dict = Body(...)):
    from app import desktop_auth, jarvis
    user = desktop_auth.owner(request.headers.get("authorization", ""))
    if not user:
        return JSONResponse({"ok": False, "message": "앱에서 다시 로그인해주세요."}, status_code=401)
    text = body.get("text")
    if not isinstance(text, str) or not text.strip() or len(text) > 250:
        return JSONResponse({"ok": False, "message": "명령을 1~250자로 입력해주세요."}, status_code=400)
    try:
        return JSONResponse(jarvis.command(user, text), headers={"Cache-Control": "no-store"})
    except (store.StoreError, ValueError):
        return JSONResponse({"ok": False, "message": "처리 결과를 확인하지 못했어요. 사이트에서 등록 여부를 확인해주세요."}, status_code=400)


@app.get("/favs", response_class=HTMLResponse)
def favs_page(request: Request):
    redirect = gate(request)
    if redirect:
        return redirect
    storage_note = ("로그인 계정에 저장되어 어느 기기에서나 보입니다."
                    if (store.enabled() and user_of(request))
                    else "현재 이 브라우저에 저장됩니다.")
    content = f"""<div class="card">
  <p class="meta" style="margin:2px 0">목록에서 ☆를 누르면 즐겨찾기에 저장됩니다. {storage_note}</p>
</div>""" + """
<div id="fav-list"></div>
<script>
window.renderFavs = function () {
  var box = document.getElementById("fav-list");
  var map = favs();
  var items = Object.values(map);
  if (!items.length) {
    box.innerHTML = '<p class="meta">저장된 공고가 없습니다.</p>';
    return;
  }
  items.sort(function (a, b) { return (a.e || "9999") < (b.e || "9999") ? -1 : 1; });
  var rows = items.map(function (it) {
    var cal = calUrl(it);
    return '<tr class="xrow" data-item="' + escHtml(JSON.stringify(it)) + '">'
      + '<td class="nowrap"><span class="cat cat-default">' + escHtml(it.s || "") + "</span></td>"
      + '<td class="title-cell"><a href="' + escHtml(it.u) + '" target="_blank">' + escHtml(it.t) + "</a></td>"
      + '<td class="nowrap">' + escHtml(it.o || "") + "</td>"
      + '<td class="date">' + escHtml(it.e || "-") + "</td>"
      + '<td class="nowrap">'
      + (cal ? '<a class="btn-outline" style="padding:4px 10px;font-size:0.8rem" href="' + escHtml(cal) + '" target="_blank">캘린더</a> ' : "")
      + '<button type="button" class="btn-outline fav-del" style="padding:4px 10px;font-size:0.8rem" data-u="' + escHtml(it.u) + '">삭제</button>'
      + "</td></tr>";
  }).join("");
  box.innerHTML = '<div class="table-wrap"><table><thead><tr>'
    + "<th>출처</th><th>공고명</th><th>기관</th><th>마감일</th><th>동작</th>"
    + "</tr></thead><tbody>" + rows + "</tbody></table></div>";
  box.querySelectorAll(".fav-del").forEach(function (btn) {
    btn.addEventListener("click", function (e) {
      e.stopPropagation();
      var map = favs(); delete map[btn.dataset.u]; saveFavs(map); window.renderFavs();
    });
  });
};
document.addEventListener("DOMContentLoaded", window.renderFavs);
</script>"""
    return layout("즐겨찾기", icon("star", 20) + " 즐겨찾기", "/favs", content, user=user_of(request),
                  admin=auth.is_admin(user_of(request)))


@app.get("/api/favs")
def get_favs_api(request: Request):
    email = user_of(request)
    if not email:
        return {"ok": False, "error": "로그인이 필요합니다."}
    if not store.enabled():
        return {"ok": False, "error": "서버 저장소가 설정되지 않았습니다."}
    try:
        return {"ok": True, "favs": store.get_favs(email)}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/favs")
def set_favs_api(request: Request, favs: dict = Body(...)):
    email = user_of(request)
    if not email:
        return {"ok": False, "error": "로그인이 필요합니다."}
    if not store.enabled():
        return {"ok": False, "error": "서버 저장소가 설정되지 않았습니다."}
    try:
        store.set_favs(email, favs)
        return {"ok": True}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/searches")
def list_searches_api(request: Request, page: str = Query("bid")):
    email = user_of(request)
    if not email:
        return {"ok": False, "error": "로그인이 필요합니다."}
    try:
        return {"ok": True, "items": searches.list_searches(email, page)}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/searches")
def add_search_api(request: Request, body: dict = Body(...)):
    email = user_of(request)
    if not email:
        return {"ok": False, "error": "로그인이 필요합니다."}
    try:
        item = searches.add_search(
            email, str(body.get("page") or ""), str(body.get("label") or ""),
            body.get("params") or {})
        return {"ok": True, "item": item}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/searches/{search_id}/delete")
def delete_search_api(request: Request, search_id: int):
    email = user_of(request)
    if not email:
        return {"ok": False, "error": "로그인이 필요합니다."}
    try:
        searches.delete_search(email, search_id)
        return {"ok": True}
    except store.StoreError as e:
        return {"ok": False, "error": str(e)}


@app.get("/summarize")
def summarize_endpoint(request: Request, u: str = Query("", max_length=500)):
    if auth.enabled() and not user_of(request):
        return {"ok": False, "error": "로그인이 필요합니다."}
    if not u:
        return {"ok": False, "error": "URL이 없습니다."}
    try:
        return {"ok": True, "summary": summarize.summarize_url(u)}
    except summarize.SummarizeError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


@app.get("/kakao", response_class=HTMLResponse)
def kakao_page():
    connected = kakao.refresh_token() is not None
    status = ("카카오 계정이 연결되어 있습니다. ✔" if connected
              else "아직 연결되지 않았습니다.")
    keywords = ", ".join(_notify_keywords()) or "(미설정 — NOTIFY_KEYWORDS 환경변수)"
    content = f"""<div class="card">
  <p style="margin:4px 0 12px"><b>카카오톡 알림 설정</b> — 새 공고가 뜨면 내 카카오톡으로 알림을 받습니다.</p>
  <p class="meta">상태: {status} · 알림 키워드: {esc(keywords)}</p>
  <p style="margin:14px 0 4px">
    <a href="{kakao.authorize_url()}"><button type="button">카카오 계정 연결하기</button></a>
    <a href="/kakao/test" style="margin-left:8px"><button type="button" style="background:var(--fill);border-color:transparent;color:var(--sub)">테스트 메시지 보내기</button></a>
  </p>
  <p class="meta" style="margin-top:12px">연결 후 발급되는 토큰을 Vercel 환경변수(KAKAO_REFRESH_TOKEN)에 넣으면
  매일 아침 8시에 신규 공고 알림이 발송됩니다.</p>
</div>"""
    return layout("카카오 알림 설정", "카카오톡 알림", "/kakao", content)


@app.get("/kakao/callback", response_class=HTMLResponse)
def kakao_callback(code: str = Query("")):
    if not code:
        return layout("카카오 연결 실패", "카카오톡 알림", "/kakao",
                      '<div class="card"><p class="error">인가 코드가 없습니다. 다시 시도해주세요.</p></div>')
    try:
        tokens = kakao.exchange_code(code)
        kakao.send_memo(
            "[OneAIGen] 카카오톡 알림 연결 성공! 이제 신규 공고 알림을 받을 수 있습니다.",
            access_token=tokens["access_token"],
        )
        sent_note = "테스트 메시지를 방금 카카오톡으로 보냈습니다. 확인해보세요!"
    except kakao.KakaoError as e:
        return layout("카카오 연결 실패", "카카오톡 알림", "/kakao",
                      f'<div class="card"><p class="error">{esc(str(e))}</p></div>')
    refresh = tokens.get("refresh_token", "")
    content = f"""<div class="card">
  <p style="margin:4px 0"><b>연결 성공!</b> {sent_note}</p>
  <p style="margin:14px 0 6px">마지막 단계 — 아래 토큰을 Vercel 환경변수에 추가하세요:</p>
  <p class="meta">이름: <b>KAKAO_REFRESH_TOKEN</b></p>
  <p style="word-break:break-all;background:var(--fill);border-radius:8px;padding:12px;font-size:0.85rem">{esc(refresh)}</p>
  <p class="meta">Vercel → Settings → Environment Variables → 추가 후 Redeploy 하면 매일 아침 알림이 활성화됩니다.</p>
</div>"""
    return layout("카카오 연결 완료", "카카오톡 알림", "/kakao", content)


@app.get("/kakao/test", response_class=HTMLResponse)
def kakao_test():
    try:
        kakao.send_memo("[OneAIGen] 테스트 메시지입니다. 알림 연동이 정상 작동 중입니다.")
        msg = '<p style="margin:4px 0">테스트 메시지를 보냈습니다. 카카오톡을 확인하세요.</p>'
    except kakao.KakaoError as e:
        msg = f'<p class="error">{esc(str(e))}</p>'
    return layout("카카오 테스트", "카카오톡 알림", "/kakao", f'<div class="card">{msg}</div>')


@app.get("/health")
def health():
    return {
        "ok": True,
        "key_set": get_service_key() is not None,
        "login": auth.enabled(),
        "store": store.enabled(),
        "ai": summarize.gemini_key() is not None,
        "kakao": kakao.refresh_token() is not None,
        "db": migrations.db_status(),
    }
