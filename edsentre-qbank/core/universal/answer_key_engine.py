"""Universal Answer Key Extractor, Header-Typo Auto-Healer, and Math Equivalence Engine."""

from __future__ import annotations

import re
from fractions import Fraction
from io import BytesIO

import pymupdf as fitz

from core.universal.gemini_gateway import (
    ResilientGeminiGateway,
    make_image_part,
    make_text_part,
)
from core.universal.image_cleaner import (
    clean_watermark_and_whiten,
    extract_high_res_page_image,
)

_ANSWER_KEY_PROMPT = """You are a forensic academic Answer Key parser for SAT, EST, ACT, and teacher exams.
Extract EVERY answer column/table on this page in strict reading order (left-to-right, top-to-bottom).

CRITICAL RULES:
1. Ignore all diagonal/grey/pink watermarks (such as @JohannesKP).
2. Read numbers, fractions (e.g. 7/6, -3/4), decimals (e.g. 11.25, 0.38, 23.25), and letters (A, B, C, D) with 100% precision.
3. Preserve each column/block SEPARATELY in the exact left-to-right order it appears on the page — EVEN IF two columns accidentally have the exact same printed header title!
4. Normalize section_name to "Reading and Writing", "Math", or "General".

Return ONLY valid JSON matching:
{
  "blocks": [
    {
      "column_order": 1,
      "raw_header": "Section 2 Module 1 Math",
      "section_name": "Math",
      "printed_module_number": 1,
      "answers": [
        {"q": 1, "ans": "A"},
        {"q": 4, "ans": "75"},
        {"q": 21, "ans": "7/6"}
      ]
    }
  ]
}
"""


def make_answer_slot_key(section_name: str, module_number: int, question_number: int) -> str:
    sec_norm = (
        "Math"
        if "math" in section_name.lower()
        else (
            "Reading and Writing"
            if ("read" in section_name.lower() or "writ" in section_name.lower())
            else section_name.strip() or "General"
        )
    )
    return f"{sec_norm}::M{module_number}::Q{question_number}"


def lookup_answer_in_map(
    answer_key_map: dict[str, str],
    section_name: str,
    module_number: int,
    question_number: int,
) -> str | None:
    """Finds exact section+module+question key, with single-subject General fallback."""
    exact = make_answer_slot_key(section_name, module_number, question_number)
    if exact in answer_key_map:
        return answer_key_map[exact]
    gen = f"General::M{module_number}::Q{question_number}"
    if gen in answer_key_map:
        return answer_key_map[gen]
    # If the entire answer key has only 1 distinct section prefix, match by M+Q directly
    prefixes = {k.split("::", 1)[0] for k in answer_key_map}
    if len(prefixes) == 1:
        only_sec = next(iter(prefixes))
        return answer_key_map.get(f"{only_sec}::M{module_number}::Q{question_number}")
    return None


def normalize_math_value(raw: str | None) -> float | None:
    """Deterministic numerical normalizer matching PostgreSQL normalize_math_answer()."""
    if raw is None:
        return None
    s = raw.strip()
    if not s:
        return None
    s = s.strip("$").strip()
    s = s.replace("−", "-").replace("–", "-").replace("—", "-").replace(",", "")
    s = re.sub(r"\\frac\{([^{}]+)\}\{([^{}]+)\}", r"\1/\2", s)
    s = re.sub(r"\s+", "", s)

    if re.fullmatch(r"-?\d+(\.\d+)?/-?\d+(\.\d+)?", s):
        num_s, den_s = s.split("/", 1)
        den = float(den_s)
        if den == 0:
            return None
        return float(num_s) / den

    if re.fullmatch(r"-?(\d+(\.\d*)?|\.\d+)", s):
        return float(s)

    try:
        return float(Fraction(s))
    except (ValueError, ZeroDivisionError):
        return None


def answers_are_equivalent(ans_a: str | None, ans_b: str | None, tolerance: float = 1e-3) -> bool:
    """Checks exact MCQ equivalence or mathematical equivalence (e.g. 7/6 == 1.1667, .38 == 0.38)."""
    if not ans_a or not ans_b:
        return False
    a_clean = ans_a.strip().strip("$").strip()
    b_clean = ans_b.strip().strip("$").strip()

    a_parts = [
        p.strip() for p in re.split(r"\s+or\s+|;|(?<!\d),(?!\d)", a_clean, flags=re.IGNORECASE) if p.strip()
    ]
    b_parts = [
        p.strip() for p in re.split(r"\s+or\s+|;|(?<!\d),(?!\d)", b_clean, flags=re.IGNORECASE) if p.strip()
    ]

    for pa in a_parts:
        for pb in b_parts:
            if pa.upper() == pb.upper():
                return True
            if (
                len(pa) <= 2
                and len(pb) <= 2
                and pa[0].upper() == pb[0].upper()
                and pa[0].upper() in "ABCD"
            ):
                return True
            na = normalize_math_value(pa)
            nb = normalize_math_value(pb)
            if na is not None and nb is not None and abs(na - nb) <= max(tolerance, 0.0015):
                return True
    return False


class UniversalAnswerKeyEngine:
    """Extracts and auto-heals embedded or external Answer Keys."""

    def __init__(self, gateway: ResilientGeminiGateway) -> None:
        self.gateway = gateway

    def extract_from_pdf_pages(
        self,
        doc: fitz.Document,
        answer_key_pages: list[int],
    ) -> tuple[dict[str, str], list[str]]:
        answer_map: dict[str, str] = {}
        anomalies: list[str] = []
        seen_section_modules: dict[str, set[int]] = {}

        for pno in answer_key_pages:
            raw_im = extract_high_res_page_image(doc, pno)
            clean_im = clean_watermark_and_whiten(raw_im, preserve_faint_strokes=True)

            buf_raw = BytesIO()
            raw_im.save(buf_raw, format="JPEG", quality=90)
            buf_clean = BytesIO()
            clean_im.save(buf_clean, format="PNG")

            parsed = self.gateway.generate_json(
                parts=[
                    make_text_part(
                        f"Extract all Answer Key columns from page {pno} (original + watermark-cleaned view):"
                    ),
                    make_image_part(buf_raw.getvalue(), "image/jpeg"),
                    make_image_part(buf_clean.getvalue(), "image/png"),
                ],
                system_instruction=_ANSWER_KEY_PROMPT,
                tier="fast",
                max_output_tokens=4096,
            )

            for block in parsed.get("blocks", []):
                sec_raw = str(block.get("section_name") or "General")
                sec = (
                    "Math"
                    if "math" in sec_raw.lower()
                    else (
                        "Reading and Writing"
                        if ("read" in sec_raw.lower() or "writ" in sec_raw.lower())
                        else sec_raw
                    )
                )
                mod = int(block.get("printed_module_number") or 1)
                seen_mods = seen_section_modules.setdefault(sec, set())

                if mod in seen_mods:
                    new_mod = max(seen_mods) + 1
                    anomalies.append(
                        f"Page {pno}: Auto-healed duplicate Answer Key header '{block.get('raw_header')}' "
                        f"from Module {mod} -> Module {new_mod}"
                    )
                    mod = new_mod
                seen_mods.add(mod)

                for item in block.get("answers", []):
                    q_num = int(item.get("q", 0))
                    ans_val = str(item.get("ans", "")).strip()
                    if q_num > 0 and ans_val:
                        slot = make_answer_slot_key(sec, mod, q_num)
                        answer_map[slot] = ans_val

        return answer_map, anomalies
