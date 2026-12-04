"""Build and cache the worker-side LangGraph application.

This module owns only graph topology and checkpoint wiring. Node behavior,
event emission, and `Run` lifecycle management live elsewhere so topology
changes can be reviewed independently from execution semantics.
"""

from langgraph.graph import StateGraph, END, START
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import AsyncConnection
from psycopg.rows import dict_row

from infra.config import settings
from contracts.state import AgentState
from agent_worker.nodes.planner_agent import planner_agent_node
from agent_worker.nodes.planner_tools import planner_tools_node
from agent_worker.nodes.select_next_todo import select_next_todo_node
from agent_worker.nodes.todo_agent import todo_agent_node
from agent_worker.nodes.tools import tools_node
from agent_worker.nodes.summary import summary_node
from agent_worker.nodes.router import router_node
from agent_worker.nodes.chat import chat_node
from agent_worker.nodes.human_review import wait_for_review_node
from agent_worker.routes import (
    route_from_planner,
    route_after_select_todo,
    route_from_todo_agent,
    route_from_router,
    route_after_review,
    route_after_tools,
)


def _build_graph_structure():
    """Build the LangGraph topology without checkpoint storage."""
    builder = StateGraph(AgentState)

    builder.add_node("planner_agent", planner_agent_node)
    builder.add_node("planner_tools", planner_tools_node)
    builder.add_node("select_next_todo", select_next_todo_node)
    builder.add_node("todo_agent", todo_agent_node)
    builder.add_node("tools", tools_node)
    builder.add_node("summarize", summary_node)
    builder.add_node("router", router_node)
    builder.add_node("chat", chat_node)
    builder.add_node("wait_for_review", wait_for_review_node)

    builder.add_edge(START, "router")

    builder.add_conditional_edges(
        "router",
        route_from_router,
        {"planner_agent": "planner_agent", "chat": "chat"},
    )

    builder.add_edge("chat", END)

    builder.add_conditional_edges(
        "planner_agent",
        route_from_planner,
        {
            "planner_agent": "planner_agent",
            "planner_tools": "planner_tools",
            "select_next_todo": "select_next_todo",
            "wait_for_review": "wait_for_review",
        },
    )

    builder.add_edge("planner_tools", "planner_agent")

    builder.add_conditional_edges(
        "wait_for_review",
        route_after_review,
        {
            "planner_agent": "planner_agent",
            "select_next_todo": "select_next_todo",
        },
    )

    builder.add_conditional_edges(
        "select_next_todo",
        route_after_select_todo,
        {
            "planner_agent": "planner_agent",
            "todo_agent": "todo_agent",
            "summarize": "summarize",
        },
    )
    builder.add_edge("summarize", END)

    builder.add_conditional_edges(
        "todo_agent",
        route_from_todo_agent,
        {
            "tools": "tools",
            "select_next_todo": "select_next_todo",
        },
    )

    builder.add_conditional_edges(
        "tools",
        route_after_tools,
        {
            "tools": "tools",
            "todo_agent": "todo_agent",
            "planner_agent": "planner_agent",
            "select_next_todo": "select_next_todo",
            "wait_for_review": "wait_for_review",
        },
    )

    return builder


# Singleton instances for the current worker process.
_conn: AsyncConnection | None = None
_checkpointer: AsyncPostgresSaver | None = None
_app = None


async def create_checkpointer() -> AsyncPostgresSaver:
    """Create the Postgres checkpointer shared by this worker process.

    Returns:
        AsyncPostgresSaver: Initialized checkpointer reusable by the compiled graph.
    """
    global _conn, _checkpointer
    if _checkpointer is None:
        _conn = await AsyncConnection.connect(
            settings.DB_URL,
            autocommit=True,
            row_factory=dict_row,
        )
        _checkpointer = AsyncPostgresSaver(_conn)
        await _checkpointer.setup()
    return _checkpointer


def get_app():
    """Return the compiled LangGraph singleton for this worker process.

    Raises:
        RuntimeError: The caller requested the graph before checkpointer initialization.
    """
    global _app
    if _app is None:
        if _checkpointer is None:
            raise RuntimeError(
                "Checkpointer not initialized. Call create_checkpointer() first."
            )
        builder = _build_graph_structure()
        _app = builder.compile(checkpointer=_checkpointer)
        _app = _app.with_config({"run_name": "bio-agent"})
    return _app
