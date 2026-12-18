"""Auto-Forensics Router & Parallel Batched Structural Page Mapper across all 6 PDF Archetypes."""

from __future__ import annotations

import hashlib
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from io import BytesIO
from pathlib import Path
from typing import Any

import pymupdf as fitz

from core.universal.gemini_gateway import (
    ResilientGeminiGateway,
    make_image_part,
    make_text_part,
)
from core.universal.image_cleaner import render_fast_thumbnail
from core.universal.models import (
    DocumentArchetype,
    DocumentForensicsMap,
    LogicalQuestionUnit,
    PageDescriptor,
)

_PAGE_SCAN_SYSTEM_PROMPT = """You are a forensic exam layout analyzer for SAT, EST, ACT, and teacher PDFs.
You receive a batch of numbered page thumbnails from an exam PDF.
For EVERY page in the batch, classify its exact structural role:

1. "role":
   - "question_start": Page begins a single new question (has a visible question number badge/header like [1], 1., Q1).
   - "question_continuation": Page is a scrolled/continued view of the PREVIOUS page's question (e.g. shows the rest of the graph or options A-D without a new question number header, or repeats the same question scrolled down).
   - "multi_question_page": Page contains 2 or more distinct numbered questions on the same page (e.g. 2-column booklet or Word worksheet).
   - "answer_key": Page is an Answer Key table/list mapping question numbers to answers.
   - "cover_or_divider": Cover page, blank page, general instructions only, or section divider with no question.

2. "section_name":
   - Infer strictly from the content on the page:
     * "Reading and Writing" if literary/historical/science prose passage with grammar/comprehension choices.
     * "Math" if equations, numbers, algebra, geometry, graphs, scatterplots, or "Student-produced response directions".
     * Otherwise general section title.

3. "printed_question_numbers":
   - List of integer question numbers starting or badged on this page (e.g. [1] -> [1]; if continuation with no badge -> []; if multi-question page with 4, 5, 6 -> [4, 5, 6]; if answer_key -> []).

4. "is_cut_off_at_bottom":
   - true if the LAST question on this page (or its options A, B, C, D) is incomplete/cut off at the bottom and continues at the top of the next page.

5. "starts_with_orphan_continuation":
   - true if the TOP of this page contains leftover text/figure/options from the previous page's last question BEFORE this page's first new question number starts.

6. "has_watermark":
   - true if diagonal/repeated watermarks or inline Telegram/author tags exist.

Return ONLY valid JSON matching:
{
  "pages": [
    {
      "page_number": 57,
      "role": "question_start",
      "section_name": "Math",
      "printed_question_numbers": [1],
      "is_cut_off_at_bottom": true,
      "starts_with_orphan_continuation": false,
      "has_watermark": true,
      "notes": "Scatterplot question 1, options cut off after A"
    }
  ]
}
"""


class UniversalForensicsRouter:
    """Analyzes any teacher PDF and produces a deterministic + Vision-verified structural map."""

    def __init__(self, gateway: ResilientGeminiGateway) -> None:
        self.gateway = gateway

    def analyze_pdf(
        self,
        pdf_path: Path,
        page_range: tuple[int, int] | None = None,
        batch_size: int = 8,
    ) -> DocumentForensicsMap:
        raw_bytes = pdf_path.read_bytes()
        sha256 = hashlib.sha256(raw_bytes).hexdigest()
        doc = fitz.open(pdf_path)  # type: ignore[no-untyped-call]
        total_pages = len(doc)

        start_p = page_range[0] if page_range else 1
        end_p = min(total_pages, page_range[1]) if page_range else total_pages

        descriptors: list[PageDescriptor] = []
        total_chars = 0
        qbank_id_hits = 0
        landscape_pages = 0

        for pno in range(start_p, end_p + 1):
            page = doc[pno - 1]
            txt = page.get_text("text")  # type: ignore[no-untyped-call]
            c_len = len(txt.strip())
            total_chars += c_len
            if re.search(r"Question ID:\s*[A-Za-z0-9]+", txt):
                qbank_id_hits += 1
            w, h = round(page.rect.width), round(page.rect.height)
            if w > h * 1.25:
                landscape_pages += 1
            descriptors.append(
                PageDescriptor(
                    page_number=pno,
                    width=w,
                    height=h,
                    char_count=c_len,
                    image_count=len(page.get_images(full=True)),  # type: ignore[no-untyped-call]
                    drawing_count=len(page.get_drawings()),
                )
            )

        analyzed_count = len(descriptors)
        has_native_text = (total_chars / max(1, analyzed_count)) > 80

        if qbank_id_hits >= max(2, analyzed_count // 4):
            return self._map_native_qbank(doc, pdf_path.name, sha256, total_pages, descriptors)

        # Pre-render thumbnails on main thread (PyMuPDF safety), then run Vision batches in parallel!
        batches_payloads: list[tuple[list[int], list[dict[str, Any]]]] = []
        for b_start in range(0, len(descriptors), batch_size):
            batch = descriptors[b_start : b_start + batch_size]
            pnos = [d.page_number for d in batch]
            parts: list[dict[str, Any]] = [
                make_text_part(f"Classify these {len(batch)} consecutive PDF pages ({pnos}):")
            ]
            for d in batch:
                thumb = render_fast_thumbnail(doc, d.page_number, max_width=680)
                buf = BytesIO()
                thumb.save(buf, format="JPEG", quality=76)
                parts.append(make_text_part(f"--- PAGE {d.page_number} ---"))
                parts.append(make_image_part(buf.getvalue(), "image/jpeg"))
            batches_payloads.append((pnos, parts))

        has_watermarks = False
        desc_by_page = {d.page_number: d for d in descriptors}

        max_forensics_workers = 5 if os.environ.get("PACING_MODE", "safe").strip().lower() == "fast" else 2
        with ThreadPoolExecutor(max_workers=max_forensics_workers) as pool:
            futs = {
                pool.submit(
                    self.gateway.generate_json,
                    parts,
                    _PAGE_SCAN_SYSTEM_PROMPT,
                    "fast",
                    3072,
                    40,
                ): pnos
                for pnos, parts in batches_payloads
            }
            for done_batches, fut in enumerate(as_completed(futs), 1):
                parsed = fut.result()
                print(f"      Scanned batch {done_batches}/{len(batches_payloads)} pages {futs[fut]}", flush=True)
                for item in parsed.get("pages", []):
                    pno = int(item.get("page_number", 0))
                    if pno in desc_by_page:
                        target = desc_by_page[pno]
                        role = item.get("role", "question_start")
                        if role in (
                            "question_start",
                            "question_continuation",
                            "multi_question_page",
                            "answer_key",
                            "cover_or_divider",
                        ):
                            target.role = role
                        target.section_name = str(item.get("section_name") or "").strip()
                        target.printed_question_numbers = [
                            int(x) for x in (item.get("printed_question_numbers") or []) if str(x).isdigit()
                        ]
                        target.is_cut_off_at_bottom = bool(item.get("is_cut_off_at_bottom", False))
                        target.starts_with_orphan_continuation = bool(
                            item.get("starts_with_orphan_continuation", False)
                        )
                        target.notes = str(item.get("notes") or "")
                        if item.get("has_watermark"):
                            has_watermarks = True

        multi_q_pages = sum(1 for d in descriptors if d.role == "multi_question_page")
        if not has_native_text and landscape_pages >= analyzed_count * 0.6:
            archetype: DocumentArchetype = "bluebook_screenshot"
        elif multi_q_pages >= max(1, analyzed_count // 3):
            archetype = "two_column_booklet" if has_native_text else "scanned_paper"
        elif has_native_text:
            archetype = "single_column_doc"
        else:
            archetype = "scanned_paper"

        units, answer_key_pages = self._assign_modules_and_group_units(descriptors)

        return DocumentForensicsMap(
            filename=pdf_path.name,
            sha256=sha256,
            total_pages=total_pages,
            archetype=archetype,
            has_native_text=has_native_text,
            has_watermarks=has_watermarks,
            answer_key_pages=answer_key_pages,
            pages=descriptors,
            question_units=units,
        )

    def _assign_modules_and_group_units(
        self, descriptors: list[PageDescriptor]
    ) -> tuple[list[LogicalQuestionUnit], list[int]]:
        answer_key_pages: list[int] = []
        units: list[LogicalQuestionUnit] = []

        current_section = "General"
        current_module = 1
        prev_q_num = 0
        unit_counter = 0

        for d in descriptors:
            if d.role == "answer_key":
                answer_key_pages.append(d.page_number)
                continue
            if d.role == "cover_or_divider":
                continue

            sec = d.section_name or current_section
            if "math" in sec.lower():
                sec = "Math"
            elif "read" in sec.lower() or "writ" in sec.lower() or "english" in sec.lower():
                sec = "Reading and Writing"
            else:
                sec = current_section if current_section != "General" else "General"

            q_nums = d.printed_question_numbers
            if units and d.role != "multi_question_page":
                last_u = units[-1]
                is_same_q_badge = (
                    len(q_nums) == 1
                    and last_u.target_question_number is not None
                    and q_nums[0] == last_u.target_question_number
                    and sec == last_u.section_name
                )
                is_unbadged_cont = (d.role == "question_continuation" and not q_nums) or (
                    not q_nums and descriptors[descriptors.index(d) - 1].is_cut_off_at_bottom
                )
                if is_same_q_badge or is_unbadged_cont:
                    last_u.page_numbers.append(d.page_number)
                    d.role = "question_continuation"
                    d.section_name = last_u.section_name
                    d.module_number = last_u.module_number
                    continue

            # Booklet page-spill linker: if this multi-question page starts with leftover options/body from the
            # previous page's last question (or previous page was cut_off_at_bottom), attach this page to units[-1]!
            if (
                units
                and (d.starts_with_orphan_continuation or descriptors[max(0, descriptors.index(d) - 1)].is_cut_off_at_bottom)
                and d.page_number not in units[-1].page_numbers
                and units[-1].section_name == sec
                and q_nums
                and (units[-1].target_question_number is None or q_nums[0] != units[-1].target_question_number)
            ):
                units[-1].page_numbers.append(d.page_number)

            first_q = q_nums[0] if q_nums else None
            if sec != current_section and current_section != "General":
                current_section = sec
                current_module = 1
                prev_q_num = 0
            else:
                current_section = sec
                if first_q is not None and prev_q_num >= 5 and first_q < prev_q_num:
                    current_module += 1

            d.section_name = current_section
            d.module_number = current_module

            if d.role == "multi_question_page" and len(q_nums) > 1:
                for slot_idx, qn in enumerate(q_nums):
                    unit_counter += 1
                    prev_q_num = qn
                    units.append(
                        LogicalQuestionUnit(
                            unit_id=f"U{unit_counter:03d}",
                            section_name=current_section,
                            module_number=current_module,
                            target_question_number=qn,
                            page_numbers=[d.page_number],
                            multi_question_slot_index=slot_idx,
                        )
                    )
            else:
                unit_counter += 1
                if first_q is not None:
                    prev_q_num = first_q
                else:
                    prev_q_num += 1
                    first_q = prev_q_num
                units.append(
                    LogicalQuestionUnit(
                        unit_id=f"U{unit_counter:03d}",
                        section_name=current_section,
                        module_number=current_module,
                        target_question_number=first_q,
                        page_numbers=[d.page_number],
                    )
                )

        return units, answer_key_pages

    def _map_native_qbank(
        self,
        doc: fitz.Document,
        filename: str,
        sha256: str,
        total_pages: int,
        descriptors: list[PageDescriptor],
    ) -> DocumentForensicsMap:
        units: list[LogicalQuestionUnit] = []
        q_idx = 0
        for d in descriptors:
            txt = doc[d.page_number - 1].get_text("text")  # type: ignore[no-untyped-call]
            if re.search(r"Question ID:\s*([A-Za-z0-9]+)", txt):
                q_idx += 1
                d.role = "question_start"
                d.section_name = "Math"
                d.printed_question_numbers = [q_idx]
                units.append(
                    LogicalQuestionUnit(
                        unit_id=f"U{q_idx:03d}",
                        section_name="Math",
                        module_number=1,
                        target_question_number=q_idx,
                        page_numbers=[d.page_number],
                    )
                )
            elif units:
                d.role = "question_continuation"
                units[-1].page_numbers.append(d.page_number)

        return DocumentForensicsMap(
            filename=filename,
            sha256=sha256,
            total_pages=total_pages,
            archetype="questionbank_native",
            has_native_text=True,
            has_watermarks=False,
            answer_key_pages=[],
            pages=descriptors,
            question_units=units,
        )
