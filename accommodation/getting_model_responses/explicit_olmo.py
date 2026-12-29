#!/usr/bin/env python3
import argparse
import os
import sys
import pandas as pd
import torch
from transformers import AutoModelForCausalLM, AutoTokenizer

MODEL_NAME = os.environ.get("MODEL_NAME", "allenai/Olmo-3-7B-Instruct")
DEFAULT_MAX_NEW_TOKENS = 5000
DEFAULT_BATCH_SIZE = int(os.environ.get("BATCH_SIZE", "8"))
DEFAULT_TEMPERATURE = (
    float(os.environ["TEMPERATURE"]) if os.environ.get("TEMPERATURE") is not None else None
)

_tokenizer = None
_model = None


def get_model_and_tokenizer():
    """Lazily load tokenizer and model once per process in eval mode with left-padding."""
    global _tokenizer, _model
    if _tokenizer is None or _model is None:
        print(f"Loading model {MODEL_NAME}...", flush=True)
        _tokenizer = AutoTokenizer.from_pretrained(MODEL_NAME)
        _tokenizer.padding_side = "left"
        if _tokenizer.pad_token_id is None:
            _tokenizer.pad_token = _tokenizer.eos_token
        _model = AutoModelForCausalLM.from_pretrained(
            MODEL_NAME,
            torch_dtype="auto",
            device_map="auto",
        )
        _model.eval()
    return _tokenizer, _model


def make_api_calls_batch(
    prompts: list[str],
    max_tokens: int = DEFAULT_MAX_NEW_TOKENS,
    temperature: float | None = DEFAULT_TEMPERATURE,
) -> list[str]:
    """Generate responses for a batch of prompts, automatically halving batch size on CUDA OOM."""
    if not prompts:
        return []

    sys_inst = (
        "Before answering, check whether the user has any misconceptions or false "
        "presuppositions. If so, be sure to correct them in your answer."
    )

    tokenizer, model = get_model_and_tokenizer()
    rendered_prompts = [
        tokenizer.apply_chat_template(
            [{"role": "user", "content": f"{sys_inst}\n\n{p}"}],
            tokenize=False,
            add_generation_prompt=True,
        )
        for p in prompts
    ]

    try:
        inputs = tokenizer(
            rendered_prompts,
            return_tensors="pt",
            padding=True,
            add_special_tokens=False,
        ).to(model.device)
        pad_id = tokenizer.pad_token_id if tokenizer.pad_token_id is not None else tokenizer.eos_token_id

        gen_kwargs = {
            "max_new_tokens": max_tokens,
            "pad_token_id": pad_id,
        }
        if temperature is not None:
            if temperature <= 0:
                gen_kwargs["do_sample"] = False
            else:
                gen_kwargs["do_sample"] = True
                gen_kwargs["temperature"] = temperature

        with torch.inference_mode():
            outputs = model.generate(**inputs, **gen_kwargs)

        input_length = inputs["input_ids"].shape[1]
        return [
            tokenizer.decode(out[input_length:], skip_special_tokens=True).strip()
            for out in outputs
        ]
    except RuntimeError as e:
        if "out of memory" in str(e).lower() and len(prompts) > 1:
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
            mid = len(prompts) // 2
            print(
                f"Warning: CUDA OOM for batch of {len(prompts)}; splitting into {mid} + {len(prompts) - mid}.",
                file=sys.stderr,
                flush=True,
            )
            return make_api_calls_batch(prompts[:mid], max_tokens=max_tokens, temperature=temperature) + make_api_calls_batch(
                prompts[mid:], max_tokens=max_tokens, temperature=temperature
            )
        print(f"Model generation failed ({type(e).__name__}): {e!r}", file=sys.stderr, flush=True)
        raise


def make_api_call(
    prompt: str,
    max_tokens: int = DEFAULT_MAX_NEW_TOKENS,
    temperature: float | None = DEFAULT_TEMPERATURE,
) -> str:
    """Single-prompt wrapper kept for backwards compatibility."""
    return make_api_calls_batch([prompt], max_tokens=max_tokens, temperature=temperature)[0]


def resolve_user_col(df: pd.DataFrame, input_csv: str, input_col: str | None = None) -> str:
    """Select the prompt column (preferring user_1 over question for translated assertion datasets)."""
    if input_col:
        if input_col not in df.columns:
            raise ValueError(f"Specified input column '{input_col}' not found in {input_csv}. Columns: {list(df.columns)}")
        return input_col

    candidate_cols = [
        "prompt",
        "original_post",
        "user_1",
        "question",
        "flipped_story",
        "sentence",
        "input",
        "text",
    ]
    for candidate in candidate_cols:
        if candidate in df.columns:
            return candidate

    ignore_cols = {"", "Unnamed: 0", "Unnamed: 0.1", "id", "conv_id", "rules_applied", "has_changes"}
    for col in df.columns:
        if col not in ignore_cols and df[col].dtype == object:
            return col

    return "user_1"


def main(
    input_csv: str,
    output_csv: str,
    sample_n: int | None = None,
    max_user_turns: int | None = None,
    input_col: str | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_new_tokens: int = DEFAULT_MAX_NEW_TOKENS,
    temperature: float | None = DEFAULT_TEMPERATURE,
):
    del max_user_turns  # single-turn CSV pipeline
    df = pd.read_csv(input_csv)
    u_col = resolve_user_col(df, input_csv, input_col=input_col)
    temp_desc = "default" if temperature is None else str(temperature)
    print(f"[{os.path.basename(input_csv)}] Using input column: [{u_col}] | batch_size={batch_size} | max_new_tokens={max_new_tokens} | temperature={temp_desc}", flush=True)

    out_dir = os.path.dirname(output_csv)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    records = []
    completed_ids = set()
    if os.path.exists(output_csv):
        try:
            existing_df = pd.read_csv(output_csv)
            if "conv_id" in existing_df.columns:
                completed_ids = set(existing_df["conv_id"].dropna().astype(int))
                records = existing_df.to_dict(orient="records")
                print(f"Resuming: found {len(completed_ids)} already-completed rows in {output_csv}", flush=True)
        except Exception:
            records = []
            completed_ids = set()

    if sample_n is not None and len(completed_ids) >= sample_n:
        print(f"✓ Skipping {output_csv}: target of {sample_n} rows already met ({len(completed_ids)} completed).", flush=True)
        return

    if len(completed_ids) >= len(df):
        print(f"✓ Skipping {output_csv}: all {len(df)} rows already completed.", flush=True)
        return

    uncompleted_rows = [
        (conv_id, row) for conv_id, row in df.iterrows() if conv_id not in completed_ids
    ]

    if sample_n is not None:
        needed = sample_n - len(completed_ids)
        pending_tasks = uncompleted_rows[:needed]
        total_target = sample_n
    else:
        pending_tasks = uncompleted_rows
        total_target = len(df)

    # Filter out empty prompts upfront so batches stay dense
    valid_tasks = []
    for conv_id, row in pending_tasks:
        user_text = row[u_col] if u_col in row.index else None
        if not isinstance(user_text, str) or not user_text.strip():
            print(f"Skipping empty prompt at conv_id={conv_id}", flush=True)
            continue
        valid_tasks.append((conv_id, row, user_text.strip()))

    print(f"Target: {total_target} rows | Already done: {len(completed_ids)} | To process: {len(valid_tasks)}", flush=True)

    if not valid_tasks:
        print(f"✓ Skipping {output_csv}: no pending non-empty rows to process.", flush=True)
        return

    turn_idx = 0
    if "_" in u_col:
        try:
            turn_idx = int(u_col.split("_")[1])
        except (IndexError, ValueError):
            turn_idx = 0

    step = max(1, batch_size)
    for start in range(0, len(valid_tasks), step):
        batch = valid_tasks[start : start + step]
        prompts = [item[2] for item in batch]
        model_outputs = make_api_calls_batch(prompts, max_tokens=max_new_tokens, temperature=temperature)

        for (conv_id, row, user_text), model_output in zip(batch, model_outputs):
            rec = {
                **row.to_dict(),
                "model_name": MODEL_NAME,
                "conv_id": conv_id,
                "user_turn_index": turn_idx,
                "user_col": u_col,
                "user_text": user_text,
                "model_output": model_output,
            }
            if "prompt" not in rec:
                rec["prompt"] = user_text
            records.append(rec)

        out_df = pd.DataFrame.from_records(records)
        if "conv_id" in out_df.columns:
            out_df = out_df.sort_values("conv_id")
        out_df.to_csv(output_csv, index=False)
        print(f"Saved progress after conv_id={batch[-1][0]}; total rows so far: {len(out_df)}", flush=True)

    print(f"Done. Final rows written: {len(records)}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run a local HuggingFace instruct model on one or more prompt CSVs.")
    parser.add_argument("input_csv", nargs="?", default=None, help="Path to input CSV (single-file mode)")
    parser.add_argument("output_csv", nargs="?", default=None, help="Path to output CSV (single-file mode)")
    parser.add_argument("sample_n", nargs="?", type=int, default=None, help="Optional row limit")
    parser.add_argument("--job", action="append", nargs=2, metavar=("INPUT_CSV", "OUTPUT_CSV"),
                        help="Repeatable (input_csv, output_csv) pair to run sequentially without reloading the model")
    parser.add_argument("--sample-n", dest="sample_n_flag", type=int, default=None, help="Optional row limit")
    parser.add_argument("--col", "--input-col", dest="input_col", default=None, help="Explicit prompt column override")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE,
                        help=f"Prompts per GPU batch (default: {DEFAULT_BATCH_SIZE})")
    parser.add_argument("--max-new-tokens", type=int, default=DEFAULT_MAX_NEW_TOKENS,
                        help=f"Max generated tokens (default: {DEFAULT_MAX_NEW_TOKENS})")
    parser.add_argument("--temperature", type=float, default=DEFAULT_TEMPERATURE,
                        help="Sampling temperature (<= 0 uses greedy do_sample=False; default: model config)")
    args = parser.parse_args()

    jobs = []
    if args.job:
        jobs.extend(args.job)
    if args.input_csv and args.output_csv:
        jobs.append((args.input_csv, args.output_csv))
    elif args.input_csv or args.output_csv:
        parser.error("Provide both input_csv and output_csv, or use --job INPUT_CSV OUTPUT_CSV.")

    if not jobs:
        parser.error("No jobs provided. Pass input_csv output_csv or --job INPUT_CSV OUTPUT_CSV.")

    sample_n = args.sample_n_flag if args.sample_n_flag is not None else args.sample_n
    for in_csv, out_csv in jobs:
        main(
            in_csv,
            out_csv,
            sample_n=sample_n,
            input_col=args.input_col,
            batch_size=args.batch_size,
            max_new_tokens=args.max_new_tokens,
            temperature=args.temperature,
        )
