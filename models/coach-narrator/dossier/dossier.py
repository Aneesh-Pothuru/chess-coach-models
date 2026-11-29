"""Coaching Dossier assembly and prompt formatting for the coach narrator.

Converts deterministic board scans, Stockfish MultiPV/refutation/threat lines,
Maia-3 multi-band human playability, and gated puzzle-themes motifs into a
compact, zero-centipawn Coaching Dossier JSON and chat prompt.
"""

from __future__ import annotations

from typing import Any

import chess

from .heuristics import position_scan, side_word, walk_line

GRADE_BARS = (
    (25.0, "a blunder"),
    (12.0, "a mistake"),
    (6.0, "an inaccuracy"),
    (2.5, "a playable move"),
    (float("-inf"), "a good move"),
)


def grade_move(loss: float | None, rank: int | None) -> str:
    if rank == 1 or (loss is not None and loss <= 1.0):
        return "the best move"
    if loss is None:
        return "not graded"
    return next(label for bar, label in GRADE_BARS if loss >= bar)


def band_label(rating: int) -> int:
    return max(1000, min(2200, int(round(rating / 100.0) * 100)))


def next_band_rating(rating: int) -> int:
    return min(2200, band_label(rating) + 300)


def popularity_words(prob: float, *, club_style: bool = False) -> str:
    if club_style:
        if prob >= 0.35:
            return "the most natural club choice"
        if prob >= 0.15:
            return "a common club choice"
        if prob >= 0.06:
            return "an occasional choice"
        return "rarely spotted at club level"
    if prob >= 0.35:
        return "the most natural move at your level"
    if prob >= 0.15:
        return "a common choice at your level"
    if prob >= 0.06:
        return "an occasional choice at your level"
    return "rarely spotted at your level"


_MOTIF_HUMANIZE = {
    "hangingPiece": "loose piece",
    "hangingPieces": "loose pieces",
    "backRankMate": "back-rank mate",
    "discoveredAttack": "discovered attack",
    "discoveredCheck": "discovered check",
    "doubleCheck": "double check",
    "capturingDefender": "removing the defender",
    "trappedPiece": "trapped piece",
    "exposedKing": "exposed king",
    "kingsideAttack": "kingside attack",
    "queensideAttack": "queenside attack",
    "advancedPawn": "passed pawn push",
    "xRayAttack": "x-ray attack",
    "smotheredMate": "smothered mate",
    "operaMate": "opera mate",
    "pillsburysMate": "Pillsbury's mate",
    "epauletteMate": "epaulette mate",
    "attackingF2F7": "attack on f7/f2",
}


def humanize_motif(motif: str) -> str:
    return _MOTIF_HUMANIZE.get(motif, motif)


def _summarize_line_story(story: dict[str, Any]) -> str:
    parts = []
    for p in story.get("line") or []:
        bits = [p["move"]]
        if isinstance(p.get("forced"), str):
            bits.append(f"({p['forced']})")
        elif p.get("answers_the_check"):
            bits.append(f"({p['answers_the_check']})")
        if p.get("captures"):
            bits.append(f"takes {p['captures']}")
        if p.get("tactic"):
            bits.append("; ".join(p["tactic"]))
        parts.append(" ".join(bits))
    joined = " -> ".join(parts)
    end = story.get("how_it_ends") or story.get("summary") or ""
    if joined and end:
        return f"{joined} [{end}]"
    return joined or end


def assemble_dossier(
    *,
    moment_id: str,
    game_id: str,
    split: str,
    moment_type: str,
    fen: str,
    player_rating: int,
    move_played_uci: str,
    sf: dict[str, Any],
    maia_cur: dict[str, Any],
    maia_next: dict[str, Any],
    line_playability: dict[str, str],
    best_themes: list[dict[str, Any]],
    refutation_themes: list[dict[str, Any]],
    source: str,
    licence: str,
    attribution: str = "",
    is_player_move: bool = True,
    extra_meta: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Assemble a verified, compact Coaching Dossier from all specialist outputs."""
    lines = sf.get("lines") or []
    if not lines:
        return None
    board = chess.Board(fen)
    try:
        played_mv = chess.Move.from_uci(move_played_uci)
        if played_mv not in board.legal_moves:
            return None
        played_san = board.san(played_mv)
    except ValueError:
        return None

    cur_band = band_label(player_rating)
    nxt_band = next_band_rating(player_rating)
    scan = position_scan(fen)

    played_sf = sf.get("played")
    played_loss = sf.get("played_loss")
    played_rank = played_sf.get("rank") if played_sf else None
    move_grade = grade_move(played_loss, played_rank)

    # Walk played move refutation from original FEN so move_played's own capture is netted into how_it_ends.
    played_refutation = None
    if played_sf and played_loss is not None and played_loss >= 6.0:
        pv = played_sf.get("pv") or []
        reply_ucis = pv[1:] if pv and pv[0] == move_played_uci else pv
        if reply_ucis:
            full_ref = walk_line(fen, [move_played_uci, *reply_ucis], max_plies=6)
            ref_plies = full_ref["line"][1:]
            ref_end = full_ref["how_it_ends"]
            if ref_end.startswith("wins ") or ref_end == "no net material change":
                mover_subj = "you" if is_player_move else side_word(board.turn)
                opp_subj = "your opponent" if is_player_move else side_word(not board.turn)
                ref_end = (
                    f"leaves {mover_subj} in a much worse position"
                    if played_loss >= 15.0
                    else f"hands the initiative to {opp_subj}"
                )
            if ref_plies:
                played_refutation = {
                    "reply": ref_plies[0]["move"],
                    "line": ref_plies,
                    "how_it_ends": ref_end,
                    "themes": [humanize_motif(t["word"]) for t in refutation_themes],
                }

    # Opponent free-move threat (prophylaxis) — surface only if carried out by their reply or if severe.
    threat = sf.get("threat")
    opponent_threat = None
    if threat and threat.get("pv"):
        t_story = walk_line(threat["fen"], threat["pv"], max_plies=4)
        t_move = t_story["line"][0]["move"] if t_story["line"] else None
        ref_reply = played_refutation["reply"] if played_refutation else None
        carried_out = bool(t_move and ref_reply and t_move.rstrip("+#") == ref_reply.rstrip("+#"))
        if carried_out or (threat.get("mate") is not None and threat["mate"] > 0):
            opponent_threat = {
                "move": t_move,
                "line": t_story["line"],
                "how_it_ends": t_story["how_it_ends"],
                "summary": t_story["how_it_ends"],
                "carried_out": carried_out,
            }

    # Walk best line (#1) and identify if a practical current-band alternative exists among #2/#3.
    best_line_sf = lines[0]
    best_story = walk_line(fen, best_line_sf["pv"], max_plies=6)
    best_uci = best_line_sf["move"]
    best_san = best_story["line"][0]["move"] if best_story["line"] else board.san(chess.Move.from_uci(best_uci))
    best_p_cur = float(maia_cur["policy"].get(best_uci, 0.0))
    best_p_next = float(maia_next["policy"].get(best_uci, 0.0))
    best_playability = line_playability.get(best_uci, "findable")

    # Look for a practical current-band move: within 3.5 win% of best, AND substantially more human at current band.
    practical_alt = None
    if best_playability in ("computer_only", "next_band_stretch") or best_p_cur < 0.08:
        best_alt_score = -1.0
        for alt_sf in lines[1:4]:
            gap = sf["best_win"] - alt_sf["win"]
            if gap > 3.5:
                continue
            au = alt_sf["move"]
            p_cur = float(maia_cur["policy"].get(au, 0.0))
            if p_cur >= max(0.10, best_p_cur * 2.0) and p_cur > best_alt_score:
                best_alt_score = p_cur
                alt_story = walk_line(fen, alt_sf["pv"], max_plies=4)
                practical_alt = {
                    "move": alt_story["line"][0]["move"] if alt_story["line"] else board.san(chess.Move.from_uci(au)),
                    "uci": au,
                    "line": alt_story["line"],
                    "how_it_ends": alt_story["how_it_ends"],
                    "playability_current_band": line_playability.get(au, "findable"),
                    "how_common_current_band": popularity_words(p_cur, club_style=True),
                }

    # Tempting natural move trap (a move >= 18% popular at current band that loses >= 12 win%, if different from played).
    tempting_trap = None
    for cand in maia_cur.get("top", [])[:2]:
        cu = cand["uci"]
        if cu == move_played_uci or cu == best_uci or cand["prob"] < 0.18:
            continue
        extra_sf = next((e for e in (sf.get("extras") or []) if e["move"] == cu), None)
        if extra_sf and extra_sf.get("loss", 0.0) >= 12.0:
            cpv = extra_sf["pv"][1:] if extra_sf["pv"] and extra_sf["pv"][0] == cu else extra_sf["pv"]
            if cpv:
                full_c = walk_line(fen, [cu, *cpv], max_plies=5)
                c_plies = full_c["line"][1:]
                c_end = full_c["how_it_ends"]
                if c_end.startswith("wins ") or c_end == "no net material change":
                    c_end = "leaves you in a much worse position"
                if c_plies:
                    tempting_trap = {
                        "move": cand["san"],
                        "how_common": popularity_words(cand["prob"]),
                        "reply": c_plies[0]["move"],
                        "line": c_plies,
                        "how_it_ends": c_end,
                    }
                    break

    played_p_cur = float(maia_cur["policy"].get(move_played_uci, 0.0))
    played_p_next = float(maia_next["policy"].get(move_played_uci, 0.0))

    # Coaching focus (concrete practical focus vs ambitious upgrade, zero rating-band jargon).
    band_guidance: dict[str, Any] = {
        "current_band": cur_band,
        "next_band": nxt_band,
        "played_commonality": popularity_words(played_p_cur, club_style=True),
        "best_move_playability": best_playability,
    }
    if practical_alt is not None:
        band_guidance["advice_type"] = "practical_vs_sharp"
        band_guidance["current_band_goal"] = f"choose the solid practical move {practical_alt['move']} for a clean game"
        band_guidance["next_band_goal"] = f"spot the sharper tactical continuation {best_san} when the forcing idea is there"
    elif best_p_cur < 0.25 and best_p_next >= max(0.18, best_p_cur + 0.08):
        band_guidance["advice_type"] = "next_band_pattern"
        band_guidance["current_band_goal"] = f"avoid {played_san} by checking the opponent's sharpest reply first"
        band_guidance["next_band_goal"] = f"stronger club players spot {best_san} reliably by scanning forcing lines"
    elif played_loss is not None and played_loss <= 2.5 and best_p_cur < 0.15:
        band_guidance["advice_type"] = "praise_above_band"
        band_guidance["current_band_goal"] = f"strong find — {played_san} is rarely spotted at club level"
        band_guidance["next_band_goal"] = "keep trusting concrete calculation when the board clue is there"
    elif sf.get("forcing_margin", 0.0) >= 10.0:
        band_guidance["advice_type"] = "critical_only_move"
        band_guidance["current_band_goal"] = f"spot the tactical clue so you calculate {best_san}"
        band_guidance["next_band_goal"] = "verify the opponent's strongest reply all the way through the captures"
    else:
        band_guidance["advice_type"] = "general_improvement"
        band_guidance["current_band_goal"] = f"choose an active, safe move like {best_san}"
        band_guidance["next_band_goal"] = "weigh candidate moves against the opponent's counterplay"

    dossier_obj: dict[str, Any] = {
        "id": moment_id,
        "game_id": game_id,
        "split": split,
        "moment_type": moment_type,
        "fen": fen,
        "you_play": side_word(board.turn),
        "your_opponent_plays": side_word(not board.turn),
        "is_player_move": is_player_move,
        "player_rating": cur_band,
        "next_band": nxt_band,
        "move_played": played_san,
        "grade": move_grade,
        "board_scan": scan,
        "opponent_threat": opponent_threat,
        "played_refutation": played_refutation,
        "tempting_trap": tempting_trap,
        "recommendation": {
            "best": {
                "move": best_san,
                "uci": best_uci,
                "line": best_story["line"],
                "how_it_ends": best_story["how_it_ends"],
                "themes": [humanize_motif(t["word"]) for t in best_themes],
                "playability_current_band": best_playability,
                "how_common_current_band": popularity_words(best_p_cur, club_style=True),
                "how_common_next_band": popularity_words(best_p_next, club_style=True),
                "is_critical_only_move": sf.get("forcing_margin", 0.0) >= 10.0,
            },
            "practical_current_band": practical_alt,
        },
        "band_guidance": band_guidance,
        "source": source,
        "licence": licence,
        "attribution": attribution,
    }
    if extra_meta:
        dossier_obj.update(extra_meta)
    return dossier_obj


SYSTEM_PROMPTS = {
    1: (
        "You are a chess coach inside a training app, coaching a club player on one move from their game. "
        "You are given a verified Coaching Dossier produced by Stockfish, Maia-3 (modeling their current rating band "
        "and the next band up), a tactical theme classifier, and deterministic board heuristics. "
        "Write three to five short, natural sentences (55 to 110 words) directly to the player as 'you', covering in order: "
        "(1) what concrete board trigger to notice first (loose or hanging piece, threat, weak king, pin, or pawn hook); "
        "(2) why their played move fails (or succeeds, if graded best/good), giving the opponent's concrete reply and settled outcome; "
        "(3) the recommended idea — if a practical current-band alternative is given alongside a sharper next-band move, explain both clearly; "
        "otherwise tell the key forcing moves of the best line as cause and effect with any verified tactic; "
        "(4) close with one concrete board habit tied to this moment for improving toward the next rating band. "
        "STRICT TRUTH RULES: Use ONLY facts in the dossier. Name only moves, squares, pieces, checks, mates, and tactics present in the dossier. "
        "Call a reply forced ONLY when marked 'only legal move'; NEVER call a reply marked 'not forced' or 'answers_the_check' forced. "
        "Whenever a line wins material at a cost ('wins X for Y'), state BOTH what is won and what is given up. "
        "Never quote engine numbers, centipawns, or percentages. No markdown, headings, or bullet lists. Output only the coaching paragraph."
    ),
    2: (
        "You are a sharp, encouraging chess coach inside a training app explaining one critical moment to a club player. "
        "Every fact in the Coaching Dossier below is already verified — turn those facts into memorable, human coaching, never a dry move list. "
        "Write 3 to 4 crisp, plain sentences (55 to 95 words, strictly under 110 words) speaking directly to the player as 'you': "
        "(1) Spotlight the concrete visual clue on the board (hanging or unprotected piece, opponent threat, pin, or weak king) that should catch their eye first. "
        "(2) If their played move is a blunder, mistake, or inaccuracy, explain why it fails by naming the opponent's reply and settled outcome; "
        "if their played move is graded 'the best move' or 'a good move', praise why it worked using the checked line without inventing a refutation. "
        "(3) Explain the better move and its cause-and-effect idea; when a practical current-band alternative is listed beside a sharper next-band move, "
        "recommend the practical move for their current band and mention the sharper upgrade for the next band. "
        "(4) End with one specific, actionable board habit tied to this position for climbing toward the next band. "
        "STRICT ACCURACY RULES: Name ONLY moves, squares, pieces, checks, mates, and tactics explicitly present in the dossier. "
        "NEVER write the words 'forced', 'forces', 'must', 'has to', 'have to', 'only move', or 'no choice' unless a reply is explicitly tagged '(only legal move)' in the dossier — "
        "instead write 'allows', 'invites', 'meets', 'your opponent's best reply is', and for habits write 'always' or 'make sure to' instead of 'you must'. "
        "NEVER call a move a 'sacrifice' unless 'sacrifice' appears in the dossier, and name any tactic (fork, pin, skewer, discovered attack) ONLY in the same sentence as the exact move that creates it. "
        "Whenever a line says 'wins X for Y', state both what is won and what is given up. "
        "Never mention engine scores, centipawns, percentages, Stockfish, or Maia-3. No markdown, bolding, headings, or lists. Output only the paragraph."
    ),
    3: (
        "You are a sharp, encouraging chess coach inside a training app explaining one critical moment to a club player. "
        "Every fact in the Coaching Dossier below is already verified: turn those facts into memorable, human chess coaching, never a dry move list. "
        "Write 3 to 4 crisp, plain sentences (55 to 95 words, strictly under 110 words) using clear chess vocabulary "
        "(such as loose piece, hanging, pin, fork, initiative, counterplay, back-rank safety, open file, and pawn structure). "
        "Never use technical rating jargon like 'current band', 'next band', 'your band', or camelCase motif names. "
        "Match the perspective in 'Side to move': if it says '(opponent)', talk about White or Black in third person (for example 'White's move...' or 'Black overlooked...') and never call it 'your move'; otherwise speak directly to the player as 'you'. "
        "(1) Spotlight the concrete visual clue on the board (hanging or unprotected piece, opponent threat, pin, or weak king) that should catch the eye first. "
        "(2) If the played move is a blunder, mistake, or inaccuracy, explain why it fails by naming the reply and settled outcome. "
        "If the played move is graded 'the best move' or 'a good move', praise why it worked using the checked line without inventing a refutation. "
        "(3) Explain the better move and its cause-and-effect idea. When a practical alternative is listed beside a sharper try, "
        "recommend the solid practical move for a clean game and mention the sharper tactical continuation as an ambitious upgrade. "
        "(4) End with one specific, actionable board habit tied to this position. "
        "STRICT ACCURACY RULES: Name ONLY moves, squares, pieces, checks, mates, and tactics explicitly present in the dossier. "
        "NEVER flip material polarity: if a defensive best line says 'loses a pawn' or 'loses the exchange', describe it as limiting the damage or avoiding worse, never as winning material. "
        "NEVER write the words 'forced', 'forces', 'must', 'has to', 'have to', 'only move', or 'no choice' unless a reply is explicitly tagged '(only legal move)' in the dossier. "
        "Instead write 'allows', 'invites', 'meets', 'the best reply is', and for habits write 'always' or 'make sure to' instead of 'you must'. "
        "NEVER call a move a 'sacrifice' unless 'sacrifice' appears in the dossier, and name any tactic (fork, pin, skewer, discovered attack) ONLY in the same sentence as the exact move that creates it. "
        "Whenever a line says 'wins X for Y', state both what is won and what is given up. "
        "Never mention engine scores, centipawns, percentages, Stockfish, or Maia-3. No markdown, bolding, headings, or lists. Output only the paragraph."
    ),
}


def render_dossier_text(dossier: dict[str, Any], *, version: int = 2) -> str:
    """Render the Coaching Dossier into a compact, unambiguous text block for the LLM user message."""
    scan = dossier["board_scan"]
    rec = dossier["recommendation"]
    best = rec["best"]
    prac = rec.get("practical_current_band")
    bg = dossier["band_guidance"]

    if version >= 3:
        is_player = dossier.get("is_player_move", True) is not False
        actor = dossier["you_play"] if is_player else f"{dossier['you_play']} (opponent)"
        lines = [
            f"Side to move: {actor} (club level ~{dossier['player_rating']}). Phase: {scan['phase']}.",
            f"Move played: {dossier['move_played']}, {dossier['grade']} ({bg['played_commonality']}).",
        ]
        mat = scan.get("material_diff", 0)
        if abs(mat) >= 1:
            pts = "point" if abs(mat) == 1 else "points"
            who = "you are" if is_player else f"{dossier['you_play']} is"
            lines.append(f"Material: {who} {'up' if mat > 0 else 'down'} {abs(mat)} {pts}.")
        else:
            lines.append("Material: equal.")
        def _pov_text(s: str) -> str:
            if is_player:
                return s
            mover = dossier["you_play"]
            opp = dossier["your_opponent_plays"]
            out = s.replace("your opponent's", f"{opp}'s").replace("Your opponent's", f"{opp}'s")
            out = out.replace("your opponent", opp).replace("Your opponent", opp)
            out = out.replace("your ", f"{mover}'s ").replace("Your ", f"{mover}'s ")
            out = out.replace("you ", f"{mover} ").replace("You ", f"{mover} ")
            return out

        if scan.get("triggers"):
            lines.append("Key board clues: " + ", ".join(_pov_text(t) for t in scan["triggers"]) + ".")
        if scan.get("imbalances"):
            lines.append("Imbalances: " + ", ".join(_pov_text(t) for t in scan["imbalances"]) + ".")
        if dossier.get("opponent_threat"):
            th = dossier["opponent_threat"]
            lines.append(f"Threat if ignored: {_pov_text(_summarize_line_story(th))}.")
        if dossier.get("played_refutation"):
            ref = dossier["played_refutation"]
            ref_themes = [humanize_motif(t) for t in (ref.get("themes") or [])]
            th_str = f" (motif: {', '.join(ref_themes)})" if ref_themes else ""
            lines.append(f"Why {dossier['move_played']} fails: {_pov_text(_summarize_line_story(ref))}{th_str}.")
        if dossier.get("tempting_trap"):
            tr = dossier["tempting_trap"]
            lines.append(f"Common trap: {tr['move']} ({tr['how_common']}) fails to {_pov_text(_summarize_line_story(tr))}.")

        best_themes = [humanize_motif(t) for t in (best.get("themes") or [])]
        best_th = f" (motif: {', '.join(best_themes)})" if best_themes else ""
        crit = " [only strong continuation]" if best.get("is_critical_only_move") else ""
        lines.append(f"Best move: {best['move']}{crit}: {_pov_text(_summarize_line_story(best))}{best_th}.")
        if prac:
            lines.append(
                f"Practical alternative: {prac['move']} ({prac.get('how_common_current_band', 'a natural choice')}): "
                f"{_pov_text(_summarize_line_story(prac))}."
            )
        lines.append(
            f"Coaching focus: {_pov_text(bg['current_band_goal'])}. Ambitious upgrade: {_pov_text(bg['next_band_goal'])}."
        )
        return "\n".join(lines)

    lines = [
        f"You play: {dossier['you_play']} (rated ~{dossier['player_rating']}, next band ~{dossier['next_band']}). Phase: {scan['phase']}.",
        f"Move played: {dossier['move_played']} — {dossier['grade']} ({bg['played_commonality']}).",
    ]
    mat = scan.get("material_diff", 0)
    if abs(mat) >= 1:
        pts = "point" if abs(mat) == 1 else "points"
        lines.append(f"Material: you are {'up' if mat > 0 else 'down'} {abs(mat)} {pts}.")
    else:
        lines.append("Material: equal.")
    if scan.get("triggers"):
        lines.append("What to notice first: " + "; ".join(scan["triggers"]) + ".")
    if scan.get("imbalances"):
        lines.append("Imbalances: " + "; ".join(scan["imbalances"]) + ".")
    if dossier.get("opponent_threat"):
        th = dossier["opponent_threat"]
        lines.append(f"Opponent threat if ignored: {_summarize_line_story(th)}.")
    if dossier.get("played_refutation"):
        ref = dossier["played_refutation"]
        th_str = f" (motifs: {', '.join(ref['themes'])})" if ref.get("themes") else ""
        lines.append(f"Why {dossier['move_played']} fails: {_summarize_line_story(ref)}{th_str}.")
    if dossier.get("tempting_trap"):
        tr = dossier["tempting_trap"]
        lines.append(f"Common trap at ~{dossier['player_rating']}: {tr['move']} ({tr['how_common']}) fails to {_summarize_line_story(tr)}.")

    best_th = f" (motifs: {', '.join(best['themes'])})" if best.get("themes") else ""
    crit = " [only winning/saving move]" if best.get("is_critical_only_move") else ""
    lines.append(
        f"Best move: {best['move']}{crit} ({best['how_common_current_band']}; next band: {best['how_common_next_band']}): "
        f"{_summarize_line_story(best)}{best_th}."
    )
    if prac:
        lines.append(
            f"Practical current-band alternative (~{dossier['player_rating']}): {prac['move']} ({prac['how_common_current_band']}): "
            f"{_summarize_line_story(prac)}."
        )
    lines.append(
        f"Band guidance: Current band (~{bg['current_band']}) — {bg['current_band_goal']}. "
        f"Next band (~{bg['next_band']}) — {bg['next_band_goal']}."
    )
    return "\n".join(lines)


def dossier_to_messages(dossier: dict[str, Any], *, version: int = 1) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": SYSTEM_PROMPTS[version]},
        {"role": "user", "content": f"Coaching Dossier:\n{render_dossier_text(dossier, version=version)}"},
    ]
