"""Interactive HTML Side-by-Side Visual Audit Report (with KaTeX + Mode Toggle)."""

from __future__ import annotations

import html
import json
from pathlib import Path

from core.universal.models import ReconstructedExamDocument


def generate_visual_audit_html(
    doc_result: ReconstructedExamDocument,
    output_dir: Path,
    key_anomalies: list[str] | None = None,
) -> Path:
    """Writes an interactive KaTeX-rendered side-by-side audit console to output_dir/audit_report.html."""
    s = doc_result.accuracy_summary
    f = doc_result.forensics
    anomalies_html = "".join(f"<li>{html.escape(a)}</li>" for a in (key_anomalies or []))

    cards_html: list[str] = []
    for q in doc_result.questions:
        tags = ["all"]
        if q.has_visual and q.cleaned_figure_path:
            tags.append("figures")
        if q.question_type == "grid_in":
            tags.append("grid_in")
        if len(q.source_pages) > 1:
            tags.append("multipage")
        if q.verification_status == "healed_match":
            tags.append("healed")
        if q.verification_status == "conflict_flagged":
            tags.append("conflicts")

        badge_cls = (
            "badge-ok"
            if q.verification_status in ("verified_match", "healed_match")
            else ("badge-err" if q.verification_status == "conflict_flagged" else "badge-warn")
        )

        ev_imgs = "".join(
            f'<div class="ev-wrap"><span class="ev-lbl">PDF Page {q.source_pages[idx]}</span>'
            f'<img src="{html.escape(p)}" loading="lazy" /></div>'
            for idx, p in enumerate(q.raw_evidence_paths)
        )

        fig_block = (
            f'<div class="clean-fig"><img src="{html.escape(q.cleaned_figure_path)}" alt="Cleaned Figure" /></div>'
            if q.has_visual and q.cleaned_figure_path
            else ""
        )

        passage_block = (
            f'<div class="passage-box">{html.escape(q.passage_latex)}</div>'
            if q.passage_latex
            else ""
        )

        if q.question_type == "grid_in":
            opts_html = (
                f'<div class="gridin-box">Grid-In Numerical Answer: '
                f'<strong>{html.escape(str(q.final_answer or "—"))}</strong></div>'
            )
        else:
            opt_rows = []
            for opt in q.options:
                is_corr = str(q.final_answer or "").strip().upper() == opt.key.upper()
                cls = "opt-row opt-correct" if is_corr else "opt-row"
                opt_rows.append(
                    f'<div class="{cls}"><span class="opt-key">{html.escape(opt.key)}</span>'
                    f'<span class="opt-txt math-render">{html.escape(opt.text)}</span></div>'
                )
            opts_html = "".join(opt_rows)

        anom_chips = "".join(
            f'<span class="chip">{html.escape(a)}</span>' for a in q.detected_anomalies
        )

        fb_img = (
            f'<img src="{html.escape(q.cleaned_fallback_crop_path)}" loading="lazy" />'
            if q.cleaned_fallback_crop_path
            else ""
        )

        cards_html.append(
            f"""
        <section class="q-card" data-tags="{' '.join(tags)}" id="q-{q.global_index}">
          <header class="q-hdr">
            <div>
              <strong>#{q.global_index}</strong> · {html.escape(q.section_name)} ·
              Module {q.module_number} · <strong>Q{q.question_number}</strong>
              <span class="muted">(PDF Pages: {', '.join(map(str, q.source_pages))})</span>
              <span class="type-pill">{html.escape(q.question_type)}</span>
            </div>
            <div class="hdr-right">
              <span class="badge {badge_cls}">
                {html.escape(q.verification_status)} · Key: {html.escape(str(q.answer_from_key))} | AI: {html.escape(str(q.ai_solved_answer))}
              </span>
              <button class="toggle-btn" onclick="toggleFallback({q.global_index})">
                Switch Hybrid / Clean Crop
              </button>
            </div>
          </header>
          <div class="q-grid">
            <div class="pane raw-pane">
              <div class="pane-title">Original Raw PDF Screenshot(s)</div>
              {ev_imgs}
            </div>
            <div class="pane recon-pane">
              <div class="pane-title">EdSentre Hybrid Reconstructed Output (Zero Watermark)</div>
              <div id="hybrid-{q.global_index}">
                {passage_block}
                {fig_block}
                <div class="stem-txt math-render">{html.escape(q.stem_latex)}</div>
                <div class="opts-wrap">{opts_html}</div>
              </div>
              <div id="fallback-{q.global_index}" class="fallback-box" style="display:none;">
                <div class="muted" style="margin-bottom:6px;">Option-3 Per-Question Clean Fallback Crop:</div>
                {fb_img}
              </div>
              <details class="solver-details">
                <summary>Independent Math Verification Steps &amp; Forensic Flags</summary>
                <p>{html.escape(q.ai_solution_steps)}</p>
                <div class="chips">{anom_chips}</div>
              </details>
            </div>
          </div>
        </section>
        """
        )

    page_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <title>EdSentre Universal Exam Audit — {html.escape(f.filename)}</title>
  <link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.css">
  <script defer src="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.js"></script>
  <script defer src="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/contrib/auto-render.min.js"
    onload="renderMathInElement(document.body, {{delimiters: [{{left:'$$',right:'$$',display:true}},{{left:'$',right:'$',display:false}}], strict: false}}); document.querySelectorAll('.math-render').forEach(el => el.innerHTML = el.innerHTML.replace(/\\\\\\$/g, '$'));"></script>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; background: #f5f6fa; color: #1a202c; margin: 0; padding: 24px; }}
    .top-bar {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 14px; padding: 20px 24px; margin-bottom: 20px; }}
    .stats {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; margin-top: 16px; }}
    .stat {{ background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; padding: 12px; }}
    .stat .num {{ font-size: 24px; font-weight: 800; color: #4f46e5; }}
    .filters {{ display: flex; gap: 8px; flex-wrap: wrap; margin: 16px 0; }}
    .f-btn {{ border: 1px solid #cbd5e1; background: #fff; border-radius: 8px; padding: 8px 14px; cursor: pointer; font-weight: 600; }}
    .f-btn.active {{ background: #4f46e5; color: #fff; border-color: #4f46e5; }}
    .q-card {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 14px; margin-bottom: 20px; overflow: hidden; }}
    .q-hdr {{ display: flex; justify-content: space-between; align-items: center; padding: 12px 18px; background: #f8fafc; border-bottom: 1px solid #e2e8f0; flex-wrap: wrap; gap: 8px; }}
    .q-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 0; }}
    .pane {{ padding: 18px; }}
    .raw-pane {{ border-right: 1px solid #e2e8f0; background: #fafafa; }}
    .pane-title {{ font-size: 12px; font-weight: 700; text-transform: uppercase; color: #64748b; margin-bottom: 10px; }}
    .ev-wrap img, .fallback-box img {{ max-width: 100%; border: 1px solid #cbd5e1; border-radius: 8px; margin-bottom: 8px; }}
    .ev-lbl {{ display: block; font-size: 11px; color: #64748b; margin-bottom: 4px; }}
    .clean-fig {{ text-align: center; margin: 10px 0 16px; padding: 10px; background: #fff; border: 1px solid #e2e8f0; border-radius: 10px; }}
    .clean-fig img {{ max-height: 280px; max-width: 100%; }}
    .passage-box {{ background: #f8fafc; border-left: 3px solid #4f46e5; padding: 12px; margin-bottom: 12px; font-size: 14px; line-height: 1.6; white-space: pre-wrap; }}
    .stem-txt {{ font-size: 16px; line-height: 1.7; margin-bottom: 16px; white-space: pre-wrap; }}
    .opt-row {{ display: flex; align-items: center; gap: 12px; border: 1px solid #cbd5e1; border-radius: 10px; padding: 10px 14px; margin-bottom: 8px; }}
    .opt-correct {{ border: 2px solid #16a34a; background: #f0fdf4; }}
    .opt-key {{ width: 28px; height: 28px; border-radius: 50%; background: #e2e8f0; display: inline-flex; align-items: center; justify-content: center; font-weight: 700; flex-shrink: 0; }}
    .opt-correct .opt-key {{ background: #16a34a; color: #fff; }}
    .gridin-box {{ padding: 12px 16px; border: 2px dashed #4f46e5; border-radius: 10px; background: #eef2ff; }}
    .badge {{ padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 700; }}
    .badge-ok {{ background: #dcfce7; color: #15803d; }}
    .badge-warn {{ background: #fef9c3; color: #a16207; }}
    .badge-err {{ background: #fee2e2; color: #b91c1c; }}
    .type-pill {{ background: #eef2ff; color: #4338ca; padding: 2px 8px; border-radius: 6px; font-size: 12px; margin-left: 6px; }}
    .toggle-btn {{ border: 1px solid #cbd5e1; background: #fff; border-radius: 6px; padding: 5px 10px; cursor: pointer; font-size: 12px; font-weight: 600; }}
    .hdr-right {{ display: flex; align-items: center; gap: 8px; }}
    .solver-details {{ margin-top: 14px; font-size: 13px; color: #334155; background: #f8fafc; padding: 10px 12px; border-radius: 8px; }}
    .chip {{ display: inline-block; background: #e2e8f0; border-radius: 6px; padding: 2px 8px; font-size: 11px; margin: 3px 4px 0 0; }}
    .muted {{ color: #64748b; font-size: 13px; }}
  </style>
</head>
<body>
  <div class="top-bar">
    <h2 style="margin:0 0 6px;">EdSentre Universal Hybrid Exam Audit — {html.escape(f.filename)}</h2>
    <div class="muted">Detected Archetype: <strong>{html.escape(f.archetype)}</strong> · Total Pages: {f.total_pages} · Answer Key Pages: {f.answer_key_pages}</div>
    {f'<ul style="color:#b45309;font-size:13px;margin:8px 0 0;">{anomalies_html}</ul>' if anomalies_html else ''}
    <div class="stats">
      <div class="stat"><div class="muted">Total Questions</div><div class="num">{s.get('total_questions')}</div></div>
      <div class="stat"><div class="muted">Verified Accuracy</div><div class="num">{s.get('verified_accuracy_percent')}%</div></div>
      <div class="stat"><div class="muted">Verified / Self-Healed</div><div class="num">{s.get('verified_matches')} ({s.get('healed_matches')} healed)</div></div>
      <div class="stat"><div class="muted">Cleaned Figures</div><div class="num">{s.get('with_cleaned_figures')}</div></div>
      <div class="stat"><div class="muted">MCQ / Grid-In</div><div class="num">{s.get('multiple_choice_count')} / {s.get('grid_in_count')}</div></div>
      <div class="stat"><div class="muted">Multi-Page Merged</div><div class="num">{s.get('multi_page_merged_count')}</div></div>
      <div class="stat"><div class="muted">Conflicts Flagged</div><div class="num">{s.get('conflicts_flagged')}</div></div>
    </div>
  </div>
  <div class="filters">
    <button class="f-btn active" onclick="filterCards('all', this)">All ({s.get('total_questions')})</button>
    <button class="f-btn" onclick="filterCards('figures', this)">Cleaned Figures ({s.get('with_cleaned_figures')})</button>
    <button class="f-btn" onclick="filterCards('grid_in', this)">Grid-In ({s.get('grid_in_count')})</button>
    <button class="f-btn" onclick="filterCards('multipage', this)">Multi-Page Merged ({s.get('multi_page_merged_count')})</button>
    <button class="f-btn" onclick="filterCards('healed', this)">Self-Healed ({s.get('healed_matches')})</button>
    <button class="f-btn" onclick="filterCards('conflicts', this)">Conflicts ({s.get('conflicts_flagged')})</button>
  </div>
  {''.join(cards_html)}
  <script>
    function filterCards(tag, btn) {{
      document.querySelectorAll('.f-btn').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      document.querySelectorAll('.q-card').forEach(c => {{
        const tags = (c.getAttribute('data-tags') || '').split(' ');
        c.style.display = tags.includes(tag) ? '' : 'none';
      }});
    }}
    function toggleFallback(idx) {{
      const h = document.getElementById('hybrid-' + idx);
      const fb = document.getElementById('fallback-' + idx);
      if (fb.style.display === 'none') {{ fb.style.display = ''; h.style.display = 'none'; }}
      else {{ fb.style.display = 'none'; h.style.display = ''; }}
    }}
  </script>
</body>
</html>
"""
    report_path = output_dir / "audit_report.html"
    report_path.write_text(page_html, encoding="utf-8")

    json_path = output_dir / "reconstructed_exam.json"
    json_path.write_text(
        json.dumps(doc_result.model_dump(), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return report_path
