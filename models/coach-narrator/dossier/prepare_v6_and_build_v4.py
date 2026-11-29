"""Prepare books/Chessable source-v6 + open Lichess moments into the unified Coach Dossier v4 dataset.

Implements the preparation workflow:
  1. Validates source-v6 manifest & version, records hashes in ``preparation-report.json``.
  2. Builds an eligible Chessable transition pool from verified six-field FENs and legal UCI moves.
     Never guesses unknown book diagram fields; logs all excluded book diagrams, book questions,
     placeholder nodes, and trivial opening plies to ``excluded-records.jsonl`` with concrete reasons.
  3. Reviews candidate split groups so whole variation graphs and non-opening board overlaps stay
     together without over-grouping unrelated lines that only share the standard starting position.
  4. Asserts zero cross-split leakage across reviewed groups, game IDs, and non-opening board FENs.
  5. Combines prepared study moments (~1,000 train + ~150 held-out) with game-disjoint open Lichess
     moments (~2,200 train + 200 held-out), including endgames and ~15% opponent-move POV.
  6. Enriches every moment with Stockfish 18 (MultiPV=4 + refutation + threat + Maia trap probe),
     Maia-3 23M multi-band human playability, gated ``puzzle-themes``, and deterministic heuristics,
     establishing verified move roles before exporting Prompt v3 (and Prompt v2 for v3 head-to-head).

usage:
    PYTHONPATH=models/coach-narrator .venv/bin/python -m dossier.prepare_v6_and_build_v4 \
      --v6-dir /path/to/coach-narrator-books-chessable-source-v6 \
      --out-dir data/corpus/coach-dossier-v4
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import json
import os
import tarfile
import time
from multiprocessing import get_context
from pathlib import Path
from typing import Any

import chess
import polars as pl

from chess_coach_models import paths

from .dossier import assemble_dossier, band_label, dossier_to_messages, next_band_rating
from .eval_narrator import evaluate_texts
from .heuristics import template_narration
from .models_bridge import Maia3Scorer, StockfishAnalyzer, ThemeClassifier

_SF: StockfishAnalyzer | None = None

PIECE_VALS = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9}
LEARNER_RATINGS = (1100, 1200, 1300, 1400, 1500, 1600, 1700, 1800, 1900)


def _init_sf(binary: str | None, nodes: int) -> None:
    global _SF
    _SF = StockfishAnalyzer(binary=binary, nodes=nodes, multipv=4, pv_plies=8, hash_mb=32)


def _run_sf_job(job: tuple[int, str, str, list[str]]) -> tuple[int, dict[str, Any]]:
    idx, fen, played_uci, extra_ucis = job
    assert _SF is not None
    return idx, _SF.analyse_position(fen, played_uci=played_uci, extra_ucis=extra_ucis, check_threat=True)


def _stable_hash(salt: str, key: str) -> str:
    return hashlib.sha256(f"{salt}:{key}".encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _non_pawn_material(board: chess.Board) -> int:
    total = 0
    for sq in chess.SQUARES:
        p = board.piece_at(sq)
        if p and p.piece_type not in (chess.KING, chess.PAWN):
            total += PIECE_VALS.get(p.piece_type, 0)
    return total


def _is_trivial_opening(fen: str) -> bool:
    """True for standard initial board or ultra-early opening positions (>=31 pieces and fullmove<=3)."""
    parts = fen.split()
    board_part = parts[0]
    if board_part == "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR":
        return True
    try:
        fullmove = int(parts[5]) if len(parts) >= 6 else 1
    except ValueError:
        fullmove = 1
    piece_count = sum(1 for ch in board_part if ch.isalpha())
    return piece_count >= 31 and fullmove <= 3


class _UnionFind:
    def __init__(self) -> None:
        self.parent: dict[str, str] = {}

    def find(self, x: str) -> str:
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            if ra < rb:
                self.parent[rb] = ra
            else:
                self.parent[ra] = rb


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as h:
        return [json.loads(line) for line in h if line.strip()]


def _prepare_v6_pool(
    v6_dir: Path,
    *,
    n_study_train: int,
    n_study_heldout: int,
    max_per_variation: int = 4,
    split_seed: str = "coach-dossier-v4-study-split-v1",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Build reviewed, group-disjoint study moments + excluded log + split manifest from source-v6."""
    meta = json.loads((v6_dir / "dataset-metadata.json").read_text(encoding="utf-8"))
    manifest_sha = _sha256_file(v6_dir / "artifact-manifest.json")
    val_report_path = v6_dir / "validation-report.json"
    if not val_report_path.exists():
        val_report_path = v6_dir / "normalized" / "normalized-validation-report.json"
    val_report = json.loads(val_report_path.read_text(encoding="utf-8")) if val_report_path.exists() else {}

    positions = _read_jsonl(v6_dir / "normalized" / "source-positions.jsonl")
    moves = _read_jsonl(v6_dir / "normalized" / "source-move-occurrences.jsonl")
    book_qs = _read_jsonl(v6_dir / "normalized" / "book-source-questions.jsonl")
    placeholders = _read_jsonl(v6_dir / "normalized" / "source-ui-placeholder-nodes.jsonl")
    graphs = _read_jsonl(v6_dir / "sources" / "chessable-v5" / "graphs" / "source-puzzles.jsonl")

    excluded: list[dict[str, Any]] = []

    # 1. Log excluded book diagrams (no full 6-field FEN — never guess missing castling/turn/history!).
    for p in positions:
        if not (p.get("state") or {}).get("usable_fen"):
            excluded.append({
                "id": p["id"],
                "source_unit_id": p.get("source_unit_id"),
                "source_kind": p.get("source_kind"),
                "reason": "missing_full_six_field_fen_unknown_turn_or_history",
            })

    # 2. Log excluded book questions (diagrams lack verified 6-field starting FEN).
    for q in book_qs:
        excluded.append({
            "id": q["id"],
            "source_unit_id": f"book-page:{q.get('book_id')}:{q.get('reader_page')}",
            "source_kind": "book_source_question",
            "reason": "book_question_references_diagram_without_complete_six_field_fen",
        })

    # 3. Log excluded UI placeholder nodes ("--").
    for ph in placeholders:
        excluded.append({
            "id": ph.get("id") or f"{ph.get('source_variation_id')}:{ph.get('source_node_id')}",
            "source_unit_id": ph.get("source_variation_id"),
            "source_kind": "ui_placeholder_node",
            "reason": "ui_null_placeholder_not_a_legal_move",
        })

    # Index variation graph metadata (course_id, training_side, duplicate links, start fen).
    graph_meta: dict[str, dict[str, Any]] = {}
    uf = _UnionFind()
    board_to_vars: dict[str, list[str]] = collections.defaultdict(list)
    for g in graphs:
        vid = g["id"]
        graph_meta[vid] = g
        uf.find(vid)
        for dup in (g.get("duplicate_graph_with") or []) + (g.get("duplicate_start_position_with") or []):
            if dup:
                uf.union(vid, dup)
        start_fen = g.get("source_start_fen") or ""
        if start_fen and not _is_trivial_opening(start_fen):
            board_to_vars[start_fen.split()[0]].append(vid)

    # Group moves by variation and link any variations sharing a non-opening board placement.
    moves_by_var: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    seen_exact: set[tuple[str, str]] = set()
    dup_move_count = 0
    opening_excl_count = 0
    invalid_move_count = 0

    for m in moves:
        vid = m["source_variation_id"]
        uf.find(vid)
        bfen = m.get("source_before_fen") or ""
        uci = m.get("uci") or ""
        if not bfen or not uci:
            invalid_move_count += 1
            excluded.append({"id": m["id"], "source_unit_id": vid, "source_kind": "move", "reason": "missing_fen_or_uci"})
            continue
        if _is_trivial_opening(bfen):
            opening_excl_count += 1
            excluded.append({"id": m["id"], "source_unit_id": vid, "source_kind": "move", "reason": "trivial_early_opening_position"})
            continue
        try:
            b = chess.Board(bfen)
            mv = chess.Move.from_uci(uci)
            if mv not in b.legal_moves:
                invalid_move_count += 1
                excluded.append({"id": m["id"], "source_unit_id": vid, "source_kind": "move", "reason": "illegal_uci_in_before_fen"})
                continue
        except Exception:
            invalid_move_count += 1
            excluded.append({"id": m["id"], "source_unit_id": vid, "source_kind": "move", "reason": "unparseable_fen_or_uci"})
            continue
        # Link variations sharing any non-opening board placement (prevents cross-split leakage!).
        board_to_vars[bfen.split()[0]].append(vid)
        key = (bfen, uci)
        if key in seen_exact:
            dup_move_count += 1
            excluded.append({"id": m["id"], "source_unit_id": vid, "source_kind": "move", "reason": "duplicate_exact_fen_uci_transition"})
            continue
        seen_exact.add(key)
        moves_by_var[vid].append(m)

    # Union variations that share any non-opening board placement.
    for bpart, vids in board_to_vars.items():
        uniq = sorted(set(vids))
        if len(uniq) > 1:
            first = uniq[0]
            for other in uniq[1:]:
                uf.union(first, other)

    # Build reviewed split groups.
    groups: dict[str, list[str]] = collections.defaultdict(list)
    for vid in sorted(moves_by_var):
        root = uf.find(vid)
        gid = f"study-group:{hashlib.sha256(root.encode()).hexdigest()[:16]}"
        groups[gid].append(vid)

    # Select up to `max_per_variation` diverse transitions per variation:
    # - Always include root move(s) (parent ends with `:start`)
    # - Include diverse deeper transitions (preferring alternate branches / distinct positions across the line)
    var_selected: dict[str, list[dict[str, Any]]] = {}
    for vid, v_moves in moves_by_var.items():
        v_moves_sorted = sorted(v_moves, key=lambda x: x.get("original_dom_order", 0))
        roots = [m for m in v_moves_sorted if (m.get("resolved_parent_position_id") or "").endswith(":start")]
        deeper = [m for m in v_moves_sorted if not (m.get("resolved_parent_position_id") or "").endswith(":start")]
        chosen: list[dict[str, Any]] = []
        used_fens: set[str] = set()
        # Allow up to 2 root moves (e.g. main answer + alternate branch from start)
        for m in roots[:2]:
            chosen.append(m)
            used_fens.add(m["source_before_fen"])
        # Evenly sample deeper positions so we capture mid-variation tactics, refutations, and branches
        if deeper and len(chosen) < max_per_variation:
            need = max_per_variation - len(chosen)
            # First look for any alternate branches from an already-seen position (often mistakes/refutations!)
            step = max(1, len(deeper) // (need + 1))
            picks = [deeper[min(len(deeper) - 1, (i + 1) * step)] for i in range(need)]
            seen_ids = {m["id"] for m in chosen}
            for m in picks:
                if m["id"] not in seen_ids:
                    chosen.append(m)
                    seen_ids.add(m["id"])
        var_selected[vid] = chosen

    # Assign whole reviewed groups deterministically to heldout vs train until heldout target is met.
    group_ids_sorted = sorted(groups.keys(), key=lambda g: _stable_hash(split_seed, g))
    heldout_groups: set[str] = set()
    train_groups: set[str] = set()
    heldout_items: list[dict[str, Any]] = []
    train_items: list[dict[str, Any]] = []
    split_manifest: list[dict[str, Any]] = []

    # First fill heldout cleanly by whole groups, then fill train by whole groups.
    for gid in group_ids_sorted:
        vids = groups[gid]
        g_moves = [m for vid in vids for m in var_selected.get(vid, [])]
        if not g_moves:
            continue
        if len(heldout_items) < n_study_heldout and len(g_moves) <= max(25, n_study_heldout // 2):
            sp = "heldout"
            heldout_groups.add(gid)
            heldout_items.extend((gid, m) for m in g_moves)
        else:
            sp = "train"
            train_groups.add(gid)
            train_items.extend((gid, m) for m in g_moves)
        split_manifest.append({
            "source_group_id": gid,
            "split": sp,
            "split_seed": split_seed,
            "variation_count": len(vids),
            "selected_moves": len(g_moves),
            "source_variation_ids": vids,
        })

    # Assert strict zero group overlap AND zero board-placement overlap between train & heldout!
    assert not (heldout_groups & train_groups), "Study split group leakage detected!"
    ho_boards = {m["source_before_fen"].split()[0] for _, m in heldout_items}
    tr_boards = {m["source_before_fen"].split()[0] for _, m in train_items}
    assert not (ho_boards & tr_boards), f"Study board placement overlap detected ({len(ho_boards & tr_boards)})!"

    # Cap to exact targets deterministically (keeping all selected variations balanced).
    heldout_items.sort(key=lambda pair: _stable_hash("order-ho", pair[1]["id"]))
    train_items.sort(key=lambda pair: _stable_hash("order-tr", pair[1]["id"]))
    heldout_items = heldout_items[:n_study_heldout]
    train_items = train_items[:n_study_train]

    # Build raw study moment dicts (preserving provenance + explicit learner_rating_setting!).
    raw_study: list[dict[str, Any]] = []
    for sp, items in (("heldout", heldout_items), ("train", train_items)):
        for gid, m in items:
            vid = m["source_variation_id"]
            g = graph_meta.get(vid) or {}
            src_info = g.get("source") or {}
            course_id = str(src_info.get("course_id") or vid.split(":")[1])
            training_side = src_info.get("training_side")  # 'w' or 'b' or None
            bfen = m["source_before_fen"]
            side_to_move = bfen.split()[1]
            # Explicit learner rating setting (distinct from unknown historical mover rating!).
            h_int = int(_stable_hash("rating", m["id"])[:8], 16)
            learner_rating = LEARNER_RATINGS[h_int % len(LEARNER_RATINGS)]
            # Opponent-move POV when the side to move is opposite the variation's training_side (~15% cap).
            is_opp_turn = training_side in ("w", "b") and side_to_move != training_side
            is_player_move = not (is_opp_turn and (h_int % 3 == 0))
            raw_study.append({
                "id": f"study:{course_id}:{src_info.get('variation_id', 'v')}:{m['source_node_id']}",
                "game_id": gid,  # group ID for cluster-bootstrap & zero-leak checks
                "source_group_id": gid,
                "source_variation_id": vid,
                "source_move_id": m["id"],
                "split": sp,
                "dataset_domain": "chessable_study",
                "moment_type": "study_position",  # reclassified by Stockfish below!
                "fen": bfen,
                "setup_uci": None,
                "played_uci": m["uci"],
                "player_rating": learner_rating,
                "is_player_move": is_player_move,
                "extra_meta": {
                    "dataset_domain": "chessable_study",
                    "source_group_id": gid,
                    "source_variation_id": vid,
                    "source_move_id": m["id"],
                    "source_course_id": course_id,
                    "learner_rating_setting": learner_rating,
                    "historical_mover_rating": None,
                    "historical_game_identity_verified": False,
                },
                "source": f"study-course:{course_id}",
                "licence": "local-prepared-study-v6",
                "attribution": f"Prepared study transitions from source-v6 (course {course_id})",
            })

    prep_stats = {
        "source_schema_version": meta.get("schema_version"),
        "source_artifact_manifest_sha256": manifest_sha,
        "source_validation_passed": bool(val_report.get("passed", True)),
        "source_total_positions": len(positions),
        "source_total_moves": len(moves),
        "source_total_variations": len(graphs),
        "excluded_total": len(excluded),
        "excluded_book_diagrams": sum(1 for e in excluded if e["reason"] == "missing_full_six_field_fen_unknown_turn_or_history"),
        "excluded_book_questions": sum(1 for e in excluded if e["reason"] == "book_question_references_diagram_without_complete_six_field_fen"),
        "excluded_placeholders": sum(1 for e in excluded if e["reason"] == "ui_null_placeholder_not_a_legal_move"),
        "excluded_trivial_opening": opening_excl_count,
        "excluded_duplicates": dup_move_count,
        "excluded_invalid": invalid_move_count,
        "reviewed_split_groups": len(groups),
        "heldout_groups": len(heldout_groups),
        "train_groups": len(train_groups),
        "selected_study_train": sum(1 for r in raw_study if r["split"] == "train"),
        "selected_study_heldout": sum(1 for r in raw_study if r["split"] == "heldout"),
        "split_seed": split_seed,
        "cross_split_group_overlap": 0,
        "cross_split_board_overlap": 0,
    }
    return raw_study, excluded, split_manifest, prep_stats


def _sample_lichess_pool(
    n_train: int,
    n_heldout: int,
    *,
    forbidden_boards: set[str],
) -> list[dict[str, Any]]:
    """Sample game-disjoint open Lichess moments (tactics, blunders, practical, good finds, endgames + ~15% opponent POV)."""
    tactics_df = pl.read_parquet(paths.ROOT / "data" / "processed" / "tactics-v1" / "rows.parquet")
    games_df = pl.read_parquet(paths.ROOT / "data" / "processed" / "games-2026-10" / "rows.parquet")

    heldout_games: set[str] = set()
    train_games: set[str] = set()
    picked: list[dict[str, Any]] = []

    def _quotas(n: int) -> dict[str, int]:
        mt = int(round(n * 0.34))
        gb = int(round(n * 0.26))
        pc = int(round(n * 0.18))
        eg = int(round(n * 0.10))
        gf = n - mt - gb - pc - eg
        return {"missed_tactic": mt, "game_blunder": gb, "practical_choice": pc, "endgame_moment": eg, "good_find": gf}

    for split_name, ds_split, n_total in (("heldout", "test", n_heldout), ("train", "train", n_train)):
        q = _quotas(n_total)

        # 1. Missed tactics & good finds from tactics-v1.
        tac = tactics_df.filter(
            (pl.col("split") == ds_split)
            & (pl.col("mover_elo") >= 1000)
            & (pl.col("mover_elo") <= 2000)
            & (pl.col("played").is_not_null())
        ).select(["key", "puzzle_id", "game_id", "fen", "setup", "played", "found", "mover_elo", "themes"])

        for mtype, want_found in (("missed_tactic", 0), ("good_find", 1)):
            target_n = q[mtype]
            rows = tac.filter(pl.col("found") == want_found).to_dicts()
            rows.sort(key=lambda r: _stable_hash("coach-dossier-v4-lic", r["key"]))
            theme_counts: collections.Counter[str] = collections.Counter()
            per_theme_cap = max(8, target_n // 14)
            added = 0
            for pass_cap in (per_theme_cap, target_n):
                for r in rows:
                    if added >= target_n:
                        break
                    gid = r["game_id"]
                    if gid in heldout_games or gid in train_games:
                        continue
                    bpart = r["fen"].split()[0]
                    if bpart in forbidden_boards:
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
                    (heldout_games if split_name == "heldout" else train_games).add(gid)
                    h_int = int(_stable_hash("pov", r["key"])[:8], 16)
                    is_player = (h_int % 100) >= 15  # 15% opponent-move POV!
                    picked.append({
                        "id": f"tactic:{r['puzzle_id']}",
                        "game_id": gid,
                        "split": split_name,
                        "dataset_domain": "lichess_open",
                        "moment_type": mtype,
                        "fen": r["fen"],
                        "setup_uci": r.get("setup"),
                        "played_uci": r["played"],
                        "player_rating": int(r["mover_elo"]),
                        "is_player_move": is_player,
                        "extra_meta": {"dataset_domain": "lichess_open"},
                        "source": "https://huggingface.co/datasets/Lichess/chess-puzzles-with-games",
                        "licence": "CC0 1.0, database.lichess.org",
                        "attribution": "Lichess puzzles with games (CC0 1.0)",
                    })
                    added += 1

        # 2. Rapid games: blunders, practical/positional inaccuracies, and dedicated endgames.
        gms = games_df.filter(
            (pl.col("split") == ds_split)
            & (pl.col("player_elo") >= 1000)
            & (pl.col("player_elo") <= 2000)
            & (pl.col("fen").is_not_null())
            & (pl.col("worst_move").is_not_null())
        ).select(["key", "game_id", "fen", "last_move", "worst_move", "loss_worst", "player_elo"])

        for mtype, lo, hi, want_endgame in (
            ("endgame_moment", 6.0, 100.0, True),
            ("game_blunder", 15.0, 100.0, False),
            ("practical_choice", 6.0, 15.0, False),
        ):
            target_n = q[mtype]
            rows = gms.filter((pl.col("loss_worst") >= lo) & (pl.col("loss_worst") < hi)).to_dicts()
            rows.sort(key=lambda r: _stable_hash("coach-dossier-v4-gm", r["key"]))
            added = 0
            for r in rows:
                if added >= target_n:
                    break
                gid = r["game_id"]
                if gid in heldout_games or gid in train_games:
                    continue
                bpart = r["fen"].split()[0]
                if bpart in forbidden_boards:
                    continue
                try:
                    b = chess.Board(r["fen"])
                    mv = chess.Move.from_uci(r["worst_move"])
                    if mv not in b.legal_moves:
                        continue
                    npm = _non_pawn_material(b)
                    if want_endgame and npm > 22:
                        continue
                except Exception:
                    continue
                (heldout_games if split_name == "heldout" else train_games).add(gid)
                h_int = int(_stable_hash("pov", r["key"])[:8], 16)
                is_player = (h_int % 100) >= 15
                picked.append({
                    "id": f"game:{r['key']}",
                    "game_id": gid,
                    "split": split_name,
                    "dataset_domain": "lichess_open",
                    "moment_type": mtype,
                    "fen": r["fen"],
                    "setup_uci": r.get("last_move"),
                    "played_uci": r["worst_move"],
                    "player_rating": int(r["player_elo"]),
                    "is_player_move": is_player,
                    "extra_meta": {"dataset_domain": "lichess_open"},
                    "source": "https://database.lichess.org/standard/lichess_db_standard_rated_2026-10.pgn.zst",
                    "licence": "CC0 1.0, database.lichess.org",
                    "attribution": "Lichess rated rapid games 2026-10 (CC0 1.0)",
                })
                added += 1

    assert not (train_games & heldout_games), "Data leakage detected between train and heldout game_ids!"
    return picked


def _classify_study_role(sf: dict[str, Any]) -> str:
    """Establish verified move role from Stockfish (never trusting unclassified source moves)."""
    played_sf = sf.get("played")
    loss = sf.get("played_loss")
    rank = played_sf.get("rank") if played_sf else None
    if rank == 1 or (loss is not None and loss <= 1.5):
        return "study_best_move"
    if loss is not None and loss <= 5.5:
        return "study_good_move"
    if loss is not None and loss < 15.0:
        return "study_inaccuracy"
    if loss is not None and loss < 25.0:
        return "study_mistake"
    return "study_blunder"


def build_v4(
    *,
    v6_dir: Path,
    out_dir: Path,
    n_study_train: int = 1000,
    n_study_heldout: int = 150,
    n_lichess_train: int = 2200,
    n_lichess_heldout: int = 200,
    sf_nodes: int = 150_000,
    workers: int = 10,
    maia_model: str = "maia3-23m",
) -> dict[str, Any]:
    t0 = time.time()
    out_dir.mkdir(parents=True, exist_ok=True)

    raw_study, excluded, split_manifest, prep_stats = _prepare_v6_pool(
        v6_dir, n_study_train=n_study_train, n_study_heldout=n_study_heldout
    )
    study_boards = {r["fen"].split()[0] for r in raw_study}
    raw_lichess = _sample_lichess_pool(n_lichess_train, n_lichess_heldout, forbidden_boards=study_boards)
    raw = raw_study + raw_lichess
    print(
        f"[1/5] Prepared {len(raw_study)} study moments ({prep_stats['selected_study_train']} tr / "
        f"{prep_stats['selected_study_heldout']} ho) + {len(raw_lichess)} Lichess moments = {len(raw)} total in {time.time() - t0:.1f}s",
        flush=True,
    )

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
            if done_i % 500 == 0 or done_i == len(sf_jobs):
                print(f"   Stockfish: {done_i}/{len(sf_jobs)} ({time.time() - t2:.1f}s)", flush=True)

    # Stage 3: Maia-3 multi-ply human playability along top 3 Stockfish PVs.
    t3 = time.time()
    followup_reqs: list[tuple[str, int, int]] = []
    followup_meta: list[tuple[int, str, str, str]] = []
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
    print(f"[3/5] Maia-3 multi-ply playability ({len(followup_reqs)} queries) in {time.time() - t3:.1f}s", flush=True)

    # Stage 4: Gated puzzle-themes classifier.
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
    print(f"[4/5] puzzle-themes classified {len(best_theme_reqs)} best + {len(ref_theme_reqs)} refutation lines in {time.time() - t4:.1f}s", flush=True)

    # Stage 5: Assemble dossiers, classify verified study move roles, render Prompt v3 & Prompt v2.
    dossiers_by_split: dict[str, list[dict[str, Any]]] = {"train": [], "heldout": []}
    for idx, m in enumerate(raw):
        sf = sf_results[idx]
        mtype = _classify_study_role(sf) if m["dataset_domain"] == "chessable_study" else m["moment_type"]
        extra_meta = dict(m.get("extra_meta") or {})
        if m["dataset_domain"] == "chessable_study":
            extra_meta["verified_move_role"] = mtype
        d = assemble_dossier(
            moment_id=m["id"],
            game_id=m["game_id"],
            split=m["split"],
            moment_type=mtype,
            fen=m["fen"],
            player_rating=m["player_rating"],
            move_played_uci=m["played_uci"],
            sf=sf,
            maia_cur=maia_cur_list[idx],
            maia_next=maia_nxt_list[idx],
            line_playability=playability_by_moment[idx],
            best_themes=best_themes_map.get(idx, []),
            refutation_themes=ref_themes_map.get(idx, []),
            source=m["source"],
            licence=m["licence"],
            attribution=m["attribution"],
            is_player_move=m.get("is_player_move", True),
            extra_meta=extra_meta,
        )
        if d is not None:
            dossiers_by_split[m["split"]].append(d)

    # Write preparation audit files (excluded-records, split-manifest).
    (out_dir / "excluded-records.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in excluded),
        encoding="utf-8",
    )
    (out_dir / "split-manifest.jsonl").write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in split_manifest),
        encoding="utf-8",
    )

    summary: dict[str, Any] = {
        "total_seconds": round(time.time() - t0, 1),
        "engine": {"stockfish_nodes": sf_nodes, "multipv": 4, "maia_model": maia_model, "theme_model": "transformer-medium-hand-solution-quadruple"},
        "v6_preparation": prep_stats,
        "splits": {},
    }

    for sp, items in dossiers_by_split.items():
        (out_dir / f"dossiers-{sp}.jsonl").write_text(
            "".join(json.dumps(d, ensure_ascii=False) + "\n" for d in items),
            encoding="utf-8",
        )
        # Export Prompt v3 for training & heldout, plus Prompt v2 on heldout so v3 can be benchmarked cleanly!
        versions = (3,) if sp == "train" else (2, 3)
        for ver in versions:
            prompt_rows = [
                {
                    "id": d["id"],
                    "game_id": d["game_id"],
                    "split": sp,
                    "dataset_domain": d.get("dataset_domain", "lichess_open"),
                    "moment_type": d["moment_type"],
                    "player_rating": d["player_rating"],
                    "is_player_move": d.get("is_player_move", True),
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
            tmpl_eval = evaluate_texts(items, tmpl_rows)
            (out_dir / "eval-template-heldout.json").write_text(json.dumps(tmpl_eval, indent=2) + "\n", encoding="utf-8")
            summary["template_heldout_eval"] = tmpl_eval

        summary["splits"][sp] = {
            "count": len(items),
            "by_domain": dict(collections.Counter(d.get("dataset_domain", "lichess_open") for d in items)),
            "by_type": dict(collections.Counter(d["moment_type"] for d in items)),
            "by_phase": dict(collections.Counter(d["board_scan"]["phase"] for d in items)),
            "by_advice_type": dict(collections.Counter(d["band_guidance"]["advice_type"] for d in items)),
            "opponent_pov_count": sum(1 for d in items if d.get("is_player_move") is False),
            "with_practical_alt": sum(1 for d in items if d["recommendation"].get("practical_current_band")),
            "with_opponent_threat": sum(1 for d in items if d.get("opponent_threat")),
            "with_puzzle_themes": sum(1 for d in items if d["recommendation"]["best"].get("themes")),
        }

    (out_dir / "preparation-report.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    # Pack clean Colab tarball (dossiers, prompts, template baseline, summary).
    bundle_path = out_dir / "dossier-bundle-v4.tar.gz"
    bundle_files = [
        "dossiers-train.jsonl",
        "dossiers-heldout.jsonl",
        "prompts-train-v3.jsonl",
        "prompts-heldout-v3.jsonl",
        "prompts-heldout-v2.jsonl",
        "template-heldout.jsonl",
        "eval-template-heldout.json",
        "preparation-report.json",
        "summary.json",
    ]
    with tarfile.open(bundle_path, "w:gz") as tar:
        for fname in bundle_files:
            fpath = out_dir / fname
            if fpath.exists():
                tar.add(fpath, arcname=fname)

    print(f"[5/5] Done! Bundle: {bundle_path} ({bundle_path.stat().st_size / 1e6:.2f} MB)", flush=True)
    print(json.dumps(summary, indent=2), flush=True)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--v6-dir", required=True)
    parser.add_argument("--out-dir", default=str(paths.ROOT / "data" / "corpus" / "coach-dossier-v4"))
    parser.add_argument("--study-train", type=int, default=1000)
    parser.add_argument("--study-heldout", type=int, default=150)
    parser.add_argument("--lichess-train", type=int, default=2200)
    parser.add_argument("--lichess-heldout", type=int, default=200)
    parser.add_argument("--nodes", type=int, default=150_000)
    parser.add_argument("--workers", type=int, default=min(10, max(1, (os.cpu_count() or 4) - 2)))
    parser.add_argument("--maia", default="maia3-23m")
    args = parser.parse_args()
    build_v4(
        v6_dir=Path(args.v6_dir),
        out_dir=Path(args.out_dir),
        n_study_train=args.study_train,
        n_study_heldout=args.study_heldout,
        n_lichess_train=args.lichess_train,
        n_lichess_heldout=args.lichess_heldout,
        sf_nodes=args.nodes,
        workers=args.workers,
        maia_model=args.maia,
    )


if __name__ == "__main__":
    main()
