# CODE_MAP — where each reproducibility item lives in the repository

Paths are relative to the repository root at the sealed build: git `af03f88f5c67f13195f1d588a0f4869ec30553f8` plus the 38 overlay files listed in `results/AIO_R0X/00_run_manifest/release_lock.json` (`repair_files`, each pinned by sha256). Every file below exists in that build.

## 1. Call chain (LangGraph workflow)
| Step | File |
|---|---|
| Graph definition: nodes and edges | `agent_worker/graph.py` (nodes: router, chat, planner_agent, planner_tools, wait_for_review, select_next_todo, todo_agent, tools, summarize) |
| Routing functions for conditional edges | `agent_worker/routes.py` |
| Request classification (chat vs task) | `agent_worker/nodes/router.py` |
| Planning: decompose request into typed todos | `agent_worker/nodes/planner_agent.py`, `agent_worker/nodes/planner_tools.py` |
| Todo scheduling | `agent_worker/nodes/select_next_todo.py` |
| Per-todo execution, retries, circuit breaker | `agent_worker/nodes/todo_agent.py` |
| Tool dispatch and sandbox execution | `agent_worker/nodes/tools.py` |
| Final summary | `agent_worker/nodes/summary.py` |
| Run lifecycle, checkpoints, events | `agent_worker/run_executor.py` |
| Shared state schema | `contracts/state.py`, `agent_worker/schema.py` |

## 2. Prompt templates
| Role | File |
|---|---|
| Planner | `agent_worker/prompts/planner.py` |
| Executor (todo agent) | `agent_worker/prompts/executor.py` |
| Summary | `agent_worker/prompts/summary.py` |

## 3. Parameter and execution constraints
| Constraint | File |
|---|---|
| Which tools a todo may call (tool authorization) | `agent_worker/tool_policy.py`; decisions per run in `results/AIO_R0X/cases/*/scope_checks.jsonl` |
| Skill execution contracts (required inputs, outputs, validators) | `skills/*/contracts/execution.v1.json` (31 contracts) and `agent_worker/skill_execution_contract.py` |
| Stage/phase contract of the assembly workflow (search → design → protocol) | `skills/gene-assembly-workflow/contracts/phases.v1.json` (copy: `results/config/phases.v1.json`) |
| Shared task/workflow rules given to both arms | v1.5 benchmark package `model_input/shared_rules/workflow_profile.json`, `constraint_profile.json`, `device_profile.json` |

## 4. Inference configuration actually used
| Item | Location |
|---|---|
| Model, endpoint, temperatures, timeouts, retry caps, device-feature switches | `results/config/inference_profile_qwen38_flash.env` (API key redacted) |
| How the profile is applied to each model role | `agent_worker/llm.py` (planner temperature line 204, executor line 937, summary line 217; SDK retry caps lines 136–140). top_p, seed and max_tokens are not passed. |
| Per-call proof of the model actually served | `results/AIO_R0X/cases/*/provider_models.jsonl` |

## 5. Dependency versions
| Item | Location |
|---|---|
| Declared dependencies | `pyproject.toml` |
| Exact resolved versions (lock file) | `uv.lock` (LangGraph 1.1.6, langchain-openai 1.0.3, openai 2.8.0) |
| Sandbox image | `release_lock.json` → `sandbox_image`, `sandbox_image_id` |

## 6. Records of validation failures, repairs, review and authorization
| Record type | Where |
|---|---|
| Validation / tool failures | `cases/*/events.json`: `event_type = tool_call_end` with `tool_status = error`; `sandbox_exit_code` ≠ 0. Totals in `results/summaries/validation_repair_review_authorization.csv` |
| Agent retries | `cases/*/events.json`: `event_type = agent_retry` |
| Injected faults planned / delivered | `cases/*/v15-interface.jsonl`: `armed` and `checkpoint` with `behavior_changed` |
| Repairs | agent deliverables named `*_repaired*`, `*FAILED_v1*`, `*corrected*`, and replay repair records (`*_repair_record.json`) in `deliverables/` |
| Review gates (plan / tool / review) and who approved | `cases/*/auto-approvals.jsonl`, `cases/*/plan_approvals.jsonl` (all approved automatically in the isolated sandbox; no human interventions) |
| Authorization decisions | `cases/*/scope_checks.jsonl` (`decision`: allow / native_metadata_read; no denials recorded) |

## 7. Reference pipeline (Rule)
Source: v1.5 benchmark package `rule_baseline/` (11 files, sha256 in `results/Rule_R02/T##/run_manifest.json` → `source_sha256`). Evaluator-side fault injection: `evaluator_only/run_rule_suite.py` and `evaluator_only/fault_checkpoint.py`.
