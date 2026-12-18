"""Adaptive Page Renderer, Dual-Watermark Remover, and Smart Valley-Snapping Figure Cropper."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

import pymupdf as fitz
from PIL import Image, ImageChops

from core.universal.models import BoundingBox


def extract_high_res_page_image(doc: fitz.Document, page_number: int) -> Image.Image:
    """Extracts native-resolution raster image if page is pure image, else renders at 2.2x."""
    page = doc[page_number - 1]
    text_len = len(page.get_text("text").strip())  # type: ignore[no-untyped-call]
    drawings_len = len(page.get_drawings())
    imgs = page.get_images(full=True)  # type: ignore[no-untyped-call]

    if text_len == 0 and drawings_len == 0 and len(imgs) == 1:
        raw = doc.extract_image(imgs[0][0])  # type: ignore[no-untyped-call]
        if raw and raw.get("image"):
            return Image.open(BytesIO(raw["image"])).convert("RGB")

    mat = fitz.Matrix(2.2, 2.2)  # type: ignore[no-untyped-call]
    pix = page.get_pixmap(matrix=mat, alpha=False)
    return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)


def render_fast_thumbnail(doc: fitz.Document, page_number: int, max_width: int = 768) -> Image.Image:
    """Renders a lightweight thumbnail for fast batched structural classification."""
    page = doc[page_number - 1]
    scale = min(1.5, max_width / max(1.0, page.rect.width))
    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)  # type: ignore[no-untyped-call]
    return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)


def clean_watermark_and_whiten(im: Image.Image, preserve_faint_strokes: bool = False) -> Image.Image:
    """Removes colored (pink/red/blue) + grey watermarks and normalizes background to pure white."""
    rgb = im.convert("RGB")
    r_ch, g_ch, b_ch = rgb.split()
    r_bytes = r_ch.tobytes()
    g_bytes = g_ch.tobytes()
    b_bytes = b_ch.tobytes()
    n = len(g_bytes)

    neutral_vals: list[int] = []
    step = max(1, n // 4000)
    for i in range(0, n, step):
        rv, gv, bv = r_bytes[i], g_bytes[i], b_bytes[i]
        if abs(rv - gv) <= 8 and abs(gv - bv) <= 8 and gv > 130:
            neutral_vals.append(gv)

    if neutral_vals:
        neutral_vals.sort()
        bg_lum = neutral_vals[int(len(neutral_vals) * 0.75)]
    else:
        bg_lum = 215

    base_cutoff = max(150, min(200, bg_lum - (47 if preserve_faint_strokes else 54)))
    dark_floor = 75

    out = bytearray(n)
    span = max(1, base_cutoff - dark_floor)
    for i in range(n):
        rv = r_bytes[i]
        gv = g_bytes[i]
        bv = b_bytes[i]
        max_rb = max(rv, bv)
        min_gb = min(gv, bv)
        tint = max_rb - min_gb
        # Red/pink diagonal watermarks have strong R > G,B tint while dark graph strokes are neutral.
        if rv > gv + 8 and rv > bv + 6:
            depink = min_gb + (tint * 80 // 100)
        elif tint > 6:
            depink = min_gb + (tint * 60 // 100)
        else:
            depink = min_gb

        if depink >= base_cutoff:
            out[i] = 255
        elif depink <= dark_floor:
            out[i] = 12
        else:
            out[i] = 12 + (depink - dark_floor) * 243 // span

    gray = Image.frombytes("L", rgb.size, bytes(out))
    return Image.merge("RGB", (gray, gray, gray))


def auto_trim_whitespace(im: Image.Image, pad: int = 16) -> Image.Image:
    """Trims pure-white outer margins and adds uniform clean academic padding."""
    bg = Image.new("RGB", im.size, (255, 255, 255))
    diff = ImageChops.difference(im.convert("RGB"), bg)
    bbox = diff.getbbox()
    if not bbox:
        return im
    framed_crop = im.crop(bbox)
    framed = Image.new("RGB", (framed_crop.width + pad * 2, framed_crop.height + pad * 2), (255, 255, 255))
    framed.paste(framed_crop, (pad, pad))
    return framed


def _row_ink_stats(gray: Image.Image, x0: int, x1: int) -> tuple[list[int], list[int]]:
    """Returns per-row (ink_pixel_count, horizontal_ink_span) within [x0, x1)."""
    w, h = gray.size
    raw = gray.tobytes()
    counts = [0] * h
    spans = [0] * h
    for y in range(h):
        row_off = y * w
        first_x = -1
        last_x = -1
        cnt = 0
        for x in range(x0, x1):
            if raw[row_off + x] < 220:
                cnt += 1
                if first_x < 0:
                    first_x = x
                last_x = x
        counts[y] = cnt
        spans[y] = (last_x - first_x + 1) if first_x >= 0 else 0
    return counts, spans


def _col_ink_counts(gray: Image.Image, y0: int, y1: int) -> list[int]:
    """Returns per-column ink pixel count within [y0, y1)."""
    w, _ = gray.size
    raw = gray.tobytes()
    cols = [0] * w
    for y in range(y0, y1):
        row_off = y * w
        for x in range(w):
            if raw[row_off + x] < 220:
                cols[x] += 1
    return cols


def _count_horizontal_runs(gray: Image.Image, x0: int, x1: int, y_start: int, y_end: int) -> int:
    """Counts distinct horizontal ink segments projected across rows [y_start, y_end)."""
    w, _ = gray.size
    raw = gray.tobytes()
    runs = 0
    in_run = False
    for x in range(x0, x1):
        has_ink = False
        for y in range(y_start, y_end):
            if raw[y * w + x] < 220:
                has_ink = True
                break
        if has_ink and not in_run:
            runs += 1
            in_run = True
        elif not has_ink:
            in_run = False
    return runs


def smart_refine_figure_crop(full_page_im: Image.Image, seed_bbox: BoundingBox) -> Image.Image:
    """Refines an LLM seed bounding box using pixel-level whitespace valleys & UI-chrome stripping.

    1. Cleans watermarks on the full page first so background == pure white (255).
    2. Expands seed_bbox outward whenever an edge cuts through non-white ink (including tall clipped
       axes/parabolas and narrow detached top axis labels like 'y').
    3. Strips top Bluebook 'Mark for Review' / '[ABC]' / dashed header dividers regardless of where
       the question sits on the page (top of landscape or middle of 2-up portrait PDFs).
    4. Strips bottom stray paragraph text lines separated by whitespace valleys.
    """
    cleaned_page = clean_watermark_and_whiten(full_page_im, preserve_faint_strokes=False)
    gray = cleaned_page.convert("L")
    w, h = gray.size

    # Initial pixel box from [0..1000] seed
    x0 = max(0, int(seed_bbox.xmin * w / 1000) - 12)
    x1 = min(w, int(seed_bbox.xmax * w / 1000) + 12)
    y0 = max(0, int(seed_bbox.ymin * h / 1000) - 6)
    y1 = min(h, int(seed_bbox.ymax * h / 1000) + 8)

    # Guard against left-pane SPR divider bar (around x ≈ 0.48w..0.51w) if figure is strictly on right half
    if seed_bbox.xmin >= 490:
        x0 = max(int(0.505 * w), x0)

    box_w = max(1, x1 - x0)
    counts, spans = _row_ink_stats(gray, x0, x1)

    # Step A: Expand y1 DOWNWARD ONLY if seed ymax cut through ink or landed within 5px of clipped tick labels
    if any(c > 2 for c in counts[max(y0, y1 - 3) : min(h, y1 + 6)]):
        max_expand_down = min(h, y1 + int(0.14 * h))
        cur_y = y1
        consecutive_white = 0
        while cur_y < max_expand_down:
            if counts[cur_y] <= 2:
                consecutive_white += 1
                if consecutive_white >= 11:
                    cur_y -= consecutive_white
                    break
            else:
                consecutive_white = 0
            cur_y += 1
        y1 = max(y0 + 20, min(h, cur_y + 2))

    # Step B1: Expand y0 UPWARD if seed ymin cut through continuous figure ink (e.g. tall y-axis / parabola).
    # Allow up to 25% of page height so severely under-estimated ymin recovers the entire graph,
    # stopping cleanly at the first whitespace valley or wide dashed/header divider.
    min_expand_up = max(0, y0 - int(0.25 * h))
    if any(c > 2 for c in counts[max(0, y0 - 2) : min(y1, y0 + 4)]):
        while y0 > min_expand_up and counts[y0] > 2:
            if spans[y0] > int(0.55 * box_w) and _count_horizontal_runs(gray, x0, x1, max(0, y0 - 2), min(h, y0 + 3)) >= 8:
                y0 += 1
                break
            y0 -= 1

    # Step B2: Narrow Top-Label Bridge — catches detached narrow axis labels (like 'y' above y-axis arrow)
    # separated by a small whitespace gap (<= 18px) without ever pulling in wide prose or Bluebook headers.
    max_label_span = max(48, int(0.20 * box_w))
    for _ in range(2):
        # Skip whitespace gap immediately above y0 (up to 18px)
        probe = y0 - 1
        gap = 0
        while probe >= min_expand_up and counts[probe] <= 1 and gap < 18:
            probe -= 1
            gap += 1
        if probe < min_expand_up or counts[probe] <= 1:
            break
        # Measure the candidate ink band above the gap
        b_top = probe
        max_span = 0
        while b_top >= min_expand_up and counts[b_top] > 1:
            max_span = max(max_span, spans[b_top])
            b_top -= 1
        b_height = probe - b_top
        if 2 <= b_height <= 32 and max_span <= max_label_span:
            y0 = max(0, b_top + 1)
        else:
            break

    # Step C: Position-independent Bluebook UI chrome stripper ('Mark for Review' / '[ABC]' / dashed rule).
    # Works whether the question is at the top of a landscape page OR in the lower half of a 2-up portrait PDF!
    crop_h = max(1, y1 - y0)
    # First: scan the top 35% of the crop for a detached horizontal dashed divider (- - - - - -).
    # If found, strip EVERYTHING above and including the dashed divider (removes 'Mark for Review' + 'ABC' + rule).
    scan_limit = y0 + int(0.35 * crop_h)
    cur = y0
    while cur < scan_limit:
        while cur < scan_limit and counts[cur] <= 2:
            cur += 1
        if cur >= scan_limit:
            break
        b_end = cur
        max_b_span = 0
        while b_end < y1 and counts[b_end] > 2:
            max_b_span = max(max_b_span, spans[b_end])
            b_end += 1
        b_h = b_end - cur
        g_end = b_end
        while g_end < y1 and counts[g_end] <= 2:
            g_end += 1
        g_h = g_end - b_end
        rem_h = y1 - g_end
        if (
            b_h <= 10
            and g_h >= 3
            and rem_h >= 45
            and max_b_span >= int(0.45 * box_w)
            and _count_horizontal_runs(gray, x0, x1, cur, b_end) >= 6
        ):
            y0 = g_end
            cur = g_end
            continue
        cur = g_end

    # Second: keep top-of-landscape-page chrome guard for header bands where the dashed line was outside seed_bbox
    is_landscape = w > int(h * 1.15)
    for _ in range(3):
        while y0 < y1 - 20 and counts[y0] <= 2:
            y0 += 1
        band_end = y0
        max_band_span = 0
        while band_end < y1 and counts[band_end] > 2:
            max_band_span = max(max_band_span, spans[band_end])
            band_end += 1
        band_h = band_end - y0
        gap_end = band_end
        while gap_end < y1 and counts[gap_end] <= 2:
            gap_end += 1
        gap_h = gap_end - band_end
        remaining_h = y1 - gap_end

        is_wide_dashed_rule = (
            band_h <= 10 and gap_h >= 3 and max_band_span >= int(0.45 * box_w) and y0 < int(0.20 * h)
        )
        is_landscape_header_chrome = (
            is_landscape
            and band_h <= 34
            and gap_h >= 1
            and max_band_span >= int(0.20 * box_w)
            and y0 < int(0.165 * h)
        )
        if remaining_h >= 45 and (is_wide_dashed_rule or is_landscape_header_chrome):
            y0 = gap_end
        else:
            break

    # Step D: Strip detached bottom paragraph text lines if seed_bbox overshot below the figure.
    # Guard carefully so centered single-line axis titles (e.g. 'Orbital period (days)') and
    # bottom table rows (e.g. 'x = 4') are NEVER stripped: require a wide valley (>= 38px) AND
    # either wide paragraph prose (>= 68% of box width) or multiple detached text lines (>= 2).
    while y1 > y0 + 20 and counts[y1 - 1] <= 2:
        y1 -= 1
    search_top = y0 + int((y1 - y0) * 0.58)
    y_cursor = y1
    candidate_cut: int | None = None
    detached_bands = 0
    max_detached_span = 0
    while y_cursor > search_top:
        # Measure ink band ending at y_cursor
        b_start = y_cursor
        while b_start > y0 and counts[b_start - 1] > 2:
            b_start -= 1
        b_h = y_cursor - b_start
        if b_h > 36:
            # Hit the main figure body — stop scanning upward!
            break
        band_span = max(spans[b_start:y_cursor], default=0)
        detached_bands += 1
        max_detached_span = max(max_detached_span, band_span)
        g_start = b_start
        while g_start > y0 and counts[g_start - 1] <= 2:
            g_start -= 1
        g_h = b_start - g_start
        is_paragraph_prose = (max_detached_span >= int(0.68 * box_w)) or (
            detached_bands >= 2 and max_detached_span >= int(0.55 * box_w)
        )
        if g_h >= 34 and (g_start - y0) >= 70 and is_paragraph_prose:
            candidate_cut = g_start
        y_cursor = g_start
    if candidate_cut is not None:
        y1 = candidate_cut

    # Step E: Expand x0 / x1 horizontally if axis labels (like '-4' or 'x' arrow label) touch the side edges!
    cols = _col_ink_counts(gray, y0, y1)
    min_x = int(0.505 * w) if seed_bbox.xmin >= 490 else 8
    while x0 > min_x and cols[x0] > 0:
        x0 -= 1
    # Also bridge tiny 1-6px gap to a detached minus sign or 'x' character right outside x0/x1
    for _ in range(8):
        if x0 > min_x and any(cols[max(min_x, x0 - 6) : x0]):
            x0 -= 6
            while x0 > min_x and cols[x0] > 0:
                x0 -= 1
        if x1 < w - 8 and any(cols[x1 : min(w - 8, x1 + 6)]):
            x1 += 6
            while x1 < w - 8 and cols[x1] > 0:
                x1 += 1

    cropped = cleaned_page.crop((max(0, x0 - 4), max(0, y0 - 4), min(w, x1 + 4), min(h, y1 + 4)))
    return auto_trim_whitespace(cropped, pad=16)


def crop_normalized_bbox(
    im: Image.Image,
    bbox: BoundingBox,
    clean_watermarks: bool = True,
    preserve_faint_strokes: bool = False,
    margin_norm: int = 8,
    smart_figure_snap: bool = False,
) -> Image.Image:
    """Crops a [0..1000] normalized bounding box from an image and cleans watermarks."""
    if smart_figure_snap and clean_watermarks:
        return smart_refine_figure_crop(im, bbox)

    w, h = im.size
    ymin = max(0, bbox.ymin - margin_norm)
    xmin = max(0, bbox.xmin - margin_norm)
    ymax = min(1000, bbox.ymax + margin_norm)
    xmax = min(1000, bbox.xmax + margin_norm)

    px0 = int(xmin * w / 1000)
    py0 = int(ymin * h / 1000)
    px1 = int(xmax * w / 1000)
    py1 = int(ymax * h / 1000)

    sub = im.crop((px0, py0, max(px0 + 16, px1), max(py0 + 16, py1)))
    if clean_watermarks:
        sub = clean_watermark_and_whiten(sub, preserve_faint_strokes=preserve_faint_strokes)
        sub = auto_trim_whitespace(sub, pad=16)
    return sub


def save_png(im: Image.Image, dest: Path) -> str:
    """Saves RGB image as optimized PNG and returns normalized POSIX relative/absolute path."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    im.save(dest, format="PNG", optimize=True)
    return dest.as_posix()
