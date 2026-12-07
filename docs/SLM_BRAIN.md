# On-device brain: Design C lenses pipeline

Gemma 4 E4B runs locally via LiteRT-LM. Each turn goes through five stages
(READ → LENSES → DECIDE → EMIT → SAY). No regex shortcuts, no Python-decided
placements; every change comes from a verb the model chose.

---

## Pipeline stages

### 1. READ

One `ParserSession` call. Classifies the message moment and picks 0–3 lenses.

**Schema** (`lenses.READ_SCHEMA`):
- `moment`: `telling_fact | asking_change | asking_info | chatting | unclear | background_moment`
- `items`: ids of target plan entries
- `lenses`: which of the five lenses to run next (capped at 3)

### 2. LENSES

Each chosen lens gets its own `ParserSession`. Each answers one focused question
in one sentence plus a confidence rating (`high` / `low`).

| Lens | Question | Context slice |
|---|---|---|
| `intent` | Fact report or change request? | Message, clock, last 6 conversation lines |
| `ripple` | Which other items would move? | After-now rows and flexibility marks |
| `importance` | How urgent or time-sensitive is this item? | Titles, urgency, due, goals |
| `fit` | Does a free slot fit? | Open windows with daylight + candidate facts |
| `their_way` | Do any rules, corrections, or notebook lines apply? | Approved rules, recent corrections, digest notebook |

**CPU fast path**: on `device == "cpu"` lenses are skipped (READ + DECIDE + EMIT + SAY only,
~2.2 s vs ~3.9 s full path on GPU).

### 3. DECIDE

One `ParserSession` call. Receives the moment, the day summary, and the lens answers.
Returns a decision and up to 4 verb calls.

**Schema** (`lenses.DECIDE_SCHEMA`):
- `decision`: `record_only | act_and_tell | ask | chat_only`
- `reason`: one-line rationale
- `verbs`: list of `{name, what}` — verb names from `verbs/specs.py` (excluding `describe_state`/`query_state`)

**Rule 22**: when `moment == telling_fact`, only `record` is allowed. The DECIDE prompt instructs the model to emit only record/record_day on telling_fact turns (no Python verb filter).

Self-consistency sampling (`SELF_CONSISTENCY = False` until measured) and thinking tokens
at DECIDE (`DECIDE_THINKING = False` until `SamplerConfig` probe) are flags in `pipeline.py`.

### 4. EMIT

One `EmitSession` per verb name. `EmitSession` opens a constrained-JSON conversation
once so the FST compiles once (~490 ms) rather than per call. Each `ask()` costs ~0.55 s.

For `verbs.specs` with no `engine` attribute (llama.cpp, cloud runtimes) `EmitSession`
falls back to `runtime.json_call`.

After each verb, `verbs.run(name, args, VerbContext(brain="gemma", origin="assistant", ...))` is
called. A refused result is fed back once to EMIT; then it is reported as-is.

### 5. SAY

One `ParserSession` call (≤ 80 tokens). Summarizes completed changes plainly.
Outputs `[quiet]` on a silent `background_moment`.

**Orchestration check** (THE_LINE MAY 2): if SAY claims a change that no verb report
shows, the pipeline feeds back once. SAY's text is never edited, only replaced via retry.

---

## Latency budget (dGPU, warmed — from SLM-BASELINE.md)

| Path | Calls | Estimate |
|---|---|---|
| CPU fast path | READ + DECIDE + EMIT + SAY = 4 × 0.55 s | ~2.2 s |
| GPU full path | + 3 lenses = 7 × 0.55 s | ~3.9 s |
| p95 target | | ≤ 8 s |

EMIT uses `EmitSession` to hold the constrained-JSON conversation open. Without it,
each `json_call` would recompile the FST (~490 ms) and cost ~4.14 s, pushing the full
path to ~10 s — over budget.

---

## Classes

| Class | File | Role |
|---|---|---|
| `SlmBrain` | `brain.py` | Public interface: `respond`, `reset`, `warm`, `ask_json`, `messages` |
| `SlmChatEngine` | `chat_engine.py` | Wraps runtime for single-turn text calls (nightly digest) |
| `run_turn` | `pipeline.py` | Runs one full pipeline turn; returns `TurnResult` |
| `EmitSession` | `runtime.py` | Reusable constrained-JSON conversation (avoids FST recompile) |
| `ParserSession` | `runtime.py` | Reusable free-text conversation (KV cache for the instruction prefix) |
| Lens library | `lenses.py` | All prompt text: READ/DECIDE/EMIT/SAY systems and schemas, 5 lens defs |
| Compact context | `compact.py` | Builds a ~5 k-char dict from `context.gather()` for the pipeline |

---

## Ship gate

Design C replaces Design A in the app only after the bench shows C ≥ A on mechanical
pass, correction-repeat, and representative picks, at p95 ≤ 8 s. Must pass `syn_02`,
`syn_03`, `syn_07` (A's Rule 22 failures). Run on a GPU.

The "pipeline" brain choice (`make_brain(..., choice="pipeline")`) runs the same lenses
on `CloudRuntime` (Gemini) for evaluation.
