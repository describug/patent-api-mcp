"""한국 상표(KIPRIS 상표 출원 속보): 번호 해석, 실제 응답 파싱, 검색 인자, 서지·공보 저장 (네트워크 없이, 2026-10-15 실측 fixture)."""

import io
from pathlib import Path

import httpx
import pytest
from pypdf import PdfWriter

from core import errors as E
from core import kipris_tm as TM
from core.errors import PatentApiError
from core.numbers import normalize_kr_application_number, normalize_kr_tm_number, normalize_ops_number
from core.quota import NOT_SUBSCRIBED

from test_products import FakeKipris, assert_no_secrets, make_service, no_sleep, run  # noqa: F401

APP = "4020250013566"
FILE_HOST = "plus.kipris.or.kr"
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 64


def make_pdf(pages: int = 1) -> bytes:
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=100, height=200)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


# --- 번호 -------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("40-2025-0013566", ("application", APP)),
        ("4020250013566", ("application", APP)),
        ("KR 40-2025-0013566", ("application", APP)),
        ("40-2025-13566", ("application", APP)),
        ("40-2026-7017155", ("application", "4020267017155")),  # 마드리드 국내 참조번호
        ("41-1995-0010409", ("application", "4119950010409")),
        ("71-2001-0000131", ("application", "7120010000131")),
        ("40-2577730", ("registration", "4025777300000")),
        ("제40-2577730호", ("registration", "4025777300000")),
        ("402577730", ("registration", "4025777300000")),
        ("4025777300000", ("registration", "4025777300000")),
        ("40-2577730-0000", ("registration", "4025777300000")),
        ("41-38469", ("registration", "4100384690000")),
    ],
)
def test_tm_number_accepts(raw, expected):
    assert normalize_kr_tm_number(raw) == expected


@pytest.mark.parametrize(
    "raw, fragment",
    [
        ("10-2020-0168607", "kr_biblio"),
        ("10-3028032", "특허"),
        ("30-2026-0012345", "디자인"),
        ("EP1234567", "형식"),
        ("40-1820-0012345", "연도"),
        ("90-2025-0013566", "40~48"),
        ("", "비어"),
    ],
)
def test_tm_number_rejects(raw, fragment):
    with pytest.raises(PatentApiError) as ei:
        normalize_kr_tm_number(raw)
    assert ei.value.code == E.INVALID_INPUT and fragment in ei.value.message


def test_patent_tools_point_to_trademark_tools():
    for call in (lambda: normalize_kr_application_number("40-2025-0013566"), lambda: normalize_ops_number("KR 40-2577730", None)):
        with pytest.raises(PatentApiError) as ei:
            call()
        assert "상표" in ei.value.message and "kr_tm_download" in ei.value.message
    with pytest.raises(PatentApiError) as ei:
        normalize_kr_application_number("43-2025-0013566")  # 단체표장
    assert "상표" in ei.value.message


# --- 파싱 -------------------------------------------------------------------


def test_search_flags_need_every_group():
    flags = TM.search_flags()
    assert {f for f in flags} == set(TM.STATUS_FLAGS.values()) | set(TM.MARK_TYPE_FLAGS) | set(TM.COMPOSITION_FLAGS)
    assert set(flags.values()) == {"true"}
    only = TM.search_flags(["등록", "공고"])
    assert {k for k in only if k in TM.STATUS_FLAGS.values()} == {"registration", "publication"}
    assert all(f in only for f in TM.MARK_TYPE_FLAGS + TM.COMPOSITION_FLAGS)


def test_parse_real_search(fixture_text):
    s = TM.parse_tm_search(fixture_text("real_kipris_tm_search.xml"))
    assert s["totalCount"] == 126 and len(s["items"]) == 3
    pending, registered, refused = s["items"]
    assert pending["applicationNumber"] == "40-2025-0126656" and pending["status"] == "출원" and pending["hasGazette"] is False
    assert registered == {
        "applicationNumber": "40-2025-0013566",
        "applicationDate": "2025-01-24",
        "trademarkName": "Galaxy XR",
        "status": "등록",
        "classes": ["09"],
        "applicants": ["삼성전자주식회사", "삼성물산 주식회사"],
        "agent": "특허법인성암",
        "rightHolders": ["삼성전자주식회사 SAMSUNG ELECTRONICS CO, LTD", "삼성물산 주식회사 Samsung C&T Corporation"],
        "publicationNumber": "40-2026-0054105",
        "publicationDate": "2026-04-08",
        "registrationNumber": "40-2577730",
        "registrationDate": "2026-08-05",
        "registrationPublicationNumber": "40-2026-0096039",
        "registrationPublicationDate": "2026-08-10",
        "hasGazette": True,
    }
    assert refused["status"] == "거절"


def test_parse_real_search_madrid(fixture_text):
    item = TM.parse_tm_search(fixture_text("real_kipris_tm_search_madrid.xml"))["items"][0]
    assert "applicationNumber" not in item and item["referenceNumber"] == "40-2026-7017155"
    assert item["internationalRegistration"] == {"number": "1927560", "date": "2026-06-09"}
    assert item["priority"] == {"number": "96306", "date": "2025-12-10"}


def test_parse_real_biblio(fixture_text):
    b = TM.parse_tm_biblio(fixture_text("real_kipris_tm_biblio.xml"))
    assert b["applicationNumber"] == "40-2025-0013566" and b["trademarkNameEng"] == "Galaxy XR" and "trademarkName" not in b
    assert b["status"] == "등록" and b["finalDisposal"] == "등록결정(일반)" and b["markType"] == "국내상표 영문상표 일반상표"
    assert b["registrationNumber"] == "40-2577730" and b["registrationPublicationNumber"] == "40-2026-0096039"
    assert b["applicants"][0] == {"name": "삼성전자주식회사", "code": "119981042713", "country": "대한민국"}
    assert b["agents"] == [{"name": "특허법인성암", "code": "920181000011", "country": "대한민국"}]
    assert b["niceClasses"][0]["code"] == "09류11판"
    # 같은 지정상품이 유사군코드마다 따로 온다 → 하나로 묶음(47행 → 36개)
    assert len(b["designatedGoods"]) == 36
    assert {"class": "09", "name": "가상현실 체험용 헤드셋", "similarityCodes": ["G390702", "G390799"]} in b["designatedGoods"]
    assert len(b["similarityCodes"]) == 12 and "G390802" in b["similarityCodes"]
    assert b["gazettes"] == {"publication": True, "registrationPublication": True, "correction": False, "sampleImage": True}
    assert [h["document"] for h in b["history"]][:3] == ["[상표등록출원][상표]상표등록출원서", "출원공고결정서", "등록결정서"]
    assert b["history"][0]["date"] == "2025-01-24"


def test_parse_real_biblio_madrid_and_nodata(fixture_text):
    m = TM.parse_tm_biblio(fixture_text("real_kipris_tm_biblio_madrid.xml"))
    assert m["referenceNumber"] == "40-2026-7017155" and "applicationNumber" not in m
    assert m["markType"].startswith("국제등록상표(마드리드)") and m["internationalRegistration"]["number"] == "1927560"
    assert m["priorities"] == [{"country": "자메이카", "number": "96306", "date": "2025-12-10"}]
    assert TM.parse_tm_biblio(fixture_text("real_kipris_tm_biblio_nodata.xml")) is None


def test_parse_real_files(fixture_text):
    (ann,) = TM.parse_tm_files(fixture_text("real_kipris_tm_ann.xml"))
    (reg,) = TM.parse_tm_files(fixture_text("real_kipris_tm_reggazette.xml"))
    (img,) = TM.parse_tm_files(fixture_text("real_kipris_tm_image.xml"))
    assert ann["name"] == reg["name"] == "4020250013566.pdf" and ann["url"] != reg["url"]
    assert ann["url"].startswith("https://plus.kipris.or.kr/openapi/fileToss.jsp?arg=")
    assert img["name"] == "4020250013566_tm000001.jpg" and img["smallUrl"] != img["url"]
    assert TM.parse_tm_files(fixture_text("real_kipris_tm_ann_nodata.xml")) is None
    assert TM.parse_tm_files(fixture_text("real_kipris_tm_reggazette_nodata.xml")) is None


def test_parse_bad_param_is_error(fixture_text):
    with pytest.raises(PatentApiError) as ei:
        TM.parse_tm_search(fixture_text("real_kipris_tm_bad_param.xml"))
    assert ei.value.code == E.UPSTREAM_BAD_REQUEST and ei.value.upstream_code == "10"


# --- 서비스 -----------------------------------------------------------------


TM_MAP = {
    "getAdvancedSearch": "real_kipris_tm_search.xml",
    "getBibliographyDetailInfoSearch": "real_kipris_tm_biblio.xml",
    "getAnnFullTextInfoSearch": "real_kipris_tm_ann.xml",
    "trademarkRegGazetteInfo": "real_kipris_tm_reggazette.xml",
    "getSampleImageInfoSearch": "real_kipris_tm_image.xml",
}


class TmRouter(FakeKipris):
    """KIPRIS API는 오퍼레이션 이름으로, 파일 주소(plus.kipris.or.kr)는 file_body로 답한다."""

    def __init__(self, fixture_text, overrides=None, file_body=None):
        super().__init__(fixture_text, {**TM_MAP, **(overrides or {})})
        self.file_body = file_body

    def __call__(self, request):
        if request.url.host == FILE_HOST:
            self.calls.append(request)
            body = self.file_body
            if body is None:
                body = JPEG if "arg=10" in str(request.url) else make_pdf(2)
            return httpx.Response(200, content=body)
        return super().__call__(request)

    def api_ops(self):
        return [r.url.path.rsplit("/", 1)[-1] for r in self.calls if r.url.host != FILE_HOST]


def tm_service(router, tmp_path=None, **kw):
    svc = make_service(router, **kw)
    if tmp_path is not None:
        allowed = tmp_path / "사건"
        allowed.mkdir(exist_ok=True)
        svc.settings.pdf_allowed_dir = allowed
    return svc


def test_search_params_and_notes(fixture_text):
    router = TmRouter(fixture_text)
    svc = tm_service(router)
    out = run(svc.kr_tm_search(trademark_name="GALAXY", applicant="삼성전자", classes=["9", "35, 09"],
                                similarity_codes=["g390802"], date_from="2015-01-01", date_to="2025-12-31",
                                statuses=["등록", "출원"], page_size=3))
    assert out["ok"] and out["source"] == "KIPRIS", out
    assert out["data"]["totalCount"] == 126 and len(out["data"]["items"]) == 3
    (req,) = router.calls
    assert req.url.path == "/kipo-api/kipi/trademarkInfoSearchService/getAdvancedSearch"
    p = req.url.params
    assert p["trademarkName"] == "GALAXY" and p["applicantName"] == "삼성전자"
    assert p["classification"] == "09+35" and p["similarityCode"] == "G390802"
    assert p["applicationDate"] == "20150101~20251231"
    assert p["sortSpec"] == "AD" and p["descSort"] == "true" and p["numOfRows"] == "3"
    assert p["registration"] == p["application"] == "true" and "refused" not in p
    assert all(p[f] == "true" for f in TM.MARK_TYPE_FLAGS + TM.COMPOSITION_FLAGS)
    assert any("전체 126건" in n for n in out["notes"])
    assert svc.quota.kipris_count() == 1
    assert svc.quota.product_status("trademark", svc.settings.kipris_service_key)["status"] != NOT_SUBSCRIBED
    # 같은 검색은 캐시
    again = run(svc.kr_tm_search(trademark_name="GALAXY", applicant="삼성전자", classes=["09", "35"],
                                  similarity_codes=["G390802"], date_from="2015-01-01", date_to="2025-12-31",
                                  statuses=["출원", "등록"], page_size=3))
    assert again["cached"] and len(router.calls) == 1
    assert_no_secrets(out)


def test_search_madrid_note(fixture_text):
    router = TmRouter(fixture_text, {"getAdvancedSearch": "real_kipris_tm_search_madrid.xml"})
    out = run(tm_service(router).kr_tm_search(international_registration_number="1927560"))
    assert router.calls[0].url.params["internationalRegisterNumber"] == "1927560"
    assert any("referenceNumber" in n for n in out["notes"])


def test_search_rejects_bad_input(fixture_text):
    router = TmRouter(fixture_text)
    svc = tm_service(router)
    assert run(svc.kr_tm_search())["error"]["code"] == E.INVALID_INPUT
    assert "statuses" in run(svc.kr_tm_search(trademark_name="A", statuses=["살아있음"]))["error"]["message"]
    assert "classes" in run(svc.kr_tm_search(classes=["99"]))["error"]["message"]
    assert "similarity_codes" in run(svc.kr_tm_search(similarity_codes=["갤럭시"]))["error"]["message"]
    assert router.calls == []


def test_search_not_subscribed(fixture_text):
    router = TmRouter(fixture_text, {"getAdvancedSearch": "real_kipris_kipi_not_subscribed.xml"})
    svc = tm_service(router)
    out = run(svc.kr_tm_search(trademark_name="GALAXY"))
    assert not out["ok"] and out["error"]["code"] == E.PRODUCT_NOT_SUBSCRIBED
    assert "상표 출원 속보" in out["error"]["message"]
    assert svc.quota.product_status("trademark", svc.settings.kipris_service_key)["status"] == NOT_SUBSCRIBED
    # 하루 동안은 다시 부르지 않는다
    run(svc.kr_tm_biblio("40-2025-0013566"))
    assert len(router.calls) == 1


def test_biblio_by_application(fixture_text):
    router = TmRouter(fixture_text)
    out = run(tm_service(router).kr_tm_biblio("40-2025-0013566"))
    assert out["ok"] and out["query"] == {"applicationNumber": APP}
    d = out["data"]
    assert d["trademarkNameEng"] == "Galaxy XR" and len(d["designatedGoods"]) == 36 and "history" not in d
    assert router.api_ops() == ["getBibliographyDetailInfoSearch"]
    assert router.calls[0].url.params["applicationNumber"] == APP
    assert any("kr_tm_download" in n for n in out["notes"])


def test_biblio_by_registration_number(fixture_text):
    router = TmRouter(fixture_text, {"getAdvancedSearch": "real_kipris_tm_search_regno.xml"})
    svc = tm_service(router)
    out = run(svc.kr_tm_biblio("제40-2577730호", include_goods=False, include_history=True))
    assert out["ok"], out
    assert router.api_ops() == ["getAdvancedSearch", "getBibliographyDetailInfoSearch"]
    assert router.calls[0].url.params["registerNumber"] == "4025777300000"
    assert out["query"] == {"registrationNumber": "40-2577730", "applicationNumber": APP}
    assert "designatedGoods" not in out["data"] and out["data"]["history"]
    assert any("지정상품 36개 생략" in n for n in out["notes"])
    assert any("출원번호 40-2025-0013566로 조회" in n for n in out["notes"])
    # 두 번째는 둘 다 캐시
    again = run(svc.kr_tm_biblio("40-2577730"))
    assert again["cached"] and len(router.calls) == 2


def test_biblio_registration_not_found(fixture_text):
    router = TmRouter(fixture_text, {"getAdvancedSearch": "real_kipris_tm_search_madrid.xml"})
    out = run(tm_service(router).kr_tm_biblio("40-9999999"))
    assert out["ok"] and out["data"] is None
    assert any("등록번호 40-9999999" in n for n in out["notes"])
    assert router.api_ops() == ["getAdvancedSearch"]


def test_biblio_nodata_and_madrid(fixture_text):
    router = TmRouter(fixture_text, {"getBibliographyDetailInfoSearch": "real_kipris_tm_biblio_nodata.xml"})
    out = run(tm_service(router).kr_tm_biblio("40-2026-0054105"))  # 출원공고번호를 넣은 경우
    assert out["ok"] and out["data"] is None and any("출원공고번호" in n for n in out["notes"])
    router = TmRouter(fixture_text, {"getBibliographyDetailInfoSearch": "real_kipris_tm_biblio_madrid.xml"})
    out = run(tm_service(router).kr_tm_biblio("40-2026-7017155"))
    assert out["data"]["referenceNumber"] == "40-2026-7017155" and any("마드리드" in n for n in out["notes"])


def test_download_auto_registration_gazette(fixture_text, tmp_path):
    router = TmRouter(fixture_text)
    svc = tm_service(router, tmp_path)
    out = run(svc.kr_tm_download("40-2025-0013566", label="T1", save_dir=str(tmp_path / "사건" / "상표")))
    assert out["ok"], out
    d = out["data"]
    assert Path(d["path"]).name == "T1_KR40-2025-0013566_TM_registration.pdf" and d["pages"] == 2
    assert d["gazette"] == "등록공고상표공보" and d["applicationNumber"] == "40-2025-0013566"
    api = [r for r in router.calls if r.url.host != FILE_HOST]
    assert [r.url.path for r in api] == ["/openapi/rest/trademarkInfoSearchService/trademarkRegGazetteInfo"]
    assert "accessKey" in api[0].url.params
    files = [r for r in router.calls if r.url.host == FILE_HOST]
    assert files and all("accessKey" not in str(r.url) and "ServiceKey" not in str(r.url) for r in files)
    assert svc.quota.kipris_count() == 1
    # 다시 부르면 덮어쓰지 않고 아무것도 부르지 않는다
    n = len(router.calls)
    again = run(svc.kr_tm_download("40-2025-0013566", label="T1", save_dir=str(tmp_path / "사건" / "상표")))
    assert again["data"]["alreadyExists"] and len(router.calls) == n
    assert_no_secrets(out)


def test_download_auto_falls_back_to_publication(fixture_text, tmp_path):
    router = TmRouter(fixture_text, {"trademarkRegGazetteInfo": "real_kipris_tm_reggazette_nodata.xml"})
    out = run(tm_service(router, tmp_path).kr_tm_download("40-2025-0013566"))
    assert out["ok"] and Path(out["data"]["path"]).name == "KR40-2025-0013566_TM_publication.pdf"
    assert out["data"]["gazette"] == "출원공고상표공보"
    assert router.api_ops() == ["trademarkRegGazetteInfo", "getAnnFullTextInfoSearch"]
    assert any("등록공고상표공보가 없습니다" in n for n in out["notes"])


def test_download_nothing(fixture_text, tmp_path):
    router = TmRouter(fixture_text, {"trademarkRegGazetteInfo": "real_kipris_tm_reggazette_nodata.xml",
                                     "getAnnFullTextInfoSearch": "real_kipris_tm_ann_nodata.xml"})
    out = run(tm_service(router, tmp_path).kr_tm_download("40-2025-0126656"))
    assert out["ok"] and out["data"] is None and any("part=image" in n for n in out["notes"])
    out = run(tm_service(router, tmp_path).kr_tm_download("40-2025-0126656", part="registration"))
    assert out["data"] is None and router.api_ops()[-1] == "trademarkRegGazetteInfo"


def test_download_image(fixture_text, tmp_path):
    router = TmRouter(fixture_text)
    svc = tm_service(router, tmp_path)
    out = run(svc.kr_tm_download("40-2025-0013566", part="image"))
    assert out["ok"], out
    (f,) = out["data"]["files"]
    assert Path(f["path"]).name == "KR40-2025-0013566_TM_image.jpg" and Path(f["path"]).read_bytes() == JPEG
    assert router.api_ops() == ["getSampleImageInfoSearch"]
    # 같은 이름이 있으면 파일을 받지 않는다(목록 조회 1회만)
    n_files = sum(r.url.host == FILE_HOST for r in router.calls)
    again = run(svc.kr_tm_download("40-2025-0013566", part="image"))
    assert again["data"]["files"][0]["alreadyExists"] and sum(r.url.host == FILE_HOST for r in router.calls) == n_files


def test_download_by_registration_number_and_bad_file(fixture_text, tmp_path):
    router = TmRouter(fixture_text, {"getAdvancedSearch": "real_kipris_tm_search_regno.xml"}, file_body=b"<html>err</html>")
    out = run(tm_service(router, tmp_path).kr_tm_download("40-2577730"))
    assert not out["ok"] and out["error"]["code"] == E.UPSTREAM_ERROR
    assert router.api_ops() == ["getAdvancedSearch", "trademarkRegGazetteInfo"]
    assert not any(p.suffix == ".pdf" for p in (tmp_path / "사건").rglob("*"))


def test_download_outside_allowed_folder(fixture_text, tmp_path):
    router = TmRouter(fixture_text)
    out = run(tm_service(router, tmp_path).kr_tm_download("40-2025-0013566", save_dir=str(tmp_path / "밖")))
    assert out["error"]["code"] == E.INVALID_INPUT and "허용 폴더" in out["error"]["message"]
    assert router.calls == []
