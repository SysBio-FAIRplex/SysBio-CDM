"""Derive the facets and CDE tables for a table set already loaded in Synapse.

Read-only against Synapse; writes only local files. Some table sets in the
sandbox project were built outside extract.py and hold only the search tables
({prefix}participants, files, datasets, clinical, concepts, ...). The query
proxy also serves facet values and the CDE catalog, from {prefix}facets,
{prefix}cde_catalog and {prefix}cde_values. This computes those three from the
loaded tables and writes them where load.py reads them:

  {out}/manifest.json and {out}/tables/{prefix}{facets,cde_catalog,cde_values}.csv

Faithful to the node's SQL (node_sql.FACETS_SQL, CDE_CATALOG_SQL,
CDE_TOTALS_SQL/CDE_OPTIONS_SQL) with one deliberate difference: the person
facets (diagnoses, study arms, sexes, races, ethnicities) come from the
participants table's filter columns rather than from observation rows, so every
facet value is one the connector's filters match. File facets count, as the
node does, only files with the default roles.

Usage:
  SYNAPSE_PERSONAL_ACCESS_TOKEN=... .venv/bin/python derive_metadata.py \\
      --prefix ad_ra_sle_ --out out/ad_ra_sle
  SYNAPSE_PERSONAL_ACCESS_TOKEN=... .venv/bin/python load.py \\
      --out out/ad_ra_sle --prefix ad_ra_sle_ [--apply]
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Set, Tuple

import synapseclient

from extract import (
    CDE_VALUES_SPECS,
    DEFAULT_FILE_ROLES,
    _round_up,
    cde_value_profiles,
    write_csv,
)
from load import login
from poc_config import SYNAPSE_PROJECT_ID

# facet name -> files column (scalar or list), as in FACETS_SQL.
FILE_FACETS = (
    ("dataset_ids", "study"),
    ("file_roles", "file_role"),
    ("analysis_types", "analysis_type"),
    ("file_formats", "file_format"),
    ("tissues", "tissue"),
    ("biosample_types", "biosample_type"),
    ("cell_types", "cell_type"),
    ("assay_source_values", "assay_source_values"),
    ("assay_types", "assay_types"),
    ("platforms", "platforms"),
    ("suspension_types", "suspension_types"),
    ("analyte_types", "analyte_types"),
    ("analysis_pipelines", "analysis_pipelines"),
    ("specimen_source_values", "specimen_source_values"),
    ("anatomic_site_source_values", "anatomic_site_source_values"),
)
# facet name -> participants key column the connector's filter tests.
PERSON_FACETS = (
    ("study_arms", "study_group_keys"),
    ("sexes", "sex_keys"),
    ("races", "race_keys"),
    ("ethnicities", "ethnicity_keys"),
)
CLINICAL_COLUMNS = (
    "domain",
    "person_id",
    "concept_id",
    "source_value",
    "value_as_number",
    "value_text",
    "value_as_concept_id",
)
CDE_CATALOG_LIMIT = 5001


def read_table(
    syn: synapseclient.Synapse, table_id: str, columns: Iterable[str]
) -> List[Dict[str, Any]]:
    names = list(columns)
    select = ", ".join(f'"{name}"' for name in names)
    result = syn.tableQuery(f"SELECT {select} FROM {table_id}", resultsAs="rowset")
    return [dict(zip(names, row["values"])) for row in result]


def as_list(value: Any) -> List[Any]:
    if value is None:
        return []
    return [v for v in (value if isinstance(value, list) else [value]) if v is not None]


def facet_rows(
    files: List[Dict[str, Any]],
    participants: List[Dict[str, Any]],
    concepts: Dict[int, str],
) -> List[Dict[str, Any]]:
    members: Dict[Tuple[str, Any, Any], Set[int]] = defaultdict(set)
    for row in files:
        if row["file_role"] not in DEFAULT_FILE_ROLES:
            continue
        for facet, column in FILE_FACETS:
            for value in as_list(row[column]):
                members[(facet, value, None)].add(row["file_id"])
    for row in participants:
        # diagnoses: an inner join on concept, as FACETS_SQL does.
        for concept_id in as_list(row["diagnosis_concept_ids"]):
            if concept_id in concepts:
                members[("diagnoses", concepts[concept_id], concept_id)].add(row["person_id"])
        for facet, column in PERSON_FACETS:
            for value in as_list(row[column]):
                members[(facet, value, None)].add(row["person_id"])
    rows = [
        {"facet": facet, "value": value, "concept_id": concept_id, "count": len(ids)}
        for (facet, value, concept_id), ids in members.items()
    ]
    return sorted(rows, key=lambda r: (r["facet"], str(r["value"])))


def cde_catalog_rows(
    clinical: List[Dict[str, Any]], concepts: Dict[int, str]
) -> List[Dict[str, Any]]:
    """CDE_CATALOG_SQL: one row per (domain, source_value, concept_id)."""
    people: Dict[Tuple[str, str, Any], Set[int]] = defaultdict(set)
    counts: Dict[Tuple[str, str, Any], int] = defaultdict(int)
    for row in clinical:
        if row["source_value"] is None:
            continue
        key = (row["domain"], row["source_value"], row["concept_id"])
        people[key].add(row["person_id"])
        counts[key] += 1
    rows = [
        {
            "domain": domain,
            "source_value": source_value,
            "concept_id": concept_id,
            # Not carried by the clinical table.
            "source_concept_id": None,
            "concept_name": concepts.get(concept_id),
            "participant_count": len(ids),
            "row_count": counts[(domain, source_value, concept_id)],
        }
        for (domain, source_value, concept_id), ids in people.items()
    ]
    rows.sort(
        key=lambda r: (-r["participant_count"], r["source_value"], r["domain"], r["concept_id"])
    )
    return rows[:CDE_CATALOG_LIMIT]


def cde_values_rows(
    clinical: List[Dict[str, Any]], concepts: Dict[int, str]
) -> List[Dict[str, Any]]:
    """CDE_TOTALS_SQL and CDE_OPTIONS_SQL over the clinical table, ranked as
    extract.py ranks the node's."""
    totals: Dict[Tuple[str, str], Dict[str, Any]] = {}
    total_people: Dict[Tuple[str, str], Set[int]] = defaultdict(set)
    option_people: Dict[Tuple[str, str, Any, Any], Set[int]] = defaultdict(set)
    option_rows: Dict[Tuple[str, str, Any, Any], int] = defaultdict(int)
    for row in clinical:
        if row["source_value"] is None:
            continue
        key = (row["domain"], row["source_value"])
        total = totals.setdefault(
            key,
            {"row_count": 0, "numeric_row_count": 0, "numeric_min": None, "numeric_max": None},
        )
        total_people[key].add(row["person_id"])
        total["row_count"] += 1
        number = row["value_as_number"]
        if number is not None:
            total["numeric_row_count"] += 1
            low, high = total["numeric_min"], total["numeric_max"]
            total["numeric_min"] = number if low is None else min(low, number)
            total["numeric_max"] = number if high is None else max(high, number)
        if row["value_text"] is not None or row["value_as_concept_id"] is not None:
            option = (*key, row["value_text"], row["value_as_concept_id"])
            option_people[option].add(row["person_id"])
            option_rows[option] += 1
    total_list = [
        {
            "domain": domain,
            "source_value": source_value,
            **total,
            "participant_count": len(total_people[(domain, source_value)]),
        }
        for (domain, source_value), total in totals.items()
    ]
    option_list = [
        {
            "domain": domain,
            "source_value": source_value,
            "text_value": text_value,
            "concept_id": concept_id,
            "concept_name": concepts.get(concept_id),
            "participant_count": len(ids),
            "row_count": option_rows[(domain, source_value, text_value, concept_id)],
        }
        for (domain, source_value, text_value, concept_id), ids in option_people.items()
    ]
    rows = cde_value_profiles(total_list, option_list)
    return sorted(rows, key=lambda r: (r["domain"], r["source_value"]))


def string_spec(name: str, rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Sized as extract.column_specs sizes a STRING column."""
    longest = max((len(str(r[name])) for r in rows if r[name] is not None), default=1)
    if longest > 1000:
        return {"name": name, "columnType": "LARGETEXT"}
    return {
        "name": name,
        "columnType": "STRING",
        "maximumSize": min(1000, max(50, _round_up(longest))),
    }


def integer_spec(name: str) -> Dict[str, Any]:
    return {"name": name, "columnType": "INTEGER"}


def resolve(syn: synapseclient.Synapse, prefix: str, names: Iterable[str]) -> Dict[str, str]:
    ids = {}
    for name in names:
        table_id = syn.findEntityId(prefix + name, parent=SYNAPSE_PROJECT_ID)
        if not table_id:
            sys.exit(f"{prefix}{name} not found in {SYNAPSE_PROJECT_ID}")
        ids[name] = table_id
    return ids


def derive(prefix: str, out: Path) -> None:
    syn = login()
    ids = resolve(syn, prefix, ("participants", "files", "clinical", "concepts"))
    for name in ("facets", "cde_catalog", "cde_values"):
        if syn.findEntityId(prefix + name, parent=SYNAPSE_PROJECT_ID):
            print(f"note: {prefix}{name} already exists; load.py skips it without --replace")
    concepts = {
        row["concept_id"]: row["concept_name"]
        for row in read_table(syn, ids["concepts"], ("concept_id", "concept_name"))
    }
    files = read_table(syn, ids["files"], ["file_id", "file_role", *{c for _, c in FILE_FACETS}])
    participants = read_table(
        syn,
        ids["participants"],
        ["person_id", "diagnosis_concept_ids", *(c for _, c in PERSON_FACETS)],
    )
    clinical = read_table(syn, ids["clinical"], CLINICAL_COLUMNS)
    print(
        f"read {len(files)} files, {len(participants)} participants, "
        f"{len(clinical)} clinical rows, {len(concepts)} concepts"
    )

    facets = facet_rows(files, participants, concepts)
    catalog = cde_catalog_rows(clinical, concepts)
    values = cde_values_rows(clinical, concepts)
    source = ", ".join(f"{prefix}{name} ({table_id})" for name, table_id in ids.items())
    description = f"Derived by SysBio-CDM tools/synapse_export/derive_metadata.py from {source}."
    tables = {
        "facets": (
            [
                string_spec("facet", facets),
                string_spec("value", facets),
                integer_spec("concept_id"),
                integer_spec("count"),
            ],
            facets,
        ),
        "cde_catalog": (
            [
                string_spec("domain", catalog),
                string_spec("source_value", catalog),
                integer_spec("concept_id"),
                integer_spec("source_concept_id"),
                string_spec("concept_name", catalog),
                integer_spec("participant_count"),
                integer_spec("row_count"),
            ],
            catalog,
        ),
        "cde_values": (CDE_VALUES_SPECS, values),
    }
    manifest = {}
    for name, (columns, rows) in tables.items():
        table = prefix + name
        write_csv(out / "tables" / f"{table}.csv", [c["name"] for c in columns], rows)
        manifest[table] = {"columns": columns, "rows": len(rows), "description": description}
        print(f"  {table:<24} {len(rows):>5} rows")
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2))
    by_facet: Dict[str, int] = defaultdict(int)
    for row in facets:
        by_facet[row["facet"]] += 1
    print("facet values:", dict(sorted(by_facet.items())))
    print(f"wrote {out}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--prefix", required=True, help="table set prefix, e.g. ad_ra_sle_")
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    derive(args.prefix, args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
