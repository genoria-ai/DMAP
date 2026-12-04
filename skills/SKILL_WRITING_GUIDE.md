# Skill Writing Standards

> All `SKILL.md` files and scripts must follow these standards.

## Script Input Standards

- Use **absolute paths** for all file paths (a defensive design that eliminates working-directory ambiguity).
- Accept arguments consistently through `argparse`; every script must support `--help`.
- Use consistent kebab-case argument names (`--input`, `--output-dir`, `--organism`).
- Set `required=True` for required arguments and provide sensible defaults for optional arguments.

## Script Output Standards

**Core principle: stdout must contain only a summary (<2 KB); write large datasets to files.**

Only the summary and file paths appear in the LLM context. Retrieve file contents with `read_file` when needed.

Standard JSON stdout format:

```json
{
  "status": "success",
  "summary": "Found 358 sequences; 47 representative sequences remained after clustering",
  "output_files": {
    "main": "/home/user/bucket/prefix/clustering_result.fasta",
    "report": "/home/user/bucket/prefix/clustering_report.xlsx"
  },
  "metrics": { "total": 358, "clustered": 47, "identity_threshold": 0.9 },
  "preview": ["Summary of the first 3 records"],
  "error": null
}
```

## Error-Handling Standards

- When a script fails, output structured JSON and **do not swallow the error**:
  ```json
  {
    "status": "error",
    "error": "invalid_input: sequence length must be multiple of 3"
  }
  ```
- When dependencies are missing, degrade gracefully: emit a JSON error, call `sys.exit(1)`, and do not print a traceback.
- Preserve complete error details for the LLM. Seeing the failure lets the model update its assumptions and reduces the likelihood of repeating the same mistake.

## `SKILL.md` Structure Standards

Every `SKILL.md` file must contain the following sections:

1. **Function Description** — State in one sentence what the skill does.
2. **When to Use / When Not to Use** — Prevent the LLM from selecting the wrong tool.
3. **Script Usage** — Provide complete command examples, including absolute paths such as `/home/user/skills/{skill_name}/scripts/...`.
4. **Parameter Reference** — Use a table to list each parameter's type, whether it is required, and its default value.
5. **Output Format** — Provide an example of the JSON written to stdout.
6. **Relationship to Other Skills** — Explain what upstream skills produce and what downstream skills require.
7. **Expert Review** — State whether to call `request_expert_review`; do not call it by default.

## Script Template

```python
#!/usr/bin/env python3
"""Brief description of what this script does.

Usage:
    python /home/user/skills/{skill_name}/scripts/{script}.py --input /path/to/input --output /path/to/output
"""

import argparse
import json
import sys


def main():
    parser = argparse.ArgumentParser(description="...")
    parser.add_argument("--input", required=True, help="Input file path (absolute)")
    parser.add_argument("--output", default="", help="Output file path (absolute)")
    args = parser.parse_args()

    try:
        # ... core logic ...
        result = {
            "status": "success",
            "summary": "...",
            "output_files": {"main": args.output},
            "metrics": {},
            "error": None,
        }
    except Exception as e:
        result = {"status": "error", "error": str(e)}
        print(json.dumps(result, ensure_ascii=False))
        sys.exit(1)

    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
```
