"""Strongly-typed domain schemas for Universal Hybrid Exam Reconstruction."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

DocumentArchetype = Literal[
    "questionbank_native",
    "bluebook_screenshot",
    "two_column_booklet",
    "single_column_doc",
    "scanned_paper",
]

PageRole = Literal[
    "question_start",
    "question_continuation",
    "multi_question_page",
    "answer_key",
    "cover_or_divider",
]

QuestionKind = Literal["multiple_choice", "grid_in", "true_false"]

VisualKind = Literal["none", "graph", "geometry", "table_figure", "diagram"]

AnswerVerificationStatus = Literal[
    "verified_match",
    "healed_match",
    "key_only",
    "solver_only",
    "conflict_flagged",
    "missing",
]

RenderMode = Literal["hybrid_latex", "clean_crop_fallback"]


class BoundingBox(BaseModel):
    """Normalized [0..1000] bounding box matching Gemini spatial coordinates."""

    ymin: int = Field(ge=0, le=1000)
    xmin: int = Field(ge=0, le=1000)
    ymax: int = Field(ge=0, le=1000)
    xmax: int = Field(ge=0, le=1000)

    def is_valid(self) -> bool:
        return (self.ymax - self.ymin) >= 25 and (self.xmax - self.xmin) >= 25


class PageDescriptor(BaseModel):
    """Structural classification of a single PDF page."""

    page_number: int  # 1-based
    width: int
    height: int
    char_count: int
    image_count: int
    drawing_count: int
    role: PageRole = "question_start"
    section_name: str = ""
    module_number: int = 1
    printed_question_numbers: list[int] = Field(default_factory=list)
    is_cut_off_at_bottom: bool = False
    starts_with_orphan_continuation: bool = False
    notes: str = ""


class LogicalQuestionUnit(BaseModel):
    """A logical question slot (may span 1+ pages or be 1 of N on a multi-question page)."""

    unit_id: str
    section_name: str
    module_number: int
    target_question_number: int | None = None
    page_numbers: list[int]  # 1-based PDF page numbers
    multi_question_slot_index: int | None = None


class DocumentForensicsMap(BaseModel):
    """Complete structural blueprint of an exam PDF before extraction."""

    filename: str
    sha256: str
    total_pages: int
    archetype: DocumentArchetype
    has_native_text: bool
    has_watermarks: bool = False
    answer_key_pages: list[int] = Field(default_factory=list)
    pages: list[PageDescriptor] = Field(default_factory=list)
    question_units: list[LogicalQuestionUnit] = Field(default_factory=list)


class ExtractedOption(BaseModel):
    """Single choice option in clean LaTeX-ready text."""

    key: str  # A, B, C, D or True/False
    text: str


class ReconstructedQuestion(BaseModel):
    """Canonical reconstructed question ready for review & EdSentre deployment."""

    global_index: int
    section_name: str
    module_number: int
    question_number: int
    source_pages: list[int]
    question_type: QuestionKind
    passage_latex: str = ""
    stem_latex: str
    options: list[ExtractedOption] = Field(default_factory=list)
    has_visual: bool = False
    visual_type: VisualKind = "none"
    visual_description: str = ""
    visual_source_page: int | None = None
    visual_bbox: BoundingBox | None = None
    question_crop_bbox: BoundingBox | None = None
    cleaned_figure_path: str | None = None
    cleaned_fallback_crop_path: str | None = None
    raw_evidence_paths: list[str] = Field(default_factory=list)
    answer_from_key: str | None = None
    ai_solved_answer: str | None = None
    ai_solution_steps: str = ""
    final_answer: str | None = None
    verification_status: AnswerVerificationStatus = "missing"
    confidence: float = 0.95
    detected_anomalies: list[str] = Field(default_factory=list)
    render_mode: RenderMode = "hybrid_latex"


class ReconstructedExamDocument(BaseModel):
    """Complete output package of the Universal Hybrid Reconstruction Engine."""

    forensics: DocumentForensicsMap
    answer_key_map: dict[str, str] = Field(default_factory=dict)
    questions: list[ReconstructedQuestion] = Field(default_factory=list)
    accuracy_summary: dict[str, int | float | str] = Field(default_factory=dict)
