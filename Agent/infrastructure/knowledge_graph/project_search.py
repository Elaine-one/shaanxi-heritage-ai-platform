"""Read-side project selectors. Only fixed Cypher fragments enter the query."""
from __future__ import annotations

from .query_contract import ENTRY_FILTERS


def entry_conditions(args):
    """All filters here refer to the same recognition. Arrays are not zipped."""
    checks = [f"r.{field} = $" + field for field in ("level", "batch", "year") if field in args]
    if "has_protection_unit" in args:
        checks.append("(size(coalesce(r.protection_units_at_source, [])) > 0) = $has_protection_unit")
    if "protection_unit" in args:
        checks.append("any(u IN r.protection_units_at_source WHERE u CONTAINS $protection_unit)")
    if "applicant" in args:
        checks.append("any(a IN r.applicants WHERE a CONTAINS $applicant)")
        if "protection_unit" in args:
            # The independent applicant and unit arrays cannot establish a pairing.
            checks.append("any(pair IN r.protection_pairs WHERE split(pair, '：')[0] CONTAINS $applicant "
                          "AND split(pair, '：')[1] CONTAINS $protection_unit)")
    return " AND ".join(checks) or "true"


# Area roles stay distinct even for a broad lookup. No role is inferred from
# prose. Place.region_id is an attribute of HAS_PLACE, not a LOCATED_AT edge.
_AREAS = {
    "display": "[v IN h.cities | {scope:'display', name:v}]",
    "distribution": """[(h)-[e:LOCATED_AT]->(a:Region) |
        {scope:'distribution', name:a.name, key:a.key, role:e.role, group_id:e.group_id}]""",
    "related": """[(h)-[e:RELATED_AREA]->(a:Region) |
        {scope:'related', name:a.name, key:a.key, role:e.role, group_id:e.group_id}]""",
    "applicant": """reduce(out = [], r IN entries | out +
        [a IN r.applicants | {scope:'applicant', name:a, key:r.key}])""",
    "place": """[v IN sites WHERE v.area IS NOT NULL |
        {scope:'place', name:v.area, key:v.key, place:v.name}]""",
}


def project_query(args, *, include_delisted=False, region_only=False):
    """Build a bounded project query with a stable sort for pagination."""
    parts = ["MATCH (h:Heritage) WHERE ($ids IS NULL OR h.id IN $ids)",
             "AND ($category IS NULL OR h.category CONTAINS $category)"]
    if not include_delisted:
        parts.append("AND coalesce(h.delisted, false) = false")
    matches = []
    for field, relation, label in (("person", "INVOLVES", "Person"),
                                   ("organization", "HAS_ORGANIZATION", "Organization")):
        if field in args:
            parts.append(f"AND EXISTS {{ MATCH (h)-[:{relation}]->(x:{label}) "
                         "WHERE x.name CONTAINS $" + field + " }")
            matches.append(f"[(h)-[e:{relation}]->(x:{label}) WHERE x.name CONTAINS $" +
                           field + " | {key:x.key, name:x.name, role:e.role}]")

    scope = args.get("region_scope", "any")
    region = args.get("region")
    match_place = region and scope == "place"
    if match_place:
        parts.append("""
            MATCH (h)-[place:HAS_PLACE]->(p:Place), (area:Region)
            WHERE area.key = 'Region:' + place.region_id
        """)
        if "place" in args:
            parts.append("AND p.name CONTAINS $place")
        parts.append("WITH h, collect({name:p.name, key:p.key, area:area.name}) AS sites")
    elif "place" in args:
        parts.append("AND EXISTS { MATCH (h)-[:HAS_PLACE]->(p:Place) WHERE p.name CONTAINS $place }")
        matches.append("[(h)-[e:HAS_PLACE]->(p:Place) WHERE p.name CONTAINS $place "
                       "| {key:p.key, name:p.name, kind:e.kind}]")

    parts.append(f"WITH *, [(h)-[:LISTED_AS]->(r:Recognition) WHERE {entry_conditions(args)} | r] AS entries")
    if ENTRY_FILTERS & args.keys():
        parts.append("WHERE size(entries) > 0")
    parts.append("""
        WITH *, CASE
          WHEN $name IS NULL THEN null
          WHEN h.name = $name THEN 'name'
          WHEN $name IN h.aliases THEN 'alias'
          WHEN any(r IN entries WHERE r.name = $name) THEN 'recognition'
          WHEN h.name CONTAINS $name THEN 'name_contains'
          WHEN any(v IN h.aliases WHERE v CONTAINS $name) THEN 'alias_contains'
        END AS match_kind
        WHERE $name IS NULL OR match_kind IS NOT NULL
    """)
    if region:
        # Recognition-only name matches and applicant filters must coincide.
        parts.append("WITH h, match_kind, [r IN entries WHERE match_kind IS NULL OR "
                     "match_kind <> 'recognition' OR r.name = $name | r] AS entries" +
                     (", sites" if match_place else ""))
        terms = "[s IN split($region,'、') | trim(s)]"
        areas = (" + ".join(_AREAS[x] for x in ("display", "distribution", "related", "applicant"))
                 if scope == "any" else _AREAS[scope])
        test = "all" if args.get("region_match", "all") == "all" else "any"
        if scope == "applicant":
            match = "any(a IN r.applicants WHERE a CONTAINS term)"
            if "protection_unit" in args:
                match = ("any(pair IN r.protection_pairs WHERE split(pair, '：')[0] CONTAINS term "
                         "AND split(pair, '：')[1] CONTAINS $protection_unit)")
                # Keep the witness local to the matched pair. A recognition
                # may also list other applicants assigned to different units.
                areas = """reduce(out = [], r IN entries | out +
                    [pair IN r.protection_pairs WHERE split(pair, '：')[1] CONTAINS $protection_unit |
                     {scope:'applicant', name:split(pair, '：')[0], key:r.key, pair:pair}])"""
            parts.append(f"WITH h, match_kind, [r IN entries WHERE {test}(term IN {terms} WHERE {match}) | r] AS entries")
        parts.append(f"""
            WITH *, {terms} AS terms, {areas} AS areas
            WHERE {test}(term IN terms WHERE any(area IN areas WHERE area.name CONTAINS term))
            WITH *, [area IN areas WHERE any(term IN terms WHERE area.name CONTAINS term)] AS region_hits
        """)
    fields = ("h.id AS id, h.name AS name, h.category AS category, h.level AS level, "
              "h.region AS region, h.public_id AS public_id" if region_only else "properties(h) AS project")
    parts.append(f"RETURN {fields}, match_kind AS name_match")
    if region:
        parts.append(", region_hits")
    if matches:
        parts.append(", " + " + ".join(matches) + " AS entity_hits")
    if args.get("name") or ENTRY_FILTERS & args.keys():
        parts.append(", [r IN entries WHERE r.name = $name OR $name IS NULL OR match_kind <> 'recognition' "
                     "| r.id] AS recognition_keys")
    if region_only:
        order = "h.name, h.id"
    elif args.get("name") and args.get("ids") is None:
        order = ("CASE match_kind WHEN 'name' THEN 0 WHEN 'alias' THEN 1 "
                 "WHEN 'recognition' THEN 2 ELSE 3 END, h.id")
    else:
        order = "h.id"
    parts.append("ORDER BY " + order + (" SKIP $offset" if args.get("offset") else "") + " LIMIT $limit")
    return "\n".join(parts)
