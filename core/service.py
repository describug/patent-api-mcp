"""업무 단위 조회. 캐시·한도·응답 틀을 여기서 처리한다.

MCP를 모르는 계층이다. server.py(로컬 MCP)와 B단계 원격 서버가 같은 PatentService를 쓴다.
모든 메서드는 같은 바깥 틀의 dict를 돌려준다:
  성공: {"ok": True, "source", "query", "cached", "data", "notes"}
  실패: {"ok": False, "source", "query", "error": {"code", "message"}, "notes"}
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime
from typing import Any, Awaitable, Callable

import httpx

from . import errors as E
from .cache import Cache
from .config import Settings
from .errors import PatentApiError, scrub
from . import kipris_docs as KD
from . import kipris_ds as DS
from . import kipris_tm as TM
from . import pdf as PDF
from .kipris import NOT_SUBSCRIBED_CODES, KiprisClient, image_ext
from .kipris import SOURCE as KIPRIS
from .numbers import (
    OpsReference,
    format_kr_application,
    format_kr_registration,
    jp_era_candidates,
    kind_fallback,
    normalize_kr_application_any,
    normalize_kr_application_number,
    normalize_kr_ds_number,
    normalize_kr_registration_any,
    normalize_kr_registration_number,
    normalize_kr_tm_number,
    normalize_ops_number,
)
from .ops import SEARCH_MAX_RANGE, SEARCH_MAX_TOTAL, OpsClient, build_cql, images_throttle, section_range, throttle_state
from .ops import SOURCE as OPS
from .products import BY_KEY as PRODUCTS
from .products import PRODUCTS as PRODUCT_LIST
from .quota import NOT_SUBSCRIBED, SUBSCRIBED, Quota

log = logging.getLogger("patent_api")

NO_DATA_NOTE = "해당 번호의 자료 없음"
RECENT_PUBLICATION_NOTE = (
    "공개 직후(대략 1~2주)에는 OPS 공개 문헌 자료(published-data)에 아직 없을 수 있습니다. "
    "ep_register로 EP Register의 진행 상태·공개 여부를 확인하세요."
)
JP_ERA_NOTE = "2000년 이전 일본 번호는 연호(S 쇼와·H 헤이세이)를 붙여 보세요(예: JPS60012345A, JPH10123456A)."
EXAM_KINDS = ("opinion", "rejection", "allowance")
EXAM_SERVICES = {
    "opinion": "IntermediateDocumentOPService",
    "rejection": "IntermediateDocumentREService",
    "allowance": "IntermediateDocumentRGService",
}
DEADLINE_WARNING = (
    "참고용입니다 — 공식 기한관리를 대체할 수 없습니다. 지정기간 연장·대응 완료 여부는 반영되지 않을 수 있으니 "
    "특허로·사내 기한관리로 반드시 확인하세요."
)
TEXT_SECTIONS = ("claims", "description", "abstract")
SEARCH_MAX_ROWS = 50
SEARCH_NO_RESULT_NOTE = "검색 결과 없음(자료 없음)"
TM_PARTS = ("auto", "registration", "publication", "image")
TM_GAZETTES = {
    # part: (KIPRIS 오퍼레이션, openapi/rest 여부, 이름, 파일 이름 꼬리)
    "registration": ("trademarkRegGazetteInfo", True, "등록공고상표공보", "TM_registration"),
    "publication": ("getAnnFullTextInfoSearch", False, "출원공고상표공보", "TM_publication"),
}
TM_MAX_GOODS = 200
DS_PARTS = ("auto", "registration", "opening", "image")
DS_GAZETTES = {
    # part: (KIPRIS 오퍼레이션(openapi/rest), 이름, 파일 이름 꼬리)
    "registration": ("designRegistrationGazetteInfo", "등록디자인공보", "DS_registration"),
    "opening": ("designOpeningGazetteInfo", "공개디자인공보", "DS_opening"),
}
_CACHE_MISS = object()


def envelope_ok(source: str, query: dict, data: Any, *, cached: bool = False, notes: list[str] | None = None) -> dict:
    return {"ok": True, "source": source, "query": query, "cached": cached, "data": data, "notes": notes or []}


def envelope_error(source: str, query: dict, code: str, message: str, notes: list[str] | None = None) -> dict:
    return {"ok": False, "source": source, "query": query, "error": {"code": code, "message": message}, "notes": notes or []}


def truncate_text(text: str, limit: int) -> tuple[str, bool]:
    if limit <= 0 or len(text) <= limit:
        return text, False
    cut = text.rfind("\n", 0, limit)
    if cut < limit * 0.8:
        cut = limit
    return text[:cut].rstrip(), True


def _yyyymmdd(value: str | None, label: str) -> str | None:
    if not value:
        return None
    digits = "".join(ch for ch in value if ch.isdigit())
    if len(digits) != 8:
        raise PatentApiError(E.INVALID_INPUT, f"{label}은 YYYY-MM-DD 형식이어야 합니다(입력: {value}).")
    return digits


class PatentService:
    def __init__(
        self,
        settings: Settings,
        *,
        http: httpx.AsyncClient | None = None,
        cache: Cache | None = None,
        quota: Quota | None = None,
    ):
        self.settings = settings
        self.http = http or httpx.AsyncClient(timeout=settings.http_timeout, follow_redirects=True)
        self.cache = cache or Cache(settings.cache_path)
        self.quota = quota or Quota(
            settings.cache_path,
            kipris_monthly_limit=settings.kipris_monthly_limit,
            kipris_warn_at=settings.kipris_warn_at,
        )
        key_hint = settings.key_hint()
        self.kipris = KiprisClient(
            settings.kipris_service_key,
            base_url=settings.kipris_base_url,
            http=self.http,
            on_call=self.quota.record_kipris_call,
            key_hint=key_hint,
            rest_base_url=settings.kipris_rest_base_url,
        )
        self._sleep = asyncio.sleep  # OPS 이미지 속도 조절(테스트에서 바꿔 끼움)
        self.ops = OpsClient(
            settings.epo_consumer_key,
            settings.epo_consumer_secret,
            base_url=settings.ops_base_url,
            http=self.http,
            on_headers=self.quota.record_ops_headers,
            key_hint=key_hint,
        )

    async def aclose(self) -> None:
        await self.http.aclose()

    # --- 공통 실행 틀 ---------------------------------------------------

    async def _run(
        self,
        *,
        source: str,
        tool: str,
        query: dict,
        cache_params: dict | None,
        ttl: int,
        fetch: Callable[[], Awaitable[Any]],
        kipris: bool = False,
        product: str | None = None,
    ) -> tuple[dict, Any]:
        """캐시 확인 → 한도 확인 → 호출 → 캐시 저장. (envelope, data) 를 돌려준다.

        data는 후처리(잘라내기 등)를 위해 따로 돌려준다. envelope["data"]는 호출한 쪽이 채운다.
        """
        data, cached, notes = await self._fetch(
            tool=tool, cache_params=cache_params, ttl=ttl, fetch=fetch,
            product=(product or "publication") if kipris else None,
        )
        if data is None:
            notes.append(NO_DATA_NOTE)
        return envelope_ok(source, query, None, cached=cached, notes=notes), data

    async def _fetch(
        self,
        *,
        tool: str,
        cache_params: dict | None,
        ttl: int,
        fetch: Callable[[], Awaitable[Any]],
        product: str | None = None,
    ) -> tuple[Any, bool, list[str]]:
        """(data, cached, notes). product가 있으면 KIPRIS 호출: 한도·상품 신청 상태를 함께 다룬다."""
        notes: list[str] = []
        if cache_params is not None:
            hit = self.cache.get(tool, cache_params, _CACHE_MISS)
            if hit is not _CACHE_MISS:
                return hit, True, notes
        if product:
            self.kipris.require_key()
            remembered = self.quota.product_status(product, self.settings.kipris_service_key)
            if remembered and remembered["active"]:
                raise self._not_subscribed(product, remembered.get("detail"), remembered=remembered)
            self.quota.check_kipris()
            try:
                data = await fetch()
            except PatentApiError as e:
                if e.upstream_code in NOT_SUBSCRIBED_CODES:
                    self.quota.set_product_status(product, NOT_SUBSCRIBED, self.settings.kipris_service_key, e.upstream_code)
                    raise self._not_subscribed(product, e.upstream_code, original=e) from None
                raise
            self.quota.set_product_status(product, SUBSCRIBED, self.settings.kipris_service_key)
            warn = self.quota.kipris_warning()
            if warn:
                notes.append(warn)
        else:
            data = await fetch()
        if cache_params is not None:
            # '자료 없음'은 곧 바뀔 수 있으므로 하루만 기억한다.
            self.cache.set(tool, cache_params, data, ttl if data is not None else min(ttl, 86400))
        return data, False, notes

    def _not_subscribed(
        self, product: str, upstream_code: str | None, *, original: PatentApiError | None = None, remembered: dict | None = None
    ) -> PatentApiError:
        """상품 미신청(이용기간 없음·접근 거부) 안내 오류를 만든다."""
        name = PRODUCTS[product].name
        tail = ""
        if remembered:
            tail = (
                f" ({remembered['checkedAt'][:16].replace('T', ' ')}에 확인한 결과를 하루 동안 기억해 KIPRIS를 다시 부르지 않았습니다. "
                "방금 신청했다면 quota_status를 recheck_products=true로 불러 기록을 지운 뒤 다시 조회하세요.)"
            )
        if product == "publication" and original is not None:
            # 기본 상품은 키 오류와 겹치므로 기존 안내(AUTH_FAILED 등)를 그대로 쓴다.
            return PatentApiError(original.code, original.message + tail, upstream_code=upstream_code)
        code_txt = f"KIPRIS resultCode {upstream_code}" if upstream_code else "KIPRIS 응답"
        msg = (
            f"KIPRIS Plus에서 Open API '{name}' 상품을 신청하지 않았거나 이용기간이 끝난 것으로 보입니다({code_txt}). "
            f"plus.kipris.or.kr > 데이터 신청 > Open API에서 '{name}'을 무료 플랜으로 신청하면 바로 쓸 수 있습니다"
            "(이용기간은 그해 12월 31일까지, 월 호출 한도는 신청한 상품 전체 합산)."
        )
        if upstream_code in ("30", "101") and not self.quota.any_product_subscribed(self.settings.kipris_service_key):
            msg += " 다른 KIPRIS 도구도 같은 오류라면 인증키(KIPRIS_SERVICE_KEY)가 맞는지도 확인하세요."
        if product == "publication":
            return PatentApiError(E.AUTH_FAILED, msg + tail, upstream_code=upstream_code)
        return PatentApiError(E.PRODUCT_NOT_SUBSCRIBED, msg + tail, upstream_code=upstream_code)

    async def _guard(self, source: str, query: dict, body: Callable[[], Awaitable[dict]]) -> dict:
        try:
            return await body()
        except PatentApiError as e:
            env = envelope_error(source, query, e.code, scrub(e.message, self.settings.secrets()))
            if e.candidates:
                env["error"]["candidates"] = e.candidates
            return env
        except Exception as e:  # 예상하지 못한 오류도 틀을 지켜 돌려준다
            log.exception("unexpected error")
            msg = scrub(f"예상하지 못한 내부 오류: {type(e).__name__}: {e}", self.settings.secrets())
            return envelope_error(source, query, E.UPSTREAM_ERROR, msg)

    def _ops_ref(self, number: str, number_type: str | None) -> OpsReference:
        return normalize_ops_number(number, number_type or None)  # type: ignore[arg-type]

    @staticmethod
    def _kind_note(env: dict, ref: OpsReference) -> None:
        if ref.kind_assumed:
            env["notes"].append(f"종류코드가 없어 {ref.kind}로 보고 조회했습니다({ref.display}). 다른 종류면 종류코드를 붙여 주세요.")

    async def _run_ops(
        self,
        *,
        tool: str,
        query: dict,
        ref: OpsReference,
        ttl: int,
        fetch: Callable[[OpsReference], Awaitable[Any]],
        cache_extra: dict | None = None,
    ) -> tuple[dict, Any, OpsReference]:
        """OPS 번호 조회 공통 틀. (envelope, data, 실제로 찾은 번호)를 돌려준다.

        자료 없음이면 한 번씩만 다시 묻는다.
        1) 연호 없이 적은 2000년 이전 일본 번호(JP58123456A) → 연호를 붙인 후보(JPS58123456A)
        2) 넣은 종류코드(EP…A1)가 없는 경우 → 종류코드 없이(epodoc). 실제로 있는 종류코드를 notes에 적는다.
        그래도 없으면 EP·WO는 공개 직후일 수 있다고, 일본 구번호는 연호를 붙여 보라고 안내한다.
        """
        extra = cache_extra or {}
        env, data = await self._run(
            source=OPS, tool=tool, query=query, cache_params={"ref": ref.path(), **extra}, ttl=ttl, fetch=lambda: fetch(ref)
        )
        used = ref

        async def retry(alt: OpsReference) -> bool:
            nonlocal data, used
            got, cached, notes = await self._fetch(
                tool=tool, cache_params={"ref": alt.path(), **extra}, ttl=ttl, fetch=lambda: fetch(alt)
            )
            if got is None:
                return False
            data, used = got, alt
            env["cached"] = env["cached"] and cached
            env["notes"] = [n for n in env["notes"] if n != NO_DATA_NOTE] + notes
            query["retriedAs"] = f"{alt.input_format}:{alt.ops_number}"
            return True

        if data is None:
            for alt in jp_era_candidates(ref):
                if await retry(alt):
                    env["notes"].append(
                        f"{ref.display}는 자료 없음이라 연호를 붙인 {alt.display}로 조회했습니다"
                        "(2000년 이전 일본 번호는 연호 S·H를 붙여 씁니다)."
                    )
                    break
        if data is None:
            alt = kind_fallback(ref)
            if alt and await retry(alt):
                kinds = await self._kinds_of(alt)
                have = f"같은 번호로 {', '.join(kinds)}가 있습니다" if kinds else "같은 번호의 다른 공보가 있습니다"
                env["notes"].append(
                    f"입력한 종류코드 {ref.kind}인 문헌({ref.display})은 없고, {have}. 종류코드 없이({alt.display}) 조회한 결과입니다."
                )
        if data is None:
            if jp_era_candidates(ref):
                env["notes"].append(JP_ERA_NOTE)
            if ref.country in ("EP", "WO"):
                env["notes"].append(RECENT_PUBLICATION_NOTE)
        return env, data, used

    async def _kinds_of(self, ref: OpsReference) -> list[str]:
        """같은 번호로 OPS에 있는 종류코드(A2, A3, B1 …). 서지 조회 1회(캐시 공유), 실패하면 빈 목록."""
        try:
            biblio, _, _ = await self._fetch(
                tool="ep_biblio", cache_params={"ref": ref.path()}, ttl=self.settings.ttl_biblio, fetch=lambda: self.ops.biblio(ref)
            )
        except PatentApiError:
            return []
        kinds: list[str] = []
        for doc in (biblio or {}).get("documents", []):
            if doc.get("country") == ref.country and doc.get("docNumber") == ref.number and doc.get("kind") not in (None, *kinds):
                kinds.append(doc["kind"])
        return kinds

    # --- 도구 -----------------------------------------------------------

    async def kr_biblio(self, application_number: str, include_claims: bool = False, include_history: bool = False) -> dict:
        query: dict[str, Any] = {"input": application_number}

        async def body() -> dict:
            digits = normalize_kr_application_number(application_number)
            query.clear()
            query.update({"applicationNumber": digits})
            env, data = await self._run(
                source=KIPRIS,
                tool="kr_biblio",
                query=query,
                cache_params={"applicationNumber": digits},
                ttl=self.settings.ttl_biblio,
                fetch=lambda: self.kipris.biblio_detail(digits),
                kipris=True,
            )
            if data is None:
                env["notes"].append(
                    f"{format_kr_application(digits)}을(를) 출원번호로 조회했습니다. "
                    "공개번호를 넣은 것이라면 ep_biblio에 'KR 공개번호 A' 형식으로 조회하세요."
                )
                return env
            data = dict(data)
            if not include_claims:
                if data.get("claims"):
                    env["notes"].append(f"청구항 {len(data['claims'])}개 생략(include_claims=true로 볼 수 있음)")
                data.pop("claims", None)
            else:
                claims_text = "\n".join(data.get("claims") or [])
                claims_text, cut = truncate_text(claims_text, self.settings.max_text_chars)
                if cut:
                    data["claims"] = claims_text.split("\n")
                    env["notes"].append(f"청구항이 길어 {self.settings.max_text_chars}자에서 잘랐습니다.")
            if not include_history:
                data.pop("history", None)
            env["data"] = data
            return env

        return await self._guard(KIPRIS, query, body)

    async def kr_search(
        self,
        keyword: str | None = None,
        title: str | None = None,
        applicant: str | None = None,
        ipc: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        include_utility: bool = True,
        page: int = 1,
        page_size: int = 20,
    ) -> dict:
        query: dict[str, Any] = _drop_empty(
            {
                "keyword": keyword,
                "title": title,
                "applicant": applicant,
                "ipc": ipc,
                "dateFrom": date_from,
                "dateTo": date_to,
                "includeUtility": include_utility,
                "page": page,
                "pageSize": page_size,
            }
        )

        async def body() -> dict:
            if not any(v and str(v).strip() for v in (keyword, title, applicant, ipc)):
                raise PatentApiError(E.INVALID_INPUT, "keyword, title, applicant, ipc 중 하나는 넣어야 합니다.")
            p = max(int(page or 1), 1)
            rows = min(max(int(page_size or 20), 1), SEARCH_MAX_ROWS)
            d_from, d_to = _yyyymmdd(date_from, "date_from"), _yyyymmdd(date_to, "date_to")
            date_range = None
            if d_from or d_to:
                date_range = f"{d_from or '19480101'}~{d_to or '20991231'}"
            params = _drop_empty(
                {
                    "word": (keyword or "").strip() or None,
                    "inventionTitle": (title or "").strip() or None,
                    "applicant": (applicant or "").strip() or None,
                    "ipcNumber": (ipc or "").strip() or None,
                    "applicationDate": date_range,
                    "patent": "true",
                    "utility": "true" if include_utility else "false",
                    "pageNo": p,
                    "numOfRows": rows,
                    "sortSpec": "AD",
                    "descSort": "true",
                }
            )
            query["page"], query["pageSize"] = p, rows
            env, data = await self._run(
                source=KIPRIS,
                tool="kr_search",
                query=query,
                cache_params=params,
                ttl=self.settings.ttl_search,
                fetch=lambda: self.kipris.advanced_search(params),
                kipris=True,
            )
            if data is None:
                env["notes"] = [n if n != NO_DATA_NOTE else "검색 결과 없음" for n in env["notes"]]
            else:
                total = data.get("totalCount", 0)
                if total > p * rows:
                    env["notes"].append(f"전체 {total}건 중 {p}쪽({rows}건씩)입니다. page를 올려 다음 쪽을 볼 수 있습니다.")
            env["data"] = data
            return env

        return await self._guard(KIPRIS, query, body)

    async def ep_biblio(self, number: str, number_type: str | None = None) -> dict:
        query: dict[str, Any] = {"input": number}

        async def body() -> dict:
            ref = self._ops_ref(number, number_type)
            query.update(ref.to_query())
            env, data, _ = await self._run_ops(
                tool="ep_biblio", query=query, ref=ref, ttl=self.settings.ttl_biblio, fetch=self.ops.biblio
            )
            self._kind_note(env, ref)
            if data is None and not ref.kind:
                env["notes"].append("종류코드(A1, B1 등)를 붙여 다시 조회하면 찾을 수도 있습니다.")
            env["data"] = data
            return env

        return await self._guard(OPS, query, body)

    async def ep_search(
        self,
        keywords: str | None = None,
        title: str | None = None,
        applicant: str | None = None,
        inventor: str | None = None,
        ipc: str | None = None,
        cpc: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        countries: list[str] | None = None,
        cql: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> dict:
        query: dict[str, Any] = _drop_empty(
            {
                "keywords": keywords,
                "title": title,
                "applicant": applicant,
                "inventor": inventor,
                "ipc": ipc,
                "cpc": cpc,
                "dateFrom": date_from,
                "dateTo": date_to,
                "countries": countries or None,
                "cql": cql,
                "page": page,
                "pageSize": page_size,
            }
        )

        async def body() -> dict:
            fields = (keywords, title, applicant, inventor, ipc, cpc, date_from, date_to)
            has_fields = any(v and str(v).strip() for v in fields) or any((c or "").strip() for c in countries or [])
            raw = " ".join((cql or "").split())
            if raw and has_fields:
                raise PatentApiError(E.INVALID_INPUT, "cql을 넣었으면 나머지 검색 항목(keywords, applicant, date_from 등)은 비워 둡니다. 둘 중 하나만 씁니다.")
            if raw:
                if len(raw) > 2000:
                    raise PatentApiError(E.INVALID_INPUT, "cql이 너무 깁니다(2000자 이하).")
                expr = raw
            else:
                expr = build_cql(
                    keywords=keywords, title=title, applicant=applicant, inventor=inventor, ipc=ipc, cpc=cpc,
                    date_from=date_from, date_to=date_to, countries=countries,
                )
            p = max(int(page or 1), 1)
            size = min(max(int(page_size or 20), 1), SEARCH_MAX_RANGE)
            begin = (p - 1) * size + 1
            if begin > SEARCH_MAX_TOTAL:
                raise PatentApiError(
                    E.INVALID_INPUT,
                    f"EPO OPS는 검색 결과 앞 {SEARCH_MAX_TOTAL}건까지만 보여 줍니다({p}쪽은 {begin}번째부터). 조건을 좁혀 다시 검색하세요.",
                )
            end = min(begin + size - 1, SEARCH_MAX_TOTAL)
            query.update({"cql": expr, "page": p, "pageSize": size})
            env, data = await self._run(
                source=OPS,
                tool="ep_search",
                query=query,
                cache_params={"cql": expr, "range": f"{begin}-{end}"},
                ttl=self.settings.ttl_search,
                fetch=lambda: self.ops.search(expr, begin, end),
            )
            if not env["cached"]:
                state = throttle_state(self.ops.last_headers, "search")
                if state and state[0] in ("yellow", "red", "black"):
                    env["notes"].append(
                        f"EPO OPS 검색 서비스가 붐빕니다(search={state[0]}, 지금은 분당 {state[1]}회까지). "
                        "검색을 연달아 부르지 말고 간격을 두세요. 한도를 넘으면 잠시 막힙니다."
                    )
            if data is None:
                env["notes"] = [n if n != NO_DATA_NOTE else SEARCH_NO_RESULT_NOTE for n in env["notes"]]
                if p > 1:
                    env["notes"].append(f"{p}쪽({begin}번째부터)이 전체 결과 수를 넘었을 수 있습니다. page=1로 전체 건수를 확인하세요.")
                env["data"] = None
                return env
            data = _drop_empty({"totalCount": data.get("totalCount"), "cql": expr, "range": data.get("range"), "items": data.get("items")})
            total = data.get("totalCount", 0)
            reachable = min(total, SEARCH_MAX_TOTAL)
            if total > SEARCH_MAX_TOTAL:
                env["notes"].append(
                    f"전체 {total}건{'(10000건 이상은 10000으로 표시)' if total >= 10000 else ''}입니다. "
                    f"EPO OPS는 앞 {SEARCH_MAX_TOTAL}건까지만 볼 수 있으니 출원인·IPC·기간·국가로 조건을 좁히세요."
                )
            if end < reachable:
                env["notes"].append(
                    f"{begin}~{end}번째({p}쪽, {size}건씩)입니다. page={p + 1}로 다음 쪽을 볼 수 있습니다."
                )
            env["data"] = data
            return env

        return await self._guard(OPS, query, body)

    async def ep_text(
        self,
        number: str,
        section: str = "claims",
        lang: str | None = None,
        max_chars: int | None = None,
    ) -> dict:
        query: dict[str, Any] = {"input": number, "section": section}

        async def body() -> dict:
            if section not in TEXT_SECTIONS:
                raise PatentApiError(E.INVALID_INPUT, "section은 claims, description, abstract 중 하나여야 합니다.")
            ref = self._ops_ref(number, None)
            if ref.ref_type != "publication":
                raise PatentApiError(E.INVALID_INPUT, "원문은 공개·등록번호로만 조회할 수 있습니다.")
            query.update(ref.to_query())
            if lang:
                query["lang"] = lang
            lang_norm = lang.strip().lower() if lang else None
            env, data, used = await self._run_ops(
                tool="ep_text",
                query=query,
                ref=ref,
                ttl=self.settings.ttl_text,
                fetch=lambda r: self.ops.fulltext(r, section, lang_norm),
                cache_extra={"section": section, "lang": lang_norm},
            )
            self._kind_note(env, ref)
            if data is not None and ref.kind and not used.kind:
                env["notes"].append("종류코드 없이 조회하면 어느 공보의 원문을 줄지는 OPS가 정합니다. 특정 공보의 원문이 필요하면 위 종류코드 중 하나를 붙여 다시 조회하세요.")
            if data is None:
                env["notes"].append(
                    "OPS 원문(청구항·명세서)은 EP·WO와 일부 국가만 제공합니다. "
                    + ("종류코드(A1, B1 등)를 붙여 다시 조회해 보세요. " if not ref.kind else "")
                    + "다른 패밀리 구성원(EP·WO)을 family로 찾아 조회해 보세요."
                )
                env["data"] = None
                return env
            data = dict(data)
            paragraphs = data.pop("paragraphs", [])
            text = "\n".join(paragraphs)
            limit = self.settings.max_text_chars if not max_chars else min(max(int(max_chars), 1000), 100000)
            text, cut = truncate_text(text, limit)
            data["section"] = section
            data["length"] = len("\n".join(paragraphs))
            data["text"] = text
            data["truncated"] = cut
            if cut:
                env["notes"].append(f"원문이 길어 {limit}자에서 잘랐습니다(전체 {data['length']}자). max_chars로 늘릴 수 있습니다(최대 100000).")
            if lang_norm and (data.get("lang") or "").lower() != lang_norm:
                env["notes"].append(f"요청한 언어({lang})가 없어 {data.get('lang')}로 돌려줍니다.")
            env["data"] = data
            return env

        return await self._guard(OPS, query, body)

    async def family(self, number: str, number_type: str | None = None) -> dict:
        query: dict[str, Any] = {"input": number}

        async def body() -> dict:
            ref = self._ops_ref(number, number_type)
            query.update(ref.to_query())
            env, data, _ = await self._run_ops(
                tool="family", query=query, ref=ref, ttl=self.settings.ttl_family, fetch=self.ops.family
            )
            self._kind_note(env, ref)
            env["data"] = data
            return env

        return await self._guard(OPS, query, body)

    async def legal_status(self, number: str, number_type: str | None = None) -> dict:
        query: dict[str, Any] = {"input": number}

        async def body() -> dict:
            ref = self._ops_ref(number, number_type)
            query.update(ref.to_query())
            env, data, _ = await self._run_ops(
                tool="legal_status", query=query, ref=ref, ttl=self.settings.ttl_legal, fetch=self.ops.legal
            )
            self._kind_note(env, ref)
            if data is None:
                env["notes"].append("OPS(INPADOC)에 법적 상태 이벤트가 없습니다. 한국 출원은 kr_biblio(include_history=true)로도 확인할 수 있습니다.")
            env["data"] = data
            return env

        return await self._guard(OPS, query, body)

    # --- EP Register ---------------------------------------------------

    async def ep_register(self, number: str, number_type: str | None = None, max_items: int = 20) -> dict:
        query: dict[str, Any] = {"input": number}

        async def body() -> dict:
            raw = number
            if isinstance(number, str) and re.fullmatch(r"\d{8}(\s*\.\s*\d)?", number.strip()):
                raw = "EP" + number.strip()  # 국가코드 없는 EP 출원번호(26123456.7)
            try:
                ref = self._ops_ref(raw, number_type)
            except PatentApiError as e:
                # EP 8자리(검증숫자 포함 26123456.7)는 Register에서는 출원번호뿐이다(공개번호는 7자리).
                if e.code != E.AMBIGUOUS_NUMBER or not re.match(r"\s*EP", raw.strip().upper()):
                    raise
                ref = self._ops_ref(raw, "application")
            if ref.country == "EP":
                epodoc = f"EP{ref.number}"
            elif ref.country == "WO" and ref.ref_type == "publication":
                epodoc = f"WO{ref.number}"  # 유럽 단계에 들어온 PCT(Euro-PCT)
            else:
                raise PatentApiError(
                    E.INVALID_INPUT,
                    "EP Register는 EP 출원번호(예: 26123456.7, EP26123456)·EP 공개번호(예: EP4123456) "
                    "또는 유럽 단계에 들어온 WO 공개번호만 조회합니다.",
                )
            items = min(max(int(max_items or 20), 1), 200)
            query.clear()
            query.update({"input": number, "type": ref.ref_type, "ops": f"register:{ref.ref_type}/epodoc/{epodoc}", "maxItems": items})
            env, data = await self._run(
                source=OPS,
                tool="ep_register",
                query=query,
                cache_params={"type": ref.ref_type, "number": epodoc, "maxItems": items},
                ttl=self.settings.ttl_register,
                fetch=lambda: self.ops.register(ref.ref_type, epodoc, items),
            )
            if data is None:
                env["notes"].append(
                    "EP Register에 없는 번호입니다. EP 출원번호(EP26123456)·공개번호(EP4123456)인지 확인하세요."
                    if ref.country == "EP" else "EP Register에 없는 번호입니다(유럽 단계에 들어오지 않은 PCT일 수 있음)."
                )
                env["data"] = None
                return env
            mailed = [r for r in data.get("searchReports", []) if r.get("mailed") or r.get("publishedWith")]
            if mailed and not data.get("citations"):
                env["notes"].append(
                    "검색보고서는 나왔는데 인용문헌이 비어 있습니다. OPS Register에는 인용문헌이 늦게 들어올 수 있으니 "
                    "register.epo.org에서 확인하세요."
                )
            for key, total_key in (("proceduralSteps", "proceduralStepsTotal"), ("events", "eventsTotal")):
                if data.get(total_key, 0) > len(data.get(key, [])):
                    env["notes"].append(f"{key}는 최근 {items}건만 담았습니다(전체 {data[total_key]}건). max_items로 늘릴 수 있습니다.")
            env["notes"].append(
                "응답 기한은 계산하지 않았습니다(Register에 있는 일자만 그대로). "
                "서류 원문(검색보고서·심사 통지 등)은 OPS가 제공하지 않습니다 — 대리인 보고 첨부본을 쓰세요."
            )
            env["data"] = data
            return env

        return await self._guard(OPS, query, body)

    # --- 공보 원본 PDF -------------------------------------------------

    async def pdf_download(
        self,
        number: str,
        part: str = "full",
        save_dir: str | None = None,
        label: str | None = None,
        max_pages: int | None = None,
    ) -> dict:
        query: dict[str, Any] = _drop_empty({"input": number, "part": part, "label": label})

        async def body() -> dict:
            if part not in PDF.PARTS:
                raise PatentApiError(E.INVALID_INPUT, "part는 full(전문) 또는 drawings(도면만)입니다.")
            tag = PDF.clean_label(label)
            root = PDF.allowed_root(self.settings.pdf_allowed_dir)
            directory = PDF.resolve_save_dir(save_dir, self.settings.pdf_allowed_dir)
            ref = self._pdf_ref(number)
            query.update(ref.to_query())
            query["saveDir"] = str(directory)
            notes: list[str] = []
            if ref.kind_assumed:
                notes.append(f"종류코드가 없어 {ref.kind}로 보고 받았습니다({ref.display}). 다른 종류면 종류코드를 붙여 주세요.")
            limit = int(max_pages) if max_pages else self.settings.pdf_max_pages

            # 종류코드를 알면 아무것도 부르기 전에 같은 이름의 파일부터 본다.
            if ref.kind:
                first = KIPRIS if ref.country == "KR" and part == "full" else OPS
                done = self._pdf_existing(directory, PDF.file_name(tag, ref.display, part), part, query, notes, first)
                if done:
                    return done
            if ref.country == "KR" and part == "full" and ref.kind:
                got = await self._kr_fulltext_pdf(ref, notes)
                if got is not None:
                    data, url = got
                    return self._pdf_saved(KIPRIS, directory, root, PDF.file_name(tag, ref.display, part), data, part, query, notes,
                                           {"publicationNumber": ref.display, "sourceUrl": url})
            return await self._ops_pdf(ref, part, tag, directory, root, limit, query, notes)

        try:
            ref0 = self._pdf_ref(number)
            source = KIPRIS if ref0.country == "KR" and part == "full" else OPS
        except PatentApiError:
            source = OPS
        return await self._guard(source, query, body)

    def _pdf_ref(self, number: str) -> OpsReference:
        try:
            ref = normalize_ops_number(number, None)
        except PatentApiError as e:
            if e.code == E.AMBIGUOUS_NUMBER and "출원번호인지 공개번호인지" in e.message:
                raise PatentApiError(
                    E.AMBIGUOUS_NUMBER,
                    f"'{number}'는 한국 출원번호와 공개번호가 같은 모양이라 알 수 없습니다. "
                    "공개번호면 종류코드를 붙여 주세요(예: KR 10-2011-0040179 A). 등록번호는 KR 10-1234567 B1 모양입니다.",
                ) from None
            raise
        if ref.ref_type != "publication":
            raise PatentApiError(E.INVALID_INPUT, "공보 원본은 공개·등록번호로만 받을 수 있습니다.")
        return ref

    def _pdf_existing(self, directory, name: str, part: str, query: dict, notes: list[str], source: str = OPS) -> dict | None:
        path = directory / name
        if not path.exists():
            return None
        info: dict[str, Any] = {"path": str(path), "part": part, "alreadyExists": True}
        try:
            data = path.read_bytes()
            if PDF.is_pdf(data):
                info.update(PDF.describe(data))
        except OSError:
            pass
        notes.append("같은 이름의 파일이 이미 있어 받지 않았습니다(덮어쓰지 않음). 기존 파일 경로를 돌려줍니다. 다시 받으려면 그 파일을 옮기거나 지우세요.")
        return envelope_ok(source, query, info, cached=True, notes=notes)

    def _pdf_saved(self, source: str, directory, root, name: str, data: bytes, part: str, query: dict, notes: list[str], extra: dict) -> dict:
        try:
            path = PDF.save_new(directory, name, data, root)
        except FileExistsError:
            return self._pdf_existing(directory, name, part, query, notes, source) or envelope_ok(source, query, None, notes=notes)
        info = {"path": str(path), "source": "KIPRIS" if source == KIPRIS else "OPS", "part": part, **PDF.describe(data), **extra}
        if info.get("hasTextLayer") is False:
            notes.append("텍스트층이 없는 스캔본입니다(글자 검색·복사가 안 됨). 문장 대조에는 ep_text 원문(EP·WO 등)을 함께 보세요.")
        return envelope_ok(source, query, _drop_empty(info), notes=notes)

    async def _kr_fulltext_pdf(self, ref: OpsReference, notes: list[str]) -> tuple[bytes, str] | None:
        """한국 문헌 전문을 KIPRIS에서 받는다. 못 받으면 None(사유는 notes에, 호출한 쪽이 OPS로 넘어간다)."""
        kind = PDF.kind_of(ref.kind)
        label = "공개전문" if kind == "publication" else "공고전문"
        try:
            app = await self._kr_application_for(ref, notes)
            if not app:
                notes.append(f"이 문헌의 한국 출원번호를 찾지 못해 KIPRIS {label} 대신 OPS로 받습니다.")
                return None
            info, _, n = await self._fetch(
                tool=f"pdf_download:kipris:{kind}", cache_params=None, ttl=0,
                fetch=lambda: self.kipris.fulltext(app, kind), product="publication",
            )
            notes.extend(x for x in n if x not in notes)
            if not info:
                notes.append(f"KIPRIS에 {ref.display}의 {label}이 없어 OPS로 받습니다.")
                return None
            data = await self.kipris.download(info["url"])
        except PatentApiError as e:
            notes.append(f"KIPRIS {label}을 받지 못해 OPS로 받습니다: {scrub(e.message, self.settings.secrets())}")
            return None
        notes.append(f"KIPRIS {label}(출원번호 {format_kr_application(app)})입니다.")
        return data, info["url"]

    async def _kr_application_for(self, ref: OpsReference, notes: list[str]) -> str | None:
        """한국 공개·등록번호 → KIPRIS 출원번호(13자리). OPS 서지(호출 수 무관)를 먼저 보고, 없으면 KIPRIS 검색 1회."""
        right = "10" if ref.kind[:1] in ("A", "B") else "20"
        try:
            biblio, _, _ = await self._fetch(
                tool="ep_biblio", cache_params={"ref": ref.path()}, ttl=self.settings.ttl_biblio,
                fetch=lambda: self.ops.biblio(ref),
            )
            for doc in (biblio or {}).get("documents", []):
                if doc.get("publicationNumber") != ref.display:
                    continue
                m = re.fullmatch(r"KR(\d{11})[A-Z]?\d?", (doc.get("application") or {}).get("number") or "")
                if m:
                    return right + m.group(1)
        except PatentApiError:
            pass  # OPS 키가 없거나 일시 오류면 KIPRIS 검색으로
        if PDF.kind_of(ref.kind) == "registration":
            params = {"registerNumber": ref.number + "0000"}
            want = ref.number
        else:
            params = {"openNumber": right + ref.number}
            want = right + ref.number
        params.update({"patent": "true", "utility": "true"})
        found, _, n = await self._fetch(
            tool="kr_search", cache_params=params, ttl=self.settings.ttl_search,
            fetch=lambda: self.kipris.advanced_search(params), product="publication",
        )
        notes.extend(x for x in n if x not in notes)
        for item in (found or {}).get("items", []):
            got = item.get("registerNumber") if "registerNumber" in params else item.get("openNumber")
            if re.sub(r"\D", "", got or "") == want and item.get("applicationNumber"):
                return re.sub(r"\D", "", item["applicationNumber"])
        return None

    async def _ops_pdf(self, ref, part: str, tag, directory, root, limit: int, query: dict, notes: list[str]) -> dict:
        found, _, n = await self._fetch(
            tool="pdf_download:ops_images", cache_params={"ref": ref.path()}, ttl=self.settings.ttl_text,
            fetch=lambda: self.ops.images(ref),
        )
        notes.extend(n)

        def wanted(found_docs, r):
            # 요청한 문헌만 받는다(다른 종류코드·패밀리 구성원으로 바꾸지 않음).
            return [d for d in found_docs or [] if not r.kind or d.get("publicationNumber") == r.display]

        async def images_of(r):
            got, _, more = await self._fetch(
                tool="pdf_download:ops_images", cache_params={"ref": r.path()}, ttl=self.settings.ttl_text,
                fetch=lambda: self.ops.images(r),
            )
            return got, more

        docs = wanted(found, ref)
        if not docs:
            for alt in jp_era_candidates(ref):
                got, more = await images_of(alt)
                if wanted(got, alt):
                    docs = wanted(got, alt)
                    notes.extend(more)
                    notes.append(f"{ref.display}는 자료 없음이라 연호를 붙인 {alt.display}로 받았습니다(2000년 이전 일본 번호는 연호 S·H를 붙여 씁니다).")
                    query["retriedAs"] = f"{alt.input_format}:{alt.ops_number}"
                    ref = alt
                    break
        if not docs and kind_fallback(ref):
            # 넣은 종류코드가 없으면 종류코드 없이 다시 보되, 받을 문헌은 고르지 않고 후보로 돌려준다.
            got, _ = await images_of(kind_fallback(ref))
            if got:
                cands = _pdf_candidates(got)
                raise PatentApiError(
                    E.AMBIGUOUS_NUMBER,
                    f"입력한 종류코드 {ref.kind}인 문헌({ref.display})은 OPS에 원본이 없고, 같은 번호로 {_pdf_listing(cands)}가 있습니다. "
                    "받을 문헌의 종류코드를 붙여 다시 요청해 주세요.",
                    candidates=cands,
                )
        if not docs:
            notes += [NO_DATA_NOTE, "다른 공보(패밀리 구성원)는 family 도구로 찾아볼 수 있습니다."]
            if jp_era_candidates(ref):
                notes.append(JP_ERA_NOTE)
            if ref.country in ("EP", "WO"):
                notes.append(RECENT_PUBLICATION_NOTE)
            return envelope_ok(OPS, query, None, notes=notes)
        if len(docs) > 1:
            cands = _pdf_candidates(docs)
            raise PatentApiError(
                E.AMBIGUOUS_NUMBER,
                f"종류코드가 없어 여러 문헌이 걸립니다: {_pdf_listing(cands)}. 받을 문헌의 종류코드를 붙여 다시 요청해 주세요.",
                candidates=cands,
            )
        doc = docs[0]
        number = doc.get("publicationNumber") or ref.display
        query["publicationNumber"] = number
        name = PDF.file_name(tag, number, part)
        if not ref.kind:
            done = self._pdf_existing(directory, name, part, query, notes)
            if done:
                return done
        inst = doc["instances"]
        page_list: list[int]
        sections: dict[str, int] | None
        if part == "full":
            chosen = inst.get("full")
            if not chosen or not chosen.get("pages"):
                notes += [NO_DATA_NOTE + " — OPS에 이 문헌의 전문 원본이 없습니다.", "다른 공보(패밀리 구성원)는 family 도구로 찾아볼 수 있습니다."]
                return envelope_ok(OPS, query, None, notes=notes)
            page_list, sections = list(range(1, chosen["pages"] + 1)), chosen.get("sections")
        elif inst.get("drawings", {}).get("pages"):
            chosen = inst["drawings"]
            page_list, sections = list(range(1, chosen["pages"] + 1)), {"DRAWINGS": 1}
        else:
            full = inst.get("full") or {}
            rng = section_range(full.get("sections") or {}, "DRAWINGS", full.get("pages") or 0)
            if not rng:
                notes += [NO_DATA_NOTE + " — OPS에 이 문헌의 도면 원본이 없습니다.", "다른 공보(패밀리 구성원)는 family 도구로 찾아볼 수 있습니다."]
                return envelope_ok(OPS, query, None, notes=notes)
            chosen = full
            page_list, sections = list(range(rng[0], rng[1] + 1)), {"DRAWINGS": 1}
            notes.append(f"도면 원본이 따로 없어 전문의 도면 구간({rng[0]}~{rng[1]}쪽)만 잘라 저장했습니다.")
        if len(page_list) > limit:
            notes.append(
                f"{len(page_list)}쪽이라 상한({limit}쪽)을 넘어 받지 않았습니다. OPS는 쪽마다 1회 호출합니다. "
                "꼭 필요하면 max_pages를 올려 다시 요청하세요."
            )
            return envelope_ok(OPS, query, _drop_empty({"publicationNumber": number, "source": "OPS", "part": part,
                                                        "pages": len(page_list), "sections": sections, "downloaded": False}), notes=notes)
        data = await self._ops_pages(chosen["link"], page_list, notes)
        return self._pdf_saved(OPS, directory, root, name, data, part, query, notes,
                               _drop_empty({"publicationNumber": number, "sections": sections}))

    async def _ops_pages(self, link: str, pages: list[int], notes: list[str]) -> bytes:
        """쪽을 차례로 받아 합친다. images 상태가 yellow·red면 쪽 사이를 띄우고, black이면 멈춘다."""
        parts: list[bytes] = []
        slowed = False
        for i, n in enumerate(pages):
            state = images_throttle(self.ops.last_headers)
            if state:
                color, per_minute = state
                if color == "black":
                    raise PatentApiError(
                        E.RATE_LIMITED,
                        f"EPO OPS 이미지 서비스가 차단(black) 상태라 {i}쪽까지 받고 멈췄습니다(파일은 남기지 않음). 잠시 뒤 다시 요청하세요.",
                    )
                if color in ("yellow", "red") and i > 0:
                    slowed = True
                    await self._sleep(max(60.0 / max(per_minute, 1), 1.0 if color == "yellow" else 3.0))
            parts.append(await self.ops.image_page(link, n))
        if slowed:
            notes.append("EPO OPS 이미지 서비스가 붐벼(yellow·red) 쪽 사이 간격을 늘려 받았습니다.")
        return PDF.merge(parts)

    # --- KIPRIS 추가 상품 -----------------------------------------------

    async def _kp(self, product: str, tool: str, op_key: str, params: dict, ttl: int, call) -> tuple[Any, bool, list[str]]:
        """KIPRIS 상품 한 오퍼레이션을 캐시·한도·신청 상태와 함께 부른다. call: () -> XML 파싱 결과."""
        return await self._fetch(
            tool=f"{tool}:{op_key}", cache_params=params, ttl=ttl, fetch=call, product=product
        )

    def _product_off_note(self, product: str) -> str:
        p = PRODUCTS[product]
        return (
            f"'{p.name}' 상품이 설정에서 꺼져 있어 조회하지 않았습니다"
            f"(확장 설정의 KIPRIS 상품 선택 또는 .env의 PATENT_API_KIPRIS_PRODUCTS에 {p.key} 추가)."
        )

    async def kr_exam_documents(
        self,
        application_number: str,
        kinds: list[str] | None = None,
        send_number: str | None = None,
        include_text: bool = True,
    ) -> dict:
        query: dict[str, Any] = {"input": application_number}

        async def body() -> dict:
            _, digits = normalize_kr_application_any(application_number)
            query.clear()
            query["applicationNumber"] = digits
            wanted = list(dict.fromkeys(kinds or [k for k in EXAM_KINDS if self.settings.product_enabled(k)] or list(EXAM_KINDS)))
            bad = [k for k in wanted if k not in EXAM_KINDS]
            if bad:
                raise PatentApiError(E.INVALID_INPUT, f"kinds는 {', '.join(EXAM_KINDS)} 중에서 고릅니다(입력: {', '.join(bad)}).")
            query["kinds"] = wanted
            if send_number:
                query["sendNumber"] = send_number.strip()
            notes: list[str] = []
            errors: list[PatentApiError] = []
            documents: list[dict] = []
            all_cached = True
            checked: list[str] = []
            for kind in wanted:
                if not self.settings.product_enabled(kind):
                    notes.append(self._product_off_note(kind))
                    continue
                try:
                    docs, cached, n = await self._exam_kind(kind, digits, include_text)
                except PatentApiError as e:
                    if e.code in (E.CONFIG_MISSING_KEY, E.QUOTA_EXCEEDED):
                        raise
                    errors.append(e)
                    notes.append(f"{PRODUCTS[kind].name}: {e.message}")
                    continue
                checked.append(PRODUCTS[kind].name)
                all_cached = all_cached and cached
                notes.extend(x for x in n if x not in notes)
                documents.extend(docs or [])
            if not checked:
                if len(errors) == 1:
                    raise errors[0]
                raise PatentApiError(errors[0].code if errors else E.INVALID_INPUT, " / ".join(notes))
            if send_number:
                documents = [d for d in documents if d.get("sendNumber") == send_number.strip()]
            documents.sort(key=lambda d: (d.get("sendDate") or "", d.get("sendNumber") or ""))
            if checked:
                notes.insert(0, f"확인한 서류: {', '.join(checked)}")
            if not documents:
                notes.append(NO_DATA_NOTE + ("(해당 발송번호)" if send_number else "") + " — 이 출원에 해당 서류가 없거나 아직 KIPRIS에 반영되지 않았습니다.")
                return envelope_ok(KIPRIS, query, None, cached=all_cached and bool(checked), notes=notes)
            self._cap_exam_text(documents, notes)
            data = {"applicationNumber": format_kr_application(digits), "documents": documents}
            return envelope_ok(KIPRIS, query, data, cached=all_cached, notes=notes)

        return await self._guard(KIPRIS, query, body)

    async def _exam_kind(self, kind: str, digits: str, include_text: bool) -> tuple[list[dict] | None, bool, list[str]]:
        service = EXAM_SERVICES[kind]
        ttl = self.settings.ttl_docs
        params = {"applicationNumber": digits}
        tool = "kr_exam_documents"

        def op(name, parser):
            async def call():
                return parser(await self.kipris.rest(service, name, params))
            return self._kp(kind, tool, f"{kind}:{name}", params, ttl, call)

        notes: list[str] = []
        docs, cached, n = await op("bibliographicInfo", KD.parse_doc_biblio)
        notes += n
        if not docs:
            return None, cached, notes
        by_send = {d["sendNumber"]: {"kind": PRODUCTS[kind].name, **d} for d in docs}
        extra: list[tuple[str, Any]] = []
        if kind in ("opinion", "rejection"):
            extra.append(("examineResultInfo", KD.parse_exam_result))
            if include_text:
                extra.append(("additionRejectInfo", KD.parse_addition_reject))
                extra.append(("rejectDecisionInfo", KD.parse_reject_decision))
        elif include_text:
            extra.append(("contentInfo", KD.parse_allowance_content))
        for name, parser in extra:
            part, c, n = await op(name, parser)
            cached = cached and c
            notes += n
            for send, value in (part or {}).items():
                doc = by_send.get(send)
                if doc is None:
                    continue
                if name == "examineResultInfo":
                    doc.update(value)
                elif name == "additionRejectInfo":
                    doc["reasons"] = value + doc.get("reasons", [])
                elif name == "rejectDecisionInfo":
                    if value.get("reasons"):
                        doc.setdefault("reasons", []).append(value["reasons"])
                    if kind == "rejection" and value.get("notice"):
                        doc["decision"] = value["notice"]
                    if value.get("attachment"):
                        doc["attachment"] = value["attachment"]
                elif name == "contentInfo":
                    doc["contents"] = value
        for doc in by_send.values():
            refs = KD.extract_cited_references("\n".join(doc.get("reasons", [])))
            if refs:
                doc["citedReferences"] = refs
        return list(by_send.values()), cached, notes

    def _cap_exam_text(self, documents: list[dict], notes: list[str]) -> None:
        budget = self.settings.max_text_chars
        cut_any = False
        for doc in documents:
            for field in ("reasons",):
                paras = doc.get(field)
                if not paras:
                    continue
                kept = []
                for p in paras:
                    if budget <= 0:
                        cut_any = True
                        break
                    if len(p) > budget:
                        p, _ = truncate_text(p, budget)
                        cut_any = True
                    kept.append(p)
                    budget -= len(p)
                doc[field] = kept
        if cut_any:
            notes.append(
                f"거절이유 본문이 길어 모두 합쳐 {self.settings.max_text_chars}자에서 잘랐습니다. "
                "send_number로 서류 하나만 고르면 더 볼 수 있습니다."
            )

    async def kr_deadlines(self, application_number: str | None = None, registration_number: str | None = None) -> dict:
        query: dict[str, Any] = _drop_empty({"applicationNumber": application_number, "registrationNumber": registration_number})

        async def body() -> dict:
            if bool(application_number) == bool(registration_number):
                raise PatentApiError(E.INVALID_INPUT, "application_number와 registration_number 중 하나만 넣어 주세요.")
            if application_number:
                digits = normalize_kr_application_number(application_number)
                query.clear()
                query["applicationNumber"] = digits
                op, params = "dueDateApplicationNoticeApplnoInfo", {"applicationNumber": digits}
            else:
                digits = normalize_kr_registration_number(registration_number or "")
                query.clear()
                query["registrationNumber"] = digits
                op, params = "dueDateRegistratioNoticeRgstnoInfo", {"registrationNumber": digits}

            async def call():
                return KD.parse_due_dates(await self.kipris.rest("DueDateService", op, params))

            data, cached, notes = await self._kp("deadline", "kr_deadlines", op, params, self.settings.ttl_docs, call)
            notes = notes + [DEADLINE_WARNING]
            if not data:
                notes.append(NO_DATA_NOTE + " — 마감기한이 걸린 통지서가 없거나, 공개 전 출원이라 제공되지 않을 수 있습니다.")
                return envelope_ok(KIPRIS, query, None, cached=cached, notes=notes)
            today = self.quota._now().date()
            items = []
            for d in data:
                d = dict(d)
                if d.get("dueDate"):
                    try:
                        due = datetime.strptime(d["dueDate"], "%Y-%m-%d").date()
                        d["daysLeft"] = (due - today).days
                        d["passed"] = due < today
                    except ValueError:
                        pass
                items.append(d)
            items.sort(key=lambda d: d.get("dueDate") or "")
            if any(d.get("passed") for d in items):
                notes.append("지난 기한도 그대로 나옵니다(이미 대응했거나 연장된 기한일 수 있음).")
            return envelope_ok(KIPRIS, query, {"asOf": today.isoformat(), "deadlines": items}, cached=cached, notes=notes)

        return await self._guard(KIPRIS, query, body)

    async def kr_claim_history(self, application_number: str, claim: int | None = None, include_text: bool = False) -> dict:
        query: dict[str, Any] = {"input": application_number}

        async def body() -> dict:
            digits = normalize_kr_application_number(application_number)
            query.clear()
            query.update(_drop_empty({"applicationNumber": digits, "claim": claim, "includeText": include_text or None}))
            params = {"applicationNumber": digits}
            ttl = self.settings.ttl_docs

            def op(name, parser):
                async def call():
                    return parser(await self.kipris.rest("ClaimsChangeHistoryService", name, params))
                return self._kp("claim_history", "kr_claim_history", name, params, ttl, call)

            order, c1, n1 = await op("amendmentHistoryInfo", KD.parse_claim_history_order)
            if not order:
                return envelope_ok(KIPRIS, query, None, cached=c1, notes=n1 + [NO_DATA_NOTE])
            detail, c2, n2 = await op("amendmentHistoryDetailInfo", KD.parse_claim_history_detail)
            notes = n1 + [x for x in n2 if x not in n1]
            detail = detail or []
            versions = []
            budget = self.settings.max_text_chars
            cut = False
            live: set[int] = set()  # 그 서류 뒤에 살아 있는 청구항 번호
            for v in order:
                rows = [r for r in detail if r.get("version") == v["version"]]
                changes: dict[str, list[int]] = {}
                for r in rows:
                    changes.setdefault(r.get("change") or r.get("changeCode") or "?", []).append(r["claim"])
                    if r.get("changeCode") == "D" or r.get("change") == "삭제":
                        live.discard(r["claim"])
                    else:
                        live.add(r["claim"])
                entry = dict(v)
                entry["claimCount"] = len(live)
                entry["changes"] = {k: _ranges(x) for k, x in changes.items()}
                if claim is not None or include_text:
                    texts = []
                    for r in rows:
                        if claim is not None and r["claim"] != claim:
                            continue
                        t = {"claim": r["claim"], "change": r.get("change")}
                        if r.get("text"):
                            t["text"] = r["text"]
                        if r.get("change") == "수정" and r.get("diff"):
                            t["diff"] = r["diff"]
                        size = len(t.get("text", "")) + len(t.get("diff", ""))
                        if budget - size < 0:
                            cut = True
                            break
                        budget -= size
                        texts.append(t)
                    entry["claims"] = texts
                versions.append(entry)
            notes.append(
                "changes는 그 서류에서 신규·수정·삭제된 청구항 번호, claimCount는 그 서류 뒤 남은 청구항 수입니다. "
                "diff의 [-…-]는 삭제, {+…+}는 추가된 부분입니다."
            )
            if cut:
                notes.append(f"청구항 원문이 길어 {self.settings.max_text_chars}자까지만 담았습니다. claim으로 청구항 하나만 고르세요.")
            data = {"applicationNumber": format_kr_application(digits), "versions": versions}
            return envelope_ok(KIPRIS, query, data, cached=c1 and c2, notes=notes)

        return await self._guard(KIPRIS, query, body)

    async def kr_registration(self, registration_number: str | None = None, application_number: str | None = None) -> dict:
        query: dict[str, Any] = _drop_empty({"registrationNumber": registration_number, "applicationNumber": application_number})

        async def body() -> dict:
            if bool(application_number) == bool(registration_number):
                raise PatentApiError(E.INVALID_INPUT, "registration_number와 application_number 중 하나만 넣어 주세요.")
            notes: list[str] = []
            cached_all = True
            if registration_number:
                right, reg = normalize_kr_registration_any(registration_number)
            else:
                right, app = normalize_kr_application_any(application_number or "")
                reg_disp, status, cached_all = await self._registration_number_for(right, app, notes)
                if not reg_disp:
                    notes.append(
                        NO_DATA_NOTE + f" — {format_kr_application(app)}은(는) 등록번호가 없습니다"
                        + (f"(현재 상태: {status})." if status else "(서지 자료 없음).")
                    )
                    query.clear()
                    query["applicationNumber"] = app
                    return envelope_ok(KIPRIS, query, None, cached=cached_all, notes=notes)
                _, reg = normalize_kr_registration_any(reg_disp)
                notes.append(f"출원번호 {format_kr_application(app)}의 등록번호 {reg_disp}로 조회했습니다.")
            query.clear()
            query["registrationNumber"] = reg
            params = {"registrationNumber": reg}

            async def call():
                return KD.parse_registration(await self.kipris.rest("RegistrationService", "registrationInfo", params))

            data, cached, n = await self._kp("registration", "kr_registration", "registrationInfo", params, self.settings.ttl_docs, call)
            notes += [x for x in n if x not in notes]
            if not data:
                notes.append(NO_DATA_NOTE)
                return envelope_ok(KIPRIS, query, None, cached=cached and cached_all, notes=notes)
            data = _relabel_registration(dict(data), right)
            paid = data.get("paidThroughAnnual")
            if right == "trademark":
                notes.append(
                    "상표권 존속기간은 expirationDate까지이고 10년마다 갱신등록으로 연장합니다. annualFees는 등록료 납부 기록"
                    "(일시납이면 10년분, 분할납부면 회차별)입니다. 갱신·분할납부 2회차 기한은 특허로에서 확인하세요."
                )
            elif paid:
                kind = "디자인 등록료" if right == "design" else "등록료"
                notes.append(f"{kind}는 {paid}년차분까지 납부 기록이 있습니다. 다음 연차료 납부기한은 특허로에서 확인하세요.")
            return envelope_ok(KIPRIS, query, data, cached=cached and cached_all, notes=notes)

        return await self._guard(KIPRIS, query, body)

    async def _registration_number_for(self, right: str, app: str, notes: list[str]) -> tuple[str | None, str | None, bool]:
        """출원번호 → (등록번호 표기, 현재 상태, 캐시 여부). 권리 종류마다 그 서지 상품을 쓴다(캐시 공유)."""
        params = {"applicationNumber": app}
        if right == "patent":
            self._require_product("publication")
            got, cached, n = await self._fetch(
                tool="kr_biblio", cache_params=params, ttl=self.settings.ttl_biblio,
                fetch=lambda: self.kipris.biblio_detail(app), product="publication",
            )
            reg = (got or {}).get("registerNumber")
        elif right == "trademark":
            self._require_product("trademark")
            got, cached, n = await self._kp(
                "trademark", "kr_tm_biblio", "getBibliographyDetailInfoSearch", params, self.settings.ttl_docs,
                lambda: self._tm("getBibliographyDetailInfoSearch", params, TM.parse_tm_biblio),
            )
            reg = (got or {}).get("registrationNumber")
        else:
            self._require_product("design")
            got, cached, n = await self._kp(
                "design", "kr_ds_biblio", "getBibliographyDetailInfoSearch", params, self.settings.ttl_docs,
                lambda: self._ds("getBibliographyDetailInfoSearch", params, DS.parse_ds_biblio),
            )
            reg = (got or {}).get("registrationNumber")
        notes += [x for x in n if x not in notes]
        return reg, (got or {}).get("status"), cached

    def _require_product(self, product: str) -> None:
        if not self.settings.product_enabled(product):
            raise PatentApiError(
                E.INVALID_INPUT,
                f"출원번호로 조회하려면 '{PRODUCTS[product].name}' 상품이 켜져 있어야 합니다(등록번호를 찾는 데 씀). 등록번호로 넣어 주세요.",
            )

    async def kr_citations(self, application_number: str, direction: str = "both") -> dict:
        query: dict[str, Any] = {"input": application_number, "direction": direction}

        async def body() -> dict:
            if direction not in ("cited", "citing", "both"):
                raise PatentApiError(E.INVALID_INPUT, "direction은 cited(이 출원이 인용한 문헌), citing(이 출원을 인용한 출원), both 중 하나입니다.")
            digits = normalize_kr_application_number(application_number)
            query.clear()
            query.update({"applicationNumber": digits, "direction": direction})
            plan = []
            if direction in ("cited", "both"):
                plan.append(("citation", "CitationService", "citationInfoV3", {"applicationNumber": digits}, KD.parse_citations, "cites"))
            if direction in ("citing", "both"):
                plan.append(("citing", "CitingService", "citingInfo", {"standardCitationApplicationNumber": digits}, KD.parse_citing, "citedBy"))
            notes: list[str] = []
            errors: list[PatentApiError] = []
            data: dict[str, Any] = {"applicationNumber": format_kr_application(digits)}
            cached_all, done = True, 0
            for product, service, op, params, parser, field in plan:
                if not self.settings.product_enabled(product):
                    notes.append(self._product_off_note(product))
                    continue

                async def call(service=service, op=op, params=params, parser=parser):
                    return parser(await self.kipris.rest(service, op, params))

                try:
                    part, cached, n = await self._kp(product, "kr_citations", op, params, self.settings.ttl_family, call)
                except PatentApiError as e:
                    if e.code in (E.CONFIG_MISSING_KEY, E.QUOTA_EXCEEDED):
                        raise
                    errors.append(e)
                    notes.append(f"{PRODUCTS[product].name}: {e.message}")
                    continue
                done += 1
                cached_all = cached_all and cached
                notes += [x for x in n if x not in notes]
                data[field] = part or []
                if not part:
                    notes.append(("인용문헌" if field == "cites" else "피인용 출원") + " 자료 없음")
            if errors and not done:
                raise errors[0] if len(errors) == 1 else PatentApiError(errors[0].code, " / ".join(notes))
            if not done:
                raise PatentApiError(E.INVALID_INPUT, " ".join(notes))
            if not data.get("cites") and not data.get("citedBy"):
                notes.append(NO_DATA_NOTE)
                return envelope_ok(KIPRIS, query, None, cached=cached_all, notes=notes)
            if data.get("citedBy"):
                notes.append("citedBy는 이 출원을 인용한 한국 출원번호입니다. 서지는 kr_biblio로 확인합니다.")
            return envelope_ok(KIPRIS, query, data, cached=cached_all, notes=notes)

        return await self._guard(KIPRIS, query, body)

    async def kr_legal_history(self, application_number: str) -> dict:
        query: dict[str, Any] = {"input": application_number}

        async def body() -> dict:
            right, digits = normalize_kr_application_any(application_number)
            query.clear()
            query["applicationNumber"] = digits
            params = {"applicationNumber": digits}
            if right == "design":
                raise PatentApiError(
                    E.INVALID_INPUT,
                    "디자인의 법적 상태 이력은 KIPRIS 자료가 최근 출원까지 채워져 있지 않아(2026-10 실측) 조회하지 않습니다. "
                    "kr_ds_biblio(include_history=true)의 행정처리 이력을 보세요.",
                )
            if right == "trademark":
                async def call_tm():
                    return KD.parse_legal_history_named(
                        await self.kipris.kipi("legStatusInfoSearchService", "getLegStatusHistoryInfoSearch", params)
                    )

                data, cached, notes = await self._kp(
                    "legal_status", "kr_legal_history", "getLegStatusHistoryInfoSearch", params, self.settings.ttl_docs, call_tm
                )
                if not data:
                    return envelope_ok(KIPRIS, query, None, cached=cached, notes=notes + [NO_DATA_NOTE])
                notes.append(
                    "상표 법적 상태 이벤트(일자·코드·이름)입니다. KIPRIS의 일반 설명문은 개정이 반영되지 않은 곳이 있어 뺐습니다"
                    "(예: 이의신청기간은 2025-07-22 이후 출원공고분부터 30일). 서류 이름이 있는 행정처리 이력은 kr_tm_biblio(include_history=true)로 봅니다."
                )
                return envelope_ok(KIPRIS, query, data, cached=cached, notes=notes)

            async def call():
                return KD.parse_st27(await self.kipris.rest("legStatusST27InfoSearchService", "BasicInfo", params))

            data, cached, notes = await self._kp("legal_status", "kr_legal_history", "BasicInfo", params, self.settings.ttl_docs, call)
            if not data:
                return envelope_ok(KIPRIS, query, None, cached=cached, notes=notes + [NO_DATA_NOTE])
            notes.append(
                "WIPO ST.27 표준 법적 상태 이벤트입니다. category는 주요 이벤트 코드 첫 글자의 대분류이고, "
                "서류 이름이 있는 행정처리 이력은 kr_biblio(include_history=true)로 봅니다."
            )
            return envelope_ok(KIPRIS, query, data, cached=cached, notes=notes)

        return await self._guard(KIPRIS, query, body)

    async def kr_family(self, application_number: str) -> dict:
        query: dict[str, Any] = {"input": application_number}

        async def body() -> dict:
            digits = normalize_kr_application_number(application_number)
            query.clear()
            query["applicationNumber"] = digits
            params = {"applicationNumber": digits}

            async def call():
                return KD.parse_family(await self.kipris.kipi("patFamInfoSearchService", "getAppNoPatFamInfoSearch", params))

            data, cached, notes = await self._kp("family", "kr_family", "getAppNoPatFamInfoSearch", params, self.settings.ttl_family, call)
            if not data:
                return envelope_ok(KIPRIS, query, None, cached=cached, notes=notes + [NO_DATA_NOTE + " — 해외 대응 출원이 없거나 아직 반영되지 않았습니다."])
            notes.append("KIPRIS의 DOCDB 패밀리입니다(조회한 한국 출원 자신은 빠질 수 있음). 더 넓은 INPADOC 패밀리는 family 도구로 봅니다.")
            return envelope_ok(KIPRIS, query, data, cached=cached, notes=notes)

        return await self._guard(KIPRIS, query, body)

    # --- 상표(KIPRIS 상표 출원 속보) --------------------------------------

    async def _tm(self, op: str, params: dict, parser, *, rest: bool = False):
        xml = await (self.kipris.rest(TM.SERVICE, op, params) if rest else self.kipris.kipi(TM.SERVICE, op, params))
        return parser(xml)

    async def _tm_application_for(self, reg13: str, notes: list[str]) -> tuple[str | None, bool]:
        """상표 등록번호(13자리) → 출원번호(13자리). KIPRIS 검색 1회(캐시 1일). (출원번호, 캐시 여부)."""
        params = {"registerNumber": reg13, "pageNo": 1, "numOfRows": 10, **TM.search_flags()}
        found, cached, n = await self._fetch(
            tool="kr_tm_search", cache_params=params, ttl=self.settings.ttl_search,
            fetch=lambda: self._tm("getAdvancedSearch", params, TM.parse_tm_search), product="trademark",
        )
        notes.extend(x for x in n if x not in notes)
        want = format_kr_registration(reg13)
        apps = [it["applicationNumber"] for it in (found or {}).get("items", [])
                if it.get("registrationNumber") == want and it.get("applicationNumber")]
        if not apps:
            return None, cached
        # 지정상품 추가등록출원(7x)은 원래 등록번호를 같이 쓴다. 등록번호와 앞 두 자리가 같은 출원을 고른다.
        apps.sort(key=lambda a: a[:2] != want[:2])
        if len(apps) > 1:
            notes.append(f"등록번호 {want}에 걸린 출원이 여럿입니다({', '.join(apps)}). {apps[0]}로 조회했습니다.")
        return re.sub(r"\D", "", apps[0]), cached

    async def _tm_resolve(self, number: str, query: dict, notes: list[str]) -> tuple[str | None, bool]:
        """상표 출원번호 또는 등록번호 → 출원번호(13자리). 등록번호면 검색 1회. query도 채운다."""
        kind, digits = normalize_kr_tm_number(number)
        query.clear()
        if kind == "application":
            query["applicationNumber"] = digits
            return digits, True
        reg = format_kr_registration(digits)
        query["registrationNumber"] = reg
        app, cached = await self._tm_application_for(digits, notes)
        if not app:
            notes.append(NO_DATA_NOTE + f" — 등록번호 {reg}인 상표를 찾지 못했습니다.")
            return None, cached
        query["applicationNumber"] = app
        notes.append(f"등록번호 {reg}의 출원번호 {format_kr_application(app)}로 조회했습니다.")
        return app, cached

    async def kr_tm_search(
        self,
        trademark_name: str | None = None,
        keyword: str | None = None,
        applicant: str | None = None,
        right_holder: str | None = None,
        classes: list[str] | None = None,
        similarity_codes: list[str] | None = None,
        vienna_codes: list[str] | None = None,
        international_registration_number: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        statuses: list[str] | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> dict:
        query: dict[str, Any] = _drop_empty(
            {
                "trademarkName": trademark_name,
                "keyword": keyword,
                "applicant": applicant,
                "rightHolder": right_holder,
                "classes": classes or None,
                "similarityCodes": similarity_codes or None,
                "viennaCodes": vienna_codes or None,
                "internationalRegistrationNumber": international_registration_number,
                "dateFrom": date_from,
                "dateTo": date_to,
                "statuses": statuses or None,
                "page": page,
                "pageSize": page_size,
            }
        )

        async def body() -> dict:
            text = {k: (v or "").strip() or None for k, v in (
                ("trademarkName", trademark_name), ("freeSearch", keyword), ("applicantName", applicant), ("regPrivilegeName", right_holder),
            )}
            codes = {
                "classification": _tm_codes(classes, "classes", r"\d{1,2}", lambda c: c.zfill(2), valid=lambda c: 1 <= int(c) <= 45),
                "similarityCode": _tm_codes(similarity_codes, "similarity_codes", r"[A-Z]\d{4,6}"),
                "viennaCode": _tm_codes(vienna_codes, "vienna_codes", r"\d{2,6}"),
            }
            irn = re.sub(r"\D", "", international_registration_number or "") or None
            if international_registration_number and not irn:
                raise PatentApiError(E.INVALID_INPUT, f"international_registration_number는 숫자입니다(입력: {international_registration_number}).")
            if not any([*text.values(), *codes.values(), irn]):
                raise PatentApiError(
                    E.INVALID_INPUT,
                    "trademark_name, keyword, applicant, right_holder, classes, similarity_codes, vienna_codes, "
                    "international_registration_number 중 하나는 넣어야 합니다.",
                )
            bad = [s for s in statuses or [] if s not in TM.STATUS_FLAGS]
            if bad:
                raise PatentApiError(E.INVALID_INPUT, f"statuses는 {', '.join(TM.STATUS_FLAGS)} 중에서 고릅니다(입력: {', '.join(bad)}).")
            p = max(int(page or 1), 1)
            rows = min(max(int(page_size or 20), 1), SEARCH_MAX_ROWS)
            d_from, d_to = _yyyymmdd(date_from, "date_from"), _yyyymmdd(date_to, "date_to")
            date_range = f"{d_from or '19480101'}~{d_to or '20991231'}" if (d_from or d_to) else None
            params = _drop_empty(
                {
                    **text,
                    **codes,
                    "internationalRegisterNumber": irn,
                    "applicationDate": date_range,
                    "pageNo": p,
                    "numOfRows": rows,
                    "sortSpec": "AD",
                    "descSort": "true",
                    **TM.search_flags(statuses),
                }
            )
            query["page"], query["pageSize"] = p, rows
            env, data = await self._run(
                source=KIPRIS,
                tool="kr_tm_search",
                query=query,
                cache_params=params,
                ttl=self.settings.ttl_search,
                fetch=lambda: self._tm("getAdvancedSearch", params, TM.parse_tm_search),
                kipris=True,
                product="trademark",
            )
            if data is None:
                env["notes"] = [n if n != NO_DATA_NOTE else "검색 결과 없음" for n in env["notes"]]
            else:
                total = data.get("totalCount", 0)
                if total > p * rows:
                    env["notes"].append(f"전체 {total}건 중 {p}쪽({rows}건씩)입니다. page를 올려 다음 쪽을 볼 수 있습니다.")
                env["notes"].append("출원일 최신순입니다. 지정상품·유사군·비엔나코드 등 상세는 출원번호로 kr_tm_biblio를 부릅니다.")
                if any(not it.get("applicationNumber") and it.get("referenceNumber") for it in data.get("items", [])):
                    env["notes"].append(
                        "국제등록(마드리드) 상표는 출원번호가 없고 referenceNumber(국내 참조번호 40-YYYY-7…)로 kr_tm_biblio를 부릅니다."
                    )
            env["data"] = data
            return env

        return await self._guard(KIPRIS, query, body)

    async def kr_tm_biblio(self, number: str, include_goods: bool = True, include_history: bool = False) -> dict:
        query: dict[str, Any] = {"input": number}

        async def body() -> dict:
            notes: list[str] = []
            app, cached0 = await self._tm_resolve(number, query, notes)
            if not app:
                return envelope_ok(KIPRIS, query, None, cached=cached0, notes=notes)
            params = {"applicationNumber": app}
            data, cached, n = await self._kp(
                "trademark", "kr_tm_biblio", "getBibliographyDetailInfoSearch", params, self.settings.ttl_docs,
                lambda: self._tm("getBibliographyDetailInfoSearch", params, TM.parse_tm_biblio),
            )
            notes += [x for x in n if x not in notes]
            if not data:
                notes.append(NO_DATA_NOTE)
                notes.append(
                    f"{format_kr_application(app)}을(를) 출원번호로 조회했습니다. 출원공고번호·등록공고번호는 출원번호와 모양이 같아 "
                    "다른 상표가 걸리거나 자료 없음이 됩니다. 등록번호라면 40-1234567 모양으로 넣으세요."
                )
                return envelope_ok(KIPRIS, query, None, cached=cached and cached0, notes=notes)
            data = dict(data)
            goods = data.get("designatedGoods") or []
            if not include_goods:
                data.pop("designatedGoods", None)
                if goods:
                    notes.append(f"지정상품 {len(goods)}개 생략(include_goods=true로 볼 수 있음).")
            elif len(goods) > TM_MAX_GOODS:
                data["designatedGoods"] = goods[:TM_MAX_GOODS]
                notes.append(f"지정상품이 {len(goods)}개라 앞 {TM_MAX_GOODS}개만 담았습니다. 전체는 공보 PDF(kr_tm_download)로 확인하세요.")
            if not include_history:
                data.pop("history", None)
            if not data.get("applicationNumber") and data.get("referenceNumber"):
                notes.append("국제등록(마드리드) 상표입니다. referenceNumber는 국내 참조번호이고 국제등록번호는 internationalRegistration에 있습니다.")
            if any((data.get("gazettes") or {}).values()):
                notes.append("출원공고·등록공고 공보 PDF와 상표 견본 이미지는 kr_tm_download로 받습니다.")
            return envelope_ok(KIPRIS, query, data, cached=cached and cached0, notes=notes)

        return await self._guard(KIPRIS, query, body)

    async def kr_tm_download(
        self, number: str, part: str = "auto", save_dir: str | None = None, label: str | None = None
    ) -> dict:
        query: dict[str, Any] = _drop_empty({"input": number, "part": part, "label": label})

        async def body() -> dict:
            if part not in TM_PARTS:
                raise PatentApiError(E.INVALID_INPUT, "part는 auto(등록공고 없으면 출원공고), registration, publication, image 중 하나입니다.")
            tag = PDF.clean_label(label)
            root = PDF.allowed_root(self.settings.pdf_allowed_dir)
            directory = PDF.resolve_save_dir(save_dir, self.settings.pdf_allowed_dir)
            notes: list[str] = []
            app, _ = await self._tm_resolve(number, query, notes)
            query.update(_drop_empty({"input": number, "part": part, "label": label, "saveDir": str(directory)}))
            if not app:
                return envelope_ok(KIPRIS, query, None, notes=notes)
            disp = format_kr_application(app)
            stem = f"{tag}_KR{disp}" if tag else f"KR{disp}"
            if part == "image":
                return await self._tm_images(app, stem, directory, root, query, notes)
            for gz in (("registration", "publication") if part == "auto" else (part,)):
                op, rest, title, tail = TM_GAZETTES[gz]
                name = f"{stem}_{tail}.pdf"
                done = self._pdf_existing(directory, name, gz, query, notes, KIPRIS)
                if done:
                    done["data"].update({"applicationNumber": disp, "gazette": title})
                    return done
                files, _, n = await self._fetch(
                    tool=f"kr_tm_download:{gz}", cache_params=None, ttl=0, product="trademark",
                    fetch=lambda op=op, rest=rest: self._tm(op, {"applicationNumber": app}, TM.parse_tm_files, rest=rest),
                )
                notes.extend(x for x in n if x not in notes)
                if not files:
                    if part == "auto":
                        notes.append(f"{title}가 없습니다.")
                    continue
                data = await self.kipris.download(files[0]["url"])
                return self._pdf_saved(KIPRIS, directory, root, name, data, gz, query, notes,
                                       {"applicationNumber": disp, "gazette": title})
            notes.append(NO_DATA_NOTE)
            notes.append(
                "출원공고 전이거나 등록 전이면 공보가 없습니다(국제등록 상표도 국내 공보가 없을 수 있음). "
                "상표 견본은 part=image로 받고, 진행 상태는 kr_tm_biblio로 봅니다."
            )
            return envelope_ok(KIPRIS, query, None, notes=notes)

        return await self._guard(KIPRIS, query, body)

    async def _tm_images(self, app: str, stem: str, directory, root, query: dict, notes: list[str]) -> dict:
        files, _, n = await self._fetch(
            tool="kr_tm_download:image", cache_params=None, ttl=0, product="trademark",
            fetch=lambda: self._tm("getSampleImageInfoSearch", {"applicationNumber": app}, TM.parse_tm_files),
        )
        notes.extend(x for x in n if x not in notes)
        if not files:
            notes.append(NO_DATA_NOTE + " — 상표 견본 이미지가 없습니다(소리·냄새 상표 등).")
            return envelope_ok(KIPRIS, query, None, notes=notes)
        saved, existed = [], 0
        for i, f in enumerate(files, 1):
            base = f"{stem}_TM_image{'' if len(files) == 1 else i}"
            # 이미지 이름(…_tm000001.jpg)으로 확장자를 알면 받기 전에 같은 파일이 있는지 본다.
            guess = (f.get("name") or "").rsplit(".", 1)[-1].lower().replace("jpeg", "jpg")
            if guess in ("jpg", "png", "gif") and (directory / f"{base}.{guess}").exists():
                existed += 1
                saved.append({"path": str(directory / f"{base}.{guess}"), "alreadyExists": True})
                continue
            data = await self.kipris.download(f["url"], expect="image")
            name = f"{base}.{image_ext(data)}"
            try:
                path = PDF.save_new(directory, name, data, root)
                saved.append({"path": str(path), "bytes": len(data)})
            except FileExistsError:
                existed += 1
                saved.append({"path": str(directory / name), "alreadyExists": True})
        if existed:
            notes.append("같은 이름의 파일이 이미 있어 그 파일은 받지 않았습니다(덮어쓰지 않음).")
        if len(files) > 1:
            notes.append(f"견본 이미지가 {len(files)}장입니다(입체·동작 상표 등은 여러 장).")
        data = {"applicationNumber": format_kr_application(app), "gazette": "상표 견본", "files": saved}
        return envelope_ok(KIPRIS, query, data, notes=notes)

    # --- 심판사항 -------------------------------------------------------

    async def _trial_number(self, raw: str, notes: list[str]) -> tuple[str | None, bool]:
        """심판번호 → 13자리. '2018당1043'처럼 적으면 KIPRIS 문자번호 검색 1회(캐시 7일)로 찾는다."""
        s = re.sub(r"\s+", "", raw or "")
        if re.fullmatch(r"\d{13}", s):
            return s, True
        m = re.fullmatch(r"(\d{4})([가-힣]{1,3})(\d{1,7})", s.replace("-", ""))
        if not m:
            raise PatentApiError(E.INVALID_INPUT, f"'{raw}'는 심판번호 형식이 아닙니다. 예: 2018당1043, 2024원123, 2018100001043")
        text = f"{m.group(1)}{m.group(2)}{int(m.group(3))}"
        params = {"trialNumberNm": text}
        found, cached, n = await self._kp(
            "trial", "kr_trials", "trialNumberNmSearchInfo", params, self.settings.ttl_family,
            lambda: self._kipris_parse("rest", "judgmentInfoSearchService", "trialNumberNmSearchInfo", params, KD.parse_trial_list),
        )
        notes += [x for x in n if x not in notes]
        trials = (found or {}).get("trials", [])
        if not trials:
            notes.append(NO_DATA_NOTE + f" — 심판번호 {text}를 찾지 못했습니다.")
            return None, cached
        if len(trials) > 1:
            notes.append(f"심판번호 {text}로 {len(trials)}건이 걸려 첫 번째({trials[0]['trialNumber']})를 봤습니다.")
        return trials[0]["trialNumber"], cached

    async def _kipris_parse(self, gateway: str, service: str, op: str, params: dict, parser):
        xml = await (self.kipris.rest(service, op, params) if gateway == "rest" else self.kipris.kipi(service, op, params))
        return parser(xml)

    async def kr_trials(
        self, application_number: str | None = None, trial_number: str | None = None, include_history: bool = False
    ) -> dict:
        query: dict[str, Any] = _drop_empty({"applicationNumber": application_number, "trialNumber": trial_number})

        async def body() -> dict:
            if bool(application_number) == bool(trial_number):
                raise PatentApiError(E.INVALID_INPUT, "application_number(그 출원의 심판 목록)와 trial_number(심판 상세) 중 하나만 넣어 주세요.")
            notes: list[str] = []
            if application_number:
                _, digits = normalize_kr_application_any(application_number)
                query.clear()
                query["applicationNumber"] = digits
                params = {"applicationNumber": digits, "docsCount": 100}
                data, cached, n = await self._kp(
                    "trial", "kr_trials", "applicationNumberSearchInfo", params, self.settings.ttl_docs,
                    lambda: self._kipris_parse("rest", "judgmentInfoSearchService", "applicationNumberSearchInfo", params, KD.parse_trial_list),
                )
                notes += n
                if not data:
                    notes.append(NO_DATA_NOTE + " — 이 출원에 걸린 심판이 없거나 아직 반영되지 않았습니다.")
                    return envelope_ok(KIPRIS, query, None, cached=cached, notes=notes)
                notes.append("심판 상세(청구취지·심결·확정·당사자)는 trial_number로, 심결문 PDF는 kr_trial_download로 봅니다.")
                return envelope_ok(KIPRIS, query, {"applicationNumber": format_kr_application(digits), **data}, cached=cached, notes=notes)
            t13, cached0 = await self._trial_number(trial_number or "", notes)
            query.clear()
            query["trialNumber"] = t13 or trial_number
            if not t13:
                return envelope_ok(KIPRIS, query, None, cached=cached0, notes=notes)
            params = {"trialNumber": t13}
            data, cached, n = await self._kp(
                "trial", "kr_trials", "getBibliographyDetailInfoSearch", params, self.settings.ttl_docs,
                lambda: self._kipris_parse("kipi", "judgmentInfoSearchService", "getBibliographyDetailInfoSearch", params, KD.parse_trial_biblio),
            )
            notes += [x for x in n if x not in notes]
            if not data:
                notes.append(NO_DATA_NOTE)
                return envelope_ok(KIPRIS, query, None, cached=cached and cached0, notes=notes)
            data = dict(data)
            if not include_history:
                data.pop("history", None)
            if data.get("hasDecisionDocument"):
                notes.append("심결문 PDF는 kr_trial_download로 받습니다.")
            return envelope_ok(KIPRIS, query, data, cached=cached and cached0, notes=notes)

        return await self._guard(KIPRIS, query, body)

    async def kr_trial_download(self, trial_number: str, save_dir: str | None = None, label: str | None = None) -> dict:
        query: dict[str, Any] = _drop_empty({"trialNumber": trial_number, "label": label})

        async def body() -> dict:
            tag = PDF.clean_label(label)
            root = PDF.allowed_root(self.settings.pdf_allowed_dir)
            directory = PDF.resolve_save_dir(save_dir, self.settings.pdf_allowed_dir)
            notes: list[str] = []
            t13, _ = await self._trial_number(trial_number, notes)
            query.update({"trialNumber": t13 or trial_number, "saveDir": str(directory)})
            if not t13:
                return envelope_ok(KIPRIS, query, None, notes=notes)
            stem = f"{tag}_KR_trial_{t13}" if tag else f"KR_trial_{t13}"
            first = directory / f"{stem}.pdf"
            if first.exists():
                done = self._pdf_existing(directory, first.name, "decision", query, notes, KIPRIS)
                done["data"]["trialNumber"] = t13
                return done
            params = {"trialNumber": t13}
            files, _, n = await self._fetch(
                tool="kr_trial_download", cache_params=None, ttl=0, product="trial",
                fetch=lambda: self._kipris_parse("kipi", "judgmentInfoSearchService", "getJudDocumentInfoSearch", params, KD.parse_trial_docs),
            )
            notes += [x for x in n if x not in notes]
            usable = [f for f in files or [] if f.get("open") is not False]
            if not usable:
                notes.append(NO_DATA_NOTE + (" — 심결문이 공개되지 않았습니다." if files else " — 심결문 파일이 없습니다(진행 중인 심판 등)."))
                return envelope_ok(KIPRIS, query, None, notes=notes)
            saved = []
            for i, f in enumerate(usable, 1):
                name = f"{stem}.pdf" if i == 1 else f"{stem}_{i}.pdf"
                data = await self.kipris.download(f["url"])
                try:
                    path = PDF.save_new(directory, name, data, root)
                    saved.append({"path": str(path), **PDF.describe(data)})
                except FileExistsError:
                    saved.append({"path": str(directory / name), "alreadyExists": True})
            if len(saved) == 1:
                out = {"trialNumber": t13, "source": "KIPRIS", **saved[0]}
            else:
                out = {"trialNumber": t13, "source": "KIPRIS", "files": saved}
                notes.append(f"심결문 파일이 {len(saved)}개입니다.")
            return envelope_ok(KIPRIS, query, out, notes=notes)

        return await self._guard(KIPRIS, query, body)

    # --- 한국특허영문초록(KPA) ------------------------------------------

    async def kr_english_abstract(self, application_number: str) -> dict:
        query: dict[str, Any] = {"input": application_number}

        async def body() -> dict:
            digits = normalize_kr_application_number(application_number)
            query.clear()
            query["applicationNumber"] = digits
            params = {"applicationNumber": digits}
            data, cached, notes = await self._kp(
                "kpa", "kr_english_abstract", "bibliographicInfo", params, self.settings.ttl_biblio,
                lambda: self._kipris_parse("rest", "KpaBibliographicService", "bibliographicInfo", params, KD.parse_kpa),
            )
            if not data:
                notes.append(NO_DATA_NOTE + " — KPA 영문초록이 없거나(공개 전·최근 공개) 아직 만들어지지 않았습니다.")
                return envelope_ok(KIPRIS, query, None, cached=cached, notes=notes)
            notes.append("한국특허정보원이 만든 영문 초록(KPA)입니다. 끝의 COPYRIGHT KIPO 표시는 원문 그대로입니다.")
            return envelope_ok(KIPRIS, query, {"applicationNumber": format_kr_application(digits), **data}, cached=cached, notes=notes)

        return await self._guard(KIPRIS, query, body)

    # --- 디자인(KIPRIS 디자인 공보) --------------------------------------

    async def _ds(self, op: str, params: dict, parser, *, rest: bool = False):
        xml = await (self.kipris.rest(DS.SERVICE, op, params) if rest else self.kipris.kipi(DS.SERVICE, op, params))
        return parser(xml)

    async def _ds_resolve(self, number: str, query: dict, notes: list[str]) -> tuple[str | None, bool]:
        """디자인 출원번호 또는 등록번호 → 출원번호(13자리). 등록번호면 검색 1회(캐시 1일)."""
        kind, digits = normalize_kr_ds_number(number)
        query.clear()
        if kind == "application":
            query["applicationNumber"] = digits
            return digits, True
        reg = format_kr_registration(digits)
        query["registrationNumber"] = reg
        params = {"registrationNumber": digits, "pageNo": 1, "numOfRows": 10, **DS.search_flags()}
        found, cached, n = await self._fetch(
            tool="kr_ds_search", cache_params=params, ttl=self.settings.ttl_search,
            fetch=lambda: self._ds("getAdvancedSearch", params, DS.parse_ds_search), product="design",
        )
        notes.extend(x for x in n if x not in notes)
        apps = [it["applicationNumber"] for it in (found or {}).get("items", [])
                if it.get("registrationNumber") == reg and it.get("applicationNumber")]
        if not apps:
            notes.append(NO_DATA_NOTE + f" — 등록번호 {reg}인 디자인을 찾지 못했습니다.")
            return None, cached
        app = re.sub(r"\D", "", apps[0])
        query["applicationNumber"] = app
        notes.append(f"등록번호 {reg}의 출원번호 {apps[0]}로 조회했습니다.")
        return app, cached

    async def kr_ds_search(
        self,
        article_name: str | None = None,
        keyword: str | None = None,
        applicant: str | None = None,
        creator: str | None = None,
        right_holder: str | None = None,
        design_classes: list[str] | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        statuses: list[str] | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> dict:
        query: dict[str, Any] = _drop_empty(
            {
                "articleName": article_name,
                "keyword": keyword,
                "applicant": applicant,
                "creator": creator,
                "rightHolder": right_holder,
                "designClasses": design_classes or None,
                "dateFrom": date_from,
                "dateTo": date_to,
                "statuses": statuses or None,
                "page": page,
                "pageSize": page_size,
            }
        )

        async def body() -> dict:
            text = {k: (v or "").strip() or None for k, v in (
                ("articleName", article_name), ("free", keyword), ("applicantName", applicant),
                ("inventorName", creator), ("regPrivilegeName", right_holder),
            )}
            classes = _tm_codes(design_classes, "design_classes", r"[A-Z]\d{1,6}[A-Z]{0,2}")
            if not any([*text.values(), classes]):
                raise PatentApiError(
                    E.INVALID_INPUT, "article_name, keyword, applicant, creator, right_holder, design_classes 중 하나는 넣어야 합니다."
                )
            bad = [s for s in statuses or [] if s not in DS.STATUS_FLAGS]
            if bad:
                raise PatentApiError(E.INVALID_INPUT, f"statuses는 {', '.join(DS.STATUS_FLAGS)} 중에서 고릅니다(입력: {', '.join(bad)}).")
            p = max(int(page or 1), 1)
            rows = min(max(int(page_size or 20), 1), SEARCH_MAX_ROWS)
            d_from, d_to = _yyyymmdd(date_from, "date_from"), _yyyymmdd(date_to, "date_to")
            date_range = f"{d_from or '19480101'}~{d_to or '20991231'}" if (d_from or d_to) else None
            params = _drop_empty(
                {
                    **text,
                    "designMainClassification": classes,
                    "applicationDate": date_range,
                    "pageNo": p,
                    "numOfRows": rows,
                    "sortSpec": "AD",
                    "descSort": "true",
                    **DS.search_flags(statuses),
                }
            )
            query["page"], query["pageSize"] = p, rows
            env, data = await self._run(
                source=KIPRIS, tool="kr_ds_search", query=query, cache_params=params, ttl=self.settings.ttl_search,
                fetch=lambda: self._ds("getAdvancedSearch", params, DS.parse_ds_search), kipris=True, product="design",
            )
            if data is None:
                env["notes"] = [n if n != NO_DATA_NOTE else "검색 결과 없음" for n in env["notes"]]
            else:
                total = data.get("totalCount", 0)
                if total > p * rows:
                    env["notes"].append(f"전체 {total}건 중 {p}쪽({rows}건씩)입니다. page를 올려 다음 쪽을 볼 수 있습니다.")
                env["notes"].append("출원일 최신순입니다. 창작 요점·도면 수·행정처리 등 상세는 출원번호로 kr_ds_biblio를 부릅니다.")
            env["data"] = data
            return env

        return await self._guard(KIPRIS, query, body)

    async def kr_ds_biblio(self, number: str, include_history: bool = False) -> dict:
        query: dict[str, Any] = {"input": number}

        async def body() -> dict:
            notes: list[str] = []
            app, cached0 = await self._ds_resolve(number, query, notes)
            if not app:
                return envelope_ok(KIPRIS, query, None, cached=cached0, notes=notes)
            params = {"applicationNumber": app}
            data, cached, n = await self._kp(
                "design", "kr_ds_biblio", "getBibliographyDetailInfoSearch", params, self.settings.ttl_docs,
                lambda: self._ds("getBibliographyDetailInfoSearch", params, DS.parse_ds_biblio),
            )
            notes += [x for x in n if x not in notes]
            if not data:
                notes.append(NO_DATA_NOTE)
                notes.append(
                    f"{format_kr_application(app)}을(를) 출원번호로 조회했습니다. 공개번호·공고번호는 출원번호와 모양이 같아 "
                    "다른 디자인이 걸리거나 자료 없음이 됩니다. 등록번호라면 30-1234567 모양으로 넣으세요."
                )
                return envelope_ok(KIPRIS, query, None, cached=cached and cached0, notes=notes)
            data = dict(data)
            if not include_history:
                data.pop("history", None)
            if data.get("secretDesign"):
                notes.append("비밀디자인으로 청구된 출원입니다. 비밀기간 동안은 도면·공보가 공개되지 않습니다.")
            notes.append("등록디자인공보·공개디자인공보 PDF와 도면 이미지는 kr_ds_download로 받습니다.")
            return envelope_ok(KIPRIS, query, data, cached=cached and cached0, notes=notes)

        return await self._guard(KIPRIS, query, body)

    async def kr_ds_download(
        self, number: str, part: str = "auto", save_dir: str | None = None, label: str | None = None
    ) -> dict:
        query: dict[str, Any] = _drop_empty({"input": number, "part": part, "label": label})

        async def body() -> dict:
            if part not in DS_PARTS:
                raise PatentApiError(E.INVALID_INPUT, "part는 auto(등록공보 없으면 공개공보), registration, opening, image 중 하나입니다.")
            tag = PDF.clean_label(label)
            root = PDF.allowed_root(self.settings.pdf_allowed_dir)
            directory = PDF.resolve_save_dir(save_dir, self.settings.pdf_allowed_dir)
            notes: list[str] = []
            app, _ = await self._ds_resolve(number, query, notes)
            query.update(_drop_empty({"input": number, "part": part, "label": label, "saveDir": str(directory)}))
            if not app:
                return envelope_ok(KIPRIS, query, None, notes=notes)
            disp = format_kr_application(app)
            stem = f"{tag}_KR{disp}" if tag else f"KR{disp}"
            if part == "image":
                return await self._ds_images(app, stem, directory, root, query, notes)
            for gz in (("registration", "opening") if part == "auto" else (part,)):
                op, title, tail = DS_GAZETTES[gz]
                name = f"{stem}_{tail}.pdf"
                done = self._pdf_existing(directory, name, gz, query, notes, KIPRIS)
                if done:
                    done["data"].update({"applicationNumber": disp, "gazette": title})
                    return done
                files, _, n = await self._fetch(
                    tool=f"kr_ds_download:{gz}", cache_params=None, ttl=0, product="design",
                    fetch=lambda op=op: self._ds(op, {"applicationNumber": app}, DS.parse_ds_gazettes, rest=True),
                )
                notes.extend(x for x in n if x not in notes)
                if not files:
                    if part == "auto":
                        notes.append(f"{title}가 없습니다.")
                    continue
                if len({f["url"] for f in files}) > 1:
                    notes.append(f"{title} 파일이 {len(files)}개라(복수디자인) 첫 번째만 받았습니다.")
                data = await self.kipris.download(files[0]["url"])
                return self._pdf_saved(KIPRIS, directory, root, name, data, gz, query, notes,
                                       {"applicationNumber": disp, "gazette": title})
            notes.append(NO_DATA_NOTE)
            notes.append("등록 전이고 공개신청도 없으면 공보가 없습니다(비밀디자인은 비밀기간 동안 없음). 도면은 part=image로 받습니다.")
            return envelope_ok(KIPRIS, query, None, notes=notes)

        return await self._guard(KIPRIS, query, body)

    async def _ds_images(self, app: str, stem: str, directory, root, query: dict, notes: list[str]) -> dict:
        files, _, n = await self._fetch(
            tool="kr_ds_download:image", cache_params=None, ttl=0, product="design",
            fetch=lambda: self._ds("getSixImageInfoSearch", {"applicationNumber": app}, DS.parse_ds_images),
        )
        notes.extend(x for x in n if x not in notes)
        if not files:
            notes.append(NO_DATA_NOTE + " — 도면 이미지가 없습니다(비밀디자인 등).")
            return envelope_ok(KIPRIS, query, None, notes=notes)
        saved, existed = [], 0
        for i, f in enumerate(files):
            base = f"{stem}_DS_{f.get('designNumber') or 'M001'}_{DS.safe_image_name(f.get('name'), i)}"
            guess = (f.get("name") or "").rsplit(".", 1)[-1].lower().replace("jpeg", "jpg")
            if guess in ("jpg", "png", "gif") and (directory / f"{base}.{guess}").exists():
                existed += 1
                saved.append({"path": str(directory / f"{base}.{guess}"), "alreadyExists": True})
                continue
            data = await self.kipris.download(f["url"], expect="image")
            name = f"{base}.{image_ext(data)}"
            try:
                path = PDF.save_new(directory, name, data, root)
                saved.append({"path": str(path), "bytes": len(data)})
            except FileExistsError:
                existed += 1
                saved.append({"path": str(directory / name), "alreadyExists": True})
        if existed:
            notes.append("같은 이름의 파일이 이미 있어 그 파일은 받지 않았습니다(덮어쓰지 않음).")
        notes.append(f"도면 이미지 {len(files)}장입니다(파일 이름 끝 번호가 도면 순서).")
        data = {"applicationNumber": format_kr_application(app), "gazette": "디자인 도면", "files": saved}
        return envelope_ok(KIPRIS, query, data, notes=notes)

    def product_statuses(self) -> list[dict]:
        key = self.settings.kipris_service_key
        out = []
        for p in PRODUCT_LIST:
            st = self.quota.product_status(p.key, key)
            label = "확인 안 함"
            if st:
                label = "신청됨" if st["status"] == SUBSCRIBED else "미신청"
            out.append(
                _drop_empty(
                    {
                        "key": p.key,
                        "name": p.name,
                        "enabled": self.settings.product_enabled(p.key),
                        "status": label,
                        "checkedAt": st["checkedAt"] if st else None,
                        "tools": ", ".join(p.tools),
                    }
                )
            )
        return out

    async def quota_status(self, recheck_products: bool = False) -> dict:
        query: dict[str, Any] = {"recheckProducts": True} if recheck_products else {}

        async def body() -> dict:
            notes = []
            if recheck_products:
                n = self.quota.clear_product_status(NOT_SUBSCRIBED)
                notes.append(f"'미신청' 기록 {n}건을 지웠습니다. 다음 조회 때 KIPRIS에 다시 확인합니다.")
            data = self.quota.status()
            data["kiprisProducts"] = self.product_statuses()
            data["keys"] = {
                "kipris": bool(self.settings.kipris_service_key),
                "epoOps": bool(self.settings.epo_consumer_key and self.settings.epo_consumer_secret),
            }
            if data["ops"] is None:
                notes.append("OPS 사용량 헤더가 아직 기록되지 않았습니다(OPS를 한 번 호출하면 기록됨).")
            else:
                header = (data["ops"].get("headers") or {}).get("x-throttling-control") or ""
                services = {
                    m.group(1): {"state": m.group(2).lower(), "perMinute": int(m.group(3))}
                    for m in re.finditer(r"(\w+)=(\w+):(\d+)", header)
                }
                if services:
                    data["opsThrottle"] = services
                    notes.append(
                        "opsThrottle은 OPS 서비스별 혼잡도(green→yellow→red→black)와 지금의 분당 허용 횟수입니다. "
                        "ep_register(EP Register)는 따로 항목이 없습니다(2026-10 실측). 기타(other)로 묶이는 것으로 보입니다."
                    )
            warn = self.quota.kipris_warning()
            if warn:
                notes.append(warn)
            notes.append(
                "kiprisProducts의 status: 신청됨/미신청은 실제 호출 결과로 안 것이고, '확인 안 함'은 아직 그 상품을 부르지 않은 것입니다. "
                "미신청 기록은 하루 뒤 다시 확인합니다. 월 호출 한도는 신청한 상품 전체 합산입니다."
            )
            notes.extend(self.settings.config_warnings)
            return envelope_ok("internal", query, data, notes=notes)

        return await self._guard("internal", query, body)


def _pdf_candidates(docs: list[dict]) -> list[dict]:
    return [_drop_empty({"number": d.get("publicationNumber"), "kind": d.get("kind"),
                         "pages": (d["instances"].get("full") or {}).get("pages")}) for d in docs]


def _pdf_listing(cands: list[dict]) -> str:
    return ", ".join(f"{c['number']}({c.get('pages', '?')}쪽)" for c in cands)


def _drop_empty(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None and v != ""}


def _relabel_registration(data: dict, right: str) -> dict:
    """등록사항(RegistrationService)은 특허식 이름으로 온다. 상표·디자인이면 알맞은 이름으로 바꾼다.

    상표: classCode=상품류(예: 09), claimCount=지정상품 수. 디자인: claimCount=디자인 수(실측).
    """
    if right == "patent":
        return data
    if "ipc" in data:
        data["classCode"] = data.pop("ipc")
    if "claimCount" in data:
        data["goodsCount" if right == "trademark" else "designCount"] = data.pop("claimCount")
    for old, new in (("inventionTitle", "title"), ("inventionTitleEng", "titleEng")):
        if old in data:
            data[new] = data.pop(old)
    data["rightType"] = "상표" if right == "trademark" else "디자인"
    return data


def _tm_codes(values: list[str] | None, label: str, pattern: str, fix=lambda c: c, valid=lambda c: True) -> str | None:
    """상품류·유사군·도형코드 목록 → KIPRIS 검색 값('09+35'). 여러 개는 '+'로 묶어 OR 검색이 된다(2026-10 실측).

    목록 항목 안의 쉼표·공백도 나눈다(['9, 35'] → '09+35').
    """
    out: list[str] = []
    for raw in values or []:
        for code in re.split(r"[\s,;+|/]+", str(raw).upper()):
            code = code.replace(".", "").replace("-", "")
            if not code:
                continue
            if not re.fullmatch(pattern, code) or not valid(code):
                raise PatentApiError(E.INVALID_INPUT, f"{label}의 '{raw}'를 알아볼 수 없습니다.")
            code = fix(code)
            if code not in out:
                out.append(code)
    return "+".join(out) or None


def _ranges(nums: list[int]) -> str:
    """[1,2,3,5,7,8] → '1-3, 5, 7-8'"""
    nums = sorted(set(nums))
    out: list[str] = []
    start = prev = None
    for n in nums:
        if start is None:
            start = prev = n
        elif n == prev + 1:
            prev = n
        else:
            out.append(f"{start}-{prev}" if start != prev else f"{start}")
            start = prev = n
    if start is not None:
        out.append(f"{start}-{prev}" if start != prev else f"{start}")
    return ", ".join(out)
