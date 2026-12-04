"""
infra — Shared infrastructure layer (config, database, redis, R2 client).

This package is used by both api_service/ and agent_worker/.
It MUST NOT import from api_service/ or agent_worker/.
It MAY import from contracts/.
"""
