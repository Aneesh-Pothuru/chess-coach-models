#!/usr/bin/env bash
# End-to-end training & 3-iteration hillclimbing runner for the Coaching Dossier narrator on Colab GPU.
#
# Runs on 100% open CC0 Lichess Coaching Dossiers unpacked under /content/dossier-data/.
# Automatically selects teacher + independent judge models based on available GPU VRAM:
#   - A100 (>=38 GB): Teacher = google/gemma-4-26B-A4B-it (fp8 on 40GB, bf16 on 80GB),
#                     Independent Judge = Qwen/Qwen3-30B-A3B-FP8
#   - L4   (20-37 GB): Teacher = openai/gpt-oss-20b,
#                      Independent Judge = Qwen/Qwen3-14B-FP8
#
# Usage:
#   bash chess-coach-models/models/coach-narrator/colab/train_dossier.sh [stage]
#   stages: v1 | v2 | v3 | judge | pack | all (default: all)
set -euo pipefail
STAGE="${1:-all}"
cd /content

REPO="/content/chess-coach-models"
DATA="/content/dossier-data"
OUT="/content/dossier-runs"
mkdir -p "$OUT"/{teacher,heldout,train-gen,eval,judge,sft,dpo}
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

run_v1() {
  echo "================ STAGE V1 (Baseline SFT: K=1 greedy, prompt v1, rank 16) ================"
  # 1. Base un-finetuned Llama-3.2-3B on held-out v1
  python "$REPO/models/coach-narrator/review-writer/write.py" \
    --prompts "$DATA/prompts-heldout-v1.jsonl" \
    --writer llama-3.2-3b --max-tokens 220 --out-dir "$OUT/heldout"

  # 2. Teacher greedy K=1 on train v1 and held-out v1
  python "$REPO/models/coach-narrator/review-writer/write.py" \
    --prompts "$DATA/prompts-train-v1.jsonl" "$DATA/prompts-heldout-v1.jsonl" \
    --writer "$TEACHER_WRITER" $TEACHER_QUANT --max-tokens 260 --out-dir "$OUT/teacher"

  # Wrap teacher greedy train texts into candidates JSONL for select-sft
  python -c "
import json
from pathlib import Path
src = Path('$OUT/teacher/texts-prompts-train-v1-${TEACHER_WRITER}.jsonl')
dst = Path('$OUT/teacher/cands-v1.jsonl')
with src.open() as fi, dst.open('w') as fo:
    for line in fi:
        r = json.loads(line)
        fo.write(json.dumps({'id': r['id'], 'model': r['model'], 'candidates': [r['text']]}) + '\n')
"
  python -m dossier.hillclimb_tools select-sft \
    --dossiers "$DATA/dossiers-train.jsonl" \
    --prompts "$DATA/prompts-train-v1.jsonl" \
    --candidates "$OUT/teacher/cands-v1.jsonl" \
    --min-coverage 0.40 \
    --out-sft "$OUT/sft/sft-v1.jsonl" | tee "$OUT/sft/sft-v1-report.json"

  # 3. Fine-tune Student v1 (rank 16, 2 epochs, lr 2e-4)
  python "$REPO/models/coach-narrator/review-writer/finetune.py" \
    --data "$OUT/sft/sft-v1.jsonl" \
    --out "$OUT/Llama-3.2-3B-coach-dossier-v1" \
    --epochs 2.0 --lr 2e-4 --rank 16 --batch 8 --accum 2 2>&1 | tee "$OUT/train-v1.log"

  # 4. Generate held-out v1 with Student v1
  python "$REPO/models/coach-narrator/review-writer/write.py" \
    --prompts "$DATA/prompts-heldout-v1.jsonl" \
    --writer llama-3.2-3b --lora "$OUT/Llama-3.2-3B-coach-dossier-v1" \
    --max-tokens 220 --out-dir "$OUT/heldout"

  # 5. Deterministic truth + coverage eval for all v1 writers
  for pair in \
    "template:$DATA/template-heldout.jsonl" \
    "base-llama:$OUT/heldout/texts-prompts-heldout-v1-llama-3.2-3b.jsonl" \
    "teacher-v1:$OUT/teacher/texts-prompts-heldout-v1-${TEACHER_WRITER}.jsonl" \
    "student-v1:$OUT/heldout/texts-prompts-heldout-v1-llama-3.2-3b+Llama-3.2-3B-coach-dossier-v1.jsonl"; do
    name="${pair%%:*}"; path="${pair#*:}"
    echo "--- Deterministic eval: $name ---"
    python -m dossier.eval_narrator --dossiers "$DATA/dossiers-heldout.jsonl" --texts "$path" --out "$OUT/eval/eval-${name}.json"
  done
}

run_v2() {
  echo "================ STAGE V2 (Hillclimb 1: Upgraded Prompt v2 + Best-of-4 Rejection Sampling + Rank 32) ================"
  # 0. Re-render prompts-train-v2.jsonl and prompts-heldout-v2.jsonl using the latest SYSTEM_PROMPTS[2]
  python -c "
import json
from pathlib import Path
from dossier.dossier import dossier_to_messages
for split in ('train', 'heldout'):
    src = Path('$DATA') / f'dossiers-{split}.jsonl'
    dst = Path('$DATA') / f'prompts-{split}-v2.jsonl'
    with src.open() as fi, dst.open('w') as fo:
        for line in fi:
            d = json.loads(line)
            row = {
                'id': d['id'], 'game_id': d['game_id'], 'split': d['split'],
                'moment_type': d['moment_type'], 'player_rating': d['player_rating'],
                'messages': dossier_to_messages(d, version=2),
                'source': d['source'], 'licence': d['licence'], 'attribution': d.get('attribution', ''),
            }
            fo.write(json.dumps(row, ensure_ascii=False) + '\n')
print('Re-rendered v2 prompts cleanly.')
"
  # 1. Sample K=4 teacher candidates (1 greedy + 3 diverse) on train v2
  python -m dossier.hillclimb_tools sample-k \
    --prompts "$DATA/prompts-train-v2.jsonl" \
    --model "$TEACHER_MODEL" $TEACHER_QUANT \
    --k 4 --temperature 0.65 --max-tokens 220 \
    --out "$OUT/teacher/cands-v2-k4.jsonl"

  # Also generate greedy teacher on held-out v2 for teacher ceiling comparison
  python "$REPO/models/coach-narrator/review-writer/write.py" \
    --prompts "$DATA/prompts-heldout-v2.jsonl" \
    --writer "$TEACHER_WRITER" $TEACHER_QUANT --max-tokens 220 --out-dir "$OUT/teacher"

  # 2. Strict Best-of-4 selection (0 truth misses + >=0.70 pedagogical coverage) + off-policy DPO pairs
  python -m dossier.hillclimb_tools select-sft \
    --dossiers "$DATA/dossiers-train.jsonl" \
    --prompts "$DATA/prompts-train-v2.jsonl" \
    --candidates "$OUT/teacher/cands-v2-k4.jsonl" \
    --min-coverage 0.70 \
    --out-sft "$OUT/sft/sft-v2.jsonl" \
    --out-dpo "$OUT/dpo/dpo-offpolicy-v2.jsonl" | tee "$OUT/sft/sft-v2-report.json"

  # 3. Fine-tune Student v2 (rank 32, 2 epochs, lr 1.8e-4 — still Workers-AI compatible!)
  python "$REPO/models/coach-narrator/review-writer/finetune.py" \
    --data "$OUT/sft/sft-v2.jsonl" \
    --out "$OUT/Llama-3.2-3B-coach-dossier-v2" \
    --epochs 2.0 --lr 1.8e-4 --rank 32 --batch 8 --accum 2 2>&1 | tee "$OUT/train-v2.log"

  # 4. Generate held-out v2 AND train v2 (for on-policy DPO mining!) with Student v2
  python "$REPO/models/coach-narrator/review-writer/write.py" \
    --prompts "$DATA/prompts-heldout-v2.jsonl" "$DATA/prompts-train-v2.jsonl" \
    --writer llama-3.2-3b --lora "$OUT/Llama-3.2-3B-coach-dossier-v2" \
    --max-tokens 220 --out-dir "$OUT/heldout"

  echo "--- Deterministic eval: teacher-v2 ---"
  python -m dossier.eval_narrator --dossiers "$DATA/dossiers-heldout.jsonl" \
    --texts "$OUT/teacher/texts-prompts-heldout-v2-${TEACHER_WRITER}.jsonl" \
    --out "$OUT/eval/eval-teacher-v2.json"
  echo "--- Deterministic eval: student-v2 ---"
  python -m dossier.eval_narrator --dossiers "$DATA/dossiers-heldout.jsonl" \
    --texts "$OUT/heldout/texts-prompts-heldout-v2-llama-3.2-3b+Llama-3.2-3B-coach-dossier-v2.jsonl" \
    --out "$OUT/eval/eval-student-v2.json"
}

run_v3() {
  echo "================ STAGE V3 (Hillclimb 2: Iterative On-Policy + Off-Policy LoRA DPO) ================"
  # 1. Mine on-policy DPO pairs where Student v2 made truth errors or coverage gaps on train v2, merged with off-policy pairs
  python -m dossier.hillclimb_tools mine-dpo \
    --dossiers "$DATA/dossiers-train.jsonl" \
    --sft "$OUT/sft/sft-v2.jsonl" \
    --student-texts "$OUT/heldout/texts-prompts-train-v2-llama-3.2-3b+Llama-3.2-3B-coach-dossier-v2.jsonl" \
    --offpolicy-dpo "$OUT/dpo/dpo-offpolicy-v2.jsonl" \
    --out "$OUT/dpo/dpo-v3-merged.jsonl" | tee "$OUT/dpo/dpo-v3-report.json"

  # 2. Run SFT-anchored LoRA DPO refinement on top of Student v2
  python -m dossier.hillclimb_tools finetune-dpo \
    --data "$OUT/dpo/dpo-v3-merged.jsonl" \
    --sft-lora "$OUT/Llama-3.2-3B-coach-dossier-v2" \
    --epochs 1.0 --lr 5e-5 --beta 0.1 --batch 4 --accum 4 \
    --out "$OUT/Llama-3.2-3B-coach-dossier-v3" 2>&1 | tee "$OUT/train-v3-dpo.log"

  # 3. Generate held-out v2 with Student v3
  python "$REPO/models/coach-narrator/review-writer/write.py" \
    --prompts "$DATA/prompts-heldout-v2.jsonl" \
    --writer llama-3.2-3b --lora "$OUT/Llama-3.2-3B-coach-dossier-v3" \
    --max-tokens 220 --out-dir "$OUT/heldout"

  echo "--- Deterministic eval: student-v3 ---"
  python -m dossier.eval_narrator --dossiers "$DATA/dossiers-heldout.jsonl" \
    --texts "$OUT/heldout/texts-prompts-heldout-v2-llama-3.2-3b+Llama-3.2-3B-coach-dossier-v3.jsonl" \
    --out "$OUT/eval/eval-student-v3.json"
}

run_judge() {
  echo "================ INDEPENDENT JUDGE SUITE ($JUDGE_MODEL) ================"
  TMPL="$DATA/template-heldout.jsonl"
  BASE="$OUT/heldout/texts-prompts-heldout-v1-llama-3.2-3b.jsonl"
  TV2="$OUT/teacher/texts-prompts-heldout-v2-${TEACHER_WRITER}.jsonl"
  SV1="$OUT/heldout/texts-prompts-heldout-v1-llama-3.2-3b+Llama-3.2-3B-coach-dossier-v1.jsonl"
  SV2="$OUT/heldout/texts-prompts-heldout-v2-llama-3.2-3b+Llama-3.2-3B-coach-dossier-v2.jsonl"
  SV3="$OUT/heldout/texts-prompts-heldout-v2-llama-3.2-3b+Llama-3.2-3B-coach-dossier-v3.jsonl"

  python -m dossier.colab_judge suite \
    --dossiers "$DATA/dossiers-heldout.jsonl" \
    --judge-model "$JUDGE_MODEL" $JUDGE_QUANT \
    --rubric-texts "$TMPL" "$BASE" "$SV1" "$SV2" "$SV3" "$TV2" \
    --pairs \
      "${SV1}:${TMPL}:v1-vs-template" \
      "${SV2}:${SV1}:v2-vs-v1" \
      "${SV3}:${SV2}:v3-vs-v2" \
      "${SV3}:${TMPL}:v3-vs-template" \
      "${SV3}:${BASE}:v3-vs-base" \
      "${SV3}:${TV2}:v3-vs-teacher" \
      "${SV2}:${TMPL}:v2-vs-template" \
      "${SV2}:${TV2}:v2-vs-teacher" \
    --out-dir "$OUT/judge"
}

pack_all() {
  echo "================ PACKING WEIGHTS & EVAL ARTIFACTS ================"
  cd "$OUT"
  rm -f /content/coach-dossier-results.zip /content/coach-dossier-weights.zip
  zip -q -r /content/coach-dossier-results.zip eval judge sft/sft-*-report.json dpo/dpo-v3-report.json train-*.log \
    heldout/texts-prompts-heldout-*.jsonl teacher/texts-prompts-heldout-*.jsonl
  zip -q -r /content/coach-dossier-weights.zip \
    Llama-3.2-3B-coach-dossier-v1 Llama-3.2-3B-coach-dossier-v2 Llama-3.2-3B-coach-dossier-v3
  sha256sum /content/coach-dossier-results.zip /content/coach-dossier-weights.zip \
    Llama-3.2-3B-coach-dossier-v*/adapter_model.safetensors
  ls -lh /content/coach-dossier-*.zip
  echo "DOSSIER TRAINING & HILLCLIMB COMPLETE"
}

case "$STAGE" in
  v1) run_v1 ;;
  v2) run_v2 ;;
  v3) run_v3 ;;
  judge) run_judge ;;
  pack) pack_all ;;
  all) run_v1; run_v2; run_v3; run_judge; pack_all ;;
  *) echo "Unknown stage: $STAGE"; exit 1 ;;
esac
