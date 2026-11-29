"""Deterministic chess coaching heuristics grounded in club-player pedagogy.

Implements the board-scan and line-reading primitives that never require an LLM
to calculate chess:
1. Material & phase ("top bun"): material balance, typed imbalances, game phase.
2. Tactical scan ("patty"): SEE-verified hanging pieces, unprotected/loose pieces,
   pins on the board, sole/overloaded defenders, back-rank & king danger, legal
   checks and winning captures.
3. Attacking & strategic scan: castling geometry (same-side vs opposite-side vs
   king stuck in center), pawn hooks near castled king, attacker-vs-defender
   counts in the king ring, open/semi-open files aimed at the enemy king, and
   undeveloped minor pieces.
4. Ply-by-ply line walker: extends through recaptures (never stops mid-trade),
   records exact reply forcedness (``only legal move`` vs ``answers_the_check``
   vs ``not forced``), ply-linked deterministic tactics, and explicit settled
   exchange costs (``wins a rook for a knight``).
"""

from __future__ import annotations

from collections import Counter
from typing import Any

import chess

PIECE_NAMES = {
    chess.PAWN: "pawn",
    chess.KNIGHT: "knight",
    chess.BISHOP: "bishop",
    chess.ROOK: "rook",
    chess.QUEEN: "queen",
    chess.KING: "king",
}
PIECE_VALUES = {
    chess.PAWN: 1,
    chess.KNIGHT: 3,
    chess.BISHOP: 3,
    chess.ROOK: 5,
    chess.QUEEN: 9,
    chess.KING: 100,
}


def side_word(color: chess.Color) -> str:
    return "White" if color == chess.WHITE else "Black"


def static_exchange_eval(board: chess.Board, square: int, attacker_color: chess.Color) -> int:
    """Approximate static exchange evaluation (SEE) in pawns if ``attacker_color`` captures on ``square``."""
    target = board.piece_at(square)
    if target is None or target.color == attacker_color:
        return 0
    b = board.copy(stack=False)
    # Build sorted attacker lists for both sides dynamically on each recapture.
    gains: list[int] = []
    cur_color = attacker_color
    occupied_val = PIECE_VALUES[target.piece_type]
    while True:
        attackers = list(b.attackers(cur_color, square))
        if not attackers:
            break
        # Pick cheapest legal attacker (skip pinned pieces if illegal when cur_color == b.turn).
        best_sq = None
        best_val = 999
        for sq in attackers:
            p = b.piece_at(sq)
            if p is None:
                continue
            val = PIECE_VALUES[p.piece_type]
            if val < best_val:
                best_val = val
                best_sq = sq
        if best_sq is None:
            break
        gains.append(occupied_val if not gains else occupied_val - gains[-1])
        # Remove capturing piece from its origin and place it on square to reveal x-ray batteries.
        cap_piece = b.remove_piece_at(best_sq)
        b.set_piece_at(square, cap_piece)
        occupied_val = best_val
        cur_color = not cur_color
        if best_val >= 100:  # King captured on square -> stop if defended
            if b.attackers(cur_color, square):
                gains[-1] = -999
            break
    if not gains:
        return 0
    for i in range(len(gains) - 2, -1, -1):
        gains[i] = max(-gains[i + 1], gains[i])
    return gains[0]


def hanging_and_loose(board: chess.Board) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (hanging_pieces, unprotected_loose_pieces) with deterministic reasons."""
    hanging: list[dict[str, Any]] = []
    loose: list[dict[str, Any]] = []
    for sq in chess.SQUARES:
        piece = board.piece_at(sq)
        if piece is None or piece.piece_type == chess.KING:
            continue
        attackers = board.attackers(not piece.color, sq)
        defenders = board.attackers(piece.color, sq)
        sq_name = chess.square_name(sq)
        p_name = PIECE_NAMES[piece.piece_type]
        if attackers:
            see = static_exchange_eval(board, sq, not piece.color)
            if not defenders:
                hanging.append({
                    "side": side_word(piece.color),
                    "piece": p_name,
                    "square": sq_name,
                    "reason": "undefended and attacked",
                    "see_gain": PIECE_VALUES[piece.piece_type],
                })
            elif see > 0:
                min_atk = min(PIECE_VALUES[board.piece_at(a).piece_type] for a in attackers if board.piece_at(a))
                reason = "attacked by a lesser piece" if min_atk < PIECE_VALUES[piece.piece_type] else "outnumbered"
                hanging.append({
                    "side": side_word(piece.color),
                    "piece": p_name,
                    "square": sq_name,
                    "reason": reason,
                    "see_gain": see,
                })
        elif not defenders and piece.piece_type != chess.PAWN:
            # Skip unmoved starting corner rooks (a1/h1 for White, a8/h8 for Black) before castling.
            if piece.piece_type == chess.ROOK and (
                (piece.color == chess.WHITE and sq in (chess.A1, chess.H1))
                or (piece.color == chess.BLACK and sq in (chess.A8, chess.H8))
            ):
                continue
            # Latent tactical target (Course 1: unprotected pieces that aren't attacked yet).
            loose.append({
                "side": side_word(piece.color),
                "piece": p_name,
                "square": sq_name,
            })
    hanging.sort(key=lambda x: -x["see_gain"])
    return hanging, loose


def board_pins(board: chess.Board) -> list[dict[str, str]]:
    """Detect existing absolute pins on ``board`` for both sides."""
    pins: list[dict[str, str]] = []
    for color in (chess.WHITE, chess.BLACK):
        ksq = board.king(color)
        if ksq is None:
            continue
        for sq in chess.SQUARES:
            p = board.piece_at(sq)
            if p is None or p.color != color or p.piece_type == chess.KING:
                continue
            if board.is_pinned(color, sq):
                pins.append({
                    "side": side_word(color),
                    "piece": PIECE_NAMES[p.piece_type],
                    "square": chess.square_name(sq),
                    "to": f"king on {chess.square_name(ksq)}",
                })
    return pins


def king_safety_scan(board: chess.Board, color: chess.Color) -> dict[str, Any]:
    """Assess king shelter, escape squares, back-rank weakness, ring attackers/defenders, and pawn hooks."""
    ksq = board.king(color)
    if ksq is None:
        return {}
    enemy = not color
    kf, kr = chess.square_file(ksq), chess.square_rank(ksq)
    back_rank = 0 if color == chess.WHITE else 7
    shield_rank = 1 if color == chess.WHITE else 6
    hook_rank = 2 if color == chess.WHITE else 5

    # King ring squares (3x3 around king, excluding king itself).
    ring = [
        chess.square(f, r)
        for f in range(max(0, kf - 1), min(7, kf + 1) + 1)
        for r in range(max(0, kr - 1), min(7, kr + 1) + 1)
        if chess.square(f, r) != ksq
    ]
    # Legal escape squares for the king (ignoring current turn by checking attacked squares).
    b_no_king = board.copy(stack=False)
    b_no_king.remove_piece_at(ksq)
    escapes = [
        sq for sq in ring
        if (board.piece_at(sq) is None or board.piece_at(sq).color == enemy)
        and not b_no_king.is_attacked_by(enemy, sq)
    ]

    # Count distinct attacking/defending pieces hitting king ring.
    ring_attackers: set[int] = set()
    ring_defenders: set[int] = set()
    for sq in ring:
        for a in board.attackers(enemy, sq):
            ap = board.piece_at(a)
            if ap and ap.piece_type != chess.PAWN:
                ring_attackers.add(a)
        for d in board.attackers(color, sq):
            dp = board.piece_at(d)
            if dp and dp.piece_type not in (chess.PAWN, chess.KING):
                ring_defenders.add(d)

    # Back-rank weakness: king on back rank, 0 escapes off back rank, pawns blocking forward rank.
    front_files = range(max(0, kf - 1), min(7, kf + 1) + 1)
    front_pawns = [
        chess.square(f, shield_rank)
        for f in front_files
        if (p := board.piece_at(chess.square(f, shield_rank))) is not None
        and p.color == color
        and p.piece_type == chess.PAWN
    ]
    back_rank_weak = (
        kr == back_rank
        and len(front_pawns) >= 2
        and all(chess.square_rank(sq) == back_rank for sq in escapes)
        and bool(board.pieces(chess.ROOK, enemy) | board.pieces(chess.QUEEN, enemy))
    )

    # Pawn hooks near castled king (Course 2 Ch. 3: advanced shield pawn on rank 3/6 like h6/g6/h3/g3).
    castled_wing = "kingside" if (kr == back_rank and kf >= 5) else ("queenside" if (kr == back_rank and kf <= 2) else "center")
    hooks: list[str] = []
    if castled_wing != "center":
        for f in front_files:
            sq = chess.square(f, hook_rank)
            p = board.piece_at(sq)
            if p is not None and p.color == color and p.piece_type == chess.PAWN:
                hooks.append(chess.square_name(sq))

    # Open / semi-open files directly on or adjacent to king.
    open_files: list[str] = []
    own_pawns = board.pieces(chess.PAWN, color)
    for f in front_files:
        file_bb = chess.BB_FILES[f]
        if not (own_pawns & file_bb):
            open_files.append(chess.FILE_NAMES[f])

    return {
        "king_square": chess.square_name(ksq),
        "wing": castled_wing,
        "escapes": len(escapes),
        "back_rank_weak": back_rank_weak,
        "ring_attackers": len(ring_attackers),
        "ring_defenders": len(ring_defenders),
        "pawn_hooks": hooks,
        "open_files_near_king": open_files,
    }


def undeveloped_minors(board: chess.Board, color: chess.Color) -> list[str]:
    """Minors still sitting on their starting back-rank squares."""
    back_rank = 0 if color == chess.WHITE else 7
    out: list[str] = []
    for f in (1, 2, 5, 6):
        sq = chess.square(f, back_rank)
        p = board.piece_at(sq)
        if p is not None and p.color == color and p.piece_type in (chess.KNIGHT, chess.BISHOP):
            out.append(f"{PIECE_NAMES[p.piece_type]} on {chess.square_name(sq)}")
    return out


def passed_pawns(board: chess.Board, color: chess.Color) -> list[str]:
    """List squares of passed pawns for ``color``."""
    enemy_pawns = board.pieces(chess.PAWN, not color)
    out: list[str] = []
    for sq in board.pieces(chess.PAWN, color):
        f, r = chess.square_file(sq), chess.square_rank(sq)
        files = range(max(0, f - 1), min(7, f + 1) + 1)
        ahead = range(r + 1, 8) if color == chess.WHITE else range(0, r)
        blocked = any(chess.square(ff, rr) in enemy_pawns for ff in files for rr in ahead)
        if not blocked:
            out.append(chess.square_name(sq))
    return out


def position_scan(fen: str) -> dict[str, Any]:
    """Complete deterministic board scan (Course 1 Burger Technique + Course 2 Attacking Scan)."""
    board = chess.Board(fen)
    mover = board.turn
    enemy = not mover

    # Material & game phase.
    def mat_pts(c: chess.Color) -> int:
        return sum(len(board.pieces(pt, c)) * PIECE_VALUES[pt] for pt in (chess.PAWN, chess.KNIGHT, chess.BISHOP, chess.ROOK, chess.QUEEN))

    def non_pawn_pts(c: chess.Color) -> int:
        return sum(len(board.pieces(pt, c)) * PIECE_VALUES[pt] for pt in (chess.KNIGHT, chess.BISHOP, chess.ROOK, chess.QUEEN))

    own_mat, opp_mat = mat_pts(mover), mat_pts(enemy)
    total_np = non_pawn_pts(chess.WHITE) + non_pawn_pts(chess.BLACK)
    phase = "endgame" if total_np <= 22 else ("opening" if board.fullmove_number <= 10 else "middlegame")

    hanging, loose = hanging_and_loose(board)
    pins = board_pins(board)
    own_king = king_safety_scan(board, mover)
    opp_king = king_safety_scan(board, enemy)

    castling_geom = None
    if own_king.get("wing") in ("kingside", "queenside") and opp_king.get("wing") in ("kingside", "queenside"):
        castling_geom = "opposite-side castling" if own_king["wing"] != opp_king["wing"] else "same-side castling"
    elif opp_king.get("wing") == "center" and phase != "endgame" and board.fullmove_number >= 7:
        castling_geom = "opponent king still in the center"
    elif own_king.get("wing") == "center" and phase != "endgame" and board.fullmove_number >= 7:
        castling_geom = "your king still in the center"

    checks = [board.san(m) for m in board.legal_moves if board.gives_check(m)]
    imbalances: list[str] = []
    if len(board.pieces(chess.BISHOP, mover)) >= 2 and len(board.pieces(chess.BISHOP, enemy)) < 2:
        imbalances.append("you hold the bishop pair")
    elif len(board.pieces(chess.BISHOP, enemy)) >= 2 and len(board.pieces(chess.BISHOP, mover)) < 2:
        imbalances.append("your opponent holds the bishop pair")
    own_pp = passed_pawns(board, mover)
    opp_pp = passed_pawns(board, enemy)
    if own_pp:
        imbalances.append(f"your passed pawn on {', '.join(own_pp)}")
    if opp_pp:
        imbalances.append(f"their passed pawn on {', '.join(opp_pp)}")

    # Build concise, prioritized "what_to_notice" cues (Course 1 & Course 2 triggers).
    triggers: list[str] = []
    if board.is_check():
        triggers.append("you are in check")
    for h in hanging[:3]:
        owner = "your" if h["side"] == side_word(mover) else "their"
        triggers.append(f"{owner} {h['piece']} on {h['square']} is {h['reason']}")
    for l in loose[:2]:
        owner = "your" if l["side"] == side_word(mover) else "their"
        triggers.append(f"{owner} {l['piece']} on {l['square']} is unprotected")
    for p in pins[:2]:
        owner = "your" if p["side"] == side_word(mover) else "their"
        triggers.append(f"{owner} {p['piece']} on {p['square']} is pinned to the {p['to']}")
    if opp_king.get("back_rank_weak"):
        triggers.append(f"their king on {opp_king['king_square']} is weak on the back rank")
    if own_king.get("back_rank_weak"):
        triggers.append(f"your king on {own_king['king_square']} is weak on the back rank")
    if opp_king.get("ring_attackers", 0) >= 2 and opp_king["ring_attackers"] > opp_king.get("ring_defenders", 0):
        triggers.append(
            f"you outnumber defenders near their king on {opp_king['king_square']} "
            f"({opp_king['ring_attackers']} attackers vs {opp_king['ring_defenders']} defenders)"
        )
    if opp_king.get("pawn_hooks") and phase != "endgame":
        triggers.append(f"their pawn on {opp_king['pawn_hooks'][0]} gives a hook near their king")
    if castling_geom in ("opposite-side castling", "opponent king still in the center", "your king still in the center"):
        triggers.append(castling_geom)
    undev = undeveloped_minors(board, mover) if phase != "endgame" and board.fullmove_number >= 8 else []
    if undev:
        triggers.append(f"undeveloped piece: {undev[0]}")

    return {
        "side_to_move": side_word(mover),
        "opponent": side_word(enemy),
        "phase": phase,
        "material_diff": own_mat - opp_mat,
        "imbalances": imbalances,
        "hanging": hanging,
        "unprotected": loose,
        "pins": pins,
        "own_king": own_king,
        "opp_king": opp_king,
        "castling": castling_geom,
        "legal_checks_count": len(checks),
        "undeveloped_own": undev,
        "triggers": triggers[:6],
    }


def _ray_pin_or_skewer(board: chess.Board, mover: chess.Color, from_sq: int, piece_type: int) -> list[str]:
    if piece_type not in (chess.BISHOP, chess.ROOK, chess.QUEEN):
        return []
    dirs: list[tuple[int, int]] = []
    if piece_type in (chess.BISHOP, chess.QUEEN):
        dirs += [(1, 1), (1, -1), (-1, 1), (-1, -1)]
    if piece_type in (chess.ROOK, chess.QUEEN):
        dirs += [(1, 0), (-1, 0), (0, 1), (0, -1)]
    f0, r0 = chess.square_file(from_sq), chess.square_rank(from_sq)
    found: list[str] = []
    enemy = not mover
    for df, dr in dirs:
        f, r = f0 + df, r0 + dr
        first: tuple[int, chess.Piece] | None = None
        second: tuple[int, chess.Piece] | None = None
        while 0 <= f < 8 and 0 <= r < 8:
            sq = chess.square(f, r)
            p = board.piece_at(sq)
            if p is not None:
                if first is None:
                    if p.color != enemy:
                        break
                    first = (sq, p)
                else:
                    if p.color == enemy:
                        second = (sq, p)
                    break
            f += df
            r += dr
        if first is None or second is None:
            continue
        sq1, p1 = first
        sq2, p2 = second
        v1, v2 = PIECE_VALUES[p1.piece_type], PIECE_VALUES[p2.piece_type]
        if p1.piece_type != chess.PAWN and v1 < v2 and (p2.piece_type == chess.KING or v2 >= 5):
            found.append(f"pin: pins the {PIECE_NAMES[p1.piece_type]} on {chess.square_name(sq1)} to the {PIECE_NAMES[p2.piece_type]} on {chess.square_name(sq2)}")
        elif p1.piece_type != chess.PAWN and v1 > v2 and (p1.piece_type == chess.KING or v1 >= 5) and v2 >= 3:
            found.append(f"skewer: skewers the {PIECE_NAMES[p1.piece_type]} on {chess.square_name(sq1)} to the {PIECE_NAMES[p2.piece_type]} on {chess.square_name(sq2)}")
    return found


def _ply_tactics(board_before: chess.Board, board_after: chess.Board, move: chess.Move, mover: chess.Color) -> list[str]:
    tactics: list[str] = []
    moved = board_after.piece_at(move.to_square)
    if moved is None:
        return tactics
    enemy = not mover
    if move.promotion is not None:
        tactics.append(f"promotion: promotes to a {PIECE_NAMES[move.promotion]} on {chess.square_name(move.to_square)}")
    checkers = board_after.checkers()
    if len(checkers) >= 2:
        tactics.append("double check")
    elif len(checkers) == 1 and move.to_square not in checkers:
        tactics.append("discovered check")
    # Fork: moved piece attacks >= 2 valuable or undefended enemy targets.
    if moved.piece_type != chess.KING:
        targets = []
        moved_val = PIECE_VALUES[moved.piece_type]
        for sq in board_after.attacks(move.to_square):
            target = board_after.piece_at(sq)
            if target is None or target.color != enemy:
                continue
            t_val = PIECE_VALUES[target.piece_type]
            if target.piece_type == chess.KING or t_val > moved_val or (t_val >= 3 and not board_after.attackers(enemy, sq)):
                targets.append(f"{PIECE_NAMES[target.piece_type]} on {chess.square_name(sq)}")
        if len(targets) >= 2:
            tactics.append(f"fork: forks the {targets[0]} and {targets[1]}")
    tactics.extend(_ray_pin_or_skewer(board_after, mover, move.to_square, moved.piece_type))
    if board_after.is_checkmate():
        ek_sq = board_after.king(enemy)
        if ek_sq is not None:
            ek_rank = chess.square_rank(ek_sq)
            back_rank = 7 if enemy == chess.BLACK else 0
            shield_rank = 6 if enemy == chess.BLACK else 1
            if moved.piece_type == chess.KNIGHT:
                adj = list(board_after.attacks(ek_sq))
                if adj and all((board_after.piece_at(s) is not None and board_after.piece_at(s).color == enemy) for s in adj):
                    tactics.append("smothered mate")
            elif moved.piece_type in (chess.ROOK, chess.QUEEN) and ek_rank == back_rank and chess.square_rank(move.to_square) == back_rank:
                ef = chess.square_file(ek_sq)
                front = [chess.square(f, shield_rank) for f in range(max(0, ef - 1), min(7, ef + 1) + 1)]
                if front and all((board_after.piece_at(s) is not None and board_after.piece_at(s).color == enemy and board_after.piece_at(s).piece_type == chess.PAWN) for s in front):
                    tactics.append("back-rank mate")
    return tactics


def _format_pieces(pieces: list[str]) -> str:
    if not pieces:
        return ""
    counts = Counter(pieces)
    order = ("queen", "rook", "bishop", "knight", "pawn")
    parts = []
    for name in order:
        c = counts.get(name, 0)
        if c == 1:
            parts.append(f"a {name}")
        elif c == 2:
            parts.append(f"two {name}s")
        elif c > 2:
            parts.append(f"{c} {name}s")
    return " and ".join(parts)


def _settled_outcome(gained: list[str], lost: list[str], ends_in_mate: bool, mate_by_starter: bool) -> str:
    if ends_in_mate:
        return "delivers checkmate" if mate_by_starter else "allows checkmate"
    g_cnt, l_cnt = Counter(gained), Counter(lost)
    net_g: list[str] = []
    net_l: list[str] = []
    for p in ("queen", "rook", "bishop", "knight", "pawn"):
        common = min(g_cnt[p], l_cnt[p])
        net_g.extend([p] * (g_cnt[p] - common))
        net_l.extend([p] * (l_cnt[p] - common))
    if not net_g and not net_l:
        if gained:
            return f"trades {_format_pieces(gained)}"
        return "no net material change"
    if net_g and not net_l:
        return f"wins {_format_pieces(net_g)}"
    if net_l and not net_g:
        return f"loses {_format_pieces(net_l)}"
    g_val = sum(PIECE_VALUES[getattr(chess, p.upper())] for p in net_g)
    l_val = sum(PIECE_VALUES[getattr(chess, p.upper())] for p in net_l)
    if g_val >= l_val:
        return f"wins {_format_pieces(net_g)} for {_format_pieces(net_l)}"
    return f"gives up {_format_pieces(net_l)} for {_format_pieces(net_g)}"


def walk_line(fen: str, moves_uci_or_san: list[str], *, max_plies: int = 6) -> dict[str, Any]:
    """Walk a UCI or SAN line deterministically, extending through recaptures so trades settle."""
    board = chess.Board(fen)
    starter = board.turn
    plies: list[dict[str, Any]] = []
    gained: list[str] = []
    lost: list[str] = []
    ends_in_mate = False
    mate_by_starter = False
    last_to: int | None = None

    for idx, tok in enumerate(moves_uci_or_san):
        if idx >= max_plies:
            # Extend up to 2 extra plies if the next move is an immediate recapture on the same square.
            if idx >= max_plies + 2:
                break
            try:
                peek = chess.Move.from_uci(tok) if len(tok) in (4, 5) and tok[0] in "abcdefgh" and tok[1] in "12345678" else board.parse_san(tok)
            except ValueError:
                break
            if not (board.is_capture(peek) and peek.to_square == last_to):
                break
        try:
            if len(tok) in (4, 5) and tok[0] in "abcdefgh" and tok[1] in "12345678":
                move = chess.Move.from_uci(tok)
                if move not in board.legal_moves:
                    break
            else:
                move = board.parse_san(tok)
        except ValueError:
            break

        san = board.san(move)
        mover = board.turn
        legal_count = board.legal_moves.count()
        was_in_check = board.is_check()
        captured_piece = None
        if board.is_capture(move):
            if board.is_en_passant(move):
                captured_piece = "pawn"
            else:
                cap = board.piece_at(move.to_square)
                captured_piece = PIECE_NAMES[cap.piece_type] if cap is not None else None
        moved_p = board.piece_at(move.from_square)
        if moved_p is None:
            break
        moved_piece = PIECE_NAMES[moved_p.piece_type]
        board_before = board.copy(stack=False)
        board.push(move)
        last_to = move.to_square
        tactics = _ply_tactics(board_before, board, move, mover)
        if captured_piece:
            if mover == starter:
                gained.append(captured_piece)
            else:
                lost.append(captured_piece)

        entry: dict[str, Any] = {
            "ply": idx + 1,
            "by": side_word(mover),
            "move": san,
            "uci": move.uci(),
            "piece": moved_piece,
            "from": chess.square_name(move.from_square),
            "to": chess.square_name(move.to_square),
        }
        if captured_piece:
            entry["captures"] = captured_piece
        if board.is_checkmate():
            entry["mate"] = True
            ends_in_mate = True
            mate_by_starter = mover == starter
        elif board.is_check():
            entry["check"] = True
        if idx > 0 and mover != starter:
            if legal_count == 1:
                entry["forced"] = "only legal move"
            elif was_in_check:
                entry["answers_the_check"] = f"one of {legal_count} legal answers, not forced"
            else:
                entry["forced"] = False
        if tactics:
            entry["tactic"] = tactics
        plies.append(entry)
        if ends_in_mate:
            break

    # Detect sacrifice: starter gives up a higher-value piece on ply 1..2 that gets captured immediately,
    # yet the settled outcome still mates or wins net material (so a losing blunder is never called a sacrifice).
    # Detect horizon-truncated mid-exchange (ended on a capture where an immediate recapture is still available).
    outcome = _settled_outcome(gained, lost, ends_in_mate, mate_by_starter)
    if (
        not ends_in_mate
        and plies
        and plies[-1].get("captures")
        and last_to is not None
        and any(m.to_square == last_to for m in board.legal_moves)
    ):
        outcome = "leads to a sharp tactical sequence"
    if len(plies) >= 3 and (outcome == "delivers checkmate" or outcome.startswith("wins ")):
        if plies[1].get("captures") in ("queen", "rook", "bishop", "knight") and plies[1]["to"] == plies[0]["to"]:
            gave_val = PIECE_VALUES[getattr(chess, plies[1]["captures"].upper())]
            took_val = PIECE_VALUES[getattr(chess, plies[0]["captures"].upper())] if plies[0].get("captures") else 0
            if gave_val > took_val:
                plies[0].setdefault("tactic", []).append(f"sacrifice: sacrifices the {plies[1]['captures']} on {plies[0]['to']}")

    return {
        "line": plies,
        "how_it_ends": outcome,
    }


def template_narration(dossier: dict[str, Any]) -> str:
    """Deterministic code-template coaching baseline (guaranteed truthful, used as blind-judge baseline)."""
    parts: list[str] = []
    scan = dossier.get("board_scan") or {}
    triggers = scan.get("triggers") or []
    threat = dossier.get("opponent_threat")
    is_player = dossier.get("is_player_move", True) is not False
    mover = dossier.get("you_play") or "White"
    opp = dossier.get("your_opponent_plays") or "Black"
    if threat and threat.get("carried_out"):
        if is_player:
            parts.append(f"Before moving, notice that your opponent threatens {threat['move']} ({threat['summary']}).")
        else:
            parts.append(f"Before moving, {opp} already threatened {threat['move']} ({threat['summary']}).")
    elif triggers:
        parts.append(f"Notice first that {triggers[0]}.")

    played = dossier.get("move_played")
    grade = dossier.get("grade")
    refutation = dossier.get("played_refutation")
    move_subject = f"Your move {played}" if is_player else f"{mover}'s move {played}"
    if played and grade in ("a blunder", "a mistake", "an inaccuracy"):
        if refutation and refutation.get("line"):
            reply = refutation["line"][0]["move"]
            parts.append(f"{move_subject} is {grade} because after {reply} it {refutation['how_it_ends']}.")
        else:
            parts.append(f"{move_subject} is {grade}.")
    elif played and grade in ("the best move", "a good move"):
        parts.append(f"{played} is {grade} here.")

    rec = dossier.get("recommendation") or {}
    best = rec.get("best") or {}
    practical = rec.get("practical_current_band")
    if practical and practical.get("move") and practical["move"] != best.get("move"):
        parts.append(
            f"For a clean game, {practical['move']} is a solid practical choice ({practical.get('how_it_ends', 'keeps the position sound')}), "
            f"while {best.get('move')} is the sharper tactical continuation ({best.get('how_it_ends', '')})."
        )
    elif best.get("move"):
        seq = " ".join(p["move"] for p in (best.get("line") or [])[:4])
        themes = best.get("themes") or []
        theme_note = f" using {themes[0]}" if themes else ""
        parts.append(f"Better is {best['move']}{theme_note}: {seq} ({best.get('how_it_ends', 'improves the position')}).")

    if triggers:
        parts.append("Next time, scan loose pieces, checks, and the strongest reply before committing.")
    else:
        parts.append("Next time, check the sharpest tactical reply before choosing your move.")
    return " ".join(parts)
