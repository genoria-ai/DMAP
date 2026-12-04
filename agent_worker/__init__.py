"""
agent_worker — Stateless Agent Worker service.

Consumes tasks from Redis Queue, runs LangGraph, produces events to Redis Stream.
MUST NOT import from api_service/.
"""
