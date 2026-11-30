#!/usr/bin/env python3
"""Validate the delivery template; optionally copy it to a local SKILL.md.

No network or Multica writes. Frontmatter deliberately uses only two flat
scalars (plain or JSON-quoted), so this tool needs no YAML dependency in CI.
"""
import argparse
import json
import os
from pathlib import Path
import re
import tempfile


DEFAULT_SOURCE = Path(__file__).resolve().parents[1] / "instructions/delivery.md"
# Repository editorial budget, not a claim about a Multica server limit.
MAX_CHARACTERS = 6000
MAX_DESCRIPTION = 1024
FIELD_CONSTRAINTS = {
    "issue": "UUID",
    "repository": "owner/name",
    "pr": "positive integer",
    "base_ref": "nonempty string",
    "head_ref": "nonempty string",
    "head": "40 lowercase hex",
    "ready": "true",
    "standalone": "true (optional)",
}


def validate(content):
    """Return diagnostics without writing files or echoing template contents."""
    errors = []
    if len(content) > MAX_CHARACTERS:
        errors.append(f"character budget exceeded: {len(content)} > {MAX_CHARACTERS}")
    lines = content.splitlines()
    metadata = {}
    if not lines or lines[0] != "---" or "---" not in lines[1:]:
        errors.append("missing or unclosed frontmatter")
        body = ""
    else:
        end = lines.index("---", 1)
        for line in lines[1:end]:
            match = re.fullmatch(r"(name|description):[ \t]*(.+)", line)
            if not match:
                errors.append("frontmatter supports only flat name/description scalars")
                continue
            key, value = match.groups()
            value = value.strip()
            if key in metadata:
                errors.append(f"duplicate frontmatter key: {key}")
            if value.startswith('"'):
                try:
                    value = json.loads(value)
                except ValueError:
                    value = None
            elif (not value or value[0] in "'|>!&*[{#%@`" or re.search(r":(?:\s|$)", value)
                  or re.match(r"[-?:](?:\s|$)", value) or " #" in value
                  or value.lower() in {"null", "true", "false", "~", "yes", "no", "on", "off",
                                       ".nan", ".inf", "-.inf", "+.inf"}
                  or re.fullmatch(r"[-+]?\d[\d_eE.:+/-]*", value)):
                value = None
            if (not isinstance(value, str) or not value.strip()
                    or any(character in value for character in "\n\r<>")):
                errors.append(f"invalid frontmatter scalar: {key}")
            metadata[key] = value
        body = "\n".join(lines[end + 1:])
    if metadata.get("name") != "pr-delivery":
        errors.append("name must be pr-delivery")
    description = metadata.get("description")
    if not isinstance(description, str) or not description.strip():
        errors.append("description is required")
    elif len(description) > MAX_DESCRIPTION:
        errors.append(f"description exceeds {MAX_DESCRIPTION} characters")
    if not body.strip():
        errors.append("skill body is required")

    # Validate the receipt schema table, not incidental mentions in prose.
    fields = {}
    in_fence = False
    for line in body.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            in_fence = not in_fence
        if in_fence:
            continue
        match = re.fullmatch(r"\|\s*`([a-z_]+)`\s*\|\s*([^|]+)\|\s*([^|]*)\|", line)
        if match:
            field, constraint, explanation = (part.strip() for part in match.groups())
            if field in fields:
                errors.append(f"duplicate receipt field: {field}")
            fields[field] = (constraint, explanation)
    for field, constraint in FIELD_CONSTRAINTS.items():
        if field not in fields:
            errors.append(f"missing receipt field description: {field}")
        elif fields[field][0] != constraint or not fields[field][1]:
            errors.append(f"invalid receipt constraint or empty explanation: {field}")
    for field in fields.keys() - FIELD_CONSTRAINTS.keys():
        errors.append(f"unknown receipt field: {field}")
    return errors


def sync_local(target, content):
    """Atomically copy validated content to an explicitly selected local file."""
    target = Path(target)
    if target.name != "SKILL.md" or target.is_symlink() or not target.parent.is_dir():
        raise ValueError("sync target must be a non-symlink SKILL.md in an existing directory")
    if target.exists() and target.read_text(encoding="utf-8") == content:
        return False
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                         dir=target.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--sync-to", type=Path, metavar="PATH/SKILL.md",
                        help="explicit local copy after validation; never installs to Multica")
    args = parser.parse_args(argv)
    report = {"valid": False, "max_characters": MAX_CHARACTERS, "synced": False}
    try:
        content = args.source.read_text(encoding="utf-8")
        errors = validate(content)
        report.update(characters=len(content), errors=errors)
        if not errors:
            if args.sync_to is not None:
                report["synced"] = sync_local(args.sync_to, content)
            report["valid"] = True
    except (OSError, UnicodeError, ValueError) as error:
        # Do not print file content, including malformed UTF-8 bytes.
        report["errors"] = [f"file operation failed: {type(error).__name__}"]
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
