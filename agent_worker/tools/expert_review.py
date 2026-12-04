"""Schema-only tool contract for requesting human expert review.

The tools node implements the actual interrupt and resume behavior. This
module defines only the contract exposed to the planner and executor models.
"""

from langchain_core.tools import tool


@tool
def request_expert_review(
    review_type: str,
    summary: str,
    reasoning: str,
    data: dict,
    options: list,
    review_contract_required: bool = False,
    review_contract_id: str | None = None,
    review_contract: dict | None = None,
) -> str:
    """Pause execution and request a decision from a human expert.

    Args:
        review_type: Review type used by the frontend to select the expert-review
            interface, for example ``optimization_review``.
        summary: Factual summary of the work being reviewed.
        reasoning: The agent's recommendation and supporting rationale.
        data: Structured payload rendered by the expert-review interface.
        options: Exact typed actions emitted by the producing Skill. For a
            contract-bound review, pass the producer's actions unchanged; do
            not invent a generic approval, revision, or cancellation set.
        review_contract_required: Whether this producer requires its versioned
            Skill interaction contract to define the review copy and actions.
        review_contract_id: Stable ID of the producing Skill interaction
            contract. It is accepted only with ``review_contract``.
        review_contract: Path-and-SHA-256 binding to the exact producing Skill
            interaction contract. The worker loads and validates the declared
            interaction; it never derives controls from ``review_type`` or prose.

    Returns:
        Placeholder text. During real execution, the worker intercepts the tool
        call before this function body, emits an interrupt, and injects the human
        response when execution resumes.
    """
    # The worker intercepts this call and emits an interrupt. It synthesizes the
    # executor-visible ToolMessage after the run resumes.
    return "This tool is handled by interrupt mechanism"
