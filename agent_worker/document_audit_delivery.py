"""Publish a verified read-only document audit as one run-owned attachment."""

from __future__ import annotations

import ast
import asyncio
import json
from collections.abc import Iterable, Mapping
from pathlib import PurePosixPath
from uuid import UUID

from botocore.exceptions import ClientError
from sqlalchemy import select

from contracts.enums import RunStatus
from agent_worker.uploaded_input_todo_materializer import _todo_sources
from infra.config import settings
from infra.database import async_session
from infra.public_artifact import normalize_sha256, project_public_artifact_bytes, sha256_bytes
from infra.r2_client import compute_storage_prefix, get_r2_client
from models.artifact import Artifact
from models.run import Run
from models.session import Session

DOCUMENT_AUDIT_FILE_NAME = "final-document-audit.md"
_SOURCE = "document_audit_delivery"
_ROLE = "document_audit_report"
_CONTENT_TYPE = "text/markdown; charset=utf-8"


def _store_verified(key: str, content: bytes, metadata: dict[str, str]) -> str | None:
    """Create once and compare the actual stored bytes, even on a retry."""
    client = get_r2_client()
    destination = {"Bucket": settings.R2_GLOBAL_BUCKET, "Key": key}
    created_etag = None
    try:
        result = client.put_object(
            **destination, Body=content, ContentType=_CONTENT_TYPE, Metadata=metadata,
            IfNoneMatch="*",
        )
        created_etag = result["ETag"]
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") not in {"412", "PreconditionFailed"}:
            raise

    try:
        response = client.get_object(**destination)
        body = response["Body"]
        try:
            stored = body.read(len(content) + 1)
        finally:
            body.close()
        if response.get("Metadata") != metadata or sha256_bytes(stored) != metadata["sha256"]:
            raise ValueError("document audit report read-back checksum or ownership mismatch")
    except Exception:
        # Only the creator can compensate. A conditional deletion also protects
        # an object which another writer replaced after this PUT.
        if created_etag:
            client.delete_object(**destination, IfMatch=created_etag)
        raise
    return created_etag


def _draft_key(key: str) -> bool:
    path = PurePosixPath(key)
    return bool(
        path.parts and not path.is_absolute() and path.as_posix() == key
        and ".." not in path.parts and "\\" not in key and "\x00" not in key
        and path.suffix.lower() in {".md", ".json"}
        and path.parts[0] not in {"uploads", "artifact_revisions"}
        and path.name not in {"input_inventory.json", DOCUMENT_AUDIT_FILE_NAME}
    )


def _literal_path(node, names):
    """Resolve path literals and straight-line aliases without executing code."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return names.get(node.id)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        parts = [_literal_path(node.left, names), _literal_path(node.right, names)]
    elif isinstance(node, ast.Call) and ast.unparse(node.func) in {"Path", "pathlib.Path", "os.path.join"}:
        parts = [_literal_path(arg, names) for arg in node.args]
    else:
        return None
    return str(PurePosixPath(*parts)) if parts and all(parts) else None


def _written_document_keys(code):
    """Paths of explicit writes on the unconditional top-level Python path."""
    if not isinstance(code, str) or len(code) > 128_000:
        return set()
    names, keys = {}, set()
    try:
        for statement in ast.parse(code).body:
            value = getattr(statement, "value", None)
            calls = ([item.context_expr for item in statement.items]
                     if isinstance(statement, ast.With) else [value])
            for call in calls:
                if not isinstance(call, ast.Call):
                    continue
                fn = call.func
                if isinstance(fn, ast.Attribute) and fn.attr in {"write_text", "write_bytes"}:
                    path = _literal_path(fn.value, names)
                else:
                    if isinstance(fn, ast.Name) and fn.id == "open":
                        path_node = call.args[0] if call.args else None
                        mode_index = 1
                    elif isinstance(fn, ast.Attribute) and fn.attr == "open":
                        path_node = fn.value
                        mode_index = 0
                    else:
                        continue
                    kwargs = {kw.arg: kw.value for kw in call.keywords}
                    path = _literal_path(path_node or kwargs.get("file"), names)
                    mode = _literal_path(call.args[mode_index] if len(call.args) > mode_index else kwargs.get("mode"), names)
                    if mode not in {"w", "wb", "wt", "x", "xb", "xt"}:
                        continue
                if path and path.startswith("/home/user/bucket/"):
                    key = path.removeprefix("/home/user/bucket/")
                    if _draft_key(key):
                        keys.add(key)
            if isinstance(statement, ast.Assign):
                for target in statement.targets:
                    if isinstance(target, ast.Name):
                        names[target.id] = _literal_path(value, names)
    except (SyntaxError, ValueError, RecursionError):
        return set()
    return keys


def document_audit_draft_keys(state: Mapping) -> list[str]:
    """Identify report candidates in successful writes of the current audit's steps."""
    todos = {todo["id"]: todo for todo in state.get("todos") or [] if todo.get("id")}
    inputs = set()
    candidates = set()
    for step in state.get("steps") or []:
        todo = todos.get(step.get("todo_id"), {})
        context = todo.get("context") or {}
        kind = todo.get("todo_type") or context.get("todo_type")
        if kind == "upload_inspection":
            inputs.update(_todo_sources(todo))
        else:
            inputs.update(_todo_sources({"entry_artifact": todo.get("entry_artifact"),
                                        "context": {"input_artifacts": context.get("input_artifacts")}}))
        for run in step.get("tool_runs") or []:
            args = run.get("input") or {}
            if run.get("name") in {"inspect_uploaded_inputs", "read_uploaded_input_facts"}:
                if inventory_path := args.get("inventory_path"):
                    inputs.add(str(inventory_path).removeprefix("/home/user/bucket/"))
                continue
            if (
                todo.get("status") != "done" or kind == "upload_inspection"
                or run.get("name") != "run_code" or run.get("status") != "done" or run.get("error")
                or args.get("language", "python") != "python"
            ):
                continue
            output = run.get("output")
            if isinstance(output, str):
                try:
                    output = json.loads(output)
                except (ValueError, RecursionError):
                    continue
            if (isinstance(output, Mapping) and type(output.get("exit_code")) is int
                    and output["exit_code"] == 0 and not output.get("error")):
                candidates.update(_written_document_keys(args.get("code")))
    # The workspace preparer can place a basename-only copy of an upload at
    # the workspace root. A matching input name has ambiguous authorship.
    inputs.update(PurePosixPath(key).name for key in list(inputs) if key.startswith("uploads/"))
    return sorted(candidates - inputs)


async def _superseded_drafts(db, run: Run, prefix: str, draft_keys: Iterable[str]) -> list[dict]:
    """Bind declared working documents to uniquely current-run provenance."""
    storage_keys = {f"{prefix}/{key}" for key in draft_keys if isinstance(key, str) and _draft_key(key)}
    if not storage_keys:
        return []
    result = await db.execute(select(Artifact).where(
        Artifact.session_id == run.session_id,
        Artifact.storage_key.in_(storage_keys), Artifact.is_deleted.is_(False),
    ).order_by(Artifact.storage_key))
    rows = result.scalars().all()
    ambiguous = {row.storage_key for row in rows if row.run_id not in {None, run.id}
                 or row.source_tool in {"user_upload", "inspect_uploaded_inputs", _SOURCE}}
    return [
        {"artifact_id": str(row.id), "key": row.storage_key.removeprefix(prefix + "/"),
         "sha256": checksum}
        for row in rows if row.run_id == run.id and row.is_current
        and row.storage_key not in ambiguous and (checksum := normalize_sha256(row.checksum))
    ]


async def reconcile_document_audit_receipt(receipt: Mapping, draft_keys: Iterable[str], *, run_id: str) -> dict:
    """Record explicitly written drafts first registered by the final artifact flush."""
    if str(run_id) != receipt.get("run_id"):
        raise ValueError("document audit supersession run mismatch")
    async with async_session() as db:
        result = await db.execute(
            select(Artifact, Run).select_from(Artifact)
            .join(Run, Run.id == Artifact.run_id)
            .join(Session, Session.id == Run.session_id)
            .where(
                Artifact.id == UUID(receipt["artifact_id"]), Run.id == UUID(str(run_id)),
                Run.session_id == UUID(receipt["session_id"]), Session.user_id == Run.user_id,
                Artifact.session_id == Session.id, Artifact.source_tool == _SOURCE,
                Artifact.artifact_role == _ROLE, Artifact.is_current.is_(True),
                Artifact.is_deleted.is_(False), Run.is_deleted.is_(False), Run.status == RunStatus.RUNNING.value,
                Session.is_deleted.is_(False),
            ).with_for_update()
        )
        owned = result.one_or_none()
        if owned is None:
            raise ValueError("document audit supersession requires the owned canonical artifact")
        artifact, run = owned
        prefix = compute_storage_prefix(str(run.user_id), str(run.session_id))
        key = f"reports/{run.id}/{DOCUMENT_AUDIT_FILE_NAME}"
        if (
            receipt.get("key") != key or artifact.storage_key != f"{prefix}/{key}"
            or receipt.get("file_name") != DOCUMENT_AUDIT_FILE_NAME or receipt.get("size_bytes") != artifact.size_bytes
            or receipt.get("sha256") != normalize_sha256(artifact.checksum)
        ):
            raise ValueError("document audit receipt differs from the committed artifact")
        old = json.loads(artifact.validation_findings)[0]["supersedes"]
        references = {entry["key"]: entry for entry in old}
        for entry in await _superseded_drafts(db, run, prefix, draft_keys):
            previous = references.setdefault(entry["key"], entry)
            if previous != entry:
                raise ValueError("document audit superseded artifact changed")
        supersedes = [references[key] for key in sorted(references)]
        if old != supersedes:
            artifact.validation_findings = json.dumps([{"supersedes": supersedes}])
            await db.commit()
        return {**receipt, "supersedes": supersedes}


async def publish_document_audit_report(
    markdown: str, config: Mapping, *, draft_keys: Iterable[str] = (),
) -> dict:
    """Commit a receipt for the exact reviewed, publicly downloadable UTF-8 text.

    A repeated attempt may reuse only the same bytes. A commit error may occur
    after Postgres made the row durable. Retain the conditional, run-tagged object
    in that case so that another attempt can safely reconcile both stores.
    """
    if not isinstance(markdown, str) or not markdown.strip():
        raise ValueError("document audit report is empty")
    scope = config.get("configurable") or {}
    try:
        user_id, session_id, run_id = (
            UUID(str(scope[field])) for field in ("user_id", "session_id", "run_id")
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("incomplete document audit run scope") from exc

    prefix = compute_storage_prefix(str(user_id), str(session_id))
    key = f"reports/{run_id}/{DOCUMENT_AUDIT_FILE_NAME}"
    storage_key = f"{prefix}/{key}"
    content = markdown.encode("utf-8")
    projection = project_public_artifact_bytes(
        content, file_name=DOCUMENT_AUDIT_FILE_NAME, content_type=_CONTENT_TYPE,
        source_tool=_SOURCE, relative_key=key, private_storage_prefix=prefix,
    )
    if projection.content != content:
        raise ValueError("document audit download projection differs from the reviewed text")

    async with async_session() as db:
        owned = await db.execute(select(Run).join(Session, Session.id == Run.session_id).where(
            Run.id == run_id, Run.session_id == session_id, Run.user_id == user_id,
            Run.is_deleted.is_(False), Run.status == RunStatus.RUNNING.value,
            Session.user_id == user_id, Session.is_deleted.is_(False),
        ).with_for_update())
        run = owned.scalar_one_or_none()
        if run is None:
            raise ValueError("document audit requires a running, owned session and run")

        existing = await db.execute(select(Artifact).where(
            Artifact.storage_key == storage_key,
        ).with_for_update())
        rows = existing.scalars().all()
        artifact = None
        for row in rows:
            if (
                row.session_id != session_id
                or row.is_deleted
                or not row.is_current
                or normalize_sha256(row.checksum) != projection.checksum
                or row.size_bytes != projection.size_bytes
                or row.file_name != DOCUMENT_AUDIT_FILE_NAME
            ):
                raise ValueError("conflicting document audit report already exists")
            generic = row.source_tool in {None, "workspace_sync"} and row.artifact_role is None
            if row.run_id is None and generic:
                # A session inventory row observes this object. Its ownership
                # and provenance stay unchanged.
                continue
            if row.run_id != run_id or not (
                generic or (row.source_tool == _SOURCE and row.artifact_role == _ROLE)
            ):
                raise ValueError("conflicting document audit report owner or provenance")
            artifact = row

        if artifact is None:
            artifact = Artifact(
                run_id=run_id, session_id=session_id, file_name=DOCUMENT_AUDIT_FILE_NAME, storage_key=storage_key,
                checksum=projection.checksum, size_bytes=projection.size_bytes, content_type=_CONTENT_TYPE,
            )
            db.add(artifact)
        if artifact.source_tool == _SOURCE:
            supersedes = json.loads(artifact.validation_findings)[0]["supersedes"]
        else:
            supersedes = await _superseded_drafts(db, run, prefix, draft_keys)
            artifact.source_tool = _SOURCE
            artifact.artifact_role = _ROLE
            artifact.validation_status = "verified"
            artifact.validation_findings = json.dumps([{"supersedes": supersedes}])
            artifact.root_artifact_id = artifact.root_artifact_id or artifact.id
            # Validate constraints before creating the object. On reconciliation
            # an existing generic row becomes typed only if the object passes
            # the owner-tag and byte read-back check in the same transaction.
            await db.flush()

        write = asyncio.create_task(asyncio.to_thread(
            _store_verified, storage_key, content,
            {"run-id": str(run_id), "session-id": str(session_id), "sha256": projection.checksum},
        ))
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            # Cancelling a to_thread await does not stop boto3. Retain the row
            # lock until the writer finishes, then remove only its creation.
            created_etag = await write
            if created_etag:
                await asyncio.to_thread(
                    get_r2_client().delete_object,
                    Bucket=settings.R2_GLOBAL_BUCKET, Key=storage_key, IfMatch=created_etag,
                )
            raise
        receipt = {
            "artifact_id": str(artifact.id), "run_id": str(run_id), "session_id": str(session_id),
            "key": key, "file_name": DOCUMENT_AUDIT_FILE_NAME, "size_bytes": projection.size_bytes,
            "sha256": projection.checksum, "supersedes": supersedes,
        }
        await db.commit()
        return receipt
