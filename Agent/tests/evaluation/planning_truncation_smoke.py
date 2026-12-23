"""真实模型多日规划冒烟（截断回归探针）；隔离库、显式 --execute 才跑。

python -m Agent.tests.evaluation.planning_truncation_smoke --execute

完整工具面下给一个信息齐备的 6 天行程请求（深圳出发陕西），模型若
中途提问则按固定规则自动作答（封闭选项题只答选项之一）。验收以
Run 的持久化终态业务结论为准（``completion_event`` 的
``business_outcome == complete``，而非只匹配某段文案），另要求
工作稿落盘且 6 天逐日有安排。证据写 logs/（不入库），退出码 0 = 通过。
默认快速门不收集本脚本（文件名非 test_ 前缀）。
"""
import argparse
import asyncio
import json
import time
from pathlib import Path
from uuid import uuid4

from Agent.bootstrap.dev_server import build_dev_composition_async, close_dev_composition_async
from Agent.core.contracts import RunStatus
from Agent.domain.itinerary.activity_plan import ActivityPlan
from Agent.infrastructure.local_environment import load_local_dev_environment
from Agent.core.contracts.completion import decode_completion
from Agent.runtime.execution.types import ResumeInteractionCommand, StartRunCommand
from Agent.tests.support import e2e_support as support
from Agent.threads.models import ThreadMetadata

REQUESTED_DAYS = 6
PROMPT = (
    "帮我规划一次陕西旅行并把行程逐日写进工作稿：从深圳出发，玩 6 天，"
    "自驾，2 人，预算经济型（全程约 3000-4000 元），偏好历史古迹和非遗文化。"
    "请先搭好整体框架，再逐日完善成可执行的安排（每天列明活动与时间），"
    "最后简要确认已保存的内容。不要生成最终报告。"
)

OVERALL_TIMEOUT_SECONDS = 1800


def _keyword_answer(text: str) -> str:
    if any(k in text for k in ("天数", "几天")):
        return "6天"
    if "出发" in text or "departure" in text:
        return "深圳出发"
    if any(k in text for k in ("交通", "自驾", "出行方式", "travel_mode")):
        return "自驾"
    if any(k in text for k in ("人数", "同行", "companion")):
        return "2人"
    if any(k in text for k in ("预算", "budget")):
        return "经济型，全程约3000-4000元"
    if any(k in text for k in ("偏好", "兴趣", "preference")):
        return "历史古迹和非遗文化"
    if "住宿" in text:
        return "经济型酒店"
    return "按你推荐的来"


def _answer_for(
    prompt: str, field: str = "", options=(), allow_free_text: bool = True,
) -> str:
    """自动作答：封闭选项题必须落在选项内（否则批校验拒答）。

    选项题先按关键词择优命中，未命中取首个选项；仅开放题用关键词
    文本作答。
    """
    options = [str(option) for option in (options or ()) if str(option).strip()]
    if options:
        desired = _keyword_answer(f"{field} {prompt}")
        for option in options:
            if desired in option or option in desired:
                return option
        return options[0]
    return _keyword_answer(f"{field} {prompt}")


async def smoke() -> int:
    db_env = support.isolated_db_env()
    support.verify_db_identity(db_env)  # 组件构造/迁移之前先核验隔离实例
    env = load_local_dev_environment()
    for key in [k for k in env if k.startswith("AGENT_DB_")]:
        env.pop(key, None)
    env.update(db_env)
    env["AGENT_CHECKPOINT_DB"] = str(Path("logs") / f"planning-smoke-checkpoint-{uuid4().hex}.db")
    # 隔离实例没有已发布语料：显式置空 dev 知识库三键（缺失键会从
    # Agent/.env 补缺而重新生效），检索能力缺席是合法的未装配状态。
    for key in ("AGENT_DEV_PUBLISHED_CORPUS_ID", "AGENT_DEV_KNOWLEDGE_PERSIST_DIR",
                "AGENT_DEV_KNOWLEDGE_MODEL_PATH"):
        env[key] = ""

    thread_id, actor = str(uuid4()), f"planning-smoke-{uuid4().hex[:8]}"
    evidence = {"thread_id": thread_id, "actor": actor, "status": "started"}
    path = Path("logs") / f"planning-truncation-smoke-{time.strftime('%Y%m%dT%H%M%S')}-{uuid4().hex[:6]}.json"
    composition = http_client = None
    handle = None
    terminal = False
    try:
        app, composition, http_client = await build_dev_composition_async(env)
        persistence, harness = composition.persistence, composition.deps.harness
        persistence.thread_store.create(ThreadMetadata(thread_id=thread_id, user_id=actor))
        handle = await harness.start_run(StartRunCommand(
            thread_id=thread_id, actor_user_id=actor, user_input=PROMPT))
        evidence["run_id"] = handle.run_id
        deadline = time.monotonic() + OVERALL_TIMEOUT_SECONDS
        interactions = []
        while True:
            snapshot = await harness.get_run(handle.run_id)
            if snapshot.status is RunStatus.WAITING_FOR_USER:
                if snapshot.interaction is None:
                    raise RuntimeError("挂起态缺少交互载荷，无法自动作答")
                interaction = snapshot.interaction
                entry = {"prompt": interaction.prompt, "field": interaction.field}
                if interaction.questions:
                    answers = [
                        {"id": q.get("id", ""),
                         "answer": _answer_for(
                             str(q.get("prompt") or ""), str(q.get("field") or ""),
                             q.get("options") or (), bool(q.get("allow_free_text", True)))}
                        for q in interaction.questions
                    ]
                    entry["answers"] = answers
                    await harness.resume_interaction(ResumeInteractionCommand(
                        interaction_id=interaction.interaction_id, answers=answers,
                        actor_user_id=actor, run_id=handle.run_id))
                else:
                    entry["answer"] = _answer_for(
                        interaction.prompt, interaction.field,
                        interaction.options, interaction.allow_free_text)
                    await harness.resume_interaction(ResumeInteractionCommand(
                        interaction_id=interaction.interaction_id, answer=entry["answer"],
                        actor_user_id=actor, run_id=handle.run_id))
                interactions.append(entry)
            if snapshot.status in (
                RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED,
            ):
                terminal = True
                break
            if time.monotonic() > deadline:
                raise TimeoutError(f"Run 超过 {OVERALL_TIMEOUT_SECONDS}s 未终结")
            await asyncio.sleep(2)
        evidence["run_status"] = snapshot.status.value
        evidence["interactions"] = interactions

        messages = persistence.transcript_store.list_messages(thread_id)
        assistant_texts = [
            m.content for m in messages
            if m.run_id == handle.run_id and m.role.value == "assistant"
        ]
        final_text = "\n".join(assistant_texts)
        evidence["assistant_text_chars"] = len(final_text)

        stored = persistence.run_store.get(handle.run_id)
        completion = {}
        if stored is not None and stored.completion_event:
            try:
                completion = decode_completion(stored.completion_event)
            except Exception:  # 损坏凭据本身即失败信号，不吞成通过
                completion = {}
        evidence["completion"] = completion

        plans = persistence.plan_store.list_plans_by_thread(thread_id, actor)
        working = [p for p in plans if p.working_revision_id]
        if len(working) > 1:
            raise AssertionError("同一会话出现多个工作版本（与现行读取语义冲突）")
        planned_days = 0
        requested_days = None
        working_revision_id = working[0].working_revision_id if working else None
        if working_revision_id:
            revision = persistence.plan_store.get_revision(working_revision_id, actor)
            itinerary = ActivityPlan.from_payload(revision.payload)
            planned_days = sum(1 for d in itinerary.days if d.items)
            requested_days = itinerary.requested_days
        evidence.update(
            working_revision_id=working_revision_id,
            planned_days=planned_days,
            requested_days=requested_days,
            model_usage_events=sum(
                1 for e in persistence.event_store.list_events(handle.run_id)
                if e.type.value == "model_usage"
            ),
        )
        evidence["checks"] = {
            "completed": snapshot.status is RunStatus.COMPLETED,
            "business_outcome_complete": completion.get("business_outcome") == "complete",
            "final_text_present": bool(final_text.strip()),
            "no_truncation_notice": "回复达到长度上限" not in final_text
            and "处理到执行上限" not in final_text,
            "working_revision_saved": working_revision_id is not None,
            "requested_days_is_6": requested_days == REQUESTED_DAYS,
            "planned_days_is_6": planned_days >= REQUESTED_DAYS,
        }
        if working_revision_id is None:
            evidence["final_text_tail"] = final_text[-500:]
        evidence["status"] = "passed" if all(evidence["checks"].values()) else "failed"
    except Exception as exc:
        evidence.update(status="failed", failure_type=type(exc).__name__, failure=str(exc))
    finally:
        # 失败/超时留下的非终态 Run 先取消（仅污染隔离库，但照先例收尾）。
        if composition is not None and handle is not None and not terminal:
            try:
                await composition.deps.harness.cancel_run(handle.run_id, actor)
            except Exception:  # 收尾尽力而为；不覆盖主失败原因
                pass
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            if composition is not None and http_client is not None:
                await close_dev_composition_async(composition, http_client)
        finally:
            print(json.dumps({"evidence": str(path), "status": evidence.get("status")},
                             ensure_ascii=False))
    return 0 if evidence["status"] == "passed" else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="真实执行（消耗模型额度，隔离库）")
    args = parser.parse_args()
    if not args.execute:
        parser.print_help()
        raise SystemExit(2)
    raise SystemExit(asyncio.run(smoke()))
