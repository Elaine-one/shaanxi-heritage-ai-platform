"""Read only the signed-off public projection exported by Django.

Neither the editorial pack nor a live business table is an Agent retrieval source.
The digest covers all three collections, including withdrawn records' disappearance.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

from Agent.knowledge.ingestion.ingest import MAX_SOURCE_CHARS, MAX_TITLE_CHARS, preview_manifest
from Agent.knowledge.retrieval.entity_catalog import DocumentReference, EntityCatalog, EntityEntry
from Agent.knowledge.retrieval.policy import DOCUMENT_NUMBER

CATALOG_LICENSE = "项目所有者授权：heritage_db 公开非遗资料用于本项目 canonical 知识检索。"


def read_catalog(path: str | Path) -> dict:
    if not path:
        raise ValueError("请配置 AGENT_CATALOG_SNAPSHOT 指向已发布的目录快照")
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("目录快照不存在或不可读，须重新导出") from exc
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError("目录快照格式不支持")
    digest = data.pop("digest", None)
    canonical = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if not digest or digest != hashlib.sha256(canonical.encode()).hexdigest():
        raise ValueError("目录快照摘要不一致")
    for kind in ("projects", "policies", "news"):
        rows = data.get(kind)
        if not isinstance(rows, list):
            raise ValueError(f"快照缺少 {kind}")
        ids = set()
        for row in rows:
            key = row["id"]
            if not key or key in ids:
                raise ValueError(f"{kind} 身份缺失或冲突")
            ids.add(key)
    projects = data["projects"]
    if (not projects or len({p["public_id"] for p in projects}) != len(projects)
            or any(type(p["id"]) is not int or p["id"] < 1 or not p["public_id"]
                   or not p["name"].strip() for p in projects)):
        raise ValueError("不可使用空目录或无效项目身份")
    return {**data, "digest": digest}


def require_current_catalog(path: str | Path, digest: str) -> None:
    """构建期间可能发生编辑，切换派生数据发布版本前重新核对快照。"""
    if read_catalog(path)["digest"] != digest:
        raise ValueError("构建期间目录已变更，拒绝发布")


def aliases(project):
    names = [project.get("canonical_name"), *project.get("aliases", [])]
    return list(dict.fromkeys(v for v in names if v and v != project["name"]))


def _project_names(project):
    # 名录项目名与整批名录的标题（list_name）不同，后者不能绑定到单个项目。
    names = aliases(project)
    names.extend(row["name"] for row in project.get("recognitions", ()))
    for alias in project.get("aliases", ()):
        stem, _, note = alias.partition("（")
        if note and note.endswith("）") and stem and stem not in project["name"]:
            names.append(stem)
    # 制作类项目有带工艺后缀的正式名。仅从完整名称派生，冲突仍按多候选处理。
    for name in [project["name"], *names]:
        for suffix in ("制作技艺", "酿造技艺", "烧制技艺", "营造技艺"):
            if name.endswith(suffix) and len(name) > len(suffix) + 2:
                names.append(name.removesuffix(suffix))
    return tuple(dict.fromkeys(names))


def _policy_names(row, projects):
    """只从标题与公文头派生检索入口。文内提及的其他文号不代表本文件。"""
    title = row["title"]
    if "非物质文化遗产" in title:
        yield title.replace("非物质文化遗产", "非遗")
    if title.endswith("条例"):
        for project in projects:
            name = project.name.partition("（")[0]
            if name and name in title:
                short = name + "条例"
                yield short
                jurisdiction = title.partition(name)[0]
                if jurisdiction:
                    yield jurisdiction + short
                    yield jurisdiction + "的" + short
    for line in row.get("content", "").strip().splitlines()[:2]:
        number = line.strip()
        if DOCUMENT_NUMBER.fullmatch(number):
            yield number
            break


def entities(catalog):
    projects, references = [], []
    for p in catalog["projects"]:
        pid = f"heritage-{p['id']}"
        projects.append(EntityEntry(
            entity_id=pid, name=p["name"], aliases=_project_names(p),
            region=p.get("region"), category=p.get("category"), level=p.get("level"),
            levels=tuple(p.get("levels", ())),
            related_docs=tuple(f"news-{n['id']}" for n in p.get("related_news", ())),
        ))
        for n, person in enumerate(p.get("people", ()), 1):
            references.append(DocumentReference(
                person["name"], "person", f"{pid}-p{n}", pid, str(person["id"]),
                designation_numbers=tuple(d["number"] for d in person.get("designations", ())
                                          if d.get("number")),
            ))
        for org in p.get("organizations", ()):
            references.append(DocumentReference(
                org["name"], "organization", pid + "-orgs", pid, str(org["id"]),
            ))
        for row in p.get("recognitions", ()):
            units = [*(row.get("protection_pairs") or {}).values(),
                     *(row.get("protection_units_at_source") or ())]
            for unit in units:
                references.append(DocumentReference(unit, "organization", pid + "-lists", pid))
    for kind in ("news", "policies"):
        for row in catalog.get(kind, ()):
            names = tuple(_policy_names(row, projects)) if kind == "policies" else ()
            references.append(DocumentReference(
                row["title"], "article", f"{kind}-{row['id']}", aliases=names,
            ))
    return EntityCatalog(projects, references)


def recognition_lines(project):
    # 申报主体与保护单位各自成组。没有配对证据，不能按数组下标关联。
    for row in project.get("recognitions", []):
        fields = [row["name"], row["level"], row.get("number")]
        if row.get("year"):
            fields.append(f"{row['year']}年")
        if row.get("batch"):
            fields.append(f"第{row['batch']}批公布")
        fields.append(row.get("entry_type"))
        if row.get("list_name") and row["list_name"] not in fields:
            fields.append("名录原名：" + row["list_name"])
        if row.get("applicants"):
            fields.append("申报地区或单位：" + "、".join(row["applicants"]))
        if row.get("protection_pairs"):
            for area, unit in row["protection_pairs"].items():
                fields.append(f"{area}对应保护单位：{unit}")
        elif row.get("protection_units_at_source"):
            fields.append("资料所载保护单位：" + "、".join(row["protection_units_at_source"]))
        yield "，".join(str(v) for v in fields if v)


def _documents(catalog):
    for p in catalog["projects"]:
        pid = f"heritage-{p['id']}"
        name = p["name"]
        fields = [name, *aliases(p), p.get("category"), p.get("region")]
        intro = "、".join(v for v in fields if v)
        sources = {s["id"]: s for s in p.get("sources", [])}

        def origin(keys):
            return "、".join(sources[key]["title"] for key in keys) or name

        yield pid, name, f"{intro}\n{p['description']}", pid, origin(p.get("introduction_sources", []))
        for n, section in enumerate(p["sections"], 1):
            title = f"{name} · {section['title']}"
            refs = section.get("sources") or []
            yield f"{pid}-s{n}", title, title + "\n" + section["text"], pid, origin(refs)
        entries = list(recognition_lines(p))
        if entries:
            refs = dict.fromkeys(k for row in p["recognitions"] for k in row.get("sources", []))
            yield f"{pid}-lists", name + " · 名录", name + "\n" + "\n".join(entries), pid, origin(refs)
        if p.get("organizations"):
            text = [name]
            for org in p["organizations"]:
                text.append(f"{org['name']}（{org['role']}）{org.get('description') or ''}")
            refs = dict.fromkeys(k for org in p["organizations"] for k in org.get("sources", []))
            yield f"{pid}-orgs", name + " · 相关机构", "\n".join(text), pid, origin(refs)
        for n, person in enumerate(p.get("people", []), 1):
            title = f"{name} · {person['name']}"
            terms = [title, person["relation_type"]]
            for designation in person.get("designations", []):
                facts = [designation["level"]]
                if designation.get("batch"):
                    facts.append(f"第{designation['batch']}批")
                if designation.get("number"):
                    facts.append(f"个人编号{designation['number']}")
                terms.append("个人认定：" + "，".join(facts))
            if person.get("description"):
                terms.append(person["description"])
            refs = dict.fromkeys(person.get("sources", []))
            refs.update(dict.fromkeys(person.get("person_sources", [])))
            for designation in person.get("designations", []):
                refs.update(dict.fromkeys(designation.get("sources", [])))
            yield f"{pid}-p{n}", title, "\n".join(terms), pid, origin(refs)
    for kind in ("news", "policies"):
        for row in catalog[kind]:
            title = row["title"]
            date = row.get("publish_date") or ""
            text = f"{title}（{date}）\n" + row["content"]
            yield f"{kind}-{row['id']}", title, text, None, row.get("source_url") or title


@dataclass(frozen=True)
class CatalogPreview:
    row_count: int
    candidate_count: int
    document_count: int
    chunk_count: int
    manifest_hash: str
    manifest_bytes: bytes
    catalog_digest: str
    rejected: tuple = ()


def corpus_preview(catalog, corpus_id, license_statement=CATALOG_LICENSE):
    lines = []
    for key, title, text, heritage_id, source in _documents(catalog):
        metadata = {"catalog_digest": catalog["digest"]}
        if heritage_id:
            metadata["heritage_id"] = heritage_id
        source = " ".join(source.split())
        if len(source) > MAX_SOURCE_CHARS:
            source = source[:250] + "…"
        # 展示名与章节或人名拼接后可能超长。仅缩短引用标题，正文保留全称。
        if len(title) > MAX_TITLE_CHARS:
            title = title[:MAX_TITLE_CHARS - 1] + "…"
        lines.append(json.dumps({
            "doc_id": key, "title": title, "content": text, "scope": "public",
            "language": "zh", "source": source, "license": license_statement,
            "metadata": metadata,
        }, ensure_ascii=True, sort_keys=True))
    raw = ("\n".join(lines) + "\n").encode()
    preview = preview_manifest(raw, corpus_id=corpus_id)
    return CatalogPreview(
        sum(len(catalog[k]) for k in ("projects", "policies", "news")), len(lines),
        preview.document_count, preview.chunk_count, preview.manifest_hash, raw, catalog["digest"],
    )
