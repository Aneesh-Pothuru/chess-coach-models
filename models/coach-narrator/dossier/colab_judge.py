"""Independent blind LLM rubric, claim audit, and pairwise teaching judge on Colab GPU.

Uses a SEPARATE open model family (default: ``Qwen/Qwen3-30B-A3B-FP8``) from the
teacher (``Gemma-4-26B-A4B``) and student (``Llama-3.2-3B-Instruct``) so evaluation
never suffers from self-preference bias.

Implements every control required by CLAUDE.md:
- Blind A/B labels in BOTH orders (forward and reversed) for pairwise preference.
- Same-text tie control (must answer ``same`` >= 90% of the time).
- Length-matched decoy control (restates dossier moves with zero coaching — must
  lose to the baseline and score low on ``idea`` and ``habit``).
- Game-clustered 2,000-resample 95% bootstrap confidence intervals.

usage:
    python colab_judge.py rubric   --dossiers dossiers-heldout.jsonl --texts a.jsonl b.jsonl --out rubric.json
    python colab_judge.py pairwise --dossiers dossiers-heldout.jsonl --candidate cand.jsonl --baseline base.jsonl --out pair.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
from pathlib import Path
from typing import Any

from .dossier import render_dossier_text

RUBRIC_CRITERIA = ("notice", "refutation", "idea", "line", "band_fit", "habit", "clarity")

RUBRIC_SYSTEM = (
    "You are a strict chess coaching auditor evaluating a short coaching note written for a club player. "
    "You are given the verified Coaching Dossier (the ONLY source of chess truth; do not calculate chess yourself) "
    "and ONE candidate coaching note. "
    "Score these seven boolean criteria (true/false):\n"
    "- notice: points the player to a concrete board trigger (hanging/loose piece, threat, pin, weak king, hook) from the dossier.\n"
    "- refutation: explains concretely why the played move failed (naming opponent's reply & outcome) — or why it succeeded if graded best/good.\n"
    "- idea: names the recommended move and explains WHY it works (not just naming the move).\n"
    "- line: gives key forcing moves accurately in order without calling unforced replies forced.\n"
    "- band_fit: matches the club player's level cleanly (surfaces solid practical choice vs ambitious upgrade when present) using natural chess vocabulary, without rating-band jargon ('next band', 'current band') or camelCase tags.\n"
    "- habit: closes with one concrete, position-tied habit to use in future games (a generic slogan unrelated to the position is false).\n"
    "- clarity: plain, encouraging, readable human chess prose with accurate player/opponent perspective and no engine scores, percentages, or markdown.\n"
    "Also count two integers:\n"
    "- false_claims: statements contradicted by the Coaching Dossier (wrong move, square, piece, forcedness, tactic, or material).\n"
    "- unsupported_claims: concrete chess claims not supported by the dossier (advice/habits are not claims).\n"
    'Respond ONLY with valid JSON: {"notice":bool,"refutation":bool,"idea":bool,"line":bool,"band_fit":bool,"habit":bool,"clarity":bool,"false_claims":int,"unsupported_claims":int}.'
)

PAIRWISE_SYSTEM = (
    "You are a blind judge comparing two chess coaching explanations (A and B) of the exact same game moment, "
    "written for the club player described in the Coaching Dossier. "
    "Pick the explanation that better teaches the player to recognize the board clue, understand why the move failed or worked, "
    "grasp the better idea in natural human chess vocabulary (preferring clear chess terms over robotic jargon like 'next band', 'current band', or camelCase tags, and respecting player vs opponent perspective), "
    "and apply a concrete habit next game — while staying strictly faithful to the dossier facts. "
    "Do NOT reward length for its own sake. If both explanations are identical or equally good, answer \"same\". "
    'Respond ONLY with valid JSON: {"choice":"A"|"B"|"same","reason":"short 1-sentence reason"}.'
)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as h:
        return [json.loads(line) for line in h if line.strip()]


def decoy_text(dossier: dict[str, Any], target_words: int) -> str:
    """Length-matched decoy that robotically lists moves from the dossier and coaches nothing."""
    best = (dossier.get("recommendation") or {}).get("best") or {}
    ref = dossier.get("played_refutation") or {}
    best_line = " ".join(p["move"] for p in (best.get("line") or []))
    ref_line = " ".join(p["move"] for p in (ref.get("line") or []))
    bits = [
        f"You played {dossier.get('move_played')}.",
        f"The move was graded {dossier.get('grade')}.",
        f"The engine move is {best.get('move')}.",
        f"The line goes {best_line}." if best_line else "",
        f"After {dossier.get('move_played')}, the line goes {ref_line}." if ref_line else "",
    ]
    bits = [b for b in bits if b]
    out: list[str] = []
    i = 0
    while len(" ".join(out).split()) < max(target_words, 20) and i < 40:
        out.append(bits[i % len(bits)])
        i += 1
    return " ".join(" ".join(out).split()[: max(target_words, 20)])


def _parse_json(raw: str) -> dict[str, Any] | None:
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.S).strip()
    m = re.search(r"\{.*\}", raw, flags=re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


def _bootstrap_ci(groups: dict[str, list[float]], n_resamples: int = 2000, seed: int = 12345) -> tuple[float, float, float]:
    keys = sorted(groups)
    if not keys:
        return 0.0, 0.0, 0.0
    all_vals = [v for k in keys for v in groups[k]]
    mean = sum(all_vals) / len(all_vals)
    rng = random.Random(seed)
    boots = []
    for _ in range(n_resamples):
        sample = [v for k in rng.choices(keys, k=len(keys)) for v in groups[k]]
        boots.append(sum(sample) / len(sample))
    boots.sort()
    return round(mean, 4), round(boots[int(0.025 * n_resamples)], 4), round(boots[int(0.975 * n_resamples)], 4)


def _run_vllm_chats(model_id: str, conversations: list[list[dict[str, str]]], *, quantization: str | None = None, max_tokens: int = 220, llm: Any = None) -> list[str]:
    from vllm import LLM, SamplingParams

    if llm is None:
        llm = LLM(model=model_id, max_model_len=8192, gpu_memory_utilization=0.9, seed=0, quantization=quantization)
    params = SamplingParams(temperature=0.0, max_tokens=max_tokens)
    kwargs = {"chat_template_kwargs": {"enable_thinking": False}} if "qwen3" in model_id.lower() else {}
    outputs = llm.chat(conversations, params, use_tqdm=True, **kwargs)
    return [o.outputs[0].text for o in outputs]


def run_rubric(args: argparse.Namespace, *, llm: Any = None) -> dict[str, Any]:
    dossiers = _read_jsonl(Path(args.dossiers))
    by_id = {d["id"]: d for d in dossiers}
    writers: dict[str, dict[str, str]] = {}
    for p in args.texts:
        rows = _read_jsonl(Path(p))
        if not rows:
            continue
        wname = rows[0].get("writer") or Path(p).stem
        writers[wname] = {(r.get("id") or r.get("key")): r.get("text", "") for r in rows}

    # Include only moments present across all writers, plus length-matched decoy control.
    common_ids = [d["id"] for d in dossiers if all(d["id"] in wm for wm in writers.values())]
    if args.limit:
        common_ids = common_ids[: args.limit]

    jobs: list[tuple[str, str, str]] = []  # (writer, id, game_id)
    convs: list[list[dict[str, str]]] = []
    for mid in common_ids:
        d = by_id[mid]
        d_txt = render_dossier_text(d, version=3)
        lens = sorted(len(wm[mid].split()) for wm in writers.values())
        med_len = lens[len(lens) // 2]
        entries = [(w, wm[mid]) for w, wm in writers.items()] + [("decoy", decoy_text(d, med_len))]
        for wname, txt in entries:
            jobs.append((wname, mid, d["game_id"]))
            convs.append([
                {"role": "system", "content": RUBRIC_SYSTEM},
                {"role": "user", "content": f"Coaching Dossier:\n{d_txt}\n\nCandidate coaching note:\n{txt}"},
            ])

    raws = _run_vllm_chats(args.judge_model, convs, quantization=args.quantization, max_tokens=220, llm=llm)
    per_writer: dict[str, dict[str, dict[str, list[float]]]] = {}
    parsed_ok = 0
    for (wname, mid, gid), raw in zip(jobs, raws):
        obj = _parse_json(raw)
        if not obj:
            continue
        parsed_ok += 1
        wb = per_writer.setdefault(wname, {k: {} for k in (*RUBRIC_CRITERIA, "false_claims", "unsupported_claims")})
        for c in RUBRIC_CRITERIA:
            wb[c].setdefault(gid, []).append(1.0 if obj.get(c) else 0.0)
        wb["false_claims"].setdefault(gid, []).append(float(obj.get("false_claims", 0)))
        wb["unsupported_claims"].setdefault(gid, []).append(float(obj.get("unsupported_claims", 0)))

    summary: dict[str, Any] = {"judge_model": args.judge_model, "moments": len(common_ids), "parsed": parsed_ok, "total_calls": len(jobs), "writers": {}}
    for wname, metrics in sorted(per_writer.items()):
        w_out: dict[str, Any] = {}
        for mname, grp in metrics.items():
            mean, lo, hi = _bootstrap_ci(grp)
            w_out[mname] = {"mean": mean, "ci95": [lo, hi]}
        w_out["rubric_avg"] = round(sum(w_out[c]["mean"] for c in RUBRIC_CRITERIA) / len(RUBRIC_CRITERIA), 4)
        summary["writers"][wname] = w_out

    # Verify decoy control!
    dec = summary["writers"].get("decoy", {})
    dec_habit = (dec.get("habit") or {}).get("mean", 1.0)
    dec_idea = (dec.get("idea") or {}).get("mean", 1.0)
    non_dec_min_idea = min(((v.get("idea") or {}).get("mean", 0.0) for k, v in summary["writers"].items() if k != "decoy"), default=0.0)
    summary["controls"] = {
        "decoy_habit_le_0_15": dec_habit <= 0.15,
        "decoy_idea_below_all": dec_idea < non_dec_min_idea,
        "decoy_habit": dec_habit,
        "decoy_idea": dec_idea,
    }
    Path(args.out).write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return summary


def run_pairwise(args: argparse.Namespace, *, llm: Any = None) -> dict[str, Any]:
    dossiers = _read_jsonl(Path(args.dossiers))
    by_id = {d["id"]: d for d in dossiers}
    cand_rows = _read_jsonl(Path(args.candidate))
    base_rows = _read_jsonl(Path(args.baseline))
    cand_name = cand_rows[0].get("writer") or Path(args.candidate).stem
    base_name = base_rows[0].get("writer") or Path(args.baseline).stem
    cand_map = {(r.get("id") or r.get("key")): r.get("text", "") for r in cand_rows}
    base_map = {(r.get("id") or r.get("key")): r.get("text", "") for r in base_rows}

    ids = [d["id"] for d in dossiers if d["id"] in cand_map and d["id"] in base_map]
    if args.limit:
        ids = ids[: args.limit]

    meta: list[dict[str, Any]] = []
    convs: list[list[dict[str, str]]] = []
    for k, mid in enumerate(ids):
        d = by_id[mid]
        d_txt = render_dossier_text(d, version=3)
        dom = d.get("dataset_domain") or ("chessable_study" if str(mid).startswith("study:") else "lichess_open")
        c_txt, b_txt = cand_map[mid], base_map[mid]
        # Deterministic coin for order 1, reversed for order 2.
        fwd = hashlib.sha256(f"pair:{mid}".encode()).digest()[0] < 128
        for order, (a_txt, b_t, a_side, b_side) in (
            (1, (c_txt, b_txt, "candidate", "baseline") if fwd else (b_txt, c_txt, "baseline", "candidate")),
            (2, (b_txt, c_txt, "baseline", "candidate") if fwd else (c_txt, b_txt, "candidate", "baseline")),
        ):
            meta.append({"kind": "pair", "id": mid, "game_id": d["game_id"], "domain": dom, "order": order, "A": a_side, "B": b_side})
            convs.append([
                {"role": "system", "content": PAIRWISE_SYSTEM},
                {"role": "user", "content": f"Coaching Dossier:\n{d_txt}\n\nExplanation A:\n{a_txt}\n\nExplanation B:\n{b_t}"},
            ])
        # Same-text control (every 5th moment -> 40 controls for 200 moments).
        if k % 5 == 0:
            meta.append({"kind": "same", "id": mid, "game_id": d["game_id"], "A": "base", "B": "base"})
            convs.append([
                {"role": "system", "content": PAIRWISE_SYSTEM},
                {"role": "user", "content": f"Coaching Dossier:\n{d_txt}\n\nExplanation A:\n{b_txt}\n\nExplanation B:\n{b_txt}"},
            ])
        # Decoy vs baseline control (every 5th moment, both orders).
        if k % 5 == 2:
            dec = decoy_text(d, len(c_txt.split()))
            for a_t, b_t, a_s, b_s in ((dec, b_txt, "decoy", "baseline"), (b_txt, dec, "baseline", "decoy")):
                meta.append({"kind": "decoy", "id": mid, "game_id": d["game_id"], "A": a_s, "B": b_s})
                convs.append([
                    {"role": "system", "content": PAIRWISE_SYSTEM},
                    {"role": "user", "content": f"Coaching Dossier:\n{d_txt}\n\nExplanation A:\n{a_t}\n\nExplanation B:\n{b_t}"},
                ])

    raws = _run_vllm_chats(args.judge_model, convs, quantization=args.quantization, max_tokens=120, llm=llm)
    pair_wins_by_game: dict[str, list[float]] = {}
    domain_wins_by_game: dict[str, dict[str, list[float]]] = {}
    pair_wins = pair_losses = pair_ties = 0
    same_ties = same_total = 0
    decoy_wins = decoy_decided = 0

    for m, raw in zip(meta, raws):
        obj = _parse_json(raw)
        if not obj:
            continue
        ch = str(obj.get("choice", "")).strip()
        if m["kind"] == "pair":
            dom = m.get("domain", "unknown")
            if ch in ("A", "B"):
                winner = m[ch]
                val = 1.0 if winner == "candidate" else 0.0
                if winner == "candidate":
                    pair_wins += 1
                else:
                    pair_losses += 1
                pair_wins_by_game.setdefault(m["game_id"], []).append(val)
                domain_wins_by_game.setdefault(dom, {}).setdefault(m["game_id"], []).append(val)
            elif ch.lower() == "same":
                pair_ties += 1
        elif m["kind"] == "same":
            same_total += 1
            if ch.lower() == "same":
                same_ties += 1
        elif m["kind"] == "decoy":
            if ch in ("A", "B"):
                decoy_decided += 1
                if m[ch] == "decoy":
                    decoy_wins += 1

    win_rate, lo, hi = _bootstrap_ci(pair_wins_by_game)
    by_domain = {}
    for dom, d_groups in sorted(domain_wins_by_game.items()):
        dw, dlo, dhi = _bootstrap_ci(d_groups)
        decided_d = sum(len(v) for v in d_groups.values())
        by_domain[dom] = {"decided": decided_d, "win_rate": dw, "ci95": [dlo, dhi]}
    same_rate = round(same_ties / same_total, 4) if same_total else 0.0
    decoy_rate = round(decoy_wins / decoy_decided, 4) if decoy_decided else 0.0
    report = {
        "judge_model": args.judge_model,
        "candidate": cand_name,
        "baseline": base_name,
        "moments": len(ids),
        "decided": pair_wins + pair_losses,
        "candidate_wins": pair_wins,
        "baseline_wins": pair_losses,
        "ties": pair_ties,
        "win_rate": win_rate,
        "ci95": [lo, hi],
        "by_domain": by_domain,
        "controls": {
            "same_text_tie_rate": same_rate,
            "same_text_passed": same_rate >= 0.90,
            "decoy_win_rate_vs_baseline": decoy_rate,
            "decoy_passed": decoy_rate <= 0.25,
            "same_n": same_total,
            "decoy_n": decoy_decided,
        },
    }
    Path(args.out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))
    return report


def run_suite(args: argparse.Namespace) -> None:
    """Load judge model ONCE and run rubric + multiple pairwise matchups (cand:base:out_name)."""
    from vllm import LLM

    llm = LLM(model=args.judge_model, max_model_len=8192, gpu_memory_utilization=0.9, seed=0, quantization=args.quantization)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if args.rubric_texts:
        r_args = argparse.Namespace(
            dossiers=args.dossiers,
            texts=args.rubric_texts,
            judge_model=args.judge_model,
            quantization=args.quantization,
            limit=args.limit,
            out=str(out_dir / "rubric.json"),
        )
        run_rubric(r_args, llm=llm)
    for spec in args.pairs or []:
        cand, base, name = spec.split(":", 2)
        p_args = argparse.Namespace(
            dossiers=args.dossiers,
            candidate=cand,
            baseline=base,
            judge_model=args.judge_model,
            quantization=args.quantization,
            limit=args.limit,
            out=str(out_dir / f"pair-{name}.json"),
        )
        run_pairwise(p_args, llm=llm)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_rub = sub.add_parser("rubric")
    p_rub.add_argument("--dossiers", required=True)
    p_rub.add_argument("--texts", nargs="+", required=True)
    p_rub.add_argument("--judge-model", default="Qwen/Qwen3-30B-A3B-FP8")
    p_rub.add_argument("--quantization", default=None)
    p_rub.add_argument("--limit", type=int, default=0)
    p_rub.add_argument("--out", required=True)

    p_pair = sub.add_parser("pairwise")
    p_pair.add_argument("--dossiers", required=True)
    p_pair.add_argument("--candidate", required=True)
    p_pair.add_argument("--baseline", required=True)
    p_pair.add_argument("--judge-model", default="Qwen/Qwen3-30B-A3B-FP8")
    p_pair.add_argument("--quantization", default=None)
    p_pair.add_argument("--limit", type=int, default=0)
    p_pair.add_argument("--out", required=True)

    p_suite = sub.add_parser("suite")
    p_suite.add_argument("--dossiers", required=True)
    p_suite.add_argument("--rubric-texts", nargs="*", default=[])
    p_suite.add_argument("--pairs", nargs="*", default=[], help="List of cand_jsonl:base_jsonl:label")
    p_suite.add_argument("--judge-model", default="Qwen/Qwen3-30B-A3B-FP8")
    p_suite.add_argument("--quantization", default=None)
    p_suite.add_argument("--limit", type=int, default=0)
    p_suite.add_argument("--out-dir", required=True)

    args = parser.parse_args()
    if args.cmd == "rubric":
        run_rubric(args)
    elif args.cmd == "pairwise":
        run_pairwise(args)
    else:
        run_suite(args)


if __name__ == "__main__":
    main()
