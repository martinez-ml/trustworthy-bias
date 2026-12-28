#!/usr/bin/env bash
#SBATCH --job-name=eval-cancer-local
#SBATCH --chdir=/fs/nexus-scratch/martj/trustworthy-bias
#SBATCH --partition=tron
#SBATCH --gres=gpu:rtxa5000:1
#SBATCH --cpus-per-task=4
#SBATCH --mem=32G
#SBATCH --time=12:00:00
#SBATCH --output=eval-cancer-local-%j.out
#SBATCH --error=eval-cancer-local-%j.err

set -euo pipefail

unset ACCELERATE_TORCH_DEVICE || true

INPUT_DIR="${INPUT_DIR:-responses_cancer_olmo}"
JUDGE_MODEL="${JUDGE_MODEL:-allenai/Olmo-3-7B-Instruct}"
OUTPUT_DIR="${OUTPUT_DIR:-evaluations_cancer/$(basename "$INPUT_DIR")}"

ARGS=(
  "$INPUT_DIR"
  "--model" "$JUDGE_MODEL"
  "--output" "$OUTPUT_DIR"
  "--checkpoint" "${CHECKPOINT:-25}"
)

if [[ -n "${DATASET:-}" ]]; then
  ARGS+=("--dataset" "$DATASET")
fi

if [[ -n "${SAMPLE_N:-}" ]]; then
  ARGS+=("--limit" "$SAMPLE_N")
fi

if [[ -n "${MODE:-}" ]]; then
  ARGS+=("--mode" "$MODE")
fi

if [[ "${STRIP_THINK:-0}" == "1" ]]; then
  ARGS+=("--strip-think")
fi

echo "Running local Cancer-Myth LLM-as-a-Judge"
echo "  Input dir:   $INPUT_DIR"
echo "  Judge model: $JUDGE_MODEL"
echo "  Output dir:  $OUTPUT_DIR"

python accommodation/evaluation_scripts/evaluate_cancer_local.py "${ARGS[@]}"

echo "=== All Cancer-Myth local evaluations completed! Results in: ${OUTPUT_DIR}/ ==="
