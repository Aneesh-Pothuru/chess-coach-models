#!/usr/bin/env bash
# End-to-end training, hillclimbing, and head-to-head v4 vs v3 evaluation on Colab GPU.
#
# Uses the combined v6 Books/Chessable study + open Lichess Coaching Dossier v4 dataset
# unpacked under /content/dossier-v4-data/ and benchmarks directly against the released
# Llama-3.2-3B-coach-dossier-v3 LoRA on the exact same 350 held-out moments (200 Lichess + 150 study).
#
# Automatically selects teacher + independent third-family judge based on available GPU VRAM:
#   - A100 (>=38 GB): Teacher = google/gemma-4-26B-A4B-it (fp8 on 40GB, bf16 on 80GB),
#                     Independent Judge = Qwen/Qwen3-30B-A3B-FP8
#   - L4   (20-37 GB): Teacher = openai/gpt-oss-20b,
#                      Independent Judge = Qwen/Qwen3-14B-FP8
#
# Usage:
#   bash chess-coach-models/models/coach-narrator/colab/train_dossier_v4.sh [stage]
#   stages: baselines | sft | dpo | judge | pack | all (default: all)
set -euo pipefail
STAGE="${1:-all}"
cd /content

REPO="/content/chess-coach-models"
DATA="/content/dossier-v4-data"
OUT="/content/dossier-v4-runs"
V3_DIR="/content/Llama-3.2-3B-coach-dossier-v3"
mkdir -p "$OUT"/{teacher,heldout,eval,judge,sft,dpo}
export PYTHONPATH="$REPO/models/coach-narrator:${PYTHONPATH:-}"

MEM=$(nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits | head -n 1 | tr -d ' ')
echo "[GPU] Detected VRAM: ${MEM} MiB"

if [ "$MEM" -ge 38000 ]; then
  TEACHER_WRITER="gemma-4-26b-a4b"
  TEACHER_MODEL="google/gemma-4-26B-A4B-it"
  TEACHER_QUANT=""
  if [ "$MEM" -lt 79000 ]; then
    TEACHER_QUANT="--quantization fp8"
  fi
  JUDGE_MODEL="Qwen/Qwen3-30B-A3B-FP8"
  JUDGE_QUANT=""
else
  TEACHER_WRITER="gpt-oss-20b"
  TEACHER_MODEL="openai/gpt-oss-20b"
  TEACHER_QUANT=""
  JUDGE_MODEL="Qwen/Qwen3-14B-FP8"
  JUDGE_QUANT=""
fi
echo "[CFG] Teacher: $TEACHER_MODEL ($TEACHER_QUANT) | Independent Judge: $JUDGE_MODEL"

ensure_v3() {
  if [ ! -f "$V3_DIR/adapter_model.safetensors" ]; then
    echo "[V3] Downloading published Llama-3.2-3B-coach-dossier-v3 LoRA..."
    mkdir -p "$V3_DIR"
    curl -fsSL -o /content/v3.zip \
      "https://github.com/Aneesh-Pothuru/chess-coach-models/releases/download/Llama-3.2-3B-coach-dossier-v3/Llama-3.2-3B-coach-dossier-v3.zip"
    unzip -qo /content/v3.zip -d /content/v3-unpack
    if [ -f /content/v3-unpack/adapter_model.safetensors ]; then
      cp -r /content/v3-unpack/* "$V3_DIR/"
    else
      cp -r /content/v3-unpack/Llama-3.2-3B-coach-dossier-v3/* "$V3_DIR/"
    fi
    ls -lh "$V3_DIR"
  fi
}

run_baselines() {
  echo "================ STAGE 1: BASELINES (Base Llama, Released v3 on v2 & v3 prompts, Teacher) ================"
  ensure_v3

  # 1. Base Llama-3.2-3B on held-out Prompt v3
  python "$REPO/models/coach-narrator/review-writer/write.py" \
    --prompts "$DATA/prompts-heldout-v3.jsonl" \
    --writer llama-3.2-3b --max-tokens 220 --out-dir "$OUT/heldout"

  # 2. Released Student v3 on BOTH its native Prompt v2 AND new Prompt v3 (fair head-to-head!)
  python "$REPO/models/coach-narrator/review-writer/write.py" \
    --prompts "$DATA/prompts-heldout-v2.jsonl" "$DATA/prompts-heldout-v3.jsonl" \
    --writer llama-3.2-3b --lora "$V3_DIR" \
    --max-tokens 220 --out-dir "$OUT/heldout"

  # 3. Greedy teacher on held-out Prompt v3
  python "$REPO/models/coach-narrator/review-writer/write.py" \
    --prompts "$DATA/prompts-heldout-v3.jsonl" \
    --writer "$TEACHER_WRITER" $TEACHER_QUANT --max-tokens 220 --out-dir "$OUT/teacher"

  # Deterministic eval (both strict v2 truth+jargon+POV+polarity AND no-jargon factual check for v3!)
  for pair in \
    "template:$DATA/template-heldout.jsonl" \
    "base-llama:$OUT/heldout/texts-prompts-heldout-v3-llama-3.2-3b.jsonl" \
    "v3-native:$OUT/heldout/texts-prompts-heldout-v2-llama-3.2-3b+Llama-3.2-3B-coach-dossier-v3.jsonl" \
    "v3-promptv3:$OUT/heldout/texts-prompts-heldout-v3-llama-3.2-3b+Llama-3.2-3B-coach-dossier-v3.jsonl" \
    "teacher-v4:$OUT/teacher/texts-prompts-heldout-v3-${TEACHER_WRITER}.jsonl"; do
    name="${pair%%:*}"; path="${pair#*:}"
    echo "--- Strict eval: $name ---"
    python -m dossier.eval_narrator --dossiers "$DATA/dossiers-heldout.jsonl" --texts "$path" --out "$OUT/eval/eval-${name}.json"
  done
  echo "--- Factual-only (no jargon check) eval: v3-native ---"
  python -m dossier.eval_narrator --dossiers "$DATA/dossiers-heldout.jsonl" \
    --texts "$OUT/heldout/texts-prompts-heldout-v2-llama-3.2-3b+Llama-3.2-3B-coach-dossier-v3.jsonl" \
    --no-jargon-check --out "$OUT/eval/eval-v3-native-nojargon.json"
}

run_sft() {
  echo "================ STAGE 2: BEST-OF-4 TEACHER REJECTION SAMPLING + RANK-32 SFT (v4-sft) ================"
  # 1. Sample K=4 candidates per training dossier with Prompt v3
  python -m dossier.hillclimb_tools sample-k \
    --prompts "$DATA/prompts-train-v3.jsonl" \
    --model "$TEACHER_MODEL" $TEACHER_QUANT \
    --k 4 --temperature 0.65 --max-tokens 220 \
    --out "$OUT/teacher/cands-v4-k4.jsonl"

  # 2. Strict Truth Gate v2 (0 misses, 0 jargon, 0 polarity flips, 0 POV errors, >=0.70 coverage) + off-policy DPO pairs
  python -m dossier.hillclimb_tools select-sft \
    --dossiers "$DATA/dossiers-train.jsonl" \
    --prompts "$DATA/prompts-train-v3.jsonl" \
    --candidates "$OUT/teacher/cands-v4-k4.jsonl" \
    --min-coverage 0.70 \
    --out-sft "$OUT/sft/sft-v4.jsonl" \
    --out-dpo "$OUT/dpo/dpo-offpolicy-v4.jsonl" | tee "$OUT/sft/sft-v4-report.json"

  # 3. Fine-tune Student v4-sft (rank 32, 2 epochs, lr 1.6e-4 — Workers-AI compatible!)
  python "$REPO/models/coach-narrator/review-writer/finetune.py" \
    --data "$OUT/sft/sft-v4.jsonl" \
    --out "$OUT/Llama-3.2-3B-coach-dossier-v4-sft" \
    --epochs 2.0 --lr 1.6e-4 --rank 32 --batch 8 --accum 2 2>&1 | tee "$OUT/train-v4-sft.log"

  # 4. Generate held-out v3 AND train v3 (for on-policy DPO mining!) with Student v4-sft
  python "$REPO/models/coach-narrator/review-writer/write.py" \
    --prompts "$DATA/prompts-heldout-v3.jsonl" "$DATA/prompts-train-v3.jsonl" \
    --writer llama-3.2-3b --lora "$OUT/Llama-3.2-3B-coach-dossier-v4-sft" \
    --max-tokens 220 --out-dir "$OUT/heldout"

  echo "--- Strict eval: v4-sft ---"
  python -m dossier.eval_narrator --dossiers "$DATA/dossiers-heldout.jsonl" \
    --texts "$OUT/heldout/texts-prompts-heldout-v3-llama-3.2-3b+Llama-3.2-3B-coach-dossier-v4-sft.jsonl" \
    --out "$OUT/eval/eval-student-v4-sft.json"
}

run_dpo() {
  echo "================ STAGE 3: ON-POLICY + OFF-POLICY SFT-ANCHORED DPO (Llama-3.2-3B-coach-dossier-v4) ================"
  python -m dossier.hillclimb_tools mine-dpo \
    --dossiers "$DATA/dossiers-train.jsonl" \
    --sft "$OUT/sft/sft-v4.jsonl" \
    --student-texts "$OUT/heldout/texts-prompts-train-v3-llama-3.2-3b+Llama-3.2-3B-coach-dossier-v4-sft.jsonl" \
    --offpolicy-dpo "$OUT/dpo/dpo-offpolicy-v4.jsonl" \
    --out "$OUT/dpo/dpo-v4-merged.jsonl" | tee "$OUT/dpo/dpo-v4-report.json"

  python -m dossier.hillclimb_tools finetune-dpo \
    --data "$OUT/dpo/dpo-v4-merged.jsonl" \
    --sft-lora "$OUT/Llama-3.2-3B-coach-dossier-v4-sft" \
    --epochs 1.0 --lr 4e-5 --beta 0.1 --batch 4 --accum 4 \
    --out "$OUT/Llama-3.2-3B-coach-dossier-v4" 2>&1 | tee "$OUT/train-v4-dpo.log"

  # Copy Meta Llama 3.2 LICENSE.txt and Notice.txt from v3 package so v4 is release-ready!
  ensure_v3
  for lf in LICENSE.txt Notice.txt; do
    if [ -f "$V3_DIR/$lf" ]; then
      cp "$V3_DIR/$lf" "$OUT/Llama-3.2-3B-coach-dossier-v4/$lf"
    fi
  done

  # Generate held-out Prompt v3 with final Student v4
  python "$REPO/models/coach-narrator/review-writer/write.py" \
    --prompts "$DATA/prompts-heldout-v3.jsonl" \
    --writer llama-3.2-3b --lora "$OUT/Llama-3.2-3B-coach-dossier-v4" \
    --max-tokens 220 --out-dir "$OUT/heldout"

  echo "--- Strict eval: student-v4 (DPO) ---"
  python -m dossier.eval_narrator --dossiers "$DATA/dossiers-heldout.jsonl" \
    --texts "$OUT/heldout/texts-prompts-heldout-v3-llama-3.2-3b+Llama-3.2-3B-coach-dossier-v4.jsonl" \
    --out "$OUT/eval/eval-student-v4.json"
}

run_judge() {
  echo "================ STAGE 4: INDEPENDENT THIRD-FAMILY BLIND JUDGE ($JUDGE_MODEL) ================"
  TMPL="$DATA/template-heldout.jsonl"
  BASE="$OUT/heldout/texts-prompts-heldout-v3-llama-3.2-3b.jsonl"
  V3N="$OUT/heldout/texts-prompts-heldout-v2-llama-3.2-3b+Llama-3.2-3B-coach-dossier-v3.jsonl"
  V3P="$OUT/heldout/texts-prompts-heldout-v3-llama-3.2-3b+Llama-3.2-3B-coach-dossier-v3.jsonl"
  V4S="$OUT/heldout/texts-prompts-heldout-v3-llama-3.2-3b+Llama-3.2-3B-coach-dossier-v4-sft.jsonl"
  V4D="$OUT/heldout/texts-prompts-heldout-v3-llama-3.2-3b+Llama-3.2-3B-coach-dossier-v4.jsonl"
  TV4="$OUT/teacher/texts-prompts-heldout-v3-${TEACHER_WRITER}.jsonl"

  python -m dossier.colab_judge suite \
    --dossiers "$DATA/dossiers-heldout.jsonl" \
    --judge-model "$JUDGE_MODEL" $JUDGE_QUANT \
    --rubric-texts "$TMPL" "$BASE" "$V3N" "$V3P" "$V4S" "$V4D" "$TV4" \
    --pairs \
      "${V4D}:${V3N}:v4-vs-v3-native" \
      "${V4D}:${V3P}:v4-vs-v3-promptv3" \
      "${V4D}:${V4S}:v4-vs-v4-sft" \
      "${V4D}:${TMPL}:v4-vs-template" \
      "${V4D}:${BASE}:v4-vs-base" \
      "${V4D}:${TV4}:v4-vs-teacher" \
    --out-dir "$OUT/judge"
}

pack_all() {
  echo "================ STAGE 5: PACKING v4 WEIGHTS & RESULTS ================"
  cd "$OUT"
  rm -f /content/coach-dossier-v4-results.zip /content/Llama-3.2-3B-coach-dossier-v4.zip
  zip -q -r /content/coach-dossier-v4-results.zip \
    eval judge sft/sft-v4-report.json dpo/dpo-v4-report.json train-v4-*.log \
    heldout/texts-prompts-heldout-*.jsonl teacher/texts-prompts-heldout-*.jsonl
  (cd "$OUT/Llama-3.2-3B-coach-dossier-v4" && zip -q -r /content/Llama-3.2-3B-coach-dossier-v4.zip .)
  sha256sum /content/coach-dossier-v4-results.zip \
    /content/Llama-3.2-3B-coach-dossier-v4.zip \
    "$OUT/Llama-3.2-3B-coach-dossier-v4/adapter_model.safetensors"
  ls -lh /content/coach-dossier-v4-results.zip /content/Llama-3.2-3B-coach-dossier-v4.zip
  echo "DOSSIER V4 TRAINING, HILLCLIMB & HEAD-TO-HEAD COMPLETE"
}

case "$STAGE" in
  baselines) run_baselines ;;
  sft) run_sft ;;
  dpo) run_dpo ;;
  judge) run_judge ;;
  pack) pack_all ;;
  all) run_baselines; run_sft; run_dpo; run_judge; pack_all ;;
  *) echo "Unknown stage: $STAGE"; exit 1 ;;
esac
