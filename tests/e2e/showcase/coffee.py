"""Deterministic synthetic Coffee Lab data and the living Rich definition.

Used by the canonical local showcase seed and its Playwright captures.
No coffee automation, shop, schedule or real purchase data is involved.
"""

from __future__ import annotations

import csv
import json
import math
import random
import sqlite3
from datetime import date, timedelta
from io import StringIO
from pathlib import Path
from typing import Any

import duckdb
from PIL import Image, ImageDraw, ImageFont

ANCHOR = date(2026, 11, 15)
SEED = 73021
TITLE = "Lumen Coffee Lab showcase"
CATALOG = (
    ("Ethiopia", "Washed", "Atlas Roastery", "Yirgacheffe", "bergamot · jasmine"),
    ("Colombia", "Natural", "Forge Coffee", "Huila", "cherry · cacao"),
    ("Kenya", "Washed", "Iris Roasters", "Kirinyaga", "blackcurrant · citrus"),
    ("Brazil", "Honey", "Vela Coffee", "Cerrado", "hazelnut · caramel"),
)


def synthetic_data() -> dict[str, Any]:
    """Generate 18 calendar months with a price trend and explained anomalies."""
    rng = random.Random(SEED)
    start = date(2025, 5, 15)
    purchases, brews, ratings = [], [], []
    day = start
    while day <= ANCHOR:
        index = (day - start).days
        seasonal = 1 + 0.15 * math.cos(2 * math.pi * day.timetuple().tm_yday / 365)
        grams = round((82 if day.weekday() < 5 else 46) * seasonal + rng.uniform(-9, 9))
        note = ""
        if day == date(2026, 8, 18):
            grams, note = (
                390,
                "Storefront launch tasting: Atlas, Forge, Iris and Vela hosted the crew.",
            )
        if date(2026, 7, 5) <= day <= date(2026, 7, 15):
            grams, note = 0, "Summer studio closure."
        brews.append(
            {
                "day": day.isoformat(),
                "at": day.isoformat() + "T06:00:00+00:00",
                "grams": grams,
                "cups": round(grams / 18),
                "note": note,
            }
        )
        if index % 9 == 0:
            origin, process, roaster, region, tasting = CATALOG[rng.randrange(len(CATALOG))]
            purchase_id = f"bag-{len(purchases) + 1:03d}"
            weight = rng.choice([500, 750, 1000])
            per_kg = 36 + index * 0.023 + rng.uniform(-3, 5)
            note = ""
            if day == date(2026, 3, 17):
                per_kg, weight, note = (
                    112,
                    250,
                    "Iris's competition-lot tasting; a small, unusually expensive bag.",
                )
            purchases.append(
                {
                    "id": purchase_id,
                    "purchased_at": day.isoformat(),
                    "origin": origin,
                    "process": process,
                    "roaster": roaster,
                    "coffee": f"{origin} · {region}",
                    "grams": weight,
                    "price": round(per_kg * weight / 1000, 2),
                    "roast_date": (day - timedelta(days=6)).isoformat(),
                    "tasting": tasting,
                    "photo_artifact": None,
                    "bought_it_myself": True,
                    "note": note,
                }
            )
            if rng.random() < 0.78:
                ratings.append({"purchase": purchase_id, "stars": rng.choice([3, 4, 4, 4, 5])})
        day += timedelta(days=1)
    state = {
        "baseline": {"grams": 840, "as_of": "2026-11-12T00:00:00+00:00"},
        "settings": {"consumption_g_day": 76, "reorder_days": 7, "reorder_below_g": 7 * 76},
        "demo": {"as_of": ANCHOR.isoformat(), "seed": SEED},
        "added_purchases": [],
        "logged_brews": [],
    }
    return {
        "state": state,
        "purchases": purchases,
        "brews": brews,
        "ratings": ratings,
        "benchmarks": [{"grams_per_day": 76}],
        "roasters": [
            {"name": row[2], "curator": curator}
            for row, curator in zip(CATALOG, ("Atlas", "Forge", "Iris", "Vela"), strict=True)
        ],
    }


# The app icon: a flat cup on a warm tile, readable from 16 px favicons to Library cards.
ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
  <title>Lumen Coffee Lab</title>
  <rect width="64" height="64" rx="14" fill="#3b2a20"/>
  <path d="M24 10c-3 4 3 6 0 10M32 10c-3 4 3 6 0 10M40 10c-3 4 3 6 0 10" fill="none"
    stroke="#e8d6bd" stroke-width="3" stroke-linecap="round" opacity=".7"/>
  <path d="M14 26h34v12a13 13 0 0 1-13 13h-8a13 13 0 0 1-13-13z" fill="#f3e7d3"/>
  <path d="M48 30h3a6 6 0 0 1 0 12h-4" fill="none" stroke="#f3e7d3" stroke-width="4"/>
  <ellipse cx="31" cy="28" rx="15" ry="3" fill="#b07a4f"/>
  <rect x="10" y="53" width="42" height="3" rx="1.5" fill="#b07a4f"/>
</svg>
"""


def encode_csv(rows: list[dict[str, Any]]) -> str:
    output = StringIO()
    writer = csv.DictWriter(output, fieldnames=list(rows[0]), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return output.getvalue()


def write_fixture(directory: Path, photos: list[str] | None = None) -> dict[str, Any]:
    """Write portable sources and four fictional, readable coffee labels."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "icon.svg").write_text(ICON_SVG)
    data = synthetic_data()
    if photos:
        for row, photo in zip(CATALOG, photos, strict=True):
            purchase = next(
                item for item in reversed(data["purchases"]) if item["origin"] == row[0]
            )
            purchase["photo_artifact"] = photo
    for name in ("state", "ratings"):
        (directory / f"{name}.json").write_text(json.dumps(data[name], indent=2) + "\n")
    (directory / "brews.csv").write_text(encode_csv(data["brews"]))
    with duckdb.connect() as connection:
        connection.execute(
            "CREATE TABLE purchases AS SELECT * REPLACE (CAST(photo_artifact AS VARCHAR) AS photo_artifact) FROM read_json_auto(?)",
            [str(_purchase_json(directory, data["purchases"]))],
        )
        connection.execute(
            "COPY purchases TO ? (FORMAT PARQUET, COMPRESSION ZSTD)",
            [str(directory / "purchases.parquet")],
        )
    with duckdb.connect(str(directory / "benchmarks.duckdb")) as connection:
        connection.execute("CREATE OR REPLACE TABLE recipe AS SELECT 76 AS grams_per_day")
    with sqlite3.connect(directory / "roasters.sqlite") as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS roasters (name TEXT PRIMARY KEY, curator TEXT)"
        )
        connection.executemany(
            "INSERT OR REPLACE INTO roasters VALUES (?, ?)",
            [(row["name"], row["curator"]) for row in data["roasters"]],
        )
    for index, (origin, process, roaster, region, tasting) in enumerate(CATALOG):
        purchase = next(item for item in reversed(data["purchases"]) if item["origin"] == origin)
        image = Image.new("RGB", (720, 920), ("#eee7d8", "#e5d9c6", "#ece8df", "#dce1d5")[index])
        draw = ImageDraw.Draw(image)
        font = ImageFont.truetype("DejaVuSans.ttf", 30)
        title = ImageFont.truetype("DejaVuSans-Bold.ttf", 44)
        draw.rectangle((42, 42, 678, 878), outline="#493e32", width=3)
        draw.text((74, 85), "LUMEN / COFFEE LAB", fill="#493e32", font=font)
        draw.text((74, 190), roaster.replace(" ", "\n", 1), fill="#493e32", font=title, spacing=15)
        draw.text(
            (74, 390), f"{origin}\n{region}\n{process}", fill="#493e32", font=font, spacing=20
        )
        draw.text((74, 610), tasting.replace(" · ", "\n"), fill="#493e32", font=font, spacing=15)
        draw.text(
            (74, 745),
            f"{purchase['grams']} g / Roast {purchase['roast_date']}",
            fill="#493e32",
            font=font,
        )
        draw.text(
            (74, 815),
            "FICTIONAL LABEL / SEEDED DEMO",
            fill="#493e32",
            font=ImageFont.truetype("DejaVuSans.ttf", 19),
        )
        image.save(directory / f"label-{index + 1}.png")
    return data


def _purchase_json(directory: Path, rows: list[dict[str, Any]]) -> Path:
    path = directory / "purchases.json"
    path.write_text(json.dumps(rows))
    return path


def tool_step(
    name: str, tool: str, args: dict[str, Any], *, writes: bool = False
) -> dict[str, Any]:
    return {
        "name": name,
        "description": f"Coffee Lab synthetic data: {name}.",
        "type": "tool_call",
        "tool_call": {
            "tool": tool,
            "args": args,
            "allow_side_effects": writes,
        },
    }


# The custom block exemplar: a brew-ratio planner no built-in block provides. It
# reads live stock and history, filters the ledger by process through the
# declared `process` param, and logs a brew through the declared action.
BREW_PLANNER = """<style>
  * { box-sizing: border-box; }
  body { padding: 2px; }
  .planner { display: grid; gap: 16px; grid-template-columns: minmax(0, 1.15fr) minmax(0, 1fr); }
  @media (max-width: 680px) { .planner { grid-template-columns: minmax(0, 1fr); } }
  .panel { display: grid; gap: 14px; align-content: start; min-width: 0; padding: 18px;
    border: 1px solid var(--cognis-line); border-radius: var(--cognis-radius);
    background: var(--cognis-surface-raised); }
  .eyebrow { margin: 0; font-size: .75rem; letter-spacing: .08em; text-transform: uppercase;
    color: var(--cognis-muted); }
  h2 { margin: 2px 0 0; font-size: 1.125rem; font-weight: 600; }
  label { display: grid; gap: 8px; font-size: .875rem; color: var(--cognis-text-secondary); }
  .row { display: flex; justify-content: space-between; gap: 8px; }
  output { color: var(--cognis-text); font-weight: 600; font-variant-numeric: tabular-nums; }
  input[type=range] { width: 100%; min-height: 32px; accent-color: var(--cognis-accent); }
  .choices { display: flex; flex-wrap: wrap; gap: 8px; }
  button { min-height: 40px; padding: 8px 14px; border: 1px solid var(--cognis-line);
    border-radius: 999px; background: transparent; color: var(--cognis-text); font: inherit;
    font-size: .875rem; cursor: pointer; }
  button[aria-pressed=true] { border-color: var(--cognis-accent); background: var(--cognis-accent);
    color: var(--cognis-surface); font-weight: 600; }
  button:focus-visible { outline: 2px solid var(--cognis-accent); outline-offset: 2px; }
  button:disabled { opacity: .55; cursor: default; }
  .figures { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; margin: 0; }
  .figures div { display: grid; gap: 2px; min-width: 0; }
  .figures dt { order: 2; font-size: .75rem; color: var(--cognis-muted); }
  .figures dd { margin: 0; font-size: 1.5rem; font-weight: 600; font-variant-numeric: tabular-nums;
    overflow-wrap: anywhere; }
  .log { justify-self: start; border-color: transparent; background: var(--cognis-accent);
    color: var(--cognis-surface); font-weight: 600; }
  .status { min-height: 1.25rem; margin: 0; font-size: .875rem; color: var(--cognis-text-secondary); }
  .chart { position: relative; height: 170px; }
</style>
<div class="planner">
  <section class="panel" aria-labelledby="plan-title">
    <div><p class="eyebrow">Brew ratio</p><h2 id="plan-title">Plan the next cup</h2></div>
    <label for="dose"><span class="row">Dose <output id="dose-out" for="dose"></output></span>
      <input id="dose" type="range" min="12" max="30" step="0.5" value="18"></label>
    <div class="choices" role="group" aria-label="Ratio" id="ratios"></div>
    <dl class="figures">
      <div><dt>Water · ml</dt><dd id="water">—</dd></div>
      <div><dt>Brews left</dt><dd id="left">—</dd></div>
      <div><dt>Stock · g</dt><dd id="stock">—</dd></div>
    </dl>
    <button class="log" id="log" type="button">Log this brew</button>
    <p class="status" id="status" role="status"></p>
  </section>
  <section class="panel" aria-labelledby="beans-title">
    <div><p class="eyebrow">Beans</p><h2 id="beans-title">Filter the ledger by process</h2></div>
    <div class="choices" role="group" aria-label="Process" id="processes"></div>
    <p class="eyebrow">Last 14 studio days · grams</p>
    <div class="chart"><canvas id="history" role="img" aria-label="Grams brewed per day"></canvas></div>
  </section>
</div>
<script>
  const $ = id => document.getElementById(id);
  const ratios = [15, 16, 17];
  let ratio = 16, stock = null, process = 'All', chart = null, busy = false;
  const format = value => new Intl.NumberFormat('en', { maximumFractionDigits: 0 }).format(value);
  function choices(target, values, current, label, pick) {
    target.replaceChildren(...values.map(value => {
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = label(value);
      button.setAttribute('aria-pressed', String(value === current));
      button.addEventListener('click', () => pick(value));
      return button;
    }));
  }
  function plan() {
    const dose = Number($('dose').value);
    $('dose-out').textContent = dose + ' g';
    $('water').textContent = format(dose * ratio);
    $('left').textContent = stock === null ? '—' : format(Math.max(0, Math.floor(stock / dose)));
    $('stock').textContent = stock === null ? '—' : format(stock);
    $('log').disabled = busy || !cognis.canAct;
    choices($('ratios'), ratios, ratio, value => '1:' + value, value => { ratio = value; plan(); });
  }
  function draw(days) {
    const theme = cognis.theme.tokens;
    const rows = [...days].reverse();
    const data = { labels: rows.map(row => row.day.slice(5)),
      datasets: [{ data: rows.map(row => row.grams), backgroundColor: theme['--cognis-series-1'],
        borderRadius: 4, maxBarThickness: 18 }] };
    if (chart) { chart.data = data; chart.update(); return; }
    chart = new Chart($('history'), { type: 'bar', data, options: {
      responsive: true, maintainAspectRatio: false, animation: false,
      plugins: { legend: { display: false } },
      scales: {
        x: { ticks: { color: theme['--cognis-muted'], maxRotation: 0, autoSkip: true }, grid: { display: false } },
        y: { ticks: { color: theme['--cognis-muted'] }, grid: { color: theme['--cognis-line'] } },
      } } });
  }
  function processes(rows) {
    const bags = Object.fromEntries(rows.map(row => [row.process, row.bags]));
    const all = Object.values(bags).reduce((sum, value) => sum + value, 0);
    choices($('processes'), ['All', ...Object.keys(bags)], process,
      name => name + ' · ' + (name === 'All' ? all : bags[name]),
      name => cognis.setParam('process', name).catch(error => { $('status').textContent = error.message; }));
  }
  cognis.on('data', data => {
    stock = typeof data.stock === 'number' ? data.stock : null;
    processes(data.processes || []);
    draw(data.days || []);
    plan();
  });
  cognis.on('params', params => {
    process = params.process;
    processes(cognis.data.processes || []);
  });
  cognis.on('status', plan);
  cognis.on('theme', () => { if (chart) { chart.destroy(); chart = null; } draw(cognis.data.days || []); });
  cognis.on('action', run => {
    $('status').textContent = run.status === 'completed' ? 'Logged. Stock updates with the ledger.'
      : run.status === 'failed' ? 'Could not log the brew: ' + run.error : 'Logging…';
  });
  $('dose').addEventListener('input', plan);
  $('log').addEventListener('click', async () => {
    busy = true; plan();
    $('status').textContent = 'Starting…';
    try {
      const run = await cognis.runAction('log_brew', { grams: Number($('dose').value) });
      if (run.status !== 'completed') $('status').textContent = 'Logging…';
    } catch (error) {
      $('status').textContent = error.message;
    } finally {
      busy = false; plan();
    }
  });
  plan();
</script>
"""

FIELD_HINTS = {
    "roaster": "Roastery brand name, the large title on the label, not a small header line.",
    "weight_g": "Net bag weight in grams.",
    "roast_date": "Roast date as YYYY-MM-DD.",
}


def actions() -> dict[str, Any]:
    """Keep all mutations in ordinary workflow steps with frozen-source CAS."""
    fields = ("roaster", "origin", "region", "process", "weight_g", "roast_date", "tasting_notes")
    schema = {
        "type": "object",
        "properties": {
            field: {
                "type": "object",
                "properties": {
                    "value": {
                        "type": ["number", "null"] if field == "weight_g" else ["string", "null"],
                        **({"minimum": 0, "maximum": 10000} if field == "weight_g" else {}),
                    },
                    "confidence": {"type": ["number", "null"], "minimum": 0, "maximum": 1},
                },
                "required": ["value", "confidence"],
                **({"description": FIELD_HINTS[field]} if field in FIELD_HINTS else {}),
            }
            for field in fields
        },
        "required": list(fields),
    }
    analysis = tool_step(
        "read_label",
        "artifact_read",
        {
            "artifact_id": "{{ inputs.label[0].artifact_id }}",
            "prompt": (
                "Read the coffee bag label. The roaster is the brand printed as the large title; "
                "ignore small publisher or shop lines. Return null for fields that are unclear."
            ),
            "output_schema": schema,
        },
    )
    review = " or ".join(
        f"steps.read_label.outputs.data.{field}.value is none or "
        f"steps.read_label.outputs.data.{field}.confidence is none or "
        f"steps.read_label.outputs.data.{field}.confidence < 0.7"
        for field in fields
    )
    record = tool_step(
        "record_bag",
        "artifact_write",
        {
            "supersedes": "{{ sources.state }}",
            "patch": [
                {
                    "op": "add",
                    "path": "/added_purchases/-",
                    "value": {
                        "id": "bag-{{ inputs.label[0].artifact_id[4:12] }}",
                        "purchased_at": "{{ now('Europe/Prague')[:10] }}",
                        "roaster": "{{ steps.read_label.outputs.data.roaster.value }}",
                        "origin": "{{ steps.read_label.outputs.data.origin.value }}",
                        "region": "{{ steps.read_label.outputs.data.region.value }}",
                        "process": "{{ steps.read_label.outputs.data.process.value }}",
                        "grams": "{{ steps.read_label.outputs.data.weight_g.value }}",
                        "roast_date": "{{ steps.read_label.outputs.data.roast_date.value }}",
                        "tasting": "{{ steps.read_label.outputs.data.tasting_notes.value }}",
                        "photo_artifact": "{{ inputs.label[0].artifact_id }}",
                        "bought_it_myself": "{{ inputs.source == 'Bought it myself' }}",
                        "needs_review": "{{ " + review + " }}",
                        "analysis": "{{ steps.read_label.outputs.data }}",
                    },
                },
                {
                    "op": "replace",
                    "path": "/baseline/grams",
                    "value": "{{ steps.read_state.outputs.content.baseline.grams + (steps.read_label.outputs.data.weight_g.value or 0) }}",
                },
            ],
        },
        writes=True,
    )
    record["tool_call"]["summary"] = "; ".join(
        f"{field}={{{{ steps.read_label.outputs.data.{field}.value }}}}"
        f"{{% if steps.read_label.outputs.data.{field}.value is none or "
        f"(steps.read_label.outputs.data.{field}.confidence or 0) < 0.7 %}} [review]{{% endif %}}"
        for field in fields
    )
    return {
        "add_bag": {
            "label": "Add a bag",
            "description": "Read a label and record a bag for review.",
            "inputs": {
                "label": {
                    "type": "file",
                    "accept": ["image/*"],
                    "max_bytes": 6 * 1024 * 1024,
                    "max_files": 1,
                },
                "source": {
                    "type": "enum",
                    "options": ["Bought it myself", "Rohlík order"],
                    "default": "Bought it myself",
                },
            },
            "workflow": {
                "steps": [
                    analysis,
                    tool_step(
                        "read_state", "artifact_get_content", {"artifact_id": "{{ sources.state }}"}
                    ),
                    record,
                ]
            },
        },
        "calibrate": {
            "label": "Calibrate stock",
            "confirm": True,
            "description": "Weigh the beans, then set a new baseline.",
            "inputs": {
                "grams": {"type": "number", "min": 0, "max": 10000, "default": 840},
                "as_of": {"type": "datetime", "default": "now"},
            },
            "workflow": {
                "steps": [
                    tool_step(
                        "calibrate",
                        "artifact_write",
                        {
                            "supersedes": "{{ sources.state }}",
                            "patch": [
                                {
                                    "op": "replace",
                                    "path": "/baseline/grams",
                                    "value": "{{ inputs.grams }}",
                                },
                                {
                                    "op": "replace",
                                    "path": "/baseline/as_of",
                                    "value": "{{ convert_timezone(inputs.as_of, 'UTC', 'UTC') }}",
                                },
                            ],
                        },
                        writes=True,
                    )
                ]
            },
        },
        "rate": {
            "label": "Rate purchase",
            "inputs": {
                "purchase": {
                    "type": "enum",
                    "options": {
                        "bind": "{{ (data.purchases + data.state.added_purchases) | map(attribute='id') | list }}"
                    },
                },
                "stars": {"type": "number", "min": 1, "max": 5, "default": 4, "display": "stars"},
            },
            # One append; the latest rating per purchase is the last one in the array.
            "workflow": {
                "steps": [
                    tool_step(
                        "rate",
                        "artifact_write",
                        {
                            "supersedes": "{{ sources.ratings }}",
                            "patch": [
                                {
                                    "op": "add",
                                    "path": "/-",
                                    "value": {
                                        "purchase": "{{ inputs.purchase }}",
                                        "stars": "{{ inputs.stars }}",
                                    },
                                }
                            ],
                        },
                        writes=True,
                    ),
                ]
            },
        },
        "simulate": {
            "label": "Simulate a day",
            "description": "Log another 76 g on the current synthetic studio day.",
            "workflow": {
                "steps": [
                    tool_step(
                        "clock", "artifact_get_content", {"artifact_id": "{{ sources.state }}"}
                    ),
                    tool_step(
                        "read", "artifact_get_content", {"artifact_id": "{{ sources.brews }}"}
                    ),
                    tool_step(
                        "log",
                        "artifact_write",
                        {
                            "supersedes": "{{ sources.brews }}",
                            "content": "{{ steps.read.outputs.content + steps.clock.outputs.content.demo.as_of + ',' + steps.clock.outputs.content.demo.as_of + 'T12:00:00+00:00,76,4,Simulated studio day\\n' }}",
                        },
                        writes=True,
                    ),
                ]
            },
        },
        "log_brew": {
            "label": "Log a brew",
            "description": "Append one brew with the planner's dose to the synthetic brew ledger.",
            "inputs": {"grams": {"type": "number", "min": 5, "max": 60, "default": 18}},
            # One patch and no read: the newest brew goes first and takes the studio day,
            # so the ledger can grow without the action reading it back.
            "workflow": {
                "steps": [
                    tool_step(
                        "log",
                        "artifact_write",
                        {
                            "supersedes": "{{ sources.state }}",
                            "patch": [
                                {
                                    "op": "add",
                                    "path": "/logged_brews/0",
                                    "value": {
                                        "grams": "{{ inputs.grams }}",
                                        "note": "Logged from the brew planner",
                                    },
                                },
                                {
                                    "op": "copy",
                                    "from": "/demo/as_of",
                                    "path": "/logged_brews/0/day",
                                },
                            ],
                        },
                        writes=True,
                    ),
                ]
            },
        },
        "reorder": {
            "label": "Draft a reorder",
            "confirm": True,
            "description": "Create a synthetic order draft. Nothing is sent to a shop.",
            "workflow": {
                "steps": [
                    tool_step(
                        "draft_order",
                        "artifact_write",
                        {
                            "filename": "lumen-synthetic-order.md",
                            "mime_type": "text/markdown",
                            "content": "# Synthetic order draft\n\nStatus: draft.\n\n- Roaster: Atlas Roastery\n- Coffee: Ethiopia · Yirgacheffe\n- Weight: 1,000 g\n- Estimate: EUR 48\n\nNothing has been submitted to a shop.\n",
                        },
                        writes=True,
                    ),
                    tool_step(
                        "review_note",
                        "artifact_write",
                        {
                            "supersedes": "{{ steps.draft_order.outputs.artifact_id }}",
                            "patch": "*** Begin Patch\n*** Update File: lumen-synthetic-order.md\n@@\n-Status: draft.\n+Status: draft — awaiting human review, never submitted.\n*** End Patch\n",
                        },
                        writes=True,
                    ),
                ]
            },
        },
        "explain": {
            "label": "Explain this spike",
            "description": "Ask the studio agent why August 18 and the March competition lot stand out. It reads the sources and changes nothing.",
            "chat": "Explain the synthetic August 18 consumption spike and March competition-lot price spike in Lumen Coffee Lab. Read the dashboard sources; do not change any data or place an order.",
        },
    }


def payload(refs: dict[str, str]) -> dict[str, Any]:
    """Compose one app-shaped dashboard using native Rich semantics."""
    ledger = """WITH all_purchases AS (
      SELECT *, false AS needs_review FROM purchases
      UNION ALL BY NAME
      SELECT j.value->>'id' AS id,
        try_cast(j.value->>'purchased_at' AS DATE) AS purchased_at,
        j.value->>'origin' AS origin, j.value->>'process' AS process,
        j.value->>'roaster' AS roaster,
        concat_ws(' · ', j.value->>'origin', j.value->>'region') AS coffee,
        try_cast(j.value->>'grams' AS DOUBLE) AS grams,
        NULL::DOUBLE AS price, try_cast(j.value->>'roast_date' AS DATE) AS roast_date,
        j.value->>'tasting' AS tasting, j.value->>'photo_artifact' AS photo_artifact,
        try_cast(j.value->>'bought_it_myself' AS BOOLEAN) AS bought_it_myself,
        try_cast(j.value->>'needs_review' AS BOOLEAN) AS needs_review
      FROM state, json_each(to_json(state.added_purchases)) AS j
    ), latest AS (
      SELECT purchase, stars FROM ratings
      QUALIFY row_number() OVER (PARTITION BY purchase ORDER BY rowid DESC) = 1
    ), selected AS (
      SELECT p.*, r.stars, c.curator FROM all_purchases p
      LEFT JOIN latest r ON p.id=r.purchase
      LEFT JOIN roasters.roasters c ON p.roaster=c.name
    """
    process_filter = "      AND ($process='All' OR process=$process)\n"
    filters = (
        """WHERE purchased_at::DATE >= $period[1]::DATE AND purchased_at::DATE < $period[2]::DATE
      AND (len($origin)=0 OR origin IN (SELECT unnest($origin)))
"""
        + process_filter
        + """      AND (NOT $rated OR r.stars IS NOT NULL)
      AND contains(lower(roaster),lower($roaster))
    """
    )
    stock = "(data.state.baseline.grams - (data.brews | selectattr('at', 'gt', data.state.baseline.as_of) | sum(attribute='grams')) - (data.state.logged_brews | sum(attribute='grams')))"
    # The seeded ledger plus the brews logged from the planner.
    brew_rows = """(SELECT day::VARCHAR AS day, grams::DOUBLE AS grams FROM brews
      UNION ALL
      SELECT j.value->>'day' AS day, try_cast(j.value->>'grams' AS DOUBLE) AS grams
      FROM state, json_each(to_json(state.logged_brews)) AS j) AS all_brews"""

    def query(sql: str, *, filtering: bool = True) -> dict[str, str]:
        return {"query": ledger + (filters if filtering else "") + ") " + sql}

    def chart(title: str, kind: str, sql: str, *, filtering: bool = True) -> dict[str, Any]:
        return {
            "type": "chart",
            "title": title,
            "spec_version": "cognis.chart.v1",
            "chart_type": kind,
            "source": "Lumen synthetic purchase and brew ledgers",
            "observed_at": "2026-11-15",
            "series": query(sql, filtering=filtering),
        }

    return {
        "type": "dashboard",
        "title": "Lumen Coffee Lab",
        "timezone": "Europe/Prague",
        "metadata": {
            "viewer_identity": {
                "label": "Lumen / Coffee Lab",
                **({"icon": {"ref": refs["icon"], "alt": "Coffee cup"}} if "icon" in refs else {}),
            }
        },
        "data_sources": {
            name: {"artifact": refs[name]}
            for name in ("state", "purchases", "brews", "ratings", "benchmarks", "roasters")
        },
        "params": {
            "period": {
                "type": "date_range",
                "default": "last_730_days",
                "max_span_days": 730,
            },
            "origin": {
                "type": "enum",
                "multiple": True,
                "options": {
                    "bind": "{{ (data.purchases + data.state.added_purchases) | rejectattr('origin', 'none') | map(attribute='origin') | unique | list }}"
                },
                "default": [],
            },
            "process": {
                "type": "enum",
                "options": ["All", "Washed", "Natural", "Honey"],
                "default": "All",
            },
            "rated": {"type": "boolean", "default": False},
            "roaster": {"type": "text", "max_length": 80, "default": ""},
        },
        "actions": actions(),
        "chat": {
            "agent": "producer",
            "greeting": "Hi, I'm the Lumen barista. Ask me about your beans, what to brew next, or what a number on this dashboard means.",
            "suggestions": [
                "Which bag should I open next?",
                "How much coffee is left, and when do I reorder?",
                "Rate my last purchase 5 stars",
            ],
            "instructions": "Answer as a friendly barista from the dashboard's data. Rate a purchase or calibrate stock only when the reader asks for it; never draft or place an order.",
            "actions": ["rate", "calibrate"],
        },
        "pages": [
            {
                "id": "overview",
                "title": "Overview",
                "icon": "activity",
                "blocks": [
                    {
                        "type": "hero",
                        "eyebrow": "ATLAS / FORGE / IRIS / VELA",
                        "title": "Good coffee. A living ledger.",
                        "dek": "From the first bag to the next brew. Eighteen months in the Lumen studio.",
                        "badges": ["Synthetic studio data", "Live sources"],
                    },
                    {
                        "type": "markdown",
                        "content": {
                            "bind": "The studio has {{ ("
                            + stock
                            + ") | round(0) }} g left — {{ ("
                            + stock
                            + " / data.state.settings.consumption_g_day) | round(1) }} days of good coffee. {{ 'Time to draft a reorder.' if "
                            + stock
                            + " < data.state.settings.reorder_below_g else 'The next tasting is covered.' }}"
                        },
                    },
                    {
                        "type": "dashboard",
                        "blocks": [
                            {
                                "type": "metric",
                                "label": "Estimated stock",
                                "unit": "g",
                                "value": {"bind": "{{ " + stock + " }}"},
                                "delta": {
                                    "bind": "{{ " + stock + " - data.state.baseline.grams }}"
                                },
                            },
                            {
                                "type": "metric",
                                "label": "Days of supply",
                                "unit": "days",
                                "value": {
                                    "bind": "{{ ("
                                    + stock
                                    + " / data.state.settings.consumption_g_day) | round(1) }}"
                                },
                            },
                            {
                                "type": "metric",
                                "label": "Coffee spend",
                                "unit": "EUR",
                                "value": query(
                                    "SELECT round(coalesce(sum(price),0),2) AS value FROM selected",
                                    filtering=False,
                                ),
                                "delta": query(
                                    "SELECT round(coalesce(sum(price) FILTER (WHERE purchased_at::DATE > (SELECT max(purchased_at)::DATE - INTERVAL 30 DAY FROM selected)),0) - coalesce(sum(price) FILTER (WHERE purchased_at::DATE BETWEEN (SELECT max(purchased_at)::DATE - INTERVAL 60 DAY FROM selected) AND (SELECT max(purchased_at)::DATE - INTERVAL 30 DAY FROM selected)),0),2) delta FROM selected",
                                    filtering=False,
                                ),
                            },
                            {
                                "type": "metric",
                                "label": "Average rating",
                                "unit": "/ 5",
                                "value": query(
                                    "SELECT round(avg(stars),2) AS value FROM selected",
                                    filtering=False,
                                ),
                            },
                        ],
                    },
                    {
                        "type": "columns",
                        "blocks": [
                            chart(
                                "The monthly coffee bill",
                                "bar",
                                "SELECT strftime(purchased_at::DATE,'%Y-%m') x, round(sum(price),2) y, 'Spend (EUR)' series FROM selected GROUP BY x ORDER BY x",
                                filtering=False,
                            ),
                            chart(
                                "What a kilo costs",
                                "line",
                                "SELECT strftime(purchased_at::DATE,'%Y-%m') x, round(sum(price)*1000/sum(grams),2) y, 'EUR per kg' series FROM selected WHERE price IS NOT NULL AND grams > 0 GROUP BY x ORDER BY x",
                                filtering=False,
                            ),
                        ],
                    },
                ],
            },
            {
                "id": "studio",
                "title": "Studio",
                "icon": "check",
                "blocks": [
                    {
                        "type": "action",
                        "title": "A studio day, in one click",
                        "content": "Log four synthetic brews. Watch stock and the consumption chart move together.",
                        "run": "simulate",
                    },
                    {
                        "type": "section",
                        "title": "At the studio",
                        "blocks": [
                            {
                                "type": "status_grid",
                                "items": {
                                    "bind": "{{ [{'label':'Stock', 'status':('Reorder' if "
                                    + stock
                                    + " < data.state.settings.reorder_below_g else 'Covered'), 'tone':('warning' if "
                                    + stock
                                    + " < data.state.settings.reorder_below_g else 'success')}, {'label':'Ordering', 'status':'Drafts only', 'tone':'neutral'}] }}"
                                },
                            },
                            {
                                "type": "key_value",
                                "variant": "summary",
                                "items": {
                                    "bind": "{{ [{'label':'Daily recipe · g', 'value':data.state.settings.consumption_g_day}, {'label':'Reorder below · days', 'value':data.state.settings.reorder_days}, {'label':'Calibrated on', 'value':data.state.baseline.as_of[:10]}] }}"
                                },
                            },
                            {
                                "type": "columns",
                                "blocks": [
                                    {
                                        "type": "action",
                                        "title": "Measured stock",
                                        "run": "calibrate",
                                    },
                                    {"type": "action", "title": "The next bag", "run": "reorder"},
                                    {"type": "action", "title": "Add a bag", "run": "add_bag"},
                                ],
                            },
                        ],
                    },
                ],
            },
            {
                "id": "brew",
                "title": "Brew",
                "icon": "clock",
                "blocks": [
                    {
                        "type": "custom",
                        "title": "Brew-ratio planner",
                        "source": BREW_PLANNER,
                        "height": 520,
                        "libraries": ["chartjs"],
                        "data": {
                            "stock": {"bind": "{{ (" + stock + ") | round(0) }}"},
                            # Bags per process under every other filter, so each choice
                            # shows what the ledger will contain once it is picked.
                            "processes": {
                                "query": ledger
                                + filters.replace(process_filter, "")
                                + ") SELECT process, count(*)::INTEGER AS bags FROM selected WHERE process IS NOT NULL GROUP BY process ORDER BY bags DESC, process"
                            },
                            "days": {
                                "query": "SELECT day, sum(grams)::DOUBLE AS grams FROM "
                                + brew_rows
                                + " GROUP BY day ORDER BY day DESC LIMIT 14"
                            },
                        },
                        "params": ["process"],
                        "actions": ["log_brew"],
                        "fallback": (
                            "**Brew-ratio planner.** Pick a dose and a 1:15 to 1:17 ratio to see the "
                            "water, how many brews the stock covers, and the last 14 studio days. "
                            "Open the live document to plan and log a brew."
                        ),
                    },
                    {
                        "type": "dashboard",
                        "blocks": [
                            {
                                "type": "metric",
                                "label": "Bags for this process",
                                "value": query("SELECT count(*) AS value FROM selected"),
                            },
                            {
                                "type": "metric",
                                "label": "Average rating",
                                "unit": "/ 5",
                                "value": query("SELECT round(avg(stars),2) AS value FROM selected"),
                            },
                        ],
                    },
                    chart(
                        "Origins for this process · grams",
                        "bar",
                        "SELECT origin x, sum(grams) y, 'Grams' series FROM selected GROUP BY origin ORDER BY y DESC",
                    ),
                ],
            },
            {
                "id": "bags",
                "title": "Bags",
                "blocks": [
                    {
                        "type": "columns",
                        "blocks": [
                            {"type": "date_range", "title": "Dates", "param": "period"},
                            {"type": "select", "title": "Origins", "param": "origin"},
                            {"type": "segmented", "title": "Process", "param": "process"},
                            {"type": "toggle", "title": "Rated only", "param": "rated"},
                            {"type": "search", "title": "Find a roaster", "param": "roaster"},
                        ],
                    },
                    {
                        "type": "data_table",
                        "title": "Every bag, worth remembering",
                        "row_key": "id",
                        "page_size": 10,
                        "columns": [
                            {
                                "key": "photo_artifact",
                                "label": "Label",
                                "format": "image",
                                "priority": 1,
                                "images": [
                                    {
                                        "ref": refs[f"label_{i}"],
                                        "alt": f"Synthetic {CATALOG[i - 1][2]} coffee label",
                                    }
                                    for i in range(1, 5)
                                ],
                            },
                        ]
                        + [
                            {"key": key, "label": label, "priority": priority}
                            for key, label, priority in [
                                ("id", "Bag", 2),
                                ("purchased_at", "Bought", 2),
                                ("coffee", "Coffee", 1),
                                ("roaster", "Roaster", 2),
                                ("process", "Process", 2),
                                ("grams", "g", 2),
                                ("price", "EUR", 3),
                                ("stars", "Rating", 1),
                                ("curator", "Curator", 3),
                            ]
                        ]
                        + [
                            {
                                "key": "needs_review",
                                "label": "Needs review",
                                "priority": 2,
                                "format": "flag",
                            }
                        ],
                        "row_action": {"run": "rate", "input": "purchase"},
                        "rows": query("SELECT * FROM selected ORDER BY purchased_at DESC"),
                    },
                    {
                        "type": "section",
                        "title": "On the shelf",
                        "blocks": [
                            {
                                "type": "gallery",
                                "items": [
                                    {
                                        "media": {
                                            "ref": refs[f"label_{i}"],
                                            "alt": f"Synthetic {CATALOG[i - 1][2]} coffee label",
                                        },
                                        "caption": CATALOG[i - 1][2],
                                    }
                                    for i in range(1, 5)
                                ],
                            },
                        ],
                    },
                    chart(
                        "The tasting shortlist",
                        "bar",
                        "SELECT coffee x,avg(stars) y,'Average rating' series FROM selected WHERE stars IS NOT NULL GROUP BY coffee ORDER BY y DESC LIMIT 8",
                    )
                    | {"y_axis": {"type": "linear", "label": "Stars", "min": 3, "max": 5}},
                ],
            },
            {
                "id": "insights",
                "title": "Insights",
                "icon": "trend_up",
                "blocks": [
                    {
                        "type": "chart",
                        "title": "Studio rhythm · grams per day, weekly",
                        "spec_version": "cognis.chart.v1",
                        "chart_type": "line",
                        "series": {
                            "query": "WITH daily AS (SELECT day::DATE AS day,sum(grams) AS grams FROM "
                            + brew_rows
                            + " GROUP BY 1), weekly AS (SELECT date_trunc('week', day)::DATE AS week, round(avg(grams),1) AS grams FROM daily GROUP BY 1), points AS (SELECT week, grams y, 'Grams per day' series FROM weekly UNION ALL SELECT week, grams_per_day y, 'Recipe target' series FROM weekly CROSS JOIN benchmarks.recipe) SELECT week::VARCHAR x,y,series FROM points ORDER BY x, series"
                        },
                    },
                    {
                        "type": "columns",
                        "blocks": [
                            chart(
                                "Where the beans come from",
                                "donut",
                                "SELECT origin x,sum(grams) y, 'Grams' series FROM selected GROUP BY origin ORDER BY y DESC",
                                filtering=False,
                            ),
                            chart(
                                "Process, by weight",
                                "bar",
                                "SELECT process x,sum(grams) y, 'Grams' series FROM selected GROUP BY process ORDER BY y DESC",
                                filtering=False,
                            ),
                        ],
                    },
                    {"type": "action", "title": "Two days that stand out", "run": "explain"},
                    {
                        "type": "accordion",
                        "items": [
                            {
                                "title": "Sources · live after every write",
                                "blocks": [
                                    {
                                        "type": "key_value",
                                        "items": [
                                            {"label": "Stock and settings", "value": "state.json"},
                                            {
                                                "label": "Purchase analytics",
                                                "value": "purchases.parquet",
                                            },
                                            {"label": "Consumption", "value": "brews.csv"},
                                            {"label": "Tasting history", "value": "ratings.json"},
                                            {
                                                "label": "Recipe target",
                                                "value": "benchmarks.duckdb",
                                            },
                                            {"label": "Crew curation", "value": "roasters.sqlite"},
                                        ],
                                    },
                                ],
                            },
                            {
                                "title": "Add a bag",
                                "blocks": [
                                    {
                                        "type": "markdown",
                                        "content": "Upload a label to record a bag, update stock and flag uncertain fields for review.",
                                    },
                                ],
                            },
                        ],
                    },
                ],
            },
        ],
    }
