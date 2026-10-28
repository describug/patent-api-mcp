"""KIPRIS Plus '디자인 공보'(designInfoSearchService) 요청 인자·응답 파싱.

모두 네트워크 없는 순수 함수다. 자료가 없으면 None을 돌려준다(오류와 구분).
필드 구조는 KIPRIS Plus 상품 설명서(DBII_000000000000008)와 2026-10-15 실제 응답(tests/fixtures/real_kipris_ds_*.xml)을 따른다.

- getAdvancedSearch(kipo-api)               : 항목별 검색. 권리 상태·디자인 종류 표시를 하나도 안 주면 resultCode 10(실측)
- getBibliographyDetailInfoSearch           : 출원번호 → 서지 상세(행정처리 이력 포함)
- designRegistrationGazetteInfo(openapi/rest): 출원번호 → 등록디자인공보 PDF 주소
- designOpeningGazetteInfo(openapi/rest)    : 출원번호 → 공개디자인공보 PDF 주소
- getSixImageInfoSearch(kipo-api)           : 출원번호 → 도면(육면도 등) 이미지 주소
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Any

from .kipris import check_header, file_url, format_kr_number, format_kr_register_number, normalize_date, parse_xml
from .kipris_docs import _drop_none, _val

SERVICE = "designInfoSearchService"

# 권리 상태 → 검색 구분 표시(철자는 KIPRIS 그대로: cancle)
STATUS_FLAGS: dict[str, str] = {
    "공개": "open",
    "공고": "notice",
    "등록": "registration",
    "거절": "rejection",
    "소멸": "destroy",
    "취하": "cancle",
    "무효": "invalid",
    "포기": "abandonment",
}
# 디자인 종류(관련디자인·부분디자인·기타). 검색은 항상 전부 켠다.
KIND_FLAGS = ("simi", "part", "etc")


def search_flags(statuses: list[str] | None = None) -> dict[str, str]:
    """getAdvancedSearch 구분 표시. 권리 상태는 고른 것만(비우면 전부), 디자인 종류는 전부 켠다.

    표시를 하나도 주지 않으면 resultCode 10이다(2026-10 실측). 상태를 '등록'만 고르면 등록 상태인 것만 나온다(실측).
    """
    wanted = set(statuses or STATUS_FLAGS)
    flags = {flag: "true" for name, flag in STATUS_FLAGS.items() if name in wanted}
    flags.update({f: "true" for f in KIND_FLAGS})
    return flags


def _split(value: str | None) -> list[str]:
    return [p.strip() for p in (value or "").split("|") if p.strip()]


def _yn(value: str | None) -> bool | None:
    return {"Y": True, "N": False}.get((value or "").strip().upper())


# ---------------------------------------------------------------------------
# 검색
# ---------------------------------------------------------------------------


def parse_ds_search(xml_text: str) -> dict | None:
    """getAdvancedSearch 응답 → {'totalCount', 'items'}. 결과가 없으면 None."""
    root = parse_xml(xml_text)
    if check_header(root):
        return None
    items = []
    for it in root.iter("item"):
        if it.find("applicationNumber") is None and it.find("articleName") is None:
            continue
        items.append(
            _drop_none(
                {
                    "applicationNumber": format_kr_number(_val(it, "applicationNumber")),
                    "referenceNumber": format_kr_number(_val(it, "appReferenceNumber")),
                    "applicationDate": normalize_date(_val(it, "applicationDate")),
                    "articleName": _val(it, "articleName"),
                    "status": _val(it, "applicationStatus"),
                    "designClasses": _split(_val(it, "designMainClassification")),
                    "designNumber": _val(it, "designNumber"),
                    "applicants": _split(_val(it, "applicantName")),
                    "creators": _split(_val(it, "inventorName")),
                    "agent": _val(it, "agentName"),
                    "openNumber": format_kr_number(_val(it, "openNumber")),
                    "openDate": normalize_date(_val(it, "openDate")),
                    "publicationNumber": format_kr_number(_val(it, "publicationNumber")),
                    "publicationDate": normalize_date(_val(it, "publicationDate")),
                    "registrationNumber": format_kr_register_number(_val(it, "registrationNumber")),
                    "registrationDate": normalize_date(_val(it, "registrationDate")),
                    "internationalRegistration": _drop_none(
                        {"number": _val(it, "internationalRegisterNumber"), "date": normalize_date(_val(it, "internationalRegisterDate"))}
                    ),
                    "priority": _drop_none({"number": _val(it, "priorityNumber"), "date": normalize_date(_val(it, "priorityDate"))}),
                    "hasGazette": _yn(_val(it, "fullText")),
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


def _summary(s: ET.Element) -> dict[str, Any]:
    def v(tag: str) -> str | None:
        return _val(s, tag)

    return _drop_none(
        {
            "designNumber": v("designNumber"),
            "articleName": v("articleName"),
            "status": v("admstStat"),
            "registrationStatus": v("rgstTpcd"),
            "finalDisposal": v("lastDispositionDescription"),
            "finalDisposalDate": normalize_date(v("lastDispositionDate")),
            "applicationNumber": format_kr_number(v("applicationNumber")),
            "referenceNumber": format_kr_number(v("appReferenceNumber")),
            "applicationDate": normalize_date(v("applicationDate")),
            "openNumber": format_kr_number(v("openNumber")),
            "openDate": normalize_date(v("openDate")),
            "publicationNumber": format_kr_number(v("publicationNumber")),
            "publicationDate": normalize_date(v("publicationDate")),
            "registrationNumber": format_kr_register_number(v("registrationNumber")),
            "registrationDate": normalize_date(v("registrationDate")),
            "partialDesign": True if (v("partDesignFg") or "").startswith("부분") else None,
            "basicOrRelated": v("designBasicSimilarYn"),
            "multipleDesign": v("designCount"),
            "secretDesign": True if (v("dsScgrtDmndYn") or "").startswith("비밀") else None,
            "originalApplication": _drop_none(
                {"number": format_kr_number(v("originalApplicationNumber")), "date": normalize_date(v("originalApplicationDate"))}
            ),
            "relatedApplicationNumber": format_kr_number(v("relationApplicationNumber")),
            "priority": _drop_none(
                {
                    "country": v("designPriorityApplicationCountry"),
                    "number": v("designPriorityApplicationNumber"),
                    "date": normalize_date(v("designPriorityApplicationDate")),
                }
            ),
            "internationalRegistration": _drop_none(
                {"number": v("internationalRegisterNumber"), "date": normalize_date(v("internationalRegisterDate"))}
            ),
            "retroactiveDate": normalize_date(v("lastRetroDate")),
            "gazettes": _drop_none({"publication": _yn(v("pubFg")), "correction": _yn(v("repubFg")), "images": _yn(v("imgFg"))}),
        }
    )


def parse_ds_biblio(xml_text: str) -> dict | None:
    """getBibliographyDetailInfoSearch 응답 → dict. 자료가 없으면 None.

    복수디자인(M001, M002 …)이면 designs에 디자인마다 요약을 담고, 맨 위에는 첫 디자인의 값을 둔다.
    행정처리 이력은 같은 서류가 디자인 수만큼 겹쳐 오므로(실측) 하나로 줄인다.
    """
    root = parse_xml(xml_text)
    if check_header(root):
        return None
    summaries = [_summary(s) for s in root.iter("biblioSummaryInfo")]
    summaries = [s for s in summaries if s]
    if not summaries:
        return None

    def people(array_tag: str, item_tag: str, name_tag: str, code_tag: str, country_tag: str) -> list[dict]:
        arr = root.find(f".//{array_tag}")
        out, seen = [], set()
        for x in (arr.findall(item_tag) if arr is not None else []):
            p = _drop_none({"name": _val(x, name_tag), "code": _val(x, code_tag), "country": _val(x, country_tag)})
            key = (p.get("name"), p.get("code"))
            if p and key not in seen:
                seen.add(key)
                out.append(p)
        return out

    history, seen_h = [], set()
    for x in root.iter("legalStatusInfo"):
        h = _drop_none(
            {"date": normalize_date(_val(x, "rsDate")), "document": _val(x, "rsDocumentName"),
             "status": _val(x, "procSTCD"), "number": _val(x, "rsNo")}
        )
        key = tuple(h.items())
        if h and key not in seen_h:
            seen_h.add(key)
            history.append(h)
    classes: list[str] = []
    for x in root.iter("classificationCodeInfo"):
        c = _val(x, "classificationCode")
        if c and c not in classes:
            classes.append(c)
    images = sum(len(x.findall("imagePath")) for x in root.iter("designImageInfo"))
    first = dict(summaries[0])
    data: dict[str, Any] = {
        **first,
        "designClasses": classes,
        "applicants": people("applicantInfoArray", "applicantInfo", "applicantName", "applicantCode", "applicantCountry"),
        "creators": people("inventorInfoArray", "inventorInfo", "inventorName", "inventorCode", "inventorCountry"),
        "agents": people("agentInfoArray", "agentInfo", "agentName", "agentCode", "agentCountry"),
        "creativeSummary": [t for t in (_val(x, "designSummary") for x in root.iter("creativeSummaryInfo")) if t],
        "description": [t for t in (_val(x, "designDescription") for x in root.iter("creativeDescriptionInfo")) if t],
        "imageCount": images or None,
        "history": history,
    }
    if len(summaries) > 1:
        data["designs"] = summaries
    return {k: v for k, v in data.items() if v not in (None, "", {}, [])}


# ---------------------------------------------------------------------------
# 공보·도면 파일 주소
# ---------------------------------------------------------------------------


def parse_ds_gazettes(xml_text: str) -> list[dict] | None:
    """등록디자인공보·공개디자인공보(openapi/rest) → [{'name', 'url', 'designNumber'}]. 없으면(빈 items) None."""
    root = parse_xml(xml_text)
    if check_header(root):
        return None
    out = []
    for el in root.iter():
        path = _val(el, "FilePath")
        if not path:
            continue
        out.append(_drop_none({"name": _val(el, "FileName"), "url": file_url(path), "designNumber": _val(el, "DesignSerialnumber")}))
    return out or None


def parse_ds_images(xml_text: str) -> list[dict] | None:
    """getSixImageInfoSearch → [{'designNumber', 'name', 'url', 'smallUrl'}](도면 순서대로). 없으면 None."""
    root = parse_xml(xml_text)
    if check_header(root):
        return None
    out = []
    for item in root.iter("item"):
        design = _val(item, "designNumber")
        for img in item.findall("imagePath"):
            large = _val(img, "largePath")
            if not large:
                continue
            small = _val(img, "smallPath")
            out.append(_drop_none({"designNumber": design, "name": _val(img, "imageName"), "url": file_url(large),
                                   "smallUrl": file_url(small) if small else None}))
    return out or None


def safe_image_name(name: str | None, index: int) -> str:
    """도면 이미지 이름(000.jpg)에서 파일 이름에 쓸 부분만(영문·숫자). 없으면 순번."""
    stem = re.sub(r"[^0-9A-Za-z]", "", (name or "").rsplit(".", 1)[0])
    return stem or f"{index:03d}"
