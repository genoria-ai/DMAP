"""Load and query the skill index used by the worker."""

import json
import os
from pathlib import Path
from typing import Any

from loguru import logger
from pydantic import BaseModel, Field


PROMPT_HIDDEN_SKILLS: set[str] = set()
# After migration, device-sop-to-alphatool is the primary Stage 3 skill and is
# exposed to the planner. The retired device-sop-to-aio skill no longer exists.


class SkillMetadata(BaseModel):
    """Summary metadata for one skill entry."""

    name: str
    description: str
    source: str = "unknown"
    path: str = ""
    required_secrets: list[str] = Field(default_factory=list)
    workflow_role: str | None = None
    entry_artifacts: list[str] = Field(default_factory=list)
    output_artifacts: list[str] = Field(default_factory=list)
    accepts_external: bool | None = None
    compat_aliases: list[str] = Field(default_factory=list)
    review_types: list[str] = Field(default_factory=list)
    modes: list[str] = Field(default_factory=list)
    requires: list[str] = Field(default_factory=list)
    outputs: list[str] = Field(default_factory=list)
    forbidden: list[str] = Field(default_factory=list)
    entry_conditions: list[str] = Field(default_factory=list)


class SkillManager:
    """Load and query the skill index visible to the worker."""

    def __init__(self, index_path: str | None = None):
        """Initialize the skill-index reader.

        Args:
            index_path: Optional path to the generated skill-index file.
        """
        if index_path is None:
            current_dir = os.path.dirname(os.path.abspath(__file__))
            index_path = os.path.join(current_dir, "skill-index.json")
        self.index_path = index_path
        self.skills: dict[str, SkillMetadata] = {}
        self._load_skills()

    def _load_skills(self) -> None:
        """Load skill metadata from the generated JSON index."""
        if not os.path.exists(self.index_path):
            logger.warning(
                f"[SkillManager] skill-index.json not found at {self.index_path}"
            )
            return

        try:
            with open(self.index_path, "r", encoding="utf-8") as f:
                index: dict[str, Any] = json.load(f)

            for skill_data in index.get("skills", []):
                name = skill_data["name"]
                self.skills[name] = SkillMetadata(
                    name=name,
                    description=skill_data.get("description", ""),
                    source=skill_data.get("source", "unknown"),
                    path=skill_data.get("path", ""),
                    required_secrets=skill_data.get("required_secrets", []),
                    workflow_role=skill_data.get("workflow_role"),
                    entry_artifacts=skill_data.get("entry_artifacts", []),
                    output_artifacts=skill_data.get("output_artifacts", []),
                    accepts_external=skill_data.get("accepts_external"),
                    compat_aliases=skill_data.get("compat_aliases", []),
                    review_types=skill_data.get("review_types", []),
                    modes=skill_data.get("modes", []),
                    requires=skill_data.get("requires", []),
                    outputs=skill_data.get("outputs", []),
                    forbidden=skill_data.get("forbidden", []),
                    entry_conditions=skill_data.get("entry_conditions", []),
                )

            logger.info(
                f"[SkillManager] Loaded {len(self.skills)} skills from index "
                f"(generated at {index.get('generated_at', 'unknown')})"
            )
            self._load_local_missing_skills()
        except Exception as e:
            logger.error(f"[SkillManager] Error loading skill-index.json: {e}")
            self._load_local_missing_skills()

    def _load_local_missing_skills(self) -> None:
        """Backfill skills that exist on disk but are missing from a stale index."""

        project_root = Path(__file__).resolve().parents[1]
        skills_root = project_root / "skills"
        if not skills_root.exists():
            return

        added = 0
        for skill_md in sorted(skills_root.rglob("SKILL.md")):
            if "skills_backup" in skill_md.parts:
                continue
            try:
                rel_path = skill_md.parent.relative_to(skills_root).as_posix()
                text = skill_md.read_text(encoding="utf-8", errors="ignore")
                front_matter = self._parse_skill_front_matter(text)
                name = str(front_matter.get("name") or rel_path).strip()
                if not name or name in self.skills:
                    continue
                self.skills[name] = SkillMetadata(
                    name=name,
                    description=str(front_matter.get("description") or ""),
                    source="local",
                    path=rel_path,
                    required_secrets=[],
                )
                added += 1
            except Exception as exc:
                logger.debug(f"[SkillManager] skipped local skill {skill_md}: {exc}")
        if added:
            logger.info(f"[SkillManager] Added {added} local skills missing from index")

    @staticmethod
    def _parse_skill_front_matter(text: str) -> dict[str, str]:
        if not text.startswith("---"):
            return {}
        try:
            _, front_matter, _rest = text.split("---", 2)
        except ValueError:
            return {}

        parsed: dict[str, str] = {}
        for raw_line in front_matter.splitlines():
            key, sep, value = raw_line.partition(":")
            if not sep:
                continue
            key = key.strip()
            if key in {"name", "description"}:
                parsed[key] = value.strip().strip("'\"")
        return parsed

    def reload_skills(self) -> None:
        """Reload the skill index from disk."""
        self.skills = {}
        self._load_skills()

    def list_skills(self) -> list[SkillMetadata]:
        """Return all indexed skills."""
        return list(self.skills.values())

    def get_skill_names(self) -> list[str]:
        """Return canonical names for all indexed skills."""
        return list(self.skills.keys())

    def get_skill(self, skill_name: str) -> SkillMetadata | None:
        """Find a skill by name or sandbox path, case-insensitively."""
        key = (skill_name or "").strip()
        if not key:
            return None

        if key in self.skills:
            return self.skills[key]

        lowered = key.lower()
        for meta in self.skills.values():
            if meta.name.lower() == lowered:
                return meta
            if meta.path and meta.path.lower() == lowered:
                return meta
            if any(alias.lower() == lowered for alias in meta.compat_aliases):
                return meta

        return None

    def resolve_skill_path(self, skill_name: str) -> str | None:
        """Resolve a skill identifier to a sandbox-visible directory path."""
        meta = self.get_skill(skill_name)
        if meta is None:
            return None
        return meta.path or meta.name

    def read_skill_file_content(
        self,
        skill_name: str,
        file_name: str = "SKILL.md",
    ) -> str:
        """Read a skill file from the worker-local skills directory.

        Skill documentation is control-plane context and should not require a
        user sandbox. Sandbox tools may consume skill scripts later, but loading
        `SKILL.md` must stay available even when Docker/sandbox is unavailable.
        """

        if not skill_name:
            return "Error: skill_name is required"
        filename = file_name or "SKILL.md"
        path = Path(filename)
        if (
            "\x00" in filename
            or path.is_absolute()
            or any(part in {"..", ""} for part in path.parts)
        ):
            return "Error: invalid skill file path"

        meta = self.get_skill(skill_name)
        if meta is None:
            return f"Error: Skill '{skill_name}' not found. Please check the skill name."

        project_root = Path(__file__).resolve().parents[1]
        skill_dir = (project_root / "skills" / (meta.path or meta.name)).resolve()
        target = (skill_dir / path).resolve()
        if target != skill_dir and not target.is_relative_to(skill_dir):
            return "Error: invalid skill file path"
        if not target.exists() or not target.is_file():
            return f"Error: Skill '{skill_name}' or file '{filename}' not found. Please check the spelling."

        try:
            content = target.read_text(encoding="utf-8", errors="ignore")
        except Exception as exc:
            logger.error(f"[SkillManager] Error reading skill file {target}: {exc}")
            return f"Error reading {filename}: {exc}"

        if filename == "SKILL.md" and content.startswith("---"):
            parts = content.split("---", 2)
            if len(parts) >= 3:
                content = parts[2].strip()
        return content

    def canonicalize_skill_names(self, skill_names: list[str] | None) -> list[str]:
        """Normalize skill names or compatibility aliases to canonical names."""

        canonical: list[str] = []
        seen: set[str] = set()
        for raw_name in skill_names or []:
            name = (raw_name or "").strip()
            if not name:
                continue
            meta = self.get_skill(name)
            resolved = meta.name if meta is not None else name
            if resolved in seen:
                continue
            seen.add(resolved)
            canonical.append(resolved)
        return canonical

    def is_workflow_skill(self, skill_name: str) -> bool:
        """Return whether a skill is an orchestration-level workflow skill."""

        meta = self.get_skill(skill_name)
        role = meta.workflow_role if meta is not None else None
        return bool(role and role.startswith("workflow:"))

    def supports_standalone_read_only_search(self, skill_name: str) -> bool:
        """Return whether a Skill declares the standalone search capability.

        This is deliberately metadata-driven.  The planner may bind the
        runtime's read-only/search-only flags only when the installed Skill
        advertises both the sequence-search node role and the ``search_only``
        mode.  No target names or provider-specific allowlist is maintained in
        Python, and Skills used by an assembly workflow remain unaffected when
        they do not publish this declaration.
        """

        meta = self.get_skill(skill_name)
        if meta is None:
            return False
        role = str(meta.workflow_role or "").strip()
        modes = {str(mode).strip() for mode in meta.modes if str(mode).strip()}
        return role == "node:sequence-search" and {
            "search",
            "search_only",
        }.issubset(modes)

    def get_skill_index_for_prompt(self) -> str:
        """Render a compact skill list suitable for prompt injection."""
        if not self.skills:
            return "No skills available."

        lines = []
        for skill in self.skills.values():
            if skill.name in PROMPT_HIDDEN_SKILLS:
                continue
            metadata_bits: list[str] = []
            if skill.workflow_role:
                metadata_bits.append(f"role={skill.workflow_role}")
            if skill.entry_artifacts:
                metadata_bits.append(
                    "entries=" + ",".join(sorted(set(skill.entry_artifacts)))
                )
            if skill.output_artifacts:
                metadata_bits.append(
                    "outputs=" + ",".join(sorted(set(skill.output_artifacts)))
                )
            if skill.accepts_external is not None:
                metadata_bits.append(
                    "external=" + ("yes" if skill.accepts_external else "no")
                )
            if skill.compat_aliases:
                metadata_bits.append(
                    "aliases=" + ",".join(sorted(set(skill.compat_aliases)))
                )
            if skill.review_types:
                metadata_bits.append(
                    "reviews=" + ",".join(sorted(set(skill.review_types)))
                )
            if skill.modes:
                metadata_bits.append("modes=" + ",".join(sorted(set(skill.modes))))
            if skill.requires:
                metadata_bits.append(
                    "requires=" + ",".join(sorted(set(skill.requires)))
                )
            if skill.outputs:
                metadata_bits.append(
                    "v9_outputs=" + ",".join(sorted(set(skill.outputs)))
                )
            if skill.forbidden:
                metadata_bits.append(
                    "forbidden=" + ",".join(sorted(set(skill.forbidden)))
                )
            if skill.entry_conditions:
                metadata_bits.append(
                    "entry="
                    + ";".join(
                        condition.strip()
                        for condition in skill.entry_conditions
                        if condition.strip()
                    )
                )

            suffix = f" [{' | '.join(metadata_bits)}]" if metadata_bits else ""
            lines.append(f"- **{skill.name}**: {skill.description}{suffix}")
        return "\n".join(lines)

    def get_all_required_secrets(self) -> list[str]:
        """Return the union of required secrets declared by indexed skills."""
        secret_names: set[str] = set()
        for skill in self.skills.values():
            secret_names.update(skill.required_secrets)
        return sorted(secret_names)

    def skill_exists(self, skill_name: str) -> bool:
        """Return whether the named skill exists in the index."""
        return self.get_skill(skill_name) is not None


# Process-local singleton shared by router, planner, and executor nodes.
skill_manager = SkillManager()
