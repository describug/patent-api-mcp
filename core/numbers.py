"""번호 정규화.

사용자가 적는 번호는 제각각이다. 입력은 관대하게 받고, 내부에서 KIPRIS·OPS 형식으로 맞춘다.
번호 종류(출원/공개/등록)를 특정할 수 없으면 추측하지 않고 AMBIGUOUS_NUMBER 오류를 낸다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from .errors import AMBIGUOUS_NUMBER, INVALID_INPUT, PatentApiError

RefType = Literal["publication", "application"]

# 한국 출원번호 앞 두 자리(권리 종류). 특허 도구는 특허·실용신안만 다룬다.
_KR_RIGHT_CODES = {"10": "특허", "20": "실용신안"}
# 상표: 40 상표, 41 서비스표, 42 업무표장, 43 단체표장, 44 지리적표시단체표장, 45 상표·서비스표, 47 증명표장,
# 48 지리적증명표장(KIPRIS 상표 검색 설명서). 71-2001-0000131처럼 7x로 시작하는 상표 출원도 있다(2026-10 실측).
_KR_OTHER_RIGHT_CODES = {"30": "디자인", **{c: "상표" for c in ("40", "41", "42", "43", "44", "45", "47", "48")}}
_TM_TOOLS_HINT = "상표는 kr_tm_search·kr_tm_biblio·kr_tm_download로 조회합니다(KIPRIS '상표 출원 속보' 상품, 설정에서 켜야 보임)."


def _other_right_error(raw: str, right: str) -> PatentApiError:
    """특허 도구에 디자인·상표 번호를 넣었을 때의 오류."""
    name = _KR_OTHER_RIGHT_CODES[right]
    if name == "상표":
        return PatentApiError(INVALID_INPUT, f"'{raw}'는 상표 번호입니다. 이 도구는 특허·실용신안만 조회합니다. {_TM_TOOLS_HINT}")
    return PatentApiError(INVALID_INPUT, f"'{raw}'는 {name} 번호입니다. 이 도구는 특허·실용신안만 조회합니다.")

# 종류코드: 영문 1자 + 숫자 0~1자 (A, A1, B1, U, Y1 ...)
_KIND_RE = r"[A-Z][0-9]?"

# 번호 사이에 흔히 끼는 구분자
_SEPARATORS = re.compile(r"[\s\-./,]")

# 2000년 이전 일본 번호: 연호(S 쇼와·H 헤이세이·T 다이쇼) + 연도 2자리 + 일련번호 6자리. 예: JPS60012345A, JP H10-123456 A
# OPS는 docdb 'JP.H10123456.A' / epodoc 'JPH10123456' 둘 다 받고, 연호 없이 'JP.58123456.A'로는 못 찾는다(2026-10 실측).
_JP_ERA_RE = re.compile(
    rf"JP\s*[-.]?\s*([STH])\s*[-.]?\s*([0-9]{{1,2}})\s*[-./]?\s*([0-9]{{1,6}})\s*[-.]?\s*({_KIND_RE})?"
)


def _clean(raw: str) -> str:
    if not isinstance(raw, str):
        raise PatentApiError(INVALID_INPUT, "번호는 문자열로 입력해야 합니다.")
    s = raw.strip().upper()
    s = s.replace("‐", "-").replace("‑", "-").replace("–", "-").replace("—", "-")
    s = s.replace(" ", " ").replace("　", " ")
    s = re.sub(r"^(NO\.?|NUMBER)\s*", "", s)
    if not s:
        raise PatentApiError(INVALID_INPUT, "번호가 비어 있습니다.")
    return s


def _valid_year(y: str) -> bool:
    return 1948 <= int(y) <= 2099


# ---------------------------------------------------------------------------
# 한국 출원번호 (KIPRIS 입력용)
# ---------------------------------------------------------------------------


def format_kr_application(digits13: str) -> str:
    """'1020260012345' → '10-2026-0012345'"""
    return f"{digits13[:2]}-{digits13[2:6]}-{digits13[6:]}"


def normalize_kr_application_number(raw: str) -> str:
    """한국 출원번호를 KIPRIS 형식(13자리 숫자)으로 바꾼다.

    받는 형식: '10-2026-0012345', '1020260012345', 'KR10-2026-0012345', 'KR 10-2026-0012345'
    거부하는 형식: 종류코드가 붙은 번호(공개·등록번호), 등록번호(10-1234567), 디자인·상표 번호
    """
    s = _clean(raw)
    s = re.sub(r"^KR\s*[-.]?\s*", "", s)

    # 종류코드가 붙어 있으면 공개/등록번호다.
    m_kind = re.fullmatch(rf"([0-9][0-9\s\-./]*[0-9])\s*({_KIND_RE})", s)
    if m_kind:
        raise PatentApiError(
            INVALID_INPUT,
            f"'{raw}'는 종류코드({m_kind.group(2)})가 붙은 공개·등록번호로 보입니다. "
            "kr_biblio에는 출원번호(예: 10-2026-0012345)를 넣어 주세요. "
            "공개·등록번호로 조회하려면 ep_biblio(번호에 KR 붙여서)를 쓰세요.",
        )

    if not re.fullmatch(r"[0-9\s\-./]+", s):
        raise PatentApiError(
            INVALID_INPUT,
            f"'{raw}'는 한국 출원번호 형식이 아닙니다. 예: 10-2026-0012345",
        )

    parts = [p for p in re.split(r"[\s\-./]+", s) if p]
    if len(parts) == 3:
        right, year, serial = parts
        if len(right) != 2 or len(year) != 4 or not (1 <= len(serial) <= 7):
            raise PatentApiError(
                INVALID_INPUT, f"'{raw}'는 한국 출원번호 형식이 아닙니다. 예: 10-2026-0012345"
            )
        digits = right + year + serial.zfill(7)
    else:
        digits = "".join(parts)

    right = digits[:2]
    if right in _KR_OTHER_RIGHT_CODES:
        raise _other_right_error(raw, right)

    if len(digits) == 9 and right in _KR_RIGHT_CODES:
        raise PatentApiError(
            INVALID_INPUT,
            f"'{raw}'는 등록번호(예: 10-1234567)로 보입니다. kr_biblio에는 출원번호(10-YYYY-NNNNNNN)를 넣어 주세요.",
        )

    if len(digits) != 13 or right not in _KR_RIGHT_CODES or not _valid_year(digits[2:6]):
        raise PatentApiError(
            INVALID_INPUT,
            f"'{raw}'는 한국 출원번호 형식이 아닙니다. 13자리(10-YYYY-NNNNNNN)여야 합니다.",
        )
    return digits


def normalize_kr_registration_number(raw: str) -> str:
    """한국 특허·실용 등록번호를 KIPRIS 등록사항 형식(13자리: 10 + 7자리 + 0000)으로 바꾼다.

    받는 형식: '10-3028032', '1030280320000', '10-3028032-0000', 'KR 10-3028032 B1', '103028032'
    """
    s = _clean(raw)
    s = re.sub(r"^KR\s*[-.]?\s*", "", s)
    s = re.sub(rf"\s*({_KIND_RE})$", "", s) if re.search(r"[0-9]\s*[A-Z][0-9]?$", s) else s
    if not re.fullmatch(r"[0-9\s\-./]+", s):
        raise PatentApiError(INVALID_INPUT, f"'{raw}'는 한국 등록번호 형식이 아닙니다. 예: 10-1234567")
    parts = [p for p in re.split(r"[\s\-./]+", s) if p]
    if len(parts) >= 2 and len(parts[0]) == 2 and len(parts[1]) <= 7:
        digits = parts[0] + parts[1].zfill(7) + "".join(parts[2:])
    else:
        digits = "".join(parts)
    right = digits[:2]
    if right in _KR_OTHER_RIGHT_CODES:
        raise _other_right_error(raw, right)
    if right not in _KR_RIGHT_CODES:
        raise PatentApiError(INVALID_INPUT, f"'{raw}'는 한국 특허·실용 등록번호 형식이 아닙니다. 예: 10-1234567")
    if len(digits) == 9:
        digits += "0000"
    if len(digits) != 13 or not digits.endswith("0000"):
        raise PatentApiError(
            INVALID_INPUT,
            f"'{raw}'는 한국 등록번호 형식이 아닙니다(10-NNNNNNN). 출원번호라면 application_number에 넣어 주세요.",
        )
    return digits


def format_kr_registration(digits13: str) -> str:
    """'1030280320000' → '10-3028032'"""
    return f"{digits13[:2]}-{digits13[2:9]}"


# ---------------------------------------------------------------------------
# 한국 상표 번호 (KIPRIS 상표 출원 속보 입력용)
# ---------------------------------------------------------------------------

TmNumberKind = Literal["application", "registration"]
RightKind = Literal["patent", "design", "trademark"]
_TM_EXAMPLE = "출원번호 예: 40-2025-0013566, 등록번호 예: 40-2577730"
_DS_EXAMPLE = "출원번호 예: 30-2020-0056188, 등록번호 예: 30-1149108"
_ANY_EXAMPLE = "출원번호 예: 10-2020-0168607(특허), 30-2020-0056188(디자인), 40-2025-0013566(상표)"


def kr_right_kind(digits: str) -> RightKind | None:
    """번호 앞 두 자리 → 권리 종류. 10·20 특허·실용, 30 디자인, 40~79 상표(서비스표·단체표장·지정상품 추가 등)."""
    right = digits[:2]
    if right in _KR_RIGHT_CODES:
        return "patent"
    if right == "30":
        return "design"
    if right.isdigit() and 40 <= int(right) <= 79:
        return "trademark"
    return None


def _kr_number_parts(raw: str, example: str) -> tuple[TmNumberKind, str]:
    """권리 종류와 무관하게 출원번호(XX-YYYY-NNNNNNN) 또는 등록번호(XX-NNNNNNN)를 13자리로.

    등록번호는 2 + 7자리 + 0000. '제40-2577730호'처럼 '제…호'를 붙여도 된다.
    13자리 숫자는 3~6번째가 연도면 출원번호, 아니고 0000으로 끝나면 등록번호로 본다.
    """
    s = _clean(raw)
    s = re.sub(r"^KR\s*[-.]?\s*", "", s)
    s = re.sub(r"^제\s*", "", s)
    s = re.sub(r"\s*호$", "", s)
    if not re.fullmatch(r"[0-9\s\-./]+", s):
        raise PatentApiError(INVALID_INPUT, f"'{raw}'는 한국 번호 형식이 아닙니다. {example}")
    parts = [p for p in re.split(r"[\s\-./]+", s) if p]
    kind: TmNumberKind
    if len(parts) == 3 and len(parts[0]) == 2 and len(parts[1]) == 4 and 1 <= len(parts[2]) <= 7:
        kind, digits = "application", parts[0] + parts[1] + parts[2].zfill(7)
    elif len(parts) in (2, 3) and len(parts[0]) == 2 and len(parts[1]) <= 7 and (len(parts) == 2 or parts[2] == "0000"):
        kind, digits = "registration", parts[0] + parts[1].zfill(7) + "0000"
    elif len(parts) == 1 and len(parts[0]) == 9:
        kind, digits = "registration", parts[0] + "0000"
    elif len(parts) == 1 and len(parts[0]) == 13:
        d = parts[0]
        if _valid_year(d[2:6]):
            kind, digits = "application", d
        elif d.endswith("0000"):
            kind, digits = "registration", d
        else:
            raise PatentApiError(INVALID_INPUT, f"'{raw}'는 한국 번호 형식이 아닙니다. {example}")
    else:
        raise PatentApiError(INVALID_INPUT, f"'{raw}'는 한국 번호 형식이 아닙니다. {example}")
    if kind == "application" and not _valid_year(digits[2:6]):
        raise PatentApiError(INVALID_INPUT, f"'{raw}'의 연도 부분({digits[2:6]})이 이상합니다. {example}")
    return kind, digits


def normalize_kr_tm_number(raw: str) -> tuple[TmNumberKind, str]:
    """한국 상표 번호 → ('application', 13자리) 또는 ('registration', 13자리: 2 + 7자리 + 0000).

    출원번호(마드리드 국제등록의 국내 참조번호 40-YYYY-7NNNNNN 포함): '40-2025-0013566', '4020250013566', 'KR 40-2025-0013566'
    등록번호: '40-2577730', '제40-2577730호', '402577730', '4025777300000', '40-2577730-0000'
    출원공고번호·등록공고번호는 출원번호와 모양이 같아 가려낼 수 없으므로 받지 않는다(출원번호로 본다).
    """
    kind, digits = _kr_number_parts(raw, _TM_EXAMPLE)
    right = kr_right_kind(digits)
    if right == "patent":
        raise PatentApiError(
            INVALID_INPUT,
            f"'{raw}'는 {_KR_RIGHT_CODES[digits[:2]]} 번호입니다. 상표 도구에는 상표 번호(40-…)를 넣고, "
            "특허·실용신안은 kr_biblio(출원번호)·ep_biblio(공개·등록번호)로 조회하세요.",
        )
    if right == "design":
        raise PatentApiError(INVALID_INPUT, f"'{raw}'는 디자인 번호입니다. 디자인은 kr_ds_biblio·kr_ds_search·kr_ds_download로 조회합니다.")
    if right is None:
        raise PatentApiError(INVALID_INPUT, f"'{raw}'는 한국 상표 번호 형식이 아닙니다(40~48로 시작). {_TM_EXAMPLE}")
    return kind, digits


def normalize_kr_ds_number(raw: str) -> tuple[TmNumberKind, str]:
    """한국 디자인 번호 → ('application', 13자리) 또는 ('registration', 13자리: 30 + 7자리 + 0000).

    출원번호: '30-2020-0056188', '3020200056188'. 등록번호: '30-1149108', '제30-1149108호', '3011491080000'.
    공개번호·공고번호는 출원번호와 모양이 같아 받지 않는다(출원번호로 본다).
    """
    kind, digits = _kr_number_parts(raw, _DS_EXAMPLE)
    right = kr_right_kind(digits)
    if right == "patent":
        raise PatentApiError(
            INVALID_INPUT,
            f"'{raw}'는 {_KR_RIGHT_CODES[digits[:2]]} 번호입니다. 디자인 도구에는 디자인 번호(30-…)를 넣고, "
            "특허·실용신안은 kr_biblio(출원번호)·ep_biblio(공개·등록번호)로 조회하세요.",
        )
    if right == "trademark":
        raise PatentApiError(INVALID_INPUT, f"'{raw}'는 상표 번호입니다. {_TM_TOOLS_HINT}")
    if right is None:
        raise PatentApiError(INVALID_INPUT, f"'{raw}'는 한국 디자인 번호 형식이 아닙니다(30으로 시작). {_DS_EXAMPLE}")
    return kind, digits


def _starts_with_patent_code(raw: str) -> bool:
    body = re.sub(r"^KR", "", _clean(raw))
    return re.sub(r"\D", "", body)[:2] in _KR_RIGHT_CODES


def normalize_kr_application_any(raw: str) -> tuple[RightKind, str]:
    """특허·실용·디자인·상표 출원번호 → (권리 종류, 13자리). 특허·실용은 기존 규칙·안내를 그대로 쓴다."""
    if _starts_with_patent_code(raw):
        return "patent", normalize_kr_application_number(raw)
    kind, digits = _kr_number_parts(raw, _ANY_EXAMPLE)
    right = kr_right_kind(digits)
    if right is None:
        raise PatentApiError(INVALID_INPUT, f"'{raw}'는 한국 출원번호 형식이 아닙니다. {_ANY_EXAMPLE}")
    if kind != "application":
        raise PatentApiError(
            INVALID_INPUT, f"'{raw}'는 등록번호로 보입니다. 출원번호(XX-YYYY-NNNNNNN)를 넣어 주세요. {_ANY_EXAMPLE}"
        )
    return right, digits


def normalize_kr_registration_any(raw: str) -> tuple[RightKind, str]:
    """특허·실용·디자인·상표 등록번호 → (권리 종류, 13자리: 2 + 7자리 + 0000)."""
    if _starts_with_patent_code(raw):
        return "patent", normalize_kr_registration_number(raw)
    example = "등록번호 예: 10-3028032(특허), 30-1149108(디자인), 40-2577730(상표)"
    kind, digits = _kr_number_parts(raw, example)
    right = kr_right_kind(digits)
    if right is None:
        raise PatentApiError(INVALID_INPUT, f"'{raw}'는 한국 등록번호 형식이 아닙니다. {example}")
    if kind != "registration":
        raise PatentApiError(
            INVALID_INPUT, f"'{raw}'는 출원번호 모양입니다. 등록번호(XX-NNNNNNN)를 넣거나 application_number에 넣어 주세요."
        )
    return right, digits


# ---------------------------------------------------------------------------
# OPS 번호 (국가 무관)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OpsReference:
    """OPS 조회용 번호. 종류코드가 있으면 docdb, 없으면 epodoc 형식으로 보낸다."""

    ref_type: RefType
    country: str
    number: str
    kind: str | None = None
    kind_assumed: bool = False  # 입력에 없던 종류코드를 관례로 붙였으면 True

    @property
    def input_format(self) -> str:
        # 종류코드가 있으면 docdb(출원번호의 'A' 포함), 없으면 epodoc
        return "docdb" if self.kind else "epodoc"

    @property
    def ops_number(self) -> str:
        if self.kind:
            return f"{self.country}.{self.number}.{self.kind}"
        return f"{self.country}{self.number}"

    @property
    def display(self) -> str:
        return f"{self.country}{self.number}{self.kind or ''}"

    def path(self) -> str:
        """OPS URL 경로 조각: 'publication/docdb/EP.1234567.A1'"""
        return f"{self.ref_type}/{self.input_format}/{self.ops_number}"

    def to_query(self) -> dict:
        q = {"type": self.ref_type, "country": self.country, "number": self.number}
        if self.kind:
            q["kind"] = self.kind
        q["ops"] = f"{self.input_format}:{self.ops_number}"
        return q


def _expand_wo_year(y: str) -> str:
    if len(y) == 4:
        return y
    yy = int(y)
    return ("19" if yy >= 78 else "20") + y


def normalize_ops_number(raw: str, ref_type: RefType | None = None) -> OpsReference:
    """국가 무관 특허 번호를 OPS 형식으로 바꾼다.

    ref_type: None이면 공개(publication)로 보되, 번호만 보고 공개/출원을 가를 수 없으면 오류.
              'application'을 주면 출원번호로 조회한다.
    """
    if ref_type not in (None, "publication", "application"):
        raise PatentApiError(INVALID_INPUT, "number_type은 'publication' 또는 'application'이어야 합니다.")
    s = _clean(raw)

    # PCT 국제출원번호
    if re.match(r"^PCT\b", s):
        raise PatentApiError(
            INVALID_INPUT,
            f"'{raw}'는 PCT 국제출원번호입니다. 국제공개번호(예: WO2026/012345)를 넣어 주세요.",
        )

    m_era = _JP_ERA_RE.fullmatch(s)
    if m_era:
        era, year, serial, kind = m_era.groups()
        if kind and ref_type == "application":
            raise PatentApiError(
                INVALID_INPUT,
                f"'{raw}'에 종류코드({kind})가 있는데 출원번호로 조회하라고 했습니다. 종류코드는 공개·등록번호에 붙습니다.",
            )
        return OpsReference(ref_type or "publication", "JP", f"{era}{int(year):02d}{serial.zfill(6)}", kind)

    m = re.fullmatch(rf"([A-Z]{{2}})?\s*[-.]?\s*([0-9][0-9\s\-./,]*?)\s*[-.]?\s*({_KIND_RE})?", s)
    if not m or not m.group(2):
        raise PatentApiError(
            INVALID_INPUT,
            f"'{raw}'를 특허 번호로 해석할 수 없습니다. 예: EP1234567A1, US 2026/0123456 A1, WO2026/012345, KR 10-2026-0012345 A",
        )
    country, body, kind = m.group(1), m.group(2).strip(), m.group(3)
    digits = _SEPARATORS.sub("", body)
    if not digits.isdigit():
        raise PatentApiError(INVALID_INPUT, f"'{raw}'의 번호 부분에 숫자가 아닌 문자가 있습니다.")

    if country is None:
        # 국가코드 없이도 알아볼 수 있는 건 한국 번호(10-YYYY-NNNNNNN, 10-1234567)뿐이다.
        if digits[:2] in _KR_RIGHT_CODES and len(digits) in (9, 13):
            country = "KR"
        else:
            raise PatentApiError(
                INVALID_INPUT,
                f"'{raw}'에 국가코드가 없습니다. 앞에 국가코드를 붙여 주세요. 예: EP1234567, US2026/0123456",
            )

    if kind and ref_type == "application":
        raise PatentApiError(
            INVALID_INPUT,
            f"'{raw}'에 종류코드({kind})가 있는데 출원번호로 조회하라고 했습니다. "
            "종류코드는 공개·등록번호에 붙습니다. 둘 중 하나를 고쳐 주세요.",
        )

    if country == "KR":
        return _normalize_kr_ops(raw, digits, kind, ref_type)
    if country == "WO":
        return _normalize_wo(raw, body, digits, kind, ref_type)
    if country == "EP":
        return _normalize_ep(raw, body, digits, kind, ref_type)
    if country == "US":
        return _normalize_us(raw, body, digits, kind, ref_type)
    if country == "JP":
        return _normalize_jp(raw, body, digits, kind, ref_type)

    return OpsReference(ref_type or "publication", country, digits.lstrip("0") or "0", kind)


def _normalize_kr_ops(raw: str, digits: str, kind: str | None, ref_type: RefType | None) -> OpsReference:
    right = digits[:2]
    if right in _KR_OTHER_RIGHT_CODES:
        raise _other_right_error(raw, right)

    if len(digits) == 13 and right in _KR_RIGHT_CODES and _valid_year(digits[2:6]):
        # 10-YYYY-NNNNNNN: 출원번호와 공개번호가 같은 모양이다.
        if kind:
            if kind[0] not in ("A", "U"):
                raise PatentApiError(
                    INVALID_INPUT,
                    f"'{raw}': 10-YYYY-NNNNNNN 모양은 공개번호인데 종류코드가 {kind}입니다. "
                    "등록번호는 10-1234567 모양입니다.",
                )
            return OpsReference("publication", "KR", digits[2:], kind)
        if ref_type is None:
            raise PatentApiError(
                AMBIGUOUS_NUMBER,
                f"'{raw}'는 한국 출원번호인지 공개번호인지 모양만으로 알 수 없습니다. "
                "공개번호라면 종류코드를 붙이고(예: KR 10-2026-0012345 A), "
                "출원번호라면 number_type='application'으로 지정해 주세요. "
                "한국 출원번호로 서지를 보려면 kr_biblio를 쓰세요.",
            )
        if ref_type == "application":
            # OPS는 한국 출원번호를 docdb 'KR.20200168607.A'(특허) 형식으로만 받는다(실측).
            # 실용신안(20-)은 종류 'U'로 본다(미실측).
            return OpsReference("application", "KR", digits[2:], "A" if right == "10" else "U")
        return OpsReference(ref_type, "KR", digits[2:], None)

    if len(digits) == 9 and right in _KR_RIGHT_CODES:
        # 10-1234567: 등록번호
        if ref_type == "application":
            raise PatentApiError(
                INVALID_INPUT, f"'{raw}'는 등록번호 모양(10-1234567)입니다. 출원번호는 10-YYYY-NNNNNNN 모양입니다."
            )
        if kind and kind[0] not in ("B", "Y"):
            raise PatentApiError(INVALID_INPUT, f"'{raw}': 등록번호 모양인데 종류코드가 {kind}입니다.")
        if not kind:
            # OPS는 한국 등록번호를 종류코드 없이(epodoc) 찾지 못한다(실측). 특허 B1, 실용신안 Y1로 본다.
            return OpsReference("publication", "KR", digits, "B1" if right == "10" else "Y1", kind_assumed=True)
        return OpsReference("publication", "KR", digits, kind)

    # 이미 docdb식으로 적은 경우: KR20260012345A, KR101234567B1
    if len(digits) == 11 and _valid_year(digits[:4]):
        if not kind and ref_type is None:
            raise PatentApiError(
                AMBIGUOUS_NUMBER,
                f"'{raw}'는 출원번호인지 공개번호인지 알 수 없습니다. 종류코드를 붙이거나 number_type을 지정해 주세요.",
            )
        return OpsReference(ref_type or "publication", "KR", digits, kind)

    raise PatentApiError(
        INVALID_INPUT,
        f"'{raw}'는 한국 번호 형식이 아닙니다. 공개번호 예: KR 10-2026-0012345 A, 등록번호 예: KR 10-1234567 B1",
    )


def _normalize_wo(raw: str, body: str, digits: str, kind: str | None, ref_type: RefType | None) -> OpsReference:
    if ref_type == "application":
        raise PatentApiError(
            INVALID_INPUT, "WO 번호는 국제공개번호입니다. PCT 출원번호로는 조회하지 않습니다. 국제공개번호를 넣어 주세요."
        )
    parts = [p for p in re.split(r"[\s\-./]+", body) if p]
    if len(parts) == 2:
        year, serial = parts
        if len(year) not in (2, 4) or len(serial) > 6:
            raise PatentApiError(INVALID_INPUT, f"'{raw}'는 WO 공개번호 형식이 아닙니다. 예: WO2026/012345")
        number = _expand_wo_year(year) + serial.zfill(6)
    elif len(digits) == 10 and _valid_year(digits[:4]):
        number = digits
    elif len(digits) == 7:
        # WO 02/12345 를 띄어쓰기 없이 0212345로 적은 경우
        number = _expand_wo_year(digits[:2]) + digits[2:].zfill(6)
    else:
        raise PatentApiError(INVALID_INPUT, f"'{raw}'는 WO 공개번호 형식이 아닙니다. 예: WO2026/012345")
    return OpsReference("publication", "WO", number, kind)


def _normalize_ep(raw: str, body: str, digits: str, kind: str | None, ref_type: RefType | None) -> OpsReference:
    # EP 출원번호: 8자리 + 점 + 검증숫자(예: 26123456.7)
    m_app = re.fullmatch(r"([0-9]{8})\s*\.\s*([0-9])", body)
    if m_app or len(digits) in (8, 9) and ref_type != "publication":
        if kind:
            raise PatentApiError(INVALID_INPUT, f"'{raw}'는 EP 출원번호 모양인데 종류코드({kind})가 붙어 있습니다.")
        if ref_type is None:
            raise PatentApiError(
                AMBIGUOUS_NUMBER,
                f"'{raw}'는 EP 출원번호(8자리)로 보입니다. 출원번호로 조회하려면 number_type='application'을, "
                "공개번호라면 7자리 번호(예: EP1234567A1)를 넣어 주세요.",
            )
        app = m_app.group(1) if m_app else digits[:8]
        # OPS는 EP 출원번호를 docdb 'EP.21900938.A' 형식으로만 받는다(epodoc은 자료 없음, 실측).
        return OpsReference("application", "EP", app, "A")
    if len(digits) > 7:
        raise PatentApiError(INVALID_INPUT, f"'{raw}'는 EP 공개번호 형식(7자리)이 아닙니다. 예: EP1234567A1")
    return OpsReference(ref_type or "publication", "EP", digits.zfill(7), kind)


def _normalize_us(raw: str, body: str, digits: str, kind: str | None, ref_type: RefType | None) -> OpsReference:
    if ref_type == "application":
        # 미국 출원번호(예: 17/123,456)는 OPS에서 형식이 까다로워 그대로 넘긴다.
        return OpsReference("application", "US", digits, None)
    parts = [p for p in re.split(r"[\s\-./]+", body) if p]
    # 공개번호 2026/0123456: OPS(docdb·epodoc)는 연도 + 일련번호 6자리(앞의 0 제외)로 적는다 → US2026123456 (실측)
    if len(parts) == 2 and len(parts[0]) == 4 and _valid_year(parts[0]) and len(parts[1]) <= 7:
        return OpsReference("publication", "US", parts[0] + str(int(parts[1])).zfill(6), kind)
    if len(digits) in (10, 11) and _valid_year(digits[:4]):
        return OpsReference("publication", "US", digits[:4] + str(int(digits[4:])).zfill(6), kind)
    if len(digits) <= 8:
        # 등록번호 10,123,456 / 7654321
        return OpsReference("publication", "US", digits.lstrip("0"), kind)
    raise PatentApiError(
        INVALID_INPUT,
        f"'{raw}'는 미국 번호 형식이 아닙니다. 공개번호 예: US 2026/0123456 A1, 등록번호 예: US 10,123,456 B2",
    )


def _normalize_jp(raw: str, body: str, digits: str, kind: str | None, ref_type: RefType | None) -> OpsReference:
    parts = [p for p in re.split(r"[\s\-./]+", body) if p]
    if len(parts) == 2 and len(parts[0]) == 4 and _valid_year(parts[0]):
        return OpsReference(ref_type or "publication", "JP", parts[0] + parts[1].zfill(6), kind)
    return OpsReference(ref_type or "publication", "JP", digits, kind)


def jp_era_candidates(ref: OpsReference) -> list[OpsReference]:
    """연호 없이 적은 2000년 이전 일본 번호(연도 2자리 + 일련번호 6자리) → 연호를 붙인 후보.

    헤이세이 번호는 H01~H12(1989~2000)까지 쓰였고, 그 앞은 쇼와(S)다. 2000년부터는 서기 4자리 번호다.
    """
    if ref.country != "JP" or not (len(ref.number) == 8 and ref.number.isdigit()):
        return []
    eras = ("H", "S") if int(ref.number[:2]) <= 12 else ("S",)
    return [OpsReference(ref.ref_type, "JP", era + ref.number, ref.kind) for era in eras]


def kind_fallback(ref: OpsReference) -> OpsReference | None:
    """입력한 종류코드로 자료 없음일 때 다시 물을 '종류코드 없는'(epodoc) 번호. 다시 묻지 않을 번호면 None.

    한국은 종류코드 없이(epodoc) 찾지 못하고(실측), 출원번호·관례로 붙인 종류코드는 사용자가 넣은 게 아니라 빼지 않는다.
    """
    if not ref.kind or ref.kind_assumed or ref.ref_type != "publication" or ref.country == "KR":
        return None
    return OpsReference("publication", ref.country, ref.number, None)
