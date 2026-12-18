"""Hybrid Vision LaTeX Reconstructor + Self-Healing Independent Verifier."""

from __future__ import annotations

import json
import os
import re
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from io import BytesIO
from pathlib import Path
from typing import Any

import pymupdf as fitz
from PIL import Image

from core.universal.answer_key_engine import (
    answers_are_equivalent,
    lookup_answer_in_map,
    make_answer_slot_key,
)
from core.universal.gemini_gateway import (
    ResilientGeminiGateway,
    make_image_part,
    make_text_part,
)
from core.universal.image_cleaner import (
    clean_watermark_and_whiten,
    crop_normalized_bbox,
    extract_high_res_page_image,
    save_png,
)
from core.universal.models import (
    AnswerVerificationStatus,
    BoundingBox,
    DocumentForensicsMap,
    ExtractedOption,
    LogicalQuestionUnit,
    ReconstructedExamDocument,
    ReconstructedQuestion,
)

_RECONSTRUCT_SYSTEM_PROMPT = """You are a Principal Standardized-Exam Reconstructor & Mathematical Verifier (SAT / EST / ACT).
You are given 1 or more high-resolution page images representing ONE target exam question.

STRICT RECONSTRUCTION LAWS:
1. STRIP ALL NOISE & UI CLUTTER:
   - Ignore all diagonal/repeated watermarks (e.g. @JohannesKP) AND inline Telegram/channel/author watermarks (e.g. `[Tg:@abusat 760]`, `Tg: DigitSAT`, author names/phone numbers in headers/footers, ExamView `____` answer blanks, `ID: A`, `Name: ___ Class: ___`).
   - Ignore Bluebook header/footer ("Mark for Review", "[ABC]", dashed dividers, right-side option elimination icons).
   - Ignore the left-side "Student-produced response directions" instruction panel & its Examples table!
   - Ignore any open Desmos Calculator window/overlay covering part of the screen!
   - Ignore black text-selection highlights or pre-selected option boxes/circles left by a previous user (NEVER copy pre-selected status; record "preselected_answer_ignored" or "desmos_overlay_ignored" or "text_highlight_cleaned" in detected_anomalies).
   - If 2 consecutive pages are given (either scrolled screenshots OR a multi-question booklet question whose options/body spilled onto the top of the next page), merge ONLY the target question seamlessly into ONE complete question!
   - In 2-column option grids (like ExamView `a. ... c. ... / b. ... d. ...`), ALWAYS normalize and sort option keys strictly as uppercase `A`, `B`, `C`, `D`!

2. VERBATIM TRANSCRIPTION & PURE LATEX FORMATTING:
   - STRICT VERBATIM LAW: Transcribe the exact printed wording of the question and options word-for-word in the exact printed order (if a standalone equation appears ABOVE the text, keep it ABOVE the text; if inline, keep it inline). NEVER paraphrase, rewrite, reorder sentences, or invent introductory filler phrases like "The system of equations is given by:" or "The equation is given by:".
   - Preserve exact mathematical vertex/prime notation and conjunctions (e.g., `$P$, $Q$, $R$, and $S$ correspond to $P'$, $Q'$, $R'$, and $S'$`).
   - Wrap EVERY inline mathematical expression, variable ($x$, $y$, $a$), number with units/degrees ($45^\\circ$), inequality ($0 \\le x \\le 6$), fraction ($\\frac{7}{10}$), root ($\\sqrt[3]{n^4}$), or prime notation ($P'Q'R'S'$) in single dollar signs `$...$`.
   - Keep plain English prose units (like "centimeters", "grams", "miles") OUTSIDE `$...$` as normal text.
   - Wrap standalone centered equations in `$$...$$` on their own line inside `stem_latex`.
   - For Reading/Writing questions with a reading passage on the left/top and a question prompt on the right/bottom: put the reading passage in `passage_latex`, and the question prompt in `stem_latex`. For Math questions, leave `passage_latex` empty `""` and put the entire math problem in `stem_latex`.
   - Do NOT duplicate a graph or data table as ASCII text inside `stem_latex` if you set `has_visual = true` — `cleaned_figure_path` will render the crisp table/graph image right above `stem_latex`!
   - For `multiple_choice`: extract all 4 options A, B, C, D. Do NOT prefix `text` with "A)" — put ONLY the option content (e.g. `"$y = 3.3 - 1.6x$"`). Pay extreme attention to minus `-` vs plus `+` signs under watermarks!
   - For `grid_in` (Student-produced response / numerical entry box with "Answer Preview:" and NO A-D options): set `question_type = "grid_in"` and `options = []`.

3. PRECISION VISUAL BOUNDING BOXES (0..1000 normalized [ymin, xmin, ymax, xmax]):
   - Set `has_visual = true` ONLY if the question itself contains an essential graph, scatterplot, parabola, dot plot, geometric figure, or data table.
   - NEVER set `has_visual = true` for plain equations or for the left-side "Student-produced response directions" example table!
   - `visual_page_index`: 0-based index into the provided images for this question where the graph/table is most complete and uncut. CRITICAL MULTI-PAGE SCROLL RULE: When 2 images are given for ONE scrolled question (Image 0 = TOP/FIRST page, Image 1 = SCROLLED CONTINUATION), if the graph/table appears on Image 0, you MUST set `visual_page_index = 0` and compute `visual_bbox` on Image 0 — NEVER pick Image 1 where the top of the graph is scrolled off-screen!
   - `visual_bbox`: `[ymin, xmin, ymax, xmax]` enclosing the ENTIRE graph (including top arrowhead, top `y` axis label, all tick numbers, bottom `x` axis label, and any centered axis title below the axis such as "Orbital period (days)") or the complete data table (including every row down to the bottom border) — EXCLUDING the Bluebook "Mark for Review" / "[ABC]" header bar, the dashed divider line, the question paragraph, and options A-D!
   - `question_crop_bbox`: `[ymin, xmin, ymax, xmax]` on the best page enclosing the clean question stem + options (excluding top "Mark for Review" bar, left SPR directions, and Desmos overlay).

4. INDEPENDENT STEP-BY-STEP SOLVING:
   - Solve the reconstructed question independently step-by-step (`ai_solution_steps`).
   - Output `ai_solved_answer`: `"A"`, `"B"`, `"C"`, or `"D"` for MCQ; or exact simplified integer/decimal/fraction (e.g. `"75"`, `"11.25"`, `"7/6"`) for `grid_in`.

Return ONLY valid JSON matching:
{
  "printed_question_number": 1,
  "question_type": "multiple_choice",
  "passage_latex": "",
  "stem_latex": "...",
  "options": [
    {"key": "A", "text": "..."},
    {"key": "B", "text": "..."},
    {"key": "C", "text": "..."},
    {"key": "D", "text": "..."}
  ],
  "has_visual": false,
  "visual_type": "none",
  "visual_description": "",
  "visual_page_index": 0,
  "visual_bbox": null,
  "question_crop_page_index": 0,
  "question_crop_bbox": [140, 220, 650, 750],
  "ai_solution_steps": "...",
  "ai_solved_answer": "A",
  "detected_anomalies": []
}
"""

_TIE_BREAKER_SYSTEM_PROMPT = """You are a Senior Forensic Exam Tie-Breaker Auditor.
An initial fast extraction + solver produced an answer that DISAGREES with the PDF's Answer Key (or produced duplicate options).
Carefully inspect the raw high-resolution image AND any zoomed watermark-cleaned figure crop pixel-by-pixel (especially minus signs `-` vs `+`, exponents, fractions, decimal points, inequality signs, radical indices, and graph coordinates!).

CRITICAL GRAPH VERIFICATION RULE:
- When reading a line or curve on a graph, pick TWO explicit grid intersection points $(x_1, y_1)$ and $(x_2, y_2)$ directly from the numbered axes (pay attention to which quadrant the points are in: bottom-left is $(-x, -y)$, top-right is $(+x, +y)$!) and compute slope $m = (y_2 - y_1)/(x_2 - x_1)$ algebraically!

1. Re-solve the problem with deep mathematical care!
2. If ANY character/sign/option/number was misread in `stem_latex` or `options`, FIX IT so the LaTeX matches the image 100%, and set `"was_misread_fixed": true`.
3. If `stem_latex` and `options` ALREADY match the image 100% and your careful mathematical re-solve NOW agrees with the Answer Key, update `ai_solved_answer` & `ai_solution_steps` and set `"was_misread_fixed": false`.
4. Only if the PDF's Answer Key itself is genuinely mathematically wrong, output your proven answer in `ai_solved_answer`.

Return ONLY valid JSON with the exact same schema plus `"was_misread_fixed": true | false`.
"""


def sanitize_latex_text(text: str) -> str:
    """Normalizes currency dollar escapes (e.g. $\\$$530$, $\\$530$, $\\$$1,250$,$) to canonical \\$530 outside math spans."""
    if not text:
        return ""
    s = text.strip()
    # Replace HTML break tags and literal '\n' text escapes
    s = re.sub(r"<br\s*/?>", "\n\n", s, flags=re.IGNORECASE)
    s = s.replace("\\n", "\n")
    # Fix malformed currency patterns like $\$$1,250$,$ or $\$$530$ or $\$530$ or $\\$1,250
    s = re.sub(r"\$\\\$+\$?\s*([0-9][0-9,\.]*)\$,\$", r"\\$\1,", s)
    s = re.sub(r"\$\\\$+\$?\s*([0-9][0-9,\.]*)\$", r"\\$\1", s)
    s = re.sub(r"\$\\+\$\s*([0-9][0-9,\.]*)", r"\\$\1", s)
    # Escape bare prose currency ($950, $50, $1,250.50) BEFORE math_span_re so two prices on the
    # same line (e.g. "$950, plus $50 for each") are never swallowed as a single $...$ math span!
    s = re.sub(
        r"(?<!\\)(?<!\$)\$(?!\$)([0-9][0-9,]*(?:\.[0-9]+)?)(?=\s+(?:[A-Za-z]{2,}|a\s+[A-Za-z])|,\s+[A-Za-z]|[.;:!?)\]]|\s*$)",
        r"\\$\1",
        s,
    )
    # Match true unescaped math spans (?<!\\)\$ ... (?<!\\)\$
    math_span_re = re.compile(r"(\$\$[\s\S]+?\$\$|(?<!\\)\$(?:\\.|[^$\\\n])+?(?<!\\)\$)")
    out_parts: list[str] = []
    last_idx = 0
    for m in math_span_re.finditer(s):
        plain = s[last_idx : m.start()]
        # Escape any bare unescaped $530 in plain text
        plain = re.sub(r"(?<!\\)\$([0-9][0-9,\.]*)", r"\\$\1", plain)
        out_parts.append(plain)
        out_parts.append(m.group(0))
        last_idx = m.end()
    tail = s[last_idx:]
    tail = re.sub(r"(?<!\\)\$([0-9][0-9,\.]*)", r"\\$\1", tail)
    out_parts.append(tail)
    return "".join(out_parts)


def strip_duplicate_markdown_table(text: str) -> str:
    """Removes duplicate Markdown pipe tables or LaTeX tabular blocks when a figure crop is attached."""
    if not text:
        return ""
    # Remove LaTeX \begin{tabular}...\end{tabular} blocks
    cleaned = re.sub(
        r"\$\$?\s*\\begin\{(?:tabular|array)\}[\s\S]*?\\end\{(?:tabular|array)\}\s*\$\$?",
        "",
        text,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"\\begin\{tabular\}[\s\S]*?\\end\{tabular\}",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    # Remove Markdown pipe tables (contiguous lines starting/containing | with a |---| separator row)
    lines = cleaned.splitlines()
    out_lines: list[str] = []
    i = 0
    n = len(lines)
    sep_re = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")
    while i < n:
        if "|" in lines[i] and i + 1 < n and sep_re.match(lines[i + 1]):
            i += 2
            while i < n and "|" in lines[i] and lines[i].strip():
                i += 1
            continue
        out_lines.append(lines[i])
        i += 1
    result = "\n".join(out_lines)
    result = re.sub(r"\n{3,}", "\n\n", result).strip()
    return result


def _parse_bbox(raw: Any) -> BoundingBox | None:
    if isinstance(raw, list) and len(raw) == 4:
        try:
            b = BoundingBox(
                ymin=max(0, min(1000, round(float(raw[0])))),
                xmin=max(0, min(1000, round(float(raw[1])))),
                ymax=max(0, min(1000, round(float(raw[2])))),
                xmax=max(0, min(1000, round(float(raw[3])))),
            )
            return b if b.is_valid() else None
        except (TypeError, ValueError):
            return None
    if isinstance(raw, dict):
        try:
            b = BoundingBox(
                ymin=int(raw["ymin"]),
                xmin=int(raw["xmin"]),
                ymax=int(raw["ymax"]),
                xmax=int(raw["xmax"]),
            )
            return b if b.is_valid() else None
        except (KeyError, TypeError, ValueError):
            return None
    return None


class UniversalHybridReconstructor:
    """End-to-end Hybrid LaTeX + Clean Diagram Crop + Self-Healing Verifier."""

    def __init__(self, gateway: ResilientGeminiGateway) -> None:
        self.gateway = gateway

    def reconstruct_all(
        self,
        pdf_path: Path,
        forensics: DocumentForensicsMap,
        answer_key_map: dict[str, str],
        output_dir: Path,
        section_filter: str | None = None,
        max_workers: int | None = None,
        checkpoint_file: Path | None = None,
        progress_callback: Callable[[int, int, ReconstructedQuestion], None] | None = None,
    ) -> ReconstructedExamDocument:
        output_dir.mkdir(parents=True, exist_ok=True)
        figures_dir = output_dir / "figures"
        fallbacks_dir = output_dir / "fallbacks"
        evidence_dir = output_dir / "evidence"

        units = forensics.question_units
        if section_filter and section_filter.strip().lower() != "all":
            sf = section_filter.strip().lower()
            units = [u for u in units if sf in u.section_name.lower()]

        # Respect PACING_MODE to prevent 429 RPM bursts on free Gemini tier
        if max_workers is None:
            mode = os.environ.get("PACING_MODE", "safe").strip().lower()
            max_workers = 6 if mode == "fast" else 2

        results_by_idx: dict[int, ReconstructedQuestion] = {}
        ckpt_lock = threading.Lock()

        # Resume any previously completed units from checkpoint_file (0 extra AI calls!)
        if checkpoint_file is not None and checkpoint_file.exists():
            try:
                raw_ckpt = json.loads(checkpoint_file.read_text(encoding="utf-8"))
                for key_str, q_dict in raw_ckpt.items():
                    q_obj = ReconstructedQuestion.model_validate(q_dict)
                    results_by_idx[int(key_str)] = q_obj
            except (OSError, json.JSONDecodeError, TypeError, ValueError):
                results_by_idx.clear()

        doc = fitz.open(pdf_path)  # type: ignore[no-untyped-call]
        needed_pages = sorted(
            {
                p
                for idx, u in enumerate(units, 1)
                if idx not in results_by_idx
                for p in u.page_numbers
            }
        )
        page_images: dict[int, Image.Image] = {}
        evidence_paths: dict[int, str] = {}
        for pno in needed_pages:
            im = extract_high_res_page_image(doc, pno)
            page_images[pno] = im
            ev_dest = evidence_dir / f"page_{pno:03d}.jpg"
            ev_dest.parent.mkdir(parents=True, exist_ok=True)
            im.save(ev_dest, format="JPEG", quality=85)
            evidence_paths[pno] = f"evidence/page_{pno:03d}.jpg"

        total_u = len(units)
        done_u = len(results_by_idx)

        def _persist_checkpoint(g_idx: int, q_res: ReconstructedQuestion) -> None:
            if checkpoint_file is None:
                return
            checkpoint_file.parent.mkdir(parents=True, exist_ok=True)
            with ckpt_lock:
                existing: dict[str, Any] = {}
                if checkpoint_file.exists():
                    try:
                        existing = json.loads(checkpoint_file.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError, TypeError, ValueError):
                        existing = {}
                existing[str(g_idx)] = q_res.model_dump()
                tmp_file = checkpoint_file.with_suffix(".tmp")
                tmp_file.write_text(json.dumps(existing, ensure_ascii=False), encoding="utf-8")
                tmp_file.replace(checkpoint_file)

        pending_entries = [
            (idx + 1, unit)
            for idx, unit in enumerate(units)
            if (idx + 1) not in results_by_idx
        ]

        if pending_entries:
            with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
                future_map = {
                    pool.submit(
                        self._process_single_unit,
                        g_idx,
                        unit,
                        [page_images[p] for p in unit.page_numbers],
                        [evidence_paths[p] for p in unit.page_numbers],
                        answer_key_map,
                        figures_dir,
                        fallbacks_dir,
                        output_dir,
                    ): g_idx
                    for g_idx, unit in pending_entries
                }
                for fut in as_completed(future_map):
                    g_idx = future_map[fut]
                    q_res = fut.result()
                    results_by_idx[g_idx] = q_res
                    _persist_checkpoint(g_idx, q_res)
                    done_u += 1
                    if progress_callback is not None:
                        progress_callback(done_u, total_u, q_res)
                    print(
                        f"      [{done_u:02d}/{total_u:02d}] {q_res.section_name} M{q_res.module_number} Q{q_res.question_number:02d} "
                        f"(pages {q_res.source_pages}) -> {q_res.verification_status} "
                        f"[key={q_res.answer_from_key}, ai={q_res.ai_solved_answer}]"
                        f"{' +FIG' if q_res.has_visual else ''}",
                        flush=True,
                    )

        ordered_questions = [results_by_idx[i] for i in sorted(results_by_idx.keys())]

        verified = sum(
            1 for q in ordered_questions if q.verification_status in ("verified_match", "healed_match")
        )
        healed = sum(1 for q in ordered_questions if q.verification_status == "healed_match")
        conflicts = sum(1 for q in ordered_questions if q.verification_status == "conflict_flagged")
        with_figures = sum(1 for q in ordered_questions if q.has_visual and q.cleaned_figure_path)
        grid_ins = sum(1 for q in ordered_questions if q.question_type == "grid_in")
        multi_page = sum(1 for q in ordered_questions if len(q.source_pages) > 1)

        total_q = len(ordered_questions)
        summary: dict[str, int | float | str] = {
            "total_questions": total_q,
            "verified_matches": verified,
            "healed_matches": healed,
            "conflicts_flagged": conflicts,
            "with_cleaned_figures": with_figures,
            "grid_in_count": grid_ins,
            "multiple_choice_count": total_q - grid_ins,
            "multi_page_merged_count": multi_page,
            "verified_accuracy_percent": round(100.0 * verified / max(1, total_q), 2),
        }

        return ReconstructedExamDocument(
            forensics=forensics,
            answer_key_map=answer_key_map,
            questions=ordered_questions,
            accuracy_summary=summary,
        )

    def _process_single_unit(
        self,
        global_index: int,
        unit: LogicalQuestionUnit,
        images: list[Image.Image],
        raw_ev_rel_paths: list[str],
        answer_key_map: dict[str, str],
        figures_dir: Path,
        fallbacks_dir: Path,
        output_dir: Path,
    ) -> ReconstructedQuestion:
        target_hint = (
            f"Focus STRICTLY AND ONLY on Question #{unit.target_question_number} (across page(s) {unit.page_numbers}; if it starts near the bottom of page {unit.page_numbers[0]} and continues at the top of page {unit.page_numbers[-1]}, merge both parts of Question #{unit.target_question_number} ONLY and ignore other numbered questions!)."
            if unit.multi_question_slot_index is not None and unit.target_question_number
            else (
                f"Reconstruct the single question across these {len(images)} image(s) "
                f"(Section: {unit.section_name}, Module {unit.module_number}, expected Q#{unit.target_question_number})."
            )
        )

        img_parts: list[dict[str, Any]] = [make_text_part(target_hint)]
        for i, im in enumerate(images):
            buf = BytesIO()
            im.save(buf, format="JPEG", quality=92)
            role_note = ""
            if len(images) > 1 and unit.multi_question_slot_index is None:
                role_note = (
                    " — TOP/FIRST PAGE (use this page for visual_page_index=0 if figure is here)"
                    if i == 0
                    else " — SCROLLED CONTINUATION (top of figure may be clipped)"
                )
            img_parts.append(make_text_part(f"Image {i} (PDF Page {unit.page_numbers[i]}{role_note}):"))
            img_parts.append(make_image_part(buf.getvalue(), "image/jpeg"))

        parsed = self.gateway.generate_json(
            parts=img_parts,
            system_instruction=_RECONSTRUCT_SYSTEM_PROMPT,
            tier="fast",
            max_output_tokens=4096,
            timeout_sec=65,
        )

        q_num = int(unit.target_question_number or parsed.get("printed_question_number") or global_index)
        slot_key = make_answer_slot_key(unit.section_name, unit.module_number, q_num)
        key_ans = lookup_answer_in_map(answer_key_map, unit.section_name, unit.module_number, q_num)

        ai_ans = str(parsed.get("ai_solved_answer") or "").strip() or None
        options = [
            ExtractedOption(
                key=str(o.get("key", "")).strip(),
                text=sanitize_latex_text(str(o.get("text", "")).strip()),
            )
            for o in (parsed.get("options") or [])
            if str(o.get("key", "")).strip()
        ]
        opt_texts = [o.text for o in options]
        has_dup_options = len(opt_texts) > 1 and len(set(opt_texts)) < len(opt_texts)

        anomalies: list[str] = [str(a) for a in (parsed.get("detected_anomalies") or [])]
        if len(unit.page_numbers) > 1 and "scrolled_multi_page_merged" not in anomalies:
            anomalies.append("scrolled_multi_page_merged")

        status: AnswerVerificationStatus = "missing"
        final_ans: str | None = None
        if key_ans and ai_ans and answers_are_equivalent(key_ans, ai_ans) and not has_dup_options:
            status = "verified_match"
            final_ans = key_ans
        elif key_ans or has_dup_options:
            # Escalate to Deep Tier (gemini-3.8-flash / gemini-3.6-flash) for Self-Healing Tie-Breaker!
            tie_parts: list[dict[str, Any]] = [
                make_text_part(
                    f"Initial fast pass produced:\n{json.dumps(parsed, ensure_ascii=False)}\n"
                    f"Official Answer Key for {slot_key} says: '{key_ans}'. "
                    f"Duplicate options detected: {has_dup_options}.\n"
                    "Inspect every minus sign, exponent, fraction, digit, and graph coordinate carefully and re-solve!"
                ),
                *img_parts[1:],
            ]
            seed_vb = _parse_bbox(parsed.get("visual_bbox"))
            if parsed.get("has_visual") and seed_vb is not None:
                vp_idx = min(len(images) - 1, max(0, int(parsed.get("visual_page_index") or 0)))
                zoomed_fig = crop_normalized_bbox(
                    images[vp_idx], seed_vb, clean_watermarks=True, smart_figure_snap=True
                )
                z_buf = BytesIO()
                zoomed_fig.save(z_buf, format="PNG")
                tie_parts.append(make_text_part("Zoomed Watermark-Cleaned Figure Crop:"))
                tie_parts.append(make_image_part(z_buf.getvalue(), "image/png"))

            tie_parsed = self.gateway.generate_json(
                parts=tie_parts,
                system_instruction=_TIE_BREAKER_SYSTEM_PROMPT,
                tier="deep",
                max_output_tokens=4096,
                timeout_sec=55,
            )
            parsed = tie_parsed
            ai_ans = str(parsed.get("ai_solved_answer") or "").strip() or ai_ans
            options = [
                ExtractedOption(
                    key=str(o.get("key", "")).strip(),
                    text=sanitize_latex_text(str(o.get("text", "")).strip()),
                )
                for o in (parsed.get("options") or [])
                if str(o.get("key", "")).strip()
            ]
            if key_ans and ai_ans and answers_are_equivalent(key_ans, ai_ans):
                status = "healed_match" if tie_parsed.get("was_misread_fixed") else "verified_match"
                final_ans = key_ans
                anomalies.append("deep_tier_verified_healed")
            elif key_ans:
                status = "conflict_flagged"
                final_ans = key_ans
                anomalies.append(f"answer_key_conflict(key={key_ans}, solver={ai_ans})")
            else:
                status = "solver_only"
                final_ans = ai_ans
        # Dual-verification for solver-only visual/statement questions when no Answer Key is present
        elif ai_ans:
            needs_deep_verify = bool(
                parsed.get("has_visual")
                or "I." in str(parsed.get("stem_latex") or "")
                or "II." in str(parsed.get("stem_latex") or "")
            )
            if needs_deep_verify:
                verify_prompt = make_text_part(
                    "Verify the geometry/math step-by-step on this question (no official Answer Key is provided).\n"
                    f"Initial fast pass extracted:\n{json.dumps(parsed, ensure_ascii=False)}\n"
                    "Double check alternate/corresponding/supplementary angles on parallel lines carefully and fix stem/options/ai_solved_answer if needed. Set was_misread_fixed=false if text was fine."
                )
                try:
                    verify_parsed = self.gateway.generate_json(
                        parts=[verify_prompt, *img_parts[1:]],
                        system_instruction=_TIE_BREAKER_SYSTEM_PROMPT,
                        tier="deep",
                        max_output_tokens=4096,
                        timeout_sec=50,
                    )
                    if verify_parsed.get("stem_latex"):
                        parsed = verify_parsed
                        ai_ans = str(parsed.get("ai_solved_answer") or "").strip() or ai_ans
                        options = [
                            ExtractedOption(
                                key=str(o.get("key", "")).strip(),
                                text=sanitize_latex_text(str(o.get("text", "")).strip()),
                            )
                            for o in (parsed.get("options") or [])
                            if str(o.get("key", "")).strip()
                        ]
                        anomalies.append("no_key_deep_verified")
                except (RuntimeError, ValueError):
                    anomalies.append("no_key_needs_teacher_review")
            status = "solver_only"
            final_ans = ai_ans
        else:
            final_ans = None

        q_type_raw = str(parsed.get("question_type") or "multiple_choice").lower()
        q_type = (
            "grid_in"
            if q_type_raw == "grid_in" or not options
            else ("true_false" if q_type_raw == "true_false" else "multiple_choice")
        )

        has_visual = bool(parsed.get("has_visual"))
        v_type_raw = str(parsed.get("visual_type") or "none").lower()
        v_type = (
            v_type_raw
            if v_type_raw in ("graph", "geometry", "table_figure", "diagram")
            else ("diagram" if has_visual else "none")
        )
        v_bbox = _parse_bbox(parsed.get("visual_bbox"))
        v_page_idx = min(len(images) - 1, max(0, int(parsed.get("visual_page_index") or 0)))

        # Deterministic multi-page scroll guard: if the model picked a scrolled continuation page
        # (v_page_idx > 0) where the figure touches the top edge (ymin <= 45, i.e. clipped by scroll),
        # re-locate the complete uncut figure on Image 0!
        if (
            has_visual
            and v_bbox is not None
            and len(images) > 1
            and unit.multi_question_slot_index is None
            and v_page_idx > 0
            and v_bbox.ymin <= 45
        ):
            try:
                buf0 = BytesIO()
                images[0].save(buf0, format="JPEG", quality=92)
                reloc = self.gateway.generate_json(
                    parts=[
                        make_text_part(
                            "Locate the COMPLETE uncut graph/table on this TOP page (Image 0). "
                            "Return ONLY JSON: {\"has_complete_visual\": true|false, \"visual_bbox\": [ymin, xmin, ymax, xmax]} "
                            "normalized 0..1000 enclosing the full figure including top arrowhead, y-axis label, and bottom axis title."
                        ),
                        make_image_part(buf0.getvalue(), "image/jpeg"),
                    ],
                    system_instruction="You are a precise exam figure bounding-box locator. Return ONLY valid JSON.",
                    tier="fast",
                    max_output_tokens=256,
                    timeout_sec=35,
                )
                reloc_bbox = _parse_bbox(reloc.get("visual_bbox"))
                if reloc.get("has_complete_visual") and reloc_bbox is not None:
                    v_page_idx = 0
                    v_bbox = reloc_bbox
                    anomalies.append("scrolled_figure_recovered_from_top_page")
            except (RuntimeError, ValueError):
                pass

        cleaned_fig_rel: str | None = None
        if has_visual and v_bbox is not None:
            fig_im = crop_normalized_bbox(
                images[v_page_idx],
                v_bbox,
                clean_watermarks=True,
                preserve_faint_strokes=False,
                margin_norm=10,
                smart_figure_snap=True,
            )
            fig_dest = figures_dir / f"q_{global_index:03d}_m{unit.module_number}_q{q_num:02d}_fig.png"
            save_png(fig_im, fig_dest)
            cleaned_fig_rel = fig_dest.relative_to(output_dir).as_posix()
            if "watermark_cleaned_figure" not in anomalies:
                anomalies.append("watermark_cleaned_figure")
        else:
            has_visual = False
            v_type = "none"

        q_crop_bbox = _parse_bbox(parsed.get("question_crop_bbox"))
        q_crop_idx = min(
            len(images) - 1, max(0, int(parsed.get("question_crop_page_index") or (len(images) - 1)))
        )
        if q_crop_bbox is not None:
            fb_im = crop_normalized_bbox(
                images[q_crop_idx],
                q_crop_bbox,
                clean_watermarks=True,
                preserve_faint_strokes=True,
                margin_norm=12,
            )
        else:
            fb_im = clean_watermark_and_whiten(images[-1], preserve_faint_strokes=True)
        fb_dest = fallbacks_dir / f"q_{global_index:03d}_m{unit.module_number}_q{q_num:02d}_crop.png"
        save_png(fb_im, fb_dest)
        cleaned_fb_rel = fb_dest.relative_to(output_dir).as_posix()

        conf = (
            0.99
            if status in ("verified_match", "healed_match")
            else (0.72 if status == "conflict_flagged" else 0.88)
        )

        final_stem = sanitize_latex_text(str(parsed.get("stem_latex") or ""))
        if has_visual and cleaned_fig_rel is not None:
            deduped = strip_duplicate_markdown_table(final_stem)
            if deduped:
                final_stem = deduped

        return ReconstructedQuestion(
            global_index=global_index,
            section_name=unit.section_name,
            module_number=unit.module_number,
            question_number=q_num,
            source_pages=unit.page_numbers,
            question_type=q_type,  # type: ignore[arg-type]
            passage_latex=sanitize_latex_text(str(parsed.get("passage_latex") or "")),
            stem_latex=final_stem,
            options=options,
            has_visual=has_visual,
            visual_type=v_type,  # type: ignore[arg-type]
            visual_description=str(parsed.get("visual_description") or ""),
            visual_source_page=unit.page_numbers[v_page_idx] if has_visual else None,
            visual_bbox=v_bbox if has_visual else None,
            question_crop_bbox=q_crop_bbox,
            cleaned_figure_path=cleaned_fig_rel,
            cleaned_fallback_crop_path=cleaned_fb_rel,
            raw_evidence_paths=raw_ev_rel_paths,
            answer_from_key=key_ans,
            ai_solved_answer=ai_ans,
            ai_solution_steps=str(parsed.get("ai_solution_steps") or "").strip(),
            final_answer=final_ans,
            verification_status=status,
            confidence=conf,
            detected_anomalies=anomalies,
            render_mode="hybrid_latex",
        )
