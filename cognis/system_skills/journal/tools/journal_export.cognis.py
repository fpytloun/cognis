# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///

# /// cognis-tool
# description = """Write the open journal as Markdown to an export document. The text comes \
# from the journal's v_export_markdown view, so the same journal head always gives the same \
# bytes. A new revision is written only when the text changed. Pass target to update an \
# existing export document (the export must own it: anything written there by hand is \
# replaced), or omit it to create a new one. Nothing reads the export back."""
# side_effects = true
# tools = ["builtin:data_sql", "builtin:artifact_get_content", "builtin:artifact_write"]
# limits = { wall_seconds = 120, max_calls = 60 }
#
# [parameters]
# type = "object"
# required = ["journal"]
# additionalProperties = false
# properties.journal = { type = "string", pattern = "^art_[0-9a-f]{32}$", description = "Journal lineage ID." }
# properties.target = { type = "string", pattern = "^art_[0-9a-f]{32}$", description = "Export document (any revision); omit to create one." }
# properties.filename = { type = "string", default = "journal.md", description = "File name of a new export document." }
#
# [output_schema]
# type = "object"
# required = ["changed", "artifact_id"]
# ///
"""Export the open journal as Markdown. The header is the contract.

Also the program of the journal-export workflow, which journal_setup fills from this file.
"""

# A query result is capped in size, so read the text in pieces. Every piece must
# come from the same journal revision; a write between pieces starts over.
PIECE = 4000


async def read_markdown():
    revision, parts = None, []
    while True:
        page = await cognis.tools.data_sql(
            sources={"j": inputs["journal"]},
            sql=(
                f"SELECT substr(markdown, k * {PIECE} + 1, {PIECE}) AS part FROM "
                f"j.v_export_markdown, range($start, CAST(ceil(length(markdown) / {PIECE}) AS BIGINT)) "
                "AS r(k) ORDER BY k"
            ),
            params={"start": len(parts)},
        )
        seen = page.data["source_vector"]["j"]["artifact_id"]
        if revision not in (None, seen):
            return None
        revision = seen
        if not page.data["rows"] and page.data.get("truncated"):
            raise RuntimeError("one export piece is larger than a query result")
        parts += [row["part"] for row in page.data["rows"]]
        if not page.data.get("truncated"):
            return "".join(parts)


for _ in range(3):
    markdown = await read_markdown()
    if markdown is not None:
        break
else:
    raise RuntimeError("the journal kept changing during the export; try again later")

target = inputs.get("target")
if target is None:
    written = await cognis.tools.artifact_write(
        filename=inputs.get("filename", "journal.md"), content=markdown, mime_type="text/markdown"
    )
    await cognis.emit({"changed": True, "artifact_id": written.data["artifact_id"]})
else:
    current = (await cognis.tools.artifact_get_content(artifact_id=target, latest=True)).data
    if current["content"] == markdown:
        await cognis.emit({"changed": False, "artifact_id": current["artifact_id"]})
    else:
        written = await cognis.tools.artifact_write(
            supersedes=current["artifact_id"], content=markdown
        )
        await cognis.emit({"changed": True, "artifact_id": written.data["artifact_id"]})
