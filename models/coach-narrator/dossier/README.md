# Coaching Dossier Narrator (`coach-dossier`)

A general-purpose chess coaching narrator built on a **multi-step specialist-to-LLM architecture**: deterministic board heuristics, **Stockfish 18**, **Maia-3 (23M)** across rating bands, and our trained **`puzzle-themes`** transformer (`0.9970` AP) compute every chess fact first into a zero-centipawn **Coaching Dossier**, and a Workers-AI-compatible **Llama 3.2 3B Instruct** LoRA adapter turns that dossier into concise, level-appropriate coaching prose.

Across **350 leak-free held-out moments** (`150` strictly group-disjoint Chessable calculation/attack study positions + `200` game-disjoint Lichess game/tactic/endgame moments, including `53` opponent-move POV cases), **`Llama-3.2-3B-coach-dossier-v4`** (Prompt `v3`, Best-of-4 SFT + on/off-policy DPO, `70 MB` Workers-AI-compatible LoRA) reaches **`95.43%` (`334/350`)** under strict Truth Gate `v2` (enforcing zero jargon leaks, accurate opponent-move POV, and material-polarity fidelity alongside zero hallucinated moves/squares/forcedness), up from `32.0%` (`v3` native Prompt `v2`), `86.29%` (`v3` on Prompt `v3`), and `58.0%` (base `Llama-3.2-3B`). Under an independent third-family blind judge (`Qwen/Qwen3-14B-FP8`, `2,450/2,450` parsed, `100%` sanity controls passed), **`v4`** achieves the highest overall rubric score (`0.9196`, `100%` `band_fit`, `100%` `clarity`, lowest false+unsupported claims of any LLM) and wins **`80.95%`** (`[77.4%, 84.3%]`) head-to-head against `v3` native (`85.91%` on study positions), **`63.99%`** (`[59.8%, 68.0%]`) against `v3` even when `v3` is given Prompt `v3`, **`97.86%`** (`[96.7%, 98.9%]`) against `code-template`, and **`93.00%`** (`[90.7%, 95.1%]`) against base `Llama-3.2-3B`.

*(Earlier `v1`→`v3` progression on the 200-moment `dossier-data-v1` benchmark lifted truthfulness from `6.5%` to `97.5%` (`195/200`), `93.25%` vs template.)*

---

## 1. Coaching Pedagogy Research

Research into chess instruction pedagogy and tournament training manuals highlights four recurring gaps in naive engine-to-LLM explanations:

1. **Calculate-first, notice-visually-first:** Strong coaches teach players *what visual clue should have triggered calculation* before naming moves — hanging pieces (attackers > defenders), unprotected/loose pieces (0 defenders), pins, weak back ranks, pawn hooks near a castled king, and opponent free-move threats.
2. **Concrete refutation (Reciprocal Thinking):** Naming "blunder" or "-3.4" teaches nothing. Coaches show the opponent's exact reply and settled consequence, and diagnose what defensive resource refutes a tempting move.
3. **Rating-band fit (Practical vs Sharp):** A 1200 player does not improve by memorizing a 6-ply computer-only sacrifice when a natural, solid move keeps an equal/winning position. Good coaches distinguish a **current-band practical choice** from the **next-band sharper upgrade**, and warn about common traps at the player's band.
4. **Actionable, position-tied habits:** Explanations close with one specific mental habit tied directly to the moment (not a generic slogan) in 3–4 crisp sentences (~70–95 words) with zero raw centipawns or percentages.

---

## 2. Multi-Step Specialist Architecture

The language model **never calculates chess**. Every fact is computed deterministically before prompting:

```text
FEN + move_played + player_rating
  │
  ├──► 1. Deterministic Board Heuristics (heuristics.py)
  │       • Static Exchange Evaluation (SEE): hanging vs unprotected/loose pieces (excl. unmoved corner rooks)
  │       • Absolute pins & ray pins/skewers (pieces only, zero pawn-pin noise)
  │       • King safety: escape squares, back-rank weakness, king-ring attackers vs defenders, pawn hooks, castling geometry
  │       • Imbalances: material diff, bishop pair, passed pawns, undeveloped minors
  │       • Deterministic line walker: extends past recaptures, settled exchange costs ("wins X for Y"),
  │         exact forcedness ("only legal move" vs "answers_the_check" vs False), ply-linked tactics & sacrifices
  │
  ├──► 2. Stockfish 18 (models_bridge.py — StockfishAnalyzer)
  │       • Deterministic 1-thread MultiPV=4 (150k nodes)
  │       • Played-move refutation PV (with automatic reply lookup if TT returns 1-ply PV)
  │       • Flipped-turn opponent free-move threat check (prophylaxis)
  │       • Tempting natural-move trap probing (top Maia-3 moves that blunder >= 12 win%)
  │
  ├──► 3. Maia-3 23M (models_bridge.py — Maia3Scorer, CSSLab/maia3)
  │       • Batched human policy + WDL value at current rating band R and next band R+300
  │       • Multi-ply PV playability classifier (intuitive / findable / next_band_stretch / computer_only)
  │       • Selects a practical current-band alternative (within 3.5 win% of best, >=2× more human at band R)
  │
  ├──► 4. Gated puzzle-themes (models_bridge.py — ThemeClassifier)
  │       • Trained transformer-medium-hand-solution-quadruple (0.9970 AP, 0.991–0.997 real-game AP)
  │       • Strictly gated behind tactical swing (forcing_margin >= 10 OR mate OR played_loss >= 12)
  │         and restricted to SAFE_TACTICAL_THEMES (filters out quietMove/defensiveMove misfires)
  │
  └──► 5. Coaching Dossier JSON -> Fine-tuned Llama-3.2-3B LoRA (dossier.py)
          • Zero centipawns, zero percentages, zero engine/model jargon
          • Outputs 3–4 natural sentences: visual trigger → refutation/praise → better idea (practical vs sharp) → habit
```

---

## 3. Open, Leak-Free Dataset (`dossier-data-v1`)

Built locally with `dossier/build_dataset.py` (`167s` end-to-end on Apple Silicon MPS + Stockfish 18) from **100% open CC0 1.0 Lichess data** (`tactics-v1` + `games-2026-10`), with **strictly disjoint `game_id`s** (`0` overlap between train and held-out, zero private/course data):

| Split | Moments | Unique Games | `missed_tactic` | `game_blunder` | `practical_choice` | `good_find` | Practical vs Sharp | Opponent Threats | Gated Motifs |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **Train** | 1,800 | 1,800 | 720 (40%) | 540 (30%) | 324 (18%) | 216 (12%) | 114 | 441 | 808 |
| **Held-out** | 200 | 200 | 80 (40%) | 60 (30%) | 36 (18%) | 24 (12%) | 12 | 57 | 94 |

Open dataset bundle published as GitHub Release [`dossier-data-v1`](https://github.com/Aneesh-Pothuru/chess-coach-models/releases/tag/dossier-data-v1) (`dossier-bundle.tar.gz`, 1.4 MB, SHA-256 `d8c5b824d510621e8389f2f968044150ca58cef334720a4f316fc430b4933b51`).

---

## 4. Evaluation Methodology & Sanity Controls

Every model is scored on the **exact same 200 held-out moments** under two independent layers:

1. **Deterministic Truth & Pedagogical Coverage (`eval_narrator.py`, unchanged across v1–v3):**
   - Verifies every SAN move, board square, walked `python-chess` piece-on-square claim, forcedness claim (`only legal move` only), 17 tactical motifs + ply alignment, checks/mates, settled exchange costs, word length (`25–125` words), and zero raw scores/percentages/engine-name leaks/markdown.
   - Measures 7-beat pedagogical coverage (`trigger`, `refutation`, `better move`, `line`, `band fit`, `habit`, `good length`).
2. **Independent Third-Family Blind Judge (`colab_judge.py` using `Qwen/Qwen3-14B-FP8`):**
   - Completely separate model family from both the teacher (`openai/gpt-oss-20b`) and the student (`unsloth/Llama-3.2-3B-Instruct`).
   - **7-criterion rubric + claim audit** (`notice`, `refutation`, `idea`, `line`, `band_fit`, `habit`, `clarity`, `false_claims`, `unsupported_claims`) with a **length-matched robotic decoy control** (`rubric_avg = 0.0136`, `decoy_habit = 0.000`, `decoy_idea = 0.010` — **PASSED**).
   - **Blind both-orders pairwise teaching judge** (400 decisions per matchup, game-clustered 2,000-resample 95% bootstrap CIs) with **same-text tie control** (`100.0%` tie rate across all 8 matchups, bar `>= 90%` — **PASSED**) and **decoy vs baseline control** (`0.0%` decoy win rate across all 8 matchups, bar `<= 25%` — **PASSED**).

---

## 5. Hillclimbing Progression (`base` → `v1` → `v2` → `v3`)

All training and evaluation ran on a single Colab L4 (`23 GB`) GPU via `colab/train_dossier.sh`:

- **Iteration 1 (`student-v1`):** Prompt v1, `K=1` greedy `openai/gpt-oss-20b` teacher (`696/1,800` passed truth filter), LoRA rank `16`, 2 epochs (`lr=2e-4`, `35 MB`).
  - *Diagnosis from v1 audit:* `88.5%` (`69/78`) of `student-v1` misses were false forcedness phrasing (`"forces"`, `"must"`), `6` were over length, and `good_find` scored only `20.8%` truth.
- **Iteration 2 (`student-v2`):** Upgraded Prompt v2 targeting v1's exact failure modes (explicitly banning forcedness words unless `(only legal move)`, banning unverified `"sacrifice"`, tightening target to `55–95` words, dedicated `good_find` instruction), **Best-of-4 (`K=4`) rejection sampling** (`1,483/1,800` kept with 0 misses & `>=0.70` coverage, plus `1,074` off-policy hard-negative DPO pairs), LoRA rank `32`, 2 epochs (`lr=1.8e-4`, `70 MB`).
  - *Diagnosis from v2 audit:* Truth jumped **+20.5 pts** (`61.0%` → `81.5%`, beating the 20B teacher by **+18.0 pts**), zero length/move/check errors, and `78%` (`29/37`) of remaining misses were still forcedness phrasing.
- **Iteration 3 (`student-v3`, winner):** Mined **on-policy `student-v2` mistakes** on the 1,800 training prompts (`208` truth failures + `64` coverage gaps) merged with `827` off-policy teacher hard negatives (`1,099` pairs total), then ran **SFT-anchored LoRA DPO** (`beta=0.1`, `lr=5e-5`, 1 epoch, `70 MB`).
  - *Outcome:* Wiped out **100% of forcedness misses** (`29` → `0`), lifting deterministic truth to **`97.5%` (`195/200`)** with **`100%` truth** on `good_find` (`24/24`) and `practical_choice` (`36/36`), highest coverage (`0.9378`), highest judge `line` accuracy (`97.5%`), lowest judge `false_claims` (`0.015`), and **`93.25%`** blind pairwise win rate over `code-template`!

### Headline Comparison Table (200 Held-Out Moments)

| Writer | Det. Truth | Coverage | Median Words | Judge Rubric Avg | Judge `line` | Judge `habit` | Judge `false_claims` | Judge `unsupported` | Blind Win vs Template (95% CI) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `decoy` *(control)* | — | — | — | `0.0136` | 0.045 | 0.000 | 0.000 | 0.000 | `0.0%` *(control pass)* |
| `llama-3.2-3b` *(base)* | `6.5%` (13/200) | 0.7621 | 161 | `0.8386` | 0.760 | 0.355 | `0.185` | `0.320` | — |
| `code-template` | `100.0%` (200/200) | 0.9128 | 50 | `0.9650` | 0.935 | 1.000 | `0.005` | `0.000` | `50%` *(same-text = 100%)* |
| `gpt-oss-20b` *(teacher v2)* | `63.5%` (127/200) | 0.9314 | 97 | `0.9693` | 0.940 | 0.960 | `0.015` | `0.025` | — |
| `student-v1` *(r16 SFT)* | `61.0%` (122/200) | 0.9078 | 105 | `0.9700` | 0.900 | 1.000 | `0.080` | `0.000` | `94.0%` `[91.5, 96.0]` |
| `student-v2` *(r32 Bo4 SFT)* | `81.5%` (163/200) | 0.9343 | 92 | **`0.9721`** | 0.955 | 0.965 | `0.020` | `0.010` | `88.0%` `[84.8, 91.0]` |
| **`student-v3` *(On+Off DPO)*** | **`97.5%` (195/200)** | **`0.9378`** | **`74`** | `0.9586` | **`0.975`** | `0.850` | **`0.015`** | `0.025` | **`93.25%` `[90.8, 95.5]`** |

### Additional Blind Pairwise Matchups (`Qwen/Qwen3-14B-FP8`)

| Matchup | Win Rate | Wins / Losses / Ties | 95% Bootstrap CI | Controls (`same` / `decoy`) |
|---|---:|---:|---:|---:|
| **`student-v3` vs `code-template`** | **`93.25%`** | 373 / 27 / 0 | `[90.75%, 95.50%]` | 100% / 0% (PASS) |
| **`student-v3` vs `base-llama`** | **`91.00%`** | 364 / 36 / 0 | `[88.25%, 93.75%]` | 100% / 0% (PASS) |
| `student-v3` vs `student-v2` | `49.26%` | 167 / 172 / 61 | `[43.80%, 54.90%]` | 100% / 0% (PASS) |
| `student-v3` vs `gpt-oss-20b` (20B teacher) | `29.51%` | 103 / 246 / 51 | `[24.35%, 33.91%]` | 100% / 0% (PASS) |

### Breakdown of `student-v3` by Moment Type

| Moment Type | Held-Out Count | Truth Pass Rate | Coverage Score |
|---|---:|---:|---:|
| `missed_tactic` | 80 | `96.25%` (77/80) | `0.9464` |
| `game_blunder` | 60 | `96.67%` (58/60) | `0.9238` |
| `practical_choice` | 36 | **`100.0%` (36/36)** | `0.9087` |
| `good_find` | 24 | **`100.0%` (24/24)** | `0.9881` |

---

## 5b. Iteration 4: `Llama-3.2-3B-coach-dossier-v4` (Combined `v6` Study + Lichess, Prompt `v3`, Truth Gate `v2`)

Built with `dossier/prepare_v6_and_build_v4.py` (`281.9s` end-to-end on Apple Silicon MPS + Stockfish 18) and trained on Colab L4 via `colab/train_dossier_v4.sh`:

- **Dataset (`dossier-data-v4`):** `3,200` training moments (`1,000` Stockfish-verified transitions from `coach-narrator-books-chessable-source-v6` + `2,200` open Lichess tactics/blunders/practical/endgames, `467` opponent-POV) and `350` held-out moments (`150` strictly group-disjoint study transitions + `200` game-disjoint Lichess moments, `53` opponent-POV; `0` cross-split group or board overlap; `2,868` non-eligible records logged to `excluded-records.jsonl`, including all `1,021` book diagrams with unknown turn/castling/history).
- **Prompt `v3` + Truth Gate `v2`:** Aligned 1:1 with the live app (`renderCoachingDossier`): natural chess vocabulary (`loose piece`, `hanging`, `initiative`, `counterplay`, `back-rank safety`, `open file`, `pawn structure`), explicit ban on rating-bucket jargon (`next band`, `current band`, camelCase motif names), accurate opponent-move third-person POV (`Side to move: White (opponent)`), and deterministic defensive material-polarity checking.
- **Training:** `K=4` Best-of-4 rejection sampling with `openai/gpt-oss-20b` (`2,566/3,200` kept with 0 misses, `0.9347` mean coverage) → rank-32 LoRA SFT (`v4-sft`, 2 epochs, `lr=1.6e-4`) → on-policy + off-policy SFT-anchored DPO (`2,179` pairs: `330` on-policy truth fails + `44` coverage gaps + `1,805` off-policy contrasts, 1 epoch, `lr=4e-5`, `beta=0.1`).

### Head-to-Head Results on 350 Held-Out Moments (`results-v4/`)

| Writer | Strict Truth (350) | Study Slice (150) | Lichess Slice (200) | Det. Coverage | Median Words | Judge Rubric Avg | Judge `band_fit` / `clarity` | Judge `false` / `unsup` |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `decoy` *(control)* | — | — | — | — | — | `0.0151` | 0.017 / 0.000 | 0.000 / 0.000 |
| `llama-3.2-3b` *(base, v3)* | `58.00%` (203/350) | `60.00%` | `56.50%` | 0.7869 | 108 | `0.6674` | 0.963 / 0.969 | 0.349 / 0.634 |
| `code-template` *(v3)* | `100.0%` (350/350) | `100.0%` | `100.0%` | 0.8763 | 45 | `0.8849` | 0.991 / 1.000 | 0.020 / 0.109 |
| `gpt-oss-20b` *(teacher v4, K=1)* | `49.43%` (173/350) | `43.33%` | `54.00%` | 0.9277 | 88 | `0.9008` | 0.989 / 0.991 | 0.089 / 0.103 |
| `student-v3` *(native Prompt v2)* | `32.00%` (112/350) | `19.33%` | `41.50%` | 0.9098 | 73 | — | *(215 jargon, 46 POV)* | — |
| `student-v3` *(Prompt v3)* | `86.29%` (302/350) | `85.33%` | `87.00%` | 0.9396 | 78 | `0.9127` | 0.989 / 0.994 | 0.123 / 0.069 |
| `student-v4-sft` *(r32 Bo4 SFT)* | `83.14%` (291/350) | `76.00%` | `88.50%` | **`0.9477`** | 86 | `0.9176` | 0.989 / 0.997 | 0.100 / 0.051 |
| **`student-v4` *(On+Off DPO)*** | **`95.43%` (334/350)** | **`95.33%` (143/150)** | **`95.50%` (191/200)** | `0.9461` | **`80`** | **`0.9196`** | **`1.000` / `1.000`** | **`0.080` / `0.049`** |

### Independent Blind Pairwise Matchups (`Qwen/Qwen3-14B-FP8`, 700 Decisions / Matchup)

| Matchup | Overall Win Rate (95% CI) | Study Slice (150) | Lichess Slice (200) | W / L / T | Controls (`same` / `decoy`) |
|---|---:|---:|---:|---:|---|
| **`v4` vs `v3` (native Prompt v2)** | **`80.95%`** `[77.4%, 84.3%]` | **`85.91%`** | **`77.17%`** | 544 / 128 / 28 | 100% / 0% (PASS) |
| **`v4` vs `v3` (Prompt v3)** | **`63.99%`** `[59.8%, 68.0%]` | **`67.48%`** | **`61.14%`** | 407 / 229 / 64 | 100% / 0% (PASS) |
| **`v4` vs `code-template`** | **`97.86%`** `[96.7%, 98.9%]` | **`98.00%`** | **`97.75%`** | 685 / 15 / 0 | 100% / 0% (PASS) |
| **`v4` vs `base-llama`** | **`93.00%`** `[90.7%, 95.1%]` | **`92.00%`** | **`93.75%`** | 651 / 49 / 0 | 100% / 0% (PASS) |
| `v4` vs `v4-sft` | `44.13%` `[39.6%, 48.7%]` | `49.82%` | `39.55%` | 282 / 357 / 61 | 100% / 0% (PASS) |
| `v4` vs `gpt-oss-20b` (20B teacher) | `41.63%` `[37.6%, 45.8%]` | `46.67%` | `37.57%` | 266 / 373 / 61 | 100% / 0% (PASS) |

*(Note: `v4` narrows the prose gap to the 20B teacher from `29.5%` in `v3` up to `41.6%` overall and `46.7%` on study positions, while raising strict truthfulness from `49.4%` [teacher] to `95.4%` [`v4`] and lifting `v4-sft` from `83.1%` to `95.4%` truthfulness!)*

---

## 6. Sample Before/After Coaching Outputs (Held-Out)

- **`tactic:TB2yp` (`good_find`, 1800 → 2100, played `exf2+`, best move):**
  - *Base `Llama-3.2-3B` (175w, FAIL):* `"Your played move, exf2+, fails to address the check..."` *(completely hallucinated a blunder on the winning queen capture!)*
  - **`student-v3` (78w, PASS):** *"First notice the queen on f2 is hanging and your pawn on e3 is a passed threat. Your move exf2+ is the best because it wins the queen: after Kxf2, a3, g3+ and Ke5, you finish with Bd3, a clear material gain. This sequence is the natural line for your level; at the next band you’ll verify every capture to ensure no hidden counterplay. Make sure to always check for hanging pieces and immediate material wins in endgames."*
- **`tactic:NeRkK` (`missed_tactic`, 1700 → 2000, played `Qh4`, best `Rxe4`):**
  - **`student-v3` (74w, PASS):** *"First notice the unprotected queen on d2 and the pinned pawn on h2; the bishop pair is your biggest imbalance. Your move Qh4 invites Bxb6, a sharp sequence that wins material. Instead, play Rxe4: you win the bishop, then Rxe4, Qf3+ forks king and rook, and after Kg1 Qxe4 Bxb6 you regain material. At your level, calculate Rxe4 immediately; when you reach the next band, double-check the full line to ensure the best reply."*

---

## 7. Honest Trade-Offs & Remaining Limitations

1. **Brevity vs Habit Specificity (`v3` vs `v2`):** DPO tightened median length from `92` → `74` words and eliminated all 29 forcedness hallucinations (`81.5%` → `97.5%` truth), which also nudged the strict judge `habit` score from `0.965` → `0.850` as some habits became slightly more concise. For production app use, `student-v3` is the clear default (`97.5%` truth, `0.015` false claims, `93.25%` vs template); `student-v2` is retained alongside it if a slightly longer (`92w`) style is desired.
2. **Material-sign polarity edge case:** On rare defensive lines where the best move still loses material (`[loses two pawns]` while avoiding checkmate), `student-v3` occasionally paraphrased the outcome as `"wins two pawns"` (captured in `false_claims: 0.015`). Adding a deterministic `wins`/`loses` polarity check to `eval_narrator.py` and mining polarity DPO pairs is a straightforward next iteration.
3. **Teacher ceiling on prose richness:** The 20B teacher (`gpt-oss-20b`) still wins head-to-head on prose eloquence (`29.5%` student vs teacher) despite failing deterministic truth `36.5%` of the time (`63.5%` vs `97.5%`), because the 3B student prioritizes strict truthfulness and compact 74-word phrasing.

---

## 8. Published Weights & How to Use It

**Latest Published GitHub Release (Recommended):** [`Llama-3.2-3B-coach-dossier-v4`](https://github.com/Aneesh-Pothuru/chess-coach-models/releases/tag/Llama-3.2-3B-coach-dossier-v4) (`Llama-3.2-3B-coach-dossier-v4.zip`, `65 MB`, SHA-256 `07fe0067c1ffbb69fa991a6114d8120f66f78ccdcd29db6feaa0fe6de11a7571`, bundled with `adapter_model.safetensors`, `adapter_config.json`, Llama 3.2 `LICENSE.txt`, and `Notice.txt`). Use **Prompt `v3`** (`version=3`).

**Previous Release:** [`Llama-3.2-3B-coach-dossier-v3`](https://github.com/Aneesh-Pothuru/chess-coach-models/releases/tag/Llama-3.2-3B-coach-dossier-v3) (`Llama-3.2-3B-coach-dossier-v3.zip`, `65 MB`, SHA-256 `c37a6f9aef144255797b9777dc520da2306e3c7febd4bcf974fcc9289c1fe97d`).

All adapters target `unsloth/Llama-3.2-3B-Instruct`, attention projections only (`q_proj`, `k_proj`, `v_proj`, `o_proj`), rank `<= 32`, `model_type: "llama"`, `< 300 MB` — directly compatible with **Cloudflare Workers AI** LoRA serving, **vLLM**, and Hugging Face **PEFT**:

| Adapter | Size | Rank | Prompt | `adapter_model.safetensors` SHA-256 | Local Path (git-ignored) |
|---|---:|---:|---|---|---|
| `Llama-3.2-3B-coach-dossier-v1` | 35.0 MB | 16 | v1 | `3796f05d96d6ca8d0add05fb130ade7c60b00c70de3e484241b044eae9b8ef3f` | `artifacts/runs/coach-narrator/dossier-weights/Llama-3.2-3B-coach-dossier-v1/` |
| `Llama-3.2-3B-coach-dossier-v2` | 70.0 MB | 32 | v2 | `bdaa2b326440c4f8698bed8040a5ff5265545a695b65c59d1c9f247e168759cd` | `artifacts/runs/coach-narrator/dossier-weights/Llama-3.2-3B-coach-dossier-v2/` |
| `Llama-3.2-3B-coach-dossier-v3` | 70.0 MB | 32 | v2 | `1b601f625932277c4fc7565fafcafd0ac65961029da0dffb288e1e52df7d05d3` | `artifacts/runs/coach-narrator/dossier-weights/Llama-3.2-3B-coach-dossier-v3/` |
| **`Llama-3.2-3B-coach-dossier-v4`** *(latest)* | **70.0 MB** | **32** | **v3** | **`4bcd61fe55490b5176eed7f826b3b85ed0ebd47ff438f1c0849942eea996d091`** | `artifacts/coach-dossier-v4/Llama-3.2-3B-coach-dossier-v4/` |

### Quickstart: Run on a Position

1. **Build a Coaching Dossier** (Stockfish + Maia-3 + gated `puzzle-themes` + heuristics) and render Prompt `v2`:

```python
from dossier.dossier import assemble_dossier, dossier_to_messages
from dossier.eval_narrator import check_dossier_narration
from dossier.heuristics import template_narration
from dossier.models_bridge import Maia3Scorer, StockfishAnalyzer, ThemeClassifier

sf = StockfishAnalyzer(nodes=150_000)
maia = Maia3Scorer(model_name="maia3-23m")
themes = ThemeClassifier()

sf_out = sf.analyse_position(fen, played_uci=move_played_uci)
maia_cur = maia.score_batch([(fen, player_rating)])[0]
maia_next = maia.score_batch([(fen, min(2200, player_rating + 300))])[0]
# (plus line_playability and gated themes — see dossier/build_dataset.py for the batched helper)
messages = dossier_to_messages(dossier, version=2)
```

2. **Generate Coaching Prose** (use **Prompt `v2`** — `version=2` — with `student-v3`):
   - **Cloudflare Workers AI:** upload `adapter_model.safetensors` + `adapter_config.json` as a finetune for `@cf/meta/llama-3.2-3b-instruct`, pass `messages`, `temperature: 0`, `max_tokens: 220`, and `lora: "<finetune-id>"`.
   - **vLLM:** `python models/coach-narrator/review-writer/write.py --prompts prompts-v2.jsonl --writer llama-3.2-3b --lora Llama-3.2-3B-coach-dossier-v3 --max-tokens 220`
   - **Python / PEFT (local MPS/CUDA/CPU):**

```python
from peft import PeftModel
from transformers import AutoModelForCausalLM, AutoTokenizer

tok = AutoTokenizer.from_pretrained("unsloth/Llama-3.2-3B-Instruct")
base = AutoModelForCausalLM.from_pretrained("unsloth/Llama-3.2-3B-Instruct")
model = PeftModel.from_pretrained(base, "Llama-3.2-3B-coach-dossier-v3")
inputs = tok.apply_chat_template(messages, tokenize=True, add_generation_prompt=True, return_tensors="pt")
out = model.generate(inputs, max_new_tokens=200, do_sample=False)
text = tok.decode(out[0][inputs.shape[-1]:], skip_special_tokens=True).strip()
```

3. **Production Safety Gate (Recommended):** Always verify the generated narration with `check_dossier_narration(text, dossier)` (`< 1 ms`, pure Python); on the rare ~2.5% of positions where any check fails, fall back cleanly to `template_narration(dossier)` (`100%` truthful) so users never see a hallucinated move, square, or forcedness claim.

Full aggregate evaluation and blind-judge JSON reports are committed under [`results/`](results/).
