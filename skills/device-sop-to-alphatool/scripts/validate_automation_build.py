#!/usr/bin/env python3
"""Run local build validation for an Alphatool protocol script."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import venv
import zipfile
from pathlib import Path


def _run(cmd: list[str], *, env: dict[str, str] | None = None) -> dict[str, object]:
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env)
    return {
        "command": cmd,
        "exit_code": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


def _ensure_cli(cli_path: Path, wheel_path: Path, install_if_missing: bool) -> tuple[Path | None, dict[str, object] | None]:
    if cli_path.exists():
        return cli_path, None
    discovered = shutil.which("mgi_alphatool")
    if discovered:
        return Path(discovered), None
    if wheel_path.exists():
        return None, None
    if not install_if_missing:
        return None, None

    venv_dir = cli_path.parents[1]
    try:
        venv.EnvBuilder(with_pip=True, clear=False).create(venv_dir)
    except Exception as exc:
        return None, {
            "command": [sys.executable, "-m", "venv", str(venv_dir)],
            "exit_code": 1,
            "stdout": "",
            "stderr": str(exc),
        }

    pip_path = venv_dir / "bin" / "pip"
    install = _run([str(pip_path), "install", str(wheel_path)])
    if install["exit_code"] != 0:
        return None, install
    if cli_path.exists():
        return cli_path, install
    discovered = shutil.which("mgi_alphatool")
    if discovered:
        return Path(discovered), install
    return None, install


def _wheel_import_root(wheel_path: Path) -> Path:
    """Return an importable directory for the vendored wheel.

    The AlphaTool wheel contains namespace-style subpackages without every
    intermediate ``__init__.py``. Importing it directly as a zip can miss those
    packages on some Python builds, so extract it once and use the directory on
    ``PYTHONPATH``.
    """

    extract_dir = Path(tempfile.gettempdir()) / "aioagent_alphatool_wheels" / wheel_path.stem
    marker = extract_dir / ".extracted"
    if marker.exists():
        return extract_dir
    extract_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(wheel_path) as archive:
        archive.extractall(extract_dir)
    marker.write_text(wheel_path.name, encoding="utf-8")
    return extract_dir


def _wheel_env(wheel_path: Path) -> dict[str, str]:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    entries = [str(_wheel_import_root(wheel_path))]
    if existing:
        entries.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(entries)
    return env


def _python_for_sdk(
    resolved_cli: Path | None,
    wheel_path: Path,
) -> tuple[Path, dict[str, str] | None]:
    """Return a Python executable/env that can import the SDK package."""

    if resolved_cli is not None:
        candidate = resolved_cli.parent / "python"
        if candidate.exists():
            return candidate, None
    if wheel_path.exists():
        return Path(sys.executable), _wheel_env(wheel_path)
    return Path(sys.executable), None


def main() -> None:
    parser = argparse.ArgumentParser(description="Validate Alphatool build outputs")
    parser.add_argument("--script", required=True)
    parser.add_argument("--device-sop", required=True)
    parser.add_argument("--output-json", required=True)
    parser.add_argument("--report", required=True)
    parser.add_argument("--install-if-missing", action="store_true")
    args = parser.parse_args()

    script_path = Path(args.script)
    device_sop_path = Path(args.device_sop)
    output_json = Path(args.output_json)
    report_path = Path(args.report)

    script_dir = Path(__file__).resolve().parent
    cli_path = script_dir / "vendor" / ".venv" / "bin" / "mgi_alphatool"
    wheel_path = script_dir / "vendor" / "mgi_alphatool-1.4.11-py3-none-any.whl"
    validator_path = script_dir.parent / "validators" / "validate_device_code_alignment.py"

    steps: list[dict[str, object]] = []
    overall_ok = True

    if not script_path.exists():
        result = {"status": "failed", "error": f"script not found: {script_path}"}
        report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(1)

    if not device_sop_path.exists():
        result = {"status": "failed", "error": f"device_sop not found: {device_sop_path}"}
        report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(1)

    resolved_cli, install_step = _ensure_cli(cli_path, wheel_path, args.install_if_missing)
    if install_step:
        install_step["name"] = "install_cli"
        install_step["ok"] = install_step["exit_code"] == 0
        steps.append(install_step)
        overall_ok &= bool(install_step["ok"])

    python_executable, sdk_env = _python_for_sdk(resolved_cli, wheel_path)
    python_step = _run([str(python_executable), str(script_path)], env=sdk_env)
    python_step["name"] = "python_run"
    python_step["ok"] = python_step["exit_code"] == 0
    steps.append(python_step)
    overall_ok &= bool(python_step["ok"])

    if resolved_cli is None and not wheel_path.exists():
        cli_step = {
            "name": "cli_export",
            "ok": False,
            "error": "mgi_alphatool CLI not found",
            "command": ["mgi_alphatool", "-i", str(script_path), "-o", str(output_json)],
        }
        steps.append(cli_step)
        overall_ok = False
    else:
        output_json.unlink(missing_ok=True)
        if resolved_cli is None:
            cli_cmd = [
                str(python_executable),
                "-c",
                "from mgi_alphatool.cli import py2json; py2json()",
                "-i",
                str(script_path),
                "-o",
                str(output_json),
            ]
            cli_step = _run(cli_cmd, env=sdk_env)
            cli_step["sdk_source"] = str(wheel_path)
        else:
            cli_step = _run([str(resolved_cli), "-i", str(script_path), "-o", str(output_json)])
        cli_step["name"] = "cli_export"
        cli_stdout = str(cli_step.get("stdout") or "")
        cli_stderr = str(cli_step.get("stderr") or "")
        cli_step["ok"] = (
            cli_step["exit_code"] == 0
            and "Error executing script" not in cli_stdout
            and "Traceback" not in cli_stderr
            and output_json.exists()
        )
        steps.append(cli_step)
        overall_ok &= bool(cli_step["ok"])

    json_step: dict[str, object]
    try:
        json.loads(output_json.read_text(encoding="utf-8"))
        json_step = {
            "name": "json_validation",
            "ok": True,
            "command": ["json.loads", str(output_json)],
        }
    except Exception as exc:
        json_step = {
            "name": "json_validation",
            "ok": False,
            "error": str(exc),
            "command": ["json.loads", str(output_json)],
        }
        overall_ok = False
    steps.append(json_step)

    alignment_step = _run(
        [sys.executable, str(validator_path), str(script_path), str(device_sop_path)]
    )
    alignment_step["name"] = "alignment_validation"
    alignment_step["ok"] = alignment_step["exit_code"] == 0
    steps.append(alignment_step)
    overall_ok &= bool(alignment_step["ok"])

    report = {
        "status": "success" if overall_ok else "failed",
        "script": str(script_path),
        "device_sop": str(device_sop_path),
        "output_protocol": str(output_json),
        "steps": steps,
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    sys.exit(0 if overall_ok else 1)


if __name__ == "__main__":
    main()
