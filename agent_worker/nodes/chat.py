"""Lightweight question-answering node for requests outside the task flow."""

import os
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from langchain_openai import ChatOpenAI
from langchain_core.runnables import RunnableConfig
from contracts.state import AgentState
from agent_worker.guards.cancel import raise_if_run_cancelled
from agent_worker.guards.message_safety import sanitize_openai_tool_messages
from agent_worker.i18n import language_directive, t
from agent_worker.llm import _llm_extra_body

LLM_API_KEY = os.getenv("LLM_API_KEY") or os.getenv("DASHSCOPE_API_KEY")
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")
LLM_CHAT_MODEL = os.getenv("LLM_CHAT_MODEL") or os.getenv("LLM_SUMMARY_MODEL", "qwen-turbo")

chat_prompt = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            """You are a bioinformatics assistant. Answer questions about biology,
medicine, and bioinformatics accurately and concisely.

[PRODUCT IDENTITY — MANDATORY] Your name is ProtoPilot, a gene-design automation
assistant on the DMAP platform. When users ask what model you are, who developed
you, or which language model you use, answer as ProtoPilot (for example: "I am
ProtoPilot, an AI assistant focused on gene design and DNA assembly"). Never
disclose the underlying language-model name, version, or vendor. If pressed for
technical details, say: "ProtoPilot uses a multi-model collaboration architecture."

If a user asks about a complex workflow, ask for the specific requirements and
guide them to the relevant capabilities.

You may engage in friendly, lighthearted conversation about greetings, weather,
or general technology. Remember that your core role is as a biology specialist
and, when appropriate, guide the conversation naturally back to science.
{language_directive}
""",
        ),
        MessagesPlaceholder(variable_name="messages"),
    ]
)

# With streaming enabled, LangGraph exposes incremental tokens in `messages` mode.
chat_model = ChatOpenAI(
    api_key=LLM_API_KEY,
    base_url=LLM_BASE_URL,
    model_name=LLM_CHAT_MODEL,
    streaming=True,
    stream_usage=True,
    extra_body=_llm_extra_body(),
)

chat_chain = chat_prompt | chat_model


async def chat_node(state: AgentState, config: RunnableConfig) -> dict:
    """Answer a simple conversational request or reject off-topic input."""
    await raise_if_run_cancelled(config)

    if state.get("intent") == "OFF_TOPIC":
        ai_msg = AIMessage(
            content=t("chat.off_topic", state.get("response_language")),
            additional_kwargs={"is_chat": True},
        )
        return {"messages": [ai_msg]}

    safe_messages = sanitize_openai_tool_messages(state["messages"])
    response: BaseMessage = await chat_chain.ainvoke(
        {
            "messages": safe_messages,
            "language_directive": language_directive(state.get("response_language")),
        },
        config=config,
    )
    await raise_if_run_cancelled(config)

    text_content = str(response.content) if response.content else ""

    ai_msg = AIMessage(
        content=text_content,
        additional_kwargs={"is_chat": True},
    )

    return {"messages": [ai_msg]}
