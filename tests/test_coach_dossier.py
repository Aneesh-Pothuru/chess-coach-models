"""Unit tests for the multi-model Coaching Dossier pipeline and deterministic truth checker."""

from __future__ import annotations

import sys
from pathlib import Path

import chess

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "models" / "coach-narrator"))

from dossier.dossier import assemble_dossier, dossier_to_messages, render_dossier_text
from dossier.eval_narrator import check_dossier_narration, pedagogical_coverage
from dossier.heuristics import hanging_and_loose, position_scan, static_exchange_eval, template_narration, walk_line


def test_heuristics_hanging_loose_and_back_rank():
    # White rook on e1, Black king boxed on g8 behind f7/g7/h7, Black bishop undefended on c5.
    fen = "6k1/5ppp/8/2b5/8/8/5PPP/4R1K1 w - - 0 1"
    board = chess.Board(fen)
    hanging, loose = hanging_and_loose(board)
    assert any(l["piece"] == "bishop" and l["square"] == "c5" for l in loose)
    scan = position_scan(fen)
    assert scan["opp_king"]["back_rank_weak"] is True
    assert any("back rank" in t for t in scan["triggers"])


def test_walk_line_forcedness_and_exchange_cost():
    # Classic back-rank mate: 1. Re8# is checkmate!
    fen = "6k1/5ppp/8/8/8/8/5PPP/4R1K1 w - - 0 1"
    story = walk_line(fen, ["e1e8"])
    assert story["how_it_ends"] == "delivers checkmate"
    assert story["line"][0]["mate"] is True
    assert "back-rank mate" in story["line"][0].get("tactic", [])

    # Unequal trade: queen captures rook, pawn recaptures -> explicit exchange cost!
    fen2 = "6k1/5ppp/8/4r3/8/8/4QPPP/6K1 w - - 0 1"
    story2 = walk_line(fen2, ["e2e5"])
    assert story2["how_it_ends"] == "wins a rook"
    assert static_exchange_eval(chess.Board(fen2), chess.E5, chess.WHITE) == 5


def test_dossier_assembly_and_truth_checker():
    fen = "r1bqkb1r/pppp1ppp/2n2n2/4p2Q/2B1P3/8/PPPP1PPP/RNB1K1NR w KQkq - 4 4"
    sf = {
        "lines": [
            {"move": "h5f7", "pv": ["h5f7"], "cp": None, "mate": 1, "win": 100.0},
            {"move": "g1f3", "pv": ["g1f3", "f6h5"], "cp": -50, "mate": None, "win": 45.0},
        ],
        "best_win": 100.0,
        "forcing_margin": 55.0,
        "played": {"move": "g1f3", "pv": ["g1f3", "f6h5"], "cp": -50, "mate": None, "win": 45.0, "rank": 2},
        "played_loss": 55.0,
        "extras": [],
        "threat": None,
    }
    maia_cur = {"top": [{"uci": "h5f7", "san": "Qxf7#", "prob": 0.45}], "policy": {"h5f7": 0.45, "g1f3": 0.25}, "human_score_pct": 85.0}
    maia_nxt = {"top": [{"uci": "h5f7", "san": "Qxf7#", "prob": 0.85}], "policy": {"h5f7": 0.85, "g1f3": 0.05}, "human_score_pct": 95.0}

    d = assemble_dossier(
        moment_id="test:1",
        game_id="test",
        split="heldout",
        moment_type="missed_tactic",
        fen=fen,
        player_rating=1200,
        move_played_uci="g1f3",
        sf=sf,
        maia_cur=maia_cur,
        maia_next=maia_nxt,
        line_playability={"h5f7": "intuitive", "g1f3": "intuitive"},
        best_themes=[{"tag": "attackingF2F7", "word": "attack on f7", "prob": 0.95}],
        refutation_themes=[],
        source="test",
        licence="CC0 1.0",
    )
    assert d is not None
    msgs = dossier_to_messages(d, version=1)
    assert len(msgs) == 2
    assert "Coaching Dossier:" in msgs[1]["content"]
    assert "cp" not in render_dossier_text(d).lower()

    # Valid coaching text passes truth check and scores high coverage!
    good = (
        "Notice first that your queen on h5 and bishop on c4 both target f7. "
        "Developing with Nf3 is a blunder because Black answers Nxh5 and wins your queen. "
        "Instead, Qxf7# delivers checkmate immediately by attacking f7. "
        "Next time, always scan checks and captures on weak squares near the king before developing quietly."
    )
    assert check_dossier_narration(good, d) == []
    cov = pedagogical_coverage(good, d)
    assert cov["mentions_refutation"] is True
    assert cov["mentions_better"] is True
    assert cov["mentions_habit"] is True

    # Hallucinated move fails truth check.
    bad_move = good + " You could also try Bd5 later."
    assert any("move" in m for m in check_dossier_narration(bad_move, d))

    # Hallucinated forcedness fails truth check.
    bad_forced = "Nf3 forces Nxh5, winning your queen. Better is Qxf7# for checkmate. Next time scan checks first."
    assert any("forced" in m for m in check_dossier_narration(bad_forced, d))

    # Raw engine score leak fails truth check.
    bad_score = "Nf3 drops +4.50 pawns and loses 55%. Qxf7# is checkmate. Next time check captures first."
    assert any("score" in m for m in check_dossier_narration(bad_score, d))

    # Deterministic template passes truth check.
    tmpl = template_narration(d)
    assert check_dossier_narration(tmpl, d) == []


def test_prompt_v3_jargon_pov_and_polarity_checks():
    fen = "r1bqkb1r/pppp1ppp/2n2n2/4p2Q/2B1P3/8/PPPP1PPP/RNB1K1NR w KQkq - 4 4"
    sf = {
        "lines": [
            {"move": "h5f7", "pv": ["h5f7"], "cp": None, "mate": 1, "win": 100.0},
            {"move": "g1f3", "pv": ["g1f3", "f6h5"], "cp": -50, "mate": None, "win": 45.0},
        ],
        "best_win": 100.0,
        "forcing_margin": 55.0,
        "played": {"move": "g1f3", "pv": ["g1f3", "f6h5"], "cp": -50, "mate": None, "win": 45.0, "rank": 2},
        "played_loss": 55.0,
        "extras": [],
        "threat": None,
    }
    maia_cur = {"top": [{"uci": "h5f7", "san": "Qxf7#", "prob": 0.45}], "policy": {"h5f7": 0.45, "g1f3": 0.25}, "human_score_pct": 85.0}
    maia_nxt = {"top": [{"uci": "h5f7", "san": "Qxf7#", "prob": 0.85}], "policy": {"h5f7": 0.85, "g1f3": 0.05}, "human_score_pct": 95.0}

    d_opp = assemble_dossier(
        moment_id="test:opp",
        game_id="test",
        split="heldout",
        moment_type="missed_tactic",
        fen=fen,
        player_rating=1300,
        move_played_uci="g1f3",
        sf=sf,
        maia_cur=maia_cur,
        maia_next=maia_nxt,
        line_playability={"h5f7": "intuitive", "g1f3": "intuitive"},
        best_themes=[{"tag": "hangingPiece", "word": "hangingPiece", "prob": 0.90}],
        refutation_themes=[],
        source="test",
        licence="CC0 1.0",
        is_player_move=False,
    )
    assert d_opp is not None
    txt_v3 = render_dossier_text(d_opp, version=3)
    assert "Side to move: White (opponent)" in txt_v3
    assert "next band" not in txt_v3.lower()
    assert "hangingPiece" not in txt_v3
    assert "loose piece" in txt_v3

    # Template passes cleanly on opponent POV without jargon!
    assert check_dossier_narration(template_narration(d_opp), d_opp) == []

    # Jargon leak & wrong POV get caught!
    bad_jargon = (
        "White's move Nf3 is a blunder because Nxh5 wins the queen. "
        "At the next band, Qxf7# delivers checkmate using hangingPiece. "
        "Next time, scan loose pieces and checks around the king before moving."
    )
    j_misses = check_dossier_narration(bad_jargon, d_opp)
    assert any("jargon" in m for m in j_misses)

    bad_pov = (
        "Your move Nf3 is a blunder because Black replies Nxh5 and wins the queen. "
        "Instead, Qxf7# delivers checkmate right away. "
        "Next time, scan checks and loose pieces before developing."
    )
    p_misses = check_dossier_narration(bad_pov, d_opp)
    assert any("POV" in m for m in p_misses)

    # Defensive polarity flip check.
    d_def = dict(d_opp)
    d_def["is_player_move"] = True
    d_def["recommendation"] = {
        "best": {
            "move": "Nf3",
            "uci": "g1f3",
            "line": [{"ply": 1, "by": "White", "move": "Nf3", "uci": "g1f3", "piece": "knight", "from": "g1", "to": "f3"}],
            "how_it_ends": "loses a pawn",
            "themes": [],
        },
        "practical_current_band": None,
    }
    bad_pol = (
        "Notice the loose piece on h5 before committing. "
        "Playing Nf3 wins a pawn and keeps the position clean against Black's counterplay. "
        "Next time, always scan checks and captures before choosing your move."
    )
    assert any("polarity" in m for m in check_dossier_narration(bad_pol, d_def))
