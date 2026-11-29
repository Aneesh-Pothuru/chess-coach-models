"""Truth verification, pedagogical coverage scoring, and SFT/DPO dataset builder for Coaching Dossiers.

Enforces zero-hallucination factual grounding against the checked Coaching Dossier:
- Every SAN move named must exist in the dossier.
- Every board square named must exist in the dossier.
- Every piece-on-square claim ("knight on f3") must hold on a walked python-chess board.
- Forcedness claims ("forced", "must", "only move") must refer ONLY to replies marked
  ``forced: "only legal move"`` (never ``answers_the_check`` or unforced replies).
- Every named tactic (16 motifs) must appear in the dossier's checked lines/themes,
  and when tied to a specific move must match that move's ply.
- Every check or mate claim must match a check/mate in the dossier.
- Exchange costs in ``wins X for Y`` outcomes must not be omitted.
- Raw engine scores, centipawns, percentages, model names (Stockfish/Maia), and markdown are forbidden.
"""

from __future__ import annotations

import argparse
import collections
import json
import re
from pathlib import Path
from typing import Any

import chess

SAN = re.compile(
    r"(?<![A-Za-z0-9])(?:O-O-O|O-O|[KQRBN][a-h]?[1-8]?x?[a-h][1-8]|[a-h]x[a-h][1-8](?:=[QRBN])?|[a-h][18]=[QRBN])[+#]?"
)
SQUARE = re.compile(r"\b[a-h][1-8]\b")
PIECE_ON = re.compile(r"\b(king|queen|rook|bishop|knight|pawn)\s+(?:on|at)\s+([a-h][1-8])\b", re.I)
FORCED = re.compile(
    r"\b(?:forced|forces|forcing|must|has to|have to|only (?:legal )?(?:move|answer|response|reply)|"
    r"no (?:other )?choice|because (?:it is|it's|of the) (?:a )?check)\b",
    re.I,
)
RAW_SCORE = re.compile(r"(?:[+-]\d+\.\d+|\b\d+\s*(?:cp|centipawns?)\b|\b\d{1,3}(?:\.\d+)?\s*%)", re.I)
META_LEAK = re.compile(r"\b(?:stockfish|maia-?[23]?|engine score|dossier|centipawn)\b", re.I)
JARGON_LEAK = re.compile(
    r"\b(?:current|next|your|higher|lower|rating)[- ]bands?\b|"
    r"\b(?:hangingPieces?|backRankMate|discoveredAttack|discoveredCheck|doubleCheck|"
    r"capturingDefender|trappedPiece|exposedKing|kingsideAttack|queensideAttack|"
    r"advancedPawn|xRayAttack|smotheredMate|operaMate|pillsburysMate|epauletteMate|"
    r"attackingF2F7|defensiveMove|quietMove)\b"
)
OPP_POV_MISMATCH = re.compile(
    r"\b(?:your move\s+(?:[KQRBN]?[a-h]?[1-8]?x?[a-h][1-8]|O-O|is\b|fails?\b|was\b|allows?\b|drops?\b|gives?\b|hands?\b|blunders?\b)|"
    r"you played|you blundered|your blunder|your mistake|your inaccuracy|you missed|you overlooked)\b",
    re.I,
)
MARKDOWN = re.compile(r"(?:^|\n)\s*(?:#{1,6}\s|[-*]\s|\d+\.\s)|\*\*")

TACTIC_PATTERNS = {
    "fork": re.compile(r"\bfork(?:s|ed|ing)?\b", re.I),
    "pin": re.compile(r"\bpin(?:s|ned|ning)?\b", re.I),
    "skewer": re.compile(r"\bskewer(?:s|ed|ing)?\b", re.I),
    "discovered": re.compile(r"\bdiscovered\s+(?:attack|check)\b", re.I),
    "trapped": re.compile(r"\btrapped\b", re.I),
    "sacrifice": re.compile(r"\bsacrific(?:e|es|ed|ing)\b", re.I),
    "deflection": re.compile(r"\bdeflect(?:s|ed|ing|ion)?\b", re.I),
    "decoy": re.compile(r"\b(?:decoy|decoys|lure|lures|lured|luring|attraction)\b", re.I),
    "doubleCheck": re.compile(r"\bdouble[- ]check(?:s)?\b", re.I),
    "smothered": re.compile(r"\bsmother(?:s|ed|ing)?\b", re.I),
    "backRank": re.compile(r"\bback[- ]rank\b", re.I),
    "promotion": re.compile(r"\bpromot(?:e|es|ed|ing|ion)\b", re.I),
    "removingTheDefender": re.compile(r"\bremov(?:e|es|ed|ing) the defender\b", re.I),
    "intermezzo": re.compile(r"\b(?:intermezzo|zwischenzug)\b", re.I),
    "interference": re.compile(r"\binterference\b", re.I),
    "xRay": re.compile(r"\bx-?ray\b", re.I),
    "zugzwang": re.compile(r"\bzugzwang\b", re.I),
}
LATER = re.compile(
    r"\b(?:sets? up|setting up|leads? to|led to|leading to|prepares?|preparing|allows?|allowed|allowing|"
    r"threat(?:s|en|ens|ened)?|for (?:a|the)|into (?:a|the)|with (?:a|the)|so that|then|next|after that|"
    r"later|eventually|will|opens? up|paves?|a line (?:where|in which))\b",
    re.I,
)
BACK = re.compile(r"^(?:this|that|it|which|the move|the check|the capture|the sacrifice)\b", re.I)
EXCHANGE_IN_FACTS = re.compile(r"\b(?:wins?|winning|gains?)\s+([^.,;]+?)\s+for\s+([^.,;]+)", re.I)
COST_WORDS = re.compile(r"\b(?:for|cost(?:s|ing)?|gives? up|giving up|sacrific(?:e|es|ed|ing)|trad(?:e|es|ed|ing)|exchang(?:e|es|ed|ing)|in return for)\b", re.I)
PIECE_WORDS = ("queen", "rook", "bishop", "knight", "pawn", "exchange")

HABIT_CUE = re.compile(
    r"\b(?:next time|habit|before (?:you |playing|moving|committing|developing)|always check|make sure|scan for|"
    r"look for|ask yourself|keep in mind|get into the habit|remember to|pause to|check your opponent'?s|"
    r"watch for|count (?:the )?(?:attackers|defenders)|aim to|club level|stronger players|always scan|take a moment)\b",
    re.I,
)
BAND_CUE = re.compile(
    r"\b(?:at your level|your band|next level|next band|stronger players|practical|safer|sharper|around \d{4}|"
    r"as you improve|as you climb|step up|solid choice|reliable|clean game|ambitious|club level|tactical upgrade)\b",
    re.I,
)


def _bare(san: str) -> str:
    return san.rstrip("+#!?")


def _all_stories(dossier: dict[str, Any]) -> list[dict[str, Any]]:
    stories: list[dict[str, Any]] = []
    rec = dossier.get("recommendation") or {}
    if rec.get("best"):
        stories.append(rec["best"])
    if rec.get("practical_current_band"):
        stories.append(rec["practical_current_band"])
    if dossier.get("played_refutation"):
        stories.append(dossier["played_refutation"])
    if dossier.get("tempting_trap"):
        stories.append(dossier["tempting_trap"])
    if dossier.get("opponent_threat"):
        stories.append(dossier["opponent_threat"])
    return stories


def _walked_piece_squares(dossier: dict[str, Any]) -> set[tuple[str, str]]:
    seen: set[tuple[str, str]] = set()
    fen = dossier.get("fen")
    if not fen:
        return seen

    def record(board: chess.Board) -> None:
        for sq in chess.SQUARES:
            p = board.piece_at(sq)
            if p is not None:
                seen.add((chess.piece_name(p.piece_type), chess.square_name(sq)))

    start = chess.Board(fen)
    record(start)
    for story in _all_stories(dossier):
        line = story.get("line") or []
        if not line:
            continue
        b = chess.Board(fen)
        try:
            b.parse_san(line[0]["move"])
        except ValueError:
            # Refutation starts after move_played, trap starts after trap["move"], threat starts on flipped FEN.
            lead = story.get("move") or dossier.get("move_played")
            if lead:
                try:
                    b.push_san(lead)
                    record(b)
                except ValueError:
                    parts = fen.split()
                    parts[1] = "b" if parts[1] == "w" else "w"
                    parts[3] = "-"
                    try:
                        b = chess.Board(" ".join(parts))
                    except ValueError:
                        continue
        for ply in line:
            try:
                b.push_san(ply["move"])
                record(b)
            except ValueError:
                break
    return seen


def check_dossier_narration(
    text: str,
    dossier: dict[str, Any],
    *,
    max_words: int = 125,
    check_jargon: bool = True,
) -> list[str]:
    """Return list of factual/formatting violations (empty list = 100% truth pass)."""
    text = (text or "").strip()
    if not text:
        return ["empty narration"]

    misses: list[str] = []
    words = text.split()
    if len(words) > max_words:
        misses.append(f"too long ({len(words)} words > {max_words})")
    if len(words) < 25:
        misses.append(f"too short ({len(words)} words < 25)")
    if RAW_SCORE.search(text):
        misses.append("leaks raw engine score or percentage")
    if META_LEAK.search(text):
        misses.append("mentions engine/model/dossier internals")
    if check_jargon and JARGON_LEAK.search(text):
        misses.append(f"uses jargon or camelCase motif ({JARGON_LEAK.search(text).group(0)})")
    if dossier.get("is_player_move") is False and OPP_POV_MISMATCH.search(text):
        misses.append(f"wrong POV on opponent move ({OPP_POV_MISMATCH.search(text).group(0)})")
    if MARKDOWN.search(text):
        misses.append("contains markdown formatting or list")

    facts_text = json.dumps(dossier)
    facts_low = facts_text.lower()
    low = text.lower()

    allowed_moves: set[str] = set()
    allowed_squares: set[str] = set()
    replies: dict[str, dict[str, Any]] = {}
    tactic_places: dict[str, dict[str, set[str]]] = {}
    has_check = bool((dossier.get("board_scan") or {}).get("triggers") and "in check" in " ".join((dossier.get("board_scan") or {}).get("triggers", [])).lower())
    has_mate = False
    endings: list[str] = []

    if dossier.get("move_played"):
        allowed_moves.add(_bare(dossier["move_played"]))
    scan = dossier.get("board_scan") or {}
    for sq in SQUARE.findall(json.dumps(scan)):
        allowed_squares.add(sq)

    # Also allow squares mentioned in opponent_threat or band_guidance.
    for sq in SQUARE.findall(json.dumps(dossier.get("opponent_threat") or {})):
        allowed_squares.add(sq)

    for story in _all_stories(dossier):
        if story.get("move"):
            allowed_moves.add(_bare(story["move"]))
        if story.get("reply"):
            allowed_moves.add(_bare(story["reply"]))
        if isinstance(story.get("how_it_ends"), str):
            endings.append(story["how_it_ends"])
        # Line-level verified motifs from puzzle-themes.
        story_moves = {_bare(p["move"]) for p in (story.get("line") or []) if p.get("move")}
        story_sqs = {p["to"] for p in (story.get("line") or []) if p.get("to")}
        for theme_word in story.get("themes") or []:
            for sq in SQUARE.findall(theme_word):
                allowed_squares.add(sq)
            for tname, pat in TACTIC_PATTERNS.items():
                if pat.search(theme_word):
                    slot = tactic_places.setdefault(tname, {"moves": set(), "squares": set()})
                    slot["moves"].update(story_moves)
                    slot["squares"].update(story_sqs)
        for ply in story.get("line") or []:
            mv = ply.get("move", "")
            bmv = _bare(mv)
            if bmv:
                allowed_moves.add(bmv)
            for k in ("from", "to"):
                if ply.get(k):
                    allowed_squares.add(ply[k])
            if ply.get("check") or "+" in mv:
                has_check = True
            if ply.get("mate") or "#" in mv:
                has_mate = True
                has_check = True
            if "forced" in ply or "answers_the_check" in ply:
                is_forced = isinstance(ply.get("forced"), str) and ply["forced"].startswith("only legal")
                replies[bmv] = {"forced": is_forced, "to": ply.get("to")}
            for tac_text in ply.get("tactic") or []:
                for sq in SQUARE.findall(tac_text):
                    allowed_squares.add(sq)
                for tname, pat in TACTIC_PATTERNS.items():
                    if pat.search(tac_text):
                        slot = tactic_places.setdefault(tname, {"moves": set(), "squares": set()})
                        slot["moves"].add(bmv)
                        if ply.get("to"):
                            slot["squares"].add(ply["to"])

    for mv in list(allowed_moves):
        for sq in SQUARE.findall(mv):
            allowed_squares.add(sq)

    # 1. Moves and squares.
    bad_moves = sorted({m for m in SAN.findall(text) if _bare(m) not in allowed_moves})
    if bad_moves:
        misses.append(f"names move(s) not in dossier: {', '.join(bad_moves)}")
    bad_squares = sorted({sq for sq in SQUARE.findall(text) if sq not in allowed_squares})
    if bad_squares:
        misses.append(f"names square(s) not in dossier: {', '.join(bad_squares)}")

    # 2. Walked piece-on-square check.
    valid_pieces = _walked_piece_squares(dossier)
    if valid_pieces:
        for match in PIECE_ON.finditer(text):
            piece_word, sq = match.group(1).lower(), match.group(2).lower()
            if (piece_word, sq) not in valid_pieces:
                misses.append(f"places {piece_word} on {sq} which never stands there in the checked lines")

    # 3. Forcedness check (allow habit advice like "check forcing moves" only outside reply claims,
    #    still strictly forbid calling an unforced reply forced).
    any_forced = any(r["forced"] for r in replies.values())
    # Strip generic habit phrases ("forcing moves", "forcing reply", "forcing replies") before global forced check.
    text_for_forced = re.sub(r"\bforcing\s+(?:moves?|repl(?:y|ies)|checks?|lines?|ideas?|tactics?|sequences?|triggers?)\b", "", text, flags=re.I)
    if FORCED.search(text_for_forced) and not any_forced:
        misses.append("calls a reply forced where the dossier forces none")
    else:
        for sentence in re.split(r"(?<=[.!?])\s+", text_for_forced):
            before: list[str] = []
            for clause in re.split(r",|;|\band\b|\bbut\b", sentence):
                named = [_bare(m) for m in SAN.findall(clause)]
                squares = SQUARE.findall(clause)
                moves = named or (before if re.match(r"\s*(?:which|that|it)\b", clause, re.I) else [])
                if FORCED.search(clause):
                    hits = [m for m, r in replies.items() if m in moves or (r["to"] and r["to"] in squares)]
                    if hits and not any(replies[m]["forced"] for m in hits):
                        misses.append(f"calls unforced reply forced: {', '.join(hits)}")
                if named:
                    before = named

    # 4. Tactics check (strip generic habit advice in final sentence if it says "look for forks/pins" as general habit?
    #    No — keep strict so model only names concrete tactics present in the dossier!).
    sentences = re.split(r"(?<=[.!?])\s+", text)
    for tname, pat in TACTIC_PATTERNS.items():
        if not pat.search(text):
            continue
        if tname not in tactic_places and not pat.search(facts_low):
            misses.append(f"names {tname} not present in dossier")
            continue
        if tname in tactic_places:
            slot = tactic_places[tname]
            for idx, sentence in enumerate(sentences):
                if LATER.search(sentence) or not pat.search(sentence):
                    continue
                named = [_bare(m) for m in SAN.findall(sentence)]
                if not named:
                    continue
                prev = sentences[idx - 1] if idx > 0 else ""
                moves = named + ([_bare(m) for m in SAN.findall(prev)] if BACK.match(sentence.strip()) else [])
                sqs = SQUARE.findall(sentence)
                if not (any(m in slot["moves"] for m in moves) or any(q in slot["squares"] for q in sqs)):
                    misses.append(f"places {tname} on {', '.join(named)} instead of {', '.join(sorted(slot['moves']))}")

    # 5. Check and mate claims (ignore verb "check" in coaching habit like "check for", "check your opponent's").
    if re.search(r"\bmate\b|checkmate", low) and not has_mate and "mate" not in facts_low:
        misses.append("names a mate not present in dossier")
    check_noun = re.sub(
        r"\bcheck(?:s|ing)?\s+(?:for|your|their|the\s+opponent|first|before|whether|if|out|what|how|every)\b",
        "",
        low,
    )
    if re.search(r"\b(?:with check|gives? check|in check|a check|the check|checks? the king|deliver(?:s|ing)? check)\b", check_noun) and not has_check:
        misses.append("names a check not present in dossier")

    # 6. Exchange-cost omission check.
    for ending in endings:
        for match in EXCHANGE_IN_FACTS.finditer(ending):
            gained, cost = match.group(1).lower(), match.group(2).lower()
            gained_pieces = [pw for pw in PIECE_WORDS if pw in gained]
            cost_pieces = [pw for pw in PIECE_WORDS if pw in cost]
            if not gained_pieces or not cost_pieces:
                continue
            claimed = any(re.search(rf"\b(?:wins?|winning|gains?)\b[^.!?]{{0,35}}\b{pw}s?\b", low) for pw in gained_pieces)
            if claimed and not COST_WORDS.search(low) and not any(re.search(rf"\b{pw}s?\b", low) for pw in cost_pieces):
                misses.append(f"claims winning {gained.strip()} while omitting exchange cost ({cost.strip()})")

    # 7. Material polarity check: if the best line is defensive (ends with "loses ...") and NO recommended
    #    line wins material, flag claiming the best move "wins a <piece>" or "gains a <piece>".
    rec = dossier.get("recommendation") or {}
    best_end = ((rec.get("best") or {}).get("how_it_ends") or "").lower()
    prac_end = ((rec.get("practical_current_band") or {}).get("how_it_ends") or "").lower()
    best_bare = _bare((rec.get("best") or {}).get("move") or "")
    if best_end.startswith("loses ") and not prac_end.startswith("wins "):
        for sentence in sentences:
            s_low = sentence.lower()
            s_moves = {_bare(m) for m in SAN.findall(sentence)}
            if best_bare and best_bare in s_moves:
                if re.search(r"\b(?:wins?|winning|gains?)\s+(?:a|an|the)\s+(?:queen|rook|bishop|knight|pawn|piece|exchange|material)\b", s_low):
                    if not re.search(r"\b(?:opponent|black|white)\s+(?:wins?|gains?)\b", s_low):
                        misses.append(f"flips defensive polarity on {best_bare} (dossier says '{best_end}')")
                        break

    return misses


def pedagogical_coverage(text: str, dossier: dict[str, Any]) -> dict[str, Any]:
    """Deterministic pedagogical coverage metrics (6 coaching beats)."""
    text = (text or "").strip()
    low = text.lower()
    words = text.split()
    named_moves = {_bare(m) for m in SAN.findall(text)}
    named_sqs = set(SQUARE.findall(text))

    # 1. Board trigger / clue mentioned.
    scan = dossier.get("board_scan") or {}
    triggers = scan.get("triggers") or []
    trigger_sqs = set(SQUARE.findall(" ".join(triggers)))
    threat_mv = _bare((dossier.get("opponent_threat") or {}).get("move") or "")
    if not triggers and not threat_mv:
        mentions_trigger = True
    else:
        mentions_trigger = bool(
            (trigger_sqs and (trigger_sqs & named_sqs))
            or (threat_mv and threat_mv in named_moves)
            or any(kw in low for kw in ("undefended", "unprotected", "hanging", "loose", "pinned", "back rank", "back-rank", "hook", "center", "centre", "threat", "exposed", "outnumber", "undeveloped"))
        )

    # 2. Refutation / played move addressed.
    ref = dossier.get("played_refutation")
    played_bare = _bare(dossier.get("move_played") or "")
    if ref and ref.get("reply"):
        mentions_refutation = _bare(ref["reply"]) in named_moves and (played_bare in named_moves if played_bare else True)
    else:
        mentions_refutation = played_bare in named_moves if played_bare else True

    # 3. Recommended move(s) named.
    rec = dossier.get("recommendation") or {}
    best_bare = _bare((rec.get("best") or {}).get("move") or "")
    prac_bare = _bare((rec.get("practical_current_band") or {}).get("move") or "")
    if prac_bare:
        mentions_better = best_bare in named_moves and prac_bare in named_moves
    else:
        mentions_better = best_bare in named_moves if best_bare else True

    # 4. Concrete cause/effect follow-up (at least 1 move beyond the first move when a multi-ply line exists).
    best_line = (rec.get("best") or {}).get("line") or []
    if len(best_line) >= 2 and dossier.get("grade") not in ("the best move", "a good move"):
        later_moves = {_bare(p["move"]) for p in best_line[1:4]}
        ref_later = {_bare(p["move"]) for p in ((ref or {}).get("line") or [])[1:3]}
        mentions_line = bool((later_moves | ref_later) & named_moves) or any(w in low for w in ("checkmate", "mate", "wins ", "loses ", "captures", "takes "))
    else:
        mentions_line = True

    # 5. Band-appropriate guidance (especially when practical_vs_sharp or next_band_pattern).
    bg = dossier.get("band_guidance") or {}
    if bg.get("advice_type") in ("practical_vs_sharp", "next_band_pattern"):
        mentions_band = bool(BAND_CUE.search(text)) or (bool(prac_bare) and prac_bare in named_moves)
    else:
        mentions_band = True

    # 6. Actionable habit & concise length.
    mentions_habit = bool(HABIT_CUE.search(text))
    good_length = 45 <= len(words) <= 115

    score = (
        int(mentions_trigger)
        + int(mentions_refutation)
        + int(mentions_better)
        + int(mentions_line)
        + int(mentions_band)
        + int(mentions_habit)
        + int(good_length)
    ) / 7.0
    return {
        "words": len(words),
        "mentions_trigger": mentions_trigger,
        "mentions_refutation": mentions_refutation,
        "mentions_better": mentions_better,
        "mentions_line": mentions_line,
        "mentions_band": mentions_band,
        "mentions_habit": mentions_habit,
        "good_length": good_length,
        "coverage_score": round(score, 4),
    }


def evaluate_texts(
    dossiers: list[dict[str, Any]],
    texts: list[dict[str, Any]],
    *,
    max_words: int = 125,
    check_jargon: bool = True,
) -> dict[str, Any]:
    """Run deterministic truth + pedagogical coverage evaluation over held-out dossiers."""
    by_id = {d["id"]: d for d in dossiers}
    by_text = {(t.get("id") or t.get("key")): t.get("text", "") for t in texts}
    miss_counts: collections.Counter[str] = collections.Counter()
    by_type: dict[str, dict[str, Any]] = {}
    by_domain: dict[str, dict[str, Any]] = {}
    cov_sums: collections.Counter[str] = collections.Counter()
    word_list: list[int] = []
    passed = 0
    total = 0

    for mid, d in by_id.items():
        if mid not in by_text:
            continue
        total += 1
        txt = by_text[mid]
        misses = check_dossier_narration(txt, d, max_words=max_words, check_jargon=check_jargon)
        ok = len(misses) == 0
        passed += int(ok)
        for m in misses:
            tag = m.split(":")[0].split("(")[0].strip()
            miss_counts[tag] += 1
        cov = pedagogical_coverage(txt, d)
        word_list.append(cov["words"])
        for k in ("mentions_trigger", "mentions_refutation", "mentions_better", "mentions_line", "mentions_band", "mentions_habit", "good_length"):
            cov_sums[k] += int(cov[k])
        cov_sums["coverage_score"] += cov["coverage_score"]

        mt = d.get("moment_type", "unknown")
        bucket = by_type.setdefault(mt, {"total": 0, "passed": 0, "cov": 0.0})
        bucket["total"] += 1
        bucket["passed"] += int(ok)
        bucket["cov"] += cov["coverage_score"]

        dom = d.get("dataset_domain") or ("chessable_study" if str(mid).startswith("study:") else "lichess_open")
        db = by_domain.setdefault(dom, {"total": 0, "passed": 0, "cov": 0.0})
        db["total"] += 1
        db["passed"] += int(ok)
        db["cov"] += cov["coverage_score"]

    word_list.sort()
    median_words = word_list[len(word_list) // 2] if word_list else 0
    return {
        "total": total,
        "passed": passed,
        "truth_pass_rate": round(passed / total, 4) if total else 0.0,
        "median_words": median_words,
        "coverage": {k: round(cov_sums[k] / total, 4) for k in ("mentions_trigger", "mentions_refutation", "mentions_better", "mentions_line", "mentions_band", "mentions_habit", "good_length", "coverage_score")} if total else {},
        "misses": dict(miss_counts.most_common()),
        "by_domain": {
            k: {"total": v["total"], "truth_pass_rate": round(v["passed"] / v["total"], 4), "coverage": round(v["cov"] / v["total"], 4)}
            for k, v in sorted(by_domain.items())
        },
        "by_moment_type": {
            k: {"total": v["total"], "truth_pass_rate": round(v["passed"] / v["total"], 4), "coverage": round(v["cov"] / v["total"], 4)}
            for k, v in sorted(by_type.items())
        },
    }


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as h:
        return [json.loads(line) for line in h if line.strip()]


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate coaching dossier narrations deterministically.")
    parser.add_argument("--dossiers", required=True)
    parser.add_argument("--texts", required=True)
    parser.add_argument("--max-words", type=int, default=125)
    parser.add_argument("--no-jargon-check", action="store_true")
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    dossiers = _read_jsonl(Path(args.dossiers))
    texts = _read_jsonl(Path(args.texts))
    report = evaluate_texts(dossiers, texts, max_words=args.max_words, check_jargon=not args.no_jargon_check)
    out_str = json.dumps(report, indent=2) + "\n"
    if args.out:
        Path(args.out).write_text(out_str, encoding="utf-8")
    print(out_str)


if __name__ == "__main__":
    main()
