"""KIPRIS 공통 상품의 상표·디자인 지원, 심판사항, KPA 영문초록, 디자인 공보 (네트워크 없이, 2026-10-15 실측 fixture)."""

import io
import json
from pathlib import Path

import httpx
import pytest
from pypdf import PdfWriter

from core import errors as E
from core import kipris_docs as KD
from core import kipris_ds as DS
from core.errors import PatentApiError
from core.numbers import normalize_kr_application_any, normalize_kr_ds_number, normalize_kr_registration_any

from test_products import assert_no_secrets, make_service, no_sleep, run  # noqa: F401

FILE_HOST = "plus.kipris.or.kr"
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 64
DS_APP = "3020200056188"


def make_pdf(pages: int = 1) -> bytes:
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=100, height=200)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


class Router:
    """(서비스, 오퍼레이션) → fixture 이름. 파일 주소는 PDF(또는 도면 이미지면 JPEG)."""

    def __init__(self, fixture_text, mapping: dict[tuple[str, str], str], file_body=None):
        self.fixture_text = fixture_text
        self.mapping = mapping
        self.file_body = file_body
        self.calls: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if request.url.host == FILE_HOST:
            body = self.file_body
            if body is None:
                body = JPEG if any(f"arg={n}" in str(request.url) for n in ("39", "40")) else make_pdf(2)
            return httpx.Response(200, content=body)
        service, op = request.url.path.rsplit("/", 2)[-2:]
        name = self.mapping.get((service, op)) or self.mapping.get(("*", op))
        if name is None:
            return httpx.Response(200, text=self.fixture_text("real_kipris_rest_nodata.xml"))
        return httpx.Response(200, text=self.fixture_text(name))

    def api(self) -> list[str]:
        return ["/".join(r.url.path.rsplit("/", 2)[-2:]) for r in self.calls if r.url.host != FILE_HOST]


def service_with(router, tmp_path=None, products="all"):
    svc = make_service(router, products=products)
    if tmp_path is not None:
        allowed = tmp_path / "사건"
        allowed.mkdir(exist_ok=True)
        svc.settings.pdf_allowed_dir = allowed
    return svc


# --- 번호 -------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("10-2020-0168607", ("patent", "1020200168607")),
        ("30-2020-0056188", ("design", DS_APP)),
        ("40-2025-0013566", ("trademark", "4020250013566")),
        ("KR 41-2012-0029695", ("trademark", "4120120029695")),
    ],
)
def test_application_any(raw, expected):
    assert normalize_kr_application_any(raw) == expected


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("10-3028032", ("patent", "1030280320000")),
        ("KR 10-3028032 B1", ("patent", "1030280320000")),
        ("30-1149108", ("design", "3011491080000")),
        ("제40-2577730호", ("trademark", "4025777300000")),
    ],
)
def test_registration_any(raw, expected):
    assert normalize_kr_registration_any(raw) == expected


def test_any_number_errors():
    with pytest.raises(PatentApiError) as ei:
        normalize_kr_application_any("40-2577730")
    assert "등록번호" in ei.value.message
    with pytest.raises(PatentApiError) as ei:
        normalize_kr_registration_any("30-2020-0056188")
    assert "출원번호" in ei.value.message
    # 특허 번호는 기존 규칙·안내 그대로
    with pytest.raises(PatentApiError) as ei:
        normalize_kr_application_any("10-1234567")
    assert "등록번호" in ei.value.message


def test_ds_number():
    assert normalize_kr_ds_number("30-2020-0056188") == ("application", DS_APP)
    assert normalize_kr_ds_number("제30-1149108호") == ("registration", "3011491080000")
    for raw, frag in (("40-2025-0013566", "kr_tm"), ("10-2020-0168607", "kr_biblio")):
        with pytest.raises(PatentApiError) as ei:
            normalize_kr_ds_number(raw)
        assert frag in ei.value.message


# --- 파싱 -------------------------------------------------------------------


def test_parse_tm_exam_documents(fixture_text):
    (doc,) = KD.parse_doc_biblio(fixture_text("real_kipris_tm_opinion_biblio.xml"))
    assert doc == {"sendNumber": "952026020736158", "sendDate": "2026-03-03", "document": "의견제출통지서",
                   "submitDueDate": "2026-05-03", "inventionTitle": "제 9 류"}
    dec = KD.parse_reject_decision(fixture_text("real_kipris_tm_opinion_decision.xml"))["952026020736158"]
    assert "상표법 제34조 제1항 제7호" in dec["reasons"] and "<" not in dec["reasons"]
    rej = KD.parse_reject_decision(fixture_text("real_kipris_tm_rejection_decision.xml"))["952026062887667"]
    assert "거절결정합니다" in rej["notice"]
    content = KD.parse_allowance_content(fixture_text("real_kipris_tm_allowance_content.xml"))["952026051434214"]
    assert content[0]["text"].startswith("이 출원에 대하여 상표법 제68조")


def test_parse_legal_history_named_drops_stale_comments(fixture_text):
    data = KD.parse_legal_history_named(fixture_text("real_kipris_tm_legal_history.xml"))
    assert [e["name"] for e in data["events"]] == ["상표등록출원", "출원공고상표공보", "등록결정", "설정등록", "등록료납부", "등록공고상표공보"]
    assert data["events"][0] == {"date": "2025-01-24", "code": "TA0101", "name": "상표등록출원"}
    assert "2개월" not in json.dumps(data, ensure_ascii=False)


def test_parse_trials(fixture_text):
    lst = KD.parse_trial_list(fixture_text("real_kipris_trial_list.xml"))
    assert lst["totalCount"] == 1
    assert lst["trials"][0] == {
        "trialNumber": "2018100001043", "court": "특허심판원", "kind": "취소", "status": "확정", "title": "Galaxy 카드",
        "plaintiff": "차이나 갤럭시 시큐리티즈 캄퍼니 리미티드", "defendant": "주식회사 국민은행",
        "applicationNumber": "41-2012-0029695", "registrationNumber": "41-0269256", "hasDecisionDocument": True,
    }
    b = KD.parse_trial_biblio(fixture_text("real_kipris_trial_biblio.xml"))
    assert b["trialNumberText"] == "2018당1043" and b["kind"] == "취소(불사용)" and b["decision"] == "청구성립"
    assert b["decisionDate"] == "2018-12-05" and b["final"] == {"status": "특허심판원 확정", "result": "청구성립", "date": "2019-01-11"}
    assert b["requestPurpose"].startswith("서비스표 등록 제41-269256호")
    assert b["plaintiffAgents"][0] == {"name": "김성남", "country": "대한민국", "code": "920000001013"}
    assert "address" not in json.dumps(b) and len(b["history"]) == 11 and "originalTrialNumber" not in b
    (doc,) = KD.parse_trial_docs(fixture_text("real_kipris_trial_doc.xml"))
    assert doc["name"] == "2018100001043.PDF" and doc["open"] is True and doc["url"].startswith("https://plus.kipris.or.kr/")


def test_parse_kpa(fixture_text):
    k = KD.parse_kpa(fixture_text("real_kipris_kpa.xml"))
    assert k["titleEng"] == "METHOD FOR CHARGING MULTIPLE BATTERIES AND ELECTRONIC DEVICE ADOPTING SAME"
    assert k["abstractEng"].startswith("The present invention provides") and k["publicationNumber"] == "10-2022-0079145"
    assert k["ipc"][0] == "H02J 7/00" and k["applicantsEng"][0] == {"name": "SAMSUNG ELECTRONICS CO., LTD.", "country": "KR"}


def test_parse_design(fixture_text):
    s = DS.parse_ds_search(fixture_text("real_kipris_ds_search.xml"))
    assert s["totalCount"] == 2206
    assert s["items"][0]["applicationNumber"] == "30-2020-0056188" and s["items"][0]["designClasses"] == ["H33192", "H590"]
    assert s["items"][0]["registrationNumber"] == "30-1149108" and s["items"][0]["creators"] == ["김동헌", "김태완"]
    b = DS.parse_ds_biblio(fixture_text("real_kipris_ds_biblio.xml"))
    assert b["articleName"] == "휴대폰 거치대" and b["status"] == "등록" and b["partialDesign"] is True
    assert b["registrationNumber"] == "30-1149108" and b["imageCount"] == 8 and b["designClasses"] == ["H33192"]
    assert b["creativeSummary"][0].startswith('"휴대폰 거치대"의 형상')
    # 같은 서류가 디자인 수만큼 겹쳐 오던 26행 → 10행
    assert len(b["history"]) == 10 and b["history"][3]["document"] == "의견제출통지서"
    (reg,) = DS.parse_ds_gazettes(fixture_text("real_kipris_ds_reggazette.xml"))
    (opn,) = DS.parse_ds_gazettes(fixture_text("real_kipris_ds_opengazette.xml"))
    assert reg["name"] == "3020200056188.pdf" and opn["url"] != reg["url"]
    assert DS.parse_ds_gazettes(fixture_text("real_kipris_ds_opengazette_nodata.xml")) is None
    imgs = DS.parse_ds_images(fixture_text("real_kipris_ds_images.xml"))
    assert [i["name"] for i in imgs] == [f"{n:03d}.jpg" for n in range(8)] and imgs[0]["designNumber"] == "M001"
    with pytest.raises(PatentApiError) as ei:
        DS.parse_ds_search(fixture_text("real_kipris_ds_bad_param.xml"))
    assert ei.value.upstream_code == "10"


# --- 공통 상품: 상표·디자인 번호 ---------------------------------------------


def test_exam_documents_for_trademark(fixture_text):
    router = Router(fixture_text, {
        ("IntermediateDocumentOPService", "bibliographicInfo"): "real_kipris_tm_opinion_biblio.xml",
        ("IntermediateDocumentOPService", "rejectDecisionInfo"): "real_kipris_tm_opinion_decision.xml",
        ("IntermediateDocumentREService", "bibliographicInfo"): "real_kipris_tm_rejection_biblio.xml",
        ("IntermediateDocumentREService", "rejectDecisionInfo"): "real_kipris_tm_rejection_decision.xml",
    })
    out = run(service_with(router).kr_exam_documents("40-2025-0003182", kinds=["opinion", "rejection"]))
    assert out["ok"], out
    assert out["query"]["applicationNumber"] == "4020250003182"
    docs = out["data"]["documents"]
    assert [d["document"] for d in docs] == ["의견제출통지서", "거절결정서"]
    assert any("제34조 제1항 제7호" in r for r in docs[0]["reasons"])
    assert docs[1]["decision"].startswith("이 출원은 지정기일")
    assert all(r.url.params["applicationNumber"] == "4020250003182" for r in router.calls)


def test_exam_documents_for_design(fixture_text):
    router = Router(fixture_text, {
        ("IntermediateDocumentOPService", "bibliographicInfo"): "real_kipris_ds_opinion_biblio.xml",
        ("IntermediateDocumentOPService", "rejectDecisionInfo"): "real_kipris_ds_opinion_decision.xml",
    })
    out = run(service_with(router).kr_exam_documents("30-2020-0056188", kinds=["opinion"]))
    (doc,) = out["data"]["documents"]
    assert doc["sendDate"] == "2021-09-14" and any("디자인보호법 제33조" in r for r in doc["reasons"])


def test_registration_trademark_relabel(fixture_text):
    router = Router(fixture_text, {("RegistrationService", "registrationInfo"): "real_kipris_tm_registration.xml"})
    out = run(service_with(router).kr_registration(registration_number="40-2577730"))
    assert out["ok"] and router.calls[0].url.params["registrationNumber"] == "4025777300000"
    d = out["data"]
    assert d["rightType"] == "상표" and d["classCode"] == "09" and d["goodsCount"] == 36 and d["titleEng"] == "Galaxy XR"
    assert "ipc" not in d and "claimCount" not in d and d["expirationDate"] == "2036-08-05"
    assert any("갱신" in n for n in out["notes"])


def test_registration_design_by_application(fixture_text):
    router = Router(fixture_text, {
        ("designInfoSearchService", "getBibliographyDetailInfoSearch"): "real_kipris_ds_biblio.xml",
        ("RegistrationService", "registrationInfo"): "real_kipris_ds_registration.xml",
    })
    out = run(service_with(router).kr_registration(application_number="30-2020-0056188"))
    assert out["ok"], out
    assert router.api() == ["designInfoSearchService/getBibliographyDetailInfoSearch", "RegistrationService/registrationInfo"]
    assert router.calls[1].url.params["registrationNumber"] == "3011491080000"
    assert out["data"]["rightType"] == "디자인" and out["data"]["designCount"] == 1
    assert any("디자인 등록료는 5년차분" in n for n in out["notes"])
    # 디자인 상품이 꺼져 있으면 출원번호로는 등록번호를 찾지 않는다
    off = run(service_with(Router(fixture_text, {}), products="registration").kr_registration(application_number="30-2020-0056188"))
    assert off["error"]["code"] == E.INVALID_INPUT and "디자인 공보" in off["error"]["message"]


def test_legal_history_trademark_and_design(fixture_text):
    router = Router(fixture_text, {("legStatusInfoSearchService", "getLegStatusHistoryInfoSearch"): "real_kipris_tm_legal_history.xml"})
    svc = service_with(router)
    out = run(svc.kr_legal_history("40-2025-0013566"))
    assert out["ok"] and len(out["data"]["events"]) == 6
    assert router.calls[0].url.path.startswith("/kipo-api/kipi/legStatusInfoSearchService")
    assert "2개월" not in json.dumps(out["data"], ensure_ascii=False) and any("30일" in n for n in out["notes"])
    ds = run(svc.kr_legal_history("30-2020-0056188"))
    assert ds["error"]["code"] == E.INVALID_INPUT and "kr_ds_biblio" in ds["error"]["message"]


# --- 심판사항 ---------------------------------------------------------------


TRIAL_MAP = {
    ("judgmentInfoSearchService", "applicationNumberSearchInfo"): "real_kipris_trial_list.xml",
    ("judgmentInfoSearchService", "trialNumberNmSearchInfo"): "real_kipris_trial_list_nm.xml",
    ("judgmentInfoSearchService", "getBibliographyDetailInfoSearch"): "real_kipris_trial_biblio.xml",
    ("judgmentInfoSearchService", "getJudDocumentInfoSearch"): "real_kipris_trial_doc.xml",
}


def test_trials_by_application(fixture_text):
    router = Router(fixture_text, TRIAL_MAP)
    out = run(service_with(router).kr_trials(application_number="41-2012-0029695"))
    assert out["ok"] and out["data"]["applicationNumber"] == "41-2012-0029695" and out["data"]["trials"][0]["trialNumber"] == "2018100001043"
    assert router.api() == ["judgmentInfoSearchService/applicationNumberSearchInfo"] and "/openapi/rest/" in router.calls[0].url.path


def test_trial_detail_by_text_number(fixture_text):
    router = Router(fixture_text, TRIAL_MAP)
    svc = service_with(router)
    out = run(svc.kr_trials(trial_number="2018당 1043"))
    assert out["ok"], out
    assert router.api() == ["judgmentInfoSearchService/trialNumberNmSearchInfo", "judgmentInfoSearchService/getBibliographyDetailInfoSearch"]
    assert router.calls[0].url.params["trialNumberNm"] == "2018당1043"
    assert out["data"]["trialNumberText"] == "2018당1043" and "history" not in out["data"]
    assert any("kr_trial_download" in n for n in out["notes"])
    full = run(svc.kr_trials(trial_number="2018100001043", include_history=True))
    assert full["cached"] and len(full["data"]["history"]) == 11 and len(router.calls) == 2
    assert run(svc.kr_trials())["error"]["code"] == E.INVALID_INPUT
    assert "심판번호 형식" in run(svc.kr_trials(trial_number="abc"))["error"]["message"]


def test_trial_download(fixture_text, tmp_path):
    router = Router(fixture_text, TRIAL_MAP)
    svc = service_with(router, tmp_path)
    out = run(svc.kr_trial_download("2018당1043", label="J1"))
    assert out["ok"], out
    assert Path(out["data"]["path"]).name == "J1_KR_trial_2018100001043.pdf" and out["data"]["pages"] == 2
    n = len(router.calls)
    again = run(svc.kr_trial_download("2018100001043", label="J1"))
    assert again["data"]["alreadyExists"] and len(router.calls) == n
    assert_no_secrets(out)


# --- KPA --------------------------------------------------------------------


def test_english_abstract(fixture_text):
    router = Router(fixture_text, {("KpaBibliographicService", "bibliographicInfo"): "real_kipris_kpa.xml"})
    svc = service_with(router)
    out = run(svc.kr_english_abstract("10-2020-0168607"))
    assert out["ok"] and out["data"]["applicationNumber"] == "10-2020-0168607" and out["data"]["titleEng"].startswith("METHOD")
    assert router.calls[0].url.path == "/openapi/rest/KpaBibliographicService/bibliographicInfo"
    assert run(svc.kr_english_abstract("40-2025-0013566"))["error"]["code"] == E.INVALID_INPUT


# --- 디자인 -----------------------------------------------------------------


DS_MAP = {
    ("designInfoSearchService", "getAdvancedSearch"): "real_kipris_ds_search.xml",
    ("designInfoSearchService", "getBibliographyDetailInfoSearch"): "real_kipris_ds_biblio.xml",
    ("designInfoSearchService", "designRegistrationGazetteInfo"): "real_kipris_ds_reggazette.xml",
    ("designInfoSearchService", "designOpeningGazetteInfo"): "real_kipris_ds_opengazette.xml",
    ("designInfoSearchService", "getSixImageInfoSearch"): "real_kipris_ds_images.xml",
}


def test_ds_search_params(fixture_text):
    router = Router(fixture_text, DS_MAP)
    out = run(service_with(router).kr_ds_search(article_name="휴대폰", applicant="삼성전자", design_classes=["H3-3192", "h590"],
                                                statuses=["등록", "소멸"], page_size=3))
    assert out["ok"] and out["data"]["totalCount"] == 2206
    p = router.calls[0].url.params
    assert p["articleName"] == "휴대폰" and p["applicantName"] == "삼성전자" and p["designMainClassification"] == "H33192+H590"
    assert p["registration"] == p["destroy"] == "true" and "open" not in p and all(p[f] == "true" for f in DS.KIND_FLAGS)
    assert p["sortSpec"] == "AD" and p["numOfRows"] == "3"
    svc = service_with(Router(fixture_text, DS_MAP))
    assert run(svc.kr_ds_search())["error"]["code"] == E.INVALID_INPUT
    assert "statuses" in run(svc.kr_ds_search(article_name="x", statuses=["살아있음"]))["error"]["message"]


def test_ds_biblio_by_registration(fixture_text):
    router = Router(fixture_text, DS_MAP)
    out = run(service_with(router).kr_ds_biblio("30-1149108", include_history=True))
    assert out["ok"], out
    assert router.api() == ["designInfoSearchService/getAdvancedSearch", "designInfoSearchService/getBibliographyDetailInfoSearch"]
    assert router.calls[0].url.params["registrationNumber"] == "3011491080000"
    assert out["query"] == {"registrationNumber": "30-1149108", "applicationNumber": DS_APP}
    assert out["data"]["history"] and any("kr_ds_download" in n for n in out["notes"])


def test_ds_download_gazette_and_images(fixture_text, tmp_path):
    router = Router(fixture_text, DS_MAP)
    svc = service_with(router, tmp_path)
    out = run(svc.kr_ds_download("30-2020-0056188", label="D1"))
    assert out["ok"] and Path(out["data"]["path"]).name == "D1_KR30-2020-0056188_DS_registration.pdf"
    assert out["data"]["gazette"] == "등록디자인공보" and router.api() == ["designInfoSearchService/designRegistrationGazetteInfo"]
    imgs = run(svc.kr_ds_download("30-2020-0056188", part="image"))
    names = [Path(f["path"]).name for f in imgs["data"]["files"]]
    assert names[0] == "KR30-2020-0056188_DS_M001_000.jpg" and len(names) == 8
    assert Path(imgs["data"]["files"][0]["path"]).read_bytes() == JPEG
    assert_no_secrets(out)


def test_ds_download_falls_back_to_opening(fixture_text, tmp_path):
    router = Router(fixture_text, {**DS_MAP, ("designInfoSearchService", "designRegistrationGazetteInfo"): "real_kipris_ds_opengazette_nodata.xml"})
    out = run(service_with(router, tmp_path).kr_ds_download("30-2026-0024273"))
    assert out["ok"] and Path(out["data"]["path"]).name == "KR30-2026-0024273_DS_opening.pdf"
    assert any("등록디자인공보가 없습니다" in n for n in out["notes"])
