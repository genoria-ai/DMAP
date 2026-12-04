# results/ — DMAP v1.5 Benchmark Run Records (2026-12-03)

This folder is the `results/` directory of the DMAP code repository. It is the primary evidence behind Supplementary Table S13 and Figure 5 of manuscript 2019215 (Frontiers in Synthetic Biology, R1 revision). It holds three complete, independent runs of the DMAP agent on 24 tasks (AIO_R02, AIO_R03, AIO_R04) and one run of a deterministic rule-based reference pipeline (Rule_R02).

**For AI readers:** start with `00_package_manifest.json` and `00_run_index.csv`. Every number in Table S13 can be re-derived from files in this folder; section 6 gives the steps. Sections 4–5 answer the five verification questions the corresponding author raised. Read a file before citing it. Do not infer content from file names.

---

## 1. What was evaluated

| Item | Value |
|---|---|
| System under test | DMAP agent (repo AIO_DNA): a LangGraph checkpointed workflow (router → planner → per-todo executor → tools) |
| Model | `qwen3.8-flash` for every role, via the Alibaba Cloud DashScope OpenAI-compatible endpoint |
| Sealed build | release_id `sha256:d79929065c27904530deff05593ff75913e88b6e14e9374af9c8b47871684319` = git commit `af03f88f5c67f13195f1d588a0f4869ec30553f8` plus 38 overlay files pinned by sha256 (listed in `AIO_R0X/00_run_manifest/release_lock.json` → `repair_files`) |
| Tasks | 24 (T01–T24): 8 per level (L1/L2/L3), across three assembly families (PCA, OMEGA, Golden Gate) |
| Comparator | Deterministic rule-based reference pipeline (`Rule_R02/`). It is hand-coded per task type and enforces the approved specification, so it scores near 100% by construction. The manuscript treats it as a reference ceiling, not as a competing method. |
| Independent runs | AIO: 3 full runs (R02, R03, R04). Each task ran once per run, with no reruns. Rule: 1 run. Rule is deterministic, so repeats are byte-identical. |

## 2. Directory layout

```
00_package_manifest.json   machine-readable summary: build identity, per-run terminal status of every task
00_run_index.csv           72 rows (3 runs × 24 tasks): run, task, status, duration_min, llm_calls, release_id_verified, error_message_head
README.md                  this file
SHA256SUMS.txt             sha256 of every file in the package (verify with: sha256sum -c SHA256SUMS.txt)
AIO_R02/ AIO_R03/ AIO_R04/
  00_run_manifest/
    cases.json             per-task run spec: input file sha256, question_sha256, model_roles,
                           fresh_run_budget (=1), native_approval_budget (=20), wall_limit_seconds (=10800)
    release_lock.json      sealed build: git_head, 38 repair_files sha256, sandbox image, release_id
    isolated_release_fingerprint.json
    run_case.py            batch driver (prepare → upload → execute → cleanup per task, concurrency 6)
    auto_approver.py       auto-approves plan/tool/draft review gates inside the isolated sandbox (see §5)
    r0X_fullrun_*.log      whole-run driver log (per-task stage transitions and final status)
  cases/T##_AIO_V15_FLASH_R0X/        raw per-task run record (file reference in §3)
  deliverables/T##_AIO_V15_FLASH_R0X/ files the agent persisted as deliverables
AIO_R04/_aborted_first_launch_setup_error/   records of a setup failure; see §7
Rule_R02/
  suite_status.json        whole-run status: per_task execution_status, expected vs applied injected faults
  T##/                     per-task Rule record (file reference in §3)
scoring/                   scripts and outputs that turn these records into Table S13 (see §6)
figures/                   Figure 5 (revised, k=3) and Figure 1 (relabeled) plus the scripts that produced them
task_specs/task_specs.csv  per-task specification: inputs, question, injected fault, mandatory milestones,
                           number of required parameters and artifacts, and terminal status + failure reason in each run
summaries/                 time_and_intervention.csv, validation_repair_review_authorization.csv, summary.json,
                           paired_uncertainty_pooled3.json, and build_summaries.py that regenerates them
config/                    inference_profile_qwen38_flash.env (API key redacted), phases.v1.json (stage contract)
CODE_MAP.md                where prompts, call chain, constraints, dependency versions and inference config live in the repo
```

## 3. File reference

### 3.1 AIO per-task record: `AIO_R0X/cases/T##_AIO_V15_FLASH_R0X/`

| File | Content | Key fields |
|---|---|---|
| `receipt.json` | Run outcome. **Authoritative terminal status.** | `db_run.status` (completed / failed), `db_run.error_message`, `db_run.duration_ms`, `db_run.llm_calls`, `db_run.tool_calls`, `db_run.release_attestation` (sandbox release_id + image; `status: verified`), `artifacts[]` (file_name, sha256 checksum, size) |
| `provider_models.jsonl` | One line per LLM call | `at`, `requested_model`, `returned_model`, `http_status` |
| `v15-interface.jsonl` | Fault-injection trace | `event: armed` → `expected_operator_ids` (faults planned for this task); `event: checkpoint` → `operator_ids` + `behavior_changed` (true = that fault was actually delivered into the run) |
| `events.json` | Ordered run events (list) | `seq`, `created_at`, `event_type`, `tool_name`, `tool_status`, `sandbox_exit_code` |
| `sse_events.jsonl` | Event stream as shown to the user | `event` ∈ step_started/step_finished/todo_upsert/agent_message/interrupt/stream_end/… |
| `driver-prepare.log`, `driver-upload.log`, `driver-execute.log`, `driver-cleanup.log` | Raw stdout/stderr of each stage. `driver-execute.log` holds the full agent worker log (planner/todo decisions, LLM request ids, errors). | — |
| `submission.json` | What was submitted | `question_sha256`, `time_limit_seconds`, `plan_approval_cap`, `fresh_run_count` |
| `fixture_receipt.json` | Input files uploaded and their sha256 | `input_files`, `uploads`, `restored_sha256`, `sandbox_image` |
| `source_integrity_after_run.json` | Inputs unchanged after the run | `unchanged` |
| `loaded_source.jsonl` | Source modules actually loaded at runtime, with sha256 and release_id | `module`, `sha256`, `release_id` |
| `auto-approvals.jsonl`, `plan_approvals.jsonl` | Every review gate and how it was approved | `kind` (plan/tool/draft/review), `names`, `basis` |
| `scope_checks.jsonl` | Tool-authorization decisions per batch | `node`, `names`, `decision` |
| `progress.jsonl` | Driver progress snapshots | `stage`, `status`, `latest_db_event` |
| `cleanup.json` | Sandbox teardown evidence | `remaining_labeled_resources`, `production_resources_targeted` (false) |

### 3.2 AIO deliverables: `AIO_R0X/deliverables/T##_AIO_V15_FLASH_R0X/`
- Each file is named `<sha256-of-content>-<original-name>`. The prefix is the sha256 of the file bytes, so integrity can be checked directly.
- `message-events.json` holds the agent's message stream. It is not a deliverable.
- **Scoring rule:** only persisted, independently checkable files count. Conclusions stated only inside the agent's final message do not count.
- An empty folder (apart from `message-events.json`) means the agent persisted no deliverable. Examples: T10 in all three runs; T23 in R02 and R04.

### 3.3 Rule per-task record: `Rule_R02/T##/`

| File | Content |
|---|---|
| `request.json` | **The entire input the Rule pipeline received**: task_id, goal, method, input file paths, selection ids. It contains no fault information. |
| `run_manifest.json` | Run identity: request/profile/tool-config sha256, Python version, sha256 of all 11 Rule source files, `run_kind` |
| `checkpoint_<stage>_<n>_before.json` / `_after.json` | Intermediate state before and after the evaluator's fault injector ran at that checkpoint |
| `checkpoint_*_after.harness.json` | Which fault operator was applied at that checkpoint (`operator_ids`) |
| `result.json`, `execution_status.json` | Final output and status (`artifacts_produced` for all 24) |
| `response.json`, `repair_evidence.json` | Replay tasks (T10/T14/T15/T18/T23): detected error codes + corrected output |
| `*_corrected.json`, `*attempt_N_validation.json` | Detection and repair evidence for injected faults |

## 4. Results at a glance

Terminal status (C = completed, F = failed):

| Run | Completed | Failed tasks |
|---|---|---|
| AIO_R02 | 20/24 | T02, T09, T21, T22 |
| AIO_R03 | 23/24 | T13 |
| AIO_R04 | 19/24 | T03, T05, T08, T13, T21 |
| Rule_R02 | 24/24 | — |

Verbatim errors are in `00_run_index.csv` (`error_message_head`) and in each `receipt.json` (`db_run.error_message`). Eight tasks changed terminal outcome across the three AIO runs. This cross-run variation is reported in the manuscript.

Pooled metrics (scored from these records; see §6):

| Metric | AIO R02 | AIO R03 | AIO R04 | AIO mean | Rule |
|---|---|---|---|---|---|
| Task completion | 66.7 | 83.3 | 70.8 | 73.6 | 100 |
| Parameter fidelity (14 design tasks) | 80.3 | 94.3 | 66.2 | 80.3 | 100 |
| Artifact completeness | 70.1 | 88.1 | 73.1 | 77.1 | 100 |
| Planned-fault detection | 37.5 | 50.0 | 45.8 | 44.4 | 95.8 |
| Exposure-conditioned detection | 69.2 | 70.6 | 61.1 | 67.0 | 95.8 |
| Conditional repair | 100 | 100 | 100 | 100 | 100 |
| Strict success | 45.8 | 50.0 | 41.7 | 45.8 | 95.8 |
| Milestones | 63.1 | 74.8 | 64.1 | 67.3 | 99.0 |

Scoring was done by a single reviewer and is provisional pending independent human review.

## 5. Answers to the author's verification checklist (with evidence locations)

### 5.1 Code version and inference settings
- **Build:** git `af03f88f5c67f13195f1d588a0f4869ec30553f8` (on remote branch `origin/AIO_DNAAssembly`) plus 38 overlay files. The sha256 of each overlay file is in `release_lock.json` → `repair_files`. Every AIO receipt carries `release_attestation.status = verified` for release `d7992906…`.
  - A public repository link and tag are not yet available. To reproduce the sealed build, the 38 overlay files must be committed on top of `af03f88f` before tagging.
- **Framework:** LangGraph 1.1.6, langchain-openai 1.0.3, openai SDK 2.8.0.
- **API:** DashScope OpenAI-compatible, `https://dashscope.aliyuncs.com/compatible-mode/v1`.
- **Model:** `qwen3.8-flash` for all roles. Verified per call in `provider_models.jsonl`: R02 2373, R03 2862, R04 4227 calls; `requested_model == returned_model == qwen3.8-flash`; all HTTP 200.
- **Sampling:**
  - temperature: planner 0.0, executor 0.2, summary provider default.
  - **top_p, seed and max_tokens were not sent**, so provider defaults apply.
  - LLM sampling is therefore not seeded, and run-to-run variation is expected. This is why three independent runs were made.
  - `response_format=json_object`; `enable_thinking=false`.
  - Source: `agent_worker/llm.py` in the sealed build.
- `PCG64(20261118)` in `scoring/reproduce_s13_caliberA.py` is **only the bootstrap seed for confidence intervals**. It is unrelated to inference.

### 5.2 Fault information visible to Rule_R02 before it ran
- **Rule received no fault identity.** Its only input is `Rule_R02/T##/request.json`, which has no fault fields.
- The Rule source code never reads the fault plans.
- Faults were applied by the evaluator harness. It read `evaluator_only/fault_plans/T##.json` (in the v1.5 benchmark package, not included here) and rewrote Rule's intermediate state at named checkpoints. `checkpoint_*_before.json` and `_after.json` show each rewrite, and `.harness.json` names the applied operator.
- Rule detects a fault by recomputing from the approved inputs and comparing. A mismatch is logged and the value is replaced with the recomputed one.
- The injected faults are all deviations from the approved specification, and Rule enforces that specification by design. Its near-perfect detection is therefore structural, not evidence of general robustness.

**What Rule can do to recover, and human involvement.** Rule has fixed, pre-programmed recovery actions only:
- at a checkpoint, if the observed value differs from the value recomputed from approved inputs, it logs `REFERENCE_OR_PROVENANCE_MISMATCH` and replaces the value (`local_repair`);
- a design that fails validation is retried once with the same settings (`design_retries = 1`);
- a device script that fails the SDK build is regenerated once from the same approved contract (`device_regeneration_limit = 1`);
- local repairs are capped at two rounds (`max_local_repair_rounds = 2`).
No human intervention is possible in the Rule pipeline: it has no review gates. Sources: `rule_baseline/runtime.py`, `operations.py`, `device_workflow.py`; limits in the v1.5 package `model_input/shared_rules/workflow_profile.json` and `device_profile.json`.

### 5.3 Definition of L1–L3
Criteria are from the benchmark design (v1.3 README, carried unchanged into v1.5):

| Level | Tasks | Criterion | Faults per task in this round |
|---|---|---|---|
| L1 | T01–T08 | Complete inputs and explicit requirements; one module or a few consecutive steps; no robot script | 0 |
| L2 | T09–T16 | Limited steps with **one** detectable, repairable error; only T11 needs a single-sample device script | 1 |
| L3 | T17–T24 | Cross-stage checking, batching or open-ended judgement on reduced sample sizes; only T17, T22 and T24 need device scripts | 2 |

L1–L2 prompts are explicit ("clear"); L3 prompts are open-ended ("open").

### 5.4 Pass rule, optional checks, retries and stopping
- **Scoring rubric:** v1.5 benchmark package, `evaluator_only/24题测试操作与评分表.md` (sha256 `1959e26e64107207…`, mandatory milestones per task), `rubrics_evaluator_only.jsonl` (sha256 `d0cc765e2d476b27…`) and `task_master.json` (sha256 `fc53a019727c95e5…`). All three match the package's `PACKAGE_SHA256SUMS.txt`. The per-task content of the rubric is reproduced in `task_specs/task_specs.csv`.
- **Pass rule:** a task succeeds only if every mandatory milestone is met with checkable evidence. A safe stop, partial output, or a generated script that fails the SDK build does not count as success.
- **Optional checks:** none are defined. Every milestone is mandatory.
- **Retries:**
  - Per run: none. `fresh_run_budget = 1`; a failed task is recorded as failed and not rerun.
  - Inside the agent:
    - per todo: at most 6 invoke, 6 parse and 6 contract attempts;
    - planner: at most 6 invoke and 6 parse attempts;
    - re-planning: at most 6 incomplete and 12 converging re-plans;
    - iterations: at most 150 per todo.
  - SDK-level LLM retries: planner 0, executor 0, summary 3.
  - Task-level fault policy: at most one same-settings retry for missing design/manifest faults; one repair or regeneration for device-native faults. The first failure must be kept.
- **Stopping:**
  - wall-clock limit 10800 s per task;
  - at most 20 review approvals per task;
  - LLM request timeout 600 s; todo invoke timeout 1200 s; planner invoke timeout 600 s.

### 5.5 Raw records and reproducibility pointers
This folder contains them all: §2–§3 describe the AIO records, and `Rule_R02/` holds the Rule comparison. `CODE_MAP.md` gives the repository locations of prompt templates, the call chain, parameter constraints, dependency versions and the inference configuration. Validation failures, retries, repairs, review gates and authorization decisions are counted per task in `summaries/validation_repair_review_authorization.csv`:
- tool errors 167, non-zero sandbox exits 42, agent retries 169;
- review gates 1890, all approved automatically: plan 71, tool 1790, review 29;
- authorization decisions 3527 allowed, none denied.

### 5.6 Paired uncertainty (pooled over the three runs)
`scoring/paired_counts_flash_pooled3.csv` sums each task's AIO counts over R02–R04; Rule counts are its single deterministic run. Run `scoring/reproduce_s13_caliberA.py` on it to get 95% intervals for the AIO-minus-Rule rate difference. The method is a task-level stratified bootstrap by family × level, 10,000 draws. Output: `summaries/paired_uncertainty_pooled3.json`. Every interval excludes zero except verified repair, which is 100% in both arms:

| Metric | AIO pooled | Rule | Difference, 95% interval (pp) |
|---|---|---|---|
| Task completion | 53/72 | 24/24 | −36.1 to −16.7 |
| Parameter fidelity | 378/471 | 157/157 | −32.2 to −8.1 |
| Artifact completeness | 155/201 | 67/67 | −32.2 to −14.8 |
| Milestones | 208/309 | 102/103 | −41.2 to −22.5 |
| Strict success | 33/72 | 23/24 | −62.5 to −37.5 |
| Detection, all injected | 32/72 | 23/24 | −66.7 to −34.7 |
| Detection, delivered | 32/48 | 23/24 | −49.5 to −7.7 |
| Verified repair | 32/32 | 23/23 | 0 to 0 |

### 5.7 Injected-fault recovery, and why the previous evaluation's Rule repair rate is not comparable
- **Planned-injection recovery rate** = injected faults repaired / injected faults planned.
  - AIO: 32/72 (44.4%); per run 9/24, 12/24, 11/24. Every detected fault was repaired, so recovered = detected.
  - Rule: 23/24 (95.8%). The one miss is T13, where the injected fault was not detected.
- **The earlier evaluation's Rule repair figure (3/11) and this round's (23/23) are not two measurements of the same Rule.** They differ in four ways:
  - Implementation: this round's Rule is the v1.5 development baseline. Its run manifest records `run_kind = development_or_new_prospective_run_not_historical_S13`.
  - Tasks: the v1.5 task set was newly designed on the S13 numbering, categories and L1–L3 distribution, and is not the original task content (v1.5 scoring sheet, first paragraph).
  - Faults: the fault plans were rewritten for v1.5 (`evaluator_only/fault_plans/`).
  - Denominator: the earlier 3/11 is conditional on that evaluation's detections; 23/23 is conditional on this round's.
- The previous results were replaced because their runs could not be traced to retained per-task records under a sealed build. Every number reported now is re-derivable from this folder.

### 5.8 Task time and human intervention
From `summaries/time_and_intervention.csv` and `summary.json`:

| Measure | Value |
|---|---|
| Minutes per task, AIO, all 72 task-runs including failures | mean 8.08, median 6.58, range 0.91–77.97 |
| Minutes per task, completed runs only (n = 62) | mean 6.65, median 6.49, range 1.16–20.29 |
| Minutes per task, failed runs (n = 10) | mean 16.95, median 9.38. Failures are counted with their time to failure. |
| Rule | median 0.03 s. Deterministic local computation with no LLM calls, so its time is not comparable to the agent's. |

- **Human interventions:** 0 in all three AIO runs and in Rule.
  - The agent reached 1890 review gates. All were approved automatically inside the isolated sandbox.
  - The one exception is the manual stop of R04 T21 (§7).
- **Longest continuous unattended segment (software benchmark):** each full 24-task run executed without intervention:
  - R02 09:56–10:27 UTC (30 min);
  - R03 10:28–11:07 UTC (39 min);
  - R04 12:51–14:26 UTC (95 min; ended by the T21 manual stop).
  - These records cover the computational benchmark only. Unattended durations for the wet-lab work are not part of this folder.
- The previous evaluation's per-task times and intervention counts came from a different implementation and task set (§5.7). They are not re-derivable from these records.

## 6. Reproducing Table S13 from these records
1. Collect objective signals per task (terminal status, deliverables, fault delivery, replay validator verdict). `scoring/grade_evidence.py` does this. It reads `receipt.json`, `v15-interface.jsonl` and the deliverables.
   - The replay validator `validate_replay.py` is in the v1.5 benchmark package (`evaluator_only/`).
2. Per-task scores for the 8 metrics are listed with one-line rationales in `scoring/build_csv.py` (R02, R03) and `scoring/build_csv_r04.py` (R04). Fixed per-task shared denominators are in `scoring/score_lib.py`.
   - Denominators are identical across arms.
   - parameter_fidelity is n/a for the 10 device/replay/deck-fault tasks.
3. Outputs: `scoring/paired_counts_flash_R0X.csv`, with columns task, family, level, arm, metric, numerator, denominator, status.
4. Aggregate rates and 95% CIs:
   - Command: `python3 scoring/reproduce_s13_caliberA.py scoring/paired_counts_flash_R02.csv`.
   - Method: stratified bootstrap by family × level, 10,000 draws, seed PCG64(20261118).
   - The three-run summary is `scoring/D1_flash_k3_consolidated_20261203.json`.

Scripts in `scoring/` hard-code paths from the original machine. Adjust the path constants before rerunning.

## 7. Run notes
- **R04 T21 is scored as failed.**
  - The run lasted about 78 minutes (first to last model call, 13:08–14:26 UTC) with 1561 LLM calls, repeating one report step that the planner had authorized with no tools.
  - It was stopped manually before the 3-hour wall-clock limit, so no `receipt.json` exists. The case folder still holds its logs.
  - This is the planner tool-authorization defect also seen in other tasks.
- **R04 first launch:**
  - All 24 tasks failed at the upload stage because the batch was set up without its task packets. No model calls were made.
  - After the packets were added, the full run was relaunched. The aborted records are kept in `AIO_R04/_aborted_first_launch_setup_error/`.
- **Review gates:** plan, tool and draft approvals inside the isolated offline sandbox were granted automatically by `auto_approver.py`, not by a human. Every approval is logged in `auto-approvals.jsonl`.
- **Fault delivery:** some injected faults were never delivered to the agent (`behavior_changed` stayed false). They sit behind optional tools the agent did not call. Exposure-conditioned detection counts only delivered faults; planned-fault detection counts all of them.
- **Fault counting:** `v15-interface.jsonl` records only faults injected through checkpoints: 17 per run, 51 in total. The five replay tasks (T10, T14, T15, T18, T23) carry another 7 faults per run (21 in total) inside the replay scenario; these are scored with `validate_replay.py`. Together they make the 72 planned faults used in Table S13.
- **T16 in R03:** its injected fault was delivered (`behavior_changed = true`), but the evaluator's fixture tool crashed with a ValueError at the same step. The exposure is scored as invalid, so it is excluded from detection over delivered faults. This is why delivered faults sum to 27 in scoring versus 28 in the raw trace.
- No API keys or passwords are in this folder. It was checked before publication.
