"""Genealogy blocks: validation, evaluation, photo grants and each reader's own default."""

from __future__ import annotations

import json
import time
from io import BytesIO
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from PIL import Image

from cognis.api.middleware import AuthenticationMiddleware
from cognis.api.routes import deliverables as deliverable_routes
from cognis.channels.rich_markdown import render_rich_markdown
from cognis.core.artifact_revisions import ContentActor, write_artifact_document
from cognis.core.deliverable_links import _sign_share_token
from cognis.core.document_people import PersonGrantRequest, set_person
from cognis.models.deliverable import RichPayloadValidationError, normalize_rich_payload
from cognis.models.rich_genealogy import validate_rows
from cognis.rendering.deliverables import render_standalone_html
from tests.unit.test_feedback_runtime import OTHER, OWNER, harness  # noqa: F401
from tests.unit.test_rich_action_files import image_bytes
from tests.unit.test_rich_actions_runtime import actions, publish  # noqa: F401
from tests.unit.test_rich_purpose_table_images import _owned

SOURCE = "art_" + "0" * 32
PEOPLE = "{{ data.tree.people }}"
PERSON = "{{ data.tree.people | selectattr('id', 'equalto', params.person) | list }}"


def _payload(source: str = SOURCE, **params: dict) -> dict:
    return {
        "type": "report",
        "title": "Rodokmen",
        "language": "cs",
        "data_sources": {"tree": {"artifact": source}},
        "params": {
            "focus": {"type": "text", "max_length": 32, "default": "I1", "transient": True},
            "person": {"type": "text", "max_length": 32, "transient": True},
            **params,
        },
        "blocks": [
            {
                "type": "family_tree",
                "title": "Strom",
                "image_purpose": "family_photo",
                "people": {"bind": PEOPLE},
                "parents": {"bind": "{{ data.tree.parents }}"},
                "focus_param": "focus",
                "open_param": "person",
            },
            {
                "type": "person_profile",
                "param": "person",
                "focus_param": "focus",
                "image_purpose": "family_photo",
                "person": {"bind": PERSON},
                "relatives": {"bind": "{{ data.tree.relatives }}"},
            },
        ],
    }


@pytest.mark.parametrize("relation", [["adopted"], {"kind": "adopted"}, 1, "Adopted"])
def test_parent_relation_outside_the_contract_names_the_column(relation):
    rows = {"parents": [{"child": "I1", "parent": "I2", "relation": relation}]}
    with pytest.raises(ValueError, match="parents.relation must be"):
        validate_rows("family_tree", rows)


def test_genealogy_blocks_validate_param_references_and_row_actions():
    normalized, _ = normalize_rich_payload(_payload())
    assert normalized["blocks"][0]["focus_param"] == "focus"
    assert normalized["params"]["focus"]["transient"] is True

    wrong_param = _payload()
    wrong_param["params"]["focus"] = {"type": "boolean", "default": False}
    with pytest.raises(RichPayloadValidationError) as error:
        normalize_rich_payload(wrong_param)
    assert error.value.path == "$.blocks[0].focus_param"

    unknown_field = _payload()
    unknown_field["blocks"][0]["pedigree"] = True
    with pytest.raises(RichPayloadValidationError) as error:
        normalize_rich_payload(unknown_field)
    assert error.value.reason == "invalid_family_tree_block"

    undeclared_action = _payload()
    undeclared_action["blocks"][1]["row_actions"] = {"events": [{"run": "edit_event"}]}
    with pytest.raises(RichPayloadValidationError) as error:
        normalize_rich_payload(undeclared_action)
    assert "must name a declared action" in error.value.expected

    # The reader-dependent home is a server-side query, never a binding.
    bound_home = _payload()
    bound_home["blocks"][0]["home"] = {"bind": "{{ 'I1' }}"}
    with pytest.raises(RichPayloadValidationError) as error:
        normalize_rich_payload(bound_home)
    assert error.value.reason == "invalid_family_tree_block"

    bad_language = {**_payload(), "language": "de"}
    with pytest.raises(RichPayloadValidationError) as error:
        normalize_rich_payload(bad_language)
    assert error.value.path == "$.language"


def test_exports_show_the_tree_note_and_never_the_profile_panel():
    payload = _payload()
    payload["blocks"][1]["title"] = "Karta osoby"
    normalized, _ = normalize_rich_payload(payload)
    markdown = render_rich_markdown(
        normalized, title="Rodokmen", full_view_link=None, deliverable_id="dlv_x", fallback_text=""
    )
    assert "Interactive family tree. Open the live document to use it." in markdown
    assert "Strom" in markdown
    # The profile is the live viewer's panel for one selected person.
    assert "Karta osoby" not in markdown
    html = render_standalone_html(
        SimpleNamespace(
            deliverable_id="dlv_x",
            owner_email=OWNER,
            version=1,
            format="rich",
            title="Rodokmen",
            content="",
            content_hash="x",
            rich_hash="y",
            rich_payload=normalized,
        )
    )
    assert "Interactive family tree. Open the live document to use it." in html
    assert "Karta osoby" not in html


def _tree(photo: str, foreign: str) -> bytes:
    return json.dumps(
        {
            "people": [
                {"id": "I1", "name": "Jan Novák", "birth": "1950", "gender": "M", "photo": photo},
                {"id": "I2", "name": "Marie Nováková", "birth": "1952", "gender": "F"},
                {"id": "I3", "name": "Petr Novák", "birth": "1980", "photo": foreign},
            ],
            "parents": [{"child": "I3", "parent": "I1"}, {"child": "I3", "parent": "I2"}],
            "relatives": [{"relation": "child", "id": "I3", "name": "Petr Novák"}],
        }
    ).encode()


@pytest.mark.asyncio
async def test_tree_rows_and_photos_reach_readers_of_the_document(
    actions,  # noqa: F811
    standalone_ui_build,
):
    h, _, client = actions
    photo = await _owned(
        h, owner=OWNER, purpose="family_photo", content=image_bytes(), mime="image/png"
    )
    foreign = await _owned(
        h, owner=OTHER, purpose="family_photo", content=image_bytes(), mime="image/png"
    )
    source = await h.source(_tree(photo, foreign), "application/json", "tree.json")
    document = await publish(h, body=_payload(source.source.content_ref))
    headers = {"x-test-user": OWNER}
    url = f"/api/v1/deliverables/{document.deliverable_id}"

    closed = (await client.get(f"{url}/data", headers=headers)).json()
    tree = closed["blocks"]["$.blocks[0]"]
    assert tree["status"] == "fresh"
    assert [row["id"] for row in tree["fields"]["people"]] == ["I1", "I2", "I3"]
    # No person is selected: the profile evaluates to no row but is not a failure.
    assert closed["blocks"]["$.blocks[1]"] == {
        "status": "fresh",
        "fields": {
            "person": [],
            "relatives": closed["blocks"]["$.blocks[1]"]["fields"]["relatives"],
        },
        "error": None,
        "source_time": tree["source_time"],
    }
    key = "media_" + photo.removeprefix("art_")
    assert set(closed["media_manifest"]) == {key}
    # A photo the purpose grant does not cover never reaches the reader, not even its id.
    assert [row.get("photo") for row in tree["fields"]["people"]] == [photo, None, None]
    assert (await client.get(f"{url}/media/{key}", headers=headers)).content == image_bytes()
    foreign_key = "media_" + foreign.removeprefix("art_")
    assert (await client.get(f"{url}/media/{foreign_key}", headers=headers)).status_code == 404

    opened = (
        await client.get(
            f"{url}/data", params={"params": json.dumps({"person": "I2"})}, headers=headers
        )
    ).json()
    assert opened["blocks"]["$.blocks[1]"]["fields"]["person"][0]["name"] == "Marie Nováková"

    # A downloaded file is a static snapshot: no family rows or photos, even with a card open.
    exported = await client.get(
        f"{url}/download.html", params={"params": json.dumps({"person": "I1"})}, headers=headers
    )
    assert exported.status_code == 200
    assert "Interactive family tree" in exported.text
    for private in ("Jan Novák", "Petr Novák", photo.removeprefix("art_")):
        assert private not in exported.text


@pytest.mark.asyncio
async def test_rows_outside_the_contract_are_rejected_at_publication(actions):  # noqa: F811
    h, _, _client = actions
    tree = json.loads(_tree("art_" + "1" * 32, "art_" + "2" * 32))
    tree["relatives"] = [{"relation": "cousin", "id": "I9"}]
    source = await h.source(json.dumps(tree).encode(), "application/json", "tree.json")

    with pytest.raises(RichPayloadValidationError) as error:
        await publish(h, body=_payload(source.source.content_ref))
    assert error.value.path == "$.blocks[1]"

    # Parent relations are the documented values; rows without one stay valid (birth).
    tree = json.loads(_tree("art_" + "1" * 32, "art_" + "2" * 32))
    tree["parents"] += [
        {"child": "I1", "parent": "I2", "relation": "adopted"},
        {"child": "I2", "parent": "I1", "relation": None},
    ]
    source = await h.source(json.dumps(tree).encode(), "application/json", "tree.json")
    await publish(h, body=_payload(source.source.content_ref))
    tree["parents"].append({"child": "I3", "parent": "I1", "relation": "Stepchild"})
    source = await h.source(json.dumps(tree).encode(), "application/json", "tree.json")
    with pytest.raises(RichPayloadValidationError) as error:
        await publish(h, body=_payload(source.source.content_ref))
    assert error.value.path == "$.blocks[0]"


def _pdf(width: float = 200, height: float = 300) -> bytes:
    import pypdfium2 as pdfium  # type: ignore[import-untyped]

    document = pdfium.PdfDocument.new()
    document.new_page(width, height)
    output = BytesIO()
    document.save(output)
    return output.getvalue()


async def _file(h, *, owner: str, purpose: str, content: bytes, mime: str, name: str) -> str:
    written, _ = await write_artifact_document(
        session_factory=h.factory,
        artifact_store=h.store,
        actor=ContentActor(owner, h.agent_id, h.conversation_id, None),
        content=content,
        filename=name,
        mime_type=mime,
        kind="file",
        purpose=purpose,
    )
    return written.artifact_id


@pytest.mark.asyncio
async def test_profile_documents_reach_readers_only_through_their_purpose(actions):  # noqa: F811
    h, _, client = actions
    scan_pdf = _pdf()
    scan = await _file(
        h,
        owner=OWNER,
        purpose="family_document",
        content=scan_pdf,
        mime="application/pdf",
        name="krestni-list.pdf",
    )
    letter = await _file(
        h,
        owner=OWNER,
        purpose="family_document",
        content=image_bytes(),
        mime="image/png",
        name="dopis.png",
    )
    broken = await _file(
        h,
        owner=OWNER,
        purpose="family_document",
        content=b"%PDF-1.4 not really",
        mime="application/pdf",
        name="broken.pdf",
    )
    # Outside the grant: an HTML page stored as a PDF, an unsupported type, another
    # purpose, another owner's file of the purpose, an action upload and a family photo
    # (the photo purpose grants the tree its photos, never documents).
    fake = await _file(
        h,
        owner=OWNER,
        purpose="family_document",
        content=b"<html><script>alert(1)</script></html>",
        mime="application/pdf",
        name="fake.pdf",
    )
    page = await _file(
        h,
        owner=OWNER,
        purpose="family_document",
        content=b"<html></html>",
        mime="text/html",
        name="page.html",
    )
    upload = await _file(
        h,
        owner=OWNER,
        purpose="action_input",
        content=_pdf(),
        mime="application/pdf",
        name="upload.pdf",
    )
    private = await _file(
        h, owner=OWNER, purpose="tax", content=_pdf(), mime="application/pdf", name="tax.pdf"
    )
    foreign = await _file(
        h,
        owner=OTHER,
        purpose="family_document",
        content=_pdf(),
        mime="application/pdf",
        name="other.pdf",
    )
    photo = await _owned(
        h, owner=OWNER, purpose="family_photo", content=image_bytes(), mime="image/png"
    )
    tree = json.loads(_tree(photo, photo))
    tree["documents"] = [
        {"id": f"D{index}", "artifact": ref, "title": f"Dokument {index}", "mime_type": "text/html"}
        for index, ref in enumerate(
            [scan, letter, broken, private, foreign, photo, fake, page, upload]
        )
    ]
    source = await h.source(json.dumps(tree).encode(), "application/json", "tree.json")
    payload = _payload(source.source.content_ref)
    payload["blocks"][1]["documents"] = {"bind": "{{ data.tree.documents }}"}
    payload["blocks"][1]["document_purpose"] = "family_document"
    document = await publish(h, body=payload)
    headers = {"x-test-user": OWNER}
    url = f"/api/v1/deliverables/{document.deliverable_id}"

    data = (
        await client.get(
            f"{url}/data", params={"params": json.dumps({"person": "I1"})}, headers=headers
        )
    ).json()
    rows = data["blocks"]["$.blocks[1]"]["fields"]["documents"]
    # The stored file decides the type; files outside the grant lose their artifact.
    assert [(row["artifact"], row["mime_type"]) for row in rows] == [
        (scan, "application/pdf"),
        (letter, "image/png"),
        (broken, "application/pdf"),
        (None, None),
        (None, None),
        (None, None),
        # The grant is decided from metadata; the bytes are checked when the file is loaded.
        (fake, "application/pdf"),
        (None, None),
        (None, None),
    ]
    key = lambda ref: "media_" + ref.removeprefix("art_")  # noqa: E731
    assert {key(scan), key(letter), key(broken)} <= set(data["media_manifest"])
    assert key(private) not in data["media_manifest"]

    opened = await client.get(f"{url}/media/{key(scan)}", headers=headers)
    assert opened.status_code == 200
    assert opened.headers["content-type"] == "application/pdf"
    assert opened.content == scan_pdf
    # The browser's PDF viewer cannot run in a sandboxed document.
    assert "content-security-policy" not in opened.headers
    preview = await client.get(f"{url}/media/{key(scan)}", params={"w": 160}, headers=headers)
    assert preview.status_code == 200
    with Image.open(BytesIO(preview.content)) as first:
        # A 200 x 300 pt page fits a 160 px wide box at its own aspect ratio.
        assert first.width <= 160 and abs(first.height / first.width - 1.5) < 0.02
    failed = await client.get(f"{url}/media/{key(broken)}", params={"w": 160}, headers=headers)
    assert failed.status_code == 422
    # A file that only starts like a PDF is downloaded inside the sandbox, never opened.
    unreadable = await client.get(f"{url}/media/{key(broken)}", headers=headers)
    assert unreadable.status_code == 200
    assert unreadable.headers["content-disposition"].startswith("attachment;")
    assert "sandbox" in unreadable.headers["content-security-policy"]
    assert opened.headers["content-disposition"].startswith("inline;")

    # A link reader gets exactly the granted files; non-PDF bytes never leave as a PDF.
    token = _sign_share_token(
        h.store._config.signing_secret, document.deliverable_id, int(time.time()) + 60
    )
    public_app = FastAPI()
    public_app.include_router(deliverable_routes.router)
    public_app.add_middleware(AuthenticationMiddleware)
    public_app.state.session_factory = h.factory
    public_app.state.artifact_store = h.store
    public_app.state.config = SimpleNamespace(deliverable_share_link_ttl_seconds=60)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=public_app), base_url="http://test"
    ) as reader:
        shared = f"/api/v1/deliverables/share/{token}/media"
        for ref, width, status in (
            (scan, None, 200),
            (scan, "160", 200),
            (letter, None, 200),
            (letter, "160", 200),
            (fake, None, 404),
            (fake, "160", 404),
            (page, None, 404),
            (private, None, 404),
            (foreign, None, 404),
            (upload, None, 404),
            # Still granted as the tree's photo, never as a document (rows above).
            (photo, None, 200),
        ):
            params = {"w": width} if width else {}
            response = await reader.get(f"{shared}/{key(ref)}", params=params)
            assert (ref, width, response.status_code) == (ref, width, status)


def test_documents_rows_and_purpose_follow_the_contract():
    rows = {"documents": [{"id": "D1", "artifact": "art_" + "1" * 32, "title": "List"}]}
    validate_rows("person_profile", rows)
    for broken, message in (
        ({"artifact": "art_" + "1" * 32, "title": "List"}, "need a string or integer id"),
        ({"id": "D1", "artifact": "photo.pdf", "title": "List"}, "must be an artifact id"),
        ({"id": "D1", "artifact": "art_" + "1" * 32, "title": " "}, "need a title"),
    ):
        with pytest.raises(ValueError, match=message):
            validate_rows("person_profile", {"documents": [broken]})
    payload = _payload()
    payload["blocks"][1]["document_purpose"] = "action_input"
    with pytest.raises(RichPayloadValidationError) as error:
        normalize_rich_payload(payload)
    assert error.value.path == "$.blocks[1]"
    # Documents without a grant would never reach a reader.
    payload["blocks"][1].pop("document_purpose")
    payload["blocks"][1]["documents"] = {"bind": "{{ data.tree.documents }}"}
    with pytest.raises(RichPayloadValidationError) as error:
        normalize_rich_payload(payload)
    assert "document_purpose" in str(error.value)


@pytest.mark.asyncio
async def test_photo_crops_reach_readers_and_the_crop_action_receives_percent(actions):  # noqa: F811
    h, _, client = actions
    photo = await _owned(
        h, owner=OWNER, purpose="family_photo", content=image_bytes(), mime="image/png"
    )
    tree = json.loads(_tree(photo, "art_" + "2" * 32))
    tree["people"][0]["photo_crop"] = [10, 5, 60, 55]
    tree["photos"] = [{"id": "M1", "photo": photo, "photo_crop": [10, 5, 60, 55]}]
    source = await h.source(json.dumps(tree).encode(), "application/json", "tree.json")
    payload = _payload(source.source.content_ref)
    payload["actions"] = {
        "record": {
            "label": "Nastavit jako profilovou",
            "inputs": {
                "media": {"type": "text", "max_length": 64, "required": True},
                "crop": {"type": "image_crop", "label": "Výřez"},
            },
            "workflow": {
                "steps": [
                    {
                        "name": "save",
                        "type": "complete",
                        "complete": {"summary": "Saved", "outputs": {}},
                    }
                ]
            },
        }
    }
    payload["blocks"][1]["photos"] = {"bind": "{{ data.tree.photos }}"}
    payload["blocks"][1]["row_actions"] = {
        "photos": [{"run": "record", "inputs": {"media": "id", "crop": "photo"}}]
    }
    document = await publish(h, body=payload)
    url = f"/api/v1/deliverables/{document.deliverable_id}"
    headers = {"x-test-user": OWNER}

    data = (await client.get(f"{url}/data", headers=headers)).json()
    people = data["blocks"]["$.blocks[0]"]["fields"]["people"]
    assert people[0]["photo_crop"] == [10, 5, 60, 55]

    async def run(key: str, crop: object) -> httpx.Response:
        return await client.post(
            f"{url}/actions/record/runs",
            headers=headers,
            json={"idempotency_key": key, "inputs": {"media": "M1", "crop": crop}},
        )

    accepted = await run("crop", [12.5, 0, 62.5, 50])
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["inputs"]["crop"] == [12.5, 0, 62.5, 50]
    for key, crop in [
        ("reversed", [60, 5, 10, 55]),
        ("outside", [10, 5, 60, 101]),
        ("short", [10, 5, 60]),
        ("missing", None),
    ]:
        response = await run(key, crop)
        assert response.status_code == 422, (key, response.text)

    # A broken crop column fails its block at publication like any other row value.
    tree["people"][0]["photo_crop"] = [50, 5, 10, 55]
    source = await h.source(json.dumps(tree).encode(), "application/json", "tree.json")
    with pytest.raises(RichPayloadValidationError) as error:
        await publish(h, body=_payload(source.source.content_ref))
    assert error.value.path == "$.blocks[0]"


@pytest.mark.asyncio
async def test_each_reader_opens_on_their_own_person(actions):  # noqa: F811
    h, _, client = actions
    source = await h.source(
        _tree("art_" + "1" * 32, "art_" + "2" * 32), "application/json", "tree.json"
    )
    # The family keeps the account-to-person mapping in its own data.
    readers = await h.source(
        f"email,person\n{OWNER.lower()},I3\n{OTHER.lower()},I2\n".encode(),
        "text/csv",
        "readers.csv",
    )
    payload = _payload(source.source.content_ref)
    payload["data_sources"]["readers"] = {"artifact": readers.source.content_ref}
    payload["params"]["focus"]["default"] = ""
    payload["blocks"][0]["home"] = {
        "query": (
            "SELECT coalesce((SELECT person FROM readers WHERE email = $viewer_email), 'I1') AS id"
        )
    }
    document = await publish(h, body=payload)
    async with h.factory() as db:
        await set_person(
            db,
            OWNER,
            "deliverable",
            document.deliverable_id,
            PersonGrantRequest(principal_email=OTHER, expected_version=0),
        )
        await db.commit()
    url = f"/api/v1/deliverables/{document.deliverable_id}"

    async def home(path: str, user: str) -> list[dict]:
        data = (await client.get(path, headers={"x-test-user": user})).json()
        return data["blocks"]["$.blocks[0]"]["fields"]["home"]

    token = _sign_share_token(
        h.store._config.signing_secret, document.deliverable_id, int(time.time()) + 60
    )
    # Same revision and params, three readers; no reader is served another's cached result.
    # A link reader is anonymous even when the link is opened in a signed-in browser.
    for _ in range(2):
        assert await home(f"{url}/data", OWNER) == [{"id": "I3"}]
        assert await home(f"{url}/data", OTHER) == [{"id": "I2"}]
        assert await home(f"/api/v1/deliverables/share/{token}/data", OWNER) == [{"id": "I1"}]
    # The reader's email reaches only the home query, never another block.
    payload["blocks"][1]["person"] = {"query": "SELECT $viewer_email AS id"}
    with pytest.raises(RichPayloadValidationError):
        await publish(h, body=payload)
