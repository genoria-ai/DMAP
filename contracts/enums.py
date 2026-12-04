"""Protocol vocabulary shared by the worker, API, and frontend.

These enums are the single authoritative source for cross-module lifecycle
states and event names. Any value change requires coordinated updates to all
producers and consumers that serialize or interpret it.
"""

from enum import Enum


# ── User ──────────────────────────────────────────────────────────────────────


class Role(str, Enum):
    """Application-level user role."""

    ADMIN = "admin"
    USER = "user"


# ── Session ───────────────────────────────────────────────────────────────────


class SessionStatus(str, Enum):
    """Conversation-level status outside an individual `Run`."""

    PLANNING = "planning"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


# ── Run ───────────────────────────────────────────────────────────────────────


class RunStatus(str, Enum):
    """Lifecycle status for execution of one user message.

    `INTERRUPT_WAITING` means the `Run` has checkpointed and can later resume.
    No worker is executing it at that moment, but it is intentionally
    nonterminal.
    """

    PENDING = "pending"  # Enqueued but not yet claimed by a worker.
    RUNNING = "running"
    INTERRUPT_WAITING = "interrupt_waiting"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"
    COMPLETED = "completed"
    FAILED = "failed"

    @classmethod
    def terminal_statuses(cls) -> set["RunStatus"]:
        """Return terminal states that cannot resume."""

        return {cls.CANCELLED, cls.COMPLETED, cls.FAILED}

    @property
    def is_terminal(self) -> bool:
        """Return whether this state ends the `Run` lifecycle."""

        return self in self.terminal_statuses()


# ── Message ───────────────────────────────────────────────────────────────────


class MessageRole(str, Enum):
    """Role of a message persisted to the database."""

    USER = "user"
    AI = "ai"
    SYSTEM = "system"


class Feedback(str, Enum):
    """Direction of user feedback in the lightweight feedback flow."""

    UP = "up"
    DOWN = "down"


# ── Todo ──────────────────────────────────────────────────────────────────────


class TodoStatus(str, Enum):
    """Execution status of a planner-generated todo."""

    PLANNED = "planned"
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SUPERSEDED = "superseded"


class WorkflowPhaseStatus(str, Enum):
    """Status of a workflow phase in the global phase plan."""

    PLANNED = "planned"
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SUPERSEDED = "superseded"


class PlanAction(str, Enum):
    """How the planner handles the current conversation plan."""

    RESUME_EXISTING = "resume_existing"
    ACTIVATE_NEXT_PHASE = "activate_next_phase"
    REVISE_PHASE = "revise_phase"
    REPLACE_FUTURE_PHASES = "replace_future_phases"
    CREATE_NEW_PLAN = "create_new_plan"


class RoutingMode(str, Enum):
    """Router's high-level entry decision for the current user request."""

    CHAT_SIMPLE = "chat_simple"
    TASK_NEW = "task_new"
    TASK_CONTINUE = "task_continue"
    RESUME_INTERRUPT = "resume_interrupt"
    OFF_TOPIC = "off_topic"


# ── Biosafety ────────────────────────────────────────────────────────────────


class BiosafetyRiskLevel(str, Enum):
    """Biosafety risk level.

    `UNKNOWN` covers files that cannot be parsed reliably but may still
    participate in an execution-oriented task.
    """

    NONE = "none"
    LOW = "low"
    UNKNOWN = "unknown"
    MEDIUM = "medium"
    HIGH = "high"
    BLOCKED = "blocked"


class BiosafetyRiskSource(str, Enum):
    """Evidence source for a risk decision."""

    USER_MESSAGE = "user_message"
    UPLOADED_FILE = "uploaded_file"
    ARTIFACT_EVIDENCE = "artifact_evidence"
    PLANNER_CONTEXT = "planner_context"
    TOOL_INPUT = "tool_input"


class BiosafetyRiskCategory(str, Enum):
    """Risk category."""

    BIO_MATERIAL_RISK = "bio_material_risk"
    CAPABILITY_RISK = "capability_risk"
    SYNTHESIS_RISK = "synthesis_risk"
    AUTOMATION_RISK = "automation_risk"
    DATA_OR_SAMPLE_RISK = "data_or_sample_risk"
    UNKNOWN = "unknown"


class BiosafetyBlockedAction(str, Enum):
    """Execution action constrained by biosafety state."""

    PLANNING = "planning"
    OPTIMIZATION = "optimization"
    ASSEMBLY_DESIGN = "assembly_design"
    SOP_GENERATION = "sop_generation"
    AUTOMATION_SCRIPT = "automation_script"
    ORDER_GENERATION = "order_generation"
    TOOL_EXECUTION = "tool_execution"


# ── Agent Event ───────────────────────────────────────────────────────────────


class AgentEventType(str, Enum):
    """Event names emitted by workers and consumed through SSE."""

    AGENT_RETRY = "agent_retry"
    STEP_STARTED = "step_started"
    STEP_UPDATED = "step_updated"
    STEP_FINISHED = "step_finished"
    TOOL_CALL_START = "tool_call_start"
    TOOL_CALL_CHUNK = "tool_call_chunk"
    TOOL_CALL_END = "tool_call_end"
    TODO_UPSERT = "todo_upsert"
    TODO_DELETE = "todo_delete"
    MSG_TOKEN = "msg_token"
    SUMMARY = "summary"
    INTERRUPT = "interrupt"
    AGENT_MESSAGE = "agent_message"
    ARTIFACT_PROPOSAL = "artifact_proposal"
    USER_ACTION = "user_action"
    CONTEXT_USAGE = "context_usage"
    RELEASE_ATTESTATION = "release_attestation"
    BIOSAFETY_STATE_CHANGED = "biosafety_state_changed"
    RUN_CANCEL_REQUESTED = "run_cancel_requested"
    RUN_CANCELLED = "run_cancelled"
    STREAM_END = "stream_end"
    STREAM_PAUSED = "stream_paused"
    # A1.2: Nonterminal warning before an expiring review card is finalized.
    REVIEW_EXPIRING_SOON = "review_expiring_soon"
    ERROR = "error"
    HEARTBEAT = "heartbeat"


class ToolStatus(str, Enum):
    """Standardized tool-execution status exposed to the UI."""

    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    WARNING = "warning"
    FAILED = "failed"


# ── Sandbox ───────────────────────────────────────────────────────────────────


class SandboxState(str, Enum):
    """Persisted sandbox lifecycle state."""

    IDLE = "idle"
    CREATING = "creating"
    RUNNING = "running"
    PAUSED = "paused"
    DEAD = "dead"


# ── Artifact ──────────────────────────────────────────────────────────────────


class ArtifactVisibility(str, Enum):
    """Artifact visibility scope."""

    PRIVATE = "private"
    PUBLIC = "public"


# ── Document Parse ────────────────────────────────────────────────────────────


class DocumentParseJobStatus(str, Enum):
    """PDF/document parsing job lifecycle."""

    QUEUED = "queued"
    UPLOADING_TO_MINERU = "uploading_to_mineru"
    PARSING = "parsing"
    DOWNLOADING = "downloading"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class DocumentParseArtifactRole(str, Enum):
    """Stable roles for files inside a document parse bundle."""

    SOURCE_PDF = "source_pdf"
    FULL_MARKDOWN = "full_markdown"
    CONTENT_LIST = "content_list"
    MIDDLE_JSON = "middle_json"
    IMAGE = "image"
    PARSE_MANIFEST = "parse_manifest"
    PAGE_MAP = "page_map"
    SOURCE_MAP = "source_map"
    QUALITY_REPORT = "quality_report"
    OTHER = "other"


# ── Code Design / Lab Automation v9 ──────────────────────────────────────────


class CodeDesignStage(str, Enum):
    """Fixed stages in the expert v9 protocol-to-code pipeline."""

    STAGE1_PROTOCOL_TO_MANUAL_SOP = "stage1_protocol_to_manual_sop"
    STAGE2_MANUAL_TO_DEVICE_SOP = "stage2_manual_to_device_sop"
    STAGE3_DEVICE_SOP_TO_SCRIPT = "stage3_device_sop_to_script"


class CodeDesignRunKind(str, Enum):
    """Roles of context-isolated runs within one stage."""

    BUILD = "build"
    REVIEW = "review"
    REPAIR = "repair"
    PREFLIGHT = "preflight"


class CodeDesignContextPolicy(str, Enum):
    """Policy governing context available to stage and review runs."""

    ARTIFACT_ONLY = "artifact_only"
    ARTIFACT_PLUS_USER_FEEDBACK = "artifact_plus_user_feedback"


class CodeDesignArtifactRole(str, Enum):
    """Role assigned to each file in a code-design artifact bundle."""

    SOURCE_PROTOCOL = "source_protocol"
    DESIGN_HANDOFF = "design_handoff"
    SEQUENCE_IDENTITY = "sequence_identity"
    SEQUENCE_IDENTITY_APPROVAL = "sequence_identity_approval"
    OPTIMIZATION_REPORT = "optimization_report"
    PRIMER_DESIGN = "primer_design"
    SOURCE_FASTA = "source_fasta"
    OLIGO_ORDER = "oligo_order"
    ERROR_CORRECTION_PLAN = "error_correction_plan"
    VECTOR_HOMOLOGY_JUNCTION = "vector_homology_junction"
    PROTOCOL_PARAMETER_MANIFEST = "protocol_parameter_manifest"
    PROTOCOL_ACTION_MANIFEST = "protocol_action_manifest"
    PROTOCOL_ACTION_DRAFT = "protocol_action_draft"
    HARDWARE_BINDING = "hardware_binding"
    TRANSLATION_TRACE = "translation_trace"
    EXPORT_TRACE = "export_trace"
    OFFLINE_BUNDLE = "offline_bundle"
    VENDOR_SDK = "vendor_sdk"
    EXPERIMENT_CONTEXT = "experiment_context"
    STAGE_CONTEXT = "stage_context"
    MANUAL_SOP = "manual_sop"
    DEVICE_SOP = "device_sop"
    ALPHATOOL_SCRIPT = "alphatool_script"
    OUTPUT_PROTOCOL_JSON = "output_protocol_json"
    BUILD_REPORT = "build_report"
    PREFLIGHT_REPORT = "preflight_report"
    SDK_INTERFACE_CONTRACT = "sdk_interface_contract"
    REVIEW_PAYLOAD = "review_payload"
    CONTEXT_HANDOFF = "context_handoff"
    SESSION_LOG = "session_log"
    EXPERT_REVIEW_FORM = "expert_review_form"
    RUBRIC_JSON = "rubric_json"
    RUBRIC_REPORT = "rubric_report"
    VALIDATION_REPORT = "validation_report"
    REVIEW_RESULT = "review_result"
    HARDWARE_PROFILE = "hardware_profile"
    INPUT_MANIFEST = "input_manifest"
    OUTPUT_MANIFEST = "output_manifest"
    INPUT_INVENTORY = "input_inventory"
    TARGET_SET = "target_set"
    OLIGO_SET = "oligo_set"
    OLIGO_VALIDATION_REPORT = "oligo_validation_report"
    STAGE_BUNDLE_MANIFEST = "stage_bundle_manifest"
    OTHER = "other"


class CodeDesignBundleKind(str, Enum):
    """Stable purpose classification for an artifact bundle."""

    STAGE_INPUT = "stage_input"
    STAGE_OUTPUT = "stage_output"
    REVIEW_OUTPUT = "review_output"
    REPAIR_OUTPUT = "repair_output"
    PREFLIGHT_OUTPUT = "preflight_output"


class CodeDesignCheckStatus(str, Enum):
    """Shared result vocabulary for validator, preflight, and rubric gates."""

    PASS = "pass"
    WARN = "warn"
    FAIL = "fail"
    ERROR = "error"
    SKIPPED = "skipped"


class ReviewFindingSeverity(str, Enum):
    """Severity assigned to a review finding."""

    INFO = "info"
    MINOR = "minor"
    MAJOR = "major"
    FATAL = "fatal"


class ReviewDecision(str, Enum):
    """Structured conclusion of a review run."""

    APPROVED = "approved"
    CHANGES_REQUESTED = "changes_requested"
    BLOCKED = "blocked"
    NEEDS_EXPERT = "needs_expert"
