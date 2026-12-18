"""CLI Runner for the Universal Multi-Format Hybrid Exam Reconstruction Lab."""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

import pymupdf as fitz

sys.path.insert(0, str(Path(__file__).resolve().parent))

from core.universal.answer_key_engine import UniversalAnswerKeyEngine
from core.universal.audit_report import generate_visual_audit_html
from core.universal.forensics_router import UniversalForensicsRouter
from core.universal.gemini_gateway import ResilientGeminiGateway
from core.universal.reconstructor import UniversalHybridReconstructor


def _load_backend_env() -> dict[str, str]:
    env: dict[str, str] = dict(os.environ)
    root = Path(__file__).resolve().parent.parent
    for cand in (root / ".env.backend", root / ".env", Path(".env.backend")):
        if cand.exists():
            for line in cand.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, _, v = line.partition("=")
                    env.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return env


def main() -> None:
    parser = argparse.ArgumentParser(description="EdSentre Universal Hybrid PDF Exam Lab")
    parser.add_argument("--pdf", required=True, help="Path to input exam PDF")
    parser.add_argument("--out", required=True, help="Output directory for JSON, assets, and HTML report")
    parser.add_argument("--start-page", type=int, default=None, help="Optional 1-based start page")
    parser.add_argument("--end-page", type=int, default=None, help="Optional 1-based end page")
    parser.add_argument("--section", default=None, help="Optional section filter (e.g. Math)")
    parser.add_argument("--workers", type=int, default=6, help="Parallel Vision worker count")
    args = parser.parse_args()

    env = _load_backend_env()
    api_key = env.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY not found in .env.backend or environment")

    pdf_path = Path(args.pdf)
    out_dir = Path(args.out)
    page_range = (
        (args.start_page or 1, args.end_page or 99999)
        if (args.start_page is not None or args.end_page is not None)
        else None
    )

    t0 = time.time()
    gateway = ResilientGeminiGateway(api_key=api_key)

    print(
        f"[1/4] Running IPv4 Parallel Auto-Forensics & Page Mapping on '{pdf_path.name}'...",
        flush=True,
    )
    router = UniversalForensicsRouter(gateway=gateway)
    forensics = router.analyze_pdf(pdf_path, page_range=page_range)
    print(
        f"      Archetype={forensics.archetype} | Logical Units={len(forensics.question_units)} | "
        f"Answer Key Pages={forensics.answer_key_pages} | Watermarks={forensics.has_watermarks}",
        flush=True,
    )

    print("[2/4] Extracting & Auto-Healing Answer Keys...", flush=True)
    doc = fitz.open(pdf_path)
    key_engine = UniversalAnswerKeyEngine(gateway=gateway)
    answer_map, key_anomalies = key_engine.extract_from_pdf_pages(doc, forensics.answer_key_pages)
    print(
        f"      Extracted {len(answer_map)} answer key entries. Anomalies healed: {len(key_anomalies)}",
        flush=True,
    )
    for ka in key_anomalies:
        print(f"      * {ka}", flush=True)

    print(
        f"[3/4] Running Hybrid LaTeX + Clean Diagram Crop + Self-Healing Math Verifier (workers={args.workers})...",
        flush=True,
    )
    reconstructor = UniversalHybridReconstructor(gateway=gateway)
    exam_doc = reconstructor.reconstruct_all(
        pdf_path=pdf_path,
        forensics=forensics,
        answer_key_map=answer_map,
        output_dir=out_dir,
        section_filter=args.section,
        max_workers=args.workers,
    )

    print("[4/4] Generating Side-by-Side KaTeX Visual Audit Report...", flush=True)
    report_path = generate_visual_audit_html(exam_doc, out_dir, key_anomalies=key_anomalies)
    elapsed = time.time() - t0
    print(f"\n=== DONE in {elapsed:.1f}s ===", flush=True)
    print("Accuracy Summary:", exam_doc.accuracy_summary, flush=True)
    print("Audit Report:", report_path, flush=True)


if __name__ == "__main__":
    main()
