# The SLM Brain: Design, Measurements and Evaluation

> **Parked 11-12:** rounds 1–4 of the study comparing the scaffolded pipeline with the one-prompt brain failed their bar (round 4 held the model fixed: Gemini on both); see the study reports in `docs/eval_reports/studies/pipeline_vs_one_prompt/`. Its code remains in the repository, inert: Gemini on the pipeline is offered only behind a developer switch (`[assistant] offer_pipeline`, or `THIRTIES_OFFER_PIPELINE=1`) and isn't maintained; the on-device brain can be chosen (main menu or Preferences → Assistant) but is never the default. The on-device brain is still the goal: what's reconsidered after 0.3.0 is how its brain layer is built (salvage this pipeline or rewrite it), not whether Thirties has one. Until then Thirties runs in debug mode on the Frontier Brain. The shared-core fixes found on the way stay.

> The on-device brain: Gemma 4 E4B through LiteRT-LM, on the user's own computer. `AGENTS.md` §4 explains how it sits next to the Frontier Brain on the shared core. Code: `thirties_core/brains/slm/`. Sequencing: `docs/ROADMAP.md`.

---

## 1. Premise

Gemma 4 E4B is *extremely* weak at this task. It can't hold a schedule in its head, do time math, rank 250 backlog items, or follow a long rule list. So the model contributes as little as possible, in the smallest pieces, and deterministic Python does everything else. This is a different brain from the Frontier one, not a smaller copy of its prompt.

---

## 2. What Was Measured (dev laptop: AMD Renoir iGPU, 14 GB RAM, 2026-10-14)

| Setup | Time per call |
|---|---|
| Engine load (GPU via WebGPU) | ~9 s, once per process |
| Fresh conversation, 3.2k-char instruction, constrained JSON | ~15 s |
| Fresh conversation, tiny prompt, constrained JSON | ~5–6 s (the constraint itself costs ~5 s) |
| Fresh conversation, free-text JSON, same instruction | ~10–15 s (reading the instruction dominates) |
| **Long-lived conversation reusing the KV cache** | **~12 s first call, then 2–3 s** |
| Short free-text reply | ~0.6 s |

Lessons:
- **Keep the instruction in a long-lived conversation.** Each later message pays only for its own tokens. The session restarts before the 4,096-token window fills, and is warmed in the background when a client starts.
- **Prefer free-text JSON plus validation to constrained decoding.** With good examples, Gemma's free-text JSON parsed 10/10 in testing. Constrained decoding (llguidance) stays as the fallback when the output doesn't parse.
- **One model call per request.** A separate intent router followed by slot filling would have doubled latency, and one combined parse proved accurate enough for one request; a message with several requests lost one of them half the time, so since 0.2 Python separates them first (no model call) and each is parsed on its own.
- **Memory pressure matters.** With browsers open (2 GB free, 11 GB swap in use), turns slowed to 30–45 s.

---

## 3. Per-Message Pipeline (as built)

```
user message
  │
  ├─▶ [python] separate the requests (steps.py): "work ran until 4:30, and move budget review to 4:30"
  │            is two; a self-correction ("no wait") or an alongside ("while I eat") stays one
  ├─▶ [python] context per request: time, today's items (compact), last item mentioned, last assistant
  │            line, pending proposal, backlog items related to it (keyword match)
  ├─▶ [gemma]  parse each request → {"actions": [...]}: add, move, remove, swap, outcome, confirm, reject,
  │            choose, suggest, question, remember, profile, energy, chat, today, urgency, fact, routine
  ├─▶ [python] coverage: a part of the message that asks for something and matched no action is parsed
  │            again on its own; if it still yields nothing, the reply asks about that part
  ├─▶ [python] "Dinner, cooking and eating, listening to X" → one Dinner, X alongside
  ├─▶ [python] sanity: drop adds unrelated to the message, a "move" of something absent becomes an "add",
  │            "removing" a suggestion becomes "no thanks"
  ├─▶ [python] resolve: "it" / "the second upgrades" / titles → items; "7:30" → AM or PM (future, awake,
  │            or near the item being moved); "right after dinner" → after that item; "3 chunks", "an hour"
  ├─▶ [python] act through PlanTools (the same tools as the Frontier Brain), offering concrete options when
  │            something clashes ("1. do it 5:30–6:00, 2. after the dentist, 3. at the same time")
  ├─▶ suggestions: Python finds open time and ranks the backlog (relevance, goals in the profile,
  │            deferrals, never "someday" sections, one per note); Gemma picks the best 3 of ~12
  │            in its own cached session; Python lays them into free time as a proposal
  └─▶ [python] reply from templates; Gemma writes free text only for small talk
```

Dialog state that must survive restarts (the pending proposal, what "it" refers to) is stored on the conversation's assistant messages.

---

## 4. Evaluation

### 4.1 Harnesses

- **`tests/sim_eval.py`: simulated users (the main driver).** Gemini, through `agy`, role-plays the user, with a persona and hidden goals, one message at a time, against either brain. It runs on a Joplin backlog of about 250 items and a synthetic calendar. A Gemini judge then scores:
  - goal completion
  - accuracy against the real final schedule
  - understanding
  - clarity
  - efficiency
  - tone

  Deterministic checks also run on the final schedule. The scenarios cover an evening replan and a full weekend day, plus:
  - check-ins
  - "someday" items
  - calendar conflicts and invites
  - planning tomorrow
  - goals
  - a rambling message
  - decision fatigue
  - swaps and inserts

  Run `--brain both` to compare with the Frontier Brain on the same scenarios.
- **`tests/sim_generator.py`: generated scenarios for `sim_eval` (`--generated N --seed S`).** Each scenario combines:
  - a kind of user (6)
  - a talking style (10: terse, rambler, lowercase, counts in chunks, decision-fatigued, ...)
  - a day setup (7: workday morning or evening, day off, weekend, ...)
  - two to four of 21 goal kinds (move, shift, swap, insert and slide, fill a window, skipped item to tomorrow, invite, calendar conflict, ...)

  Times come from the day's real free time, so goals never collide, and the simulated user's situation is generated from the same setup the brain sees. Every goal brings its own deterministic checks, tagged by kind, so results come per goal kind. `--workers N` runs worker processes, each with its own Gemma (2.9 GB of GPU memory each). agy failures are left out of the scores. If agy's quota runs out, the run stops cleanly and reports how many conversations finished. `--only-from` / `--skip-from` a report reruns or finishes a run.
- **`tests/test_slm_brain.py`: the Python side, with a scripted stand-in for Gemma.** It covers references, loose times, relative placement, sliding, conflict options, swaps, proposals that survive a restart, outcomes, memory and profile. It runs in the normal unit suite.
- **`tests/frontier_eval.py`: deterministic multi-turn day scenarios.** These cover the Frontier Brain only.
- **`tests/interactive_eval.py`: step through turns by hand,** with state deltas and an agent or human as the judge.
- **`tests/legacy_slm/`: the old block-number harnesses.** Source material only; they don't run.

### 4.2 Eval budget

Evals use **at most 66% of agy's quota per 5-hour window**, leaving the rest for real use of the app. To raise it, pass `--budget 0.8` (or change the default in `tests/sim_eval.py`).

- **How it's enforced:** every agy call, from the app, the Telegram bridge or an eval, is logged to `~/.local/share/thirties/agy_calls.log` (agy can't report usage itself). Before each conversation, `sim_eval` counts the calls in the last 5 hours and stops cleanly at the budget, reporting how many conversations finished.
- **Capacity:** about 2,000 calls per window with the sim user and judge on flash-low (1,113 calls showed as 55% used in agy on 2026-10-18); 1,650 on 2026-10-15, when they ran on medium thinking.
- **Standard run:** 100 conversations, the same set every time: the 16 hand-written scenarios plus the first 34 generated (seed 1), on both brains (`--generated 34 --with-handwritten --seed 1 --brain both`); about 800 agy calls. They now default to `gemini-3.8-flash-low`, which probably costs less per call. Each time a quota stop shows up in the ledger, the capacity estimate recalibrates from it.
- **What fits in one window** (66% ≈ 1,090 calls; an SLM conversation costs about 6 calls, a Frontier one about 9):

| Run | Conversations per window |
|---|---|
| SLM only | ~180 |
| Frontier only | ~120 |
| Both brains on the same scenarios | ~70 scenarios |

  A 250-scenario run of one brain therefore takes two windows. Use `--skip-from` the first report to finish it in the next window.
- **The real quota:** `agy -p "/quota" --output-format json` reports each quota group's 5-hour and weekly remaining fraction and reset time, without spending any. Both sims read it (`quota_stop` in `tests/sim_eval.py`) before each day or every five conversations: evals stop at 66% of a 5-hour window and 70% of the week, leaving the rest for real use of the app. Quota is spent by token cost, not by calls, so the call ledger is only a fallback.
- **agy's overhead:** agy's default agent adds about 12,000 tokens of its own prompt and tools to every call. Since d490059, every call (app and evals) goes to a plain agent with `excludeDefaultComponents`, measured 12,611 → 574 input tokens for the same call. Runs before and after it aren't strictly comparable (the model no longer sees agy's coding-agent prompt); compare runs on the same side of it.
- **Quota groups:** Gemini models (Flash, Pro) share one 5-hour and one weekly limit; Claude and GPT-OSS models another; Gemini 4 Argon has its own weekly limit. The simulated user and the judge can use any of them (`--sim-model`); only the Frontier brain has to use Gemini. Compare runs only when they used the same simulator model.
- **The milestone day-sim run** (set 2026-10-18): a target of 100 days (50 scripts on both brains), run across weeks within the weekly limit. If a new version is ready before the run finishes, the run ends with what it has. For that to compare fairly:
  - One run, one version: it's pinned to a commit (its own worktree) for its whole life, however many weeks it takes.
  - Scripts run in a fixed shuffled order, the same for every version, mixing the base days, the made-up people's days and both brains, so any first N days are a fair sample of the 100.
  - Versions are compared on the days both have run (paired: the same script and brain), with the uncertainty that comes with N stated. 40 paired days is a real result, just a less certain one.
- **Comparability:** results from a medium-thinking simulator (the 2026-10-15 baseline) aren't directly comparable with low-thinking runs. Compare runs that used the same `--sim-model`.

### 4.3 Results (2026-10-15)

All 13 simulated-user scenarios, judged by Gemini; the Frontier Brain was run on the same scenarios for comparison.

| Round | SLM goals met | Notes |
|---|---|---|
| 1 | 0.39–0.9 (2 scenarios) | robotic replies, "3 thirties" read as 30 min, stuck on "which one?" |
| 4 | 0.93 (13 scenarios) | after the persistent parser, dialog acts, retries, guards |
| 5 | **0.97** (13 scenarios) | 12/13 checks; judge 4.0–4.6; ~13 s per reply |
| Frontier | 0.98 | 12/13 checks; judge 4.3–4.9; ~9 s per reply |

Parse benchmark (`tests/slm_parse_eval.py`): 40/50 straight from the model, median 3.5 s per message. The misses are mostly yes/no/option replies to a pending question, which Python now handles deterministically.

**Scaled up (2026-10-15, desktop: RTX 3080 Ti Laptop GPU).**
- **Parse benchmark, 546 cases.** 496 of them were written and labelled by Gemini from the parser's own instruction, then spot-checked; disagreements are read by hand, since the label can be the wrong one. The benchmark scores both the model alone and Python's reading of it (`SlmBrain._interpret`).
  - Model alone: 84%. After Python: 88%. Median 0.5 s per message.
  - Weakest after Python: multi-request messages (50%), "no" to an offer (62%, up from 6%), confirm (75%), "before/after X" (75%).
- **Generated scenarios, baseline at commit e122160** (seed 1). agy's quota ran out after 235 of 500 conversations:

| Brain | Conversations | Goals met | All checks passed | Gave up | Judge (accuracy / understanding / clarity / efficiency / tone) | Time per reply |
|---|---|---|---|---|---|---|
| Frontier | 139 | 0.98 | 111/139 | 3 | 4.8 / 4.7 / 4.2 / 4.7 / 4.9 | 9.3 s |
| SLM | 90 | 0.88 | 63/90 | 12 | 4.2 / 3.4 / 3.2 / 3.4 / 4.2 | 2.2 s |

  Weakest SLM goal kinds: free time (0.71), work ran late (0.74), move (0.75), fill a window (0.76), shift (0.78), outcome done (0.78). The 13 hand-written scenarios had hidden this: they score 0.97. Fixes for most of the failures it found landed after this baseline and need a rerun on the same scenarios (`--only-from` the baseline report).

**Baseline for 0.0.1 (2026-10-18)**, run on branch `eval/0.0.1` (v0.0.1 plus the agy no-tools fix and the day sim), simulator and judge on flash-low. **Caveat:** these runs had a harness bug (fixed in 68d14b3): the simulator's prompt went through the Frontier chat wrapper, and in about 40% of short-sim conversations the simulated user answered as the assistant or thought out loud. The numbers understate both brains; clean reruns of 0.0.1 and 0.1 replace them.

- **Short sim**, 16 hand-written + 37 generated scenarios on both brains (53 each; the standard is now 16 + 34):

| Brain | Goals met | All checks passed | Judge (accuracy / understanding / clarity / efficiency / tone) | Time per reply |
|---|---|---|---|---|
| Frontier | 0.99 | 45/53 | 4.8 / 4.8 / 4.4 / 4.7 / 4.9 | 6.5 s |
| SLM | 0.89 | 43/52 | 3.8 / 3.8 / 3.4 / 3.7 / 4.2 | 1.4 s |

  Weakest SLM goal kinds: profile (0.70), move (0.74), insert_slide (0.74), outcome_skip (0.78), fill (0.79). The short sim still says both brains are mostly fine.

- **Day sim**, three whole days (a synthetic Saturday and the two base scripts 10-16 and 10-17), the clock running and the app's own messages arriving. It tells a different story:

| Brain | Day | Requests met | User's rating | Messages per waking hour | Done items recorded | Time error | Judge (accuracy / understanding / plan respect / message load / record keeping) |
|---|---|---|---|---|---|---|---|
| Frontier | Saturday | 1.00 | 6/10 | 0.95 | 6/7 | 42 min | 4 / 5 / 5 / 2 / 3 |
| Frontier | 10-16 | 0.90 | 4/10 | 0.67 | 3/5 | 30 min | 3 / 3 / 4 / 2 / 3 |
| Frontier | 10-17 | 0.84 | 4/10 | 1.86 | 8/12 | 27 min | 3 / 3 / 3 / 2 / 3 |
| SLM | Saturday | 0.64 | 4/10 | 1.1 | 3/7 | 73 min | 2 / 2 / 3 / 1 / 2 |
| SLM | 10-16 | 0.53 | 3/10 | 0.73 | 0/5 | – | 1 / 1 / 1 / 2 / 1 |
| SLM | 10-17 | 0.22 | 2/10 | 1.3 | 3/12 | 301 min | 1 / 1 / 1 / 1 / 1 |

  Message load scores 1–2 on every day: the 0.0.1 check-ins and start messages are what the simulated user minds most, on both brains. The SLM's worst moments: answering "what's left today" with raw backlog lines, "what does tomorrow look like" with today, not dropping a declined invite, marking an item done in Joplin that the user said wasn't, and an evening time recorded as 7 AM. A day costs about 37 agy calls with the SLM and 63 with the Frontier brain.

**Clean comparison, 0.0.1 against 0.1 (2026-10-18)**, with the simulator fixed: the same three days on each version and brain, one run each (so any single cell is noisy; look for differences that hold across all six pairs). 0.1 is `68d14b3` with Gemma's sorted lists.

| Brain | Day | Requests met | User's rating | Messages per waking hour | Message load (judge) | Done items recorded |
|---|---|---|---|---|---|---|
| Frontier | Saturday | 1.00 → 0.83 | 4 → 6 | 0.88 → 0.15 | 2 → 5 | 5/7 → 2/7 |
| Frontier | 10-16 | 0.92 → 0.95 | 6 → 6 | 0.73 → 0.18 | 2 → 5 | 3/5 → 4/5 |
| Frontier | 10-17 | 0.84 → 0.76 | 3 → 3 | 1.46 → 0.24 | 2 → 4 | 7/12 → 8/12 |
| SLM | Saturday | 0.61 → 0.58 | 4 → 3 | 0.88 → 0.37 | 2 → 3 | 5/7 → 2/7 |
| SLM | 10-16 | 0.44 → 0.50 | 2 → 2 | 0.91 → 0.24 | 1 → 4 | 2/5 → 1/5 |
| SLM | 10-17 | 0.29 → 0.34 | 2 → 2 | 1.14 → 0.16 | 2 → 3 | 1/12 → 3/12 |

  - **Holds everywhere:** the app's own messages fell four- to sixfold, and the judge's message-load score rose on every pair (2 → 4–5 for the Frontier brain). No minute times were shown.
  - **Mixed:** requests met and the simulated user's rating moved within noise, except the Frontier Saturday (rating 4 → 6).
  - **A trade-off to fix:** fewer check-ins means fewer reports, so the record can suffer (the Saturday recorded 2 of 7 done items instead of 5). Quiet messaging needs another way to collect what happened, such as one short wrap-up at the end of the day.
  - **The SLM** is still at 2–3/10: its problems are understanding, not messaging.

**Milestone run of 0.1, first 47 days (2026-10-18)**, commit 9ec6ea5, simulator and judge on flash-low through the plain agy agent: 24 scripts (20 made-up people with their own lists, the three base days, the synthetic Saturday) on both brains, in the fixed order (seed 1). The 47 days used about 4% of the weekly Gemini quota.

| Brain | Whose days | Days | Requests met | User's rating | Messages per waking hour | Done items recorded | Judge (accuracy / understanding / plan respect / message load / record keeping) |
|---|---|---|---|---|---|---|---|
| Frontier | other people | 20 | 0.93 | 6.8/10 | 0.27 | 63% | 3.7 / 4.1 / 4.2 / 4.5 / 3.5 |
| Frontier | the user | 2 | 0.90 | 4.5/10 | 0.27 | 53% | 3.5 / 4.0 / 3.5 / 4.0 / 3.0 |
| SLM | other people | 20 | 0.53 | 3.9/10 | 0.30 | 67% | 2.0 / 2.1 / 2.0 / 3.3 / 2.0 |
| SLM | the user | 3 | 0.27 | 2.3/10 | 0.23 | 22% | 1.0 / 1.0 / 1.0 / 3.0 / 1.0 |

  No minute times were shown on any day. It found one design error: rounding to the nearest thirty turned a support worker's 10:45 break into 11:00, the wrong thirty. A time is now told by the thirty it's in (the 10:30 thirty), its exact minute only when asked for.

**Gemma fixes from the milestone run, paired check (2026-10-19):** the same 10 scripts (8 made-up people, the base scripts 10-16 and 10-17), SLM brain, one run each, on the milestone commit (with the phantom-event harness fix) and after the fixes:

| | Baseline | After c762540 | After dbc633b (layout, narrower replan) |
|---|---|---|---|
| User's rating | 3.1 | 3.5 (better on 5, worse on 1) | 3.4 (better on 4, worse on 3) |
| Requests met | 0.52 | 0.53 | 0.48 (better on 4, worse on 5) |
| Plan respect (judge) | 2.0 | 1.7 (worse on 3) | 1.6 (worse on 4) |

  Single days swing widely between runs (one script went 0.56 → 0.25 of requests met), so 10 paired days can't separate small effects from noise. The next step is to measure that noise: the same version twice on the same days. The one consistent signal is lower plan respect after the fixes. Suspect: sliding later plans automatically instead of asking (c762540), which the judge may read as changing things unasked. Unproven.

**Noise (2026-10-19, run 2026-10-23):** the same version (the milestone commit) twice on the same 9 Gemma days. The simulated user's rating moved about 0.7 per day (+0.2 on average), and requests met about 0.09 per day. The judge's plan-respect score didn't move at all, so plan respect is the steadiest signal, and the 2.0 → 1.6 drop after the Gemma fixes was real (fixed in 9b6ee9a).

**Milestone run of 0.1, all 106 days (2026-10-23)**, commit dde95f7: 53 scripts (31 made-up people, 22 base days: 3 originals, 19 variations) on both brains, fixed order, script calendars only. About 11% of a week's Gemini quota.

| Brain | Whose days | Days | Requests met | User's rating | Messages per waking hour | Done items recorded | Plan respect | Message load |
|---|---|---|---|---|---|---|---|---|
| Frontier | other people | 31 | 0.91 | 6.9/10 | 0.26 | 72% | 4.2 | 4.4 |
| Frontier | the user | 22 | 0.90 | 6.8/10 | 0.20 | 62% | 4.2 | 4.6 |
| SLM | other people | 31 | 0.51 | 3.8/10 | 0.26 | 64% | 1.9 | 3.5 |
| SLM | the user | 22 | 0.48 | 3.0/10 | 0.22 | 50% | 1.2 | 3.3 |

  Gemma check after 9b6ee9a (the same 10 days): plan respect back to 2.0 (from 1.6), rating 3.6 against 3.1 and 3.3 for the baseline's two runs, requests met 0.55 against 0.52 and 0.54. Small gains, at the edge of the noise; the plan-respect regression is gone.

  No minute times or internal text on any day. The two worst Frontier days were people insisting on a minute-precise time ("3:15, not 3:00"; "leaving at 12:15, don't book for 12:00") while the rounding kept saying the block; a reply now keeps minutes when the user gave them (113737e).

**Release gate for 0.1 (run 2026-10-24/25, compared 2026-10-30)**: commit 747de89 against the milestone run above (dde95f7), the same 106 days, paired.

| Brain | Whose days | Requests met | User's rating | Messages per waking hour | Done items recorded | Plan respect | Message load |
|---|---|---|---|---|---|---|---|
| Frontier | other people | 0.91 → 0.94 | 6.9 → 7.3 | 0.26 → 0.36 | 72% → 71% | 4.2 → 4.4 | 4.4 → 4.6 |
| Frontier | the user | 0.90 → 0.92 | 6.8 → 6.6 | 0.20 → 0.31 | 62% → 64% | 4.2 → 4.0 | 4.6 → 4.4 |
| SLM | other people | 0.51 → 0.53 | 3.8 → 3.9 | 0.26 → 0.37 | 64% → 62% | 1.9 → 1.8 | 3.5 → 3.4 |
| SLM | the user | 0.48 → 0.51 | 3.0 → 3.1 | 0.22 → 0.33 | 50% → 42% | 1.2 → 1.4 | 3.3 → 3.2 |

  No worse: every difference is within the measured noise except messages per waking hour, up about 0.1 on every row (about one more message a day), with the judge's message load unchanged. That's the "not reported yet" lines added on 10-24. Internal text: none on either run. Minute times went from 0 to 117 (Frontier) and 177 (SLM). By design, real times are now shown when the user or a calendar gave them (113737e, §7.1), but the metric still counts them; it should count only times Thirties picked itself. SLM done items recorded on the user's days dipped (50% → 42%); watch it in 0.2.

Raw reports go to `docs/eval_reports/sim/` (gitignored).

### 4.4 Next experiments

- **A "voice" pass for natural replies:** Gemma rewrites the template reply, and Python verifies that every clock time and title survived, falling back to the template otherwise.
- **A smaller model (E2B) for speed, and a check on what accuracy it costs.**
- **Feeding statistics into suggestions** (real durations, completion by time of day).

### 4.5 Why Qwen 4B and Phi-4 mini scored far below Gemma E4B (the model spike, 10-30 to 11-02)

The hope was that another small model would beat Gemma E4B. Through LiteRT, the app's runtime, they scored about half as well. Most of that gap is our setup and the LiteRT exports, not the models. What remains is small for Qwen 4B and large for Phi-4 mini.

The 546-case parse benchmark, correct after Python's reading, on the RTX 3080 Ti:

| Model | LiteRT (the app's runtime) | llama.cpp, Q4_K_M | llama.cpp, Q8_0 |
|---|---|---|---|
| Gemma E4B | 87.9% | 88.8% | 89.9% |
| Qwen3.5 4B | 49.5% (69.8% with the dropped "}" restored) | 84.4% (86.6% with "alongside" read leniently) | 83.5% |
| Phi-4 mini | 47.6% | 58.8% (59.9%) | 54.9% |

Where Qwen 4B's 38 points went, against Gemma through LiteRT:
- **About 20 points: the dropped closing brace.** LiteRT often loses the reply's last "}" before Qwen's end-of-turn token. 154 of its 195 unparsed replies were otherwise correct JSON. A runtime artifact; Gemma never hits it.
- **About 15 points: the rest of the LiteRT export.** 39 replies came back empty even on a freshly loaded engine. Conversations leak into each other, so the run used one engine per session and no constrained retries. The export is a different 4-bit quantization ("mixed int4") from the llama.cpp file.
- **About 2 points: our scoring.** Qwen writes `"alongside": "workout"` (what it goes alongside), where our schema wants `"alongside": true`. Reading a name as true recovers 12 cases for Qwen, 6 for Phi and none for Gemma.
- **About 2 points: the model itself, on a prompt built and tuned on Gemma.** Most of what's left is "profile" against "remember", our own distinction between two kinds of memory, which Gemma's examples taught it.

Phi-4 mini's 40 points:
- **About 30 points: the model.** It scores 58.8% through llama.cpp with an 8k context, and its misses are spread across nearly every category (moving a time: 5 of 16; rambling messages: 5 of 16; confirmations: 4 of 16). Phi-4 at 14B scores 86.6% on the same prompt, so the prompt isn't hostile to the family; the mini model just can't do the task as well.
- **About 11 points: the LiteRT export.** It holds only about 2048 tokens, though its file name says 4096, so each message gets a fresh session with no history. Two open conversations cost about 22 s per switch, so the brain's parse-then-voice pattern takes about 43 s a message.

Not the cause:
- **Quantization:** Q8 is no better than Q4 for any of the three.
- **A Gemma-only prompt:** larger models from other families do well on it (Qwen3.8 27B 95.4%, Qwen3.6 35B-A3B 91.2%, Qwen3 14B 88.1%, Phi-4 14B 86.6%).

Would a fair per-model pass close the gap?
- **Qwen 4B through llama.cpp: probably to parity, not past it.** A lenient "alongside" (already measured: 86.6%), two or three examples for profile against remember, and a rerun (about 5 minutes of GPU per model) would likely give 86–88%, against Gemma's 88.8%. It's about as fast (0.52 s against 0.59 s per message). About half a day. Shipping it, though, means the app runs llama.cpp instead of LiteRT, a separate and larger decision (bundling llama-server in the Flatpak, about 1–3 days).
- **Qwen 4B through LiteRT: no.** Constrained JSON on every call would fix the braces, but not the leak between conversations, and the brain needs several conversations at once. Not until a LiteRT-LM release fixes it. (The leak is in our notes only; no bug report was filed.)
- **Phi-4 mini: no.** Neither a bigger-context build nor prompt tuning closes 30 points that are there on llama.cpp with a full context.
- **Gemma E4B stays the default.** At this size nothing beats it. Only bigger models (Gemma 26B-A4B at 92.1%, Qwen3.8 27B at 95.4%) do better, at 2–5 times the time per message.

The fair comparison that followed (11-02 to 11-04, every model on the same build, prompt, cases and format repair, plus a ladder by device class) is in `docs/MODEL_LADDER.md`.

---

## 5. Running It

- **In the app:** Gemma is the default brain. Setup (or Preferences → Assistant) downloads the model (~3 GB, not gated) to `$XDG_DATA_HOME/thirties/models` with `thirties_core/brains/slm/model_download.py`, resuming and checking its SHA-256.
- **The Flatpak bundles LiteRT-LM** (the `litert-lm-api` wheel is pure py3 manylinux). It runs Gemma inside the sandbox on the GPU through Vulkan; `--device=dri` is all it needs (measured on an RTX 3080 Ti: 2.2 s to load).
- **Switching brains:** main menu → Assistant, Preferences, or `/brain gemma` / `/brain gemini` in any chat, including Telegram. The choice belongs to this device, and the conversation carries on.
- **Other small models (the model spike):** the brain uses only `json_call`, `text_call` and the parser session (`runtime.py`), so `catalog.py` can swap the model: Gemma 4 E4B/E2B through LiteRT-LM, Phi-4 Mini and Qwen3 through llama.cpp (evals only; their files are placed in the models folder by hand). `THIRTIES_SLM_MODEL=<name>` picks one for any eval; `tests/slm_model_compare.py` runs the parse benchmark on each and tabulates accuracy, latency, load time, memory and licence (`--dry-run` says what can run).
- **Evals and development from source** use a venv with LiteRT: `python3 -m venv --system-site-packages ~/.local/share/thirties/venv`, then `pip install litert-lm-api`, and run everything with `~/.local/share/thirties/venv/bin/python`.
