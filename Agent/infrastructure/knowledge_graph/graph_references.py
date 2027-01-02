"""Attach public catalogue references only after the release guard has passed."""
from __future__ import annotations

from .query_contract import ENTRY_FILTERS

_SECTIONS = {
    "recognitions": "recognitions", "inheritors": "people", "people": "people",
    "organizations": "organizations", "places": "places",
}


def _match_sources(project, hit):
    """Keep a filtered candidate's evidence scoped to its matching link."""
    label, _, key = hit.get("key", "").partition(":")
    section = {"Person": "people", "Organization": "organizations", "Place": "places",
               "Region": "regions", "Recognition": "recognitions"}.get(label)
    if not section:
        if hit.get("scope") == "display":
            return []
        raise ValueError("图谱证据类型不明")
    sources = []
    matched = False
    for link in project[section]:
        if link["id"] != key:
            continue
        if hit.get("role") and hit["role"] != link.get("role", link.get("relation_type")):
            continue
        if section == "regions" and (link.get("group_id") != hit.get("group_id")
                                     or link["is_distribution"] != (hit["scope"] == "distribution")):
            continue
        if section == "people":
            hit["relation_id"] = link["relation_id"]
        matched = True
        sources.extend(link["sources"])
    if not matched:
        raise ValueError("图谱证据与目录关系不一致")
    return list(dict.fromkeys(sources))


def attach_references(rows, catalog, mode, params):
    """Resolve graph keys by identity, never by an item's display name.

    No snapshot text is interpreted as an edge. References stay separate from
    the graph fields so a source citation cannot become a second result row.
    """
    projects = {p["id"]: p for p in catalog["projects"]}
    for row in rows:
        item = row.get("project", row)
        project = projects.get(item.get("id", params.get("heritage_id")))
        if not project or item.get("public_id", project["public_id"]) != project["public_id"]:
            raise ValueError("图谱项目与目录不一致")
        ref = {"project_id": project["public_id"], "digest": catalog["digest"]}
        source_ids = []
        if section := _SECTIONS.get(mode):
            entity = row.pop("entity_key", None)
            if not entity:
                raise ValueError("图谱实体缺少标识")
            ref["entity_key"] = entity
            key = entity.partition(":")[2]
            role = row.pop("designation_role", row.get("role"))
            matched = False
            for link in project[section]:
                if link["id"] != key:
                    continue
                if role and role != link.get("role", link.get("relation_type")):
                    continue
                if mode == "inheritors":
                    awards = [d for d in link["designations"]
                              if d.get("project_recognition_id") == row.get("recognition_id")
                              and all(d.get(k) == row.get(k) for k in ("number", "level", "batch"))]
                    if not awards:
                        continue
                    for award in awards:
                        source_ids.extend(award["sources"])
                else:
                    source_ids.extend(link["sources"])
                matched = True
                if mode in {"people", "inheritors"}:
                    source_ids.extend(link.get("person_sources", []))
                    ref["relation_id"] = link["relation_id"]
                if mode == "places" and link.get("region_id"):
                    ref["region_id"] = link["region_id"]
            if not matched:
                raise ValueError("图谱明细与目录不一致")
        else:
            if match := row.pop("name_match", None):
                ref["name_match"] = match
            for kind in ("entity", "region"):
                if hits := row.pop(f"{kind}_hits", None):
                    ref[f"{kind}_matches"] = hits
                    for hit in hits:
                        if keys := _match_sources(project, hit):
                            hit["source_ids"] = keys
                            source_ids.extend(keys)
            entry_ids = row.pop("recognition_keys", [])
            if entry_ids and (ref.get("name_match") == "recognition" or ENTRY_FILTERS & params.keys()):
                if set(entry_ids) - {r["id"] for r in project["recognitions"]}:
                    raise ValueError("图谱认定与目录不一致")
                ref["recognition_ids"] = sorted(entry_ids)
                for entry in project["recognitions"]:
                    if entry["id"] in entry_ids:
                        source_ids.extend(entry["sources"])
            if mode == "projects" and not source_ids:
                source_ids.extend(project.get("introduction_sources", []))
                ref["source_scope"] = "project_introduction"
        if source_ids:
            ref["source_ids"] = list(dict.fromkeys(source_ids))
            source = next((s for s in project["sources"] if s["id"] == source_ids[0]), None)
            if source:
                ref["source_title"] = source["title"]
        row["_reference"] = ref
