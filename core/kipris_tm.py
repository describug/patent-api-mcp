"""KIPRIS Plus '상표 출원 속보'(trademarkInfoSearchService) 요청 인자·응답 파싱.

모두 네트워크 없는 순수 함수다. 자료가 없으면 None을 돌려준다(오류와 구분).
필드 구조는 KIPRIS Plus 상품 설명서(DBII_000000000000012)와 2026-10-15 실제 응답(tests/fixtures/real_kipris_tm_*.xml)을 따른다.

- getAdvancedSearch(kipo-api)         : 항목별 검색. 구분 표시 세 묶음이 각각 하나 이상 true여야 한다.
- getBibliographyDetailInfoSearch     : 출원번호 → 서지 상세(지정상품·유사군·비엔나코드·행정처리 등)
- getAnnFullTextInfoSearch(kipo-api)  : 출원번호 → 출원공고상표공보 PDF 주소
- trademarkRegGazetteInfo(openapi/rest): 출원번호 → 등록공고상표공보 PDF 주소
- getSampleImageInfoSearch(kipo-api)  : 출원번호 → 상표 견본 이미지 주소
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Any

from .kipris import _items, check_header, file_url, format_kr_number, format_kr_register_number, normalize_date, parse_xml
from .kipris_docs import _drop_none, _val

SERVICE = "trademarkInfoSearchService"

# 권리 상태 → 검색 구분 표시
STATUS_FLAGS: dict[str, str] = {
    "출원": "application",
    "공고": "publication",
    "등록": "registration",
    "거절": "refused",
    "소멸": "expiration",
    "취하": "withdrawal",
    "무효": "cancel",
    "포기": "abandonment",
}
# 상표 유형(40 상표, 41 서비스표, 45 상표·서비스표, 42 업무표장, 43 단체표장, 44 지리적표시단체표장,
# 마드리드 국제등록상표, 47 증명표장, 48 지리적증명표장)과 표장 구성(문자·도형·소리·색채 등). 검색은 항상 전부 켠다.
MARK_TYPE_FLAGS = (
    "trademark", "serviceMark", "trademarkServiceMark", "businessEmblem", "collectiveMark",
    "geoOrgMark", "internationalMark", "certMark", "geoCertMark",
)
COMPOSITION_FLAGS = (
    "character", "figure", "compositionCharacter", "figureComposition", "sound", "fragrance", "color",
    "dimension", "colorMixed", "hologram", "motion", "visual", "invisible",
)


def search_flags(statuses: list[str] | None = None) -> dict[str, str]:
    """getAdvancedSearch 구분 표시. 권리 상태는 고른 것만(비우면 전부), 상표 유형·표장 구성은 전부 켠다.

    세 묶음 중 하나라도 빠지면 KIPRIS가 resultCode 10(INVALID_REQUEST_PARAMETER_ERROR)을 준다(2026-10 실측).
    """
    wanted = set(statuses or STATUS_FLAGS)
    flags = {flag: "true" for name, flag in STATUS_FLAGS.items() if name in wanted}
    flags.update({f: "true" for f in MARK_TYPE_FLAGS})
    flags.update({f: "true" for f in COMPOSITION_FLAGS})
    return flags


def _split(value: str | None) -> list[str]:
    return [p.strip() for p in (value or "").split("|") if p.strip()]


def _space(value: str | None) -> str | None:
    """'국내상표  영문상표 일반상표' → '국내상표 영문상표 일반상표'"""
    return (re.sub(r"\s+", " ", value).strip() or None) if value else None


# ---------------------------------------------------------------------------
# 검색
# ---------------------------------------------------------------------------


def parse_tm_search(xml_text: str) -> dict | None:
    """getAdvancedSearch 응답 → {'totalCount', 'items'}. 결과가 없으면 None."""
    root = parse_xml(xml_text)
    if check_header(root):
        return None
    items = []
    for it in root.iter("item"):
        if it.find("applicationNumber") is None and it.find("title") is None:
            continue
        intl = _drop_none({"number": _val(it, "internationalRegisterNumber"), "date": normalize_date(_val(it, "internationalRegisterDate"))})
        items.append(
            _drop_none(
                {
                    "applicationNumber": format_kr_number(_val(it, "applicationNumber")),
                    "referenceNumber": format_kr_number(_val(it, "appReferenceNumber")),
                    "applicationDate": normalize_date(_val(it, "applicationDate")),
                    "trademarkName": _val(it, "title"),
                    "status": _val(it, "applicationStatus"),
                    "classes": _split(_val(it, "classificationCode")),
                    "applicants": _split(_val(it, "applicantName")),
                    "agent": _val(it, "agentName"),
                    "rightHolders": _split(_val(it, "regPrivilegeName")),
                    "publicationNumber": format_kr_number(_val(it, "publicationNumber")),
                    "publicationDate": normalize_date(_val(it, "publicationDate")),
                    "registrationNumber": format_kr_register_number(_val(it, "registrationNumber")),
                    "registrationDate": normalize_date(_val(it, "registrationDate")),
                    "registrationPublicationNumber": format_kr_number(_val(it, "registrationPublicNumber")),
                    "registrationPublicationDate": normalize_date(_val(it, "registrationPublicDate")),
                    "internationalRegistration": intl,
                    "priority": _drop_none({"number": _val(it, "priorityNumber"), "date": normalize_date(_val(it, "priorityDate"))}),
                    "viennaCodes": _split(_val(it, "viennaCode")),
                    "hasGazette": {"Y": True, "N": False}.get((_val(it, "fullText") or "").upper()),
                }
            )
        )
    total_raw = root.findtext(".//totalCount")
    try:
        total = int(total_raw) if total_raw else len(items)
    except ValueError:
        total = len(items)
    if total == 0 and not items:
        return None
    return {"totalCount": total, "items": items}


# ---------------------------------------------------------------------------
# 서지 상세
# ---------------------------------------------------------------------------


def _goods(rows: list[ET.Element]) -> list[dict]:
    """지정상품. 같은 류·같은 이름이 유사군코드마다 따로 오므로 하나로 묶는다(순서 유지)."""
    merged: dict[tuple, dict] = {}
    for x in rows:
        cls = _val(x, "mainCode")
        name = _val(x, "productName") or _val(x, "productNameEng")
        if not name:
            continue
        g = merged.setdefault((cls, name), {"class": cls, "name": name, "nameEng": _val(x, "productNameEng"), "similarityCodes": []})
        code = _val(x, "subCode")
        if code and code not in g["similarityCodes"]:
            g["similarityCodes"].append(code)
    return [_drop_none(g) for g in merged.values()]


def _flag(value: str | None) -> bool | None:
    return {"Y": True, "N": False}.get((value or "").strip().upper())


def parse_tm_biblio(xml_text: str) -> dict | None:
    """getBibliographyDetailInfoSearch 응답 → dict. 자료가 없으면(빈 배열들) None."""
    root = parse_xml(xml_text)
    if check_header(root):
        return None
    summary = root.find(".//biblioSummaryInfoArray/biblioSummaryInfo")
    if summary is None:
        return None

    def s(tag: str) -> str | None:
        return _val(summary, tag)

    def people(array_tag: str, item_tag: str, code_tag: str) -> list[dict]:
        out = []
        for x in _items(root, array_tag, item_tag):
            p = _drop_none({"name": _val(x, "nameKoreanLong"), "code": _val(x, code_tag), "country": _val(x, "nationalCode")})
            if p:
                out.append(p)
        return out

    data: dict[str, Any] = {
        "applicationNumber": format_kr_number(s("applicationNumber")),
        "referenceNumber": format_kr_number(s("appReferenceNumber")),
        "applicationDate": normalize_date(s("applicationDate")),
        "trademarkName": s("productName"),
        "trademarkNameEng": s("productNameEng"),
        "status": s("registerStatus"),
        "finalDisposal": s("lastDisposalCode"),
        "finalDisposalDate": normalize_date(s("lastDisposalDate")),
        "markType": _space(s("trademarkDivisionCode")),
        "publicationNumber": format_kr_number(s("publicationNumber")),
        "publicationDate": normalize_date(s("publicationDate")),
        "registrationNumber": format_kr_register_number(s("registrationNumber")),
        "registrationDate": normalize_date(s("registrationDate")),
        "registrationPublicationNumber": format_kr_number(s("registrationPublicNumber")),
        "registrationPublicationDate": normalize_date(s("registrationPublicDate")),
        "internationalRegistration": _drop_none(
            {
                "number": s("internationalRegisterNumber"),
                "date": normalize_date(s("internationalRegisterDate")),
                "designationDate": normalize_date(s("designateDate")),
            }
        ),
        "retroactiveDate": normalize_date(s("retroDate")),
        "trialRequested": True if _flag(s("trlFlag")) else None,
        "applicants": people("applicantInfoArray", "applicantInfo", "applicantCode"),
        "agents": people("agentInfoArray", "agentInfo", "agentCode"),
        "niceClasses": [
            _drop_none({"code": _val(x, "cd"), "edition": _val(x, "ver"), "title": _val(x, "koNm") or _val(x, "enNm")})
            for x in _items(root, "vfersionInfoArray", "vfersionInfo")
        ],
        "designatedGoods": _goods(_items(root, "asignProductArray", "asignProduct")),
        "similarityCodes": [c for c in (_val(x, "similarCode") for x in _items(root, "similarityCodeInfoArray", "similarityCodeInfo")) if c],
        "viennaCodes": [
            _drop_none({"code": _val(x, "viennaCode"), "description": _val(x, "viennaCodeDescription")})
            for x in _items(root, "viennaCodeInfoArray", "viennaCodeInfo")
        ],
        "partiallyRejectedGoods": _goods(_items(root, "partialRejectInfoArray", "partialRejectInfo")),
        "priorities": [
            _drop_none(
                {
                    "country": _val(x, "priorityApplicationCountry"),
                    "number": _val(x, "priorityApplicationNumber"),
                    "date": normalize_date(_val(x, "priorityApplicationDate")),
                }
            )
            for x in _items(root, "priorityClaimInfoArray", "priorityClaimInfo")
        ],
        "originalApplications": [
            _drop_none({"number": format_kr_number(_val(x, "originalApplicationNumber")), "date": normalize_date(_val(x, "originalApplicationDate"))})
            for x in _items(root, "originalApplicationIndicationArray", "originalApplicationIndication")
        ],
        "relatedApplications": [
            _drop_none({"number": format_kr_number(_val(x, "relatedApplicationNumber")), "date": normalize_date(_val(x, "relatedApplicationDate"))})
            for x in _items(root, "applicationNumberInfoArray", "applicationNumberInfo")
        ],
        "coexistenceConsents": [
            _drop_none(
                {
                    "applicationNumber": format_kr_number(_val(x, "applicationNumber")),
                    "registrationNumber": format_kr_register_number(_val(x, "registrationNumber")),
                }
            )
            for x in _items(root, "coAgreementInfoArray", "coAgreementInfo")
        ],
        "gazettes": _drop_none(
            {
                "publication": _flag(s("publicationFlag")),
                "registrationPublication": _flag(s("registrationPublicGazetteFlag")),
                "correction": _flag(s("rePublicationFlag")),
                "sampleImage": _flag(s("imageFlag")),
            }
        ),
        "history": [
            _drop_none(
                {
                    "date": normalize_date(_val(x, "receiptSendDate")),
                    "document": _val(x, "receiptSendDocumentName"),
                    "status": _val(x, "processStateCode"),
                    "number": _val(x, "receiptSendNumber"),
                }
            )
            for x in _items(root, "administrativeMeasureInfoArray", "administrativeMeasureInfo")
        ],
    }
    for key in ("niceClasses", "viennaCodes", "priorities", "originalApplications", "relatedApplications", "coexistenceConsents", "history"):
        data[key] = [x for x in data[key] if x]
    return {k: v for k, v in data.items() if v not in (None, "", {}, [])}


# ---------------------------------------------------------------------------
# 공보·견본 파일 주소
# ---------------------------------------------------------------------------


def parse_tm_files(xml_text: str) -> list[dict] | None:
    """공고전문(getAnnFullTextInfoSearch)·등록공고공보(trademarkRegGazetteInfo)·견본(getSampleImageInfoSearch) 응답
    → [{'name', 'url', 'smallUrl'?}]. 자료가 없으면(빈 items) None.

    파일 주소는 인증키 없이 열리고 https로도 같은 파일이 온다(2026-10 실측).
    """
    root = parse_xml(xml_text)
    if check_header(root):
        return None
    out = []
    for el in root.iter():
        path = _val(el, "path")
        if not path:
            continue
        small = _val(el, "smallPath")
        out.append(_drop_none({"name": _val(el, "pdfName") or _val(el, "imageName"), "url": file_url(path),
                               "smallUrl": file_url(small) if small else None}))
    return out or None
