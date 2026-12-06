"""Synthetic family tree for genealogy block acceptance: a DuckDB ledger, portraits and a payload.

Everything is generated from a fixed seed: about 1,100 people over eight generations, with
events, notes, sources, portrait photos and scanned documents. No real person or place data
is used.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any

GIVEN_M = [
    "Jan",
    "Josef",
    "Petr",
    "Pavel",
    "Tomáš",
    "Jiří",
    "Karel",
    "František",
    "Václav",
    "Martin",
    "Antonín",
    "Jaroslav",
    "Miroslav",
    "Lukáš",
    "Ondřej",
    "Vojtěch",
    "Adam",
    "Filip",
]
GIVEN_F = [
    "Marie",
    "Anna",
    "Jana",
    "Eva",
    "Hana",
    "Lenka",
    "Kateřina",
    "Lucie",
    "Alena",
    "Věra",
    "Ludmila",
    "Zdeňka",
    "Tereza",
    "Barbora",
    "Klára",
    "Božena",
    "Růžena",
    "Eliška",
]
SURNAMES = [
    ("Novák", "Nováková"),
    ("Svoboda", "Svobodová"),
    ("Dvořák", "Dvořáková"),
    ("Černý", "Černá"),
    ("Procházka", "Procházková"),
    ("Kučera", "Kučerová"),
    ("Veselý", "Veselá"),
    ("Horák", "Horáková"),
    ("Němec", "Němcová"),
    ("Pokorný", "Pokorná"),
    ("Marek", "Marková"),
    ("Pospíšil", "Pospíšilová"),
    ("Hájek", "Hájková"),
    ("Král", "Králová"),
]
PLACES = [
    "Lipová",
    "Horní Ves",
    "Dolní Mlýn",
    "Zelená Hora",
    "Kamenice",
    "Bystřice",
    "Lhota",
    "Nová Ves",
    "Březí",
    "Podhradí",
    "Olšany",
    "Vranov",
]
SOURCES = [
    "Matrika narozených, fara Lipová",
    "Matrika oddaných, fara Kamenice",
    "Matrika zemřelých, fara Bystřice",
    "Sčítání lidu 1921",
    "Rodinná kronika",
]
PHOTO_PURPOSE = "family_photo"
DOCUMENT_PURPOSE = "family_document"
# Gramps child reference types to the tree's parent relations.
GRAMPS_RELATIONS = {
    "Birth": "birth",
    "Adopted": "adopted",
    "Stepchild": "step",
    "Foster": "foster",
    "Sponsored": "unknown",
    "Unknown": "unknown",
}


@dataclass
class Person:
    id: str
    given: str
    surname: str
    gender: str
    birth: int
    death: int | None
    place: str
    parents: list[str] = field(default_factory=list)
    # Further Gramps-style families of this child: (father, mother, frel, mrel).
    other_families: list[tuple[str | None, str | None, str, str]] = field(default_factory=list)


def generate(
    seed: int = 7, generations: int = 8
) -> tuple[list[Person], list[tuple[str, str]], str]:
    """People and partner pairs; returns the id of the reader's person (generation 6)."""
    rng = random.Random(seed)
    people: list[Person] = []
    partners: list[tuple[str, str]] = []
    counter = 0

    def person(
        gender: str, birth: int, surname: tuple[str, str] | None = None, parents=()
    ) -> Person:
        nonlocal counter
        counter += 1
        family = surname or rng.choice(SURNAMES)
        died = birth + rng.randint(48, 92)
        item = Person(
            id=f"P{counter:04d}",
            given=rng.choice(GIVEN_M if gender == "M" else GIVEN_F),
            surname=family[0] if gender == "M" else family[1],
            gender=gender,
            birth=birth,
            death=died if died < 2024 else None,
            place=rng.choice(PLACES),
            parents=list(parents),
        )
        people.append(item)
        return item

    families = [(person("M", 1790), person("F", 1793))]
    partners.append((families[0][0].id, families[0][1].id))
    reader = ""
    for generation in range(1, generations):
        next_families = []
        for father, mother in families:
            family_name = next(pair for pair in SURNAMES if father.surname == pair[0])
            for _ in range(rng.randint(2, 4) if generation < 6 else rng.randint(1, 3)):
                birth = max(father.birth, mother.birth) + rng.randint(22, 38)
                if birth > 2022:
                    continue
                gender = rng.choice("MF")
                child = person(gender, birth, family_name, (father.id, mother.id))
                if generation == 6 and not reader:
                    reader = child.id
                if generation < generations - 1 and rng.random() < 0.82 and birth < 1995:
                    spouse = person("F" if gender == "M" else "M", birth + rng.randint(-4, 4))
                    partners.append((child.id, spouse.id))
                    couple = (child, spouse) if gender == "M" else (spouse, child)
                    next_families.append(couple)
        families = next_families
        if len(people) > 900:
            break
    _family_around(reader, people, partners, person)
    return people, partners, reader


def _family_around(
    reader_id: str, people: list[Person], partners: list[tuple[str, str]], person
) -> None:
    """Shape the reader's close family like the real cases: an adopted parent, a half sibling,
    two partners and a step child."""
    by_id = {item.id: item for item in people}
    reader = by_id[reader_id]
    father, mother = (by_id[parent] for parent in reader.parents)
    born = father if father.parents else mother
    grandfather, grandmother = (by_id[parent] for parent in born.parents)
    family = next(pair for pair in SURNAMES if grandfather.surname in pair)
    # The born parent was adopted by the grandmother's later husband (Gramps frel Adopted).
    adoptive = person("M", grandfather.birth + 3, ("Horák", "Horáková"))
    partners.append((grandmother.id, adoptive.id))
    born.other_families.append((adoptive.id, grandmother.id, "Adopted", "Birth"))
    # The father has a son with another woman: the reader's half brother.
    other = person("F", father.birth + 2, ("Veselý", "Veselá"))
    partners.append((father.id, other.id))
    person("M", max(father.birth, other.birth) + 30, family, (father.id, other.id))
    # Two partners of the reader, a child with each, and the second partner's son (step).
    first = next((b if a == reader.id else a for a, b in partners if reader.id in (a, b)), None)
    if first is None:
        first = person("F" if reader.gender == "M" else "M", reader.birth + 1).id
        partners.append((reader.id, first))
    second = person("F" if reader.gender == "M" else "M", reader.birth + 6, ("Král", "Králová"))
    partners.append((reader.id, second.id))
    pair = (reader.id, second.id) if reader.gender == "M" else (second.id, reader.id)
    person("F", min(reader.birth + 34, 2021), family if reader.gender == "M" else None, pair)
    step = person("M", min(second.birth + 22, 2020), ("Král", "Králová"))
    # One Gramps family of the reader and the second partner; the son is the partner's by birth.
    step.other_families.append(
        (reader.id, second.id, "Stepchild", "Birth")
        if reader.gender == "M"
        else (second.id, reader.id, "Birth", "Stepchild")
    )


def portrait(person: Person, variant: int) -> bytes:
    """A synthetic JPEG portrait: background, shoulders, head and initials, all drawn."""
    from PIL import Image, ImageDraw

    rng = random.Random(f"{person.id}:{variant}")
    old = person.birth < 1900
    background = (rng.randint(120, 200), rng.randint(110, 190), rng.randint(100, 180))
    image = Image.new("RGB", (480, 600), background)
    draw = ImageDraw.Draw(image)
    for y in range(600):
        shade = int(30 * y / 600)
        draw.line([(0, y), (480, y)], fill=tuple(max(0, c - shade) for c in background))
    skin = (rng.randint(200, 235), rng.randint(165, 200), rng.randint(140, 175))
    cloth = (rng.randint(20, 90), rng.randint(20, 90), rng.randint(40, 120))
    hair = (rng.randint(20, 90),) * 3 if not old else (190, 185, 180)
    draw.ellipse([60, 400, 420, 760], fill=cloth)
    draw.ellipse([150, 150, 330, 360], fill=skin)
    if person.gender == "F":
        draw.pieslice([130, 110, 350, 330], 180, 360, fill=hair)
        draw.rectangle([130, 220, 165, 380], fill=hair)
        draw.rectangle([315, 220, 350, 380], fill=hair)
    else:
        draw.pieslice([145, 125, 335, 300], 180, 360, fill=hair)
    draw.ellipse([195, 235, 215, 255], fill=(40, 30, 30))
    draw.ellipse([265, 235, 285, 255], fill=(40, 30, 30))
    draw.arc([210, 280, 270, 320], 20, 160, fill=(120, 60, 60), width=4)
    draw.text(
        (20, 560), f"{person.given[0]}{person.surname[0]} · {person.birth}", fill=(250, 250, 245)
    )
    if old:
        image = image.convert("L").convert("RGB")
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=82)
    return buffer.getvalue()


def document_scan(title: str, person: Person, year: int, *, pdf: bool) -> bytes:
    """A synthetic scan of a register entry or letter: paper, a heading and ruled lines."""
    from PIL import Image, ImageDraw

    rng = random.Random(f"{person.id}:{title}")
    image = Image.new("RGB", (850, 1100), (236, 226, 200))
    draw = ImageDraw.Draw(image)
    draw.rectangle([40, 40, 810, 1060], outline=(120, 100, 70), width=4)
    draw.text((80, 90), title.upper(), fill=(60, 40, 20))
    draw.text((80, 130), f"{person.given} {person.surname}, {year}", fill=(60, 40, 20))
    for line in range(180, 1000, 34):
        draw.line([(80, line), (770, line)], fill=(190, 175, 145), width=1)
        draw.line(
            [(90, line - 8), (90 + rng.randint(200, 660), line - 8)], fill=(70, 60, 90), width=2
        )
    draw.text((80, 1020), "Synteticky vytvořený dokument", fill=(120, 100, 70))
    buffer = BytesIO()
    image.save(buffer, format="PDF" if pdf else "JPEG", **({} if pdf else {"quality": 80}))
    return buffer.getvalue()


def ledger(
    path: Path,
    people: list[Person],
    partners: list[tuple[str, str]],
    photos: dict[str, list[str]],
    readers: dict[str, str],
    documents: dict[str, list[tuple[str, str, str, str]]] | None = None,
) -> None:
    """Write the synthetic ledger: person, parent, partner, event, photo, document, note,
    source and reader. ``documents`` maps a person to (artifact, title, date, kind) rows."""
    import duckdb

    rng = random.Random(11)
    connection = duckdb.connect(str(path))
    connection.execute("""
        CREATE TABLE person (id VARCHAR, given VARCHAR, surname VARCHAR, gender VARCHAR, birth VARCHAR,
          death VARCHAR, birth_date VARCHAR, death_date VARCHAR, birth_place VARCHAR, death_place VARCHAR);
        CREATE TABLE parent (child VARCHAR, parent VARCHAR, relation VARCHAR);
        CREATE TABLE family (id VARCHAR, father VARCHAR, mother VARCHAR);
        CREATE TABLE child_ref (family VARCHAR, child VARCHAR, frel VARCHAR, mrel VARCHAR);
        CREATE TABLE partner (a VARCHAR, b VARCHAR, married VARCHAR, place VARCHAR);
        CREATE TABLE event (id VARCHAR, person VARCHAR, ord INTEGER, label VARCHAR, date VARCHAR,
          sort VARCHAR, place VARCHAR, description VARCHAR);
        CREATE TABLE photo (id VARCHAR, person VARCHAR, ord INTEGER, artifact VARCHAR, caption VARCHAR, date VARCHAR);
        -- Gramps-like main media reference: the person's profile photo and its region in percent.
        CREATE TABLE profile (person VARCHAR, photo VARCHAR, x1 DOUBLE, y1 DOUBLE, x2 DOUBLE, y2 DOUBLE);
        CREATE TABLE document (id VARCHAR, person VARCHAR, artifact VARCHAR, title VARCHAR, date VARCHAR, kind VARCHAR);
        CREATE TABLE note (id VARCHAR, person VARCHAR, title VARCHAR, text VARCHAR);
        CREATE TABLE source (id VARCHAR, person VARCHAR, title VARCHAR, detail VARCHAR, date VARCHAR, confidence VARCHAR);
        CREATE TABLE reader (email VARCHAR, person VARCHAR);
    """)
    connection.executemany(
        "INSERT INTO reader VALUES (?, ?)", [[e.lower(), p] for e, p in readers.items()]
    )
    # One transaction: a commit per row takes minutes for a thousand people.
    connection.execute("BEGIN")
    families: dict[str, tuple[str | None, str | None]] = {}
    genders = {item.id: item.gender for item in people}
    for person in people:
        day, month = rng.randint(1, 28), rng.randint(1, 12)
        death_place = rng.choice(PLACES) if person.death else None
        connection.execute(
            "INSERT INTO person VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                person.id,
                person.given,
                person.surname,
                person.gender,
                str(person.birth),
                str(person.death) if person.death else None,
                f"{day}. {month}. {person.birth}",
                f"{rng.randint(1, 28)}. {rng.randint(1, 12)}. {person.death}"
                if person.death
                else None,
                person.place,
                death_place,
            ],
        )
        birth_family = (
            next((p for p in person.parents if genders[p] == "M"), None),
            next((p for p in person.parents if genders[p] != "M"), None),
            "Birth",
            "Birth",
        )
        for father, mother, frel, mrel in [birth_family, *person.other_families]:
            if father is None and mother is None:
                continue
            family_id = f"F-{father}-{mother}"
            families.setdefault(family_id, (father, mother))
            connection.execute(
                "INSERT INTO child_ref VALUES (?, ?, ?, ?)", [family_id, person.id, frel, mrel]
            )
            for parent, relation in ((father, frel), (mother, mrel)):
                if parent is not None:
                    connection.execute(
                        "INSERT INTO parent VALUES (?, ?, ?)",
                        [person.id, parent, GRAMPS_RELATIONS[relation]],
                    )
        events = [
            (
                "Narození",
                f"{day}. {month}. {person.birth}",
                f"{person.birth}-{month:02d}-{day:02d}",
                person.place,
                "",
            )
        ]
        events.append(
            (
                "Křest",
                f"{min(day + 3, 28)}. {month}. {person.birth}",
                f"{person.birth}-{month:02d}-{min(day + 3, 28):02d}",
                person.place,
                "Kmotři z příbuzenstva",
            )
        )
        if person.birth + 15 < 2024:
            events.append(
                (
                    "Vzdělání",
                    str(person.birth + 15),
                    f"{person.birth + 15}-09-01",
                    rng.choice(PLACES),
                    "Obecná škola",
                )
            )
        if person.birth + 30 < 2024:
            events.append(
                (
                    "Povolání",
                    str(person.birth + 30),
                    f"{person.birth + 30}-01-01",
                    rng.choice(PLACES),
                    rng.choice(
                        ["rolník", "tkadlec", "učitelka", "kovář", "švadlena", "úředník", "mlynář"]
                    ),
                )
            )
        if person.death:
            events.append(
                (
                    "Úmrtí",
                    f"{rng.randint(1, 28)}. {rng.randint(1, 12)}. {person.death}",
                    f"{person.death}-06-01",
                    death_place,
                    "",
                )
            )
            events.append(
                (
                    "Pohřeb",
                    str(person.death),
                    f"{person.death}-06-04",
                    death_place,
                    "Místní hřbitov",
                )
            )
        for index, (label, date, sort, place, description) in enumerate(events):
            connection.execute(
                "INSERT INTO event VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [f"E{person.id}-{index}", person.id, index, label, date, sort, place, description],
            )
        for index, artifact in enumerate(photos.get(person.id, [])):
            connection.execute(
                "INSERT INTO photo VALUES (?, ?, ?, ?, ?, ?)",
                [
                    f"M{person.id}-{index}",
                    person.id,
                    index,
                    artifact,
                    f"{person.given} {person.surname}"
                    + (", portrét" if index == 0 else f", fotografie {index + 1}"),
                    str(min(person.birth + 20 + index * 15, 2023)),
                ],
            )
        if photos.get(person.id):
            # Most portraits are cropped to the face; some keep the whole photo.
            region = [25.0, 16.0, 75.0, 56.0] if rng.random() < 0.8 else [None] * 4
            connection.execute(
                "INSERT INTO profile VALUES (?, ?, ?, ?, ?, ?)",
                [person.id, f"M{person.id}-0", *region],
            )
        for index, (artifact, title, date, kind) in enumerate((documents or {}).get(person.id, [])):
            connection.execute(
                "INSERT INTO document VALUES (?, ?, ?, ?, ?, ?)",
                [f"D{person.id}-{index}", person.id, artifact, title, date, kind],
            )
        if rng.random() < 0.35:
            connection.execute(
                "INSERT INTO note VALUES (?, ?, ?, ?)",
                [
                    f"N{person.id}",
                    person.id,
                    "Z rodinné kroniky",
                    f"{person.given} vyrůstal{'a' if person.gender == 'F' else ''} v obci {person.place}. "
                    "Podle vyprávění pomáhal"
                    + ("a" if person.gender == "F" else "")
                    + " na statku a rád"
                    + ("a" if person.gender == "F" else "")
                    + " zpíval"
                    + ("a" if person.gender == "F" else "")
                    + " v kostelním sboru.\nSynteticky vytvořená poznámka.",
                ],
            )
        for index in range(rng.randint(0, 3)):
            connection.execute(
                "INSERT INTO source VALUES (?, ?, ?, ?, ?, ?)",
                [
                    f"S{person.id}-{index}",
                    person.id,
                    rng.choice(SOURCES),
                    f"fol. {rng.randint(1, 240)}",
                    str(person.birth + index),
                    rng.choice(["vysoká", "střední", "nízká"]),
                ],
            )
    for a, b in partners:
        married = max(
            next(p.birth for p in people if p.id == a), next(p.birth for p in people if p.id == b)
        ) + rng.randint(19, 30)
        connection.execute(
            "INSERT INTO partner VALUES (?, ?, ?, ?)", [a, b, str(married), rng.choice(PLACES)]
        )
    connection.executemany(
        "INSERT INTO family VALUES (?, ?, ?)",
        [[family_id, father, mother] for family_id, (father, mother) in families.items()],
    )
    connection.execute("COMMIT")
    connection.close()


NAME = "concat_ws(' ', given, surname)"
# The profile photo with its crop, else the person's first photo shown whole.
PHOTO = """coalesce(
    (SELECT ph.artifact FROM ledger.profile pr JOIN ledger.photo ph ON ph.id = pr.photo WHERE pr.person = p.id),
    (SELECT artifact FROM ledger.photo ph WHERE ph.person = p.id ORDER BY ord LIMIT 1)) AS photo,
  (SELECT [pr.x1, pr.y1, pr.x2, pr.y2] FROM ledger.profile pr
    WHERE pr.person = p.id AND pr.x1 IS NOT NULL) AS photo_crop"""
PERSON = f"""SELECT id, {NAME} AS name, birth, death, gender, birth_date AS birth_text, birth_place,
  death_date AS death_text, death_place, {PHOTO}
FROM ledger.person p WHERE id = $person"""
RELATIVES = f"""WITH r AS (
  SELECT 'parent' AS relation, parent AS id, 1 AS o, relation AS kind FROM ledger.parent WHERE child = $person
  UNION SELECT 'partner', CASE WHEN a = $person THEN b ELSE a END, 2, 'birth' FROM ledger.partner WHERE $person IN (a, b)
  UNION SELECT 'sibling', s.child, 3, 'birth' FROM ledger.parent me JOIN ledger.parent s ON s.parent = me.parent
    WHERE me.child = $person AND s.child <> $person AND me.relation = 'birth' AND s.relation = 'birth'
  UNION SELECT 'child', child, 4, relation FROM ledger.parent WHERE parent = $person)
SELECT DISTINCT r.relation, p.id, {NAME} AS name, p.birth, p.death, p.gender, r.o,
  CASE r.kind WHEN 'adopted' THEN 'adoptivní' WHEN 'step' THEN 'nevlastní' WHEN 'foster' THEN 'pěstoun' END AS note,
  {PHOTO}
FROM r JOIN ledger.person p ON p.id = r.id ORDER BY r.o, p.birth"""
# Gramps-like families: frel/mrel of each child reference become the tree's parent relation.
PARENTS = """SELECT c.child, f.father AS parent,
  CASE c.frel WHEN 'Adopted' THEN 'adopted' WHEN 'Stepchild' THEN 'step' WHEN 'Foster' THEN 'foster'
    WHEN 'Birth' THEN 'birth' ELSE 'unknown' END AS relation
FROM ledger.child_ref c JOIN ledger.family f ON f.id = c.family WHERE f.father IS NOT NULL
UNION ALL
SELECT c.child, f.mother,
  CASE c.mrel WHEN 'Adopted' THEN 'adopted' WHEN 'Stepchild' THEN 'step' WHEN 'Foster' THEN 'foster'
    WHEN 'Birth' THEN 'birth' ELSE 'unknown' END
FROM ledger.child_ref c JOIN ledger.family f ON f.id = c.family WHERE f.mother IS NOT NULL"""
PEOPLE = f"""SELECT id, {NAME} AS name, birth, death, gender, surname, birth_place AS place, {PHOTO}
FROM ledger.person p ORDER BY id"""
# Each photo of the person, marked when it is the profile photo, with its crop then.
PROFILE_PHOTOS = """SELECT ph.id, ph.person, ph.artifact AS photo, ph.caption,
  coalesce(pr.photo = ph.id, false) AS "primary",
  CASE WHEN pr.photo = ph.id AND pr.x1 IS NOT NULL THEN [pr.x1, pr.y1, pr.x2, pr.y2] END AS photo_crop
FROM ledger.photo ph LEFT JOIN ledger.profile pr ON pr.person = ph.person
WHERE ph.person = $person ORDER BY ph.ord"""


def payload(source: str) -> dict[str, Any]:
    """The genealogy document a family-tree owner would publish over the ledger above."""
    edit_inputs = {
        "person": {"type": "text", "max_length": 32, "label": "Osoba"},
        "given": {"type": "text", "max_length": 120, "label": "Jméno"},
        "surname": {"type": "text", "max_length": 120, "label": "Příjmení"},
        "gender": {"type": "enum", "options": ["M", "F", "U"], "label": "Pohlaví"},
    }
    done = {"steps": [{"name": "saved", "type": "condition", "condition": {"if": "{{ true }}"}}]}
    # The row supplies person and photo; they stay under "More options".
    profile_photo_inputs = {
        "person": {"type": "text", "max_length": 32, "label": "Osoba", "advanced": True},
        "media": {"type": "text", "max_length": 40, "label": "Fotka", "advanced": True},
        "crop": {
            "type": "image_crop",
            "label": "Výřez",
            "description": "Posuňte a přibližte fotku tak, aby v rámečku byl obličej.",
        },
    }
    profile = {
        "type": "person_profile",
        "param": "person",
        "focus_param": "focus",
        "tree_page": "strom",
        "image_purpose": PHOTO_PURPOSE,
        "document_purpose": DOCUMENT_PURPOSE,
        "person": {"query": PERSON},
        "facts": {
            "query": "SELECT 'Pohlaví' AS label, CASE gender WHEN 'M' THEN 'muž' ELSE 'žena' END AS value "
            "FROM ledger.person WHERE id = $person UNION ALL SELECT 'ID', $person"
        },
        "events": {
            "query": "SELECT id, label, date, place, description FROM ledger.event WHERE person = $person ORDER BY sort"
        },
        "relatives": {"query": RELATIVES},
        "photos": {"query": PROFILE_PHOTOS},
        "documents": {
            "query": "SELECT id, artifact, title, date, kind FROM ledger.document "
            "WHERE person = $person ORDER BY date, title"
        },
        "notes": {"query": "SELECT id, title, text FROM ledger.note WHERE person = $person"},
        "sources": {
            "query": "SELECT id, title, detail, date, confidence FROM ledger.source WHERE person = $person"
        },
        "actions": [
            {"run": "edit_person", "label": "Upravit", "icon": "pencil", "inputs": {"person": "id"}}
        ],
        "section_actions": {
            "events": [
                {"run": "add_event", "label": "Přidat", "icon": "plus", "inputs": {"person": "id"}}
            ],
            "photos": [
                {
                    "run": "upload_photo",
                    "label": "Nahrát",
                    "icon": "plus",
                    "inputs": {"person": "id"},
                }
            ],
            "documents": [
                {
                    "run": "upload_document",
                    "label": "Přidat",
                    "icon": "plus",
                    "inputs": {"person": "id"},
                }
            ],
        },
        "row_actions": {
            "photos": [
                {
                    "run": "set_profile_photo",
                    "label": "Nastavit jako profilovou",
                    "icon": "check",
                    "inputs": {"person": "person", "media": "id", "crop": "photo"},
                    "when": {"column": "primary", "equals": False},
                },
                {
                    "run": "edit_profile_crop",
                    "label": "Upravit výřez",
                    "icon": "pencil",
                    "inputs": {"person": "person", "media": "id", "crop": "photo"},
                    "when": {"column": "primary", "equals": True},
                },
            ],
            "events": [
                {
                    "run": "edit_event",
                    "label": "Upravit",
                    "icon": "pencil",
                    "inputs": {"event": "id", "label": "label", "date": "date", "place": "place"},
                }
            ],
            "documents": [
                {
                    "run": "edit_document",
                    "label": "Upravit",
                    "icon": "pencil",
                    "inputs": {"document": "id", "title": "title", "date": "date"},
                }
            ],
        },
    }
    return {
        "type": "report",
        "title": "Rodokmen (syntetický)",
        "language": "cs",
        "timezone": "Europe/Prague",
        "metadata": {"canvas": "wide", "viewer_identity": {"accent": "teal"}},
        "data_sources": {"ledger": {"artifact": source}},
        "params": {
            "focus": {"type": "text", "max_length": 32, "default": "", "transient": True},
            "person": {"type": "text", "max_length": 32, "transient": True},
        },
        "actions": {
            "edit_person": {"label": "Upravit osobu", "inputs": edit_inputs, "workflow": done},
            "add_event": {
                "label": "Přidat událost",
                "inputs": {
                    "person": {"type": "text", "max_length": 32},
                    "label": {"type": "text", "max_length": 80, "label": "Událost"},
                    "date": {"type": "text", "max_length": 40, "label": "Datum"},
                },
                "workflow": done,
            },
            "edit_event": {
                "label": "Upravit událost",
                "inputs": {
                    "event": {"type": "text", "max_length": 40},
                    "label": {"type": "text", "max_length": 80, "label": "Událost"},
                    "date": {"type": "text", "max_length": 40, "label": "Datum"},
                    "place": {"type": "text", "max_length": 120, "label": "Místo"},
                },
                "workflow": done,
            },
            "upload_document": {
                "label": "Přidat dokument",
                "inputs": {
                    "person": {"type": "text", "max_length": 32},
                    "title": {"type": "text", "max_length": 120, "label": "Název"},
                    "file": {
                        "type": "file",
                        "accept": ["application/pdf", "image/*"],
                        "max_files": 1,
                    },
                },
                "workflow": done,
            },
            "edit_document": {
                "label": "Upravit dokument",
                "inputs": {
                    "document": {"type": "text", "max_length": 40},
                    "title": {"type": "text", "max_length": 120, "label": "Název"},
                    "date": {"type": "text", "max_length": 40, "label": "Datum"},
                },
                "workflow": done,
            },
            "set_profile_photo": {
                "label": "Nastavit jako profilovou",
                "inputs": profile_photo_inputs,
                "workflow": done,
            },
            "edit_profile_crop": {
                "label": "Upravit výřez",
                "inputs": profile_photo_inputs,
                "workflow": done,
            },
            "upload_photo": {
                "label": "Nahrát fotku",
                "inputs": {
                    "person": {"type": "text", "max_length": 32},
                    "photo": {
                        "type": "file",
                        "accept": ["image/jpeg", "image/png", "image/webp", "image/gif"],
                        "max_files": 1,
                    },
                },
                "workflow": done,
            },
        },
        "pages": [
            {
                "id": "strom",
                "title": "Strom",
                "icon": "tree",
                "blocks": [
                    {
                        "type": "family_tree",
                        "title": "Rodokmen",
                        "fill": True,
                        "image_purpose": PHOTO_PURPOSE,
                        "people": {"query": PEOPLE},
                        "parents": {"query": PARENTS},
                        "partners": {"query": "SELECT a, b FROM ledger.partner"},
                        # The reader's own person from the ledger, else the family's founder.
                        "home": {
                            "query": "SELECT coalesce((SELECT person FROM ledger.reader "
                            "WHERE email = $viewer_email), 'P0001') AS id"
                        },
                        "focus_param": "focus",
                        "open_param": "person",
                        "ancestors": 3,
                        "descendants": 2,
                    },
                    profile,
                ],
            },
            {
                "id": "lide",
                "title": "Lidé",
                "icon": "people",
                "blocks": [
                    {
                        "type": "person_grid",
                        "title": "Všichni lidé",
                        "image_purpose": PHOTO_PURPOSE,
                        "people": {"query": PEOPLE},
                        "open_param": "person",
                    },
                    profile,
                ],
            },
            {
                "id": "fotky",
                "title": "Fotky",
                "icon": "image",
                "blocks": [
                    {
                        "type": "photo_grid",
                        "title": "Rodinné fotky",
                        "image_purpose": PHOTO_PURPOSE,
                        "photos": {
                            "query": f"SELECT ph.artifact AS photo, ph.caption, ph.date, ph.person, {NAME} AS person_name "
                            "FROM ledger.photo ph JOIN ledger.person p ON p.id = ph.person ORDER BY ph.date"
                        },
                        "open_param": "person",
                    },
                    profile,
                ],
            },
            {
                "id": "rodiny",
                "title": "Rodiny",
                "icon": "people",
                "blocks": [
                    {
                        "type": "data_table",
                        "title": "Manželské páry",
                        "row_key": "k",
                        "columns": [
                            {
                                "key": "husband",
                                "label": "Manžel",
                                "link": {"param": "person", "value": "a"},
                            },
                            {
                                "key": "wife",
                                "label": "Manželka",
                                "link": {"param": "person", "value": "b"},
                            },
                            {"key": "married", "label": "Sňatek"},
                            {"key": "place", "label": "Místo"},
                            {"key": "children", "label": "Děti"},
                        ],
                        "rows": {
                            "query": "SELECT x.a || '-' || x.b AS k, x.a, x.b, concat_ws(' ', pa.given, pa.surname) AS husband, "
                            "concat_ws(' ', pb.given, pb.surname) AS wife, x.married, x.place, "
                            "(SELECT count(DISTINCT c.child) FROM ledger.parent c JOIN ledger.parent d ON d.child = c.child "
                            "WHERE c.parent = x.a AND d.parent = x.b) AS children "
                            "FROM ledger.partner x JOIN ledger.person pa ON pa.id = x.a JOIN ledger.person pb ON pb.id = x.b "
                            "ORDER BY x.married"
                        },
                    },
                    profile,
                ],
            },
            {
                "id": "mista",
                "title": "Místa",
                "icon": "place",
                "blocks": [
                    {
                        "type": "data_table",
                        "title": "Místa narození",
                        "row_key": "place",
                        "columns": [
                            {"key": "place", "label": "Místo"},
                            {"key": "people", "label": "Narozených"},
                            {"key": "first", "label": "Poprvé"},
                            {"key": "last", "label": "Naposledy"},
                        ],
                        "rows": {
                            "query": "SELECT birth_place AS place, count(*) AS people, min(birth) AS first, max(birth) AS last "
                            "FROM ledger.person GROUP BY birth_place ORDER BY people DESC"
                        },
                    },
                    {
                        "type": "data_table",
                        "title": "Lidé podle místa",
                        "row_key": "id",
                        "columns": [
                            {
                                "key": "name",
                                "label": "Jméno",
                                "link": {"param": "person", "value": "id"},
                            },
                            {"key": "birth", "label": "Narození"},
                            {"key": "place", "label": "Místo"},
                        ],
                        "rows": {
                            "query": f"SELECT id, {NAME} AS name, birth, birth_place AS place FROM ledger.person ORDER BY place, birth"
                        },
                    },
                    profile,
                ],
            },
        ],
    }
