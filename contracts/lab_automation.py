"""Strict, offline-only contracts for the PCA AlphaTool export path.

The legacy Stage 2/3 contracts remain available for history replay.  New
automation builds use these v2 contracts so an agent cannot silently infer a
device action, a hardware resource, or a dynamic liquid volume from prose.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import PurePosixPath
from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, model_validator


WORKFLOW_TYPE = "PCA_ASSEMBLY_V1"
SHA256_PATTERN = r"^sha256:[0-9a-f]{64}$"
IDENTIFIER_PATTERN = r"^[A-Za-z][A-Za-z0-9_.-]{0,95}$"
MANUAL_ONLY_STEP_IDS = frozenset({"S0-VECTOR", "S1-2", "S11-0"})
MANUAL_ONLY_STEP_PREFIXES = ("S10-",)
T7E1_CORRECTION_PAUSE_STEP_ORDER = (
    "S4-1",
    "S4-2",
    "S5-1",
    "S5-2",
    "S6-1",
    "S6-2",
)
T7E1_CORRECTION_PAUSE_STEP_IDS = frozenset(
    T7E1_CORRECTION_PAUSE_STEP_ORDER
)
REQUIRED_MANUAL_PAUSE_STEP_ORDER = (
    "S0-VECTOR",
    "S1-2",
    "S10-1",
    "S10-2",
    "S10-3",
    "S11-0",
)

PIPETTE_NAMES = frozenset({"p200_single", "p1000_single"})
PIPETTE_EXECUTABLE_VOLUME_RANGE_UL = {
    "p200_single": (3.0, 200.0),
    "p1000_single": (10.0, 1000.0),
}
MODULE_NAMES = frozenset(
    {
        "heaterShakerModuleV1",
        "magneticModuleV2",
        "temperatureModuleV2",
        "thermocyclerModuleV2",
    }
)
TIPRACK_NAMES = frozenset(
    {
        "mdk_96_filtertiprack_50ul",
        "mdk_96_filtertiprack_50ul_black",
        "mdk_96_filtertiprack_200ul",
        "mdk_96_filtertiprack_200ul_black",
        "mdk_96_filtertiprack_1000ul",
        "mdk_96_filtertiprack_1000ul_black",
        "mgi_96_filtertiprack_200ul",
    }
)
LABWARE_NAMES = frozenset(
    {
        "mdk_84_aluminumBlock_12x1.5ml_72x200ul",
        "mdk_56_aluminumblock_24x1.5ml_32x200ul",
        "mdk_26_aluminumBlock_24x1.5ml_2x50ml",
        "mdk_24_well_aluminumBlock_24x1.5ml_screwcap",
        "mdk_24_aluminumBlock_24x1.5ml_screwcap",
        "mdk_24_aluminumBlock_24x2ml_snapcap",
        "mdk_24_aluminumblock_5ml",
        "biorad_96_wellplate_200ul_pcr",
        "corning_96_wellplate_200ul_pcr",
        "gsbio_96_wellplate_100ul",
        "gsbio_96_wellplate_200ul",
        "sangon_384_wellplate_40ul",
        "mgi_96_wellplate_2.2ml_deep",
        "mgi_96_wellplate_1.3ml_deep",
        "mgi_4_reservoir_45ml",
        "mgi_8_reservoir_22ml",
        "mgi_12_reservoir_15ml",
        "mgi_12_reservoir_22ml",
        "mgi_8_generic_pcr_strip_200ul",
    }
)
LABWARE_MAX_WORKING_VOLUME_UL = {
    "mdk_84_aluminumBlock_12x1.5ml_72x200ul": 200,
    "mdk_56_aluminumblock_24x1.5ml_32x200ul": 200,
    "mdk_26_aluminumBlock_24x1.5ml_2x50ml": 1500,
    "mdk_24_well_aluminumBlock_24x1.5ml_screwcap": 1500,
    "mdk_24_aluminumBlock_24x1.5ml_screwcap": 1500,
    "mdk_24_aluminumBlock_24x2ml_snapcap": 2000,
    "mdk_24_aluminumblock_5ml": 5000,
    "biorad_96_wellplate_200ul_pcr": 200,
    "corning_96_wellplate_200ul_pcr": 200,
    "gsbio_96_wellplate_100ul": 100,
    "gsbio_96_wellplate_200ul": 200,
    "sangon_384_wellplate_40ul": 40,
    "mgi_96_wellplate_2.2ml_deep": 2200,
    "mgi_96_wellplate_1.3ml_deep": 1300,
    "mgi_4_reservoir_45ml": 45000,
    "mgi_8_reservoir_22ml": 22000,
    "mgi_12_reservoir_15ml": 15000,
    "mgi_12_reservoir_22ml": 22000,
    "mgi_8_generic_pcr_strip_200ul": 200,
}


Sha256 = Annotated[str, Field(pattern=SHA256_PATTERN)]
Identifier = Annotated[str, Field(pattern=IDENTIFIER_PATTERN)]
WellName = Annotated[str, Field(pattern=r"^[A-H](?:[1-9]|1[0-2])$")]
PositiveNumber = Annotated[float, Field(gt=0, allow_inf_nan=False)]
NonNegativeNumber = Annotated[float, Field(ge=0, allow_inf_nan=False)]


def protocol_parameter_semantic_snapshot(
    parameter_manifest: dict[str, object],
) -> dict[str, object]:
    """Derive the exact Stage 1 protocol-affecting scalar snapshot."""

    snapshot: dict[str, object] = {}

    def visit(pointer: str, value: object) -> None:
        if isinstance(value, dict):
            for key in sorted(value):
                if key == "provenance":
                    continue
                visit(f"{pointer}/{key}", value[key])
        elif isinstance(value, list):
            for index, item in enumerate(value):
                visit(f"{pointer}/{index}", item)
        elif isinstance(value, (str, int, float, bool)) or value is None:
            snapshot[pointer] = value

    for section in ("identity", "design", "vector", "error_correction"):
        raw = parameter_manifest.get(section)
        payload = dict(raw) if isinstance(raw, dict) else {}
        payload.pop("provenance", None)
        payload.pop("sequence_identity_artifact", None)
        payload.pop("sequence_identity_approval_artifact", None)
        payload.pop("sequence_identity_binding", None)
        visit(f"/{section}", payload)
    protocol_parameters = parameter_manifest.get("protocol_parameters")
    visit(
        "/protocol_parameters",
        protocol_parameters if isinstance(protocol_parameters, dict) else {},
    )
    return snapshot


def protocol_parameter_semantic_snapshot_json(
    parameter_manifest: dict[str, object],
) -> str:
    return json.dumps(
        protocol_parameter_semantic_snapshot(parameter_manifest),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def protocol_parameter_semantic_snapshot_sha256(
    parameter_manifest: dict[str, object],
) -> str:
    payload = protocol_parameter_semantic_snapshot_json(parameter_manifest).encode(
        "utf-8"
    )
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def validate_manual_sop_semantic_snapshot(
    parameter_manifest: dict[str, object], manual_sop_bytes: bytes
) -> str:
    """Require the reviewed SOP to embed the exact parameter semantic snapshot."""

    try:
        text = manual_sop_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("manual SOP semantic snapshot must be UTF-8") from exc
    expected = protocol_parameter_semantic_snapshot(parameter_manifest)
    expected_sha256 = protocol_parameter_semantic_snapshot_sha256(parameter_manifest)
    if f"Parameter semantic snapshot: {expected_sha256}" not in text:
        raise ValueError("manual SOP parameter semantic snapshot hash mismatch")
    matches = re.findall(
        r"`protocol_parameter_semantic_snapshot\.v1`\s*\n\s*```json\s*\n(.*?)\n```",
        text,
        re.DOTALL,
    )
    if len(matches) != 1:
        raise ValueError("manual SOP must contain exactly one parameter semantic snapshot")
    try:
        observed = json.loads(matches[0])
    except json.JSONDecodeError as exc:
        raise ValueError("manual SOP parameter semantic snapshot is invalid JSON") from exc
    if observed != expected:
        raise ValueError("manual SOP parameter semantic snapshot values mismatch")
    return expected_sha256


def validate_pca_manual_only_parameter_policy(
    parameter_manifest: dict[str, object],
) -> None:
    """Enforce every PCA confirmation/manual-only boundary used by Stage 2."""

    raw_vector = parameter_manifest.get("vector")
    vector = raw_vector if isinstance(raw_vector, dict) else {}
    raw_linearization = vector.get("linearization")
    linearization = raw_linearization if isinstance(raw_linearization, dict) else {}
    expected_vector_confirmation = {
        "material_requirement": "prelinearized_vector",
        "ready_confirmation_required": True,
        "confirmation_step_id": "S0-VECTOR",
        "concentration_measurement_required": True,
        "integrity_confirmation_required": True,
    }
    for field, value in expected_vector_confirmation.items():
        if linearization.get(field) != value:
            raise ValueError(
                f"PCA vector manual-confirmation policy mismatch: {field}"
            )

    raw_parameters = parameter_manifest.get("protocol_parameters")
    parameters = raw_parameters if isinstance(raw_parameters, dict) else {}
    raw_pool = parameters.get("oligo_pool")
    pool = raw_pool if isinstance(raw_pool, dict) else {}
    if pool.get("stock_confirmation_step_id") != "S1-2":
        raise ValueError("PCA stock confirmation step must be S1-2")
    if pool.get("stock_confirmation_manual_only") is not True:
        raise ValueError("PCA S1-2 stock confirmation must be manual-only")

    raw_colony = parameters.get("colony_pcr")
    colony = raw_colony if isinstance(raw_colony, dict) else {}
    expected_colony_confirmation = {
        "screen_count_status": "requires_user_confirmation_after_plating",
        "screen_count_confirmation_step_id": "S11-0",
        "screen_count_manual_only": True,
        "positive_control_required": True,
        "negative_control_required": True,
        "reaction_count_formula": (
            "N_colonies + positive_control + negative_control"
        ),
        "master_mix_dead_volume_status": "requires_user_confirmation",
    }
    for field, value in expected_colony_confirmation.items():
        if colony.get(field) != value:
            raise ValueError(
                f"PCA colony-screening manual gate mismatch: {field}"
            )

    raw_transformation = parameters.get("transformation")
    transformation = (
        raw_transformation if isinstance(raw_transformation, dict) else {}
    )
    expected = {
        "competent_cell_catalog": "C505",
        "protocol_variant": "standard_30min_ice_high_efficiency_recovery",
        "mixing_method": "finger_flick_until_mixed",
        "vortex_allowed": False,
        "manual_only": True,
        "automation_mode": "manual_only",
        "competent_cells_ul": 100.0,
        "assembly_product_ul": 5.0,
        "max_assembly_product_fraction": 0.1,
        "ice_incubation_minutes": 30,
        "heat_shock_temperature_c": 42.0,
        "heat_shock_seconds": 30,
        "post_shock_ice_minutes": 2,
        "recovery_medium_ul": 900.0,
        "recovery_temperature_c": 37.0,
        "recovery_minutes": 60,
    }
    for field, value in expected.items():
        if transformation.get(field) != value:
            raise ValueError(
                f"C505 manual-only transformation policy mismatch: {field}"
            )
    raw_handling = parameters.get("handling")
    handling = raw_handling if isinstance(raw_handling, dict) else {}
    forbidden_mixing_fields = {
        "transformation_mix_count",
        "transformation_mix_volume_ul",
    }
    if forbidden_mixing_fields.intersection(transformation) or (
        forbidden_mixing_fields.intersection(handling)
    ):
        raise ValueError("C505 transformation cannot declare pipette-mixing parameters")


def validate_pca_manual_only_step_content(steps: dict[str, bytes]) -> None:
    """Validate the fixed manual-only SOP steps without translating prose."""

    required_step_ids = {
        "S0-VECTOR",
        "S1-2",
        "S10-1",
        "S10-2",
        "S10-3",
        "S11-0",
    }
    missing_step_ids = required_step_ids - steps.keys()
    if missing_step_ids:
        raise ValueError(
            "manual SOP is missing required PCA manual-only steps: "
            + ", ".join(sorted(missing_step_ids))
        )
    ordered_step_ids = list(steps)
    required_positions = [
        ordered_step_ids.index(step_id)
        for step_id in REQUIRED_MANUAL_PAUSE_STEP_ORDER
    ]
    if required_positions != sorted(required_positions):
        raise ValueError(
            "PCA manual gates must follow S0-VECTOR -> S1-2 -> S10-1 -> "
            "S10-2 -> S10-3 -> S11-0 order"
        )

    try:
        vector_text = steps["S0-VECTOR"].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("manual-only SOP steps must be UTF-8") from exc
    if (
        not re.search(r"integrity|\u5b8c\u6574\u6027", vector_text, re.IGNORECASE)
        or not re.search(r"confirm|\u786e\u8ba4", vector_text, re.IGNORECASE)
        or not re.search(r"concentration|\u6d53\u5ea6|C_vector", vector_text, re.IGNORECASE)
    ):
        raise ValueError(
            "S0-VECTOR must require manual vector identity/integrity/concentration "
            "confirmation"
        )

    stock = steps.get("S1-2")
    assert stock is not None
    try:
        stock_text = stock.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("manual-only SOP steps must be UTF-8") from exc
    if (
        "nmol" not in stock_text
        or not re.search(r"confirm|\u786e\u8ba4", stock_text, re.IGNORECASE)
        or not re.search(r"100\s*[µμu]M", stock_text, re.IGNORECASE)
    ):
        raise ValueError(
            "S1-2 must record label-nmol stock preparation/confirmation at 100 uM"
        )

    required_by_step = {
        "S10-1": (r"finger[- ]?flick|\u8f7b\u5f39",),
        "S10-2": (r"heat[- ]?shock|\u70ed\u6fc0", r"recover|\u590d\u82cf"),
        "S10-3": (r"plat(?:e|ing)|\u94fa\u677f",),
    }
    for step_id, required_tokens in required_by_step.items():
        content = steps.get(step_id)
        if content is None:
            continue
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("manual-only SOP steps must be UTF-8") from exc
        missing = [
            token
            for token in required_tokens
            if not re.search(token, text, re.IGNORECASE)
        ]
        if missing:
            raise ValueError(
                f"{step_id} is missing required C505 manual semantics: "
                + ", ".join(missing)
            )
        operational_text = re.sub(
            r"(?:\u7981\u6b62|\u4e0d\u5f97|\u4e0d\u8981|\u4e0d\u53ef|do\s+not|never)[^.\u3002\uff1b;\n]{0,80}"
            r"(?:\u5439\u6253|\u79fb\u6db2\u5668|\u6da1\u65cb|pipett(?:e|ing)|vortex)[^.\u3002\uff1b;\n]*",
            "",
            text,
            flags=re.IGNORECASE,
        )
        if re.search(
            r"\u5439\u6253(?:\u6df7\u5300)?|\u79fb\u6db2\u5668[^\u3002\uff1b;\n]{0,20}\u6df7\u5300|pipett(?:e|ing)[^\n]{0,20}mix|vortex",
            operational_text,
            re.IGNORECASE,
        ) or "transformation_mix_" in text:
            raise ValueError(f"{step_id} contains forbidden automated C505 mixing")

    try:
        colony_text = steps["S11-0"].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("manual-only SOP steps must be UTF-8") from exc
    if (
        "N_colonies" not in colony_text
        or not re.search(r"positive|\u9633\u6027", colony_text, re.IGNORECASE)
        or not re.search(r"negative|\u9634\u6027", colony_text, re.IGNORECASE)
        or not re.search(
            r"dead[- ]?volume|\u4f59\u91cf|\u6b7b\u4f53\u79ef", colony_text, re.IGNORECASE
        )
    ):
        raise ValueError(
            "S11-0 must manually confirm colony count, both controls, and "
            "master-mix dead volume"
        )


class StrictAutomationModel(BaseModel):
    """Base for contracts that must reject unknown or coerced fields."""

    model_config = ConfigDict(extra="forbid", strict=True)


class BoundArtifact(StrictAutomationModel):
    """A frozen workspace-relative file reference with an exact byte hash."""

    path: str = Field(min_length=1)
    role: Literal[
        "stage_bundle_manifest",
        "review_result",
        "protocol_parameter_manifest",
        "manual_sop",
        "hardware_binding",
        "protocol_action_draft",
        "protocol_action_manifest",
        "translation_trace",
        "device_sop",
        "alphatool_script",
        "output_protocol_json",
        "export_trace",
        "offline_bundle",
        "vendor_sdk",
        "validation_report",
    ]
    sha256: Sha256
    size_bytes: int = Field(ge=0)

    @model_validator(mode="after")
    def require_safe_relative_path(self) -> "BoundArtifact":
        normalized = self.path.replace("\\", "/")
        path = PurePosixPath(normalized)
        if (
            normalized != self.path
            or path.as_posix() != normalized
            or path.is_absolute()
            or not normalized
            or ".." in path.parts
        ):
            raise ValueError("artifact path must stay relative to the workspace")
        if any(part in {"", "."} for part in path.parts):
            raise ValueError("artifact path must be normalized")
        return self


class HardwareResourceV2(StrictAutomationModel):
    """One user-confirmed AlphaTool resource in the physical binding."""

    resource_id: Identifier
    resource_type: Literal["pipette", "module", "labware", "tiprack"]
    sdk_name: str = Field(min_length=1)
    confirmed: Literal[True]
    confirmation_ref: str = Field(min_length=1)
    deck_slot: int | None = Field(default=None, ge=1, le=11)
    mount: Literal["left", "right"] | None = None
    parent_resource_id: Identifier | None = None

    @model_validator(mode="after")
    def validate_resource_shape(self) -> "HardwareResourceV2":
        if self.resource_type == "pipette":
            if self.sdk_name not in PIPETTE_NAMES:
                raise ValueError(f"unsupported strict-v2 pipette: {self.sdk_name}")
            if self.mount is None or self.deck_slot is not None or self.parent_resource_id:
                raise ValueError("pipettes require mount and cannot use deck/parent fields")
        elif self.resource_type == "module":
            if self.sdk_name not in MODULE_NAMES:
                raise ValueError(f"unsupported strict-v2 module: {self.sdk_name}")
            if self.deck_slot is None or self.mount is not None or self.parent_resource_id:
                raise ValueError("modules require one deck slot only")
            if self.sdk_name == "thermocyclerModuleV2" and self.deck_slot != 10:
                raise ValueError("strict-v2 thermocyclerModuleV2 must be anchored at slot 10")
        elif self.resource_type == "tiprack":
            if self.sdk_name not in TIPRACK_NAMES:
                raise ValueError(f"unsupported strict-v2 tiprack: {self.sdk_name}")
            if self.deck_slot is None or self.mount is not None or self.parent_resource_id:
                raise ValueError("tipracks require one deck slot only")
        else:
            if self.sdk_name not in LABWARE_NAMES:
                raise ValueError(f"unsupported strict-v2 labware: {self.sdk_name}")
            if self.mount is not None:
                raise ValueError("labware cannot declare a pipette mount")
            if (self.deck_slot is None) == (self.parent_resource_id is None):
                raise ValueError(
                    "labware must declare exactly one of deck_slot or parent_resource_id"
                )
        return self


def _validate_resources(resources: list[HardwareResourceV2]) -> None:
    ids = [item.resource_id for item in resources]
    if len(ids) != len(set(ids)):
        raise ValueError("hardware resource_id values must be unique")
    by_id = {item.resource_id: item for item in resources}
    occupied_slots: dict[int, str] = {}
    occupied_mounts: dict[str, str] = {}
    for item in resources:
        occupied_by_item = (
            {9, 10}
            if item.resource_type == "module"
            and item.sdk_name == "thermocyclerModuleV2"
            else ({item.deck_slot} if item.deck_slot is not None else set())
        )
        for slot in occupied_by_item:
            if slot in occupied_slots:
                raise ValueError(
                    f"deck slot {slot} is shared by "
                    f"{occupied_slots[slot]} and {item.resource_id}"
                )
            occupied_slots[slot] = item.resource_id
        if item.mount is not None:
            if item.mount in occupied_mounts:
                raise ValueError(f"pipette mount {item.mount} is assigned twice")
            occupied_mounts[item.mount] = item.resource_id
        if item.parent_resource_id:
            parent = by_id.get(item.parent_resource_id)
            if parent is None or parent.resource_type != "module":
                raise ValueError(
                    f"{item.resource_id} parent must reference a confirmed module"
                )


class WellLocation(StrictAutomationModel):
    resource_id: Identifier
    well: WellName


class LiquidWellInventoryV2(StrictAutomationModel):
    """User-confirmed initial liquid state for one action-addressable well."""

    location: WellLocation
    contents_label: str = Field(min_length=1, max_length=256)
    initial_volume_ul: NonNegativeNumber
    dead_volume_ul: NonNegativeNumber
    max_working_volume_ul: PositiveNumber
    confirmed: Literal[True]
    confirmation_ref: str = Field(min_length=1)
    concentration_value: PositiveNumber | None = None
    concentration_unit: Literal[
        "uM", "ng_per_uL", "x", "percent_vv", "not_applicable"
    ] | None = None
    concentration_confirmed: Literal[True] | None = None
    concentration_confirmation_ref: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def validate_volume_shape(self) -> "LiquidWellInventoryV2":
        if self.initial_volume_ul > self.max_working_volume_ul:
            raise ValueError("initial volume exceeds confirmed working capacity")
        if self.dead_volume_ul > self.initial_volume_ul:
            raise ValueError("dead volume cannot exceed initial volume")
        concentration_metadata = (
            self.concentration_unit,
            self.concentration_confirmed,
            self.concentration_confirmation_ref,
        )
        if any(value is not None for value in concentration_metadata):
            if any(value is None for value in concentration_metadata):
                raise ValueError(
                    "concentration unit/confirmation/reference must be declared together"
                )
            if self.concentration_unit == "not_applicable":
                if self.concentration_value is not None:
                    raise ValueError(
                        "not_applicable concentration cannot declare a numeric value"
                    )
            elif self.concentration_value is None:
                raise ValueError(
                    "confirmed concentration requires an explicit positive value"
                )
        elif self.concentration_value is not None:
            raise ValueError(
                "concentration value requires unit/confirmation/reference"
            )
        return self

    def has_confirmed_concentration(self) -> bool:
        """Whether this inventory record has an explicit composition baseline."""

        return (
            self.concentration_confirmed is True
            and self.concentration_unit is not None
            and self.concentration_confirmation_ref is not None
            and (
                self.concentration_unit == "not_applicable"
                or self.concentration_value is not None
            )
        )


def _location_key(location: WellLocation) -> tuple[str, str]:
    return location.resource_id, location.well


def _validate_inventory(
    resources: list[HardwareResourceV2], inventory: list[LiquidWellInventoryV2]
) -> None:
    keys = [_location_key(item.location) for item in inventory]
    if len(keys) != len(set(keys)):
        raise ValueError("well inventory locations must be unique")
    resources_by_id = {item.resource_id: item for item in resources}
    for item in inventory:
        resource = resources_by_id.get(item.location.resource_id)
        if resource is None or resource.resource_type != "labware":
            raise ValueError("well inventory must reference confirmed labware")
        physical_max = LABWARE_MAX_WORKING_VOLUME_UL[resource.sdk_name]
        if item.max_working_volume_ul > physical_max:
            raise ValueError(
                f"{item.location.resource_id}:{item.location.well} confirmed "
                "working capacity exceeds the strict labware bound"
            )


class AutomationResumeCheckpointV2(StrictAutomationModel):
    """User-confirmed liquid/container state after an operator Pause."""

    checkpoint_id: Identifier
    after_manual_sop_step_id: str = Field(pattern=r"^S[0-9]+-[A-Za-z0-9.-]+$")
    confirmed_by_user: Literal[True]
    confirmation_ref: str = Field(min_length=1)
    resources_unchanged_from_binding: Literal[True]
    well_inventory: list[LiquidWellInventoryV2] = Field(min_length=1)
    unresolved: list[str] = Field(default_factory=list, max_length=0)


def _validate_resume_checkpoints(
    resources: list[HardwareResourceV2],
    checkpoints: list[AutomationResumeCheckpointV2],
) -> None:
    checkpoint_ids = [item.checkpoint_id for item in checkpoints]
    if len(checkpoint_ids) != len(set(checkpoint_ids)):
        raise ValueError("automation resume checkpoint ids must be unique")
    step_ids = [item.after_manual_sop_step_id for item in checkpoints]
    if len(step_ids) != len(set(step_ids)):
        raise ValueError("only one resume checkpoint may bind each Pause step")
    for checkpoint in checkpoints:
        _validate_inventory(resources, checkpoint.well_inventory)


class AlphaToolHardwareBindingV2(StrictAutomationModel):
    """Frozen user confirmation of hardware and starting liquid inventory."""

    schema_version: Literal["alphatool_hardware_binding.v2"]
    workflow_type: Literal["PCA_ASSEMBLY_V1"]
    binding_id: Identifier
    status: Literal["confirmed"]
    confirmed_by_user: Literal[True]
    confirmation_ref: str = Field(min_length=1)
    resources: list[HardwareResourceV2] = Field(min_length=1)
    well_inventory: list[LiquidWellInventoryV2] = Field(min_length=1)
    resume_checkpoints: list[AutomationResumeCheckpointV2] = Field(
        default_factory=list
    )
    unresolved: list[str] = Field(default_factory=list, max_length=0)

    @model_validator(mode="after")
    def validate_binding(self) -> "AlphaToolHardwareBindingV2":
        _validate_resources(self.resources)
        _validate_inventory(self.resources, self.well_inventory)
        _validate_resume_checkpoints(self.resources, self.resume_checkpoints)
        return self


class BaseAction(StrictAutomationModel):
    action_id: Identifier
    manual_sop_step_id: str = Field(pattern=r"^S[0-9]+-[A-Za-z0-9.-]+$")
    manual_sop_step_sha256: Sha256
    depends_on: list[Identifier] = Field(default_factory=list)


class TransferAction(BaseAction):
    action_type: Literal["Transfer"]
    source: WellLocation
    destination: WellLocation
    volume_ul: PositiveNumber
    pipette_resource_id: Identifier
    tiprack_resource_id: Identifier
    tip_policy: Literal["once", "always"]
    aspirate_flow_rate_ul_s: PositiveNumber
    dispense_flow_rate_ul_s: PositiveNumber


class MixAction(BaseAction):
    action_type: Literal["Mix"]
    location: WellLocation
    volume_ul: PositiveNumber
    repetitions: int = Field(ge=1, le=100)
    pipette_resource_id: Identifier
    tiprack_resource_id: Identifier
    tip_policy: Literal["once", "always"]
    aspirate_flow_rate_ul_s: PositiveNumber
    dispense_flow_rate_ul_s: PositiveNumber


class ThermocycleSegment(StrictAutomationModel):
    temperature_c: float = Field(ge=4, le=99, allow_inf_nan=False)
    hold_seconds: int = Field(ge=1, le=86400)


class ThermocycleAction(BaseAction):
    action_type: Literal["Thermocycle"]
    module_resource_id: Identifier
    reaction_labware_resource_id: Identifier
    reaction_wells: list[WellName] = Field(min_length=1)
    profile: list[ThermocycleSegment] = Field(min_length=1)
    cycles: int = Field(ge=1, le=100)
    reaction_volume_ul: int = Field(ge=1, le=200)
    lid_temperature_c: int = Field(ge=37, le=110)
    lid_action_before: Literal["close", "unchanged"]
    lid_action_after: Literal["open", "unchanged"]


class IncubateAction(BaseAction):
    action_type: Literal["Incubate"]
    module_resource_id: Identifier
    labware_resource_id: Identifier
    temperature_c: float = Field(ge=4, le=95, allow_inf_nan=False)
    duration_seconds: int = Field(ge=1, le=604800)
    shaker_rpm: int | None = Field(default=None, ge=100, le=2000)
    deactivate_after: bool


class MagnetAction(BaseAction):
    action_type: Literal["Magnet"]
    module_resource_id: Identifier
    labware_resource_id: Identifier
    engage: bool
    height_mm: NonNegativeNumber | None = None

    @model_validator(mode="after")
    def validate_magnet_height(self) -> "MagnetAction":
        if self.engage and self.height_mm is None:
            raise ValueError("magnet engage requires an explicit height_mm")
        if not self.engage and self.height_mm is not None:
            raise ValueError("magnet disengage cannot carry height_mm")
        if self.height_mm is not None and self.height_mm > 20:
            raise ValueError("AlphaTool magnetic height must be <=20 mm")
        return self


class WaitAction(BaseAction):
    action_type: Literal["Wait"]
    duration_seconds: int = Field(ge=1, le=604800)
    reason: str = Field(min_length=1)


class PauseAction(BaseAction):
    action_type: Literal["Pause"]
    operator_instruction: str = Field(min_length=1)
    operator_instruction_sha256: Sha256
    confirmed_manual_intervention: Literal[True]

    @model_validator(mode="after")
    def bind_exact_manual_step_content(self) -> "PauseAction":
        observed = "sha256:" + hashlib.sha256(
            self.operator_instruction.encode("utf-8")
        ).hexdigest()
        if observed != self.operator_instruction_sha256:
            raise ValueError("Pause operator instruction hash mismatch")
        if observed != self.manual_sop_step_sha256:
            raise ValueError("Pause must contain the exact bound manual SOP step")
        return self


ProtocolAction = Annotated[
    Union[
        TransferAction,
        MixAction,
        ThermocycleAction,
        IncubateAction,
        MagnetAction,
        WaitAction,
        PauseAction,
    ],
    Field(discriminator="action_type"),
]


def _validate_action_order(actions: list[ProtocolAction]) -> None:
    ids = [item.action_id for item in actions]
    if len(ids) != len(set(ids)):
        raise ValueError("action_id values must be unique")
    seen: set[str] = set()
    for action in actions:
        manual_only = (
            action.manual_sop_step_id in MANUAL_ONLY_STEP_IDS
            or action.manual_sop_step_id in T7E1_CORRECTION_PAUSE_STEP_IDS
            or any(
                action.manual_sop_step_id.startswith(prefix)
                for prefix in MANUAL_ONLY_STEP_PREFIXES
            )
        )
        if manual_only and not isinstance(action, PauseAction):
            raise ValueError(
                f"{action.manual_sop_step_id} is manual-only and must use Pause"
            )
        if len(action.depends_on) != len(set(action.depends_on)):
            raise ValueError(f"{action.action_id} has duplicate dependencies")
        unknown_or_forward = set(action.depends_on) - seen
        if unknown_or_forward:
            raise ValueError(
                f"{action.action_id} dependencies are missing or not topological: "
                + ", ".join(sorted(unknown_or_forward))
            )
        seen.add(action.action_id)


def _validate_present_t7e1_correction_pause_shape(
    manual_step_ids: list[str], actions: list[ProtocolAction]
) -> None:
    """Reject partial or executable translations of the reviewed T7E1 branch."""

    present = [
        step_id
        for step_id in manual_step_ids
        if step_id in T7E1_CORRECTION_PAUSE_STEP_IDS
    ]
    if not present:
        return
    if len(present) != len(set(present)):
        raise ValueError("T7E1 correction manual SOP step ids must be unique")
    missing = T7E1_CORRECTION_PAUSE_STEP_IDS - set(present)
    if missing:
        raise ValueError(
            "active T7E1 correction manual SOP is missing Pause steps: "
            + ", ".join(sorted(missing))
        )
    if present != list(T7E1_CORRECTION_PAUSE_STEP_ORDER):
        raise ValueError(
            "T7E1 correction Pause steps must follow S4-1 -> S4-2 -> S5-1 -> "
            "S5-2 -> S6-1 -> S6-2 order"
        )

    by_step: dict[str, list[ProtocolAction]] = {}
    for action in actions:
        if action.manual_sop_step_id in T7E1_CORRECTION_PAUSE_STEP_IDS:
            by_step.setdefault(action.manual_sop_step_id, []).append(action)
    for step_id in T7E1_CORRECTION_PAUSE_STEP_ORDER:
        bound = by_step.get(step_id, [])
        if len(bound) != 1 or not isinstance(bound[0], PauseAction):
            raise ValueError(
                f"{step_id} must bind exactly one operator Pause for active T7E1 correction"
            )


def validate_t7e1_correction_pause_policy(
    parameter_manifest: dict[str, object],
    manual_step_ids: list[str],
    actions: list[ProtocolAction],
) -> None:
    """Bind the correction decision to exactly six operator-resume boundaries."""

    raw_correction = parameter_manifest.get("error_correction")
    correction = raw_correction if isinstance(raw_correction, dict) else {}
    recommended = correction.get("recommended")
    rounds = correction.get("rounds")
    if recommended is True and rounds == 1:
        active = True
    elif recommended is False and rounds == 0:
        active = False
    else:
        raise ValueError(
            "ready PCA error-correction decision must be false/0 or true/1"
        )

    present = {
        step_id
        for step_id in manual_step_ids
        if step_id in T7E1_CORRECTION_PAUSE_STEP_IDS
    }
    action_steps = {
        action.manual_sop_step_id
        for action in actions
        if action.manual_sop_step_id in T7E1_CORRECTION_PAUSE_STEP_IDS
    }
    if not active:
        leaked = present | action_steps
        if leaked:
            raise ValueError(
                "error_correction=false forbids T7E1 correction steps: "
                + ", ".join(sorted(leaked))
            )
        return

    missing = T7E1_CORRECTION_PAUSE_STEP_IDS - present
    if missing:
        raise ValueError(
            "active T7E1 correction manual SOP is missing Pause steps: "
            + ", ".join(sorted(missing))
        )
    _validate_present_t7e1_correction_pause_shape(manual_step_ids, actions)


def _require_resource(
    by_id: dict[str, HardwareResourceV2],
    resource_id: str,
    expected_type: str,
    action_id: str,
) -> HardwareResourceV2:
    resource = by_id.get(resource_id)
    if resource is None or resource.resource_type != expected_type:
        raise ValueError(
            f"{action_id} requires {resource_id} to be a confirmed {expected_type}"
        )
    return resource


def _validate_action_resources(
    actions: list[ProtocolAction], resources: list[HardwareResourceV2]
) -> None:
    by_id = {item.resource_id: item for item in resources}
    tips_used_by_rack: dict[str, int] = {}
    for action in actions:
        if isinstance(action, (TransferAction, MixAction)):
            pipette = _require_resource(
                by_id, action.pipette_resource_id, "pipette", action.action_id
            )
            tiprack = _require_resource(
                by_id, action.tiprack_resource_id, "tiprack", action.action_id
            )
            locations = (
                [action.source, action.destination]
                if isinstance(action, TransferAction)
                else [action.location]
            )
            for location in locations:
                _require_resource(
                    by_id, location.resource_id, "labware", action.action_id
                )
            min_volume, max_volume = PIPETTE_EXECUTABLE_VOLUME_RANGE_UL[
                pipette.sdk_name
            ]
            if not min_volume <= action.volume_ul <= max_volume:
                raise ValueError(
                    f"{action.action_id} volume {action.volume_ul:g} uL is outside "
                    f"the executable {pipette.sdk_name} range "
                    f"[{min_volume:g}, {max_volume:g}] uL"
                )
            compatible_tip_suffixes = (
                ("_50ul", "_200ul")
                if pipette.sdk_name == "p200_single"
                else ("_1000ul",)
            )
            if not tiprack.sdk_name.endswith(compatible_tip_suffixes):
                raise ValueError(
                    f"{action.action_id} tiprack is incompatible with "
                    f"{pipette.sdk_name}"
                )
            tip_max_volume = (
                50
                if tiprack.sdk_name.endswith("_50ul")
                else 200
                if tiprack.sdk_name.endswith("_200ul")
                else 1000
            )
            if action.volume_ul > min(max_volume, tip_max_volume):
                raise ValueError(
                    f"{action.action_id} volume exceeds pipette/tip capacity"
                )
            tips_used_by_rack[action.tiprack_resource_id] = (
                tips_used_by_rack.get(action.tiprack_resource_id, 0) + 1
            )
            if tips_used_by_rack[action.tiprack_resource_id] > 96:
                raise ValueError(
                    f"{action.action_id} exceeds the confirmed 96-tip capacity of "
                    f"{action.tiprack_resource_id}"
                )
        elif isinstance(action, ThermocycleAction):
            module = _require_resource(
                by_id, action.module_resource_id, "module", action.action_id
            )
            labware = _require_resource(
                by_id,
                action.reaction_labware_resource_id,
                "labware",
                action.action_id,
            )
            if module.sdk_name != "thermocyclerModuleV2":
                raise ValueError("Thermocycle requires thermocyclerModuleV2")
            if labware.parent_resource_id != module.resource_id:
                raise ValueError("Thermocycle labware must be loaded on its module")
            if len(action.reaction_wells) != len(set(action.reaction_wells)):
                raise ValueError("Thermocycle reaction_wells must be unique")
        elif isinstance(action, IncubateAction):
            module = _require_resource(
                by_id, action.module_resource_id, "module", action.action_id
            )
            labware = _require_resource(
                by_id, action.labware_resource_id, "labware", action.action_id
            )
            if module.sdk_name not in {
                "temperatureModuleV2",
                "heaterShakerModuleV1",
            }:
                raise ValueError(
                    "Incubate supports only temperatureModuleV2 or heaterShakerModuleV1"
                )
            if labware.parent_resource_id != module.resource_id:
                raise ValueError("Incubate labware must be loaded on its module")
            if module.sdk_name == "temperatureModuleV2" and not (
                5 <= action.temperature_c <= 95
            ):
                raise ValueError("temperatureModuleV2 supports only 5-95 C")
            if module.sdk_name == "heaterShakerModuleV1" and not (
                4 <= action.temperature_c <= 90
            ):
                raise ValueError("heaterShakerModuleV1 supports only 4-90 C")
            if action.shaker_rpm is not None and module.sdk_name != "heaterShakerModuleV1":
                raise ValueError("shaker_rpm requires heaterShakerModuleV1")
        elif isinstance(action, MagnetAction):
            module = _require_resource(
                by_id, action.module_resource_id, "module", action.action_id
            )
            labware = _require_resource(
                by_id, action.labware_resource_id, "labware", action.action_id
            )
            if module.sdk_name != "magneticModuleV2":
                raise ValueError("Magnet requires magneticModuleV2")
            if labware.parent_resource_id != module.resource_id:
                raise ValueError("Magnet labware must be loaded on its module")


def _require_inventory(
    by_location: dict[tuple[str, str], LiquidWellInventoryV2],
    location: WellLocation,
    action_id: str,
) -> LiquidWellInventoryV2:
    item = by_location.get(_location_key(location))
    if item is None:
        raise ValueError(
            f"{action_id} requires confirmed source/destination inventory for "
            f"{location.resource_id}:{location.well}"
        )
    return item


def _validate_action_inventory(
    actions: list[ProtocolAction],
    inventory: list[LiquidWellInventoryV2],
    resume_checkpoints: list[AutomationResumeCheckpointV2],
) -> None:
    """Simulate the frozen action order without guessing any liquid state."""

    def load_state(
        items: list[LiquidWellInventoryV2],
    ) -> tuple[
        dict[tuple[str, str], LiquidWellInventoryV2],
        dict[tuple[str, str], float],
        float,
    ]:
        by_location = {_location_key(item.location): item for item in items}
        current = {key: item.initial_volume_ul for key, item in by_location.items()}
        return by_location, current, math.fsum(current.values())

    by_checkpoint = {
        item.after_manual_sop_step_id: item for item in resume_checkpoints
    }
    pause_step_ids = {
        action.manual_sop_step_id
        for action in actions
        if isinstance(action, PauseAction)
    }
    unknown_checkpoints = set(by_checkpoint) - pause_step_ids
    if unknown_checkpoints:
        raise ValueError(
            "resume checkpoints reference non-Pause steps: "
            + ", ".join(sorted(unknown_checkpoints))
        )
    by_location, current, initial_total = load_state(inventory)
    state_from_resume_checkpoint = False
    composition_changed_locations: set[tuple[str, str]] = set()
    pending_pause_step_id: str | None = None
    for action in actions:
        if isinstance(action, PauseAction):
            pending_pause_step_id = action.manual_sop_step_id
            continue
        if pending_pause_step_id is not None:
            checkpoint = by_checkpoint.get(pending_pause_step_id)
            if checkpoint is None:
                raise ValueError(
                    f"{action.action_id} cannot execute after Pause "
                    f"{pending_pause_step_id} without a user-confirmed inventory/"
                    "container resume checkpoint"
                )
            by_location, current, initial_total = load_state(
                checkpoint.well_inventory
            )
            state_from_resume_checkpoint = True
            composition_changed_locations = set()
            pending_pause_step_id = None
        if isinstance(action, TransferAction):
            source_key = _location_key(action.source)
            destination_key = _location_key(action.destination)
            if source_key == destination_key:
                raise ValueError(f"{action.action_id} source and destination are identical")
            source = _require_inventory(by_location, action.source, action.action_id)
            destination = _require_inventory(
                by_location, action.destination, action.action_id
            )
            if state_from_resume_checkpoint and not source.has_confirmed_concentration():
                raise ValueError(
                    f"{action.action_id} source {action.source.resource_id}:"
                    f"{action.source.well} lacks a user-confirmed actual concentration "
                    "in the post-Pause resume checkpoint"
                )
            if (
                state_from_resume_checkpoint
                and source.concentration_unit == "not_applicable"
                and re.search(
                    r"(?:oligo|primer|dna|rna|stock|pool)",
                    source.contents_label,
                    re.IGNORECASE,
                )
            ):
                raise ValueError(
                    f"{action.action_id} concentration-bearing source "
                    f"{action.source.resource_id}:{action.source.well} cannot use "
                    "concentration_unit=not_applicable"
                )
            if source_key in composition_changed_locations:
                raise ValueError(
                    f"{action.action_id} source composition changed after its last "
                    "confirmed checkpoint; insert a manual Pause and a new "
                    "user-confirmed inventory/concentration checkpoint"
                )
            source_remaining = current[source_key] - action.volume_ul
            destination_result = current[destination_key] + action.volume_ul
            if source_remaining < source.dead_volume_ul - 1e-9:
                raise ValueError(
                    f"{action.action_id} exceeds confirmed source inventory/dead-volume "
                    f"limit at {action.source.resource_id}:{action.source.well}"
                )
            if destination_result > destination.max_working_volume_ul + 1e-9:
                raise ValueError(
                    f"{action.action_id} exceeds confirmed destination working capacity "
                    f"at {action.destination.resource_id}:{action.destination.well}"
                )
            current[source_key] = source_remaining
            current[destination_key] = destination_result
            composition_changed_locations.add(destination_key)
            if not math.isclose(
                math.fsum(current.values()),
                initial_total,
                rel_tol=1e-12,
                abs_tol=1e-9,
            ):
                raise ValueError(
                    f"{action.action_id} violates strict transfer volume conservation"
                )
        elif isinstance(action, MixAction):
            location = _require_inventory(by_location, action.location, action.action_id)
            key = _location_key(action.location)
            if action.volume_ul > current[key] + 1e-9:
                raise ValueError(
                    f"{action.action_id} mix volume exceeds confirmed current volume at "
                    f"{action.location.resource_id}:{action.location.well}"
                )
            if current[key] < location.dead_volume_ul - 1e-9:
                raise ValueError(
                    f"{action.action_id} current volume is below the confirmed dead volume"
                )
        elif isinstance(action, ThermocycleAction):
            for well in action.reaction_wells:
                location = WellLocation(
                    resource_id=action.reaction_labware_resource_id,
                    well=well,
                )
                item = _require_inventory(by_location, location, action.action_id)
                observed = current[_location_key(location)]
                if not math.isclose(
                    observed,
                    float(action.reaction_volume_ul),
                    rel_tol=0.0,
                    abs_tol=1e-9,
                ):
                    raise ValueError(
                        f"{action.action_id} reaction volume does not match confirmed "
                        f"inventory at {location.resource_id}:{location.well}"
                    )
                if observed > item.max_working_volume_ul + 1e-9:
                    raise ValueError(
                        f"{action.action_id} reaction volume exceeds confirmed capacity"
                    )


class ProtocolActionDraftV2(StrictAutomationModel):
    """Human-confirmed action draft; prose is never translated without it."""

    schema_version: Literal["protocol_action_draft.v2"]
    workflow_type: Literal["PCA_ASSEMBLY_V1"]
    draft_id: Identifier
    status: Literal["confirmed"]
    confirmed_by_user: Literal[True]
    confirmation_ref: str = Field(min_length=1)
    protocol_parameter_manifest_sha256: Sha256
    manual_sop_sha256: Sha256
    hardware_binding_sha256: Sha256
    actions: list[ProtocolAction] = Field(min_length=1)
    unsupported: list[str] = Field(default_factory=list, max_length=0)
    unresolved: list[str] = Field(default_factory=list, max_length=0)

    @model_validator(mode="after")
    def validate_actions(self) -> "ProtocolActionDraftV2":
        _validate_action_order(self.actions)
        return self


class ManualSopStepBinding(StrictAutomationModel):
    step_id: str = Field(pattern=r"^S[0-9]+-[A-Za-z0-9.-]+$")
    content_sha256: Sha256
    action_ids: list[Identifier] = Field(min_length=1)


def _validate_action_manual_step_order(
    actions: list[ProtocolAction], steps: list[ManualSopStepBinding]
) -> None:
    """Bind executable order to reviewed SOP order and mandatory Pause gates."""

    _validate_present_t7e1_correction_pause_shape(
        [step.step_id for step in steps], actions
    )
    step_positions = {step.step_id: index for index, step in enumerate(steps)}
    required_positions = [
        step_positions[step_id]
        for step_id in REQUIRED_MANUAL_PAUSE_STEP_ORDER
        if step_id in step_positions
    ]
    if len(required_positions) != len(REQUIRED_MANUAL_PAUSE_STEP_ORDER):
        raise ValueError("manual SOP is missing a required PCA Pause gate")
    if required_positions != sorted(required_positions):
        raise ValueError("required PCA Pause gates are out of manual SOP order")

    action_step_positions: list[int] = []
    by_step: dict[str, list[ProtocolAction]] = {}
    for action in actions:
        if action.manual_sop_step_id not in step_positions:
            raise ValueError(
                f"{action.action_id} references an unknown manual SOP step"
            )
        action_step_positions.append(step_positions[action.manual_sop_step_id])
        by_step.setdefault(action.manual_sop_step_id, []).append(action)
    if action_step_positions != sorted(action_step_positions):
        raise ValueError("action order must follow the reviewed manual SOP step order")

    for step_id in REQUIRED_MANUAL_PAUSE_STEP_ORDER:
        bound = by_step.get(step_id, [])
        if len(bound) != 1 or not isinstance(bound[0], PauseAction):
            raise ValueError(f"{step_id} must bind exactly one Pause action")

    prerequisite_indexes = [
        index
        for index, action in enumerate(actions)
        if action.manual_sop_step_id in {"S0-VECTOR", "S1-2"}
    ]
    first_automated_index = next(
        (index for index, action in enumerate(actions) if not isinstance(action, PauseAction)),
        None,
    )
    if (
        first_automated_index is not None
        and prerequisite_indexes
        and first_automated_index <= max(prerequisite_indexes)
    ):
        raise ValueError(
            "S0-VECTOR and S1-2 Pause gates must precede every automated action"
        )


class ProtocolActionManifestV2(StrictAutomationModel):
    """Canonical, ready-only PCA action graph consumed by Stage 3."""

    schema_version: Literal["protocol_action_manifest.v2"]
    workflow_type: Literal["PCA_ASSEMBLY_V1"]
    manifest_id: Identifier
    status: Literal["ready"]
    stage1_bundle: BoundArtifact
    stage1_review_result: BoundArtifact
    protocol_parameter_manifest: BoundArtifact
    manual_sop: BoundArtifact
    hardware_binding: BoundArtifact
    action_draft: BoundArtifact
    protocol_parameter_semantic_snapshot_sha256: Sha256
    resources: list[HardwareResourceV2] = Field(min_length=1)
    well_inventory: list[LiquidWellInventoryV2] = Field(min_length=1)
    resume_checkpoints: list[AutomationResumeCheckpointV2] = Field(
        default_factory=list
    )
    manual_sop_steps: list[ManualSopStepBinding] = Field(min_length=1)
    actions: list[ProtocolAction] = Field(min_length=1)
    unsupported: list[str] = Field(default_factory=list, max_length=0)
    unresolved: list[str] = Field(default_factory=list, max_length=0)

    @model_validator(mode="after")
    def validate_ready_manifest(self) -> "ProtocolActionManifestV2":
        expected_roles = {
            "stage_bundle_manifest": self.stage1_bundle,
            "review_result": self.stage1_review_result,
            "protocol_parameter_manifest": self.protocol_parameter_manifest,
            "manual_sop": self.manual_sop,
            "hardware_binding": self.hardware_binding,
            "protocol_action_draft": self.action_draft,
        }
        for role, artifact in expected_roles.items():
            if artifact.role != role:
                raise ValueError(f"{role} artifact binding has role={artifact.role}")
        _validate_resources(self.resources)
        _validate_inventory(self.resources, self.well_inventory)
        _validate_resume_checkpoints(self.resources, self.resume_checkpoints)
        _validate_action_order(self.actions)
        _validate_action_manual_step_order(self.actions, self.manual_sop_steps)
        _validate_action_resources(self.actions, self.resources)
        _validate_action_inventory(
            self.actions, self.well_inventory, self.resume_checkpoints
        )

        step_ids = [item.step_id for item in self.manual_sop_steps]
        if len(step_ids) != len(set(step_ids)):
            raise ValueError("manual SOP step ids must be unique")
        steps = {item.step_id: item for item in self.manual_sop_steps}
        actions = {item.action_id: item for item in self.actions}
        covered: set[str] = set()
        for action in self.actions:
            step = steps.get(action.manual_sop_step_id)
            if step is None:
                raise ValueError(
                    f"{action.action_id} references an unknown manual SOP step"
                )
            if step.content_sha256 != action.manual_sop_step_sha256:
                raise ValueError(
                    f"{action.action_id} manual SOP step content hash mismatch"
                )
            covered.add(step.step_id)
        if covered != set(steps):
            raise ValueError("every manual SOP step must be covered by an action or Pause")
        for step in self.manual_sop_steps:
            if len(step.action_ids) != len(set(step.action_ids)):
                raise ValueError(f"{step.step_id} repeats action ids")
            expected = {
                action.action_id
                for action in self.actions
                if action.manual_sop_step_id == step.step_id
            }
            if set(step.action_ids) != expected or not expected:
                raise ValueError(f"{step.step_id} action coverage is inconsistent")
            if any(action_id not in actions for action_id in step.action_ids):
                raise ValueError(f"{step.step_id} references an unknown action")
        return self


class ActionTranslationEntry(StrictAutomationModel):
    action_id: Identifier
    action_type: Literal[
        "Transfer", "Mix", "Thermocycle", "Incubate", "Magnet", "Wait", "Pause"
    ]
    action_sha256: Sha256
    manual_sop_step_id: str = Field(pattern=r"^S[0-9]+-[A-Za-z0-9.-]+$")
    manual_sop_step_sha256: Sha256
    device_sop_block_id: Identifier
    device_sop_block_sha256: Sha256


class TranslationTraceV2(StrictAutomationModel):
    """Exact manual-step -> action -> restricted-device-SOP trace."""

    schema_version: Literal["translation_trace.v2"]
    workflow_type: Literal["PCA_ASSEMBLY_V1"]
    status: Literal["ready"]
    protocol_parameter_manifest_sha256: Sha256
    protocol_parameter_semantic_snapshot_sha256: Sha256
    manual_sop_sha256: Sha256
    protocol_action_manifest_sha256: Sha256
    device_sop_sha256: Sha256
    entries: list[ActionTranslationEntry] = Field(min_length=1)
    unresolved: list[str] = Field(default_factory=list, max_length=0)

    @model_validator(mode="after")
    def validate_entries(self) -> "TranslationTraceV2":
        ids = [item.action_id for item in self.entries]
        if len(ids) != len(set(ids)):
            raise ValueError("translation trace action ids must be unique")
        block_ids = [item.device_sop_block_id for item in self.entries]
        if len(block_ids) != len(set(block_ids)):
            raise ValueError("translation trace device SOP block ids must be unique")
        return self


class ExportTraceEntry(StrictAutomationModel):
    action_id: Identifier
    action_sha256: Sha256
    script_block_sha256: Sha256
    output_command_indexes: list[int] = Field(min_length=1)
    output_command_sha256: list[Sha256] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_output_mapping(self) -> "ExportTraceEntry":
        if len(self.output_command_indexes) != len(self.output_command_sha256):
            raise ValueError("output command indexes and hashes must align")
        if len(self.output_command_indexes) != len(set(self.output_command_indexes)):
            raise ValueError("output command indexes cannot repeat")
        if self.output_command_indexes != sorted(self.output_command_indexes):
            raise ValueError("output command indexes must be increasing")
        return self


class AlphaToolExportTraceV2(StrictAutomationModel):
    """Action -> generated script block -> actual vendor output command trace."""

    schema_version: Literal["alphatool_export_trace.v2"]
    workflow_type: Literal["PCA_ASSEMBLY_V1"]
    status: Literal["validated"]
    protocol_action_manifest_sha256: Sha256
    translation_trace_sha256: Sha256
    script_sha256: Sha256
    output_protocol_sha256: Sha256
    entries: list[ExportTraceEntry] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_entries(self) -> "AlphaToolExportTraceV2":
        ids = [item.action_id for item in self.entries]
        if len(ids) != len(set(ids)):
            raise ValueError("export trace action ids must be unique")
        indexes = [
            index for entry in self.entries for index in entry.output_command_indexes
        ]
        if len(indexes) != len(set(indexes)):
            raise ValueError("output commands cannot be claimed by multiple actions")
        return self


class AlphaToolOfflineBundleV2(StrictAutomationModel):
    """Versioned Stage 3 result; it can never describe a device submission."""

    schema_version: Literal["alphatool_offline_bundle.v2"]
    workflow_type: Literal["PCA_ASSEMBLY_V1"]
    workflow_id: str = Field(min_length=1)
    bundle_id: Identifier
    exportable: Literal[True]
    offline_only: Literal[True]
    network_attempted: Literal[False]
    publication_status: Literal["unpublished"]
    reviewer_provenance: Literal["api_verified_required"]
    source_stage: Literal["stage2_manual_to_device_sop"]
    stage2_bundle_id: str = Field(min_length=1)
    stage2_bundle_sha256: Sha256
    stage2_reviewer_run_id: str = Field(min_length=1)
    stage2_bundle: BoundArtifact
    stage2_review_result: BoundArtifact
    vendor_sdk_sha256: Sha256
    vendor_sdk: BoundArtifact
    protocol_action_manifest: BoundArtifact
    translation_trace: BoundArtifact
    device_sop: BoundArtifact
    script: BoundArtifact
    output_protocol: BoundArtifact
    export_trace: BoundArtifact
    static_validation_report: BoundArtifact
    dry_run_report: BoundArtifact

    @model_validator(mode="after")
    def validate_roles(self) -> "AlphaToolOfflineBundleV2":
        expected = {
            "stage_bundle_manifest": self.stage2_bundle,
            "review_result": self.stage2_review_result,
            "protocol_action_manifest": self.protocol_action_manifest,
            "translation_trace": self.translation_trace,
            "device_sop": self.device_sop,
            "alphatool_script": self.script,
            "output_protocol_json": self.output_protocol,
            "export_trace": self.export_trace,
            "vendor_sdk": self.vendor_sdk,
            "validation_report": self.static_validation_report,
        }
        for role, artifact in expected.items():
            if artifact.role != role:
                raise ValueError(f"offline bundle expected role={role}")
        if self.dry_run_report.role != "validation_report":
            raise ValueError("dry_run_report must use validation_report role")
        if self.vendor_sdk.sha256 != self.vendor_sdk_sha256:
            raise ValueError("vendor SDK artifact hash does not match vendor_sdk_sha256")
        if self.stage2_bundle.sha256 != self.stage2_bundle_sha256:
            raise ValueError(
                "Stage 2 bundle artifact hash does not match stage2_bundle_sha256"
            )
        return self


def ensure_finite_number(value: object, *, field_name: str) -> float:
    """Reject strings, booleans, NaN and infinity before action construction."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be an explicit numeric value")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{field_name} must be finite")
    return result


def is_sha256(value: object) -> bool:
    """Return whether *value* is the strict prefixed digest representation."""

    return isinstance(value, str) and re.fullmatch(SHA256_PATTERN, value) is not None
