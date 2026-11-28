"""Specialist model bridges for the multi-step Coaching Dossier pipeline.

Bridges three verified chess models:
1. **Stockfish 18** (`StockfishAnalyzer`): deterministic 1-thread MultiPV=4,
   played-move refutation, flipped-turn opponent threat (prophylaxis), and
   tempting-candidate probing.
2. **Maia-3 23M** (`Maia3Scorer`): batched PyTorch human policy & WDL value
   predictions at both the player's current rating band ``R`` and next band
   ``R + 300``, plus multi-ply PV human-playability scoring.
3. **puzzle-themes** (`ThemeClassifier`): our trained
   ``transformer-medium-hand-solution-quadruple`` (0.9970 AP, 0.991+ real-game AP)
   strictly gated behind an engine-swing detector so quiet moves never misfire.
"""

from __future__ import annotations

import json
import math
import shutil
from collections import deque
from pathlib import Path
from typing import Any

import chess
import chess.engine
import numpy as np
import torch

from chess_coach_models import paths, tasks
from chess_coach_models.data.puzzles import HAND, MARKS, line_marks
from chess_coach_models.encode.board import encode_positions
from chess_coach_models.encode.hand import line_features, position_features
from chess_coach_models.encode.solution import replay_pair
from chess_coach_models.evals.calibration import apply_platt
from chess_coach_models.nets.model import build_net
from chess_coach_models.winprob import win_percent

# Themes that the puzzle-themes model tends to fire on non-tactical lines; keep only genuine tactical motifs.
SAFE_TACTICAL_THEMES = {
    "fork",
    "pin",
    "skewer",
    "discoveredAttack",
    "discoveredCheck",
    "doubleCheck",
    "deflection",
    "attraction",
    "interference",
    "intermezzo",
    "clearance",
    "trappedPiece",
    "capturingDefender",
    "sacrifice",
    "xRayAttack",
    "backRankMate",
    "smotheredMate",
    "operaMate",
    "pillsburysMate",
    "epauletteMate",
    "promotion",
    "advancedPawn",
    "kingsideAttack",
    "queensideAttack",
    "exposedKing",
    "attackingF2F7",
    "hangingPiece",
    "zugzwang",
}

THEME_WORDS = {
    "fork": "fork",
    "pin": "pin",
    "skewer": "skewer",
    "discoveredAttack": "discovered attack",
    "discoveredCheck": "discovered check",
    "doubleCheck": "double check",
    "deflection": "deflection",
    "attraction": "attraction",
    "interference": "interference",
    "intermezzo": "intermezzo",
    "clearance": "clearance",
    "trappedPiece": "trapped piece",
    "capturingDefender": "removing the defender",
    "sacrifice": "sacrifice",
    "xRayAttack": "x-ray attack",
    "backRankMate": "back-rank mate",
    "smotheredMate": "smothered mate",
    "operaMate": "opera mate",
    "pillsburysMate": "Pillsbury's mate",
    "epauletteMate": "epaulette mate",
    "promotion": "promotion",
    "advancedPawn": "advanced pawn",
    "kingsideAttack": "kingside attack",
    "queensideAttack": "queenside attack",
    "exposedKing": "exposed king",
    "attackingF2F7": "attack on f2/f7",
    "hangingPiece": "hanging piece",
    "zugzwang": "zugzwang",
}


def _score_of(info: dict[str, Any]) -> dict[str, Any]:
    pov = info["score"].relative
    mate = pov.mate()
    cp = None if mate is not None else pov.score()
    win = (100.0 if mate > 0 else 0.0) if mate is not None else float(win_percent(cp))
    return {"cp": cp, "mate": mate, "win": round(win, 2)}


def flip_turn_fen(fen: str) -> str | None:
    """Return FEN with turn flipped (for opponent free-move threat check), or None if illegal/in check."""
    board = chess.Board(fen)
    if board.is_check():
        return None
    parts = fen.split()
    parts[1] = "b" if parts[1] == "w" else "w"
    parts[3] = "-"
    flipped = " ".join(parts)
    try:
        fb = chess.Board(flipped)
        if not fb.is_valid() or fb.is_check():
            return None
        return flipped
    except ValueError:
        return None


class StockfishAnalyzer:
    """Single-worker deterministic Stockfish 18 analyzer (intended for multiprocessing pools)."""

    def __init__(self, binary: str | None = None, nodes: int = 150_000, multipv: int = 4, pv_plies: int = 8, hash_mb: int = 32):
        self.binary = binary or shutil.which("stockfish") or "/opt/homebrew/bin/stockfish"
        self.nodes = nodes
        self.multipv = multipv
        self.pv_plies = pv_plies
        self.engine = chess.engine.SimpleEngine.popen_uci(self.binary)
        self.engine.configure({"Threads": 1, "Hash": hash_mb})

    def close(self) -> None:
        try:
            self.engine.quit()
        except Exception:
            pass

    def analyse_position(
        self,
        fen: str,
        played_uci: str | None = None,
        extra_ucis: list[str] | None = None,
        check_threat: bool = True,
    ) -> dict[str, Any]:
        board = chess.Board(fen)
        limit = chess.engine.Limit(nodes=self.nodes)
        infos = self.engine.analyse(board, limit, multipv=self.multipv)
        lines: list[dict[str, Any]] = []
        for info in infos:
            pv = info.get("pv") or []
            if not pv:
                continue
            sc = _score_of(info)
            lines.append({
                "move": pv[0].uci(),
                "pv": [m.uci() for m in pv[: self.pv_plies]],
                **sc,
            })
        if not lines:
            return {"lines": []}

        best_win = lines[0]["win"]
        second_win = lines[1]["win"] if len(lines) > 1 else best_win
        forcing_margin = round(best_win - second_win, 2)

        def eval_move(uci: str) -> dict[str, Any] | None:
            for ln in lines:
                if ln["move"] == uci:
                    return {**ln, "rank": lines.index(ln) + 1}
            try:
                mv = chess.Move.from_uci(uci)
                if mv not in board.legal_moves:
                    return None
            except ValueError:
                return None
            info = self.engine.analyse(board, limit, root_moves=[mv])
            pv = list(info.get("pv") or [mv])
            if len(pv) < 2:
                after = board.copy(stack=False)
                after.push(mv)
                if not after.is_game_over():
                    r_info = self.engine.analyse(after, chess.engine.Limit(nodes=max(35_000, self.nodes // 3)))
                    rpv = r_info.get("pv") or []
                    if rpv:
                        pv = [mv, *rpv]
            sc = _score_of(info)
            return {
                "move": mv.uci(),
                "pv": [m.uci() for m in pv[: self.pv_plies]],
                "rank": None,
                **sc,
            }

        played_info = eval_move(played_uci) if played_uci else None
        played_loss = round(best_win - played_info["win"], 2) if played_info else None

        extras: list[dict[str, Any]] = []
        seen = {ln["move"] for ln in lines}
        if played_uci:
            seen.add(played_uci)
        for u in extra_ucis or []:
            if u in seen:
                continue
            seen.add(u)
            ev = eval_move(u)
            if ev is not None:
                ev["loss"] = round(best_win - ev["win"], 2)
                extras.append(ev)

        threat_info = None
        if check_threat:
            flipped = flip_turn_fen(fen)
            if flipped:
                fb = chess.Board(flipped)
                t_info = self.engine.analyse(fb, chess.engine.Limit(nodes=max(40_000, self.nodes // 3)))
                tpv = t_info.get("pv") or []
                if tpv:
                    tsc = _score_of(t_info)
                    # Opponent threat matters if it mates or swings win% by >= 15 points relative to best_win.
                    opp_win_normal = 100.0 - best_win
                    threat_swing = round(tsc["win"] - opp_win_normal, 2)
                    if tsc["mate"] is not None and tsc["mate"] > 0 or threat_swing >= 15.0:
                        threat_info = {
                            "fen": flipped,
                            "move": tpv[0].uci(),
                            "pv": [m.uci() for m in tpv[:6]],
                            "swing": threat_swing,
                            **tsc,
                        }

        return {
            "lines": lines,
            "best_win": best_win,
            "forcing_margin": forcing_margin,
            "played": played_info,
            "played_loss": played_loss,
            "extras": extras,
            "threat": threat_info,
        }


class Maia3Scorer:
    """Batched PyTorch Maia-3 (23M / 5M) scorer with SelfElo/OppoElo conditioning."""

    def __init__(self, model_name: str = "maia3-23m", device: str | None = None):
        from maia3.model_registry import resolve_checkpoint_path
        from maia3.uci import load_model, parse_args
        from maia3.utils import get_all_possible_moves

        if device is None:
            device = "cuda" if torch.cuda.is_available() else ("mps" if torch.backends.mps.is_available() else "cpu")
        self.device = device
        self.model_name = model_name
        cfg = parse_args(["--model", model_name, "--device", device, "--no-use-amp"])
        cfg.checkpoint_path = resolve_checkpoint_path(cfg.model_spec, local_files_only=False)
        self.cfg = cfg
        self.model = load_model(cfg)
        self.all_moves = get_all_possible_moves()
        self.move_dict = {m: i for i, m in enumerate(self.all_moves)}

    @torch.no_grad()
    def score_batch(
        self,
        items: list[tuple[str, int, int]],
        *,
        batch_size: int = 128,
        top_k: int = 5,
    ) -> list[dict[str, Any]]:
        """Score ``[(fen, self_elo, oppo_elo), ...]`` returning top-k move probs, full legal policy dict, and WDL win%."""
        from maia3.dataset import get_historical_tokens, get_legal_moves_mask, tokenize_board
        from maia3.utils import mirror_move

        results: list[dict[str, Any]] = []
        for start in range(0, len(items), batch_size):
            chunk = items[start : start + batch_size]
            boards = [chess.Board(fen) for fen, _, _ in chunk]
            toks = torch.stack([
                get_historical_tokens(deque([tokenize_board(b)], maxlen=self.cfg.history), self.cfg, 0.0, 0.0, 0.0, 0.0)
                for b in boards
            ]).to(self.device)
            masks = torch.stack([get_legal_moves_mask(b, self.move_dict) for b in boards]).to(self.device)
            self_elos = torch.tensor([se for _, se, _ in chunk], dtype=torch.long, device=self.device)
            oppo_elos = torch.tensor([oe for _, _, oe in chunk], dtype=torch.long, device=self.device)

            logits_move, logits_val, _ = self.model(toks, self_elos, oppo_elos)
            logits_move = logits_move.float().masked_fill(~masks, float("-inf"))
            probs = torch.softmax(logits_move, dim=-1).cpu()
            wdl = torch.softmax(logits_val.float(), dim=-1).cpu()  # [loss, draw, win]

            for i, board in enumerate(boards):
                row_p = probs[i]
                is_black = board.turn == chess.BLACK
                policy: dict[str, float] = {}
                for mv in board.legal_moves:
                    key = mirror_move(mv.uci()) if is_black else mv.uci()
                    idx = self.move_dict.get(key)
                    if idx is not None:
                        policy[mv.uci()] = float(row_p[idx].item())
                ranked = sorted(policy.items(), key=lambda kv: -kv[1])[:top_k]
                loss_p, draw_p, win_p = wdl[i].tolist()
                expected_score = round((win_p + 0.5 * draw_p) * 100.0, 2)
                results.append({
                    "top": [{"uci": u, "san": board.san(chess.Move.from_uci(u)), "prob": round(p, 4)} for u, p in ranked],
                    "policy": policy,
                    "human_score_pct": expected_score,
                })
        return results

    def classify_playability(self, move_probs_cur: list[float], move_probs_next: list[float]) -> str:
        """Classify a PV's human playability from Maia-3 probabilities on the mover's own moves."""
        if not move_probs_cur:
            return "unknown"
        p_cur = math.prod(max(p, 1e-4) for p in move_probs_cur) ** (1.0 / len(move_probs_cur))
        p_next = math.prod(max(p, 1e-4) for p in move_probs_next) ** (1.0 / len(move_probs_next))
        if p_cur >= 0.20:
            return "intuitive"
        if p_cur >= 0.08:
            return "findable"
        if p_next >= 0.08 or (p_next >= 0.05 and p_next >= 1.5 * p_cur):
            return "next_band_stretch"
        return "computer_only"


class ThemeClassifier:
    """Gated wrapper around our trained puzzle-themes model (transformer-medium-hand-solution-quadruple)."""

    def __init__(self, run_name: str = "transformer-medium-hand-solution-quadruple", device: str | None = None):
        if device is None:
            device = "cuda" if torch.cuda.is_available() else ("mps" if torch.backends.mps.is_available() else "cpu")
        self.device = device
        self.task = tasks.get("puzzle-themes")
        self.candidates = self.task.candidates
        rec_path = paths.results("puzzle-themes") / f"{run_name}.json"
        self.record = json.loads(rec_path.read_text(encoding="utf-8"))
        run_dir = paths.predictions("puzzle-themes", run_name).parent
        saved = torch.load(run_dir / "model.pt", map_location="cpu", weights_only=False)
        self.saved = saved
        extra_boards = 2 if saved["learner"].get("solution_boards") else 0
        self.extra_boards = extra_boards
        self.model = build_net(
            saved["learner"],
            marks=len(saved["marks"]),
            context=len(saved["context"]),
            outputs=len(self.candidates),
            extra_boards=extra_boards,
        )
        self.model.load_state_dict(saved["state"])
        self.model.to(device).eval()
        self.ctx_names = saved["context"]
        self.ctx_mean = np.asarray(saved["context_mean"], dtype=np.float32)
        self.ctx_spread = np.asarray(saved["context_spread"], dtype=np.float32)
        self.mark_channels = torch.tensor([MARKS.index(m) for m in saved["marks"]], dtype=torch.long)

    def _calibrate(self, raw_p: np.ndarray) -> np.ndarray:
        cal = self.record.get("calibration")
        if not cal:
            return raw_p
        if cal.get("kind") == "per_candidate":
            out = np.empty_like(raw_p, dtype=np.float64)
            per = cal["candidates"]
            for col, name in enumerate(self.candidates):
                cfg = per.get(name, {"platt_slope": 1.0, "platt_intercept": 0.0})
                out[:, col] = apply_platt(raw_p[:, col], cfg["platt_slope"], cfg["platt_intercept"])
            return out
        return apply_platt(raw_p, cal["platt_slope"], cal["platt_intercept"])

    @torch.no_grad()
    def predict_lines(
        self,
        items: list[tuple[str, str | None, list[str]]],
        *,
        threshold: float = 0.70,
        batch_size: int = 128,
    ) -> list[list[dict[str, Any]]]:
        """Classify tactical themes for ``[(fen, setup_uci_or_None, pv_ucis), ...]``.

        Call ONLY on lines that have already passed the tactical-swing gate!
        """
        if not items:
            return []
        fens, sq_marks, hand_rows, lines_str = [], [], [], []
        valid_idx: list[int] = []
        for idx, (fen, setup_uci, pv_ucis) in enumerate(items):
            if not pv_ucis:
                continue
            try:
                board = chess.Board(fen)
                moves = []
                b2 = board.copy(stack=False)
                for u in pv_ucis[:6]:
                    mv = chess.Move.from_uci(u)
                    if mv not in b2.legal_moves:
                        break
                    moves.append(mv)
                    b2.push(mv)
                if not moves:
                    continue
                used_ucis = [m.uci() for m in moves]
                setup = setup_uci or "a1a1"
                is_white = board.turn == chess.WHITE
                sq_marks.append(line_marks(setup, used_ucis, is_white))
                feat = {**position_features(board), **line_features(board, moves, setup_capture=False)}
                hand_rows.append(feat)
                fens.append(fen)
                lines_str.append(" ".join(used_ucis))
                valid_idx.append(idx)
            except Exception:
                continue

        out: list[list[dict[str, Any]]] = [[] for _ in items]
        if not valid_idx:
            return out

        tokens_arr, marks_arr, rights_arr = encode_positions(fens, sq_marks)
        if self.extra_boards:
            sol_arr = np.empty((len(fens), 2, 64), dtype=np.uint8)
            for row_i, (fen_i, line_i) in enumerate(zip(fens, lines_str, strict=True)):
                after1, end_b = replay_pair(fen_i, line_i)
                sol_arr[row_i, 0] = np.frombuffer(after1, dtype=np.uint8)
                sol_arr[row_i, 1] = np.frombuffer(end_b, dtype=np.uint8)
            tok_all = np.concatenate([tokens_arr[:, None, :], sol_arr], axis=1)
        else:
            tok_all = tokens_arr

        # Assemble context vector in exact saved["context"] order.
        castle_map = {
            "castle_own_king": rights_arr[:, 0],
            "castle_own_queen": rights_arr[:, 1],
            "castle_opp_king": rights_arr[:, 2],
            "castle_opp_queen": rights_arr[:, 3],
        }
        ctx_mat = np.zeros((len(valid_idx), len(self.ctx_names)), dtype=np.float32)
        for col, name in enumerate(self.ctx_names):
            if name in castle_map:
                ctx_mat[:, col] = castle_map[name]
            else:
                ctx_mat[:, col] = [float(r[name]) for r in hand_rows]
        ctx_mat = (ctx_mat - self.ctx_mean) / self.ctx_spread

        raw_preds = np.empty((len(valid_idx), len(self.candidates)), dtype=np.float64)
        shifts = self.mark_channels
        for start in range(0, len(valid_idx), batch_size):
            end = min(len(valid_idx), start + batch_size)
            t_tok = torch.from_numpy(tok_all[start:end]).long().to(self.device)
            t_mrk = (((torch.from_numpy(marks_arr[start:end].astype(np.int16)).long()[..., None] >> shifts) & 1).float()).to(self.device)
            t_ctx = torch.from_numpy(ctx_mat[start:end]).to(self.device)
            logits = self.model(t_tok, t_mrk, t_ctx)
            raw_preds[start:end] = torch.sigmoid(logits).cpu().numpy()

        cal_preds = self._calibrate(raw_preds)
        for row_i, orig_i in enumerate(valid_idx):
            is_white = fens[row_i].split()[1] == "w"
            hits = []
            for col, tag in enumerate(self.candidates):
                prob = float(cal_preds[row_i, col])
                if tag in SAFE_TACTICAL_THEMES and prob >= threshold:
                    word = ("attack on f7" if is_white else "attack on f2") if tag == "attackingF2F7" else THEME_WORDS[tag]
                    hits.append({"tag": tag, "word": word, "prob": round(prob, 3)})
            hits.sort(key=lambda x: -x["prob"])
            out[orig_i] = hits[:3]
        return out
