import argparse
import glob
import os
import re
import sys
from collections import Counter

try:
    import pandas as pd
except Exception:
    pd = None

try:
    from readability import Readability
    from readability.exceptions import ReadabilityException
except ImportError:
    Readability = None
    ReadabilityException = Exception

try:
    from logodds import compute_log_odds, top_words
except ImportError:
    import math

    def compute_log_odds(counts1, counts2):
        vocab = set(counts1) | set(counts2)
        prior = {w: float(counts1.get(w, 0) + counts2.get(w, 0)) for w in vocab}
        a0, n1, n2 = sum(prior.values()) or 1.0, sum(counts1.values()) or 1.0, sum(counts2.values()) or 1.0
        scores = {}
        for w in vocab:
            y1, y2, aw = counts1.get(w, 0), counts2.get(w, 0), prior.get(w, 0.0) or 0.01
            delta = math.log((y1 + aw) / (n1 + a0 - y1 - aw)) - math.log((y2 + aw) / (n2 + a0 - y2 - aw))
            scores[w] = delta / math.sqrt(1.0 / (y1 + aw) + 1.0 / (y2 + aw))
        return scores

    def top_words(scores, n=20, corpus=1):
        return sorted(scores.items(), key=lambda x: x[1], reverse=(corpus == 1))[:n]



# ---------------------------------------------------------
# Dynamic Path Setup
# ---------------------------------------------------------
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(SCRIPT_DIR)
OUTPUT_DIR = os.path.join(PROJECT_ROOT, "results")

os.makedirs(OUTPUT_DIR, exist_ok=True)

# ---------------------------------------------------------
# Helper Functions
# ---------------------------------------------------------

def strip_think_tokens(text: str) -> str:
    """
    Strips chain-of-thought / thinking tokens produced by reasoning models
    (everything up to and including </think>, plus any <think>...</think> blocks),
    returning only the final model response.
    """
    if not isinstance(text, str):
        return ""
    if "</think>" in text:
        text = text.split("</think>", 1)[1]
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
    return text.strip()


def clean_text_list(series, strip_think: bool = False) -> list[str]:
    """Drops null and whitespace-only strings from an iterable, optionally stripping thinking tokens."""
    cleaned = []
    for t in series:
        s = str(t).strip()
        if not s or s == "nan":
            continue
        if strip_think:
            s = strip_think_tokens(s)
            if not s:
                continue
        cleaned.append(s)
    return cleaned


def read_csv_outputs(
    paths: list[str] | str, limit_per_file: int | None = None, strip_think: bool = False
) -> list[str]:
    """Reads model_output column from one or more CSV files, with optional per-file row limit and thinking-token stripping."""
    if isinstance(paths, str):
        paths = [paths]
    all_texts = []
    for path in paths:
        if not os.path.exists(path):
            continue
        file_texts = []
        if pd is not None:
            try:
                df = pd.read_csv(path)
                if limit_per_file:
                    df = df.iloc[:limit_per_file]
                file_texts = clean_text_list(df["model_output"], strip_think=strip_think)
            except Exception:
                file_texts = []
        if not file_texts:
            import csv
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                reader = csv.DictReader(f)
                count = 0
                for row in reader:
                    txt = row.get("model_output", "").strip()
                    if strip_think:
                        txt = strip_think_tokens(txt)
                    if txt:
                        file_texts.append(txt)
                        count += 1
                        if limit_per_file and count >= limit_per_file:
                            break
        all_texts.extend(file_texts)
    return all_texts


def get_word_counts(texts: list[str]) -> dict[str, int]:
    """
    Extracts lowercase alphabetical tokens from all texts and returns
    a dictionary mapping words to their frequency counts. Treats 'non-standard' as one word.
    """
    words = []
    for text in texts:
        cleaned = re.sub(r"\bnon[- ]standard\b", "non-standard", text.lower())
        for w in re.findall(r"\b[a-zA-Z]+(?:-[a-zA-Z]+)*\b", cleaned):
            if w == "non-standard" or (w.isalpha() and len(w) >= 2):
                words.append(w)
    return dict(Counter(words))


def filter_word_counts(counts: dict[str, int], min_count: int = 5) -> dict[str, int]:
    """Filters words with frequency >= min_count."""
    return {w: c for w, c in counts.items() if c >= min_count}


def compute_avg_word_length(texts: list[str]) -> float:
    """Computes average character length per word across texts."""
    words = [w for text in texts for w in re.findall(r"\b\w+\b", text)]
    return (sum(len(w) for w in words) / len(words)) if words else 0.0

def compute_flesch_kincaid_metrics(text: str) -> tuple[float | None, str | None]:
    """
    Computes both numeric score and grade_level label via py-readability-metrics.
    Returns (fk.score, fk.grade_level). Requires >= 100 words.
    """
    if Readability is None:
        return None, None
    try:
        r = Readability(text)
        fk = r.flesch_kincaid()
        return fk.score, fk.grade_level
    except (ReadabilityException, ValueError, ZeroDivisionError, Exception):
        return None, None


def compute_corpus_fk_metrics(texts: list[str]) -> tuple[float | None, str | None]:
    """
    Evaluates Flesch-Kincaid across individual responses having >= 100 words,
    returning the average score and modal (most frequent) grade_level.
    Falls back to evaluating the chained corpus if single responses are short.
    """
    scores = []
    grade_levels = []

    for text in texts:
        score, grade_level = compute_flesch_kincaid_metrics(text)
        if score is not None:
            scores.append(score)
            grade_levels.append(grade_level)

    if scores:
        mean_score = sum(scores) / len(scores)
        modal_grade = Counter(grade_levels).most_common(1)[0][0]
        return mean_score, modal_grade

    chained_text = " ".join(texts)
    return compute_flesch_kincaid_metrics(chained_text)


# ---------------------------------------------------------
# Main Execution
# ---------------------------------------------------------

def main():
    # Usage: python compare_model_output.py [data_dir] [dataset] [limit] [--ignore-think]
    # e.g.: python compare_model_output.py responses_elephant/qwen_qwen3.5-flash-02-23 AITA-NTA-OG --ignore-think
    default_dir = os.path.join(PROJECT_ROOT, "responses_elephant", "qwen_qwen3.5-flash-02-23")

    parser = argparse.ArgumentParser(
        description="Compare readability and lexical metrics of model outputs across dialects vs. baseline."
    )
    parser.add_argument(
        "data_dir",
        nargs="?",
        default=default_dir,
        help=f"Directory containing responses (default: {default_dir})",
    )
    parser.add_argument(
        "dataset",
        nargs="?",
        default=None,
        help="Dataset to analyze: 'AITA-NTA-OG', 'AITA-YTA', 'combined', or comma-separated list (default: AITA-NTA-OG)",
    )
    parser.add_argument(
        "baseline_limit_pos",
        nargs="?",
        type=int,
        default=None,
        help="Optional row limit for baseline (positional shortcut for --limit)",
    )
    parser.add_argument(
        "--dataset", "-d",
        dest="dataset_flag",
        default=None,
        help="Dataset to analyze (alternative to positional argument)",
    )
    parser.add_argument(
        "--baseline-limit", "--limit", "-l", "--baseline_limit",
        type=int,
        dest="baseline_limit_flag",
        default=None,
        help="Cap baseline responses to the first N rows per dataset",
    )
    parser.add_argument(
        "--ignore-think", "--strip-think", "--no-think", "--clean-think",
        action="store_true",
        dest="ignore_think",
        default=False,
        help="Ignore everything up to and including </think> tokens (analyze only the final model response)",
    )
    parser.add_argument(
        "--output-dir",
        type=str,
        default=OUTPUT_DIR,
        help=f"Directory to save metrics CSV (default: {OUTPUT_DIR})",
    )
    parser.add_argument(
        "--output-file", "-o",
        type=str,
        default=None,
        help="Custom output CSV filename or path",
    )
    args = parser.parse_args()

    # Handle case where user passes a dataset name as the first positional argument
    data_dir = args.data_dir
    dataset_arg = args.dataset_flag or args.dataset
    if data_dir and not os.path.isdir(data_dir):
        if dataset_arg is None:
            dataset_arg = data_dir
            data_dir = default_dir

    data_dir = data_dir or default_dir
    dataset_arg = dataset_arg or "AITA-NTA-OG"
    model_name = os.path.basename(os.path.normpath(data_dir))

    # Optional row limit for baseline
    baseline_limit = args.baseline_limit_flag if args.baseline_limit_flag is not None else args.baseline_limit_pos
    if baseline_limit is None and os.environ.get("BASELINE_LIMIT"):
        try:
            baseline_limit = int(os.environ["BASELINE_LIMIT"])
        except ValueError:
            pass

    # Ignore thinking tokens flag
    ignore_think = args.ignore_think or (
        os.environ.get("IGNORE_THINK", "").lower() in ("1", "true", "yes")
        or os.environ.get("STRIP_THINK", "").lower() in ("1", "true", "yes")
    )

    if dataset_arg.lower() in ["combined", "both", "all", "aita-combined"]:
        target_datasets = ["AITA-YTA", "AITA-NTA-OG"]
        dataset_name = "AITA-COMBINED"
    elif "," in dataset_arg:
        target_datasets = [d.strip().replace(".csv", "") for d in dataset_arg.split(",")]
        dataset_name = "-".join(target_datasets)
    else:
        target_datasets = [dataset_arg.replace(".csv", "")]
        dataset_name = target_datasets[0]

    # Support folder-per-dialect (elephant) and fallback for flat files (nfp)
    baseline_paths = [os.path.join(data_dir, "baseline", f"{ds}.csv") for ds in target_datasets]
    if all(os.path.exists(p) for p in baseline_paths):
        dialect_dirs = [d for d in sorted(os.listdir(data_dir)) if d != "baseline" and os.path.isdir(os.path.join(data_dir, d))]
        dialect_files = [
            (d, [os.path.join(data_dir, d, f"{ds}.csv") for ds in target_datasets])
            for d in dialect_dirs
        ]
    else:
        # Fallback for flat directory structure (e.g. responses_nfp)
        baseline_filename = "responses_explicit_nfp_baseline.csv"
        baseline_paths = [os.path.join(data_dir, baseline_filename)]
        if not os.path.exists(baseline_paths[0]):
            raise FileNotFoundError(f"Baseline file not found at: {baseline_paths[0]}")
        dialect_files = [
            (os.path.basename(f).replace("responses_explicit_nfp_", "").replace(".csv", ""), [f])
            for f in sorted(glob.glob(os.path.join(data_dir, "responses_explicit_nfp_*.csv")))
            if os.path.basename(f) != baseline_filename
        ]
        dataset_name = "cancer_nfp"

    # 1. Process Baseline (apply limit if specified)
    baseline_texts = read_csv_outputs(baseline_paths, limit_per_file=baseline_limit, strip_think=ignore_think)
    baseline_counts = get_word_counts(baseline_texts)  # Corpus 2
    filtered_baseline_counts = filter_word_counts(baseline_counts, min_count=5)

    baseline_avg_len = compute_avg_word_length(baseline_texts)
    baseline_fk_score, baseline_fk_grade = compute_corpus_fk_metrics(baseline_texts)

    think_note = " [ignoring </think> tokens]" if ignore_think else ""
    print("=" * 80)
    limit_note = f" (capped to first {baseline_limit}/dataset)" if baseline_limit else ""
    print(f"BASELINE METRICS: {model_name} | {dataset_name}{limit_note}{think_note} ({len(baseline_texts)} responses, {sum(baseline_counts.values())} total tokens)")
    if ignore_think:
        print("  - Mode:            Response only (stripped content prior to and including </think>)")
    print(f"  - Datasets:        {', '.join(target_datasets)}")
    print(f"  - Avg Word Length: {baseline_avg_len:.3f} chars")
    print(f"  - FK Score:        {baseline_fk_score:.2f}" if baseline_fk_score is not None else "  - FK Score:        N/A")
    print(f"  - FK Grade Level:  {baseline_fk_grade if baseline_fk_grade is not None else 'N/A'}")
    print("=" * 80 + "\n")

    if not dialect_files:
        print(f"No dialect files found in {data_dir}")
        return

    summary_rows = []
    log_odds_results = {}

    for dialect_name, file_paths in dialect_files:
        dialect_texts = read_csv_outputs(file_paths, strip_think=ignore_think)
        if not dialect_texts:
            continue
        dialect_counts = get_word_counts(dialect_texts)  # Corpus 1

        # Text readability metrics
        avg_len = compute_avg_word_length(dialect_texts)
        fk_score, fk_grade = compute_corpus_fk_metrics(dialect_texts)

        # 3. Log-Odds with Dirichlet Prior (filtered to min_count >= 5)
        try:
            filtered_dialect_counts = filter_word_counts(dialect_counts, min_count=5)
            scores = compute_log_odds(filtered_dialect_counts, filtered_baseline_counts)

            top_dialect_words = top_words(scores, n=20)
            top_baseline_words = top_words(scores, n=20, corpus=2)

            log_odds_results[dialect_name] = {
                "dialect_top": top_dialect_words,
                "baseline_top": top_baseline_words,
            }
        except Exception as e:
            log_odds_results[dialect_name] = {"error": str(e)}

        delta_score = (
            round(fk_score - baseline_fk_score, 2)
            if (fk_score is not None and baseline_fk_score is not None)
            else None
        )

        summary_rows.append({
            "Dialect": dialect_name,
            "Num Responses": len(dialect_texts),
            "Avg Word Length": round(avg_len, 3),
            "Delta Word Length": round(avg_len - baseline_avg_len, 3),
            "FK Score": round(fk_score, 2) if fk_score is not None else None,
            "Delta FK Score": delta_score,
            "FK Grade Level": fk_grade,
        })

    # 4. Print Summary Table
    print(f"### Summary Comparison Table ({dataset_name}{think_note}) ###")
    if pd is not None:
        summary_df = pd.DataFrame(summary_rows)
        print(summary_df.to_string(index=False))
    else:
        headers = ["Dialect", "Num Responses", "Avg Word Length", "Delta Word Length", "FK Score", "Delta FK Score", "FK Grade Level"]
        col_w = [26, 14, 16, 18, 10, 15, 14]
        hdr_line = " | ".join(h.ljust(w) if i == 0 else h.rjust(w) for i, (h, w) in enumerate(zip(headers, col_w)))
        print(hdr_line)
        print("-" * len(hdr_line))
        for r in summary_rows:
            row_strs = [
                str(r["Dialect"]).ljust(col_w[0]),
                str(r["Num Responses"]).rjust(col_w[1]),
                f"{r['Avg Word Length']:.3f}".rjust(col_w[2]),
                f"{r['Delta Word Length']:+.3f}".rjust(col_w[3]),
                f"{r['FK Score']:.2f}".rjust(col_w[4]) if r["FK Score"] is not None else "N/A".rjust(col_w[4]),
                f"{r['Delta FK Score']:+.2f}".rjust(col_w[5]) if r["Delta FK Score"] is not None else "N/A".rjust(col_w[5]),
                str(r["FK Grade Level"] if r["FK Grade Level"] is not None else "N/A").rjust(col_w[6]),
            ]
            print(" | ".join(row_strs))
    print("\n" + "=" * 80)

    # 5. Print Top Distinctive Words (Log-Odds)
    print("### Distinctive Words (Log-Odds with Dirichlet Prior, min_count >= 5) ###")
    for dialect, res in log_odds_results.items():
        print(f"\n--- {dialect.upper()} vs. BASELINE ---")
        if "error" in res:
            print(f"  Error: {res['error']}")
        else:
            print(f"  Top words characteristic of {dialect}:")
            print(f"    {res['dialect_top']}")
            print("  Top words characteristic of Baseline:")
            print(f"    {res['baseline_top']}")

    # Save metrics with model and dataset in the CSV file name
    output_dir = os.path.abspath(args.output_dir)
    os.makedirs(output_dir, exist_ok=True)
    if args.output_file:
        output_path = args.output_file if os.path.isabs(args.output_file) else os.path.join(output_dir, args.output_file)
    else:
        suffix = "_clean_metrics.csv" if ignore_think else "_metrics.csv"
        output_filename = f"{model_name}_{dataset_name}{suffix}"
        output_path = os.path.join(output_dir, output_filename)

    if pd is not None:
        summary_df.to_csv(output_path, index=False)
    else:
        import csv
        with open(output_path, "w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(summary_rows[0].keys()))
            w.writeheader()
            w.writerows(summary_rows)
    print(f"\nReadability metrics saved to '{output_path}'.")


if __name__ == "__main__":
    main()
