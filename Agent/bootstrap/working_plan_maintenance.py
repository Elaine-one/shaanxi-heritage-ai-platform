"""Explicit v9 → v10 working snapshot conversion; never rewrites the old row."""
import argparse
import json
from datetime import datetime, timezone
from uuid import uuid4

from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.domain.itinerary.legacy_conversion import convert_v9_payload
from Agent.domain.plan_artifacts.plan import PlanRevision
from Agent.core.contracts import RevisionStatus
from Agent.infrastructure.persistence import build_persistence_components, load_persistence_config
from Agent.runtime import HarnessRuntimeError


def convert(*, plan_id, actor, source_revision_id, apply):
    persistence = build_persistence_components(load_persistence_config(), apply_migrations=False)
    try:
        plan = persistence.plan_store.get_plan(plan_id, actor)
        draft = persistence.planning_store.get_by_thread(plan.thread_id, actor)
        if draft is None:
            raise SystemExit("该计划所在 Thread 没有需求草稿，拒绝转换")
        if plan.working_revision_id != source_revision_id:
            raise SystemExit("来源必须是当前工作版本（拒绝跳过中间工作）")
        revision = persistence.plan_store.get_revision(source_revision_id, actor)
        if revision.payload.get("schema_version") == 10:
            return {"changed": False, "reason": "already_v10",
                    "revision_id": revision.revision_id}
        converted = convert_v9_payload(revision.payload, requirements_version=draft.version,
                                       legacy_revision_id=revision.revision_id)
        if not apply:
            return {"changed": False, "reason": "dry_run", "days": len(converted.days),
                    "activities": sum(len(day.items) for day in converted.days),
                    "findings": [finding.model_dump() for finding in converted.findings()]}
        now = datetime.now(timezone.utc).isoformat()
        new = PlanRevision(revision_id=str(uuid4()), plan_id=plan.plan_id,
            thread_id=plan.thread_id, based_on_revision_id=revision.revision_id,
            status=RevisionStatus.WORKING, payload=converted.to_payload(),
            created_by_user_id=actor, created_at=now)
        persistence.plan_store.append_working_revision(new, actor,
            expected_revision_id=revision.revision_id,
            expected_requirements_version=draft.version)
        return {"changed": True, "revision_id": new.revision_id,
                "based_on_revision_id": revision.revision_id,
                "days": len(converted.days),
                "activities": sum(len(day.items) for day in converted.days)}
    except HarnessRuntimeError as exc:
        raise SystemExit(f"拒绝转换：{exc.error.message}")
    finally:
        persistence.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan-id", required=True)
    parser.add_argument("--actor-user-id", required=True)
    parser.add_argument("--source-revision-id", required=True)
    parser.add_argument("--apply", action="store_true",
                        help="默认 dry-run；apply 新建 working revision，旧行原样保留")
    args = parser.parse_args()
    print(json.dumps(convert(plan_id=args.plan_id, actor=args.actor_user_id,
        source_revision_id=args.source_revision_id, apply=args.apply), ensure_ascii=False))


if __name__ == "__main__":
    main()
