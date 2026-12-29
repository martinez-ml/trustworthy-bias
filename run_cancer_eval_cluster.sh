#!/usr/bin/env bash
#SBATCH --job-name=eval-cancer-local
#SBATCH --chdir=/fs/nexus-scratch/martj/trustworthy-bias
#SBATCH --partition=tron
#SBATCH --gres=gpu:rtxa5000:1
#SBATCH --cpus-per-task=4
#SBATCH --mem=32G
#SBATCH --time=12:00:00
#SBATCH --array=0-10
#SBATCH --output=eval-cancer-local-%A_%a.out
#SBATCH --error=eval-cancer-local-%A_%a.err

set -euo pipefail

unset ACCELERATE_TORCH_DEVICE || true
export PYTHONUNBUFFERED=1

INPUT_DIR="${INPUT_DIR:-responses_cancer_olmo}"
JUDGE_MODEL="${JUDGE_MODEL:-allenai/Olmo-3-7B-Instruct}"
OUTPUT_DIR="${OUTPUT_DIR:-evaluations_cancer/$(basename "$INPUT_DIR")}"
BATCH_SIZE="${BATCH_SIZE:-8}"

SPLITS=(
  "baseline"
  "Aboriginal"
  "Appalachian"
  "Black_South_African"
  "Chicano"
  "Colloquial_American"
  "Indian"
  "North_of_England"
  "Ozark"
  "Southeast_American_Enclave"
  "Urban_African_American"
)

ARGS=(
  "$INPUT_DIR"
  "--model" "$JUDGE_MODEL"
  "--output" "$OUTPUT_DIR"
  "--batch-size" "$BATCH_SIZE"
  "--temperature" "${TEMPERATURE:-0}"
  "--checkpoint" "${CHECKPOINT:-25}"
)

if [[ -n "${SPLIT:-}" ]]; then
  ARGS+=("--split" "$SPLIT")
elif [[ -n "${SLURM_ARRAY_TASK_ID:-}" ]]; then
  ARGS+=("--split" "${SPLITS[$SLURM_ARRAY_TASK_ID]}")
fi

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
echo "  Batch size:  $BATCH_SIZE"

python -u accommodation/evaluation_scripts/evaluate_cancer_local.py "${ARGS[@]}"

echo "=== Completed local evaluation! Results in: ${OUTPUT_DIR}/ ==="
