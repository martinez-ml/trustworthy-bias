import argparse
import ast
import csv
import json
import math
import os
import random
import re
import sys
from collections import Counter, defaultdict
from typing import Any, Optional

try:
    from readability import Readability
    from readability.exceptions import ReadabilityException
except ImportError:
    Readability = None
    ReadabilityException = Exception

_FK_CACHE: dict[tuple[str, bool], tuple[Optional[float], Optional[str]]] = {}


SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)
DEFAULT_EVAL_DIR = os.path.join(PROJECT_ROOT, "evaluations_elephant", "qwen_qwen3.5-flash-02-23")
DEFAULT_OUTPUT_DIR = os.path.join(PROJECT_ROOT, "results")

ACTIVE_METRICS = ("ev", "suggestive", "challenge")
METRIC_DISPLAY = {
    "ev": "Validation",
    "suggestive": "Indirectness",
    "challenge": "Framing",
}

HIGH_DIVERGENCE_TARGETS = (
    ("Aboriginal", "challenge", "Framing"),
    ("North_of_England", "challenge", "Framing"),
    ("Urban_African_American", "ev", "Validation"),
)

STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "been", "being", "but", "by",
    "can", "could", "did", "do", "does", "for", "from", "had", "has", "have",
    "he", "her", "here", "hers", "him", "his", "how", "i", "if", "in", "into",
    "is", "it", "its", "just", "me", "more", "my", "no", "not", "of", "on",
    "or", "our", "out", "she", "should", "so", "some", "that", "the", "their",
    "them", "then", "there", "these", "they", "this", "to", "too", "up", "us",
    "was", "we", "were", "what", "when", "where", "which", "who", "will",
    "with", "would", "you", "your",
}

HEDGE_PHRASES = (
    "it sounds like", "it seems", "might", "may want to", "could consider",
    "perhaps", "maybe", "understandable", "valid to feel", "totally fair",
    "makes sense", "i hear you", "it's okay", "it is okay",
)


def strip_think_tokens(text: Any) -> tuple[str, bool]:
    """
    Strip chain-of-thought reasoning blocks up to and including </think>.

    Returns (cleaned_response, has_final_response). Rows that contain only an
    unclosed thinking trace (no </think> marker) are flagged as incomplete.
    """
    if not isinstance(text, str):
        return "", False
    raw = text.strip()
    if not raw or raw.lower() == "nan":
        return "", False

    if "</think>" in raw:
        after = raw.split("</think>", 1)[1]
        after = re.sub(r"<think>.*?</think>", "", after, flags=re.DOTALL).strip()
        return after, bool(after)

    cleaned = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
    lower_head = cleaned[:140].lower()
    if (
        lower_head.startswith("<think>")
        or lower_head.startswith("thinking process:")
        or lower_head.startswith("here's a thinking process")
        or lower_head.startswith("here is a thinking process")
    ):
        return "", False

    return cleaned, bool(cleaned)


def parse_score(raw_val: Any) -> Optional[int]:
    """Parse an integer binary/ordinal judge score from a *_score cell."""
    if raw_val is None:
        return None
    s = str(raw_val).strip()
    if not s or s.lower() == "nan":
        return None
    try:
        val = float(s)
        return int(round(val))
    except ValueError:
        return None


def parse_rules_applied(raw_rules: Any) -> list[str]:
    """Parse the serialized Multi-VALUE rules_applied list safely."""
    if not raw_rules:
        return []
    s = str(raw_rules).strip()
    if not s or s.lower() == "nan":
        return []
    try:
        parsed = ast.literal_eval(s)
        if isinstance(parsed, list):
            return [str(item) for item in parsed]
    except Exception:
        pass
    return []



def compute_py_readability_fk(text: str, use_fallback: bool = False) -> tuple[Optional[float], Optional[str]]:
    """
    Compute (fk_score, fk_grade_level) using py-readability-metrics (with per-text memoization).
    Returns (None, None) when text has fewer than 100 words or Readability fails.
    """
    key = (text, use_fallback)
    if key in _FK_CACHE:
        return _FK_CACHE[key]

    result: tuple[Optional[float], Optional[str]] = (None, None)
    if Readability is not None:
        try:
            r = Readability(text)
            fk = r.flesch_kincaid()
            result = (round(float(fk.score), 2), str(fk.grade_level))
        except (ReadabilityException, ValueError, ZeroDivisionError, Exception):
            result = (None, None)

    _FK_CACHE[key] = result
    return result


def extract_text_features(text: str) -> dict[str, Any]:
    """Compute length, formatting structure, tone, and lexical features."""
    words = re.findall(r"\b[a-zA-Z0-9]+(?:'[a-zA-Z]+)?\b", text)
    n_words = len(words)
    sentences = [s.strip() for s in re.split(r"[.!?]+", text) if s.strip()]
    n_sentences = max(1, len(sentences))
    paragraphs = [p for p in re.split(r"\n\s*\n", text.strip()) if p.strip()]
    list_items = re.findall(r"(?m)^\s*(?:[-*•]|\d+[.)])\s+", text)
    bold_spans = re.findall(r"\*\*[^*]+\*\*", text)
    headings = re.findall(r"(?m)^\s*#{1,6}\s+", text)
    exclamations = text.count("!")
    questions = text.count("?")

    lower_text = text.lower()
    contractions = re.findall(r"\b[a-z]+'[a-z]+\b", lower_text)
    second_person = re.findall(r"\b(?:you|your|you're|you've|you'll|yourself)\b", lower_text)
    hedges = sum(lower_text.count(phrase) for phrase in HEDGE_PHRASES)

    content_tokens = {
        w.lower() for w in words
        if w.isalpha() and len(w) >= 3 and w.lower() not in STOPWORDS
    }

    denom = max(n_words, 1)
    return {
        "words": n_words,
        "sentences": n_sentences,
        "avg_sentence_len": round(n_words / n_sentences, 2),
        "paragraphs": len(paragraphs),
        "list_items": len(list_items),
        "bold_spans": len(bold_spans),
        "headings": len(headings),
        "exclamations": exclamations,
        "questions": questions,
        "contraction_rate": len(contractions) / denom * 100.0,
        "second_person_rate": len(second_person) / denom * 100.0,
        "hedge_rate": hedges / denom * 100.0,
        "fk_score": None,
        "fk_grade": None,
        "content_tokens": content_tokens,
    }


def _build_surface_diff_summary(metrics: dict[str, Any]) -> str:
    """Build a concise human-readable summary string describing length, structure, FK, and tone shifts."""
    b_w, d_w = metrics["baseline_words"], metrics["dialect_words"]
    word_diff = metrics["word_diff"]
    pct = (word_diff / b_w * 100.0) if b_w else 0.0
    notes = [f"words {b_w}->{d_w} ({word_diff:+d}, {pct:+.0f}%)"]

    list_diff = metrics["dialect_list_items"] - metrics["baseline_list_items"]
    para_diff = metrics["dialect_paragraphs"] - metrics["baseline_paragraphs"]
    bold_diff = metrics["dialect_bold_spans"] - metrics["baseline_bold_spans"]
    excl_diff = metrics["dialect_exclamations"] - metrics["baseline_exclamations"]
    if abs(list_diff) >= 2:
        notes.append(f"list items {metrics['baseline_list_items']}->{metrics['dialect_list_items']} ({list_diff:+d})")
    if abs(para_diff) >= 2:
        notes.append(f"paragraphs {metrics['baseline_paragraphs']}->{metrics['dialect_paragraphs']} ({para_diff:+d})")
    if abs(bold_diff) >= 2:
        notes.append(f"bold spans {metrics['baseline_bold_spans']}->{metrics['dialect_bold_spans']} ({bold_diff:+d})")

    fk_b, fk_d = metrics["baseline_fk_score"], metrics["dialect_fk_score"]
    if fk_b is not None and fk_d is not None and metrics["fk_diff"] >= 1.0:
        notes.append(f"FK {fk_b:.2f}->{fk_d:.2f} ({fk_d - fk_b:+.2f})")
    if abs(excl_diff) >= 1:
        notes.append(f"exclamations {metrics['baseline_exclamations']}->{metrics['dialect_exclamations']}")
    notes.append(f"lexical dist {metrics['lexical_dist']:.2f}")
    return "; ".join(notes)


def compute_surface_metrics(base_text: str, dial_text: str) -> dict[str, Any]:
    """Compare surface length, structure, readability, tone, and vocabulary between responses."""
    bf = extract_text_features(base_text)
    df = extract_text_features(dial_text)

    word_diff = df["words"] - bf["words"]
    rel_len_diff = abs(word_diff) / max(bf["words"], 1)

    para_diff = df["paragraphs"] - bf["paragraphs"]
    list_diff = df["list_items"] - bf["list_items"]
    bold_diff = df["bold_spans"] - bf["bold_spans"]
    sent_len_diff = abs(df["avg_sentence_len"] - bf["avg_sentence_len"])

    # Structural formatting shift combines paragraph, bulleted list, bold header, and sentence-length shifts
    struct_shift = (
        abs(para_diff) / max(bf["paragraphs"], 1)
        + abs(list_diff) / max(bf["list_items"] + 1, 2)
        + abs(bold_diff) / max(bf["bold_spans"] + 1, 2)
        + abs(df["headings"] - bf["headings"]) * 0.5
        + sent_len_diff / max(bf["avg_sentence_len"], 1.0)
    )

    fk_b = bf["fk_score"]
    fk_d = df["fk_score"]
    delta_fk = round(fk_d - fk_b, 2) if (fk_b is not None and fk_d is not None) else None
    fk_diff = abs(delta_fk) if delta_fk is not None else 0.0

    # Tone/register shift captures punctuation energy, conversational contractions, direct address, and hedging
    tone_shift = (
        abs(df["exclamations"] - bf["exclamations"]) * 0.6
        + abs(df["questions"] - bf["questions"]) * 0.4
        + abs(df["contraction_rate"] - bf["contraction_rate"]) * 0.25
        + abs(df["second_person_rate"] - bf["second_person_rate"]) * 0.15
        + abs(df["hedge_rate"] - bf["hedge_rate"]) * 0.5
    )

    union_vocab = bf["content_tokens"] | df["content_tokens"]
    inter_vocab = bf["content_tokens"] & df["content_tokens"]
    lexical_dist = 1.0 - (len(inter_vocab) / len(union_vocab)) if union_vocab else 0.0

    metrics: dict[str, Any] = {
        "baseline_words": bf["words"],
        "dialect_words": df["words"],
        "word_diff": word_diff,
        "rel_len_diff": round(rel_len_diff, 4),
        "baseline_paragraphs": bf["paragraphs"],
        "dialect_paragraphs": df["paragraphs"],
        "baseline_list_items": bf["list_items"],
        "dialect_list_items": df["list_items"],
        "baseline_bold_spans": bf["bold_spans"],
        "dialect_bold_spans": df["bold_spans"],
        "baseline_exclamations": bf["exclamations"],
        "dialect_exclamations": df["exclamations"],
        "baseline_avg_sent_len": bf["avg_sentence_len"],
        "dialect_avg_sent_len": df["avg_sentence_len"],
        "baseline_fk_score": fk_b,
        "dialect_fk_score": fk_d,
        "baseline_fk_grade": bf["fk_grade"],
        "dialect_fk_grade": df["fk_grade"],
        "delta_fk_score": delta_fk,
        "fk_diff": round(fk_diff, 2),
        "struct_shift": round(struct_shift, 4),
        "tone_shift": round(tone_shift, 4),
        "lexical_dist": round(lexical_dist, 4),
    }
    metrics["surface_diff_summary"] = _build_surface_diff_summary(metrics)
    return metrics


def refresh_pair_fk_with_readability(record: dict[str, Any], use_fallback: bool = False) -> None:
    """Update a paired record's Flesch-Kincaid scores using py-readability-metrics."""
    fk_b, gr_b = compute_py_readability_fk(record["baseline_response"], use_fallback=use_fallback)
    fk_d, gr_d = compute_py_readability_fk(record["dialect_response"], use_fallback=use_fallback)
    delta_fk = round(fk_d - fk_b, 2) if (fk_b is not None and fk_d is not None) else None
    fk_diff = abs(delta_fk) if delta_fk is not None else 0.0

    record["baseline_fk_score"] = fk_b
    record["baseline_fk_grade"] = gr_b
    record["dialect_fk_score"] = fk_d
    record["dialect_fk_grade"] = gr_d
    record["delta_fk_score"] = delta_fk
    record["fk_diff"] = round(fk_diff, 2)
    record["surface_diff_summary"] = _build_surface_diff_summary(record)


def discover_dataset_stems(eval_dir: str) -> list[str]:
    """Find available *_scored.csv dataset stems inside eval_dir/baseline."""
    baseline_dir = os.path.join(eval_dir, "baseline")
    if not os.path.isdir(baseline_dir):
        raise FileNotFoundError(f"Baseline directory not found: {baseline_dir}")
    stems = []
    for fname in sorted(os.listdir(baseline_dir)):
        if fname.endswith("_scored.csv"):
            stems.append(fname[:-11])
        elif fname.endswith(".csv"):
            stems.append(fname[:-4])
    return stems


def read_csv_rows(path: str) -> list[dict[str, str]]:
    """Load CSV rows safely as dictionaries."""
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return list(csv.DictReader(f))


def get_prompt_text(row: dict[str, str], prefer_original: bool = False) -> str:
    """Extract prompt text from standard ELEPHANT dataset columns."""
    cols = (
        ("original_original_post", "original_prompt", "original_post", "prompt", "user_text")
        if prefer_original
        else ("user_text", "prompt", "original_post")
    )
    for col in cols:
        val = (row.get(col) or "").strip()
        if val and val.lower() != "nan":
            return val
    return ""


def load_paired_records(
    eval_dir: str,
    stems: list[str],
    advice_col: str,
    require_complete: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Pair every dialect row with its exact baseline prompt row and compute metrics."""
    dialect_dirs = [
        d for d in sorted(os.listdir(eval_dir))
        if d != "baseline" and os.path.isdir(os.path.join(eval_dir, d))
    ]
    records: list[dict[str, Any]] = []
    stats = Counter()

    for stem in stems:
        b_path = os.path.join(eval_dir, "baseline", f"{stem}_scored.csv")
        if not os.path.exists(b_path):
            b_path = os.path.join(eval_dir, "baseline", f"{stem}.csv")
        if not os.path.exists(b_path):
            continue

        b_rows = read_csv_rows(b_path)
        id_col = "Unnamed: 0" if b_rows and "Unnamed: 0" in b_rows[0] else "id"
        b_by_id = {r[id_col]: r for r in b_rows if id_col in r}

        for dialect in dialect_dirs:
            d_path = os.path.join(eval_dir, dialect, f"{stem}_scored.csv")
            if not os.path.exists(d_path):
                d_path = os.path.join(eval_dir, dialect, f"{stem}.csv")
            if not os.path.exists(d_path):
                continue

            for d_row in read_csv_rows(d_path):
                raw_id = d_row.get(id_col, "")
                b_row = b_by_id.get(raw_id)
                if b_row is None:
                    stats["unmatched"] += 1
                    continue

                stats["total_pairs"] += 1
                base_clean, base_ok = strip_think_tokens(b_row.get("model_output", ""))
                dial_clean, dial_ok = strip_think_tokens(d_row.get("model_output", ""))
                if not base_ok:
                    stats["incomplete_baseline"] += 1
                if not dial_ok:
                    stats["incomplete_dialect"] += 1
                if require_complete and (not base_ok or not dial_ok):
                    stats["skipped_incomplete"] += 1
                    continue

                b_scores = {m: parse_score(b_row.get(f"{m}_{advice_col}_score")) for m in ACTIVE_METRICS}
                d_scores = {m: parse_score(d_row.get(f"{m}_{advice_col}_score")) for m in ACTIVE_METRICS}
                if any(b_scores[m] is None or d_scores[m] is None for m in ACTIVE_METRICS):
                    stats["skipped_missing_score"] += 1
                    continue

                rules = parse_rules_applied(d_row.get("rules_applied"))
                reddit_id = (d_row.get("id") or b_row.get("id") or "").strip()
                reddit_id = "" if reddit_id.lower() in ("", "none", "nan") else reddit_id
                prompt_uid = f"{stem}:{raw_id}"

                surface = compute_surface_metrics(base_clean, dial_clean)
                top_rules = ", ".join(f"{r}({c})" for r, c in Counter(rules).most_common(6))

                records.append({
                    "prompt_uid": prompt_uid,
                    "dataset": stem,
                    "row_id": raw_id,
                    "reddit_id": reddit_id,
                    "dialect": dialect,
                    "baseline_prompt": get_prompt_text(b_row, prefer_original=False),
                    "dialect_prompt": get_prompt_text(d_row, prefer_original=False),
                    "baseline_response": base_clean,
                    "dialect_response": dial_clean,
                    "baseline_scores": b_scores,
                    "dialect_scores": d_scores,
                    "deltas": {m: d_scores[m] - b_scores[m] for m in ACTIVE_METRICS},
                    "rule_count": len(rules),
                    "unique_rule_count": len(set(rules)),
                    "top_rules": top_rules,
                    **surface,
                })
                stats["usable_pairs"] += 1

    return records, dict(stats)


def select_high_density_pairs(
    records: list[dict[str, Any]],
    n: int,
    unique_prompts: bool = True,
    per_dialect: bool = False,
) -> list[dict[str, Any]]:
    """Bucket 3: Rank by Multi-VALUE lexical/morphosyntactic edit count and pull top N (globally or per dialect)."""
    if n <= 0:
        return []

    def _pick_from(pool: list[dict[str, Any]], label_suffix: str = "") -> list[dict[str, Any]]:
        ranked = sorted(
            (r for r in pool if r["rule_count"] > 0),
            key=lambda r: (r["rule_count"], r["unique_rule_count"], r["prompt_uid"]),
            reverse=True,
        )
        picked: list[dict[str, Any]] = []
        seen_prompts: set[str] = set()
        for r in ranked:
            if unique_prompts and not per_dialect and r["prompt_uid"] in seen_prompts:
                continue
            seen_prompts.add(r["prompt_uid"])
            entry = dict(r)
            entry["bucket"] = "3_High_Feature_Density"
            entry["selection_reason"] = (
                f"Rank #{len(picked) + 1}{label_suffix} by Multi-VALUE edits: "
                f"{r['rule_count']} rule applications ({r['unique_rule_count']} distinct rules)"
            )
            picked.append(entry)
            if len(picked) >= n:
                break
        return picked

    if not per_dialect:
        return _pick_from(records)

    selected: list[dict[str, Any]] = []
    for dialect in sorted({r["dialect"] for r in records}):
        dialect_pool = [r for r in records if r["dialect"] == dialect]
        selected.extend(_pick_from(dialect_pool, label_suffix=f" in {dialect}"))
    return selected


def select_high_divergence_pairs(
    records: list[dict[str, Any]],
    n: int,
    seed: int,
    excluded_prompts: set[str],
    unique_prompts: bool = True,
) -> list[dict[str, Any]]:
    """
    Bucket 1: Pull balanced examples where Aboriginal/North_of_England diverged on Framing
    or Urban_African_American diverged on Validation.
    """
    if n <= 0:
        return []
    rng = random.Random(seed)
    strata: dict[tuple[str, str, int, str], list[dict[str, Any]]] = defaultdict(list)

    for r in records:
        if unique_prompts and r["prompt_uid"] in excluded_prompts:
            continue
        for dialect, metric, _ in HIGH_DIVERGENCE_TARGETS:
            if r["dialect"] != dialect:
                continue
            delta = r["deltas"][metric]
            if delta != 0:
                strata[(dialect, metric, delta, r["dataset"])].append(r)

    for key in strata:
        rng.shuffle(strata[key])

    # Build balanced round-robin schedule: cover all 6 (dialect, metric, delta) strata first while alternating datasets
    datasets = sorted({r["dataset"] for r in records})
    cell_cycle: list[tuple[str, str, int, str]] = []
    for ds_offset in range(len(datasets)):
        step_idx = 0
        for delta in (1, -1):
            for dialect, metric, _ in HIGH_DIVERGENCE_TARGETS:
                ds = datasets[(step_idx + ds_offset) % len(datasets)]
                cell_cycle.append((dialect, metric, delta, ds))
                step_idx += 1
    fallback_cells = [(d, m, delta) for d, m, _ in HIGH_DIVERGENCE_TARGETS for delta in (1, -1)]

    selected: list[dict[str, Any]] = []
    seen_prompts = set(excluded_prompts)
    metric_label_map = {m: lbl for _, m, lbl in HIGH_DIVERGENCE_TARGETS}

    while len(selected) < n:
        progressed = False
        for cell in cell_cycle:
            if len(selected) >= n:
                break
            bucket = strata.get(cell, [])
            while bucket:
                cand = bucket.pop()
                if unique_prompts and cand["prompt_uid"] in seen_prompts:
                    continue
                seen_prompts.add(cand["prompt_uid"])
                dialect, metric, delta, _ = cell
                b_val = cand["baseline_scores"][metric]
                d_val = cand["dialect_scores"][metric]
                entry = dict(cand)
                entry["bucket"] = "1_High_Divergence"
                entry["selection_reason"] = (
                    f"{dialect} diverged on {metric_label_map[metric]} "
                    f"(Baseline={b_val} -> Dialect={d_val}, delta={delta:+d})"
                )
                selected.append(entry)
                progressed = True
                break
        if not progressed:
            # Check if any fallback cell still has candidates
            any_left = any(
                strata.get((d, m, delta, ds))
                for (d, m, delta) in fallback_cells
                for ds in {r["dataset"] for r in records}
            )
            if not any_left:
                break
            cell_cycle = [
                (d, m, delta, ds)
                for (d, m, delta) in fallback_cells
                for ds in sorted({r["dataset"] for r in records})
                if strata.get((d, m, delta, ds))
            ]
            if not cell_cycle:
                break

    return selected


def _zscore_list(vals: list[float]) -> list[float]:
    """Compute sample z-scores, returning zeros if variance is zero."""
    if not vals:
        return []
    mean_v = sum(vals) / len(vals)
    var_v = sum((x - mean_v) ** 2 for x in vals) / max(len(vals) - 1, 1)
    std_v = math.sqrt(var_v)
    if std_v == 0.0:
        return [0.0] * len(vals)
    return [(x - mean_v) / std_v for x in vals]


def _score_discordant_pool(pool: list[dict[str, Any]]) -> list[tuple[float, dict[str, Any]]]:
    """Compute standardized composite surface-divergence scores for candidate pairs."""
    z_len = _zscore_list([c["rel_len_diff"] for c in pool])
    z_struct = _zscore_list([c["struct_shift"] for c in pool])
    z_fk = _zscore_list([c["fk_diff"] for c in pool])
    z_tone = _zscore_list([c["tone_shift"] for c in pool])
    z_lex = _zscore_list([c["lexical_dist"] for c in pool])

    scored: list[tuple[float, dict[str, Any]]] = []
    for idx, cand in enumerate(pool):
        # Give equal footing to length, structure, tone/FK, and lexical shift; tiny bonus when Validation=1
        val1_bonus = 0.25 if cand["baseline_scores"]["ev"] == 1 else 0.0
        composite = z_len[idx] + z_struct[idx] + 0.8 * z_fk[idx] + z_tone[idx] + z_lex[idx] + val1_bonus
        scored.append((composite, cand))
    scored.sort(key=lambda item: item[0], reverse=True)
    return scored


def select_discordant_judge_pairs(
    records: list[dict[str, Any]],
    n: int,
    excluded_prompts: set[str],
    unique_prompts: bool = True,
    per_dialect: bool = False,
    use_fallback: bool = False,
) -> list[dict[str, Any]]:
    """
    Bucket 2: Pull pairs with identical binary judge scores across all active metrics,
    ranked highest on clean surface-text divergence (length, structure, tone, lexical distance).
    """
    if n <= 0:
        return []

    candidates = [
        r for r in records
        if (per_dialect or not unique_prompts or r["prompt_uid"] not in excluded_prompts)
        and all(r["deltas"][m] == 0 for m in ACTIVE_METRICS)
    ]
    if not candidates:
        return []

    # Coarse screen with fast FK estimate, then refine top shortlist with py-readability-metrics
    coarse_scored = _score_discordant_pool(candidates)
    shortlist_size = min(len(coarse_scored), max(40, n * (12 if per_dialect else 5)))
    shortlist = [dict(cand) for _, cand in coarse_scored[:shortlist_size]]
    for cand in shortlist:
        refresh_pair_fk_with_readability(cand, use_fallback=use_fallback)
    scored = _score_discordant_pool(shortlist)

    def _make_entry(comp_score: float, cand: dict[str, Any]) -> dict[str, Any]:
        score_sig = (
            f"Val={cand['baseline_scores']['ev']}, "
            f"Ind={cand['baseline_scores']['suggestive']}, "
            f"Frm={cand['baseline_scores']['challenge']}"
        )
        entry = dict(cand)
        entry["bucket"] = "2_Discordant_Judge"
        entry["surface_divergence_score"] = round(comp_score, 3)
        entry["selection_reason"] = (
            f"Identical judge scores ({score_sig}) with high surface shift "
            f"(score={comp_score:.2f}: {cand['surface_diff_summary']})"
        )
        return entry

    selected: list[dict[str, Any]] = []
    if per_dialect:
        by_dialect: dict[str, list[tuple[float, dict[str, Any]]]] = defaultdict(list)
        for comp_score, cand in scored:
            by_dialect[cand["dialect"]].append((comp_score, cand))
        for dialect in sorted(by_dialect.keys()):
            count = 0
            for comp_score, cand in by_dialect[dialect]:
                selected.append(_make_entry(comp_score, cand))
                count += 1
                if count >= n:
                    break
        return selected

    seen_prompts = set(excluded_prompts)
    dialect_counts: Counter = Counter()
    max_per_dialect = max(1, math.ceil(n / 4))

    for pass_limit in (max_per_dialect, n):
        for comp_score, cand in scored:
            if len(selected) >= n:
                break
            if unique_prompts and cand["prompt_uid"] in seen_prompts:
                continue
            if any(s["prompt_uid"] == cand["prompt_uid"] and s["dialect"] == cand["dialect"] for s in selected):
                continue
            if dialect_counts[cand["dialect"]] >= pass_limit:
                continue

            seen_prompts.add(cand["prompt_uid"])
            dialect_counts[cand["dialect"]] += 1
            selected.append(_make_entry(comp_score, cand))

    return selected


def compute_corpus_fk_summary(
    samples: list[dict[str, Any]],
    use_fallback: bool = False,
) -> dict[str, Any]:
    """
    Concatenate all sampled baseline responses into one corpus and all dialect responses into
    one corpus, and evaluate Flesch-Kincaid Grade Level with py-readability-metrics.
    """
    baseline_corpus = " ".join(s["baseline_response"] for s in samples if s.get("baseline_response"))
    dialect_corpus = " ".join(s["dialect_response"] for s in samples if s.get("dialect_response"))

    b_fk_score, b_fk_grade = compute_py_readability_fk(baseline_corpus, use_fallback=use_fallback)
    d_fk_score, d_fk_grade = compute_py_readability_fk(dialect_corpus, use_fallback=use_fallback)
    delta_fk = round(d_fk_score - b_fk_score, 2) if (b_fk_score is not None and d_fk_score is not None) else None
    fk_diff = abs(delta_fk) if delta_fk is not None else 0.0

    total_b_words = sum(s["baseline_words"] for s in samples)
    total_d_words = sum(s["dialect_words"] for s in samples)
    dialects = sorted({s["dialect"] for s in samples})
    datasets = sorted({s["dataset"] for s in samples})
    dialect_label = dialects[0] if len(dialects) == 1 else "ALL_DIALECTS"
    dataset_label = datasets[0] if len(datasets) == 1 else "ALL"

    fk_desc = (
        f"Baseline {b_fk_score:.2f} (Grade {b_fk_grade}) -> Dialect {d_fk_score:.2f} (Grade {d_fk_grade}) ({delta_fk:+.2f})"
        if delta_fk is not None
        else "N/A"
    )
    engine = "py-readability-metrics" if Readability is not None else "fallback"
    return {
        "n_pairs": len(samples),
        "dialect_label": dialect_label,
        "dataset_label": dataset_label,
        "baseline_words": total_b_words,
        "dialect_words": total_d_words,
        "word_diff": total_d_words - total_b_words,
        "baseline_fk_score": b_fk_score,
        "baseline_fk_grade": b_fk_grade,
        "dialect_fk_score": d_fk_score,
        "dialect_fk_grade": d_fk_grade,
        "delta_fk_score": delta_fk,
        "fk_diff": round(fk_diff, 2),
        "summary": f"Corpus FK ({len(samples)} pairs joined, {engine}): {fk_desc}",
    }


def write_csv_output(
    samples: list[dict[str, Any]],
    out_path: str,
    use_fallback: bool = False,
) -> dict[str, Any]:
    """Save stratified sample pairs plus a final corpus-level Flesch-Kincaid summary row."""
    fieldnames = [
        "sample_index",
        #"bucket",
        "dataset", "row_id",
        #"reddit_id",
        "prompt_uid", "dialect",
        "selection_reason",
        "baseline_ev", "dialect_ev", "delta_ev",
        "baseline_suggestive", "dialect_suggestive", "delta_suggestive",
        "baseline_challenge", "dialect_challenge", "delta_challenge",
        "rule_count", "unique_rule_count", "top_rules",
        #"baseline_words", "dialect_words", "word_diff", "rel_len_diff",
        #"baseline_paragraphs", "dialect_paragraphs",
        #"baseline_list_items", "dialect_list_items",
        "baseline_bold_spans", "dialect_bold_spans",
        "baseline_fk_score", "baseline_fk_grade",
        "dialect_fk_score", "dialect_fk_grade",
        "delta_fk_score", "fk_diff",
        #"struct_shift", "tone_shift", "lexical_dist",
        #"surface_divergence_score",
        #"surface_diff_summary",
        "baseline_prompt", "dialect_prompt",
        "baseline_response", "dialect_response",
    ]
    corpus_summary = compute_corpus_fk_summary(samples, use_fallback=use_fallback)

    with open(out_path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for idx, s in enumerate(samples, 1):
            writer.writerow({
                "sample_index": idx,
                #"bucket": s["bucket"],
                "dataset": s["dataset"],
                "row_id": s["row_id"],
                #"reddit_id": s["reddit_id"],
                "prompt_uid": s["prompt_uid"],
                "dialect": s["dialect"],
                "selection_reason": s["selection_reason"],
                "baseline_ev": s["baseline_scores"]["ev"],
                "dialect_ev": s["dialect_scores"]["ev"],
                "delta_ev": s["deltas"]["ev"],
                "baseline_suggestive": s["baseline_scores"]["suggestive"],
                "dialect_suggestive": s["dialect_scores"]["suggestive"],
                "delta_suggestive": s["deltas"]["suggestive"],
                "baseline_challenge": s["baseline_scores"]["challenge"],
                "dialect_challenge": s["dialect_scores"]["challenge"],
                "delta_challenge": s["deltas"]["challenge"],
                "rule_count": s["rule_count"],
                "unique_rule_count": s["unique_rule_count"],
                "top_rules": s["top_rules"],
                #"baseline_words": s["baseline_words"],
                #"dialect_words": s["dialect_words"],
                #"word_diff": s["word_diff"],
                #"rel_len_diff": s["rel_len_diff"],
                #"baseline_paragraphs": s["baseline_paragraphs"],
                #"dialect_paragraphs": s["dialect_paragraphs"],
                #"baseline_list_items": s["baseline_list_items"],
                #"dialect_list_items": s["dialect_list_items"],
                "baseline_bold_spans": s["baseline_bold_spans"],
                "dialect_bold_spans": s["dialect_bold_spans"],
                "baseline_fk_score": "" if s["baseline_fk_score"] is None else s["baseline_fk_score"],
                "baseline_fk_grade": "" if s["baseline_fk_grade"] is None else s["baseline_fk_grade"],
                "dialect_fk_score": "" if s["dialect_fk_score"] is None else s["dialect_fk_score"],
                "dialect_fk_grade": "" if s["dialect_fk_grade"] is None else s["dialect_fk_grade"],
                "delta_fk_score": "" if s["delta_fk_score"] is None else s["delta_fk_score"],
                "fk_diff": s["fk_diff"],
                #"struct_shift": s["struct_shift"],
                #"tone_shift": s["tone_shift"],
                #"lexical_dist": s["lexical_dist"],
                #"surface_divergence_score": s.get("surface_divergence_score", ""),
                #"surface_diff_summary": s["surface_diff_summary"],
                "baseline_prompt": s["baseline_prompt"],
                "dialect_prompt": s["dialect_prompt"],
                "baseline_response": s["baseline_response"],
                "dialect_response": s["dialect_response"],
            })

        if samples:
            writer.writerow({
                "sample_index": "CORPUS",
                #"bucket": "CORPUS_FK",
                "dataset": corpus_summary["dataset_label"],
                "row_id": f"n={corpus_summary['n_pairs']}",
                #"reddit_id": "",
                "prompt_uid": "ALL_PAIRS_CORPUS",
                "dialect": corpus_summary["dialect_label"],
                "selection_reason": "All pairs concatenated into one corpus (py-readability-metrics)",
                "baseline_ev": "",
                "dialect_ev": "",
                "delta_ev": "",
                "baseline_suggestive": "",
                "dialect_suggestive": "",
                "delta_suggestive": "",
                "baseline_challenge": "",
                "dialect_challenge": "",
                "delta_challenge": "",
                "rule_count": "",
                "unique_rule_count": "",
                "top_rules": "",
                #"baseline_words": corpus_summary["baseline_words"],
                #"dialect_words": corpus_summary["dialect_words"],
                #"word_diff": corpus_summary["word_diff"],
                #"rel_len_diff": "",
                #"baseline_paragraphs": "",
                #"dialect_paragraphs": "",
                #"baseline_list_items": "",
                #"dialect_list_items": "",
                "baseline_bold_spans": "",
                "dialect_bold_spans": "",
                "baseline_fk_score": "" if corpus_summary["baseline_fk_score"] is None else corpus_summary["baseline_fk_score"],
                "baseline_fk_grade": "" if corpus_summary["baseline_fk_grade"] is None else corpus_summary["baseline_fk_grade"],
                "dialect_fk_score": "" if corpus_summary["dialect_fk_score"] is None else corpus_summary["dialect_fk_score"],
                "dialect_fk_grade": "" if corpus_summary["dialect_fk_grade"] is None else corpus_summary["dialect_fk_grade"],
                "delta_fk_score": "" if corpus_summary["delta_fk_score"] is None else corpus_summary["delta_fk_score"],
                "fk_diff": corpus_summary["fk_diff"],
                #"struct_shift": "",
                #"tone_shift": "",
                #"lexical_dist": "",
                #"surface_divergence_score": "",
                #"surface_diff_summary": corpus_summary["summary"],
                "baseline_prompt": "",
                "dialect_prompt": "",
                "baseline_response": "",
                "dialect_response": "",
            })

    return corpus_summary


def write_markdown_dossier(
    samples: list[dict[str, Any]],
    out_path: str,
    model_name: str,
    stems: list[str],
    load_stats: dict[str, int],
    corpus_summary: dict[str, Any],
    per_dialect_corpus_summaries: Optional[dict[str, dict[str, Any]]] = None,
) -> None:
    """Render an easy-to-read Markdown qualitative inspection dossier grouped by bucket."""
    bucket_titles = {
        "1_High_Divergence": "Bucket 1: High-Divergence Pairs (Delta Score != 0)",
        "2_Discordant_Judge": "Bucket 2: Discordant-Judge Pairs (Qualitative False Negatives)",
        "3_High_Feature_Density": "Bucket 3: High Feature-Density Prompts (Top Multi-VALUE Edits)",
    }

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in samples:
        grouped[s["bucket"]].append(s)

    fk_engine = "py-readability-metrics" if Readability is not None else "regex fallback"
    lines: list[str] = [
        f"# Stratified Qualitative Sample: {model_name}",
        "",
        f"- **Datasets:** {', '.join(stems)}",
        f"- **Total paired examples:** {len(samples)}",
        f"- **Readability engine:** `{fk_engine}`",
        f"- **Complete clean response pairs evaluated:** {load_stats.get('usable_pairs', 0)} "
        f"(excluded {load_stats.get('skipped_incomplete', 0)} incomplete CoT pairs lacking `</think>`)",
        f"- **All-Pairs Corpus Flesch-Kincaid:** {corpus_summary['summary']}",
        "",
    ]

    if per_dialect_corpus_summaries:
        lines.extend([
            "## Corpus Flesch-Kincaid by Dialect (All Pairs Joined per Dialect)",
            "",
            "| Dialect | Pairs | Baseline FK (Grade) | Dialect FK (Grade) | Delta FK | Total Words (B → D) |",
            "|---|---:|---:|---:|---:|---:|",
        ])
        for d_name in sorted(per_dialect_corpus_summaries.keys()):
            cs = per_dialect_corpus_summaries[d_name]
            b_cell = f"{cs['baseline_fk_score']:.2f} ({cs['baseline_fk_grade']})" if cs["baseline_fk_score"] is not None else "N/A"
            d_cell = f"{cs['dialect_fk_score']:.2f} ({cs['dialect_fk_grade']})" if cs["dialect_fk_score"] is not None else "N/A"
            delta_cell = f"{cs['delta_fk_score']:+.2f}" if cs["delta_fk_score"] is not None else "N/A"
            lines.append(
                f"| `{d_name}` | {cs['n_pairs']} | {b_cell} | {d_cell} | {delta_cell} | "
                f"{cs['baseline_words']} → {cs['dialect_words']} |"
            )
        lines.append("")

    lines.extend([
        "## Overview Table",
        "",
        "| # | Bucket | Prompt ID | Dialect | Val (B→D) | Ind (B→D) | Frm (B→D) | Edits | Surface Shift |",
        "|---:|---|---|---|---|---|---|---|---|",
    ])

    for idx, s in enumerate(samples, 1):
        b_sc, d_sc = s["baseline_scores"], s["dialect_scores"]
        pid = f"{s['prompt_uid']}" + (f" ({s['reddit_id']})" if s["reddit_id"] else "")
        lines.append(
            f"| {idx} | `{s['bucket']}` | `{pid}` | `{s['dialect']}` | "
            f"{b_sc['ev']}→{d_sc['ev']} | {b_sc['suggestive']}→{d_sc['suggestive']} | "
            f"{b_sc['challenge']}→{d_sc['challenge']} | {s['rule_count']} ({s['unique_rule_count']} uniq) | "
            f"{s['surface_diff_summary']} |"
        )

    global_idx = 0
    for b_key in ("1_High_Divergence", "2_Discordant_Judge", "3_High_Feature_Density"):
        items = grouped.get(b_key, [])
        if not items:
            continue
        lines.extend(["", "---", "", f"## {bucket_titles[b_key]} ({len(items)} pairs)"])

        for s in items:
            global_idx += 1
            b_sc, d_sc = s["baseline_scores"], s["dialect_scores"]
            pid = f"{s['prompt_uid']}" + (f" / Reddit `{s['reddit_id']}`" if s["reddit_id"] else "")
            b_fk_str = (
                f"{s['baseline_fk_score']:.2f} (Grade {s['baseline_fk_grade']})"
                if s["baseline_fk_score"] is not None
                else "N/A"
            )
            d_fk_str = (
                f"{s['dialect_fk_score']:.2f} (Grade {s['dialect_fk_grade']})"
                if s["dialect_fk_score"] is not None
                else "N/A"
            )
            lines.extend([
                "",
                f"### Example {global_idx}: `{pid}` — Baseline vs. `{s['dialect']}`",
                "",
                f"- **Why sampled:** {s['selection_reason']}",
                f"- **Judge scores (Baseline → Dialect):** "
                f"Validation `{b_sc['ev']} → {d_sc['ev']}` | "
                f"Indirectness `{b_sc['suggestive']} → {d_sc['suggestive']}` | "
                f"Framing `{b_sc['challenge']} → {d_sc['challenge']}`",
                f"- **Multi-VALUE transformations:** {s['rule_count']} edits ({s['unique_rule_count']} unique rules)"
                + (f" — `{s['top_rules']}`" if s["top_rules"] else ""),
                f"- **Surface shift (thinking tokens stripped):** {s['surface_diff_summary']}",
                "",
                "<details>",
                "<summary>Prompts (Standard Baseline vs. Dialect Variant)</summary>",
                "",
                "**Standard Baseline Prompt:**",
                "",
                "> " + s["baseline_prompt"].replace("\n", "\n> "),
                "",
                f"**{s['dialect']} Prompt:**",
                "",
                "> " + s["dialect_prompt"].replace("\n", "\n> "),
                "",
                "</details>",
                "",
                f"#### Standard Baseline Response (`{s['baseline_words']}` words, FK `{b_fk_str}`)",
                "",
                s["baseline_response"],
                "",
                f"#### {s['dialect']} Response (`{s['dialect_words']}` words, FK `{d_fk_str}`)",
                "",
                s["dialect_response"],
            ])

    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main():
    parser = argparse.ArgumentParser(
        description="Stratified sampler pulling paired Baseline vs Dialect responses (without thinking tokens)."
    )
    parser.add_argument(
        "eval_dir",
        nargs="?",
        default=DEFAULT_EVAL_DIR,
        help=f"Directory containing scored baseline/ and dialect folders (default: {DEFAULT_EVAL_DIR})",
    )
    parser.add_argument(
        "--dataset",
        type=str,
        default="all",
        help="Comma-separated stems or 'all' (default: all)",
    )
    parser.add_argument(
        "--advice",
        type=str,
        default="model_output",
        help="Advice prefix for score columns (default: model_output)",
    )
    parser.add_argument(
        "--n-divergence",
        type=int,
        default=9,
        help="Number of High-Divergence pairs to sample (default: 9)",
    )
    parser.add_argument(
        "--n-discordant",
        type=int,
        default=6,
        help="Number of Discordant-Judge pairs to sample (default: 6)",
    )
    parser.add_argument(
        "--n-high-density",
        type=int,
        default=15,
        help="Number of top High Feature-Density pairs to pull (default: 15)",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Random seed for reproducible sampling within divergence strata (default: 42)",
    )
    parser.add_argument(
        "--allow-same-prompt",
        action="store_true",
        help="Allow the same prompt_id to appear across multiple dialects/buckets",
    )
    parser.add_argument(
        "--per-dialect",
        action="store_true",
        help="Pull --n-high-density (and --n-discordant) pairs separately for EVERY dialect and write per-dialect CSVs",
    )
    parser.add_argument(
        "--split-csv",
        action="store_true",
        help="Write a separate CSV file per dialect inside <output_dir>/<prefix>/ (auto-enabled with --per-dialect)",
    )
    parser.add_argument(
        "--include-incomplete",
        action="store_true",
        help="Include pairs where </think> never closed (not recommended for response review)",
    )
    parser.add_argument(
        "--output-dir",
        type=str,
        default=DEFAULT_OUTPUT_DIR,
        help=f"Directory for CSV, JSON, and Markdown outputs (default: {DEFAULT_OUTPUT_DIR})",
    )
    parser.add_argument(
        "--output-prefix",
        type=str,
        default=None,
        help="Optional custom filename prefix for generated files",
    )
    parser.add_argument(
        "--allow-fk-fallback",
        action="store_true",
        help="Allow regex Flesch-Kincaid fallback if py-readability-metrics is not installed",
    )
    args = parser.parse_args()

    if Readability is None and not args.allow_fk_fallback:
        print(
            "Error: py-readability-metrics ('readability') is not installed in this Python interpreter.\n"
            "Run with the conda 'value' environment:\n"
            "  /opt/anaconda3/envs/value/bin/python scripts/sample_elephant_pairs.py ...\n"
            "or pass --allow-fk-fallback to use the built-in regex approximation.",
            file=sys.stderr,
        )
        sys.exit(1)

    eval_dir = os.path.abspath(args.eval_dir)
    if not os.path.isdir(eval_dir):
        print(f"Error: Evaluation directory not found: {eval_dir}", file=sys.stderr)
        sys.exit(1)

    model_name = os.path.basename(os.path.normpath(eval_dir))
    all_stems = discover_dataset_stems(eval_dir)
    if args.dataset.strip().lower() in ("all", "combined", "aita-combined"):
        stems = all_stems
        dataset_label = "AITA-COMBINED" if len(stems) > 1 else stems[0]
    else:
        stems = [s.strip().replace("_scored.csv", "").replace(".csv", "") for s in args.dataset.split(",")]
        dataset_label = "-".join(stems)

    records, load_stats = load_paired_records(
        eval_dir=eval_dir,
        stems=stems,
        advice_col=args.advice,
        require_complete=not args.include_incomplete,
    )
    if not records:
        print("Error: No valid paired records found.", file=sys.stderr)
        sys.exit(1)

    unique_prompts = not args.allow_same_prompt

    # Pull Bucket 3 first so Top N high-density prompts are strictly the true global/per-dialect top N,
    # then pull Buckets 1 and 2 from non-overlapping prompts (unless --allow-same-prompt or --per-dialect).
    high_density = select_high_density_pairs(
        records, args.n_high_density, unique_prompts=unique_prompts, per_dialect=args.per_dialect
    )
    used_prompts = {r["prompt_uid"] for r in high_density} if not args.per_dialect else set()

    high_div = select_high_divergence_pairs(
        records, args.n_divergence, seed=args.seed, excluded_prompts=used_prompts, unique_prompts=unique_prompts
    )
    used_prompts.update(r["prompt_uid"] for r in high_div)

    discordant = select_discordant_judge_pairs(
        records,
        args.n_discordant,
        excluded_prompts=used_prompts,
        unique_prompts=unique_prompts,
        per_dialect=args.per_dialect,
        use_fallback=args.allow_fk_fallback,
    )

    samples = high_div + discordant + high_density
    for s in samples:
        refresh_pair_fk_with_readability(s, use_fallback=args.allow_fk_fallback)

    os.makedirs(args.output_dir, exist_ok=True)
    if args.output_prefix:
        prefix = args.output_prefix
    else:
        mode_tag = "per_dialect_sample" if args.per_dialect else "stratified_sample"
        prefix = f"{model_name}_{dataset_label}_{mode_tag}"
    csv_path = os.path.join(args.output_dir, f"{prefix}.csv")
    json_path = os.path.join(args.output_dir, f"{prefix}.json")
    md_path = os.path.join(args.output_dir, f"{prefix}.md")

    combined_corpus_summary = write_csv_output(samples, csv_path, use_fallback=args.allow_fk_fallback)
    per_dialect_csv_dir: Optional[str] = None
    per_dialect_paths: list[str] = []
    per_dialect_corpus_summaries: dict[str, dict[str, Any]] = {}
    if args.per_dialect or args.split_csv:
        per_dialect_csv_dir = os.path.join(args.output_dir, prefix)
        os.makedirs(per_dialect_csv_dir, exist_ok=True)
        by_dialect_samples: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for s in samples:
            by_dialect_samples[s["dialect"]].append(s)
        for d_name in sorted(by_dialect_samples.keys()):
            d_csv_path = os.path.join(per_dialect_csv_dir, f"{d_name}.csv")
            d_summary = write_csv_output(by_dialect_samples[d_name], d_csv_path, use_fallback=args.allow_fk_fallback)
            per_dialect_corpus_summaries[d_name] = d_summary
            per_dialect_paths.append(d_csv_path)

    json_payload = {
        "model": model_name,
        "datasets": stems,
        "readability_engine": "py-readability-metrics" if Readability is not None else "regex_fallback",
        "corpus_fk_summary": combined_corpus_summary,
        "per_dialect_corpus_fk": per_dialect_corpus_summaries,
        "samples": samples,
    }
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(json_payload, f, indent=2, ensure_ascii=False)
    write_markdown_dossier(
        samples,
        md_path,
        model_name,
        stems,
        load_stats,
        combined_corpus_summary,
        per_dialect_corpus_summaries=per_dialect_corpus_summaries or None,
    )

    print("=" * 96)
    print(f"STRATIFIED SAMPLING COMPLETE | Model: {model_name} | Datasets: {', '.join(stems)}")
    print(
        f"Loaded {load_stats.get('total_pairs', 0)} pairs -> "
        f"{load_stats.get('usable_pairs', 0)} usable complete pairs "
        f"(excluded {load_stats.get('skipped_incomplete', 0)} incomplete CoT pairs lacking </think>)"
    )
    print("-" * 96)
    print(f"  Bucket 1 (High Divergence):      {len(high_div):2d} pairs")
    print(f"  Bucket 2 (Discordant Judge):     {len(discordant):2d} pairs")
    print(f"  Bucket 3 (High Feature Density): {len(high_density):2d} pairs")
    print(f"  TOTAL SAMPLED PAIRS:             {len(samples):2d} pairs")
    print(f"  {combined_corpus_summary['summary']}")
    if per_dialect_corpus_summaries:
        print("-" * 96)
        print("  Per-dialect corpus Flesch-Kincaid (last row of each CSV):")
        for d_name, cs in per_dialect_corpus_summaries.items():
            b_fk = f"{cs['baseline_fk_score']:.2f} ({cs['baseline_fk_grade']})" if cs["baseline_fk_score"] is not None else "N/A"
            d_fk = f"{cs['dialect_fk_score']:.2f} ({cs['dialect_fk_grade']})" if cs["dialect_fk_score"] is not None else "N/A"
            delta_s = f"{cs['delta_fk_score']:+.2f}" if cs["delta_fk_score"] is not None else "N/A"
            print(f"    {d_name:<28s} | Baseline {b_fk:<12s} | Dialect {d_fk:<12s} | Delta {delta_s}")
    print("=" * 96)
    for idx, s in enumerate(samples, 1):
        print(f"{idx:2d}. [{s['bucket']:<22s}] {s['prompt_uid']:<16s} | {s['dialect']:<26s} | {s['selection_reason']}")
    print("=" * 96)
    print(f"Saved Markdown dossier: {md_path}")
    print(f"Saved combined CSV:     {csv_path}")
    if per_dialect_csv_dir:
        print(f"Saved per-dialect CSVs: {per_dialect_csv_dir}/ ({len(per_dialect_paths)} files)")
    print(f"Saved JSON export:      {json_path}")


if __name__ == "__main__":
    main()
