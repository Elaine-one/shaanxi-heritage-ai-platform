"""Zero-network subprocess worker for real process-death recovery tests only."""
import argparse
import asyncio
import json
from pathlib import Path
import sys

# Record startup separately from the graph boundary; import failure/slow cold
# startup must not be misdiagnosed as a tool/checkpoint deadlock.
_root_index = sys.argv.index("--root")+1 if "--root" in sys.argv else None
if __name__ == "__main__" and _root_index is not None:
    (Path(sys.argv[_root_index]) / "worker-boot").write_text("imports", encoding="utf-8")

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from Agent.core.contracts import ContextOutput, InMemoryRuntimeEventStore, ToolDescriptor, for_testing
from Agent.runtime import ControlledLoop, RuntimeEventProjector, ToolExecutor
from Agent.runtime.checkpoint_journal import SqliteToolExecutionJournal
from Agent.runtime.errors import HarnessRuntimeError
from Agent.runtime.model import ModelResponse, ToolCallRequest
from Agent.runtime.tools import AsyncTool


def fixture_descriptors():
    return (
        ToolDescriptor(name="write_once", description="受控非幂等写入", input_schema={"type": "object"},
            timeout_seconds=240, idempotent=False, mutation_scope="counter", permission_required="write"),
        ToolDescriptor(name="lookup", description="受控可恢复读取", input_schema={"type": "object"},
            timeout_seconds=240, idempotent=True, recovery_safe=True),
    )


async def work(root, *, restore, unknown_write=False, output="result.json", deny_write=False,
               run_id="recovery-run", thread_id="recovery-thread", actor="owner"):
    root = Path(root)
    (root / "worker-boot").write_text("graph", encoding="utf-8")
    path = str(root / "execution.db")
    counter = root / "counter.json"
    ready = root / "ready"
    calls = []

    class Journal(SqliteToolExecutionJournal):
        async def finish(self, key, **kwargs):
            await super().finish(key, **kwargs)
            if key[2] == "write":
                ready.write_text("completed_write", encoding="utf-8")

    journal = Journal(path)
    class Model:
        async def step(self, request):
            calls.append(request.context_mode)
            if request.context_mode == "isolated":
                return ModelResponse(content='{"verdict":"consistent","conflicts":[],"core_support":[]}', token_usage=11)
            if request.pending_tool_results:
                assert request.pending_tool_results[0].tool_call_id == "write"
                if deny_write:
                    assert request.pending_tool_results[0].error_code.value == "THREAD_FORBIDDEN"
                    assert request.pending_tool_results[0].content is None
                return ModelResponse(content="已恢复工具轮", done=True, token_usage=7)
            if restore:
                raise AssertionError("已提交的模型提案不得重新执行")
            tools = [ToolCallRequest("write", "write_once", {})]
            if not unknown_write:
                tools.append(ToolCallRequest("read", "lookup", {}))
            return ModelResponse(tool_calls=tools, token_usage=3,
                                 continuation={"reasoning_content": "fixture-private-continuation"})

    async def write(*, execution_context):
        value = json.loads(counter.read_text(encoding="utf-8")) if counter.exists() else 0
        counter.write_text(json.dumps(value+1), encoding="utf-8")
        if unknown_write:
            ready.write_text("unknown_write", encoding="utf-8")
            await asyncio.Event().wait()
        review = await execution_context["_bounded_review_gateway"].review({})
        assert review["status"] == "ok"
        return {"committed_counter": value+1}

    async def read():
        if not restore:
            await asyncio.Event().wait()
        return {"source": "synthetic", "read_after_restart": True}

    write_descriptor, read_descriptor = fixture_descriptors()
    from Agent.runtime.tools import InMemoryPermissionProvider
    executor = ToolExecutor([AsyncTool(write_descriptor, write), AsyncTool(read_descriptor, read)],
        default_timeout_seconds=240, permission_provider=InMemoryPermissionProvider({actor: [] if deny_write else ["write"]}))
    evidence = {}
    try:
        async with AsyncSqliteSaver.from_conn_string(path) as saver:
            loop = ControlledLoop(model=Model(), executor=executor,
                projector=RuntimeEventProjector(InMemoryRuntimeEventStore()), limits=for_testing(),
                is_cancelled=lambda: False, actor_user_id=actor, checkpointer=saver, tool_journal=journal)
            result = await loop.run(run_id=run_id, thread_id=thread_id, user_input="初始指令",
                restore_tool_round=restore, context=ContextOutput(thread_id=thread_id, sections=[], total_tokens=0))
            evidence = dict(status=result.status.value, total_tokens=result.total_tokens,
                model_steps=result.model_steps, tool_rounds=result.tool_rounds,
                error_reason=(result.error.error.details or {}).get("reason") if result.error else None,
                calls=calls, counter=json.loads(counter.read_text(encoding="utf-8")))
    except HarnessRuntimeError as error:
        evidence = dict(status="refused", reason=(error.error.details or {}).get("reason"), calls=calls)
    finally:
        await journal.aclose()
        (root / output).write_text(json.dumps(evidence, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True)
    parser.add_argument("--restore", action="store_true")
    parser.add_argument("--unknown-write", action="store_true")
    parser.add_argument("--deny-write", action="store_true")
    parser.add_argument("--output", default="result.json")
    parser.add_argument("--run-id", default="recovery-run")
    parser.add_argument("--thread-id", default="recovery-thread")
    parser.add_argument("--actor", default="owner")
    args = parser.parse_args()
    asyncio.run(work(args.root, restore=args.restore, unknown_write=args.unknown_write,
        output=args.output, deny_write=args.deny_write, run_id=args.run_id, thread_id=args.thread_id, actor=args.actor))
