"""patent-api MCP 서버. 도구 정의만 둔다 — 실제 일은 core/가 한다.

기본은 로컬 stdio(Claude Code·데스크톱 확장). PATENT_API_TRANSPORT=http 또는 `--transport http`면
원격 서버 모드(streamable-http, /mcp, OAuth 필수)로 뜬다 — remote/ 참고.
"""

from __future__ import annotations

import logging
import os
import sys
from typing import Annotated, Any, Literal

from pydantic import Field

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from core.config import Settings
from core.service import PatentService

# stdio 서버는 stdout을 프로토콜에 쓰므로 로그는 stderr로만 보낸다.
logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="%(asctime)s %(name)s %(levelname)s %(message)s")



def select_transport(argv: list[str] | None = None, environ: dict[str, str] | None = None) -> str:
    """'stdio'(기본) 또는 'http'. 실행 인자(--transport http, --http)가 환경변수 PATENT_API_TRANSPORT보다 우선한다."""
    argv = sys.argv[1:] if argv is None else argv
    environ = os.environ if environ is None else environ
    value = environ.get("PATENT_API_TRANSPORT") or "stdio"
    for i, arg in enumerate(argv):
        if arg == "--http":
            value = "http"
        elif arg == "--stdio":
            value = "stdio"
        elif arg == "--transport" and i + 1 < len(argv):
            value = argv[i + 1]
        elif arg.startswith("--transport="):
            value = arg.split("=", 1)[1]
    value = value.strip().lower()
    if value in ("http", "streamable-http", "streamable_http"):
        return "http"
    if value == "stdio":
        return "stdio"
    raise SystemExit(f"[patent-api] 알 수 없는 전송 방식: {value} (stdio 또는 http)")


TRANSPORT = select_transport()
settings = Settings.load(remote=TRANSPORT == "http")
service = PatentService(settings)

mcp = MCPServer(
    "patent-api",
    instructions=(
        "KIPRIS Plus(한국)와 EPO OPS(유럽특허청)로 특허 서지·패밀리·법적 상태·청구항을 조회한다. "
        "KIPRIS 상품을 켰으면 한국 상표(kr_tm_*)·디자인(kr_ds_*)의 검색·서지·공보, 심판사항(kr_trials), 영문초록(kr_english_abstract)도 조회한다. "
        "모든 도구는 {ok, source, query, cached, data, notes} JSON을 돌려준다. "
        "data가 null이고 notes에 '자료 없음'이 있으면 그 사실을 그대로 전하고 추정해서 채우지 않는다. "
        "결과의 번호·날짜는 그대로 옮긴다. 출원 전 사건의 발명 내용을 검색어로 보내지 않는다."
    ),
)

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True)

NumberType = Literal["publication", "application"]


def kipris_tool(**meta: Any):
    """KIPRIS 상품 도구. 설정에서 그 상품이 꺼져 있으면 등록하지 않는다(core/products.py)."""
    if settings.tool_enabled(meta["name"]):
        return mcp.tool(**meta)
    return lambda fn: fn


@kipris_tool(
    name="kr_biblio",
    title="한국 출원 서지 (KIPRIS)",
    annotations=READ_ONLY,
    description=(
        "한국 특허·실용신안의 출원번호를 알 때 서지 상세를 확인하는 도구.\n"
        "명칭, 출원인, 발명자, 대리인, IPC, 공개·공고·등록번호와 일자, 초록, 등록상태·최종처분, 우선권, "
        "심사관 인용문헌을 돌려준다. include_claims=true면 청구항, include_history=true면 행정처리 이력도 붙인다.\n"
        "입력은 출원번호만 받는다(10-2026-0012345, 1020260012345, KR10-2026-0012345 모두 가능). "
        "공개번호·등록번호(종류코드가 붙었거나 10-1234567 모양)는 오류로 돌려준다 — 그때는 ep_biblio를 쓴다."
    ),
)
async def kr_biblio(
    application_number: Annotated[str, Field(description="한국 출원번호. 예: 10-2026-0012345")],
    include_claims: Annotated[bool, Field(description="청구항 전문 포함 여부")] = False,
    include_history: Annotated[bool, Field(description="행정처리 이력(접수·발송 서류) 포함 여부")] = False,
) -> dict[str, Any]:
    return await service.kr_biblio(application_number, include_claims, include_history)


@kipris_tool(
    name="kr_search",
    title="한국 특허 검색 (KIPRIS)",
    annotations=READ_ONLY,
    description=(
        "공개된 한국 특허·실용신안을 키워드·출원인·IPC·출원일 기간으로 찾을 때 쓰는 도구.\n"
        "⚠️ 검색어는 KIPRIS 서버로 전송된다. 출원 전 사건(미공개 발명)의 내용·청구항·기술 요지를 검색어로 "
        "넣지 말 것. 이미 공개된 문헌의 명칭·출원인·IPC 확인 용도로만 쓴다.\n"
        "결과는 출원번호·명칭·출원인·IPC·상태·공개/등록번호와 일자·초록 목록이며 출원일 최신순이다. "
        "상세는 출원번호로 kr_biblio를 다시 부른다."
    ),
)
async def kr_search(
    keyword: Annotated[str | None, Field(description="자유검색어(공개된 문헌 확인용). 출원 전 사건 내용 금지")] = None,
    title: Annotated[str | None, Field(description="발명의 명칭에 들어간 말")] = None,
    applicant: Annotated[str | None, Field(description="출원인 이름. 예: 삼성전자")] = None,
    ipc: Annotated[str | None, Field(description="IPC. 예: H04W 72/04 또는 H04W")] = None,
    date_from: Annotated[str | None, Field(description="출원일 시작 YYYY-MM-DD")] = None,
    date_to: Annotated[str | None, Field(description="출원일 끝 YYYY-MM-DD")] = None,
    include_utility: Annotated[bool, Field(description="실용신안 포함 여부")] = True,
    page: Annotated[int, Field(ge=1, description="쪽 번호(1부터)")] = 1,
    page_size: Annotated[int, Field(ge=1, le=50, description="한 쪽 건수(최대 50)")] = 20,
) -> dict[str, Any]:
    return await service.kr_search(keyword, title, applicant, ipc, date_from, date_to, include_utility, page, page_size)


@mcp.tool(
    name="ep_biblio",
    title="공개·등록 문헌 서지 (EPO OPS)",
    annotations=READ_ONLY,
    description=(
        "공개·등록번호로 특허 문헌의 서지를 확인하는 도구(국가 무관: EP, US, WO, JP, CN, KR 등).\n"
        "명칭, 출원인, 발명자, IPC·CPC, 출원번호·일자, 우선권, 초록, 인용문헌(카테고리 포함)을 돌려준다.\n"
        "번호 예: EP1234567A1, US 2026/0123456 A1, WO2026/012345, KR 10-2026-0012345 A, KR 10-1234567 B1, "
        "2000년 이전 일본 번호는 연호를 붙여 JPS60012345A·JPH10123456A(연호 없이 넣으면 연호 후보로 한 번 더 찾는다). "
        "종류코드를 붙이면 그 문헌만, 빼면 같은 번호의 문헌을 모두 돌려준다. "
        "넣은 종류코드가 없으면(예: A2인데 A1) 종류코드 없이 한 번 더 찾고 실제 종류코드를 notes에 적는다. "
        "한국 10-YYYY-NNNNNNN은 출원번호와 공개번호가 같은 모양이라 종류코드(A)를 붙이거나 "
        "number_type을 지정해야 한다."
    ),
)
async def ep_biblio(
    number: Annotated[str, Field(description="공개·등록번호. 예: EP1234567A1")],
    number_type: Annotated[NumberType | None, Field(description="번호 종류. 기본은 공개번호(publication)")] = None,
) -> dict[str, Any]:
    return await service.ep_biblio(number, number_type)


@mcp.tool(
    name="ep_search",
    title="해외 특허 검색 (EPO OPS)",
    annotations=READ_ONLY,
    description=(
        "해외(EP·US·WO·CN·JP 등) 공개 문헌을 키워드·출원인·IPC·기간으로 찾을 때 쓰는 도구.\n"
        "⚠️ 검색어는 EPO 서버로 전송된다. 출원 전 사건(미공개 발명)의 내용·청구항·기술 요지를 검색어로 넣지 말 것. "
        "이미 공개된 문헌·출원인·IPC 확인과 공개 기술 주제의 선행조사 용도로만 쓴다.\n"
        "검색 대상은 서지뿐이다: keywords는 명칭·요약(대부분 영어), title은 명칭만 찾는다. 청구항·본문은 검색되지 않으므로 "
        "영어 낱말로 넣는다(여러 낱말은 모두 들어간 문헌, 끝자르기 charg* 가능). "
        "따로 받은 항목은 and로 묶어 CQL로 만든다. 순서·거리·or가 필요하면 cql에 직접 쓴다"
        "(예: ta=wireless prox/distance<=3 ta=charging and pa=samsung and pd within \"2020 2022\"; "
        "필드 ti·ab·ta·pa·in·ia·ipc·cpc·pd·pn·ct, cql과 다른 항목은 함께 쓰지 않음).\n"
        "결과는 공개번호·국가·종류코드·공개일·명칭·출원인·IPC·패밀리ID 목록이며 한 번 호출에 최대 100건, "
        "OPS는 앞 2000건까지만 보여 준다. 상세는 ep_biblio, 원문은 ep_text, 대응 출원은 family로 다시 부른다."
    ),
)
async def ep_search(
    keywords: Annotated[str | None, Field(description="명칭·요약에 들어간 영어 낱말(공개 기술 주제만). 예: wireless charging coil")] = None,
    title: Annotated[str | None, Field(description="명칭에만 들어간 낱말")] = None,
    applicant: Annotated[str | None, Field(description="출원인 이름(영문). 예: samsung")] = None,
    inventor: Annotated[str | None, Field(description="발명자 이름(영문)")] = None,
    ipc: Annotated[str | None, Field(description="IPC. 예: H02J 50/10 또는 H02J, 여러 개는 쉼표로(or)")] = None,
    cpc: Annotated[str | None, Field(description="CPC. 예: H02J 50/12, 여러 개는 쉼표로(or)")] = None,
    date_from: Annotated[str | None, Field(description="공개일 시작 YYYY-MM-DD(또는 YYYY)")] = None,
    date_to: Annotated[str | None, Field(description="공개일 끝 YYYY-MM-DD(또는 YYYY)")] = None,
    countries: Annotated[list[str] | None, Field(description="공개 국가 코드. 예: [\"EP\", \"US\", \"WO\"]. 비우면 전체")] = None,
    cql: Annotated[str | None, Field(description="고급: CQL 검색식을 직접 넣는다(이때 나머지 검색 항목은 비움)")] = None,
    page: Annotated[int, Field(ge=1, description="쪽 번호(1부터)")] = 1,
    page_size: Annotated[int, Field(ge=1, le=100, description="한 쪽 건수(최대 100)")] = 20,
) -> dict[str, Any]:
    return await service.ep_search(
        keywords, title, applicant, inventor, ipc, cpc, date_from, date_to, countries, cql, page, page_size
    )


@mcp.tool(
    name="ep_text",
    title="청구항·명세서 원문 (EPO OPS)",
    annotations=READ_ONLY,
    description=(
        "공개·등록 문헌의 청구항·명세서·초록 원문을 읽을 때 쓰는 도구.\n"
        "section=claims(청구항) | description(명세서) | abstract(초록). OPS 원문은 EP·WO와 일부 국가만 제공한다 "
        "(US·KR·JP 원문은 대부분 없음 → family로 EP·WO 구성원을 찾아 조회). "
        "길면 max_chars(기본 20000자)에서 자르고 notes에 적는다. 여러 언어가 있으면 lang(예: en, de, fr)으로 고른다."
    ),
)
async def ep_text(
    number: Annotated[str, Field(description="공개·등록번호. 종류코드를 붙이는 게 정확하다. 예: EP1234567B1")],
    section: Annotated[Literal["claims", "description", "abstract"], Field(description="원문 구역")] = "claims",
    lang: Annotated[str | None, Field(description="언어 코드(en, de, fr 등). 없으면 영어 우선")] = None,
    max_chars: Annotated[int | None, Field(ge=1000, le=100000, description="최대 글자 수(기본 20000)")] = None,
) -> dict[str, Any]:
    return await service.ep_text(number, section, lang, max_chars)


@mcp.tool(
    name="family",
    title="INPADOC 패밀리 (EPO OPS)",
    annotations=READ_ONLY,
    description=(
        "어떤 문헌의 대응 출원(패밀리 구성원)을 찾을 때 쓰는 도구.\n"
        "INPADOC 확장 패밀리의 구성원별 공개번호(국가·번호·종류코드·일자), 출원번호·일자, 우선권과 "
        "구성원 국가 목록을 돌려준다. 번호는 국가 무관(EP1234567A1, KR 10-2026-0012345 A, US 2026/0123456 A1 등)."
    ),
)
async def family(
    number: Annotated[str, Field(description="공개·등록번호(출원번호면 number_type='application')")],
    number_type: Annotated[NumberType | None, Field(description="번호 종류. 기본은 공개번호(publication)")] = None,
) -> dict[str, Any]:
    return await service.family(number, number_type)


@mcp.tool(
    name="legal_status",
    title="법적 상태 (EPO OPS INPADOC)",
    annotations=READ_ONLY,
    description=(
        "문헌의 법적 상태(등록, 거절, 취하, 연차료 미납 소멸, 지정국 진입 등) 이력을 확인할 때 쓰는 도구.\n"
        "INPADOC 법적 상태 이벤트를 일자·코드·설명·영향(+/-)과 함께 구성원별로 돌려준다. "
        "이벤트는 각국 특허청이 EPO에 보낸 자료라 늦거나 빠질 수 있다. 한국 출원의 최신 상태는 kr_biblio도 함께 본다."
    ),
)
async def legal_status(
    number: Annotated[str, Field(description="공개·등록번호. 예: EP1234567B1")],
    number_type: Annotated[NumberType | None, Field(description="번호 종류. 기본은 공개번호(publication)")] = None,
) -> dict[str, Any]:
    return await service.legal_status(number, number_type)


@mcp.tool(
    name="ep_register",
    title="EP Register 절차·상태 (EPO OPS)",
    annotations=READ_ONLY,
    description=(
        "유럽 출원의 진행 상태와 절차를 확인할 때 쓰는 도구(EP Register, register.epo.org와 같은 자료).\n"
        "진행 상태와 갱신일, 공개번호·일자, 출원일, 출원인·대리인, 모출원(분할 관계), 검색보고서 종류·발송일, "
        "인용문헌(카테고리 X/Y/A, 관련 청구항·단락 표시, 단계 search/examination 등), 심사청구일 등 일자, 지정국, "
        "최근 절차 단계(procedural steps)와 이벤트를 돌려준다.\n"
        "입력: EP 출원번호(26123456.7, EP26123456) 또는 EP 공개번호(EP4123456), 유럽 단계에 들어온 WO 공개번호.\n"
        "응답 기한은 계산하지 않는다(Register에 있는 일자만 그대로). "
        "서류 원문(검색보고서·심사 통지 등의 PDF)은 OPS가 제공하지 않으므로 대리인 보고 첨부본을 쓴다. "
        "공개 직후라 ep_biblio·pdf_download가 '자료 없음'일 때 공개 여부를 여기서 확인할 수 있다."
    ),
)
async def ep_register(
    number: Annotated[str, Field(description="EP 출원번호(26123456.7) 또는 EP 공개번호(EP4123456)")],
    number_type: Annotated[NumberType | None, Field(description="번호 종류. EP 8자리는 출원번호로 본다")] = None,
    max_items: Annotated[int, Field(description="절차 단계·이벤트를 최근 몇 건까지(1~200)", ge=1, le=200)] = 20,
) -> dict[str, Any]:
    return await service.ep_register(number, number_type, max_items)


def local_tool(**meta: Any):
    """로컬(stdio)에서만 쓰는 도구. 원격 서버 모드에서는 등록하지 않는다(서버 디스크에 파일을 남겨도 쓸 데가 없음)."""
    if TRANSPORT != "http":
        return mcp.tool(**meta)
    return lambda fn: fn


@local_tool(
    name="pdf_download",
    title="공보 원본 PDF 저장 (KIPRIS · EPO OPS)",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True),
    description=(
        "인용문헌·대응 출원의 공보 원본 PDF를 사건폴더에 저장할 때 쓰는 도구.\n"
        "공개·등록번호(국가 무관: KR, CN, JP, US, EP, WO 등)를 넣으면 원본 PDF를 save_dir에 저장하고 "
        "경로·쪽수·크기·텍스트층 여부(hasTextLayer)·구간 시작 쪽(sections, 예: DRAWINGS)을 돌려준다.\n"
        "part=full(전문, 기본) | drawings(도면만). 한국 문헌 전문은 KIPRIS 공개·공고전문을 먼저 쓰고, 없으면 EPO OPS로 받는다. "
        "그 밖의 문헌과 도면은 EPO OPS에서 쪽마다 받아 하나로 합친다(OPS 원본은 대개 텍스트층 없는 스캔본).\n"
        "파일 이름: {label}_{국가}{번호}{종류코드}.pdf(예: D1_WO2022119250A1.pdf, 도면만이면 끝에 _drawings). "
        "같은 이름의 파일이 있으면 덮어쓰지 않고 기존 경로를 알려준다.\n"
        "요청한 문헌만 받는다. 종류코드 없이 넣어 여러 문헌(A1·B1 등)이 걸리면 후보 목록(error.candidates)을 돌려주니 "
        "종류코드를 붙여 다시 부른다. 없으면 '자료 없음'이며 다른 공보는 family로 찾는다.\n"
        "save_dir은 허용 폴더(확장 설정의 'PDF 허용 폴더', 기본은 다운로드 폴더) 아래의 절대경로만 받는다. "
        "코워크는 격리된 작업 공간에서 돌아 그 폴더를 못 볼 수 있으니, 코워크에서 열어 보려면 코워크에 연결한 폴더를 허용 폴더로 둔다."
    ),
)
async def pdf_download(
    number: Annotated[str, Field(description="공개·등록번호. 예: WO2022/119250 A1, US 2022/0181889 A1, KR 10-3028032 B1, EP1000000B1")],
    part: Annotated[Literal["full", "drawings"], Field(description="full=전문, drawings=도면만")] = "full",
    save_dir: Annotated[str | None, Field(description="저장할 폴더(절대경로, 허용 폴더 아래). 없는 하위 폴더는 만든다. 비우면 허용 폴더")] = None,
    label: Annotated[str | None, Field(description="파일 이름 앞에 붙일 표시(영문·숫자). 예: D1")] = None,
    max_pages: Annotated[int | None, Field(ge=1, le=1000, description="OPS로 받을 때 쪽 수 상한(기본 100). 넘으면 받지 않고 쪽 수만 알려준다")] = None,
) -> dict[str, Any]:
    return await service.pdf_download(number, part, save_dir, label, max_pages)


ExamKind = Literal["opinion", "rejection", "allowance"]
KrApplicationNumber = Annotated[str, Field(description="한국 출원번호. 예: 10-2020-0168607")]
AnyKrApplicationNumber = Annotated[
    str, Field(description="한국 출원번호(특허·실용·디자인·상표). 예: 10-2020-0168607, 30-2020-0056188, 40-2025-0013566")
]


@kipris_tool(
    name="kr_exam_documents",
    title="심사 서류: 의견제출통지서·거절결정서·등록결정서 (KIPRIS)",
    annotations=READ_ONLY,
    description=(
        "OA 대응·검토 때 한국 출원의 심사 서류(의견제출통지서, 거절결정서, 등록결정서) 내용을 확인하는 도구. "
        "특허·실용뿐 아니라 디자인(30-)·상표(40-) 출원도 받는다.\n"
        "서류별로 발송번호·발송일·제출기한, 심사 대상 청구항, 거절이유 표(거절이유가 있는 부분·관련 법조항), "
        "구체적 거절이유 본문, 본문에서 뽑은 인용발명 목록(citedReferences), 등록결정 내용·직권보정을 돌려준다. "
        "kinds로 서류 종류를 고르고(opinion=의견제출통지서, rejection=거절결정서, allowance=등록결정서, 기본은 켜진 것 전부), "
        "send_number로 한 통만 고를 수 있다. 서류 종류마다 KIPRIS를 1~4회 부르므로(캐시 1일) 필요한 종류만 고르면 한도를 아낀다. "
        "citedReferences는 본문에서 자동 추출한 것이라 원문으로 확인한다."
    ),
)
async def kr_exam_documents(
    application_number: AnyKrApplicationNumber,
    kinds: Annotated[list[ExamKind] | None, Field(description="서류 종류. 비우면 켜진 상품 전부")] = None,
    send_number: Annotated[str | None, Field(description="발송번호(15자리)로 한 통만 보기")] = None,
    include_text: Annotated[bool, Field(description="거절이유 본문·결정 내용 포함 여부(false면 서지·대상 청구항·법조항 표만)")] = True,
) -> dict[str, Any]:
    return await service.kr_exam_documents(application_number, kinds, send_number, include_text)


@kipris_tool(
    name="kr_claim_history",
    title="청구항 변동 이력 (KIPRIS)",
    annotations=READ_ONLY,
    description=(
        "보정으로 청구항이 어떻게 바뀌어 왔는지 확인할 때 쓰는 도구.\n"
        "청구항이 바뀐 서류(출원서, 보정서 등)마다 일자·서류명과 신규·수정·삭제된 청구항 번호를 돌려준다. "
        "claim을 주면 그 청구항의 판별 원문과 바뀐 부분(diff: [-삭제-] {+추가+})을, include_text=true면 모든 청구항 원문을 붙인다. "
        "KIPRIS를 2회 부른다(캐시 1일)."
    ),
)
async def kr_claim_history(
    application_number: KrApplicationNumber,
    claim: Annotated[int | None, Field(ge=1, description="이 청구항만 원문·변경 내용 보기")] = None,
    include_text: Annotated[bool, Field(description="모든 청구항 원문 포함(길면 잘림)")] = False,
) -> dict[str, Any]:
    return await service.kr_claim_history(application_number, claim, include_text)


@kipris_tool(
    name="kr_deadlines",
    title="통지서 마감기한 (KIPRIS) — 참고용",
    annotations=READ_ONLY,
    description=(
        "한국 출원·등록에 걸린 통지서의 제출 마감기한을 참고로 확인할 때 쓰는 도구.\n"
        "⚠️ 공식 기한관리를 대체할 수 없다. 이미 대응한 통지서와 지난 기한도 그대로 나오고, 지정기간 연장이 반영되지 않을 수 있으며, "
        "공개 전 출원은 자료가 없을 수 있다. 기한은 반드시 특허로·사내 기한관리로 확인한다.\n"
        "application_number(출원 통지서) 또는 registration_number(등록 통지서) 중 하나를 넣는다. "
        "통지서별 문서명·발송번호·마감일과 오늘 기준 남은 날(daysLeft)을 돌려준다."
    ),
)
async def kr_deadlines(
    application_number: Annotated[str | None, Field(description="한국 출원번호. 예: 10-2020-0168607")] = None,
    registration_number: Annotated[str | None, Field(description="한국 등록번호. 예: 10-3028032")] = None,
) -> dict[str, Any]:
    return await service.kr_deadlines(application_number, registration_number)


@kipris_tool(
    name="kr_registration",
    title="등록사항: 권리자·존속기간·연차료 (KIPRIS)",
    annotations=READ_ONLY,
    description=(
        "한국 등록특허·실용·디자인·상표의 등록원부 사항(현재 권리자, 권리 이전, 존속기간 만료일, 소멸, 등록료 납부, 상표 갱신·통상사용권 등)을 확인할 때 쓰는 도구.\n"
        "registration_number(예: 10-3028032, 30-1149108, 40-2577730) 또는 application_number 중 하나를 넣는다. "
        "출원번호를 넣으면 그 권리의 서지(kr_biblio·kr_ds_biblio·kr_tm_biblio 자료)에서 등록번호를 찾아 조회한다(KIPRIS 1회 더, 캐시되어 있으면 0회). "
        "상표는 classCode(상품류)·goodsCount(지정상품 수), 디자인은 designCount로 바꿔 돌려준다. "
        "등록료는 납부 기록만 주며 다음 납부·갱신 기한은 계산하지 않는다."
    ),
)
async def kr_registration(
    registration_number: Annotated[str | None, Field(description="한국 등록번호. 예: 10-3028032, 30-1149108, 40-2577730")] = None,
    application_number: Annotated[str | None, Field(description="한국 출원번호(등록번호를 모를 때)")] = None,
) -> dict[str, Any]:
    return await service.kr_registration(registration_number, application_number)


@kipris_tool(
    name="kr_citations",
    title="인용·피인용 문헌 (KIPRIS)",
    annotations=READ_ONLY,
    description=(
        "한국 출원의 인용문헌(이 출원의 심사·조사에서 인용된 선행문헌)과 피인용(이 출원을 인용한 뒤의 한국 출원)을 확인하는 도구.\n"
        "direction=cited(인용문헌) | citing(피인용) | both(기본). 인용문헌은 번호·국가·종류코드·발행일·구분(선행기술조사문헌, 심사관 인용 등)을, "
        "피인용은 인용한 출원번호를 돌려준다. 방향마다 KIPRIS를 1회 부른다(캐시 7일)."
    ),
)
async def kr_citations(
    application_number: KrApplicationNumber,
    direction: Annotated[Literal["cited", "citing", "both"], Field(description="cited=인용문헌, citing=피인용, both=둘 다")] = "both",
) -> dict[str, Any]:
    return await service.kr_citations(application_number, direction)


@kipris_tool(
    name="kr_legal_history",
    title="법적 상태 이력 ST.27 (KIPRIS)",
    annotations=READ_ONLY,
    description=(
        "한국 출원의 법적 상태 변화(출원, 공개, 심사청구, 거절이유통지, 등록결정, 등록, 소멸 등)를 시간순으로 확인할 때 쓰는 도구.\n"
        "특허·실용은 WIPO ST.27 표준 이벤트(일자, 대분류 category, 주요·상세 이벤트 코드, 국내 법적상태코드, 단계 변화)를, "
        "상표(40-)는 법적 상태 이벤트(일자·코드·이름)를 돌려준다. 디자인은 kr_ds_biblio(include_history=true)를 쓴다. "
        "서류 이름이 붙은 행정처리 이력은 kr_biblio(include_history=true), 해외 구성원의 법적 상태는 legal_status를 쓴다."
    ),
)
async def kr_legal_history(application_number: AnyKrApplicationNumber) -> dict[str, Any]:
    return await service.kr_legal_history(application_number)


@kipris_tool(
    name="kr_family",
    title="한국 출원의 해외 패밀리 (KIPRIS)",
    annotations=READ_ONLY,
    description=(
        "한국 출원번호로 해외 대응 출원(DOCDB 패밀리)을 찾을 때 쓰는 도구.\n"
        "구성원별 공보번호(국가·번호·종류코드)·공보일, 출원번호·출원일과 국가 목록을 돌려준다. "
        "한국 출원번호 하나로 바로 찾을 때 편하고, 공개번호 기준·INPADOC 확장 패밀리는 family(EPO OPS)를 쓴다."
    ),
)
async def kr_family(application_number: KrApplicationNumber) -> dict[str, Any]:
    return await service.kr_family(application_number)


TmStatus = Literal["출원", "공고", "등록", "거절", "소멸", "취하", "무효", "포기"]
TmNumber = Annotated[
    str,
    Field(description="한국 상표 출원번호(40-2025-0013566, 마드리드는 국내 참조번호 40-YYYY-7NNNNNN) 또는 등록번호(40-2577730)"),
]


@kipris_tool(
    name="kr_tm_search",
    title="한국 상표 검색 (KIPRIS)",
    annotations=READ_ONLY,
    description=(
        "한국 상표(서비스표·단체표장·마드리드 국제등록 포함)를 상표명·출원인·권리자·상품류·유사군코드·도형코드·출원일 기간으로 찾을 때 쓰는 도구.\n"
        "검색어는 KIPRIS 서버로 전송된다(KIPRIS 웹 검색과 같음).\n"
        "trademark_name은 상표 명칭에 그 말이 들어간 것(부분 일치), keyword는 서지 전체 자유검색이다. "
        "classes·similarity_codes·vienna_codes에 여러 개를 넣으면 그중 하나라도 맞는 것(OR)을 찾는다. "
        "statuses로 권리 상태(출원·공고·등록·거절·소멸·취하·무효·포기)를 고르고, 비우면 전부 찾는다.\n"
        "결과는 출원번호·상표명·상태·상품류·출원인·등록권자·출원공고/등록/등록공고 번호와 일자·비엔나코드 목록이며 출원일 최신순이다. "
        "지정상품·유사군 등 상세는 kr_tm_biblio, 공보 PDF·견본 이미지는 kr_tm_download로 다시 부른다."
    ),
)
async def kr_tm_search(
    trademark_name: Annotated[str | None, Field(description="상표 명칭에 들어간 말. 예: 갤럭시, GALAXY")] = None,
    keyword: Annotated[str | None, Field(description="자유검색어(명칭·출원인·지정상품 등 전체)")] = None,
    applicant: Annotated[str | None, Field(description="출원인 이름 또는 특허고객번호. 예: 삼성전자")] = None,
    right_holder: Annotated[str | None, Field(description="등록권자(상표권자) 이름")] = None,
    classes: Annotated[list[str] | None, Field(description="NICE 상품류. 예: [\"09\", \"35\"]")] = None,
    similarity_codes: Annotated[list[str] | None, Field(description="유사군코드. 예: [\"G390802\", \"S2027\"]")] = None,
    vienna_codes: Annotated[list[str] | None, Field(description="비엔나 도형분류코드(6자리). 예: [\"010524\"]")] = None,
    international_registration_number: Annotated[str | None, Field(description="마드리드 국제등록번호. 예: 1927560")] = None,
    date_from: Annotated[str | None, Field(description="출원일 시작 YYYY-MM-DD")] = None,
    date_to: Annotated[str | None, Field(description="출원일 끝 YYYY-MM-DD")] = None,
    statuses: Annotated[list[TmStatus] | None, Field(description="권리 상태. 비우면 전부")] = None,
    page: Annotated[int, Field(ge=1, description="쪽 번호(1부터)")] = 1,
    page_size: Annotated[int, Field(ge=1, le=50, description="한 쪽 건수(최대 50)")] = 20,
) -> dict[str, Any]:
    return await service.kr_tm_search(
        trademark_name, keyword, applicant, right_holder, classes, similarity_codes, vienna_codes,
        international_registration_number, date_from, date_to, statuses, page, page_size,
    )


@kipris_tool(
    name="kr_tm_biblio",
    title="한국 상표 서지 (KIPRIS)",
    annotations=READ_ONLY,
    description=(
        "한국 상표의 출원번호나 등록번호를 알 때 서지 상세를 확인하는 도구.\n"
        "상표명(국문·영문), 상태·최종처분, 상표 구분, 출원·출원공고·등록·등록공고 번호와 일자, 국제등록(마드리드), 출원인·대리인, "
        "NICE 상품류, 지정상품(류·이름·유사군코드), 유사군코드 목록, 비엔나 도형코드, 부분거절 지정상품, 우선권, 원출원·관련 출원, "
        "공보·견본 유무를 돌려준다. include_history=true면 행정처리 이력(출원서·의견제출통지서·출원공고결정서·등록결정서 등)도 붙인다.\n"
        "등록번호(40-2577730 모양)를 넣으면 검색으로 출원번호를 찾아 조회한다(KIPRIS 1회 더). "
        "출원공고번호·등록공고번호는 출원번호와 모양이 같아 받지 않는다."
    ),
)
async def kr_tm_biblio(
    number: TmNumber,
    include_goods: Annotated[bool, Field(description="지정상품 목록 포함 여부(많으면 200개까지)")] = True,
    include_history: Annotated[bool, Field(description="행정처리 이력(접수·발송 서류) 포함 여부")] = False,
) -> dict[str, Any]:
    return await service.kr_tm_biblio(number, include_goods, include_history)


def local_kipris_tool(**meta: Any):
    """로컬에서만, 그리고 그 KIPRIS 상품이 켜져 있을 때만 등록하는 도구."""
    if TRANSPORT != "http" and settings.tool_enabled(meta["name"]):
        return mcp.tool(**meta)
    return lambda fn: fn


@local_kipris_tool(
    name="kr_tm_download",
    title="한국 상표 공보 PDF·견본 이미지 저장 (KIPRIS)",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True),
    description=(
        "한국 상표의 공보 PDF나 상표 견본 이미지를 사건폴더에 저장할 때 쓰는 도구.\n"
        "part=auto(기본: 등록공고상표공보, 없으면 출원공고상표공보) | registration(등록공고상표공보) | "
        "publication(출원공고상표공보) | image(상표 견본 이미지 JPG). 공보 PDF는 글자층이 있다.\n"
        "파일 이름: {label}_KR{출원번호}_TM_registration.pdf / _TM_publication.pdf / _TM_image.jpg "
        "(예: D1_KR40-2025-0013566_TM_registration.pdf). 같은 이름의 파일이 있으면 덮어쓰지 않고 기존 경로를 알려준다.\n"
        "save_dir은 pdf_download와 같은 허용 폴더 아래의 절대경로만 받는다. 등록번호를 넣으면 출원번호를 찾느라 KIPRIS를 1회 더 부른다."
    ),
)
async def kr_tm_download(
    number: TmNumber,
    part: Annotated[Literal["auto", "registration", "publication", "image"], Field(description="받을 것. 기본 auto")] = "auto",
    save_dir: Annotated[str | None, Field(description="저장할 폴더(절대경로, 허용 폴더 아래). 없는 하위 폴더는 만든다. 비우면 허용 폴더")] = None,
    label: Annotated[str | None, Field(description="파일 이름 앞에 붙일 표시(영문·숫자). 예: D1")] = None,
) -> dict[str, Any]:
    return await service.kr_tm_download(number, part, save_dir, label)


DsStatus = Literal["공개", "공고", "등록", "거절", "소멸", "취하", "무효", "포기"]
DsNumber = Annotated[str, Field(description="한국 디자인 출원번호(30-2020-0056188) 또는 등록번호(30-1149108)")]


@kipris_tool(
    name="kr_ds_search",
    title="한국 디자인 검색 (KIPRIS)",
    annotations=READ_ONLY,
    description=(
        "한국 디자인을 물품명칭·출원인·창작자·권리자·디자인분류·출원일 기간으로 찾을 때 쓰는 도구.\n"
        "검색어는 KIPRIS 서버로 전송된다(KIPRIS 웹 검색과 같음). 출원 전 디자인의 내용은 넣지 않는다.\n"
        "statuses로 권리 상태(공개·공고·등록·거절·소멸·취하·무효·포기)를 고르고, 비우면 전부 찾는다. "
        "design_classes에 여러 개를 넣으면 그중 하나라도 맞는 것(OR)을 찾는다.\n"
        "결과는 출원번호·물품명칭·상태·디자인분류·출원인·창작자·공개/공고/등록 번호와 일자 목록이며 출원일 최신순이다. "
        "상세는 kr_ds_biblio, 공보 PDF·도면 이미지는 kr_ds_download로 다시 부른다."
    ),
)
async def kr_ds_search(
    article_name: Annotated[str | None, Field(description="디자인 대상 물품 명칭에 들어간 말. 예: 휴대폰 거치대")] = None,
    keyword: Annotated[str | None, Field(description="자유검색어")] = None,
    applicant: Annotated[str | None, Field(description="출원인 이름 또는 특허고객번호")] = None,
    creator: Annotated[str | None, Field(description="창작자 이름")] = None,
    right_holder: Annotated[str | None, Field(description="디자인권자 이름")] = None,
    design_classes: Annotated[list[str] | None, Field(description="한국 디자인분류. 예: [\"H33192\"] 또는 [\"H3-3192\"]")] = None,
    date_from: Annotated[str | None, Field(description="출원일 시작 YYYY-MM-DD")] = None,
    date_to: Annotated[str | None, Field(description="출원일 끝 YYYY-MM-DD")] = None,
    statuses: Annotated[list[DsStatus] | None, Field(description="권리 상태. 비우면 전부")] = None,
    page: Annotated[int, Field(ge=1, description="쪽 번호(1부터)")] = 1,
    page_size: Annotated[int, Field(ge=1, le=50, description="한 쪽 건수(최대 50)")] = 20,
) -> dict[str, Any]:
    return await service.kr_ds_search(
        article_name, keyword, applicant, creator, right_holder, design_classes, date_from, date_to, statuses, page, page_size
    )


@kipris_tool(
    name="kr_ds_biblio",
    title="한국 디자인 서지 (KIPRIS)",
    annotations=READ_ONLY,
    description=(
        "한국 디자인의 출원번호나 등록번호를 알 때 서지 상세를 확인하는 도구.\n"
        "물품명칭, 상태·최종처분, 공개·공고·등록 번호와 일자, 디자인분류, 부분디자인·관련디자인·복수디자인·비밀디자인 여부, "
        "출원인·창작자·대리인, 창작의 요점·창작 내용(도면 설명), 도면 수, 우선권, 원출원, 공보 유무를 돌려준다. "
        "include_history=true면 행정처리 이력(출원서·의견제출통지서·보정서·등록결정서 등)도 붙인다.\n"
        "등록번호(30-1149108 모양)를 넣으면 검색으로 출원번호를 찾아 조회한다(KIPRIS 1회 더). 공개번호·공고번호는 받지 않는다."
    ),
)
async def kr_ds_biblio(
    number: DsNumber,
    include_history: Annotated[bool, Field(description="행정처리 이력(접수·발송 서류) 포함 여부")] = False,
) -> dict[str, Any]:
    return await service.kr_ds_biblio(number, include_history)


@local_kipris_tool(
    name="kr_ds_download",
    title="한국 디자인 공보 PDF·도면 저장 (KIPRIS)",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True),
    description=(
        "한국 디자인의 공보 PDF나 도면 이미지를 사건폴더에 저장할 때 쓰는 도구.\n"
        "part=auto(기본: 등록디자인공보, 없으면 공개디자인공보) | registration(등록디자인공보) | opening(공개디자인공보) | "
        "image(도면 이미지 JPG 전부 — 사시도·정면도 등 도면 순서대로). 공보 PDF는 글자층이 있다.\n"
        "파일 이름: {label}_KR{출원번호}_DS_registration.pdf / _DS_opening.pdf / _DS_M001_000.jpg …. "
        "같은 이름의 파일이 있으면 덮어쓰지 않고 기존 경로를 알려준다. save_dir은 pdf_download와 같은 허용 폴더 아래의 절대경로만 받는다."
    ),
)
async def kr_ds_download(
    number: DsNumber,
    part: Annotated[Literal["auto", "registration", "opening", "image"], Field(description="받을 것. 기본 auto")] = "auto",
    save_dir: Annotated[str | None, Field(description="저장할 폴더(절대경로, 허용 폴더 아래). 비우면 허용 폴더")] = None,
    label: Annotated[str | None, Field(description="파일 이름 앞에 붙일 표시(영문·숫자). 예: D1")] = None,
) -> dict[str, Any]:
    return await service.kr_ds_download(number, part, save_dir, label)


@kipris_tool(
    name="kr_trials",
    title="심판사항 (KIPRIS)",
    annotations=READ_ONLY,
    description=(
        "특허심판원 심판(거절결정불복·무효·취소·권리범위확인 등)과 그 뒤 소송 단계를 확인하는 도구. 특허·실용·디자인·상표 모두.\n"
        "application_number를 주면 그 출원에 걸린 심판 목록(심판번호·종류·상태·청구인·피청구인·심결문 유무)을, "
        "trial_number(2018당1043, 2024원123 또는 13자리 2018100001043)를 주면 심판 상세를 돌려준다: 심판 종류, 상태, 청구일, "
        "청구취지, 심결 주문·일자, 확정 상태·결과·일자, 사건의 표시, 청구인·피청구인과 대리인, 관련 심판. "
        "include_history=true면 심판 서류 이력도 붙인다. 심결문 PDF는 kr_trial_download로 받는다."
    ),
)
async def kr_trials(
    application_number: Annotated[str | None, Field(description="출원번호(특허·실용·디자인·상표). 그 출원의 심판 목록")] = None,
    trial_number: Annotated[str | None, Field(description="심판번호. 예: 2018당1043, 2018100001043")] = None,
    include_history: Annotated[bool, Field(description="심판 서류 이력(청구서·답변서·심결 등) 포함 여부")] = False,
) -> dict[str, Any]:
    return await service.kr_trials(application_number, trial_number, include_history)


@local_kipris_tool(
    name="kr_trial_download",
    title="심결문 PDF 저장 (KIPRIS)",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True),
    description=(
        "특허심판원 심결문 PDF를 사건폴더에 저장할 때 쓰는 도구. 심판번호(2018당1043 또는 13자리)를 넣는다.\n"
        "파일 이름: {label}_KR_trial_{13자리 심판번호}.pdf. 같은 이름의 파일이 있으면 덮어쓰지 않는다. "
        "진행 중이거나 공개되지 않은 심결문은 받을 수 없다. save_dir은 허용 폴더 아래의 절대경로만 받는다."
    ),
)
async def kr_trial_download(
    trial_number: Annotated[str, Field(description="심판번호. 예: 2018당1043")],
    save_dir: Annotated[str | None, Field(description="저장할 폴더(절대경로, 허용 폴더 아래). 비우면 허용 폴더")] = None,
    label: Annotated[str | None, Field(description="파일 이름 앞에 붙일 표시(영문·숫자)")] = None,
) -> dict[str, Any]:
    return await service.kr_trial_download(trial_number, save_dir, label)


@kipris_tool(
    name="kr_english_abstract",
    title="한국 특허 영문초록 KPA (KIPRIS)",
    annotations=READ_ONLY,
    description=(
        "한국 특허·실용 출원의 영문 명칭·영문 초록·영문 출원인·발명자·IPC를 확인하는 도구(한국특허정보원 KPA). "
        "해외 대리인 서신이나 영문 보고서에 한국 문헌을 소개할 때 쓴다. 입력은 출원번호(10-2020-0168607). "
        "공개 직후 문헌은 아직 KPA가 없을 수 있다."
    ),
)
async def kr_english_abstract(application_number: KrApplicationNumber) -> dict[str, Any]:
    return await service.kr_english_abstract(application_number)


@mcp.tool(
    name="quota_status",
    title="호출 한도 현황",
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    description=(
        "API 호출 한도가 걱정되거나 어떤 KIPRIS 상품을 쓸 수 있는지 볼 때 쓰는 도구.\n"
        "이번 달 KIPRIS 호출 수·한도·경고선(신청 상품 전체 합산), 최근 OPS 응답의 사용량 헤더(X-Throttling-Control 등), "
        "키 설정 여부(값은 보여주지 않음), KIPRIS 상품별 켜짐 여부와 신청 상태(신청됨/미신청/확인 안 함)를 돌려준다. "
        "외부 호출은 하지 않는다. KIPRIS에서 상품을 방금 신청했다면 recheck_products=true로 '미신청' 기록을 지운다."
    ),
)
async def quota_status(
    recheck_products: Annotated[bool, Field(description="'미신청' 기록을 지워 다음 조회 때 다시 확인")] = False,
) -> dict[str, Any]:
    return await service.quota_status(recheck_products)


def main() -> None:
    if TRANSPORT == "http":
        # 원격 모드: 위에서 등록한 도구를 그대로 옮겨 OAuth를 붙인 서버로 띄운다.
        from remote.app import run_http

        run_http(mcp)
    else:
        mcp.run("stdio")


if __name__ == "__main__":
    main()
