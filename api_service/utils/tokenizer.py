import json
import threading
from typing import List, Union, Dict, Any, Optional
from loguru import logger
from langchain_core.messages import BaseMessage, AIMessage

try:
    import dashscope
except ImportError:
    dashscope = None


class DashScopeTokenizer:
    _instance = None
    _lock = threading.Lock()

    def __new__(cls):
        if not cls._instance:
            with cls._lock:
                if not cls._instance:
                    cls._instance = super(DashScopeTokenizer, cls).__new__(cls)
                    cls._instance._initialize()
        return cls._instance

    def _initialize(self):
        self.tokenizer = None
        self.enabled = False

        if not dashscope:
            logger.warning("DashScope SDK not installed. Token counting disabled.")
            return

        try:
            self.tokenizer = dashscope.get_tokenizer("qwen-plus")
            self.enabled = True
            logger.info("DashScope tokenizer initialized.")
        except Exception as e:
            logger.error(f"Failed to initialize DashScope tokenizer: {e}")
            self.enabled = False

    def count_tokens(self, text: str) -> int:
        """
        Count tokens in text.
        If the tokenizer is unavailable or fails, fall back to character count.
        """
        if not self.enabled or not self.tokenizer:
            return len(text)

        try:
            tokens = self.tokenizer.encode(text)
            return len(tokens)
        except Exception as e:
            logger.warning(f"Error counting tokens: {e}")
            return len(text)

    def count_messages_tokens(self, messages: List[Union[BaseMessage, dict]]) -> int:
        """
        Estimate tokens for a message list by concatenating content.
        This simplified calculation excludes ChatML tag overhead.
        """
        if not messages:
            return 0

        total_text = ""
        for msg in messages:
            content = ""
            if isinstance(msg, BaseMessage):
                content = str(msg.content)
            elif isinstance(msg, dict):
                content = str(msg.get("content", ""))

            total_text += content

        return self.count_tokens(total_text)


# ChatML format-overhead constant.
CHATML_MSG_OVERHEAD = 4  # Approximately four tokens per message.


class ContextTokenCalculator:
    """
    Context-aware token calculator.
    Compute full prompt length for the current node or phase, including system
    prompts, template variables, and skill_index.
    """

    _instance = None
    _lock = threading.Lock()

    def __new__(cls):
        if not cls._instance:
            with cls._lock:
                if not cls._instance:
                    cls._instance = super(ContextTokenCalculator, cls).__new__(cls)
                    cls._instance._initialize()
        return cls._instance

    def _initialize(self):
        self._base_tokenizer = DashScopeTokenizer()
        # Cache token counts for static prompts.
        self._prompt_cache: Dict[str, int] = {}
        # Load prompts lazily to avoid circular imports.
        self._prompts_loaded = False

    def _ensure_prompts_loaded(self):
        """Load prompt templates lazily to avoid circular imports."""
        if self._prompts_loaded:
            return

        try:
            from agent_worker.prompts.planner import SYSTEM_PROMPT as PLANNER_SYSTEM
            from agent_worker.prompts.planner import USER_PROMPT as PLANNER_USER
            from agent_worker.prompts.executor import SYSTEM_PROMPT as EXECUTOR_SYSTEM
            from agent_worker.prompts.executor import USER_PROMPT as EXECUTOR_USER
            from agent_worker.prompts.summary import SYSTEM_PROMPT as SUMMARY_SYSTEM
            from agent_worker.prompts.summary import USER_PROMPT as SUMMARY_USER
            from agent_worker.nodes.router import ROUTER_SYSTEM_TEMPLATE
            from agent_worker.nodes.chat import chat_prompt

            self._planner_system = PLANNER_SYSTEM
            self._planner_user = PLANNER_USER
            self._executor_system = EXECUTOR_SYSTEM
            self._executor_user = EXECUTOR_USER
            self._summary_system = SUMMARY_SYSTEM
            self._summary_user = SUMMARY_USER
            self._router_system_template = ROUTER_SYSTEM_TEMPLATE
            self._chat_system = chat_prompt.messages[0].prompt.template

            self._prompts_loaded = True
            logger.info("[ContextTokenCalculator] Prompts loaded successfully.")
        except Exception as e:
            logger.error(f"[ContextTokenCalculator] Failed to load prompts: {e}")
            self._planner_system = ""
            self._planner_user = ""
            self._executor_system = ""
            self._executor_user = ""
            self._summary_system = ""
            self._summary_user = ""
            self._router_system_template = ""
            self._chat_system = ""
            self._prompts_loaded = True

    def _count_tokens(self, text: str) -> int:
        """Count tokens through the configured base tokenizer."""
        return self._base_tokenizer.count_tokens(text)

    def _count_messages_full(self, messages: List[Union[BaseMessage, dict]]) -> int:
        """
        Count complete message-list tokens, including content, structured
        tool_calls, and ChatML formatting overhead.
        """
        if not messages:
            return 0

        total = 0
        for msg in messages:
            # 1. content
            content = ""
            if isinstance(msg, BaseMessage):
                content = str(msg.content) if msg.content else ""

                # 2. tool_calls (AIMessage)
                if isinstance(msg, AIMessage) and msg.tool_calls:
                    # Include the JSON representation of structured tool calls.
                    tool_calls_json = json.dumps(
                        [
                            {"name": tc.get("name", ""), "args": tc.get("args", {})}
                            for tc in msg.tool_calls
                        ],
                        ensure_ascii=False,
                    )
                    content += tool_calls_json

            elif isinstance(msg, dict):
                content = str(msg.get("content", ""))
                # Handle tool calls represented as dictionaries.
                if "tool_calls" in msg and msg["tool_calls"]:
                    content += json.dumps(msg["tool_calls"], ensure_ascii=False)

            total += self._count_tokens(content)
            # 4. ChatML formatting overhead.
            total += CHATML_MSG_OVERHEAD

        return total

    def _get_cached_or_compute(self, cache_key: str, text: str) -> int:
        """Return a cached token count, computing and caching when absent."""
        if cache_key not in self._prompt_cache:
            self._prompt_cache[cache_key] = self._count_tokens(text)
        return self._prompt_cache[cache_key]

    def clear_cache(self):
        """Clear cached counts after skill_index changes."""
        self._prompt_cache.clear()
        logger.info("[ContextTokenCalculator] Cache cleared.")

    def calculate_for_router(
        self, messages: List[Union[BaseMessage, dict]], skill_index: str
    ) -> int:
        """Calculate context tokens for the router node."""
        self._ensure_prompts_loaded()

        # System prompt with skill_index.
        system_prompt = self._router_system_template.format(skill_index=skill_index)
        system_tokens = self._count_tokens(system_prompt) + CHATML_MSG_OVERHEAD

        messages_tokens = self._count_messages_full(messages[-5:])

        return system_tokens + messages_tokens

    def calculate_for_chat(self, messages: List[Union[BaseMessage, dict]]) -> int:
        """Calculate context tokens for the chat node."""
        self._ensure_prompts_loaded()

        # Static, cacheable system prompt.
        system_tokens = (
            self._get_cached_or_compute("chat_system", self._chat_system)
            + CHATML_MSG_OVERHEAD
        )

        # messages
        messages_tokens = self._count_messages_full(messages)

        logger.debug(
            f"[calculate_for_chat] system_prompt_len={len(self._chat_system)}, "
            f"system_tokens={system_tokens}, messages_tokens={messages_tokens}"
        )

        return system_tokens + messages_tokens

    def calculate_for_planner(
        self,
        messages: List[Union[BaseMessage, dict]],
        goal: str,
        skill_index: str,
        existing_todos: str,
    ) -> int:
        """Calculate context tokens for the planner node."""
        self._ensure_prompts_loaded()

        # System prompt with skill_index.
        system_prompt = self._planner_system.format(skill_index=skill_index)
        system_tokens = self._count_tokens(system_prompt) + CHATML_MSG_OVERHEAD

        # User prompt with goal and existing_todos.
        user_prompt = self._planner_user.format(
            goal=goal, existing_todos=existing_todos
        )
        user_tokens = self._count_tokens(user_prompt) + CHATML_MSG_OVERHEAD

        # conversation messages
        messages_tokens = self._count_messages_full(messages)

        return system_tokens + user_tokens + messages_tokens

    def calculate_for_executor(
        self,
        messages: List[Union[BaseMessage, dict]],
        goal: str,
        todo_description: str,
    ) -> int:
        """Calculate context tokens for the executor (todo_agent) node."""
        self._ensure_prompts_loaded()

        # Static, cacheable system prompt.
        system_tokens = (
            self._get_cached_or_compute("executor_system", self._executor_system)
            + CHATML_MSG_OVERHEAD
        )

        # User prompt with goal and todo_description.
        user_prompt = self._executor_user.format(
            goal=goal, todo_description=todo_description
        )
        user_tokens = self._count_tokens(user_prompt) + CHATML_MSG_OVERHEAD

        # conversation messages
        messages_tokens = self._count_messages_full(messages)

        return system_tokens + user_tokens + messages_tokens

    def calculate_for_summary(
        self,
        messages: List[Union[BaseMessage, dict]],
        goal: str,
        todos_json: str,
        steps_json: str,
    ) -> int:
        """Calculate context tokens for the summary node."""
        self._ensure_prompts_loaded()

        # Static, cacheable system prompt.
        system_tokens = (
            self._get_cached_or_compute("summary_system", self._summary_system)
            + CHATML_MSG_OVERHEAD
        )

        # User prompt with goal, todos_json, and steps_json.
        user_prompt = self._summary_user.format(
            goal=goal, todos_json=todos_json, steps_json=steps_json
        )
        user_tokens = self._count_tokens(user_prompt) + CHATML_MSG_OVERHEAD

        # conversation messages
        messages_tokens = self._count_messages_full(messages)

        return system_tokens + user_tokens + messages_tokens

    def calculate_current_context(
        self, state: Dict[str, Any], skill_index: Optional[str] = None
    ) -> int:
        """
        Infer the next likely LLM call from state and calculate its context
        token count.

        Routing logic:
        - intent == None -> router (using the resulting intent afterward)
        - intent == "CHAT" or "OFF_TOPIC" -> chat
        - intent == "TASK", current_todo == None -> planner
        - intent == "TASK", current_todo != None -> executor
        - all todos done -> summary
        """
        messages = state.get("messages", [])
        intent = state.get("intent")
        current_todo = state.get("current_todo")
        todos = state.get("todos", [])
        goal = state.get("goal", "")

        logger.debug(
            f"[ContextTokenCalculator] State: intent={intent}, "
            f"current_todo={current_todo}, messages_count={len(messages)}, "
            f"goal_len={len(goal)}, todos_count={len(todos)}"
        )

        # Resolve skill_index when the caller did not provide it.
        if skill_index is None:
            try:
                from agent_worker.skill_manager import skill_manager

                skill_index = skill_manager.get_skill_index_for_prompt()
            except Exception:
                skill_index = ""

        # Infer the current phase.
        if intent is None:
            result = self.calculate_for_router(messages, skill_index)
            logger.info(f"[ContextTokenCalculator] Router path -> {result} tokens")
            return result

        if intent in ("CHAT", "OFF_TOPIC"):
            result = self.calculate_for_chat(messages)
            logger.info(f"[ContextTokenCalculator] Chat path -> {result} tokens")
            return result

        if intent == "TASK":
            # Check whether every todo is complete.
            all_done = todos and all(
                t.get("status") == "done" if isinstance(t, dict) else t.status == "done"
                for t in todos
            )
            if all_done:
                todos_json = json.dumps(
                    [t if isinstance(t, dict) else t.model_dump() for t in todos],
                    ensure_ascii=False,
                )
                steps = state.get("steps", [])
                steps_json = json.dumps(steps, ensure_ascii=False)
                result = self.calculate_for_summary(
                    messages, goal, todos_json, steps_json
                )
                logger.info(f"[ContextTokenCalculator] Summary path -> {result} tokens")
                return result

            if current_todo is not None:
                todo_desc = ""
                for t in todos:
                    tid = t.get("id") if isinstance(t, dict) else t.id
                    if tid == current_todo:
                        todo_desc = (
                            t.get("description")
                            if isinstance(t, dict)
                            else t.description
                        )
                        break
                result = self.calculate_for_executor(messages, goal, todo_desc)
                logger.info(
                    f"[ContextTokenCalculator] Executor path -> {result} tokens"
                )
                return result

            existing_todos_json = json.dumps(
                [t if isinstance(t, dict) else t.model_dump() for t in todos],
                ensure_ascii=False,
            )
            result = self.calculate_for_planner(
                messages, goal, skill_index, existing_todos_json
            )
            logger.info(f"[ContextTokenCalculator] Planner path -> {result} tokens")
            return result

        # Fallback: count only messages.
        result = self._count_messages_full(messages)
        logger.info(f"[ContextTokenCalculator] Fallback path -> {result} tokens")
        return result


# Global tokenizer reused by lightweight callers.
_tokenizer = DashScopeTokenizer()


def count_tokens(text: str) -> int:
    return _tokenizer.count_tokens(text)


def count_messages_tokens(messages: List[Union[BaseMessage, dict]]) -> int:
    return _tokenizer.count_messages_tokens(messages)


# Context-aware token-calculator singleton.
context_token_calculator = ContextTokenCalculator()
