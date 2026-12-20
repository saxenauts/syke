"""Phase 0 tests for AGY/Claude/Codex skill & hook revival (pure full-quality sidekick)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from syke.config_file import _build_config
from syke.distribution.context_files import _get_skill_content
from syke.distribution.hooks import audit_skills_and_hooks, install_harness_integrations


def test_config_includes_agy_plugin_skill_path() -> None:
    cfg = _build_config({})
    assert "~/.gemini/config/plugins/syke/skills" in cfg.paths.distribution.skills_dirs


def test_skill_md_is_pure_full_quality_sidekick() -> None:
    content = _get_skill_content()
    assert "Use when" in content
    assert "NEVER run `syke share`" in content
    # Pure full-quality sidekick: no raw DB search CLI, no low-thinking downgrade
    assert "syke show" not in content
    assert "syke search" not in content
    assert "--deep" not in content
    root_skill = Path(__file__).resolve().parents[1] / "SKILL.md"
    assert root_skill.read_text(encoding="utf-8") == content


def test_install_harness_integrations_and_audit(tmp_path: Path) -> None:
    fake_home = tmp_path / "u"
    (fake_home / ".gemini" / "config").mkdir(parents=True)
    (fake_home / ".claude" / "skills").mkdir(parents=True)
    (fake_home / ".codex" / "skills").mkdir(parents=True)
    (fake_home / ".syke" / "workspace").mkdir(parents=True)
    (fake_home / ".syke" / "workspace" / "MEMEX.md").write_text(
        "# MEMEX\nActive project: Syke Phase 0.\n", encoding="utf-8"
    )
    claude_settings = fake_home / ".claude" / "settings.json"
    claude_settings.write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionStart": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "~/.local/bin/custom-local-check",
                                }
                            ]
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    skill = _get_skill_content()
    for d in (fake_home / ".claude" / "skills", fake_home / ".codex" / "skills"):
        p = d / "syke" / "SKILL.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(skill, encoding="utf-8")

    written = install_harness_integrations(skill, home=fake_home)
    assert written
    assert install_harness_integrations(skill, home=fake_home) == []

    merged_claude = json.loads(claude_settings.read_text(encoding="utf-8"))
    rendered_claude = json.dumps(merged_claude)
    assert "custom-local-check" in rendered_claude
    assert "claude_session_start.py" in rendered_claude
    assert "claude_share_guard.py" in rendered_claude

    agy_ss = fake_home / ".gemini" / "config" / "plugins" / "syke" / "scripts" / "session_start.py"
    proc = subprocess.run(
        [sys.executable, str(agy_ss)],
        input="{}",
        env={"HOME": str(fake_home), "PATH": ""},
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(proc.stdout)
    injected = out["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "<syke_memex" in injected
    assert "Syke Phase 0" in injected

    audit = audit_skills_and_hooks(skill, home=fake_home)
    assert audit["ok"] is True, audit
    assert len(audit["checks"]) >= 8
