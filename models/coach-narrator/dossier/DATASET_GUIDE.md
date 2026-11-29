# Dataset Guide: Building a Better Training Set for `coach-narrator`

This guide defines the exact schemas, concrete JSONL examples, data-source ideas, quality rules, and high-leverage gaps to target when collecting new data to train `Llama-3.2-3B-coach-dossier-v4+`.

Our `v3` model reached **97.5% deterministic truth** and **93.25% blind win rate vs template** on 200 held-out moments using 1,800 Lichess game/tactic dossiers distilled from a 20B teacher. The single biggest lever to make `v4` sound even more like a real human chess coach — especially on **positional mistakes, endgame technique, opening principles, and natural chess prose** — is **richer, better-balanced data**.

---

## 1. Where New Data Helps the Model Most (Target Gaps)

If you are querying or curating new data sources, prioritize these 6 under-represented categories:

| Gap | Current Share in `v3` | Target Share for `v4` | Why it makes the coach much better |
|---|---:|---:|---|
| **1. Positional / Strategic Mistakes** | ~12% | **25%** | Weak squares, bad trades, misplaced pieces, pawn breaks, king safety, and open files where no immediate tactic wins a piece. |
| **2. Human-Annotated Master / Coach Notes** | 0% | **15–25%** | Real coaches explain *plans*, *prophylaxis*, and *why a move feels natural* far better than synthetic teacher distillations. |
| **3. Practical vs Sharp Splits** | 6% | **15%** | Positions where Stockfish #1 is computer-only (`<8%` human play rate) but a clean, practical club move keeps an equal/winning position. |
| **4. Opponent-Move Coaching (POV)** | 0% | **10%** | Teaching the player how to recognize and punish an opponent's mistake (*"Their move Bxf6 is a mistake because..."*). |
| **5. Endgame Technique** | ~9% | **15%** | King activity, opposition, passed pawns, rook behind the passed pawn, lucena/philidor ideas, pawn races. |
| **6. Defensive / Saving Lines (Polarity)** | ~5% | **10%** | Positions where the best move *still loses a pawn or stays slightly worse* (`[loses a pawn]` while stopping checkmate) — directly fixes the rare `wins`/`loses` sign-flip edge case observed in `v3`. |

**Recommended dataset scale for `v4`:**
- **Train:** `4,000 – 8,000` unique games (strictly disjoint `game_id` from held-out)
- **Held-out Eval:** `300 – 500` unique games stratified across every moment type above (including a dedicated **50-moment human-coach gold subset** and **50-moment positional subset**)

---

## 2. The 4 Schemas You Need (with Concrete Examples)

Depending on how much enrichment you want to do yourself vs letting `dossier/build_dataset.py` run Stockfish + Maia-3 + `puzzle-themes`, you can feed data into **any of four layers**:

```text
Layer A: Raw Moments (JSONL)              ──► Easiest to query! Just FEN + played move + rating + game_id.
   │                                          Our pipeline runs Stockfish 18 + Maia-3 + puzzle-themes automatically.
   ▼
Layer B: Human-Annotated Moments (JSONL)  ──► Best for quality! Raw moment + human coach's prose/plan note.
   │                                          Used to guide teacher rewriting so real coaching concepts survive truth filtering.
   ▼
Layer C: Enriched Coaching Dossier (JSONL)──► Full deterministic input object fed into prompt rendering & truth checking.
   │
   ▼
Layer D: SFT & DPO Training Files (JSONL) ──► Direct inputs to `finetune.py` (SFT) and `hillclimb_tools.py finetune-dpo` (DPO).
```

---

### Layer A — Raw Moment Input Schema (`raw-moments.jsonl`)

**Use this schema if you are querying PGNs, Lichess APIs, Chess.com open archives, or puzzle databases.** You only need the position, move played, rating, and provenance — our local pipeline (`Stockfish 18` + `Maia-3 23M` + gated `puzzle-themes` + `heuristics.py`) enriches the rest deterministically.

#### Required Fields

| Field | Type | Constraints / Notes |
|---|---|---|
| `id` | `string` | Globally unique ID, e.g. `"lichess-study:AbCd12:ply24"` or `"game:Kv9EDVeV:27b"`. **Never** start with `"course:"` for published open datasets. |
| `game_id` | `string` | Canonical game identifier (used for **strict train/heldout splitting** — zero `game_id` overlap allowed across splits!). |
| `split` | `"train" \| "heldout"` | Optional if you want the pipeline to split deterministically by `game_id`, or explicit (`"train"` / `"heldout"`). |
| `moment_type` | `enum` | One of: `"missed_tactic"`, `"game_blunder"`, `"practical_choice"`, `"good_find"`, `"positional_mistake"`, `"endgame_technique"`, `"defensive_save"`, `"opponent_mistake"`. |
| `fen` | `string` | **Position BEFORE `played_uci` is played** (valid 6-field FEN). |
| `played_uci` | `string` | Legal move in UCI format (`"e2e4"`, `"e7e8q"`, `"e1g1"`). |
| `player_rating` | `integer` | Mover's approximate rating (clamped `1000..2200`). |
| `is_player_move` | `boolean` | `true` if coaching the mover on their own move; `false` if explaining the opponent's move to the player. |
| `source` | `string` | URL or canonical dataset identifier. |
| `licence` | `string` | Must be an open/compatible licence (`"CC0 1.0"`, `"CC BY-SA 4.0"`, `"Public Domain"`) for published weights. |
| `attribution` | `string` | Author/source credit string (required for CC BY-SA sources like Chess Stack Exchange or Wikibooks). |

#### Optional Fields
- `setup_uci` (`string | null`): Opponent's previous move in UCI (improves `puzzle-themes` accuracy).
- `pgn_context` (`string | null`): Last 4–6 moves before `fen` (helpful for opening/plan context).
- `human_tags` (`string[]`): Known human concepts (e.g. `["bad bishop", "outpost", "prophylaxis", "opposition"]`).

#### Concrete Example (`raw-moments.jsonl`)

```json
{
  "id": "lichess-rapid:KRVaEHCJ:ply51",
  "game_id": "KRVaEHCJ",
  "split": "train",
  "moment_type": "game_blunder",
  "fen": "r2r2k1/pp3p2/2p1pP1p/3qB1p1/3P3n/5P1P/1PR3P1/3QR1K1 b - - 0 26",
  "setup_uci": "c1c2",
  "played_uci": "a7a5",
  "player_rating": 1700,
  "is_player_move": true,
  "human_tags": ["prophylaxis", "pawn break", "king safety"],
  "source": "https://database.lichess.org/standard/lichess_db_standard_rated_2026-10.pgn.zst",
  "licence": "CC0 1.0",
  "attribution": "Lichess rated game database (CC0 1.0)"
}
```

```json
{
  "id": "endgame-study:rook-behind-pawn:04",
  "game_id": "study-rook-endgames-04",
  "split": "train",
  "moment_type": "endgame_technique",
  "fen": "8/p7/8/1P6/8/1k6/1R6/5K2 w - - 0 42",
  "setup_uci": "b4b3",
  "played_uci": "b2b1",
  "player_rating": 1400,
  "is_player_move": true,
  "human_tags": ["rook behind passed pawn", "king activity"],
  "source": "https://lichess.org/study/example-open-study",
  "licence": "CC BY-SA 4.0",
  "attribution": "Lichess public study author"
}
```

---

### Layer B — Human-Annotated Moment Schema (`human-annotated.jsonl`)

**Use this schema whenever you pull annotated games, Lichess studies with comments (`{ ... }`), Chess Stack Exchange Q&As, or Wikibooks chapters.**

Why this is gold: instead of asking a teacher LLM to invent chess intuition from scratch, we give the teacher **both** the verified Coaching Dossier (ground truth for all moves/squares/tactics) **and** the human coach's strategic explanation (`human_note`, `strategic_theme`, `habit_hint`). Every output still passes our strict deterministic truth checker (`eval_narrator.py`) so zero unverified moves or hallucinations enter SFT.

#### Additional Fields on Top of Layer A

| Field | Type | Notes |
|---|---|---|
| `human_note` | `string` | Raw human annotation or coach comment explaining *why* the move works or fails (cleaned of PGN glyphs like `[%eval ...]`, `[%clk ...]`). |
| `strategic_theme` | `string \| null` | Plain-English chess concept (never camelCase!), e.g. `"trading off a bad bishop"`, `"fighting for the d5 outpost"`, `"creating luft"`. |
| `habit_hint` | `string \| null` | Optional reusable coaching habit, e.g. `"Before pushing a flank pawn, check whether your opponent has a central pawn break."` |
| `annotator_tier` | `"titled" \| "coach" \| "study" \| "community"` | Helps weight higher-quality human commentary during sampling. |

#### Concrete Example (`human-annotated.jsonl`)

```json
{
  "id": "cse:q44812:ply34",
  "game_id": "cse-44812",
  "split": "train",
  "moment_type": "positional_mistake",
  "fen": "r2q1rk1/pp2bppp/2n1pn2/2pp4/3P1B2/2PBPN2/PP3PPP/RN1Q1RK1 w - - 2 9",
  "setup_uci": "b8c6",
  "played_uci": "d4c5",
  "player_rating": 1500,
  "is_player_move": true,
  "human_note": "Capturing on c5 too early releases all central tension and develops Black's dark-squared bishop for free to c5 with tempo. Keeping the tension with Nbd2 or h3 preserves White's space and forces Black to solve the bishop's development on their own.",
  "strategic_theme": "maintaining central tension instead of helping the opponent develop",
  "habit_hint": "Before capturing a pawn in the opening, ask whether the recapture improves your opponent's worst-placed piece.",
  "annotator_tier": "coach",
  "source": "https://chess.stackexchange.com/questions/44812",
  "licence": "CC BY-SA 4.0",
  "attribution": "Chess Stack Exchange contributor (CC BY-SA 4.0)"
}
```

---

### Layer C — Enriched Coaching Dossier Schema (`dossiers-train.jsonl` / `dossiers-heldout.jsonl`)

This is the exact deterministic JSON produced by `dossier/build_dataset.py` (and in TypeScript by `chess/src/services/review/dossier.ts`). Our truth verifier (`eval_narrator.py`) validates every narration strictly against this object.

#### Key Design Rules
- **Zero raw centipawns or win% numbers** in rendered text.
- **Humanized chess vocabulary only** in `themes` and `triggers` (e.g. `"a loose piece"`, `"a discovered attack"`, `"back-rank mate"` — never camelCase like `"hangingPiece"`).
- **Exact forcedness** on opponent replies:
  - `"only legal move"` — strictly when `legal_moves == 1`
  - `"one of N legal answers, not forced"` — when in check with `N > 1`
  - `false` — not in check / not forced
- **Settled material outcomes** in `how_it_ends`: extends past recaptures so trades settle (`"wins a queen for a knight"`, `"loses a pawn"`, `"allows checkmate"`, `"keeps the balance"`).

#### Concrete Example (`dossiers-train.jsonl`)

```json
{
  "id": "game:Kv9EDVeV:black",
  "game_id": "Kv9EDVeV",
  "split": "train",
  "moment_type": "game_blunder",
  "fen": "4r2k/pp2r1pp/5q2/1QP1nP2/8/2P5/P2B3P/4R2K b - - 6 27",
  "you_play": "Black",
  "your_opponent_plays": "White",
  "is_player_move": true,
  "player_rating": 1100,
  "next_band": 1400,
  "move_played": "Nf3",
  "grade": "a blunder",
  "board_scan": {
    "side_to_move": "Black",
    "opponent": "White",
    "phase": "middlegame",
    "material_diff": 4,
    "imbalances": [],
    "triggers": [
      "your rook on e8 is under-defended",
      "your knight on e5 is under-defended",
      "their pawn on f5 is hanging",
      "your king on h8 is vulnerable on the back rank"
    ]
  },
  "opponent_threat": null,
  "played_refutation": {
    "reply": "Qxe8+",
    "line": [
      { "ply": 2, "by": "White", "move": "Qxe8+", "uci": "b5e8", "piece": "queen", "from": "b5", "to": "e8", "captures": "rook", "check": true, "forced": false },
      { "ply": 3, "by": "Black", "move": "Rxe8", "uci": "e7e8", "piece": "rook", "from": "e7", "to": "e8", "captures": "queen" },
      { "ply": 4, "by": "White", "move": "Rxe8+", "uci": "e1e8", "piece": "rook", "from": "e1", "to": "e8", "captures": "rook", "check": true, "forced": false },
      { "ply": 5, "by": "Black", "move": "Qf8", "uci": "f6f8", "piece": "queen", "from": "f6", "to": "f8" },
      { "ply": 6, "by": "White", "move": "Rxf8#", "uci": "e8f8", "piece": "rook", "from": "e8", "to": "f8", "captures": "queen", "mate": true, "forced": false, "tactic": ["back-rank mate"] }
    ],
    "how_it_ends": "allows checkmate",
    "themes": ["a back-rank mate", "an x-ray attack"]
  },
  "tempting_trap": null,
  "recommendation": {
    "best": {
      "move": "a6",
      "uci": "a7a6",
      "line": [
        { "ply": 1, "by": "Black", "move": "a6", "uci": "a7a6", "piece": "pawn", "from": "a7", "to": "a6" },
        { "ply": 2, "by": "White", "move": "Qe2", "uci": "b5e2", "piece": "queen", "from": "b5", "to": "e2", "forced": false, "tactic": ["pin: pins the knight on e5 to the rook on e7"] },
        { "ply": 3, "by": "Black", "move": "Ng4", "uci": "e5g4", "piece": "knight", "from": "e5", "to": "g4" },
        { "ply": 4, "by": "White", "move": "Qxg4", "uci": "e2g4", "piece": "queen", "from": "e2", "to": "g4", "captures": "knight", "forced": false },
        { "ply": 5, "by": "Black", "move": "Rxe1+", "uci": "e7e1", "piece": "rook", "from": "e7", "to": "e1", "captures": "rook", "check": true },
        { "ply": 6, "by": "White", "move": "Bxe1", "uci": "d2e1", "piece": "bishop", "from": "d2", "to": "e1", "captures": "rook", "answers_the_check": "one of 3 legal answers, not forced" },
        { "ply": 7, "by": "Black", "move": "Rxe1+", "uci": "e8e1", "piece": "rook", "from": "e8", "to": "e1", "captures": "bishop", "check": true }
      ],
      "how_it_ends": "wins a bishop for a knight",
      "themes": ["a discovered attack", "a deflection", "a sacrifice"],
      "playability_current_band": "computer_only",
      "how_common_current_band": "an occasional choice",
      "how_common_next_band": "an occasional choice",
      "is_critical_only_move": false
    },
    "practical_current_band": {
      "move": "Qxf5",
      "uci": "f6f5",
      "line": [
        { "ply": 1, "by": "Black", "move": "Qxf5", "uci": "f6f5", "piece": "queen", "from": "f6", "to": "f5", "captures": "pawn" },
        { "ply": 2, "by": "White", "move": "Qf1", "uci": "b5f1", "piece": "queen", "from": "b5", "to": "f1", "forced": false },
        { "ply": 3, "by": "Black", "move": "Qd7", "uci": "f5d7", "piece": "queen", "from": "f5", "to": "d7" },
        { "ply": 4, "by": "White", "move": "Bg5", "uci": "d2g5", "piece": "bishop", "from": "d2", "to": "g5", "forced": false }
      ],
      "how_it_ends": "wins a pawn",
      "playability_current_band": "findable",
      "how_common_current_band": "a natural club-level move"
    }
  },
  "band_guidance": {
    "current_band": 1100,
    "next_band": 1400,
    "played_commonality": "a common choice",
    "best_move_playability": "computer_only",
    "advice_type": "practical_vs_sharp",
    "current_band_goal": "play the solid, practical move Qxf5 for a clean game",
    "next_band_goal": "consider the sharper a6 when you calculate the tactics clearly"
  },
  "source": "https://database.lichess.org/standard/lichess_db_standard_rated_2026-10.pgn.zst",
  "licence": "CC0 1.0, database.lichess.org",
  "attribution": "Lichess rated game database (CC0 1.0)"
}
```

---

### Layer D — Direct SFT & DPO Training Schemas (`sft.jsonl` & `dpo.jsonl`)

If you also want to author or curate gold coaching targets directly (e.g. from human annotations or Best-of-K distillation), these are the exact schemas consumed by `review-writer/finetune.py` and `dossier/hillclimb_tools.py finetune-dpo`.

#### D1. SFT Row (`sft.jsonl`)
Every `target` **must** pass `check_dossier_narration(target, dossier) == []` (zero hallucinated moves/squares/pieces/forcedness/motifs, 55–95 words, plain prose, natural chess vocabulary, zero raw scores or markdown).

```json
{
  "id": "game:Kv9EDVeV:black",
  "moment_type": "game_blunder",
  "player_rating": 1100,
  "messages": [
    {
      "role": "system",
      "content": "You are a sharp, encouraging chess coach inside a training app explaining one critical moment to a club player. Every fact in the Coaching Dossier below is already verified: turn those facts into memorable, human chess coaching, never a dry move list..."
    },
    {
      "role": "user",
      "content": "Coaching Dossier:\nSide to move: Black (club level ~1100). Phase: middlegame.\nMove played: Nf3, a blunder (a common choice).\nMaterial: you are up 4 points.\nKey board clues: your rook on e8 is under-defended, your knight on e5 is under-defended, their pawn on f5 is hanging, your king on h8 is vulnerable on the back rank.\nWhy Nf3 fails: Qxe8+ takes rook -> Rxe8 takes queen -> Rxe8+ takes rook -> Qf8 -> Rxf8# takes queen back-rank mate [allows checkmate] (motif: a back-rank mate, an x-ray attack).\nBest move: a6: a6 -> Qe2 pin: pins the knight on e5 to the rook on e7 -> Ng4 -> Qxg4 takes knight -> Rxe1+ takes rook -> Bxe1 (one of 3 legal answers, not forced) takes rook -> Rxe1+ takes bishop [wins a bishop for a knight] (motif: a discovered attack, a deflection, a sacrifice).\nPractical alternative: Qxf5 (a natural club-level move): Qxf5 takes pawn -> Qf1 -> Qd7 -> Bg5 [wins a pawn].\nCoaching focus: play the solid, practical move Qxf5 for a clean game. Ambitious upgrade: consider the sharper a6 when you calculate the tactics clearly."
    }
  ],
  "target": "Notice first that your rook on e8 is under-defended and your king on h8 is vulnerable on the back rank. Moving the knight with Nf3 drops the e8 rook to Qxe8+, leading to Rxe8+ and a back-rank mate with Rxf8#. For a clean, practical game, Qxf5 grabs the hanging pawn while keeping your king and back rank completely safe, whereas the sharper a6 starts a tactical sequence winning a bishop for a knight. Before pulling a defender away from the center, always check your back-rank safety.",
  "source": "https://database.lichess.org/standard/lichess_db_standard_rated_2026-10.pgn.zst",
  "licence": "CC0 1.0, database.lichess.org",
  "attribution": "Lichess rated game database (CC0 1.0)"
}
```

#### D2. DPO Preference Pair (`dpo.jsonl`)
Pairs a **0-miss, natural chess-vocabulary coaching note** (`chosen`) against a **realistic failure** (`rejected`) — such as false forcedness, material-polarity flip (`wins` vs `loses`), jargon leak (`next band`, `hangingPiece`), misplaced tactic, or robotic move-dumping.

```json
{
  "id": "dpo-jargon:game:Kv9EDVeV:black",
  "prompt": [
    { "role": "system", "content": "..." },
    { "role": "user", "content": "Coaching Dossier:\n..." }
  ],
  "chosen": [
    {
      "role": "assistant",
      "content": "Notice first that your rook on e8 is under-defended and your king on h8 is vulnerable on the back rank. Moving the knight with Nf3 drops the e8 rook to Qxe8+, leading to Rxe8+ and a back-rank mate with Rxf8#. For a clean, practical game, Qxf5 grabs the hanging pawn while keeping your king and back rank completely safe, whereas the sharper a6 starts a tactical sequence winning a bishop for a knight. Before pulling a defender away from the center, always check your back-rank safety."
    }
  ],
  "rejected": [
    {
      "role": "assistant",
      "content": "First notice your rook on e8 is outnumbered and your king on h8 is weak on the back rank. Your move Nf3 forces Qxe8+ and back-rank mate. At your current band play Qxf5, and in the next band play a6 using discoveredAttack. Always check for hangingPieces before moving."
    }
  ]
}
```

---

## 3. Recommended Open Data Sources You Can Query

All sources below are open/permissive so weights trained on them can be published cleanly:

| Source | Licence | Best For | How to Query / Extract |
|---|---|---|---|
| **Lichess Standard Rated PGNs** (`database.lichess.org`) | CC0 1.0 | Game blunders, practical-vs-sharp splits, endgames, defensive saves, opponent mistakes | Stream `.pgn.zst`, filter `Rapid`/`Classical` `1000–2100`, sample non-tactical positional inaccuracies (`loss 6–15%`) and endgames (`non-pawn material <= 22`). |
| **Lichess Puzzles with Games** (`Lichess/chess-puzzles-with-games` on HF) | CC0 1.0 | Missed tactics & good finds across rare motifs | Query by `themes` (oversample rare motifs like `interference`, `zugzwang`, `clearance`, `intermezzo`, `quietMove` in true tactical contexts). |
| **Lichess Public Annotated Studies** (`lichess.org/api/study/{id}.pgn`) | User-published / check study licence | **Layer B human commentary** on plans, openings, endgames, and classic games | Export PGN with `comments=true`, extract `{ ... }` comments `>= 80` chars attached to a move, strip `[%cal ...]`, `[%csl ...]`, `[%eval ...]`. |
| **Chess Stack Exchange Dump** (`archive.org` / Stack Exchange API) | CC BY-SA 4.0 | **Layer B strategic Q&A** ("Why is ... bad here?", "What is the plan?") | Query accepted answers with score `>= 5` containing a FEN block and move explanation; keep `source` URL & attribution. |
| **Wikibooks — Chess Opening Theory** | CC BY-SA 4.0 | Opening principles & typical plans/mistakes | Parse move trees + prose paragraphs explaining opening goals (center control, development, pawn breaks). |
| **Lichess Broadcasts & Master Annotated PGNs** (open/PD collections) | CC0 / Public Domain | High-level strategic plans & endgame technique | Filter for games with human text annotations (not pure engine evaluations). |

> **Data & Copyright Rule (`CLAUDE.md`):** Never scrape or include paid courses (e.g. Chessable, Chess.com paid lessons, copyrighted books) or private user games in any dataset uploaded to Colab or used to train published weights. Always verify every row carries `source`, `licence`, and `attribution`, and run `python scripts/check_private.py`.

---

## 4. Quality & Anti-Leakage Checklist Before Training

1. **Strict `game_id` isolation:** Assert `set(train_game_ids) & set(heldout_game_ids) == set()`. Never put two plies from the same game into opposite splits.
2. **Rating & phase stratification:** Spread across `1000–2100` Elo and `opening` (15%), `middlegame` (65%), `endgame` (20%).
3. **Vocabulary hygiene:**
   - Zero raw camelCase motif names (`hangingPiece`, `backRankMate`, `discoveredAttack`)
   - Zero ML/system jargon (`current band`, `next band`, `your band`, `dossier`, `Stockfish`, `Maia`)
   - Zero centipawns (`+1.45`), win percentages (`15%`), or markdown formatting (`**`, bullet lists)
4. **Correct perspective (`is_player_move`):** When `is_player_move == false`, verify the narration uses `"Their move ..."` and frames the follow-up for the player rather than calling the opponent's blunder `"Your move ..."`.
5. **Polarity verification (for `v4`):** Add negative DPO examples where a defensive best move has `how_it_ends: "loses a pawn"` (while stopping checkmate) and `rejected` falsely claims `"wins a pawn"`.
6. **Hard truth-gate pass:** Every `sft.jsonl` target and `dpo.jsonl` `chosen` completion must return `[]` (0 misses) from:

```bash
PYTHONPATH=models/coach-narrator .venv/bin/python -m dossier.eval_narrator \
  --dossiers data/corpus/coach-dossier-v4/dossiers-train.jsonl \
  --texts data/corpus/coach-dossier-v4/sft-v4.jsonl
```

---

## 5. How Your New Data Plugs Straight into Our Pipeline

1. **Drop your queried Layer A (`raw-moments.jsonl`) or Layer B (`human-annotated.jsonl`) file** into `data/corpus/coach-dossier-v4/`.
2. **Enrich locally** with Stockfish 18 + Maia-3 23M + gated `puzzle-themes` + deterministic heuristics to produce `dossiers-train.jsonl`, `dossiers-heldout.jsonl`, and `prompts-*-v2.jsonl`.
3. **Train & hillclimb on Colab GPU** using `models/coach-narrator/colab/train_dossier.sh`:
   - Best-of-4 teacher sampling (conditioned on `human_note` when present!)
   - Strict 0-miss truth + natural-vocabulary + pedagogical-coverage filtering (`select-sft`)
   - Rank-32 LoRA SFT → On-policy + off-policy mistake mining (`mine-dpo`) → SFT-anchored LoRA DPO (`finetune-dpo`)
   - Independent third-family blind judge (`Qwen/Qwen3-14B-FP8` or `Qwen3-30B-A3B-FP8`) with `same-text >= 90%` and `decoy <= 25%` controls!
