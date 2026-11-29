"""Training & hillclimbing utilities for the Coaching Dossier narrator (Colab GPU).

Subcommands:
  1. ``sample-k``: Generate K candidates per training dossier (1 greedy + K-1 sampled)
     with a strong teacher (``google/gemma-4-26B-A4B-it``) via vLLM.
  2. ``select-sft``: Filter candidates through deterministic ``check_dossier_narration``
     (zero factual misses!), rank passing candidates by ``pedagogical_coverage``, and emit:
     - Best-of-K SFT dataset (``sft.jsonl``)
     - Optional DPO preference dataset (``dpo.jsonl``) pairing high-coverage 0-miss
       candidates against truth-failing or low-coverage candidates.
  3. ``finetune-dpo``: Run LoRA DPO refinement (``trl.DPOTrainer``) on top of an SFT
     LoRA adapter, saving a Workers-AI-compatible LoRA adapter.
"""

from __future__ import annotations

import argparse
import collections
import json
import math
import re
import time
from pathlib import Path
from typing import Any

from .eval_narrator import check_dossier_narration, pedagogical_coverage

FINAL = re.compile(r"assistantfinal|<\|channel\|>final<\|message\|>")
THINK = re.compile(r"<think>.*?</think>", re.S)


def _clean(text: str) -> str:
    parts = FINAL.split(text)
    out = parts[-1] if len(parts) > 1 else text
    return THINK.sub("", out).strip()


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as h:
        return [json.loads(line) for line in h if line.strip()]


def cmd_sample_k(args: argparse.Namespace) -> None:
    from vllm import LLM, SamplingParams

    prompts = _read_jsonl(Path(args.prompts))
    llm = LLM(
        model=args.model,
        max_model_len=8192,
        gpu_memory_utilization=0.9,
        seed=0,
        quantization=args.quantization,
    )
    convs = [r["messages"] for r in prompts]
    low_m = args.model.lower()
    if "qwen3" in low_m:
        kwargs = {"chat_template_kwargs": {"enable_thinking": False}}
    elif "gpt-oss" in low_m:
        kwargs = {"chat_template_kwargs": {"reasoning_effort": "low"}}
    else:
        kwargs = {}

    t0 = time.time()
    # Candidate 0: greedy (temperature=0.0)
    greedy_out = llm.chat(convs, SamplingParams(temperature=0.0, max_tokens=args.max_tokens), use_tqdm=True, **kwargs)
    # Candidates 1..K-1: diverse sampling (temperature=0.65, top_p=0.9)
    sampled_out = None
    if args.k > 1:
        sampled_out = llm.chat(
            convs,
            SamplingParams(n=args.k - 1, temperature=args.temperature, top_p=0.9, max_tokens=args.max_tokens, seed=42),
            use_tqdm=True,
            **kwargs,
        )

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as handle:
        for idx, row in enumerate(prompts):
            cands = [_clean(greedy_out[idx].outputs[0].text)]
            if sampled_out is not None:
                cands.extend(_clean(o.text) for o in sampled_out[idx].outputs)
            handle.write(json.dumps({"id": row["id"], "model": args.model, "candidates": cands}, ensure_ascii=False) + "\n")
    print(json.dumps({"prompts": len(prompts), "k": args.k, "seconds": round(time.time() - t0, 1), "out": str(out_path)}))


def cmd_select_sft(args: argparse.Namespace) -> None:
    dossiers = {d["id"]: d for d in _read_jsonl(Path(args.dossiers))}
    prompts = _read_jsonl(Path(args.prompts))
    cand_map = {c["id"]: c["candidates"] for c in _read_jsonl(Path(args.candidates))}

    sft_rows: list[dict[str, Any]] = []
    dpo_rows: list[dict[str, Any]] = []
    dropped: collections.Counter[str] = collections.Counter()
    cov_chosen: list[float] = []
    cov_greedy: list[float] = []
    greedy_passed = 0

    for p in prompts:
        mid = p["id"]
        d = dossiers.get(mid)
        cands = cand_map.get(mid) or []
        if d is None or not cands:
            continue

        scored: list[tuple[bool, float, list[str], str]] = []
        for idx, txt in enumerate(cands):
            misses = check_dossier_narration(txt, d, max_words=args.max_words)
            ok = len(misses) == 0
            cov = pedagogical_coverage(txt, d)
            # Prefer passing + full coverage + ideal word length near 80 words.
            len_bonus = -abs(cov["words"] - 82) / 500.0
            score = cov["coverage_score"] + len_bonus
            scored.append((ok, score, misses, txt))
            if idx == 0:
                if ok:
                    greedy_passed += 1
                cov_greedy.append(cov["coverage_score"])

        passing = [s for s in scored if s[0]]
        failing = [s for s in scored if not s[0]]
        if not passing:
            dropped[scored[0][2][0] if scored[0][2] else "no_pass"] += 1
            continue

        # Sort passing candidates highest coverage first.
        passing.sort(key=lambda s: -s[1])
        best_ok, best_score, _, best_txt = passing[0]
        if best_score < args.min_coverage:
            dropped["below_min_coverage"] += 1
            continue

        cov_chosen.append(best_score)
        sft_rows.append({
            "id": mid,
            "moment_type": p.get("moment_type", ""),
            "player_rating": p.get("player_rating", 1350),
            "messages": p["messages"],
            "target": best_txt,
            "source": p.get("source", ""),
            "licence": p.get("licence", ""),
            "attribution": p.get("attribution", ""),
        })

        # Build DPO pair: prefer a failing candidate as rejected (teaches truthfulness directly!),
        # otherwise a substantially lower-coverage passing candidate (teaches full 4-beat coaching!).
        rejected_txt = None
        if failing:
            # Prefer a non-empty failing candidate that actually looks fluent (hard negative!).
            non_empty_fail = [f for f in failing if len(f[3].split()) >= 30]
            rejected_txt = (non_empty_fail[0] if non_empty_fail else failing[0])[3]
        elif len(passing) >= 2 and (passing[0][1] - passing[-1][1]) >= 0.12:
            rejected_txt = passing[-1][3]
        if rejected_txt and rejected_txt != best_txt:
            dpo_rows.append({
                "id": mid,
                "prompt": p["messages"],
                "chosen": [{"role": "assistant", "content": best_txt}],
                "rejected": [{"role": "assistant", "content": rejected_txt}],
            })

    out_sft = Path(args.out_sft)
    out_sft.parent.mkdir(parents=True, exist_ok=True)
    out_sft.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in sft_rows), encoding="utf-8")
    if args.out_dpo:
        out_dpo = Path(args.out_dpo)
        out_dpo.parent.mkdir(parents=True, exist_ok=True)
        out_dpo.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in dpo_rows), encoding="utf-8")

    report = {
        "prompts": len(prompts),
        "greedy_pass_rate": round(greedy_passed / max(1, len(prompts)), 4),
        "sft_kept": len(sft_rows),
        "sft_keep_rate": round(len(sft_rows) / max(1, len(prompts)), 4),
        "dpo_pairs": len(dpo_rows),
        "mean_greedy_coverage": round(sum(cov_greedy) / max(1, len(cov_greedy)), 4),
        "mean_chosen_coverage": round(sum(cov_chosen) / max(1, len(cov_chosen)), 4),
        "dropped": dict(dropped.most_common()),
    }
    print(json.dumps(report, indent=2))


def cmd_mine_dpo(args: argparse.Namespace) -> None:
    """Mine on-policy DPO preference pairs from student generations on training prompts.

    Pairs every truth-failing or lower-coverage student generation against the verified 0-miss
    high-coverage teacher SFT target, and optionally merges with existing off-policy DPO pairs.
    """
    dossiers = {d["id"]: d for d in _read_jsonl(Path(args.dossiers))}
    sft_rows = {r["id"]: r for r in _read_jsonl(Path(args.sft))}
    stu_rows = _read_jsonl(Path(args.student_texts))

    pairs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    onpolicy_truth_fails = 0
    onpolicy_cov_gaps = 0

    for sr in stu_rows:
        mid = sr.get("id") or sr.get("key")
        d = dossiers.get(mid)
        sft = sft_rows.get(mid)
        if d is None or sft is None:
            continue
        stu_txt = (sr.get("text") or "").strip()
        tgt_txt = sft["target"].strip()
        if not stu_txt or stu_txt == tgt_txt:
            continue
        misses = check_dossier_narration(stu_txt, d, max_words=args.max_words)
        stu_cov = pedagogical_coverage(stu_txt, d)["coverage_score"]
        tgt_cov = pedagogical_coverage(tgt_txt, d)["coverage_score"]
        if misses:
            onpolicy_truth_fails += 1
            seen_ids.add(mid)
            pairs.append({
                "id": f"onpolicy-truth:{mid}",
                "prompt": sft["messages"],
                "chosen": [{"role": "assistant", "content": tgt_txt}],
                "rejected": [{"role": "assistant", "content": stu_txt}],
            })
        elif (tgt_cov - stu_cov) >= 0.12:
            onpolicy_cov_gaps += 1
            seen_ids.add(mid)
            pairs.append({
                "id": f"onpolicy-cov:{mid}",
                "prompt": sft["messages"],
                "chosen": [{"role": "assistant", "content": tgt_txt}],
                "rejected": [{"role": "assistant", "content": stu_txt}],
            })

    offpolicy_added = 0
    if args.offpolicy_dpo and Path(args.offpolicy_dpo).exists():
        for row in _read_jsonl(Path(args.offpolicy_dpo)):
            if row["id"] not in seen_ids:
                pairs.append(row)
                offpolicy_added += 1

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in pairs), encoding="utf-8")
    print(json.dumps({
        "total_pairs": len(pairs),
        "onpolicy_truth_fails": onpolicy_truth_fails,
        "onpolicy_cov_gaps": onpolicy_cov_gaps,
        "offpolicy_added": offpolicy_added,
        "out": str(out_path),
    }, indent=2))


def cmd_finetune_dpo(args: argparse.Namespace) -> None:
    import torch
    from datasets import Dataset
    from peft import PeftModel
    from transformers import AutoModelForCausalLM, AutoTokenizer
    from trl import DPOConfig, DPOTrainer

    rows = _read_jsonl(Path(args.data))
    data = Dataset.from_list(rows)
    tokenizer = AutoTokenizer.from_pretrained(args.base)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    try:
        base_model = AutoModelForCausalLM.from_pretrained(args.base, dtype=torch.bfloat16)
    except TypeError:
        base_model = AutoModelForCausalLM.from_pretrained(args.base, torch_dtype=torch.bfloat16)

    # Anchor DPO reference to the SFT LoRA adapter (dual-adapter PeftModel) when TRL supports it,
    # so KL penalty keeps the student close to SFT rather than drifting back toward base Llama!
    # Note: avoid adapter names like "train"/"eval" which collide with nn.Module methods in ModuleDict.
    model = PeftModel.from_pretrained(base_model, args.sft_lora, adapter_name="policy", is_trainable=True)
    use_dual_ref = True
    try:
        model.load_adapter(args.sft_lora, adapter_name="reference", is_trainable=False)
        model.set_adapter("policy")
    except Exception:
        use_dual_ref = False

    steps = max(1, math.ceil(len(rows) / (args.batch * args.accum)) * int(math.ceil(args.epochs)))
    cfg_kwargs: dict[str, Any] = dict(
        output_dir=f"{args.out}-run",
        num_train_epochs=args.epochs,
        learning_rate=args.lr,
        beta=args.beta,
        per_device_train_batch_size=args.batch,
        gradient_accumulation_steps=args.accum,
        gradient_checkpointing=True,
        lr_scheduler_type="cosine",
        warmup_steps=max(1, int(0.1 * steps)),
        logging_steps=10,
        save_strategy="no",
        bf16=torch.cuda.is_available(),
        max_length=2048,
        report_to=[],
        seed=0,
    )
    if use_dual_ref:
        cfg_kwargs["model_adapter_name"] = "policy"
        cfg_kwargs["ref_adapter_name"] = "reference"
    try:
        cfg = DPOConfig(**cfg_kwargs)
    except TypeError:
        cfg_kwargs.pop("model_adapter_name", None)
        cfg_kwargs.pop("ref_adapter_name", None)
        cfg = DPOConfig(**cfg_kwargs)

    trainer = DPOTrainer(model=model, ref_model=None, args=cfg, train_dataset=data, processing_class=tokenizer)
    t0 = time.time()
    result = trainer.train()
    # Save ONLY the trained adapter ("policy") directly into args.out so adapter_model.safetensors sits at root!
    Path(args.out).mkdir(parents=True, exist_ok=True)
    try:
        trainer.model.save_pretrained(args.out, selected_adapters=["policy"])
        nested = Path(args.out) / "policy"
        if nested.is_dir():
            for item in nested.iterdir():
                item.replace(Path(args.out) / item.name)
            nested.rmdir()
    except TypeError:
        trainer.model.save_pretrained(args.out)
    cfg_path = Path(args.out) / "adapter_config.json"
    ac = json.loads(cfg_path.read_text())
    ac["model_type"] = args.model_type
    cfg_path.write_text(json.dumps(ac, indent=2) + "\n")
    weights = Path(args.out) / "adapter_model.safetensors"
    print(json.dumps({
        "pairs": len(rows),
        "epochs": args.epochs,
        "lr": args.lr,
        "beta": args.beta,
        "dual_ref": use_dual_ref,
        "steps": result.global_step,
        "train_loss": round(result.training_loss, 4),
        "adapter_mb": round(weights.stat().st_size / 2**20, 1),
        "seconds": round(time.time() - t0, 1),
    }))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sk = sub.add_parser("sample-k")
    p_sk.add_argument("--prompts", required=True)
    p_sk.add_argument("--model", default="google/gemma-4-26B-A4B-it")
    p_sk.add_argument("--quantization", default=None)
    p_sk.add_argument("--k", type=int, default=4)
    p_sk.add_argument("--temperature", type=float, default=0.65)
    p_sk.add_argument("--max-tokens", type=int, default=220)
    p_sk.add_argument("--out", required=True)

    p_sel = sub.add_parser("select-sft")
    p_sel.add_argument("--dossiers", required=True)
    p_sel.add_argument("--prompts", required=True)
    p_sel.add_argument("--candidates", required=True)
    p_sel.add_argument("--max-words", type=int, default=120)
    p_sel.add_argument("--min-coverage", type=float, default=0.55)
    p_sel.add_argument("--out-sft", required=True)
    p_sel.add_argument("--out-dpo", default="")

    p_mine = sub.add_parser("mine-dpo")
    p_mine.add_argument("--dossiers", required=True)
    p_mine.add_argument("--sft", required=True)
    p_mine.add_argument("--student-texts", required=True)
    p_mine.add_argument("--offpolicy-dpo", default="")
    p_mine.add_argument("--max-words", type=int, default=120)
    p_mine.add_argument("--out", required=True)

    p_dpo = sub.add_parser("finetune-dpo")
    p_dpo.add_argument("--data", required=True)
    p_dpo.add_argument("--base", default="unsloth/Llama-3.2-3B-Instruct")
    p_dpo.add_argument("--sft-lora", required=True)
    p_dpo.add_argument("--model-type", default="llama")
    p_dpo.add_argument("--epochs", type=float, default=1.0)
    p_dpo.add_argument("--lr", type=float, default=5e-5)
    p_dpo.add_argument("--beta", type=float, default=0.1)
    p_dpo.add_argument("--batch", type=int, default=4)
    p_dpo.add_argument("--accum", type=int, default=4)
    p_dpo.add_argument("--out", required=True)

    args = parser.parse_args()
    if args.cmd == "sample-k":
        cmd_sample_k(args)
    elif args.cmd == "select-sft":
        cmd_select_sft(args)
    elif args.cmd == "mine-dpo":
        cmd_mine_dpo(args)
    else:
        cmd_finetune_dpo(args)


if __name__ == "__main__":
    main()
