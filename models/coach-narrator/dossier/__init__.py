"""Multi-model, pedagogy-grounded Coaching Dossier pipeline for the coach narrator.

Combines:
- Deterministic board & line heuristics (``heuristics.py``), grounded in
  Calculation (Burger Technique, Reciprocal Thinking) and How to Create Attacks
  (attackers vs defenders, pawn hooks, opposite-side castling, prophylaxis).
- Stockfish 18 MultiPV + refutation + flipped-turn threat search (``models_bridge.py``).
- Maia-3 23M multi-band human playability & current-band vs next-band recommendations.
- Gated ``puzzle-themes`` (``transformer-medium-hand-solution-quadruple``, 0.9970 AP)
  motif classification for tactical lines.
- Compact zero-centipawn Coaching Dossier + truth & pedagogical eval suite
  (``dossier.py``, ``eval_narrator.py``).
"""
