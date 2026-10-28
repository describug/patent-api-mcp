# 변경 기록

## 0.7.0 (2026-10-15)

- **공통 상품의 디자인·상표 지원**: `kr_exam_documents`(의견제출통지서·거절결정서·등록결정서)·`kr_registration`(등록사항)·`kr_legal_history`가
  30-(디자인)·40-(상표) 번호도 받는다(특허와 같은 오퍼레이션, 실측). 상표 거절이유는 `rejectDecisionInfo` 본문에 들어 있다.
  - `kr_registration`: 상표는 `classCode`(상품류)·`goodsCount`(지정상품 수), 디자인은 `designCount`로 바꿔 돌려주고, 출원번호로 넣으면 그 권리의 서지에서 등록번호를 찾는다.
  - `kr_legal_history`: 상표는 `legStatusInfoSearchService/getLegStatusHistoryInfoSearch`(일자·코드·이름). KIPRIS 설명문은 개정 미반영 문구(이의신청 '2개월')가 있어 뺀다.
    디자인은 최근 출원 자료가 비어 있어(실측) `kr_ds_biblio` 이력을 쓰라고 안내한다.
- **`kr_ds_search`·`kr_ds_biblio`·`kr_ds_download`** — '디자인 공보' 상품(`design`): 물품명칭·출원인·창작자·권리자·디자인분류(OR)·기간·상태 검색,
  서지(창작 요점·도면 수·부분/관련/복수/비밀디자인·행정처리 이력, 겹친 이력은 하나로), 등록·공개디자인공보 PDF와 도면 이미지 저장.
- **`kr_trials`·`kr_trial_download`** — '심판사항' 상품(`trial`): 출원번호로 심판 목록, 심판번호(2018당1043 또는 13자리)로 청구취지·심결·확정·당사자·서류 이력, 심결문 PDF.
- **`kr_english_abstract`** — '한국특허영문초록(KPA)' 상품(`kpa`): 영문 명칭·초록·출원인·발명자·IPC.
- 실측 응답 23개(`tests/fixtures/real_kipris_{tm_*,trial_*,kpa,ds_*}.xml`, 2026-10-15)와 `tests/test_kipris_more.py` 추가, 테스트 379개.

## 0.6.0 (2026-10-15)

- **한국 상표 도구 3개** — KIPRIS Plus '상표 출원 속보' 상품(`trademarkInfoSearchService`, 설정 이름 `trademark`)을 켜면 나타난다.
  - `kr_tm_search`: 상표명(부분 일치)·자유검색어·출원인·등록권자·상품류·유사군코드·비엔나 도형코드·마드리드 국제등록번호·출원일 기간·권리 상태로 검색(`getAdvancedSearch`).
    구분 표시 세 묶음(권리 상태·상표 유형·표장 구성)이 각각 하나 이상 true여야 하고, 빠지면 `resultCode 10`이다(실측) — 상표 유형·표장 구성은 항상 전부 켠다.
    상품류·유사군·도형코드 여러 개는 `+`로 묶어 OR 검색(실측).
  - `kr_tm_biblio`: 출원번호·등록번호(등록번호면 검색 1회로 출원번호를 찾음) → 상표명, 상태·최종처분, 상표 구분, 번호·일자, 국제등록, 출원인·대리인, NICE 상품류,
    지정상품(같은 이름은 유사군코드를 묶음), 유사군코드, 비엔나코드, 부분거절 지정상품, 우선권, 원출원·관련 출원, 공보·견본 유무, 선택: 행정처리 이력.
    마드리드 국제등록 상표는 국내 참조번호(`40-YYYY-7NNNNNN`)로 조회한다.
  - `kr_tm_download`: 등록공고상표공보(`trademarkRegGazetteInfo`, openapi/rest)·출원공고상표공보(`getAnnFullTextInfoSearch`) PDF, 상표 견본 이미지(`getSampleImageInfoSearch`)를
    허용 폴더 아래에 저장. auto는 등록공고가 없으면 출원공고. 덮어쓰지 않음. 원격 서버 모드에서는 등록하지 않는다.
- 특허 도구(`kr_biblio`·`pdf_download` 등)에 상표 번호를 넣으면 상표 도구를 쓰라고 안내한다(42·43·44·47·48 등 상표 번호도 알아봄).
- 실측 응답(`tests/fixtures/real_kipris_tm_*.xml`, 2026-10-15)과 테스트(`tests/test_trademark.py`) 추가.

## 0.5.0 (2026-10-14)

- **2000년 이전 일본 번호(연호)**: `JPS60012345A`, `JP S60-012345 A`, `JPH10123456A`처럼 연호(S·H·T)가 붙은 번호를 받는다.
  OPS에는 docdb `JP.S60012345.A` / epodoc `JPS60012345`로 보낸다(둘 다 조회됨, 연호 없는 `JP.60012345.A`는 자료 없음 — 실측).
  연호 없이 적은 구번호(연도 2자리 + 6자리)가 자료 없음이면 연호 후보(H01~H12는 H 먼저, 그 밖은 S)로 한 번 더 찾는다.
  `ep_biblio`·`ep_text`·`family`·`legal_status`·`pdf_download`에 모두 적용.
- **틀린 종류코드**: 넣은 종류코드로 자료 없음이면 종류코드 없이(epodoc) 한 번 더 찾고, `notes`에 실제 종류코드(예: A2, A3, B1, C0)를 적는다.
  `pdf_download`는 자동으로 고르지 않고 후보(`error.candidates`)를 돌려준다. 한국 번호는 epodoc으로 찾지 못해 다시 묻지 않는다.
- **공개 직후 안내**: EP·WO 번호가 끝내 자료 없음이면 공개 직후(1~2주)에는 OPS에 아직 없을 수 있다고 알리고 `ep_register`를 권한다.
- **`ep_register` 새 도구**: OPS Register(`register/{application|publication}/epodoc/{번호}/biblio,events,procedural-steps`)로
  진행 상태·갱신일, 공개번호·일자, 출원인·대리인, 모출원(분할 관계), 검색보고서 종류·발송일, 인용문헌(카테고리·관련 청구항·단계),
  심사청구일 등 일자, 지정국, 최근 절차 단계·이벤트를 돌려준다. 응답 기한은 계산하지 않는다. 서류 원문(PDF)은 OPS가 제공하지 않는다.
  캐시 6시간(`CACHE_TTL_REGISTER_DAYS`). 검색보고서는 있는데 인용문헌이 비어 있으면(OPS에 늦게 반영) 그렇다고 알린다.
- `quota_status`: OPS 서비스별 혼잡도(`opsThrottle`)를 풀어 보여 준다. Register는 헤더에 따로 항목이 없다(실측).

## 0.4.0 (2026-10-13)

- `ep_search` 새 도구: EPO OPS 키워드 검색(CQL, `published-data/search/biblio`).
