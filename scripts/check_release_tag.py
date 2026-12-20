#!/usr/bin/env python3

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path


def _extract_frontmatter_version(path: Path) -> str | None:
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return None
    frontmatter = "\n".join(lines[1:end_idx])
    match = re.search(r"(?m)^version:\s*[\"']?([^\"'\s#]+)[\"']?\s*$", frontmatter)
    return match.group(1) if match else None


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: check_release_tag.py vX.Y.Z", file=sys.stderr)
        return 1

    tag = sys.argv[1].strip()
    if not tag.startswith("v"):
        print(f"release tag must start with 'v': {tag}", file=sys.stderr)
        return 1

    version = tag[1:]
    repo_root = Path(__file__).resolve().parent.parent

    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    project_version = pyproject["project"]["version"]

    init_text = (repo_root / "syke" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'__version__\s*=\s*"([^"]+)"', init_text)
    if match is None:
        print("failed to find __version__ in syke/__init__.py", file=sys.stderr)
        return 1
    package_version = match.group(1)

    skill_versions: dict[str, str] = {}
    for rel_path in ("SKILL.md", "syke/distribution/SKILL.md"):
        skill_ver = _extract_frontmatter_version(repo_root / rel_path)
        if skill_ver is None:
            print(f"failed to find frontmatter version in {rel_path}", file=sys.stderr)
            return 1
        skill_versions[rel_path] = skill_ver

    mismatches = [
        f"{rel_path}={skill_ver}"
        for rel_path, skill_ver in skill_versions.items()
        if skill_ver != project_version
    ]
    if version != project_version or version != package_version or mismatches:
        details = [
            f"tag={version}",
            f"pyproject={project_version}",
            f"package={package_version}",
            *(f"{k}={v}" for k, v in skill_versions.items()),
        ]
        print(f"release tag/version mismatch: {', '.join(details)}", file=sys.stderr)
        return 1

    print(f"release tag matches project version: {tag}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
