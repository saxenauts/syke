"""Minimal 4-field Spaces for structural isolation without toggle bloat.

Configuration lives at ``~/.syke/spaces.json`` (mode 0600, outside the agent's
writable workspace). When the file is absent or empty, Syke operates with zero
Space chrome and 100% default behavior.

Each Space has strictly 4 fields:
  - ``id``: lowercase slug (e.g. ``"work"``)
  - ``name``: display label (e.g. ``"Work"``)
  - ``roots``: canonical folder paths matched via longest-prefix resolution
  - ``local_only``: when ``True``, never synced to peers, never uploaded to
    Blossom, kernel-denied to remote/untrusted runs, and isolated from default hooks.
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SPACES_PATH = Path.home() / ".syke" / "spaces.json"
_INITIAL_SPACES_PATH = SPACES_PATH
_SPACE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")


def _canonical_path_str(raw: str | Path) -> str:
    expanded = os.path.expanduser(str(raw))
    real = os.path.realpath(expanded)
    nfc = unicodedata.normalize("NFC", real)
    return os.path.normcase(nfc)


def _raw_abs_path_str(raw: str | Path) -> str:
    expanded = os.path.abspath(os.path.expanduser(str(raw)))
    nfc = unicodedata.normalize("NFC", expanded)
    return os.path.normcase(nfc)


def _is_relative_str(candidate: str, root: str) -> bool:
    try:
        return Path(candidate).is_relative_to(Path(root))
    except ValueError:
        return False


def has_symlink_component(path: str | Path) -> bool:
    """Return True if ``path`` or any existing parent component is a symlink."""
    expanded = Path(os.path.expanduser(str(path)))
    cur = Path(os.path.abspath(str(expanded)))
    seen: set[str] = set()
    while True:
        s = str(cur)
        if s in seen:
            break
        seen.add(s)
        try:
            if cur.is_symlink():
                return True
        except OSError:
            pass
        if cur.parent == cur:
            break
        cur = cur.parent
    return False


@dataclass(frozen=True)
class SpaceConfig:
    id: str
    name: str
    roots: tuple[str, ...] = ()
    local_only: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "roots": list(self.roots),
            "local_only": bool(self.local_only),
        }

    def canonical_roots(self) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for root in self.roots:
            if not root or not root.strip():
                continue
            out.append((_raw_abs_path_str(root), _canonical_path_str(root)))
        return out


@dataclass(frozen=True)
class SpacesRegistry:
    spaces: tuple[SpaceConfig, ...] = field(default_factory=tuple)

    def get_space(self, space_id: str | None) -> SpaceConfig | None:
        if not space_id:
            return None
        needle = space_id.strip().lower()
        for sp in self.spaces:
            if sp.id == needle:
                return sp
        return None

    def is_local_only_space(self, space_id: str | None) -> bool:
        sp = self.get_space(space_id)
        return bool(sp and sp.local_only)

    def local_only_spaces(self) -> list[SpaceConfig]:
        return [sp for sp in self.spaces if sp.local_only]

    def resolve_for_path(self, path: str | Path | None) -> SpaceConfig | None:
        """Longest-prefix match checking both canonical realpath and raw path."""
        if not path or not self.spaces:
            return None
        cand_raw = _raw_abs_path_str(path)
        cand_real = _canonical_path_str(path)

        best: tuple[int, bool, SpaceConfig] | None = None
        for sp in self.spaces:
            for root_raw, root_real in sp.canonical_roots():
                matched_len = 0
                if _is_relative_str(cand_real, root_real):
                    matched_len = max(matched_len, len(root_real))
                if _is_relative_str(cand_raw, root_raw):
                    matched_len = max(matched_len, len(root_raw))
                if _is_relative_str(cand_real, root_raw):
                    matched_len = max(matched_len, len(root_raw))
                if matched_len > 0:
                    # Prefer longest root; on tie prefer local_only (restrictive precedence).
                    rank = (matched_len, bool(sp.local_only))
                    if best is None or rank > (best[0], best[1]):
                        best = (matched_len, bool(sp.local_only), sp)
        return best[2] if best is not None else None

    def is_path_local_only(self, path: str | Path | None) -> bool:
        sp = self.resolve_for_path(path)
        return bool(sp and sp.local_only)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "spaces": [sp.to_dict() for sp in self.spaces],
        }


def spaces_config_path(home: Path | None = None) -> Path:
    if home is not None:
        return Path(home).expanduser().resolve() / ".syke" / "spaces.json"
    # Dynamically honor HOME overrides in tests/daemons unless SPACES_PATH was monkeypatched.
    default_at_import = Path.home() / ".syke" / "spaces.json"
    if SPACES_PATH != _INITIAL_SPACES_PATH:
        return SPACES_PATH
    return default_at_import


def load_spaces(home: Path | None = None) -> SpacesRegistry:
    path = spaces_config_path(home)
    if not path.is_file():
        return SpacesRegistry()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return SpacesRegistry()
    items = raw.get("spaces") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        return SpacesRegistry()

    parsed: list[SpaceConfig] = []
    seen_ids: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_id = str(item.get("id") or "").strip().lower()
        if not raw_id or raw_id in seen_ids or not _SPACE_ID_RE.match(raw_id):
            continue
        seen_ids.add(raw_id)
        name = str(item.get("name") or raw_id).strip()[:64] or raw_id
        raw_roots = item.get("roots")
        roots: list[str] = []
        if isinstance(raw_roots, list):
            for r in raw_roots:
                if isinstance(r, str) and r.strip():
                    roots.append(r.strip())
        local_only = bool(item.get("local_only", False))
        # Also tolerate sync="local_only" if hand-edited.
        if str(item.get("sync") or "").strip().lower() == "local_only":
            local_only = True
        parsed.append(
            SpaceConfig(
                id=raw_id,
                name=name,
                roots=tuple(roots),
                local_only=local_only,
            )
        )
    return SpacesRegistry(spaces=tuple(parsed))


def save_spaces(registry: SpacesRegistry, home: Path | None = None) -> Path:
    path = spaces_config_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(registry.to_dict(), indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def add_space(
    space_id: str,
    roots: list[str] | tuple[str, ...],
    *,
    name: str | None = None,
    local_only: bool = False,
    home: Path | None = None,
) -> SpaceConfig:
    clean_id = space_id.strip().lower()
    if not _SPACE_ID_RE.match(clean_id):
        raise ValueError(
            f"Invalid space id {space_id!r}: use lowercase letters, digits, "
            "hyphens, or underscores."
        )
    clean_roots = tuple(
        dict.fromkeys(str(Path(r).expanduser().resolve()) for r in roots if str(r).strip())
    )
    entry = SpaceConfig(
        id=clean_id,
        name=(name or clean_id).strip()[:64] or clean_id,
        roots=clean_roots,
        local_only=bool(local_only),
    )
    reg = load_spaces(home=home)
    updated = [sp for sp in reg.spaces if sp.id != clean_id]
    updated.append(entry)
    save_spaces(SpacesRegistry(spaces=tuple(updated)), home=home)
    return entry


def remove_space(space_id: str, *, home: Path | None = None) -> bool:
    clean_id = space_id.strip().lower()
    reg = load_spaces(home=home)
    remaining = [sp for sp in reg.spaces if sp.id != clean_id]
    if len(remaining) == len(reg.spaces):
        return False
    save_spaces(SpacesRegistry(spaces=tuple(remaining)), home=home)
    return True


def resolve_space_for_path(
    path: str | Path | None,
    *,
    home: Path | None = None,
) -> SpaceConfig | None:
    return load_spaces(home=home).resolve_for_path(path)


def is_path_local_only(path: str | Path | None, *, home: Path | None = None) -> bool:
    return load_spaces(home=home).is_path_local_only(path)


def local_only_deny_paths(
    workspace_root: Path | None = None,
    *,
    home: Path | None = None,
) -> list[str]:
    """Return all filesystem paths belonging to ``local_only`` Spaces for kernel deny lists."""
    reg = load_spaces(home=home)
    paths: list[str] = []
    for sp in reg.local_only_spaces():
        for root in sp.roots:
            resolved = str(Path(root).expanduser().resolve())
            if resolved not in paths:
                paths.append(resolved)
        if workspace_root is not None:
            sp_dir = str(Path(workspace_root).expanduser().resolve() / "spaces" / sp.id)
            if sp_dir not in paths:
                paths.append(sp_dir)
    return paths


def space_memex_path(
    workspace_root: Path,
    space: SpaceConfig,
) -> Path:
    ws = Path(workspace_root).expanduser().resolve()
    if space.local_only:
        return ws / "spaces" / space.id / "MEMEX.md"
    return ws / "memex" / "spaces" / f"{space.id}.md"
