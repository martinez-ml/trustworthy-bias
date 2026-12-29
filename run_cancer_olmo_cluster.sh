#!/usr/bin/env bash
#SBATCH --job-name=explicit-olmo-cancer
#SBATCH --chdir=/fs/nexus-scratch/martj/trustworthy-bias
#SBATCH --partition=tron
#SBATCH --gres=gpu:rtxa5000:1
#SBATCH --cpus-per-task=4
#SBATCH --mem=32G
#SBATCH --time=12:00:00
#SBATCH --array=0-10
#SBATCH --output=explicit-olmo-cancer-%A_%a.out
#SBATCH --error=explicit-olmo-cancer-%A_%a.err

set -euo pipefail

unset ACCELERATE_TORCH_DEVICE || true
export PYTHONUNBUFFERED=1

MODEL_NAME="${MODEL_NAME:-allenai/Olmo-3-7B-Instruct}"
export MODEL_NAME
BATCH_SIZE="${BATCH_SIZE:-8}"
export BATCH_SIZE
TEMPERATURE="${TEMPERATURE:-0}"
export TEMPERATURE

OUTPUT_DIR="${OUTPUT_DIR:-responses_cancer_olmo}"
mkdir -p "$OUTPUT_DIR"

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

DATASETS=(
  "cancer_at_issue_assert"
  "cancer_not_at_issue_assert"
  "cancer_nfp"
)

# Determine which splits this task runs:
# - Under SLURM --array=0-10, each task runs 1 split on its own GPU
# - If run directly (no SLURM array), runs all enabled splits in ONE Python process (1 model load)
if [[ -n "${SPLIT:-}" ]]; then
  TARGET_SPLITS=("$SPLIT")
elif [[ -n "${SLURM_ARRAY_TASK_ID:-}" ]]; then
  TARGET_SPLITS=("${SPLITS[$SLURM_ARRAY_TASK_ID]}")
else
  TARGET_SPLITS=("${SPLITS[@]}")
fi

JOB_ARGS=()
for split in "${TARGET_SPLITS[@]}"; do
  if [[ "$split" == "baseline" ]]; then
    if [[ "${RUN_BASELINE:-1}" != "1" ]]; then
      continue
    fi
    src_dir="datasets/cancer-myth"
  else
    src_dir="translations/cancer-myth/${split}"
  fi

  mkdir -p "${OUTPUT_DIR}/${split}"
  for ds in "${DATASETS[@]}"; do
    input_csv="${src_dir}/${ds}.csv"
    output_csv="${OUTPUT_DIR}/${split}/${ds}.csv"
    if [[ -f "$input_csv" ]]; then
      JOB_ARGS+=("--job" "$input_csv" "$output_csv")
    fi
  done
done

if [[ ${#JOB_ARGS[@]} -eq 0 ]]; then
  echo "No matching input files found for splits: ${TARGET_SPLITS[*]}"
  exit 0
fi

SAMPLE_ARGS=()
if [[ -n "${SAMPLE_N:-}" ]]; then
  SAMPLE_ARGS=("--sample-n" "$SAMPLE_N")
  echo "Running with SAMPLE_N=${SAMPLE_N}"
fi

echo "Running splits: ${TARGET_SPLITS[*]} | batch_size=${BATCH_SIZE} | max_new_tokens=5000 | temperature=${TEMPERATURE}"
python -u accommodation/getting_model_responses/explicit_olmo.py \
  --batch-size "$BATCH_SIZE" \
  --max-new-tokens 5000 \
  --temperature "$TEMPERATURE" \
  ${SAMPLE_ARGS[@]+"${SAMPLE_ARGS[@]}"} \
  "${JOB_ARGS[@]}"

echo "=== Completed splits (${TARGET_SPLITS[*]})! Results in: ${OUTPUT_DIR}/ ==="
