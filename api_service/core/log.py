import json
import sys

from loguru import logger

from infra.config import is_dev


def _serialize_record(record: dict) -> str:
    """Serialize a Loguru record as a flat JSON line for log ingestion."""
    extra = dict(record.get("extra") or {})
    payload = {
        "timestamp": record["time"].isoformat(),
        "level": record["level"].name,
        "logger": record["name"],
        "module": record["module"],
        "function": record["function"],
        "line": record["line"],
        "message": record["message"],
        **extra,
    }

    exception = record.get("exception")
    if exception:
        payload["exception"] = str(exception)

    return json.dumps(payload, ensure_ascii=False) + "\n"


def _json_sink(message) -> None:
    """Loguru sink callback used in production."""
    sys.stdout.write(_serialize_record(message.record))


def setup_logging():
    """
    Configure Loguru logging.
    Call this at the beginning of application startup so every module uses the
    same logging configuration.
    """
    # Remove the default handler.
    logger.remove()

    if is_dev():
        # Development: colored stderr output.
        logger.add(
            sys.stderr,
            level="DEBUG",
            format="<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | <level>{level: <8}</level> | <cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - <level>{message}</level>",
            enqueue=True,
        )
        # Retain file logs in development for debugging.
        logger.add(
            "logs/agent.log",
            rotation="10 MB",
            retention="3 days",
            level="DEBUG",
            enqueue=True,
        )
    else:
        # Production: emit flat JSON to stdout without Loguru's nested record.
        logger.add(
            _json_sink,
            level="INFO",
            enqueue=True,
            backtrace=False,
            diagnose=False,
        )
