"""Cloud Worker Handler: Reconstructs any Exam PDF into a Student-Hidden DRAFT Exam with 3-Tier Verification Badges."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pymupdf as fitz
import requests

from core.universal.answer_key_engine import UniversalAnswerKeyEngine
from core.universal.forensics_router import UniversalForensicsRouter
from core.universal.gemini_gateway import ResilientGeminiGateway
from core.universal.models import ReconstructedExamDocument, ReconstructedQuestion
from core.universal.reconstructor import (
    UniversalHybridReconstructor,
    sanitize_latex_text,
)

_logger = logging.getLogger(__name__)
PIPELINE_CACHE_VERSION = "v3"


def classify_verification_tier(
    verification_status: str,
    render_mode: str = "hybrid_latex",
) -> str:
    """Maps reconstruction verification_status to teacher UI review tier: green | yellow | red."""
    if render_mode == "clean_crop_fallback":
        return "red"
    if verification_status in ("verified_match", "healed_match"):
        return "green"
    if verification_status in ("key_only", "solver_only"):
        return "yellow"
    return "red"


def filter_and_group_questions(
    questions: list[ReconstructedQuestion],
    section_filter: str = "math",
    split_modules: bool = False,
) -> list[tuple[str, list[ReconstructedQuestion]]]:
    """Filters reconstructed questions by section and optionally splits by module."""
    sf = (section_filter or "all").strip().lower()
    if sf in ("math", "mathematics"):
        filtered = [q for q in questions if "math" in q.section_name.lower() or q.section_name.lower() == "general"]
        # If explicit Math section exists alongside General, drop unrelated sections
        explicit_math = [q for q in questions if "math" in q.section_name.lower()]
        if explicit_math:
            filtered = explicit_math
    elif sf in ("reading", "reading_writing", "english"):
        filtered = [
            q
            for q in questions
            if any(k in q.section_name.lower() for k in ("read", "writ", "english"))
        ]
    else:
        filtered = list(questions)

    if not filtered:
        filtered = list(questions)

    if not split_modules:
        return [("all", filtered)]

    buckets: dict[tuple[str, int], list[ReconstructedQuestion]] = {}
    for q in filtered:
        buckets.setdefault((q.section_name, q.module_number), []).append(q)

    grouped: list[tuple[str, list[ReconstructedQuestion]]] = []
    for (sec, mod), items in buckets.items():
        grouped.append((f"{sec} — Module {mod}", items))
    return grouped


def build_question_image_meta(
    q: ReconstructedQuestion,
    source_filename: str,
) -> dict[str, Any]:
    """Builds standardized image_meta preserving verification tier & conflict diagnostics."""
    tier = classify_verification_tier(q.verification_status, q.render_mode)
    return {
        "alignment": "center",
        "width_percent": 80,
        "enable_zoom": True,
        "source_pdf": source_filename,
        "module": q.module_number,
        "module_q_num": q.question_number,
        "section_name": q.section_name,
        "pipeline": "universal_hybrid_v1",
        "verification_status": q.verification_status,
        "verification_tier": tier,
        "teacher_reviewed": False,
        "answer_from_key": q.answer_from_key,
        "ai_solved_answer": q.ai_solved_answer,
        "rationale": q.ai_solution_steps,
        "anomalies": q.detected_anomalies,
        "source_pages": q.source_pages,
        "confidence": q.confidence,
        "render_mode": q.render_mode,
    }


def _clean_text(text: str, repl: str = "\n\n") -> str:
    cleaned = sanitize_latex_text(text)
    return re.sub(r"<br\s*/?>", repl, cleaned, flags=re.IGNORECASE).strip()


def compute_tier_counts(questions: list[ReconstructedQuestion]) -> dict[str, int]:
    counts = {"green": 0, "yellow": 0, "red": 0}
    for q in questions:
        tier = classify_verification_tier(q.verification_status, q.render_mode)
        counts[tier] = counts.get(tier, 0) + 1
    return counts


class SupabaseRestAdapter:
    """Thin dependency-injectable adapter wrapping worker Supabase HTTP helpers."""

    def __init__(
        self,
        sb_insert: Callable[[str, dict[str, Any]], dict[str, Any]],
        sb_insert_many: Callable[[str, list[dict[str, Any]]], list[dict[str, Any]]],
        sb_update: Callable[[str, str, dict[str, Any]], None],
        sb_download: Callable[[str, str], bytes],
        sb_upload: Callable[[str, str, bytes, str], None],
    ) -> None:
        self.sb_insert = sb_insert
        self.sb_insert_many = sb_insert_many
        self.sb_update = sb_update
        self.sb_download = sb_download
        self.sb_upload = sb_upload


def handle_import_exam_pdf(
    job: dict[str, Any],
    sb: SupabaseRestAdapter,
) -> dict[str, Any]:
    """Full Universal PDF -> Verified DRAFT Exam workflow with Checkpointing & SHA-256 Cache."""
    job_id = str(job["id"])
    payload: dict[str, Any] = job.get("payload") or {}

    tenant_id = str(payload["tenant_id"])
    group_id = str(payload["group_id"])
    storage_path = str(payload["storage_path"])
    storage_bucket = str(payload.get("storage_bucket") or "group-content")
    filename = str(payload.get("original_filename") or "exam.pdf")
    sha256 = str(payload.get("sha256") or "")
    answer_key_path = payload.get("answer_key_storage_path")
    folder_id = payload.get("folder_id")
    exam_category = str(payload.get("exam_category") or "real_test")
    section_filter = str(payload.get("section_filter") or "math")
    split_modules = bool(payload.get("split_modules", False))
    base_title = str(payload.get("exam_title") or Path(filename).stem.replace("_", " ")).strip()
    duration_minutes = int(payload.get("duration_minutes") or 60)

    def _update_progress(
        stage: str,
        done_q: int = 0,
        total_q: int = 0,
        total_pages: int = 0,
        counts: dict[str, int] | None = None,
    ) -> None:
        prog: dict[str, Any] = {
            "stage": stage,
            "done_questions": done_q,
            "total_questions": total_q,
            "total_pages": total_pages,
            "updated_at_epoch": int(time.time()),
        }
        if counts is not None:
            prog["counts"] = counts
        try:
            sb.sb_update("qb_jobs", job_id, {"progress": prog})
        except (requests.RequestException, OSError, RuntimeError, ValueError) as exc:
            _logger.debug("Non-fatal progress update failure for job %s: %s", job_id, exc)

    _update_progress("downloading")
    pdf_bytes = sb.sb_download(storage_bucket, storage_path)
    cache_rel = (
        f"qb_imports_cache/{PIPELINE_CACHE_VERSION}_{sha256}_{section_filter.lower()}.json"
        if sha256
        else None
    )

    reconstructed: ReconstructedExamDocument | None = None
    figure_storage_map: dict[int, str] = {}

    # 1. Try persistent SHA-256 cloud cache first (0 Gemini API calls!)
    if cache_rel:
        try:
            cached_bytes = sb.sb_download("group-content", cache_rel)
            cached_obj = json.loads(cached_bytes.decode("utf-8"))
            reconstructed = ReconstructedExamDocument.model_validate(cached_obj["document"])
            raw_fig_map = cached_obj.get("figures") or {}
            # Copy cached figures strictly into caller tenant's isolated prefix
            for g_str, cached_fig_path in raw_fig_map.items():
                fig_bytes = sb.sb_download("qb-documents", cached_fig_path)
                dest_fig = f"crops/imports/{tenant_id}/{job_id}/{Path(cached_fig_path).name}"
                sb.sb_upload("qb-documents", dest_fig, fig_bytes, "image/png")
                figure_storage_map[int(g_str)] = dest_fig
            _update_progress(
                "cache_hit",
                len(reconstructed.questions),
                len(reconstructed.questions),
                reconstructed.forensics.total_pages,
            )
        except (
            requests.RequestException,
            json.JSONDecodeError,
            KeyError,
            ValueError,
            OSError,
            RuntimeError,
        ) as exc:
            _logger.debug("No usable SHA-256 import cache for %s: %s", cache_rel, exc)
            reconstructed = None
            figure_storage_map.clear()

    # 2. Run Hybrid AI Reconstruction Pipeline if not cached
    if reconstructed is None:
        api_keys = os.environ.get("GEMINI_API_KEYS") or os.environ.get("GEMINI_API_KEY", "")
        if not api_keys.strip():
            raise RuntimeError("GEMINI_API_KEY is not configured in worker environment")

        gateway = ResilientGeminiGateway(api_key=api_keys)
        forensics_router = UniversalForensicsRouter(gateway)
        answer_engine = UniversalAnswerKeyEngine(gateway)
        reconstructor = UniversalHybridReconstructor(gateway)

        work_dir = Path(tempfile.gettempdir()) / "edsentre_qbank_jobs" / job_id
        work_dir.mkdir(parents=True, exist_ok=True)
        pdf_tmp = work_dir / Path(filename).name
        pdf_tmp.write_bytes(pdf_bytes)

        key_tmp: Path | None = None
        try:
            _update_progress("analyzing_pages")
            forensics = forensics_router.analyze_pdf(pdf_tmp)
            total_pages = forensics.total_pages

            _update_progress("extracting_answer_key", 0, len(forensics.question_units), total_pages)
            doc = fitz.open(pdf_tmp)  # type: ignore[no-untyped-call]
            try:
                answer_key_map, _ = answer_engine.extract_from_pdf_pages(
                    doc, forensics.answer_key_pages
                )
            finally:
                doc.close()  # type: ignore[no-untyped-call]

            # Optional external Answer Key file
            if answer_key_path:
                ak_bucket = str(payload.get("answer_key_bucket") or storage_bucket)
                ak_bytes = sb.sb_download(ak_bucket, str(answer_key_path))
                ext = Path(str(answer_key_path)).suffix.lower() or ".pdf"
                if ext == ".pdf":
                    key_tmp = work_dir / "external_answer_key.pdf"
                    key_tmp.write_bytes(ak_bytes)
                    ak_doc = fitz.open(key_tmp)  # type: ignore[no-untyped-call]
                    try:
                        ext_map, _ = answer_engine.extract_from_pdf_pages(
                            ak_doc, list(range(1, len(ak_doc) + 1))
                        )
                        answer_key_map.update(ext_map)
                    finally:
                        ak_doc.close()  # type: ignore[no-untyped-call]

            out_dir = work_dir / "output"
            ckpt_file = work_dir / "checkpoint.json"
            sec_arg = section_filter if section_filter != "all" else None

            def _on_q_progress(done: int, total: int, _q: ReconstructedQuestion) -> None:
                if done == 1 or done == total or done % 2 == 0:
                    _update_progress("reconstructing_questions", done, total, total_pages)

            reconstructed = reconstructor.reconstruct_all(
                pdf_path=pdf_tmp,
                forensics=forensics,
                answer_key_map=answer_key_map,
                output_dir=out_dir,
                section_filter=sec_arg,
                checkpoint_file=ckpt_file,
                progress_callback=_on_q_progress,
            )

            # Upload watermark-cleaned visual figures to tenant-scoped Storage path
            _update_progress(
                "uploading_figures",
                len(reconstructed.questions),
                len(reconstructed.questions),
                total_pages,
            )
            for q in reconstructed.questions:
                if q.has_visual and q.cleaned_figure_path:
                    fig_file = out_dir / q.cleaned_figure_path
                    if fig_file.exists():
                        dest_fig = f"crops/imports/{tenant_id}/{job_id}/{fig_file.name}"
                        sb.sb_upload("qb-documents", dest_fig, fig_file.read_bytes(), "image/png")
                        figure_storage_map[q.global_index] = dest_fig

            # Persist reusable JSON cache under private group-content/qb_imports_cache/
            if cache_rel and reconstructed.questions:
                try:
                    cache_payload = {
                        "document": reconstructed.model_dump(),
                        "figures": {str(k): v for k, v in figure_storage_map.items()},
                    }
                    sb.sb_upload(
                        "group-content",
                        cache_rel,
                        json.dumps(cache_payload, ensure_ascii=False).encode("utf-8"),
                        "application/json",
                    )
                except (requests.RequestException, OSError, RuntimeError, ValueError) as exc:
                    _logger.debug("Non-fatal SHA-256 cache upload failure for %s: %s", cache_rel, exc)
        finally:
            pdf_tmp.unlink(missing_ok=True)
            if key_tmp is not None:
                key_tmp.unlink(missing_ok=True)

    assert reconstructed is not None
    grouped = filter_and_group_questions(
        reconstructed.questions,
        section_filter=section_filter,
        split_modules=split_modules,
    )

    _update_progress(
        "creating_draft",
        len(reconstructed.questions),
        len(reconstructed.questions),
        reconstructed.forensics.total_pages,
    )

    created_exam_ids: list[str] = []
    all_deployed_questions: list[ReconstructedQuestion] = []

    for label_suffix, qs in grouped:
        if not qs:
            continue
        all_deployed_questions.extend(qs)
        exam_title = base_title if label_suffix == "all" else f"{base_title} ({label_suffix})"
        per_exam_duration = duration_minutes if len(grouped) == 1 else max(25, round(duration_minutes / len(grouped)))
        counts = compute_tier_counts(qs)

        desc = (
            f"مسودة مستخرجة تلقائياً من ({filename}) — "
            f"{len(qs)} سؤالاً (🟢 {counts['green']} موثّق • 🟡 {counts['yellow']} تدقيق • 🔴 {counts['red']} تعارض). "
            "مخفي عن الطلاب حتى يراجعه المعلم وينشره."
        )

        # 🔒 MANDATORY DRAFT LOCK: status='draft' & published_at=None -> hidden from students via RLS!
        c_row = sb.sb_insert(
            "content",
            {
                "tenant_id": tenant_id,
                "group_id": group_id,
                "title": exam_title,
                "description": desc,
                "type": "exam",
                "status": "draft",
                "sort_order": 0,
                "published_at": None,
            },
        )
        content_id = str(c_row["id"])

        exam_insert: dict[str, Any] = {
            "id": content_id,
            "content_id": content_id,
            "tenant_id": tenant_id,
            "exam_category": exam_category,
            "duration_minutes": per_exam_duration,
            "max_score": len(qs),
            "passing_score": max(1, round(len(qs) * 0.65)),
            "shuffle_questions": False,
            "show_result": True,
            "allow_retake": True,
        }
        if folder_id:
            exam_insert["folder_id"] = folder_id
        e_row = sb.sb_insert("exams", exam_insert)
        exam_id = str(e_row["id"])
        created_exam_ids.append(exam_id)

        v_row = sb.sb_insert(
            "exam_versions",
            {
                "exam_id": exam_id,
                "version_number": 1,
                "status": "draft",
                "published_at": None,
            },
        )
        version_id = str(v_row["id"])

        q_rows_payload: list[dict[str, Any]] = []
        for idx, q in enumerate(qs, 1):
            stem_pieces = []
            if q.passage_latex.strip():
                stem_pieces.append(_clean_text(q.passage_latex, "\n\n"))
            if q.stem_latex.strip():
                stem_pieces.append(_clean_text(q.stem_latex, "\n\n"))
            full_stem = "\n\n".join(stem_pieces) or f"Question {idx}"

            q_payload: dict[str, Any] = {
                "exam_version_id": version_id,
                "question_text": full_stem,
                "question_type": q.question_type,
                "points": 1,
                "sort_order": idx,
                "image_url": figure_storage_map.get(q.global_index),
                "image_meta": build_question_image_meta(q, filename),
            }
            q_rows_payload.append(q_payload)

        inserted_qs = sb.sb_insert_many("exam_questions", q_rows_payload)
        inserted_qs_sorted = sorted(inserted_qs, key=lambda r: int(r["sort_order"]))

        opt_rows_payload: list[dict[str, Any]] = []
        for q, db_q in zip(qs, inserted_qs_sorted):
            q_id = str(db_q["id"])
            if q.question_type == "grid_in":
                ans_val = _clean_text(str(q.final_answer or ""), "\n")
                opt_rows_payload.append(
                    {
                        "question_id": q_id,
                        "option_text": ans_val,
                        "sort_order": 1,
                        "is_correct": True,
                    }
                )
            else:
                corr = str(q.final_answer or "").strip().upper()
                opts = q.options or []
                for o_idx, opt in enumerate(opts, 1):
                    opt_rows_payload.append(
                        {
                            "question_id": q_id,
                            "option_text": _clean_text(opt.text, "\n"),
                            "sort_order": o_idx,
                            "is_correct": (opt.key.strip().upper() == corr),
                        }
                    )

        if opt_rows_payload:
            sb.sb_insert_many("question_options", opt_rows_payload)

    total_counts = compute_tier_counts(all_deployed_questions)
    _update_progress(
        "completed",
        len(all_deployed_questions),
        len(all_deployed_questions),
        reconstructed.forensics.total_pages,
        counts=total_counts,
    )

    return {
        "exam_id": created_exam_ids[0] if created_exam_ids else None,
        "exam_ids": created_exam_ids,
        "total_questions": len(all_deployed_questions),
        "counts": total_counts,
        "figures_count": len(figure_storage_map),
        "archetype": reconstructed.forensics.archetype,
        "status": "draft",
    }
