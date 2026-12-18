"""Unit tests for the Universal Multi-Format Hybrid Exam Reconstruction Engine."""

from __future__ import annotations

from PIL import Image, ImageDraw

from core.universal.answer_key_engine import (
    answers_are_equivalent,
    make_answer_slot_key,
    normalize_math_value,
)
from core.universal.image_cleaner import (
    clean_watermark_and_whiten,
    smart_refine_figure_crop,
)
from core.universal.models import BoundingBox
from core.universal.reconstructor import sanitize_latex_text


def test_math_answer_equivalence_and_fractions() -> None:
    assert normalize_math_value("75") == 75.0
    assert normalize_math_value("11.25") == 11.25
    assert normalize_math_value(".38") == 0.38
    assert abs((normalize_math_value("7/6") or 0.0) - (7.0 / 6.0)) < 1e-6
    assert abs((normalize_math_value(r"$\frac{-3}{4}$") or 0.0) - (-0.75)) < 1e-6

    assert answers_are_equivalent("7/6", "1.167")
    assert answers_are_equivalent("7/6", "1.166")
    assert answers_are_equivalent("0.38", ".38")
    assert answers_are_equivalent("A", "a)")
    assert not answers_are_equivalent("A", "B")
    assert not answers_are_equivalent("7/6", "6/7")


def test_sanitize_latex_currency_and_math_spans() -> None:
    raw_q14 = (
        r"The cost is \$950 for the first $2$ hours and \$50 per hour. "
        r"If total cost for $t$ hours, where $t > 2$, is $\$$1,250$,$ which equation?"
    )
    cleaned = sanitize_latex_text(raw_q14)
    assert r"\$950" in cleaned
    assert r"\$50" in cleaned
    assert r"\$1,250," in cleaned
    assert "$2$" in cleaned
    assert "$t > 2$" in cleaned

    raw_q16 = "$$17.5x + 28.75y = 530$$ \\n\\n Odalys paid $\\$$530$ for $x$ yards."
    cleaned_16 = sanitize_latex_text(raw_q16)
    assert r"\$530" in cleaned_16
    assert "$$17.5x + 28.75y = 530$$" in cleaned_16
    assert "$x$" in cleaned_16


def test_dual_watermark_removal_preserves_dark_strokes() -> None:
    im = Image.new("RGB", (200, 120), (213, 213, 213))
    draw = ImageDraw.Draw(im)
    # Simulated grey watermark (~174) and pink watermark (220, 180, 180)
    draw.rectangle([10, 10, 90, 50], fill=(174, 174, 174))
    draw.rectangle([100, 10, 180, 50], fill=(220, 180, 180))
    # Actual black graph line
    draw.line([20, 80, 180, 80], fill=(20, 20, 20), width=3)

    cleaned = clean_watermark_and_whiten(im, preserve_faint_strokes=True)
    assert cleaned.getpixel((50, 30)) == (255, 255, 255)
    assert cleaned.getpixel((140, 30)) == (255, 255, 255)
    assert cleaned.getpixel((100, 80))[0] < 30


def test_smart_refine_strips_top_dashed_header_and_keeps_figure() -> None:
    im = Image.new("RGB", (1000, 600), (213, 213, 213))
    draw = ImageDraw.Draw(im)
    # Simulated top Bluebook dashed bar at y=75 (0.125 * h)
    for x in range(150, 850, 40):
        draw.rectangle([x, 75, x + 25, 79], fill=(20, 20, 20))
    # Actual table box at y=110..260
    draw.rectangle([300, 110, 700, 260], outline=(15, 15, 15), width=3)
    # Detached paragraph text line below a 35px white valley at y=298..316
    draw.rectangle([200, 298, 800, 316], fill=(25, 25, 25))

    seed = BoundingBox(ymin=120, xmin=290, ymax=535, xmax=710)
    cropped = smart_refine_figure_crop(im, seed)
    # Cropped height should equal table height (150px) + 2*16px padding (~182px), excluding dashed line & text line!
    assert 165 <= cropped.height <= 205


def test_make_answer_slot_key_normalization() -> None:
    assert make_answer_slot_key("Section 2 Math", 2, 21) == "Math::M2::Q21"
    assert make_answer_slot_key("Reading and Writing", 1, 5) == "Reading and Writing::M1::Q5"


def test_verification_tier_mapping_and_module_splitting() -> None:
    from core.universal.models import ReconstructedQuestion
    from services.worker.exam_pdf_importer import (
        build_question_image_meta,
        classify_verification_tier,
        compute_tier_counts,
        filter_and_group_questions,
    )

    assert classify_verification_tier("verified_match") == "green"
    assert classify_verification_tier("healed_match") == "green"
    assert classify_verification_tier("key_only") == "yellow"
    assert classify_verification_tier("solver_only") == "yellow"
    assert classify_verification_tier("conflict_flagged") == "red"
    assert classify_verification_tier("missing") == "red"
    assert classify_verification_tier("verified_match", "clean_crop_fallback") == "red"

    qs = [
        ReconstructedQuestion(
            global_index=1,
            section_name="Reading and Writing",
            module_number=1,
            question_number=1,
            source_pages=[1],
            question_type="multiple_choice",
            stem_latex="Passage question",
            verification_status="key_only",
        ),
        ReconstructedQuestion(
            global_index=2,
            section_name="Math",
            module_number=1,
            question_number=1,
            source_pages=[57],
            question_type="multiple_choice",
            stem_latex="$x+1=2$",
            verification_status="verified_match",
        ),
        ReconstructedQuestion(
            global_index=3,
            section_name="Math",
            module_number=2,
            question_number=1,
            source_pages=[80],
            question_type="grid_in",
            stem_latex="$2y=8$",
            final_answer="4",
            verification_status="conflict_flagged",
        ),
    ]

    math_split = filter_and_group_questions(qs, section_filter="math", split_modules=True)
    assert len(math_split) == 2
    assert math_split[0][0] == "Math — Module 1"
    assert math_split[1][0] == "Math — Module 2"

    counts = compute_tier_counts(qs)
    assert counts == {"green": 1, "yellow": 1, "red": 1}

    meta = build_question_image_meta(qs[2], "test.pdf")
    assert meta["verification_tier"] == "red"
    assert meta["teacher_reviewed"] is False
    assert meta["verification_status"] == "conflict_flagged"


def test_gemini_gateway_recovers_from_429_and_rotates_keys(monkeypatch: object) -> None:
    from core.universal.gemini_gateway import ResilientGeminiGateway

    calls: list[str] = []

    class _FakeResp:
        def __init__(self, status_code: int, body: dict | None = None, hdrs: dict | None = None) -> None:
            self.status_code = status_code
            self._body = body or {}
            self.headers = hdrs or {}
            self.text = "rate limited"

        def json(self) -> dict:
            return self._body

    gw = ResilientGeminiGateway(
        api_key="keyA,keyB",
        min_interval_sec=0.0,
        max_rounds=2,
    )

    def _fake_post(url: str, json: dict, timeout: tuple) -> _FakeResp:
        calls.append(url)
        if len(calls) == 1:
            return _FakeResp(429, hdrs={"Retry-After": "0.01"})
        return _FakeResp(
            200,
            body={"candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}]},
        )

    monkeypatch.setattr(gw._session(), "post", _fake_post)  # type: ignore[attr-defined]
    res = gw.generate_json(parts=[{"text": "hi"}], system_instruction="sys", timeout_sec=10)
    assert res == {"ok": True}
    assert "key=keyA" in calls[0]
    assert "key=keyB" in calls[1]


def test_handle_import_exam_pdf_creates_strict_draft(tmp_path: object) -> None:
    from core.universal.models import (
        DocumentForensicsMap,
        ExtractedOption,
        ReconstructedExamDocument,
        ReconstructedQuestion,
    )
    from services.worker.exam_pdf_importer import (
        SupabaseRestAdapter,
        handle_import_exam_pdf,
    )

    inserts: list[tuple[str, dict]] = []
    batch_inserts: list[tuple[str, list[dict]]] = []

    cached_doc = {
        "document": ReconstructedExamDocument(
            forensics=DocumentForensicsMap(
                filename="sample.pdf",
                sha256="abc123",
                total_pages=2,
                archetype="bluebook_screenshot",
                has_native_text=False,
            ),
            questions=[
                ReconstructedQuestion(
                    global_index=1,
                    section_name="Math",
                    module_number=1,
                    question_number=1,
                    source_pages=[1],
                    question_type="multiple_choice",
                    stem_latex="Find $x$.",
                    options=[ExtractedOption(key="A", text="$2$"), ExtractedOption(key="B", text="$3$")],
                    final_answer="A",
                    verification_status="verified_match",
                ),
                ReconstructedQuestion(
                    global_index=2,
                    section_name="Math",
                    module_number=1,
                    question_number=2,
                    source_pages=[2],
                    question_type="grid_in",
                    stem_latex="Solve $x=5$.",
                    final_answer="5",
                    verification_status="conflict_flagged",
                    answer_from_key="5",
                    ai_solved_answer="6",
                ),
            ],
        ).model_dump(),
        "figures": {"1": "crops/imports/t-1/prev/q1.png"},
    }
    import json as _json

    def fake_download(bucket: str, path: str) -> bytes:
        if "qb_imports_cache" in path:
            return _json.dumps(cached_doc).encode("utf-8")
        if path.endswith(".png"):
            return b"\x89PNG\r\n\x1a\nfake"
        return b"%PDF-1.4 fake"

    def fake_insert(table: str, row: dict) -> dict:
        inserts.append((table, row))
        return {"id": f"{table}-id-1"}

    def fake_insert_many(table: str, rows: list[dict]) -> list[dict]:
        # Enforce PostgREST PGRST102 rule: all objects in bulk insert must have identical keys
        assert len({frozenset(r.keys()) for r in rows}) == 1
        batch_inserts.append((table, rows))
        return [{"id": f"{table}-{i}", "sort_order": r.get("sort_order", i + 1)} for i, r in enumerate(rows)]

    sb = SupabaseRestAdapter(
        sb_insert=fake_insert,
        sb_insert_many=fake_insert_many,
        sb_update=lambda *_args: None,
        sb_download=fake_download,
        sb_upload=lambda *_args: None,
    )

    result = handle_import_exam_pdf(
        {
            "id": "job-1",
            "payload": {
                "tenant_id": "t-1",
                "group_id": "g-1",
                "storage_path": "t-1/abc/sample.pdf",
                "original_filename": "sample.pdf",
                "sha256": "abc123",
                "section_filter": "math",
                "split_modules": False,
                "duration_minutes": 45,
            },
        },
        sb,
    )

    content_row = next(r for t, r in inserts if t == "content")
    version_row = next(r for t, r in inserts if t == "exam_versions")
    assert content_row["status"] == "draft"
    assert content_row["published_at"] is None
    assert version_row["status"] == "draft"
    assert version_row["published_at"] is None

    q_batch = next(rows for t, rows in batch_inserts if t == "exam_questions")
    assert len(q_batch) == 2
    assert q_batch[0]["question_type"] == "multiple_choice"
    assert q_batch[0]["image_meta"]["verification_tier"] == "green"
    assert q_batch[1]["question_type"] == "grid_in"
    assert q_batch[1]["image_meta"]["verification_tier"] == "red"
    assert result["counts"] == {"green": 1, "yellow": 0, "red": 1}
    assert result["status"] == "draft"


def test_sb_insert_many_normalizes_heterogeneous_keys_for_postgrest(monkeypatch) -> None:
    from services.worker import runner

    monkeypatch.setattr(runner, "SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setattr(runner, "SERVICE_ROLE_KEY", "sb_secret_fake")

    captured: dict = {}

    class _FakeResp:
        ok = True
        status_code = 201
        text = "[]"

        def raise_for_status(self) -> None:
            return None

        def json(self) -> list[dict]:
            return [{"id": "q-1"}, {"id": "q-2"}]

    def fake_post(url: str, headers: dict, json: list[dict], timeout: int):
        captured["json"] = json
        return _FakeResp()

    monkeypatch.setattr(runner.requests, "post", fake_post)
    runner.sb_insert_many(
        "exam_questions",
        [
            {"question_text": "Q1", "image_url": "crops/q1.png"},
            {"question_text": "Q2"},
        ],
    )
    assert len({frozenset(r.keys()) for r in captured["json"]}) == 1
    assert captured["json"][0]["image_url"] == "crops/q1.png"
    assert captured["json"][1]["image_url"] is None


def test_worker_auth_headers_support_legacy_jwt_and_sb_secret(monkeypatch) -> None:
    from services.worker import runner

    monkeypatch.setattr(runner, "SERVICE_ROLE_KEY", "eyJhbGciOi.fake.jwt")
    legacy = runner._auth_headers()
    assert legacy["apikey"] == "eyJhbGciOi.fake.jwt"
    assert legacy["Authorization"] == "Bearer eyJhbGciOi.fake.jwt"

    monkeypatch.setattr(runner, "SERVICE_ROLE_KEY", "sb_secret_fake")
    opaque = runner._auth_headers()
    assert opaque["apikey"] == "sb_secret_fake"
    assert "Authorization" not in opaque


def test_worker_runner_drain_mode_processes_queue_and_exits(monkeypatch) -> None:
    from services.worker import runner

    monkeypatch.setattr(runner, "SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setattr(runner, "SERVICE_ROLE_KEY", "fake-service-role")

    queued_jobs = [
        {"id": "job-a", "kind": "import_exam_pdf", "attempts": 1, "max_attempts": 3},
    ]
    rpc_calls: list[tuple[str, dict]] = []

    def fake_rpc(func: str, params: dict) -> dict:
        rpc_calls.append((func, params))
        if func == "claim_next_job":
            return queued_jobs.pop(0) if queued_jobs else {}
        return {}

    monkeypatch.setattr(runner, "sb_rpc", fake_rpc)
    monkeypatch.setitem(
        runner.HANDLERS,
        "import_exam_pdf",
        lambda job: {"exam_id": "exam-99", "job_id": job["id"]},
    )

    processed = runner.main(drain=True, poll_interval_secs=0, drain_grace_polls=1)
    assert processed == 1
    assert any(func == "complete_job" and p["p_job_id"] == "job-a" for func, p in rpc_calls)


def test_smart_refine_recovers_clipped_tall_graph_and_top_y_label() -> None:
    """Reproduces M2 Q2 (tall y-axis clipped at top) & M1 Q1 (detached 'y' label above arrow)."""
    from PIL import Image, ImageDraw

    from core.universal.image_cleaner import smart_refine_figure_crop
    from core.universal.models import BoundingBox

    im = Image.new("RGB", (800, 1000), (255, 255, 255))
    draw = ImageDraw.Draw(im)
    # Detached narrow 'y' label at y=160..176 above the y-axis arrow (gap=10px)
    draw.rectangle((394, 160, 406, 176), fill=(15, 15, 15))
    # Tall y-axis from y=186 down to y=560 + horizontal x-axis at y=420
    draw.rectangle((397, 186, 403, 560), fill=(15, 15, 15))
    draw.rectangle((220, 417, 580, 423), fill=(15, 15, 15))

    # LLM seed_bbox starts too low at ymin=340 (15.4% below the top of the y-axis!)
    seed = BoundingBox(ymin=340, xmin=210, ymax=565, xmax=590)
    refined = smart_refine_figure_crop(im, seed)
    # Must recover the full 400px height (y=160..560) + 32px padding -> height >= 420
    assert refined.height >= 420


def test_smart_refine_strips_bluebook_chrome_in_lower_half_of_portrait_page() -> None:
    """Reproduces M2 Q11: Bluebook 'Mark for Review' + dashed rule inside a 2-up portrait page."""
    from PIL import Image, ImageDraw

    from core.universal.image_cleaner import smart_refine_figure_crop
    from core.universal.models import BoundingBox

    im = Image.new("RGB", (800, 1100), (255, 255, 255))
    draw = ImageDraw.Draw(im)
    # Question 2 starts at y=550 (50% down a portrait page): header bar + dashed rule
    draw.rectangle((100, 560, 260, 582), fill=(30, 30, 30))  # [11] Mark for Review
    draw.rectangle((660, 560, 710, 582), fill=(30, 30, 30))  # [ABC] icon
    for x in range(100, 710, 24):
        draw.rectangle((x, 594, x + 14, 597), fill=(40, 40, 40))  # dashed rule
    # Actual dot plot sits at y=650..810 (160px tall)
    draw.rectangle((140, 780, 660, 785), fill=(15, 15, 15))
    for cx in (220, 300, 380, 460, 540):
        draw.ellipse((cx - 8, 655, cx + 8, 765), fill=(20, 20, 20))

    seed = BoundingBox(ymin=500, xmin=100, ymax=760, xmax=900)
    refined = smart_refine_figure_crop(im, seed)
    # Header + dashed rule (y=560..597) stripped -> refined height should be ~160 + 32px pad (< 215px)
    assert 150 <= refined.height <= 215


def test_watermark_cleaner_erases_medium_pink_overlay_and_keeps_dark_axes() -> None:
    from PIL import Image

    from core.universal.image_cleaner import clean_watermark_and_whiten

    im = Image.new("RGB", (120, 120), (215, 215, 215))
    # Medium-pink '@Jo' watermark residue
    for y in range(20, 45):
        for x in range(20, 60):
            im.putpixel((x, y), (195, 130, 130))
    # Dark neutral axis stroke
    for y in range(60, 100):
        im.putpixel((60, y), (28, 28, 28))

    cleaned = clean_watermark_and_whiten(im, preserve_faint_strokes=False)
    assert cleaned.getpixel((35, 30)) == (255, 255, 255)
    assert cleaned.getpixel((60, 80))[0] < 40


def test_sanitize_latex_preserves_multiple_currency_amounts_on_same_line() -> None:
    """Reproduces M1 Q14: multiple bare $ amounts on one line must stay escaped \\$, never become math."""
    raw = (
        "The total cost is $950, plus $50 for each hour, up to $1,250. "
        "Also keep $6, 6, 12, 16, 35$ and $x = 5$ and $75$ untouched."
    )
    out = sanitize_latex_text(raw)
    assert r"\$950, plus \$50 for each hour, up to \$1,250." in out
    assert "$6, 6, 12, 16, 35$" in out
    assert "$x = 5$" in out
    assert "$75$" in out


def test_strip_duplicate_markdown_table_removes_pipe_and_tabular_tables() -> None:
    """Reproduces M1 Q21: duplicate Markdown/tabular table stripped when figure image is attached."""
    from core.universal.reconstructor import strip_duplicate_markdown_table

    stem = (
        "| $x$ | $y$ |\n"
        "| --- | --- |\n"
        "| 0 | 18 |\n"
        "| 2 | 24 |\n"
        "| 4 | 30 |\n\n"
        "The table shows three values of $x$ and their corresponding values of $y$."
    )
    cleaned = strip_duplicate_markdown_table(stem)
    assert "|" not in cleaned
    assert "The table shows three values of $x$" in cleaned


def test_smart_refine_preserves_centered_axis_title_and_strips_wide_prose() -> None:
    """Reproduces M2 Q11 ('Orbital period (days)') and M1 Q9 bottom row preservation."""
    from PIL import Image, ImageDraw

    from core.universal.image_cleaner import smart_refine_figure_crop
    from core.universal.models import BoundingBox

    im = Image.new("RGB", (800, 900), (255, 255, 255))
    draw = ImageDraw.Draw(im)
    # Main dot plot body y=120..300 (height=180)
    draw.rectangle((140, 120, 660, 300), fill=(20, 20, 20))
    # Centered axis title 'Orbital period (days)' at y=324..344 (gap=24px, width=220px < 68% of 560)
    draw.rectangle((290, 324, 510, 344), fill=(20, 20, 20))

    seed = BoundingBox(ymin=120, xmin=150, ymax=395, xmax=850)
    refined = smart_refine_figure_crop(im, seed)
    # Must KEEP the axis title (120..344 = 224px + 32px pad = 256px)
    assert refined.height >= 245

    # Now add wide question paragraph prose separated by a 46px valley below y=344
    draw.rectangle((130, 390, 670, 410), fill=(20, 20, 20))
    draw.rectangle((130, 422, 650, 442), fill=(20, 20, 20))
    seed2 = BoundingBox(ymin=120, xmin=150, ymax=505, xmax=850)
    refined2 = smart_refine_figure_crop(im, seed2)
    # Must STRIP the wide prose below y=390 while STILL keeping the axis title up to y=344!
    assert 245 <= refined2.height <= 270


def test_reconstructor_recovers_scrolled_clipped_figure_from_top_page(tmp_path) -> None:
    """Reproduces M2 Q2: scrolled page 1 with ymin<=45 triggers automatic recovery from page 0."""
    from PIL import Image, ImageDraw

    from core.universal.models import LogicalQuestionUnit
    from core.universal.reconstructor import UniversalHybridReconstructor

    im0 = Image.new("RGB", (800, 1000), (255, 255, 255))
    ImageDraw.Draw(im0).rectangle((220, 180, 580, 560), fill=(15, 15, 15))
    im1 = Image.new("RGB", (800, 1000), (255, 255, 255))
    ImageDraw.Draw(im1).rectangle((220, 0, 580, 220), fill=(15, 15, 15))

    calls = {"n": 0}

    class _FakeGateway:
        def generate_json(self, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return {
                    "printed_question_number": 2,
                    "question_type": "multiple_choice",
                    "passage_latex": "",
                    "stem_latex": "Which system of equations is represented by the graph?",
                    "options": [{"key": "A", "text": "$y=x$"}, {"key": "B", "text": "$y=2x$"}],
                    "has_visual": True,
                    "visual_type": "graph",
                    "visual_page_index": 1,
                    "visual_bbox": [5, 250, 240, 750],
                    "ai_solved_answer": "A",
                    "detected_anomalies": [],
                }
            return {"has_complete_visual": True, "visual_bbox": [175, 260, 565, 740]}

    rec = UniversalHybridReconstructor(gateway=_FakeGateway())  # type: ignore[arg-type]
    unit = LogicalQuestionUnit(
        unit_id="u-24",
        section_name="Math",
        module_number=2,
        target_question_number=2,
        page_numbers=[81, 82],
    )
    q = rec._process_single_unit(
        global_index=24,
        unit=unit,
        images=[im0, im1],
        raw_ev_rel_paths=["p81.png", "p82.png"],
        answer_key_map={make_answer_slot_key("Math", 2, 2): "A"},
        figures_dir=tmp_path / "figs",
        fallbacks_dir=tmp_path / "fb",
        output_dir=tmp_path,
    )
    assert q.visual_source_page == 81
    assert "scrolled_figure_recovered_from_top_page" in q.detected_anomalies
    assert calls["n"] == 2



