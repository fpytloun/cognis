"""cognis-journal is a bundled system skill whose packaged files are its assets."""

from __future__ import annotations

from cognis.core.system_skill_assets import load_system_skill_assets
from cognis.core.system_skills import get_system_skill_default
from tests.unit.journal_skill_support import SKILL_DIR


def test_journal_skill_is_bundled_with_every_packaged_file_as_an_asset() -> None:
    skill = get_system_skill_default("cognis-journal")
    assets = {
        asset["filename"]: content for asset, content in load_system_skill_assets("cognis-journal")
    }
    on_disk = {
        str(path.relative_to(SKILL_DIR)): path.read_bytes()
        for path in SKILL_DIR.rglob("*")
        if path.is_file()
    }

    assert skill is not None and skill["name"] == "Cognis Journal"
    assert "builtin:data_sql" in skill["linked_tool_ids"]
    assert assets == on_disk
    assert {
        "schema/v2.sql",
        "schema/migrations/1_to_2.sql",
        "recipes.json",
        "programs/collect.py",
        "workflows/journal-handler.json",
        "dashboard/labels.json",
        "tools/journal_setup.cognis.py",
    } <= set(assets)
