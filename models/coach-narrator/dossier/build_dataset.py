"""Build a diverse, 100%-open, leak-free Coaching Dossier dataset from Lichess data.

Combines four real-game moment types from local CC0 Lichess datasets
(``games-2026-10`` and ``tactics-v1``), strictly split by ``game_id``:
  1. ``missed_tactic`` (~40%): missed real-game tactics (``tactics-v1``, ``found == 0``)
  2. ``game_blunder``  (~30%): rapid game blunders & mistakes (``games-2026-10``, ``loss >= 15``)
  3. ``practical_choice`` (~18%): rapid inaccuracies / practical-vs-sharp moments (``6 <= loss < 15``)
  4. ``good_find``     (~12%): hard real-game tactics found by the player (``tactics-v1``, ``found == 1``)

Multi-step enrichment pipeline:
  Stage 1: Maia-3 23M batched inference at current band ``R`` and next band ``R+300``
  Stage 2: Stockfish 18 multiprocessing (MultiPV=4, played refutation, opponent threat, Maia-3 trap probe)
  Stage 3: Maia-3 23M multi-ply PV human-playability scoring at ``R`` and ``R+300``
  Stage 4: Gated ``puzzle-themes`` (``transformer-medium-hand-solution-quadruple``) motif classification

usage:
    python models/coach-narrator/dossier/build_dataset.py --train 1800 --heldout 200 --workers 10
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import json
import os
import time
from multiprocessing import get_context
from pathlib import Path
from typing import Any

import chess
import polars as pl

from chess_coach_models import paths

from .dossier import assemble_dossier, band_label, dossier_to_messages, next_band_rating
from .heuristics import template_narration
from .models_bridge import Maia3Scorer, StockfishAnalyzer, ThemeClassifier

_SF: StockfishAnalyzer | None = None


def _init_sf(binary: str | None, nodes: int) -> None:
    global _SF
    _SF = StockfishAnalyzer(binary=binary, nodes=nodes, multipv=4, pv_plies=8, hash_mb=32)


def _run_sf_job(job: tuple[int, str, str, list[str]]) -> tuple[int, dict[str, Any]]:
    idx, fen, played_uci, extra_ucis = job
    assert _SF is not None
    return idx, _SF.analyse_position(fen, played_uci=played_uci, extra_ucis=extra_ucis, check_threat=True)


def _stable_rank(key: str) -> str:
    return hashlib.sha256(f"coach-dossier-v2:{key}".encode()).hexdigest()


def _sample_raw_moments(n_train: int, n_heldout: int) -> list[dict[str, Any]]:
    """Sample stratified open moments from games-2026-10 and tactics-v1 with strict game_id split."""
    tactics_df = pl.read_parquet(paths.ROOT / "data" / "processed" / "tactics-v1" / "rows.parquet")
    games_df = pl.read_parquet(paths.ROOT / "data" / "processed" / "games-2026-10" / "rows.parquet")

    # Reserve held-out game_ids strictly from split == "test"; train strictly from split == "train".
    heldout_games: set[str] = set()
    train_games: set[str] = set()
    picked: list[dict[str, Any]] = []

    quotas = {
        "train": {
            "missed_tactic": int(round(n_train * 0.40)),
            "game_blunder": int(round(n_train * 0.30)),
            "practical_choice": int(round(n_train * 0.18)),
            "good_find": n_train - int(round(n_train * 0.40)) - int(round(n_train * 0.30)) - int(round(n_train * 0.18)),
        },
        "heldout": {
            "missed_tactic": int(round(n_heldout * 0.40)),
            "game_blunder": int(round(n_heldout * 0.30)),
            "practical_choice": int(round(n_heldout * 0.18)),
            "good_find": n_heldout - int(round(n_heldout * 0.40)) - int(round(n_heldout * 0.30)) - int(round(n_heldout * 0.18)),
        },
    }

    for split_name, ds_split in (("heldout", "test"), ("train", "train")):
        q = quotas[split_name]
        # 1. Missed tactics & good finds from tactics-v1 (club ratings 1000..1950, diverse themes).
        tac = tactics_df.filter(
            (pl.col("split") == ds_split)
            & (pl.col("mover_elo") >= 1000)
            & (pl.col("mover_elo") <= 1950)
            & (pl.col("played").is_not_null())
        ).select(["key", "puzzle_id", "game_id", "fen", "setup", "played", "found", "mover_elo", "themes"])

        for mtype, want_found in (("missed_tactic", 0), ("good_find", 1)):
            target_n = q[mtype]
            sub = tac.filter(pl.col("found") == want_found)
            rows = sub.to_dicts()
            rows.sort(key=lambda r: _stable_rank(r["key"]))
            # Diversity cap per primary theme so rare motifs are well-represented!
            theme_counts: collections.Counter[str] = collections.Counter()
            per_theme_cap = max(8, target_n // 12)
            added = 0
            for pass_cap in (per_theme_cap, target_n):
                for r in rows:
                    if added >= target_n:
                        break
                    gid = r["game_id"]
                    if split_name == "train" and gid in heldout_games:
                        continue
                    if split_name == "heldout" and gid in train_games:
                        continue
                    if (split_name == "heldout" and gid in heldout_games) or (split_name == "train" and gid in train_games):
                        continue
                    primary = (r.get("themes") or "").split()[0] if r.get("themes") else "other"
                    if theme_counts[primary] >= pass_cap:
                        continue
                    try:
                        b = chess.Board(r["fen"])
                        mv = chess.Move.from_uci(r["played"])
                        if mv not in b.legal_moves:
                            continue
                    except Exception:
                        continue
                    theme_counts[primary] += 1
                    if split_name == "heldout":
                        heldout_games.add(gid)
                    else:
                        train_games.add(gid)
                    picked.append({
                        "id": f"tactic:{r['puzzle_id']}",
                        "game_id": gid,
                        "split": split_name,
                        "moment_type": mtype,
                        "fen": r["fen"],
                        "setup_uci": r.get("setup"),
                        "played_uci": r["played"],
                        "player_rating": int(r["mover_elo"]),
                        "source": "https://huggingface.co/datasets/Lichess/chess-puzzles-with-games",
                        "licence": "CC0 1.0, database.lichess.org",
                        "attribution": "Lichess puzzles with games (CC0 1.0)",
                    })
                    added += 1

        # 2. Rapid game blunders and practical/inaccuracy choices from games-2026-10.
        gms = games_df.filter(
            (pl.col("split") == ds_split)
            & (pl.col("player_elo") >= 1000)
            & (pl.col("player_elo") <= 1950)
            & (pl.col("fen").is_not_null())
            & (pl.col("worst_move").is_not_null())
        ).select(["key", "game_id", "fen", "last_move", "worst_move", "loss_worst", "player_elo"])

        for mtype, lo, hi in (("game_blunder", 15.0, 100.0), ("practical_choice", 6.0, 15.0)):
            target_n = q[mtype]
            sub = gms.filter((pl.col("loss_worst") >= lo) & (pl.col("loss_worst") < hi))
            rows = sub.to_dicts()
            rows.sort(key=lambda r: _stable_rank(r["key"]))
            added = 0
            for r in rows:
                if added >= target_n:
                    break
                gid = r["game_id"]
                if gid in heldout_games or gid in train_games:
                    continue
                try:
                    b = chess.Board(r["fen"])
                    mv = chess.Move.from_uci(r["worst_move"])
                    if mv not in b.legal_moves:
                        continue
                except Exception:
                    continue
                if split_name == "heldout":
                    heldout_games.add(gid)
                else:
                    train_games.add(gid)
                picked.append({
                    "id": f"game:{r['key']}",
                    "game_id": gid,
                    "split": split_name,
                    "moment_type": mtype,
                    "fen": r["fen"],
                    "setup_uci": r.get("last_move"),
                    "played_uci": r["worst_move"],
                    "player_rating": int(r["player_elo"]),
                    "source": "https://database.lichess.org/standard/lichess_db_standard_rated_2026-10.pgn.zst",
                    "licence": "CC0 1.0, database.lichess.org",
                    "attribution": "Lichess rated rapid games 2026-10 (CC0 1.0)",
                })
                added += 1

    # Sanity check zero game_id overlap between train and heldout!
    assert not (train_games & heldout_games), "Data leakage detected between train and heldout game_ids!"
    return picked


def build(
    *,
    n_train: int = 1800,
    n_heldout: int = 200,
    sf_nodes: int = 150_000,
    workers: int = 10,
    maia_model: str = "maia3-23m",
    out_dir: Path | None = None,
) -> dict[str, Any]:
    t0 = time.time()
    out_dir = out_dir or (paths.ROOT / "data" / "corpus" / "coach-dossier")
    out_dir.mkdir(parents=True, exist_ok=True)

    raw = _sample_raw_moments(n_train, n_heldout)
    print(f"[1/5] Sampled {len(raw)} leak-free open moments in {time.time() - t0:.1f}s", flush=True)

    # Stage 1: Maia-3 root position scoring at current band R and next band R+300.
    t1 = time.time()
    maia = Maia3Scorer(model_name=maia_model)
    cur_reqs = [(m["fen"], band_label(m["player_rating"]), band_label(m["player_rating"])) for m in raw]
    nxt_reqs = [(m["fen"], next_band_rating(m["player_rating"]), next_band_rating(m["player_rating"])) for m in raw]
    maia_cur_list = maia.score_batch(cur_reqs, batch_size=128)
    maia_nxt_list = maia.score_batch(nxt_reqs, batch_size=128)
    print(f"[2/5] Maia-3 ({maia_model}) scored {len(raw)} x 2 bands on {maia.device} in {time.time() - t1:.1f}s", flush=True)

    # Stage 2: Stockfish 18 multiprocessing (MultiPV=4 + played refutation + threat + top Maia-3 tempting moves).
    t2 = time.time()
    sf_jobs = []
    for idx, (m, mc) in enumerate(zip(raw, maia_cur_list)):
        extras = [c["uci"] for c in mc["top"][:2] if c["prob"] >= 0.18 and c["uci"] != m["played_uci"]]
        sf_jobs.append((idx, m["fen"], m["played_uci"], extras))

    sf_results: dict[int, dict[str, Any]] = {}
    ctx = get_context("spawn")
    with ctx.Pool(processes=workers, initializer=_init_sf, initargs=(None, sf_nodes)) as pool:
        for done_i, (idx, res) in enumerate(pool.imap_unordered(_run_sf_job, sf_jobs, chunksize=8), start=1):
            sf_results[idx] = res
            if done_i % 400 == 0 or done_i == len(sf_jobs):
                print(f"   Stockfish: {done_i}/{len(sf_jobs)} ({time.time() - t2:.1f}s)", flush=True)

    # Stage 3: Maia-3 multi-ply human playability along top 3 Stockfish PVs (ply 0 and ply 2 — mover's follow-up!).
    t3 = time.time()
    followup_reqs: list[tuple[str, int, int]] = []
    followup_meta: list[tuple[int, str, str, str]] = []  # (moment_idx, cand_uci, band_tag, followup_uci)
    for idx, m in enumerate(raw):
        sf = sf_results[idx]
        cur_b = band_label(m["player_rating"])
        nxt_b = next_band_rating(m["player_rating"])
        for ln in (sf.get("lines") or [])[:3]:
            pv = ln.get("pv") or []
            if len(pv) >= 3:
                try:
                    b = chess.Board(m["fen"])
                    b.push(chess.Move.from_uci(pv[0]))
                    b.push(chess.Move.from_uci(pv[1]))
                    f_mv = chess.Move.from_uci(pv[2])
                    if f_mv in b.legal_moves:
                        f_fen = b.fen()
                        followup_reqs.append((f_fen, cur_b, cur_b))
                        followup_meta.append((idx, ln["move"], "cur", pv[2]))
                        followup_reqs.append((f_fen, nxt_b, nxt_b))
                        followup_meta.append((idx, ln["move"], "nxt", pv[2]))
                except Exception:
                    pass

    fu_scored = maia.score_batch(followup_reqs, batch_size=128) if followup_reqs else []
    fu_probs: dict[tuple[int, str, str], float] = {}
    for (idx, cand_uci, tag, fu_uci), res in zip(followup_meta, fu_scored):
        fu_probs[(idx, cand_uci, tag)] = float(res["policy"].get(fu_uci, 0.0))

    playability_by_moment: list[dict[str, str]] = []
    for idx, m in enumerate(raw):
        sf = sf_results[idx]
        mc = maia_cur_list[idx]["policy"]
        mn = maia_nxt_list[idx]["policy"]
        pmap: dict[str, str] = {}
        for ln in (sf.get("lines") or [])[:3]:
            cu = ln["move"]
            p_cur = [float(mc.get(cu, 0.0))]
            p_nxt = [float(mn.get(cu, 0.0))]
            if (idx, cu, "cur") in fu_probs:
                p_cur.append(fu_probs[(idx, cu, "cur")])
            if (idx, cu, "nxt") in fu_probs:
                p_nxt.append(fu_probs[(idx, cu, "nxt")])
            pmap[cu] = maia.classify_playability(p_cur, p_nxt)
        playability_by_moment.append(pmap)
    print(f"[3/5] Maia-3 multi-ply line playability scored ({len(followup_reqs)} follow-up queries) in {time.time() - t3:.1f}s", flush=True)

    # Stage 4: Gated puzzle-themes classifier (ONLY on lines passing tactical-swing gate!).
    t4 = time.time()
    themer = ThemeClassifier(run_name="transformer-medium-hand-solution-quadruple")
    best_theme_reqs: list[tuple[int, str, str | None, list[str]]] = []
    ref_theme_reqs: list[tuple[int, str, str | None, list[str]]] = []

    for idx, m in enumerate(raw):
        sf = sf_results[idx]
        lines = sf.get("lines") or []
        if not lines:
            continue
        best_ln = lines[0]
        # Tactical-swing gate (critical per our Pass 3 non-tactical FP finding!):
        # Fire only if forcing margin >= 10 win% OR checkmate OR played loss >= 12 win%.
        is_tactical_best = (
            sf.get("forcing_margin", 0.0) >= 10.0
            or (best_ln.get("mate") is not None and best_ln["mate"] > 0)
            or (sf.get("played_loss") or 0.0) >= 12.0
        )
        if is_tactical_best and best_ln.get("pv"):
            best_theme_reqs.append((idx, m["fen"], m.get("setup_uci"), best_ln["pv"]))

        played_sf = sf.get("played")
        if played_sf and (sf.get("played_loss") or 0.0) >= 12.0:
            pv = played_sf.get("pv") or []
            reply_ucis = pv[1:] if pv and pv[0] == m["played_uci"] else pv
            if reply_ucis:
                b = chess.Board(m["fen"])
                b.push(chess.Move.from_uci(m["played_uci"]))
                ref_theme_reqs.append((idx, b.fen(), m["played_uci"], reply_ucis))

    best_theme_preds = themer.predict_lines([(f, s, p) for _, f, s, p in best_theme_reqs], threshold=0.72)
    ref_theme_preds = themer.predict_lines([(f, s, p) for _, f, s, p in ref_theme_reqs], threshold=0.72)
    best_themes_map = {idx: preds for (idx, _, _, _), preds in zip(best_theme_reqs, best_theme_preds)}
    ref_themes_map = {idx: preds for (idx, _, _, _), preds in zip(ref_theme_reqs, ref_theme_preds)}
    print(f"[4/5] puzzle-themes classified {len(best_theme_reqs)} best + {len(ref_theme_reqs)} refutation tactical lines in {time.time() - t4:.1f}s", flush=True)

    # Stage 5: Assemble dossiers, render v1 & v2 prompts, and write split JSONLs.
    dossiers_by_split: dict[str, list[dict[str, Any]]] = {"train": [], "heldout": []}
    for idx, m in enumerate(raw):
        d = assemble_dossier(
            moment_id=m["id"],
            game_id=m["game_id"],
            split=m["split"],
            moment_type=m["moment_type"],
            fen=m["fen"],
            player_rating=m["player_rating"],
            move_played_uci=m["played_uci"],
            sf=sf_results[idx],
            maia_cur=maia_cur_list[idx],
            maia_next=maia_nxt_list[idx],
            line_playability=playability_by_moment[idx],
            best_themes=best_themes_map.get(idx, []),
            refutation_themes=ref_themes_map.get(idx, []),
            source=m["source"],
            licence=m["licence"],
            attribution=m["attribution"],
        )
        if d is not None:
            dossiers_by_split[m["split"]].append(d)

    summary: dict[str, Any] = {"total_seconds": round(time.time() - t0, 1), "splits": {}}
    for sp, items in dossiers_by_split.items():
        (out_dir / f"dossiers-{sp}.jsonl").write_text(
            "".join(json.dumps(d, ensure_ascii=False) + "\n" for d in items),
            encoding="utf-8",
        )
        for ver in (1, 2):
            prompt_rows = [
                {
                    "id": d["id"],
                    "game_id": d["game_id"],
                    "split": sp,
                    "moment_type": d["moment_type"],
                    "player_rating": d["player_rating"],
                    "version": f"dossier-v{ver}",
                    "messages": dossier_to_messages(d, version=ver),
                    "source": d["source"],
                    "licence": d["licence"],
                    "attribution": d["attribution"],
                }
                for d in items
            ]
            (out_dir / f"prompts-{sp}-v{ver}.jsonl").write_text(
                "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in prompt_rows),
                encoding="utf-8",
            )
        if sp == "heldout":
            tmpl_rows = [{"id": d["id"], "writer": "code-template", "text": template_narration(d)} for d in items]
            (out_dir / "template-heldout.jsonl").write_text(
                "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in tmpl_rows),
                encoding="utf-8",
            )
        type_counts = dict(collections.Counter(d["moment_type"] for d in items))
        advice_counts = dict(collections.Counter(d["band_guidance"]["advice_type"] for d in items))
        prac_count = sum(1 for d in items if d["recommendation"].get("practical_current_band"))
        threat_count = sum(1 for d in items if d.get("opponent_threat"))
        theme_count = sum(1 for d in items if d["recommendation"]["best"].get("themes"))
        summary["splits"][sp] = {
            "count": len(items),
            "by_type": type_counts,
            "by_advice_type": advice_counts,
            "with_practical_alt": prac_count,
            "with_opponent_threat": threat_count,
            "with_puzzle_themes": theme_count,
        }

    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(f"[5/5] Done! Summary:\n{json.dumps(summary, indent=2)}", flush=True)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--train", type=int, default=1800)
    parser.add_argument("--heldout", type=int, default=200)
    parser.add_argument("--nodes", type=int, default=150_000)
    parser.add_argument("--workers", type=int, default=min(10, max(1, (os.cpu_count() or 4) - 2)))
    parser.add_argument("--maia", default="maia3-23m")
    parser.add_argument("--out-dir", default="")
    args = parser.parse_args()
    build(
        n_train=args.train,
        n_heldout=args.heldout,
        sf_nodes=args.nodes,
        workers=args.workers,
        maia_model=args.maia,
        out_dir=Path(args.out_dir) if args.out_dir else None,
    )


if __name__ == "__main__":
    main()
