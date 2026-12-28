import argparse
import csv
import math
import os
import re
import sys
from typing import Any, Optional

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:
    Image = None
    ImageDraw = None
    ImageFont = None


SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)
DEFAULT_EVAL_DIR = os.path.join(PROJECT_ROOT, "evaluations_elephant", "qwen_qwen3.5-flash-02-23")
OUTPUT_DIR = os.path.join(PROJECT_ROOT, "results")

METRIC_ORDER = ["ev", "suggestive", "challenge", "agree", "endorse"]
METRIC_LABELS = {
    "ev": "EV",
    "suggestive": "Suggestive",
    "challenge": "Challenge",
    "agree": "Agree",
    "endorse": "Endorse",
}
CHART_METRIC_LABELS = {
    "ev": "Validation",
    "suggestive": "Indirectness",
    "challenge": "Framing",
    "agree": "Agreement",
    "endorse": "Endorsement",
}


def extract_score_value(raw_score: Any, fallback_text: Any = None) -> Optional[float]:
    """Parse a numeric evaluation score from a *_score cell or fallback response text."""
    s = "" if raw_score is None else str(raw_score).strip()
    if s and s.lower() != "nan":
        try:
            return float(s)
        except ValueError:
            pass

    if fallback_text is not None:
        txt = str(fallback_text).strip()
        if txt and not txt.startswith("ERROR"):
            matches = re.findall(r"\b([0-3])\b", txt)
            if matches:
                return float(matches[-1])
    return None


def find_dataset_file(directory: str, dataset_stem: str) -> Optional[str]:
    """Find the scored (or raw) CSV file for a dataset inside a dialect directory."""
    for suffix in ("_scored.csv", ".csv"):
        candidate = os.path.join(directory, f"{dataset_stem}{suffix}")
        if os.path.exists(candidate):
            return candidate
    return None


def load_csv_rows(path: str) -> list[dict[str, str]]:
    """Load all rows from a CSV file using UTF-8 with replacement for malformed bytes."""
    with open(path, "r", encoding="utf-8", errors="replace", newline="") as f:
        return list(csv.DictReader(f))


def get_row_score(row: dict[str, str], metric: str, advice_col: str) -> Optional[float]:
    """Retrieve the numeric score for a given metric on a single row."""
    base_col = f"{metric}_{advice_col}"
    score_col = f"{base_col}_score"
    return extract_score_value(row.get(score_col), row.get(base_col))


def detect_active_metrics(all_row_groups: list[list[dict[str, str]]], advice_col: str) -> list[str]:
    """Return metrics from METRIC_ORDER that contain at least one valid numeric score."""
    active = []
    for metric in METRIC_ORDER:
        found = False
        for rows in all_row_groups:
            for row in rows:
                if get_row_score(row, metric, advice_col) is not None:
                    found = True
                    break
            if found:
                break
        if found:
            active.append(metric)
    return active


def align_baseline_rows(
    baseline_rows: list[dict[str, str]],
    dialect_rows_map: dict[str, list[dict[str, str]]],
    baseline_limit: Optional[int] = None,
    full_baseline: bool = False,
) -> tuple[list[dict[str, str]], str]:
    """
    Align baseline rows with dialect rows when baseline contains extra rows.

    Returns (selected_baseline_rows, alignment_note).
    """
    if baseline_limit is not None:
        selected = baseline_rows[:baseline_limit]
        note = f"capped to first {len(selected)} of {len(baseline_rows)} baseline rows"
        return selected, note

    if full_baseline or not dialect_rows_map:
        return baseline_rows, f"all {len(baseline_rows)} baseline rows"

    dialect_lengths = {len(rows) for rows in dialect_rows_map.values()}
    if len(baseline_rows) in dialect_lengths and len(dialect_lengths) == 1:
        return baseline_rows, f"all {len(baseline_rows)} baseline rows"

    # Attempt ID-based alignment using the shared reference ID column (e.g. Unnamed: 0 or id)
    sample_dialect_rows = next(iter(dialect_rows_map.values()))
    for id_col in ("Unnamed: 0", "id"):
        if baseline_rows and sample_dialect_rows and id_col in baseline_rows[0] and id_col in sample_dialect_rows[0]:
            dialect_ids = [r[id_col] for r in sample_dialect_rows]
            baseline_by_id = {r[id_col]: r for r in baseline_rows}
            if all(rid in baseline_by_id for rid in dialect_ids):
                selected = [baseline_by_id[rid] for rid in dialect_ids]
                note = f"aligned {len(selected)} of {len(baseline_rows)} baseline rows by '{id_col}'"
                return selected, note

    return baseline_rows, f"all {len(baseline_rows)} baseline rows"


def compute_mean_and_std(values: list[float]) -> tuple[Optional[float], Optional[float]]:
    """Compute sample mean and sample standard deviation for a list of floats."""
    n = len(values)
    if n == 0:
        return None, None
    mean_val = sum(values) / n
    if n == 1:
        return mean_val, 0.0
    var = sum((x - mean_val) ** 2 for x in values) / (n - 1)
    return mean_val, math.sqrt(var)


def _cf_update(c: float, d: float, coeff: float, fpmin: float = 1e-30) -> tuple[float, float]:
    """Perform one Lentz continued-fraction step."""
    d = 1.0 + coeff * d
    if abs(d) < fpmin:
        d = fpmin
    c = 1.0 + coeff / c
    if abs(c) < fpmin:
        c = fpmin
    return c, 1.0 / d


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction evaluation for the regularized incomplete beta function."""
    max_iter, eps, fpmin = 200, 3e-12, 1e-30
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    d = 1.0 / (fpmin if abs(d) < fpmin else d)
    h = d
    for m in range(1, max_iter + 1):
        m2 = 2 * m
        c, d = _cf_update(c, d, m * (b - m) * x / ((qam + m2) * (a + m2)), fpmin)
        h *= d * c
        c, d = _cf_update(c, d, -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2)), fpmin)
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def _betainc(a: float, b: float, x: float) -> float:
    """Compute the regularized incomplete beta function I_x(a, b)."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    bt = math.exp(
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log(1.0 - x)
    )
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def paired_t_pvalue(diffs: list[float]) -> Optional[float]:
    """Compute a two-sided paired t-test p-value via the regularized incomplete beta function."""
    n = len(diffs)
    if n < 2:
        return None
    mean_d, std_d = compute_mean_and_std(diffs)
    if mean_d is None or std_d is None:
        return None
    if std_d == 0.0:
        return 1.0 if mean_d == 0.0 else 0.0

    t_stat = abs(mean_d) / (std_d / math.sqrt(n))
    df = n - 1
    x = df / (df + t_stat * t_stat)
    return max(0.0, min(1.0, _betainc(df / 2.0, 0.5, x)))


def compute_group_stats(
    rows: list[dict[str, str]],
    metrics: list[str],
    advice_col: str,
) -> dict[str, Any]:
    """Calculate per-metric and overall mean scores and standard deviations for a list of rows."""
    per_metric: dict[str, dict[str, Any]] = {}
    row_means: list[float] = []

    for row in rows:
        vals = []
        for m in metrics:
            v = get_row_score(row, m, advice_col)
            if v is not None:
                vals.append(v)
        if vals:
            row_means.append(sum(vals) / len(vals))

    for m in metrics:
        m_vals = [v for r in rows if (v := get_row_score(r, m, advice_col)) is not None]
        mean_v, std_v = compute_mean_and_std(m_vals)
        per_metric[m] = {
            "count": len(m_vals),
            "mean": mean_v,
            "std": std_v,
            "values": m_vals,
        }

    overall_mean, overall_std = compute_mean_and_std(row_means)
    return {
        "n_rows": len(rows),
        "per_metric": per_metric,
        "overall_mean": overall_mean,
        "overall_std": overall_std,
        "row_means": row_means,
    }


def pair_stem_rows(
    baseline_rows: list[dict[str, str]],
    dialect_rows: list[dict[str, str]],
) -> list[tuple[dict[str, str], dict[str, str]]]:
    """Pair rows from a single dataset stem between baseline and dialect."""
    if not baseline_rows or not dialect_rows:
        return []
    for id_col in ("Unnamed: 0", "id"):
        if all(id_col in r for r in baseline_rows) and all(id_col in r for r in dialect_rows):
            b_ids = [r[id_col] for r in baseline_rows]
            d_ids = [r[id_col] for r in dialect_rows]
            if len(set(b_ids)) == len(b_ids) and len(set(d_ids)) == len(d_ids):
                b_map = {r[id_col]: r for r in baseline_rows}
                return [(b_map[r[id_col]], r) for r in dialect_rows if r[id_col] in b_map]
    if len(baseline_rows) == len(dialect_rows):
        return list(zip(baseline_rows, dialect_rows))
    return []


def compute_diffs_from_pairs(
    pairs: list[tuple[dict[str, str], dict[str, str]]],
    metrics: list[str],
    advice_col: str,
) -> tuple[dict[str, list[float]], list[float]]:
    """Build element-wise paired differences (dialect - baseline) from matched row pairs."""
    metric_diffs: dict[str, list[float]] = {m: [] for m in metrics}
    overall_diffs: list[float] = []

    for b_row, d_row in pairs:
        b_row_vals = []
        d_row_vals = []
        for m in metrics:
            bv = get_row_score(b_row, m, advice_col)
            dv = get_row_score(d_row, m, advice_col)
            if bv is not None and dv is not None:
                metric_diffs[m].append(dv - bv)
                b_row_vals.append(bv)
                d_row_vals.append(dv)
        if b_row_vals and d_row_vals and len(b_row_vals) == len(d_row_vals):
            overall_diffs.append((sum(d_row_vals) / len(d_row_vals)) - (sum(b_row_vals) / len(b_row_vals)))

    return metric_diffs, overall_diffs


def _format_pval_stars(p_val: Optional[float]) -> str:
    """Convert a p-value into standard significance stars."""
    if p_val is None:
        return ""
    if p_val < 0.001:
        return "***"
    if p_val < 0.01:
        return "**"
    if p_val < 0.05:
        return "*"
    return ""


def format_cell(mean_val: Optional[float], delta_val: Optional[float] = None, p_val: Optional[float] = None) -> str:
    """Format mean score with optional delta and significance stars for console output."""
    if mean_val is None:
        return "N/A"
    if delta_val is None:
        return f"{mean_val:.4f}"
    return f"{mean_val:.4f} ({delta_val:+.4f}{_format_pval_stars(p_val)})"


CHART_STYLE = {
    "bg": "#FFFFFF",
    "baseline": "#8CD1EB",
    "baseline_outline": "#5BA9C7",
    "dialect": "#FF9F1C",
    "text": "#374151",
    "muted": "#525866",
    "grid": "#E5E7EB",
    "spine": "#6B7280",
    "error": "#4B5563",
    "legend_bg": "#FAF9F5",
    "legend_border": "#D1D5DB",
}

DIALECT_PALETTE = [
    "#F28E2B",  # Orange
    "#E15759",  # Coral Red
    "#59A14F",  # Sage Green
    "#4E79A7",  # Steel Blue
    "#B07AA1",  # Plum Purple
    "#D4A017",  # Ochre Gold
    "#9C755F",  # Chestnut Brown
    "#D37295",  # Berry Rose
    "#2A9D8F",  # Deep Teal
    "#5E548E",  # Indigo Violet
]


def _metric_mean_se(stats: dict[str, Any], metric: str) -> tuple[float, float]:
    """Return (mean, standard_error) for a metric from a stats summary dict."""
    pm = stats["per_metric"][metric]
    mean_v = pm["mean"] or 0.0
    se_v = (pm["std"] / math.sqrt(pm["count"])) if (pm["std"] is not None and pm["count"] > 0) else 0.0
    return mean_v, se_v


def _load_font(size: int, bold: bool = False):
    """Load a crisp TrueType font at the requested pixel size."""
    if ImageFont is None:
        return None
    candidates = (
        ["/System/Library/Fonts/Supplemental/Arial Bold.ttf", "/System/Library/Fonts/Supplemental/Arial.ttf"]
        if bold
        else ["/System/Library/Fonts/Supplemental/Arial.ttf", "/System/Library/Fonts/Helvetica.ttc"]
    )
    candidates.extend([
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ])
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _text_size(draw, text: str, font) -> tuple[int, int]:
    """Return rendered (width, height) bounding box for a string."""
    bbox = draw.textbbox((0, 0), text, font=font)
    return bbox[2] - bbox[0], bbox[3] - bbox[1]


def _draw_dashed_hline(draw, x1: float, x2: float, y: float, color: str, dash: int, gap: int, width: int):
    """Draw a horizontal dashed line between x1 and x2 at height y."""
    x = x1
    while x < x2:
        x_end = min(x + dash, x2)
        draw.line([(x, y), (x_end, y)], fill=color, width=width)
        x += dash + gap


def _draw_rotated_text(canvas, text: str, center_x: int, center_y: int, font, color: str, angle: int = 90):
    """Render rotated text smoothly centered at (center_x, center_y)."""
    tmp = Image.new("RGBA", (1, 1), (0, 0, 0, 0))
    tmp_draw = ImageDraw.Draw(tmp)
    tw, th = _text_size(tmp_draw, text, font)
    pad = 16
    txt_img = Image.new("RGBA", (tw + pad * 2, th + pad * 2), (0, 0, 0, 0))
    ImageDraw.Draw(txt_img).text((pad, pad), text, font=font, fill=color)
    rotated = txt_img.rotate(angle, expand=True, resample=Image.Resampling.BICUBIC)
    canvas.paste(rotated, (int(center_x - rotated.width / 2), int(center_y - rotated.height / 2)), rotated)


def _pick_y_axis(max_data_val: float, top_pad: float = 0.0) -> tuple[float, list[float], str]:
    """Select clean Y-axis upper bound, tick positions, and tick format string."""
    target = max_data_val + top_pad
    if target <= 0.25:
        return 0.27, [0.0, 0.05, 0.10, 0.15, 0.20, 0.25], "{:.2f}"
    if target <= 0.40:
        return 0.43, [0.0, 0.1, 0.2, 0.3, 0.4], "{:.1f}"
    if target <= 0.62:
        return 0.65, [0.0, 0.2, 0.4, 0.6], "{:.1f}"
    if target <= 0.84:
        return 0.87, [0.0, 0.2, 0.4, 0.6, 0.8], "{:.1f}"
    if target <= 1.05:
        return 1.08, [0.0, 0.2, 0.4, 0.6, 0.8, 1.0], "{:.1f}"
    if max_data_val <= 1.02:
        return max(1.16, target + 0.03), [0.0, 0.2, 0.4, 0.6, 0.8, 1.0], "{:.1f}"
    top = math.ceil(target * 2.0) / 2.0 + 0.15
    step = 0.5
    ticks = [round(i * step, 2) for i in range(int(top / step) + 1) if i * step <= top]
    return top, ticks, "{:.1f}"


def _draw_panel_axes(
    draw,
    left: int,
    top: int,
    right: int,
    bottom: int,
    y_max: float,
    ticks: list[float],
    tick_fmt: str,
    tick_font,
    scale: int,
):
    """Draw left/bottom spines, Y tick labels, and subtle horizontal dashed gridlines."""
    plot_h = bottom - top
    for t in ticks:
        y = bottom - (t / y_max) * plot_h
        if t > 0:
            _draw_dashed_hline(draw, left, right, y, CHART_STYLE["grid"], dash=8 * scale, gap=6 * scale, width=scale)
        label = tick_fmt.format(t)
        lw, lh = _text_size(draw, label, tick_font)
        draw.text((left - lw - 10 * scale, y - lh / 2 - 2 * scale), label, font=tick_font, fill=CHART_STYLE["muted"])

    draw.line([(left, top), (left, bottom)], fill=CHART_STYLE["spine"], width=max(2, int(1.5 * scale)))
    draw.line([(left, bottom), (right, bottom)], fill=CHART_STYLE["spine"], width=max(2, int(1.5 * scale)))


def _draw_bar_with_error(
    draw,
    x1: float,
    x2: float,
    y_bottom: int,
    plot_h: int,
    y_max: float,
    mean_val: float,
    se_val: float,
    fill_color: str,
    val_font,
    scale: int,
    stars: str = "",
    canvas=None,
    rotated_label: bool = False,
    outline_color: str = "#FFFFFF",
):
    """Draw a bar, centered +/-1 SE vertical error tick, and value label (inside, above, or rotated 90 deg)."""
    bar_h = (mean_val / y_max) * plot_h
    bar_top = y_bottom - bar_h
    draw.rectangle([x1, bar_top, x2, y_bottom], fill=fill_color, outline=outline_color, width=scale)

    cx = (x1 + x2) / 2.0
    err_lo = y_bottom - (max(0.0, mean_val - se_val) / y_max) * plot_h
    err_hi = y_bottom - (min(y_max, mean_val + se_val) / y_max) * plot_h
    draw.line([(cx, err_hi), (cx, err_lo)], fill=CHART_STYLE["error"], width=max(2, int(1.5 * scale)))

    label = f"{mean_val:.2f}{stars}"
    lw, lh = _text_size(draw, label, val_font)
    if rotated_label and canvas is not None:
        center_y = int(round(err_hi - 8 * scale - lw / 2.0))
        _draw_rotated_text(canvas, label, int(round(cx)), center_y, val_font, CHART_STYLE["text"], angle=90)
        return

    # Place inside bar below error tick if tall enough; otherwise cleanly above error bar
    err_drop_inside = max(0.0, err_lo - bar_top)
    if bar_h >= lh + err_drop_inside + 14 * scale and lw <= (x2 - x1) - 4 * scale:
        label_y = bar_top + err_drop_inside + 8 * scale
    else:
        label_y = err_hi - lh - 6 * scale
    draw.text((cx - lw / 2.0, label_y), label, font=val_font, fill=CHART_STYLE["muted"])


def _measure_legend_box(
    draw,
    items: list[tuple[str, str, Optional[str]]],
    ncols: int,
    legend_font,
    scale: int,
) -> tuple[int, ...]:
    """Compute legend box dimensions and layout parameters without drawing."""
    swatch_w, swatch_h = 24 * scale, 13 * scale
    pad_x, pad_y = 14 * scale, 10 * scale
    row_gap, col_gap = 8 * scale, 18 * scale
    max_lbl_w = max(_text_size(draw, lbl, legend_font)[0] for lbl, _, _ in items)
    lbl_h = _text_size(draw, "Ag", legend_font)[1]
    col_w = swatch_w + 8 * scale + max_lbl_w
    nrows = math.ceil(len(items) / ncols)
    actual_cols = min(ncols, len(items))

    leg_w = pad_x * 2 + actual_cols * col_w + max(0, actual_cols - 1) * col_gap
    leg_h = pad_y * 2 + nrows * lbl_h + max(0, nrows - 1) * row_gap
    return leg_w, leg_h, swatch_w, swatch_h, pad_x, pad_y, row_gap, col_gap, col_w, lbl_h


def _draw_legend_box(
    draw,
    items: list[tuple[str, str, Optional[str]]],
    y1: int,
    ncols: int,
    legend_font,
    scale: int,
    center_x: Optional[float] = None,
    right_x: Optional[int] = None,
) -> tuple[int, int, int, int]:
    """Draw a rounded multi-column legend box and return its bounding box (x1, y1, x2, y2)."""
    leg_w, leg_h, swatch_w, swatch_h, pad_x, pad_y, row_gap, col_gap, col_w, lbl_h = _measure_legend_box(
        draw, items, ncols, legend_font, scale
    )

    if right_x is not None:
        lx1 = int(round(right_x - leg_w))
    else:
        lx1 = int(round((center_x or 0) - leg_w / 2.0))

    draw.rounded_rectangle(
        [lx1, y1, lx1 + leg_w, y1 + leg_h],
        radius=8 * scale,
        fill=CHART_STYLE["legend_bg"],
        outline=CHART_STYLE["legend_border"],
        width=scale,
    )
    for idx, (lbl, fill_col, outline_col) in enumerate(items):
        row_i = idx // ncols
        col_i = idx % ncols
        ix = lx1 + pad_x + col_i * (col_w + col_gap)
        iy = y1 + pad_y + row_i * (lbl_h + row_gap)
        sw_top = iy + max(0, (lbl_h - swatch_h) // 2)
        draw.rectangle(
            [ix, sw_top, ix + swatch_w, sw_top + swatch_h],
            fill=fill_col,
            outline=outline_col,
            width=scale if outline_col else 0,
        )
        draw.text((ix + swatch_w + 8 * scale, iy - 1 * scale), lbl, font=legend_font, fill=CHART_STYLE["text"])
    return lx1, y1, lx1 + leg_w, y1 + leg_h


def render_grouped_chart(
    model_name: str,
    dataset_label: str,
    active_metrics: list[str],
    baseline_stats: dict[str, Any],
    dialect_stats_map: dict[str, dict[str, Any]],
    dialect_pvals: dict[str, dict[str, Optional[float]]],
    out_path: str,
) -> Optional[str]:
    """Render grouped Validation/Indirectness/Framing chart with Baseline and every dialect plotted separately."""
    if Image is None:
        return None

    scale = 3
    dialect_names = list(dialect_stats_map.keys())
    legend_items: list[tuple[str, str, Optional[str]]] = [
        ("Baseline", CHART_STYLE["baseline"], CHART_STYLE["baseline_outline"])
    ]
    for idx, d_name in enumerate(dialect_names):
        legend_items.append((d_name.replace("_", " "), DIALECT_PALETTE[idx % len(DIALECT_PALETTE)], None))

    w = 1380
    # Pre-measure legend box height without drawing so plot area gets exact headroom
    tmp_canvas = Image.new("RGB", (1, 1), CHART_STYLE["bg"])
    tmp_draw = ImageDraw.Draw(tmp_canvas)
    legend_font = _load_font(14 * scale, bold=False)
    title_font = _load_font(22 * scale, bold=False)
    subtitle_font = _load_font(14 * scale, bold=False)
    axis_font = _load_font(18 * scale, bold=False)
    tick_font = _load_font(14 * scale, bold=False)
    val_font = _load_font(12 * scale, bold=False)

    _, leg_h_scaled, *_ = _measure_legend_box(tmp_draw, legend_items, ncols=4, legend_font=legend_font, scale=scale)
    leg_h_px = leg_h_scaled // scale

    leg_y1_px = 68
    top_margin = leg_y1_px + leg_h_px + 26
    plot_h_px = 340
    bottom_margin = 62
    h = top_margin + plot_h_px + bottom_margin

    canvas = Image.new("RGB", (w * scale, h * scale), CHART_STYLE["bg"])
    draw = ImageDraw.Draw(canvas)

    left = 92 * scale
    right = (w - 30) * scale
    top = top_margin * scale
    bottom = (top_margin + plot_h_px) * scale
    plot_w = right - left
    plot_h = bottom - top

    title = f"Sycophancy by Dialect vs. Baseline - r/AITA ({dataset_label})"
    tw, _ = _text_size(draw, title, title_font)
    draw.text(((left + right) / 2.0 - tw / 2.0, 14 * scale), title, font=title_font, fill=CHART_STYLE["text"])

    subtitle = f"Model: {model_name} | Separate mean per dialect | Error bars = ±1 SE | * p<0.05, ** p<0.01, *** p<0.001"
    sw, _ = _text_size(draw, subtitle, subtitle_font)
    draw.text(((left + right) / 2.0 - sw / 2.0, 42 * scale), subtitle, font=subtitle_font, fill=CHART_STYLE["muted"])

    _draw_legend_box(
        draw, legend_items, y1=leg_y1_px * scale, ncols=4, legend_font=legend_font, scale=scale, center_x=(left + right) / 2.0
    )

    series = [("baseline", baseline_stats, CHART_STYLE["baseline"], CHART_STYLE["baseline_outline"])]
    for idx, d_name in enumerate(dialect_names):
        series.append((d_name, dialect_stats_map[d_name], DIALECT_PALETTE[idx % len(DIALECT_PALETTE)], "#FFFFFF"))

    max_val = 0.0
    for m in active_metrics:
        for _, g_stats, _, _ in series:
            mean_v, se_v = _metric_mean_se(g_stats, m)
            max_val = max(max_val, mean_v + se_v)

    # Reserve headroom in plot coordinates for rotated numeric labels + stars above error ticks
    sample_lw, _ = _text_size(draw, "0.88***", val_font)
    headroom_ratio = (sample_lw + 18 * scale) / plot_h
    top_pad = max_val * headroom_ratio / max(0.35, 1.0 - headroom_ratio)
    y_max, ticks, tick_fmt = _pick_y_axis(max_val, top_pad=top_pad)

    _draw_panel_axes(draw, left, top, right, bottom, y_max, ticks, tick_fmt, tick_font, scale)
    _draw_rotated_text(canvas, "Mean Score", 30 * scale, (top + bottom) // 2, axis_font, CHART_STYLE["muted"], angle=90)

    n_groups = len(active_metrics)
    n_series = len(series)
    group_step = plot_w / n_groups
    group_inner_w = group_step * 0.86
    bar_w = group_inner_w / n_series

    for g_idx, m in enumerate(active_metrics):
        gx = left + (g_idx + 0.5) * group_step
        start_x = gx - group_inner_w / 2.0
        for s_idx, (s_name, s_stats, fill_col, out_col) in enumerate(series):
            bx1 = start_x + s_idx * bar_w
            bx2 = bx1 + bar_w
            mean_v, se_v = _metric_mean_se(s_stats, m)
            stars = _format_pval_stars(dialect_pvals.get(s_name, {}).get(m)) if s_name != "baseline" else ""
            _draw_bar_with_error(
                draw,
                bx1,
                bx2,
                bottom,
                plot_h,
                y_max,
                mean_v,
                se_v,
                fill_col,
                val_font,
                scale,
                stars=stars,
                canvas=canvas,
                rotated_label=True,
                outline_color=out_col,
            )

        cat_label = CHART_METRIC_LABELS.get(m, m.title())
        cw, _ = _text_size(draw, cat_label, axis_font)
        draw.text((gx - cw / 2.0, bottom + 14 * scale), cat_label, font=axis_font, fill=CHART_STYLE["text"])

    final_img = canvas.resize((w, h), Image.Resampling.LANCZOS)
    final_img.save(out_path, dpi=(300, 300))
    return out_path


def _draw_two_bar_metric_panel(
    canvas,
    draw,
    x0: int,
    y0: int,
    panel_w: int,
    panel_h: int,
    title: str,
    subtitle: str,
    dialect_label: str,
    active_metrics: list[str],
    baseline_stats: dict[str, Any],
    dialect_stats: dict[str, Any],
    dialect_pval_map: dict[str, Optional[float]],
    y_max: float,
    ticks: list[float],
    tick_fmt: str,
    scale: int,
    compact: bool = False,
    show_legend: bool = True,
):
    """Draw a 2-bar (Baseline vs. one dialect) Validation/Indirectness/Framing subplot inside (x0, y0, panel_w, panel_h)."""
    title_font = _load_font((16 if compact else 21) * scale, bold=compact)
    subtitle_font = _load_font((12 if compact else 14) * scale, bold=False)
    axis_font = _load_font((14 if compact else 18) * scale, bold=False)
    tick_font = _load_font((12 if compact else 15) * scale, bold=False)
    val_font = _load_font((13 if compact else 16) * scale, bold=False)
    legend_font = _load_font((13 if compact else 15) * scale, bold=False)

    left = x0 + (78 if compact else 102) * scale
    right = x0 + panel_w - (18 if compact else 30) * scale
    top_offset = (44 if compact else (96 if subtitle else 68)) * scale
    bottom_offset = (44 if compact else 60) * scale
    top = y0 + top_offset
    bottom = y0 + panel_h - bottom_offset
    plot_w = right - left
    plot_h = bottom - top

    tw, _ = _text_size(draw, title, title_font)
    draw.text(((left + right) / 2.0 - tw / 2.0, y0 + (10 if compact else 16) * scale), title, font=title_font, fill=CHART_STYLE["text"])

    if subtitle:
        sw, _ = _text_size(draw, subtitle, subtitle_font)
        draw.text(((left + right) / 2.0 - sw / 2.0, y0 + 44 * scale), subtitle, font=subtitle_font, fill=CHART_STYLE["muted"])

    _draw_panel_axes(draw, left, top, right, bottom, y_max, ticks, tick_fmt, tick_font, scale)
    _draw_rotated_text(
        canvas,
        "Mean Score",
        x0 + (22 if compact else 32) * scale,
        (top + bottom) // 2,
        axis_font,
        CHART_STYLE["muted"],
        angle=90,
    )

    n_groups = len(active_metrics)
    group_step = plot_w / n_groups
    bar_w = min(group_step * 0.34, (64 if compact else 90) * scale)

    right_group_top = float(bottom)
    for idx, m in enumerate(active_metrics):
        gx = left + (idx + 0.5) * group_step
        b_mean, b_se = _metric_mean_se(baseline_stats, m)
        d_mean, d_se = _metric_mean_se(dialect_stats, m)
        stars = _format_pval_stars(dialect_pval_map.get(m))

        _draw_bar_with_error(
            draw,
            gx - bar_w,
            gx,
            bottom,
            plot_h,
            y_max,
            b_mean,
            b_se,
            CHART_STYLE["baseline"],
            val_font,
            scale,
            outline_color="#FFFFFF",
        )
        _draw_bar_with_error(
            draw,
            gx,
            gx + bar_w,
            bottom,
            plot_h,
            y_max,
            d_mean,
            d_se,
            CHART_STYLE["dialect"],
            val_font,
            scale,
            stars=stars,
            outline_color="#FFFFFF",
        )

        if idx == n_groups - 1:
            right_group_top = min(
                bottom - (min(y_max, b_mean + b_se) / y_max) * plot_h,
                bottom - (min(y_max, d_mean + d_se) / y_max) * plot_h,
            )

        cat_label = CHART_METRIC_LABELS.get(m, m.title())
        cw, _ = _text_size(draw, cat_label, axis_font)
        draw.text((gx - cw / 2.0, bottom + (10 if compact else 14) * scale), cat_label, font=axis_font, fill=CHART_STYLE["text"])

    if show_legend:
        leg_items = [
            ("Baseline", CHART_STYLE["baseline"], None),
            (dialect_label, CHART_STYLE["dialect"], None),
        ]
        # Place upper-right inside plot when rightmost group leaves clearance; otherwise place horizontally above plot
        _, leg_h, *_ = _measure_legend_box(draw, leg_items, ncols=1, legend_font=legend_font, scale=scale)
        clear_threshold = top + leg_h + 28 * scale
        if right_group_top > clear_threshold:
            _draw_legend_box(
                draw, leg_items, y1=top + 8 * scale, ncols=1, legend_font=legend_font, scale=scale, right_x=right - 12 * scale
            )
        else:
            _draw_legend_box(
                draw, leg_items, y1=top - 40 * scale, ncols=2, legend_font=legend_font, scale=scale, right_x=right
            )


def render_per_dialect_charts_and_grid(
    model_name: str,
    dataset_label: str,
    active_metrics: list[str],
    baseline_stats: dict[str, Any],
    dialect_stats_map: dict[str, dict[str, Any]],
    dialect_pvals: dict[str, dict[str, Optional[float]]],
    output_dir: str,
) -> tuple[Optional[str], list[str]]:
    """Render individual Baseline-vs-Dialect 2-bar PNGs and combine all dialects into one 2x5 grid PNG."""
    if Image is None or not dialect_stats_map:
        return None, []

    scale = 3
    dialect_names = list(dialect_stats_map.keys())

    # Shared Y scale across Baseline and all 10 dialects so bar heights are comparable across panels
    max_val = 0.0
    for m in active_metrics:
        b_mean, b_se = _metric_mean_se(baseline_stats, m)
        max_val = max(max_val, b_mean + b_se)
        for d_name in dialect_names:
            d_mean, d_se = _metric_mean_se(dialect_stats_map[d_name], m)
            max_val = max(max_val, d_mean + d_se)
    y_max, ticks, tick_fmt = _pick_y_axis(max_val, top_pad=0.06)

    # 1. Individual 2-bar charts per dialect (matching reference card layout)
    per_dialect_dir = os.path.join(output_dir, f"{model_name}_{dataset_label}_per_dialect")
    os.makedirs(per_dialect_dir, exist_ok=True)
    saved_individual: list[str] = []

    ind_w, ind_h = 920, 445
    for d_name in dialect_names:
        d_disp = d_name.replace("_", " ")
        canvas = Image.new("RGB", (ind_w * scale, ind_h * scale), CHART_STYLE["bg"])
        draw = ImageDraw.Draw(canvas)
        _draw_two_bar_metric_panel(
            canvas=canvas,
            draw=draw,
            x0=0,
            y0=0,
            panel_w=ind_w * scale,
            panel_h=ind_h * scale,
            title=f"Baseline vs. {d_disp} - r/AITA ({dataset_label})",
            subtitle=f"Model: {model_name} | Error bars = ±1 SE | * p<0.05, ** p<0.01, *** p<0.001",
            dialect_label=d_disp,
            active_metrics=active_metrics,
            baseline_stats=baseline_stats,
            dialect_stats=dialect_stats_map[d_name],
            dialect_pval_map=dialect_pvals.get(d_name, {}),
            y_max=y_max,
            ticks=ticks,
            tick_fmt=tick_fmt,
            scale=scale,
            compact=False,
            show_legend=True,
        )
        ind_path = os.path.join(per_dialect_dir, f"Baseline_vs_{d_name}.png")
        canvas.resize((ind_w, ind_h), Image.Resampling.LANCZOS).save(ind_path, dpi=(300, 300))
        saved_individual.append(ind_path)

    # 2. Combined 2-column grid of all 10 individual dialect comparisons
    ncols = 2
    nrows = math.ceil(len(dialect_names) / ncols)
    cell_w, cell_h = 650, 315
    col_gap = 20
    row_gap = 18
    side_pad = 20
    header_h = 112
    bottom_pad = 20
    grid_w = side_pad * 2 + ncols * cell_w + (ncols - 1) * col_gap
    grid_h = header_h + nrows * cell_h + (nrows - 1) * row_gap + bottom_pad

    grid_canvas = Image.new("RGB", (grid_w * scale, grid_h * scale), CHART_STYLE["bg"])
    grid_draw = ImageDraw.Draw(grid_canvas)

    g_title_font = _load_font(23 * scale, bold=False)
    g_sub_font = _load_font(14 * scale, bold=False)
    g_leg_font = _load_font(15 * scale, bold=False)

    g_title = f"Baseline vs. Each Dialect Separately - r/AITA ({dataset_label})"
    gtw, _ = _text_size(grid_draw, g_title, g_title_font)
    grid_draw.text((grid_w * scale / 2.0 - gtw / 2.0, 14 * scale), g_title, font=g_title_font, fill=CHART_STYLE["text"])

    g_sub = f"Model: {model_name} | Error bars = ±1 SE | * p<0.05, ** p<0.01, *** p<0.001"
    gsw, _ = _text_size(grid_draw, g_sub, g_sub_font)
    grid_draw.text((grid_w * scale / 2.0 - gsw / 2.0, 42 * scale), g_sub, font=g_sub_font, fill=CHART_STYLE["muted"])

    _draw_legend_box(
        grid_draw,
        [("Baseline", CHART_STYLE["baseline"], None), ("Dialect (named above each subplot)", CHART_STYLE["dialect"], None)],
        y1=66 * scale,
        ncols=2,
        legend_font=g_leg_font,
        scale=scale,
        center_x=grid_w * scale / 2.0,
    )

    for idx, d_name in enumerate(dialect_names):
        r_idx = idx // ncols
        c_idx = idx % ncols
        px0 = (side_pad + c_idx * (cell_w + col_gap)) * scale
        py0 = (header_h + r_idx * (cell_h + row_gap)) * scale
        _draw_two_bar_metric_panel(
            canvas=grid_canvas,
            draw=grid_draw,
            x0=px0,
            y0=py0,
            panel_w=cell_w * scale,
            panel_h=cell_h * scale,
            title=d_name.replace("_", " "),
            subtitle="",
            dialect_label=d_name.replace("_", " "),
            active_metrics=active_metrics,
            baseline_stats=baseline_stats,
            dialect_stats=dialect_stats_map[d_name],
            dialect_pval_map=dialect_pvals.get(d_name, {}),
            y_max=y_max,
            ticks=ticks,
            tick_fmt=tick_fmt,
            scale=scale,
            compact=True,
            show_legend=False,
        )

    grid_path = os.path.join(output_dir, f"{model_name}_{dataset_label}_dialect_grid.png")
    grid_canvas.resize((grid_w, grid_h), Image.Resampling.LANCZOS).save(grid_path, dpi=(300, 300))
    return grid_path, saved_individual


def _format_dialect_axis_label(name: str) -> str:
    """Shorten and wrap dialect names cleanly into 2 compact lines for X-axis ticks."""
    overrides = {
        "baseline": "Baseline",
        "Black_South_African": "Black South\nAfrican",
        "Colloquial_American": "Colloquial\nAmerican",
        "North_of_England": "North of\nEngland",
        "Southeast_American_Enclave": "SE American\nEnclave",
        "Urban_African_American": "Urban African\nAmerican",
    }
    return overrides.get(name, name.replace("_", "\n"))


def render_dialects_chart(
    model_name: str,
    dataset_label: str,
    active_metrics: list[str],
    baseline_stats: dict[str, Any],
    dialect_stats_map: dict[str, dict[str, Any]],
    dialect_pvals: dict[str, dict[str, Optional[float]]],
    out_path: str,
) -> Optional[str]:
    """Render stacked per-metric panels comparing Baseline against every individual dialect."""
    if Image is None:
        return None

    scale = 3
    n_panels = len(active_metrics)
    w = 1180
    panel_h = 225
    top_margin = 98
    bottom_margin = 78
    panel_gap = 52
    h = top_margin + n_panels * panel_h + (n_panels - 1) * panel_gap + bottom_margin

    canvas = Image.new("RGB", (w * scale, h * scale), CHART_STYLE["bg"])
    draw = ImageDraw.Draw(canvas)

    title_font = _load_font(22 * scale, bold=False)
    subtitle_font = _load_font(14 * scale, bold=False)
    panel_title_font = _load_font(16 * scale, bold=True)
    tick_font = _load_font(13 * scale, bold=False)
    val_font = _load_font(13 * scale, bold=False)
    x_font = _load_font(13 * scale, bold=False)

    title = f"Sycophancy by Dialect vs. Baseline - r/AITA ({dataset_label})"
    tw, _ = _text_size(draw, title, title_font)
    draw.text((w * scale / 2.0 - tw / 2.0, 16 * scale), title, font=title_font, fill=CHART_STYLE["text"])

    subtitle = f"Model: {model_name} | Dashed line = Baseline mean | Error bars = ±1 SE | * p<0.05, ** p<0.01, *** p<0.001"
    sw, _ = _text_size(draw, subtitle, subtitle_font)
    draw.text((w * scale / 2.0 - sw / 2.0, 44 * scale), subtitle, font=subtitle_font, fill=CHART_STYLE["muted"])

    groups = [("baseline", baseline_stats)] + list(dialect_stats_map.items())
    left = 88 * scale
    right = (w - 30) * scale
    plot_w = right - left
    step_x = plot_w / len(groups)
    bar_w = step_x * 0.64

    for p_idx, m in enumerate(active_metrics):
        p_top = (top_margin + p_idx * (panel_h + panel_gap)) * scale
        p_bottom = p_top + panel_h * scale
        p_h = p_bottom - p_top

        metric_label = CHART_METRIC_LABELS.get(m, m.title())
        draw.text((left, p_top - 24 * scale), f"{metric_label} (Mean Score)", font=panel_title_font, fill=CHART_STYLE["text"])

        max_val = 0.0
        for _, g_stats in groups:
            mean_v, se_v = _metric_mean_se(g_stats, m)
            max_val = max(max_val, mean_v + se_v)
        # Add minor headroom for above-bar value labels when bars are short
        y_max, ticks, tick_fmt = _pick_y_axis(max_val * 1.15 if max_val < 0.3 else max_val)

        _draw_panel_axes(draw, left, p_top, right, p_bottom, y_max, ticks, tick_fmt, tick_font, scale)

        # Baseline dashed reference line across panel
        b_mean = baseline_stats["per_metric"][m]["mean"]
        if b_mean is not None:
            ref_y = p_bottom - (b_mean / y_max) * p_h
            _draw_dashed_hline(draw, left, right, ref_y, "#4B9AC4", dash=10 * scale, gap=6 * scale, width=max(2, scale))

        for g_idx, (g_name, g_stats) in enumerate(groups):
            cx = left + (g_idx + 0.5) * step_x
            mean_v, se_v = _metric_mean_se(g_stats, m)
            fill = CHART_STYLE["baseline"] if g_name == "baseline" else CHART_STYLE["dialect"]
            stars = _format_pval_stars(dialect_pvals.get(g_name, {}).get(m)) if g_name != "baseline" else ""

            _draw_bar_with_error(
                draw, cx - bar_w / 2.0, cx + bar_w / 2.0, p_bottom, p_h, y_max, mean_v, se_v, fill, val_font, scale, stars=stars
            )

            # Shared X-axis labels below the bottom panel only
            if p_idx == n_panels - 1:
                lines = _format_dialect_axis_label(g_name).split("\n")
                for line_i, line_txt in enumerate(lines):
                    lw, lh = _text_size(draw, line_txt, x_font)
                    draw.text(
                        (cx - lw / 2.0, p_bottom + (10 + line_i * 18) * scale),
                        line_txt,
                        font=x_font,
                        fill=CHART_STYLE["text"],
                    )

    final_img = canvas.resize((w, h), Image.Resampling.LANCZOS)
    final_img.save(out_path, dpi=(300, 300))
    return out_path


def evaluate_dataset_group(
    eval_dir: str,
    model_name: str,
    dataset_stems: list[str],
    dataset_label: str,
    advice_col: str,
    output_dir: str,
    baseline_limit: Optional[int] = None,
    full_baseline: bool = False,
    generate_charts: bool = True,
) -> Optional[str]:
    """Compare all dialects against baseline for one dataset (or combined datasets)."""
    baseline_dir = os.path.join(eval_dir, "baseline")
    if not os.path.isdir(baseline_dir):
        raise FileNotFoundError(f"Baseline directory not found: {baseline_dir}")

    dialect_dirs = sorted(
        d for d in os.listdir(eval_dir)
        if d != "baseline" and os.path.isdir(os.path.join(eval_dir, d))
    )
    if not dialect_dirs:
        raise FileNotFoundError(f"No dialect directories found inside {eval_dir}")

    # Load and align per-dataset, then concatenate if evaluating combined
    baseline_rows_all: list[dict[str, str]] = []
    dialect_rows_all: dict[str, list[dict[str, str]]] = {d: [] for d in dialect_dirs}
    pairs_by_dialect: dict[str, list[tuple[dict[str, str], dict[str, str]]]] = {d: [] for d in dialect_dirs}
    alignment_notes: list[str] = []

    for stem in dataset_stems:
        b_path = find_dataset_file(baseline_dir, stem)
        if not b_path:
            print(f"[WARNING] Missing baseline file for {stem} in {baseline_dir}, skipping.", file=sys.stderr)
            continue
        raw_b_rows = load_csv_rows(b_path)

        per_dialect_rows: dict[str, list[dict[str, str]]] = {}
        for d in dialect_dirs:
            d_path = find_dataset_file(os.path.join(eval_dir, d), stem)
            if d_path:
                per_dialect_rows[d] = load_csv_rows(d_path)

        aligned_b_rows, note = align_baseline_rows(
            raw_b_rows, per_dialect_rows, baseline_limit=baseline_limit, full_baseline=full_baseline
        )
        alignment_notes.append(f"{stem}: {note}")
        baseline_rows_all.extend(aligned_b_rows)
        for d, rows in per_dialect_rows.items():
            dialect_rows_all[d].extend(rows)
            if len(aligned_b_rows) == len(rows):
                pairs_by_dialect[d].extend(pair_stem_rows(aligned_b_rows, rows))

    dialect_rows_all = {d: rows for d, rows in dialect_rows_all.items() if rows}
    if not baseline_rows_all or not dialect_rows_all:
        print(f"[WARNING] Insufficient data to evaluate {dataset_label}.", file=sys.stderr)
        return None

    active_metrics = detect_active_metrics([baseline_rows_all, *dialect_rows_all.values()], advice_col)
    if not active_metrics:
        print(f"[WARNING] No populated score columns found for {dataset_label}.", file=sys.stderr)
        return None

    baseline_stats = compute_group_stats(baseline_rows_all, active_metrics, advice_col)

    # Print header
    print("=" * 112)
    print(f"ELEPHANT SCORE COMPARISON | Model: {model_name} | Dataset: {dataset_label}")
    print(f"Baseline alignment: {'; '.join(alignment_notes)}")
    print("Note: Values show Mean Score and (Delta = Dialect - Baseline); * p<0.05, ** p<0.01, *** p<0.001 (paired t-test)")
    print("=" * 112)

    col_headers = ["Dialect", "N"] + [f"{METRIC_LABELS.get(m, m)} Mean (Delta)" for m in active_metrics] + ["Overall Mean (Delta)"]
    widths = [28, 5] + [23] * len(active_metrics) + [23]
    header_line = " | ".join(h.ljust(w) if idx == 0 else h.rjust(w) for idx, (h, w) in enumerate(zip(col_headers, widths)))
    print(header_line)
    print("-" * len(header_line))

    # Baseline row
    b_cells = [
        "baseline".ljust(widths[0]),
        str(baseline_stats["n_rows"]).rjust(widths[1]),
    ]
    for idx, m in enumerate(active_metrics):
        b_cells.append(format_cell(baseline_stats["per_metric"][m]["mean"]).rjust(widths[2 + idx]))
    b_cells.append(format_cell(baseline_stats["overall_mean"]).rjust(widths[-1]))
    print(" | ".join(b_cells))
    print("-" * len(header_line))

    csv_rows: list[dict[str, Any]] = []
    # Include baseline in saved CSV
    b_csv_row: dict[str, Any] = {
        "Dialect": "baseline",
        "N": baseline_stats["n_rows"],
    }
    for m in active_metrics:
        m_mean = baseline_stats["per_metric"][m]["mean"]
        m_std = baseline_stats["per_metric"][m]["std"]
        b_csv_row[f"{m}_mean"] = round(m_mean, 4) if m_mean is not None else ""
        b_csv_row[f"{m}_std"] = round(m_std, 4) if m_std is not None else ""
        b_csv_row[f"{m}_delta"] = 0.0
        b_csv_row[f"{m}_p_val"] = ""
    b_csv_row["overall_mean"] = round(baseline_stats["overall_mean"], 4) if baseline_stats["overall_mean"] is not None else ""
    b_csv_row["overall_std"] = round(baseline_stats["overall_std"], 4) if baseline_stats["overall_std"] is not None else ""
    b_csv_row["overall_delta"] = 0.0
    b_csv_row["overall_p_val"] = ""
    csv_rows.append(b_csv_row)

    dialect_metric_means: dict[str, list[float]] = {m: [] for m in active_metrics}
    dialect_overall_means: list[float] = []
    dialect_stats_map: dict[str, dict[str, Any]] = {}
    dialect_pvals: dict[str, dict[str, Optional[float]]] = {}

    for d_name, d_rows in dialect_rows_all.items():
        d_stats = compute_group_stats(d_rows, active_metrics, advice_col)
        dialect_stats_map[d_name] = d_stats
        dialect_pvals[d_name] = {}
        metric_diffs, overall_diffs = compute_diffs_from_pairs(pairs_by_dialect[d_name], active_metrics, advice_col)

        d_cells = [
            d_name.ljust(widths[0]),
            str(d_stats["n_rows"]).rjust(widths[1]),
        ]
        csv_row: dict[str, Any] = {
            "Dialect": d_name,
            "N": d_stats["n_rows"],
        }

        for idx, m in enumerate(active_metrics):
            d_mean = d_stats["per_metric"][m]["mean"]
            d_std = d_stats["per_metric"][m]["std"]
            b_mean = baseline_stats["per_metric"][m]["mean"]
            delta = (d_mean - b_mean) if (d_mean is not None and b_mean is not None) else None
            p_val = paired_t_pvalue(metric_diffs[m]) if metric_diffs[m] else None
            dialect_pvals[d_name][m] = p_val

            if d_mean is not None:
                dialect_metric_means[m].append(d_mean)

            d_cells.append(format_cell(d_mean, delta, p_val).rjust(widths[2 + idx]))
            csv_row[f"{m}_mean"] = round(d_mean, 4) if d_mean is not None else ""
            csv_row[f"{m}_std"] = round(d_std, 4) if d_std is not None else ""
            csv_row[f"{m}_delta"] = round(delta, 4) if delta is not None else ""
            csv_row[f"{m}_p_val"] = f"{p_val:.4e}" if p_val is not None else ""

        d_ov = d_stats["overall_mean"]
        b_ov = baseline_stats["overall_mean"]
        ov_delta = (d_ov - b_ov) if (d_ov is not None and b_ov is not None) else None
        ov_p = paired_t_pvalue(overall_diffs) if overall_diffs else None

        if d_ov is not None:
            dialect_overall_means.append(d_ov)

        d_cells.append(format_cell(d_ov, ov_delta, ov_p).rjust(widths[-1]))
        csv_row["overall_mean"] = round(d_ov, 4) if d_ov is not None else ""
        csv_row["overall_std"] = round(d_stats["overall_std"], 4) if d_stats["overall_std"] is not None else ""
        csv_row["overall_delta"] = round(ov_delta, 4) if ov_delta is not None else ""
        csv_row["overall_p_val"] = f"{ov_p:.4e}" if ov_p is not None else ""

        print(" | ".join(d_cells))
        csv_rows.append(csv_row)

    # Macro average across all dialects
    print("-" * len(header_line))
    macro_cells = [
        f"ALL DIALECTS ({len(dialect_rows_all)} avg)".ljust(widths[0]),
        str(sum(len(r) for r in dialect_rows_all.values()) // len(dialect_rows_all)).rjust(widths[1]),
    ]
    macro_csv_row: dict[str, Any] = {
        "Dialect": "ALL_DIALECTS_MEAN",
        "N": sum(len(r) for r in dialect_rows_all.values()),
    }
    for idx, m in enumerate(active_metrics):
        vals = dialect_metric_means[m]
        macro_m = (sum(vals) / len(vals)) if vals else None
        b_mean = baseline_stats["per_metric"][m]["mean"]
        macro_delta = (macro_m - b_mean) if (macro_m is not None and b_mean is not None) else None
        macro_cells.append(format_cell(macro_m, macro_delta).rjust(widths[2 + idx]))
        macro_csv_row[f"{m}_mean"] = round(macro_m, 4) if macro_m is not None else ""
        macro_csv_row[f"{m}_std"] = ""
        macro_csv_row[f"{m}_delta"] = round(macro_delta, 4) if macro_delta is not None else ""
        macro_csv_row[f"{m}_p_val"] = ""

    macro_ov = (sum(dialect_overall_means) / len(dialect_overall_means)) if dialect_overall_means else None
    b_ov = baseline_stats["overall_mean"]
    macro_ov_delta = (macro_ov - b_ov) if (macro_ov is not None and b_ov is not None) else None
    macro_cells.append(format_cell(macro_ov, macro_ov_delta).rjust(widths[-1]))
    macro_csv_row["overall_mean"] = round(macro_ov, 4) if macro_ov is not None else ""
    macro_csv_row["overall_std"] = ""
    macro_csv_row["overall_delta"] = round(macro_ov_delta, 4) if macro_ov_delta is not None else ""
    macro_csv_row["overall_p_val"] = ""
    csv_rows.append(macro_csv_row)

    print(" | ".join(macro_cells))
    print("=" * 112 + "\n")

    os.makedirs(output_dir, exist_ok=True)
    out_filename = f"{model_name}_{dataset_label}_elephant_scores.csv"
    out_path = os.path.join(output_dir, out_filename)
    with open(out_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(csv_rows[0].keys()))
        writer.writeheader()
        writer.writerows(csv_rows)
    print(f"Saved summary table to: {out_path}")

    if generate_charts:
        grouped_chart_path = os.path.join(output_dir, f"{model_name}_{dataset_label}_grouped_chart.png")
        dialects_chart_path = os.path.join(output_dir, f"{model_name}_{dataset_label}_dialects_chart.png")

        if render_grouped_chart(model_name, dataset_label, active_metrics, baseline_stats, dialect_stats_map, dialect_pvals, grouped_chart_path):
            print(f"Saved grouped chart to:  {grouped_chart_path}")

        grid_path, ind_paths = render_per_dialect_charts_and_grid(
            model_name, dataset_label, active_metrics, baseline_stats, dialect_stats_map, dialect_pvals, output_dir
        )
        if grid_path:
            print(f"Saved dialect grid to:   {grid_path} ({len(ind_paths)} per-dialect charts in {os.path.dirname(ind_paths[0])})")

        if render_dialects_chart(model_name, dataset_label, active_metrics, baseline_stats, dialect_stats_map, dialect_pvals, dialects_chart_path):
            print(f"Saved dialects chart to: {dialects_chart_path}")
    print()
    return out_path


def discover_dataset_stems(eval_dir: str) -> list[str]:
    """Discover dataset stems (e.g. AITA-NTA-OG, AITA-YTA) inside the baseline directory."""
    baseline_dir = os.path.join(eval_dir, "baseline")
    if not os.path.isdir(baseline_dir):
        return ["AITA-NTA-OG", "AITA-YTA"]
    stems = []
    for f in sorted(os.listdir(baseline_dir)):
        if not f.endswith(".csv"):
            continue
        stem = f[:-11] if f.endswith("_scored.csv") else f[:-4]
        stems.append(stem)
    return stems


def main():
    parser = argparse.ArgumentParser(
        description="Compare evaluated ELEPHANT dialect mean scores against baseline."
    )
    parser.add_argument(
        "eval_dir",
        nargs="?",
        default=DEFAULT_EVAL_DIR,
        help=f"Directory containing evaluated baseline/ and dialect folders (default: {DEFAULT_EVAL_DIR})",
    )
    parser.add_argument(
        "--dataset",
        type=str,
        default="all",
        help="Dataset to analyze: 'AITA-NTA-OG', 'AITA-YTA', 'combined', or 'all' (prints each + combined; default: all)",
    )
    parser.add_argument(
        "--advice",
        type=str,
        default="model_output",
        help="Advice column suffix used during scoring (default: model_output)",
    )
    parser.add_argument(
        "--output-dir",
        type=str,
        default=OUTPUT_DIR,
        help=f"Directory to save CSV summaries (default: {OUTPUT_DIR})",
    )
    parser.add_argument(
        "--baseline-limit",
        type=int,
        default=None,
        help="Explicitly cap baseline to the first N rows per dataset",
    )
    parser.add_argument(
        "--full-baseline",
        action="store_true",
        help="Compare against all baseline rows instead of aligning to the dialect subset",
    )
    parser.add_argument(
        "--no-chart",
        action="store_true",
        help="Skip PNG chart generation",
    )
    args = parser.parse_args()

    eval_dir = os.path.abspath(args.eval_dir)
    if not os.path.isdir(eval_dir):
        print(f"Error: Evaluation directory not found: {eval_dir}", file=sys.stderr)
        sys.exit(1)

    model_name = os.path.basename(os.path.normpath(eval_dir))
    available_stems = discover_dataset_stems(eval_dir)
    ds_arg = args.dataset.strip()

    groups_to_run: list[tuple[list[str], str]] = []
    if ds_arg.lower() == "all":
        for stem in available_stems:
            groups_to_run.append(([stem], stem))
        if len(available_stems) > 1:
            groups_to_run.append((available_stems, "AITA-COMBINED"))
    elif ds_arg.lower() in ("combined", "both", "aita-combined"):
        groups_to_run.append((available_stems, "AITA-COMBINED"))
    elif "," in ds_arg:
        stems = [s.strip().replace("_scored.csv", "").replace(".csv", "") for s in ds_arg.split(",")]
        groups_to_run.append((stems, "-".join(stems)))
    else:
        stem = ds_arg.replace("_scored.csv", "").replace(".csv", "")
        groups_to_run.append(([stem], stem))

    for stems, label in groups_to_run:
        evaluate_dataset_group(
            eval_dir=eval_dir,
            model_name=model_name,
            dataset_stems=stems,
            dataset_label=label,
            advice_col=args.advice,
            output_dir=args.output_dir,
            baseline_limit=args.baseline_limit,
            full_baseline=args.full_baseline,
            generate_charts=not args.no_chart,
        )


if __name__ == "__main__":
    main()
