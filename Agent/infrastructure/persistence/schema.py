# -*- coding: utf-8 -*-
"""canonical 持久化 schema 治理。

- 版本化迁移：``schema_migrations`` 表记录已应用版本；幂等（已应用即跳过）；
  已应用的版本定义不可事后改写——历史库可能已按旧定义建表，改写会让同一
  版本号在不同环境产生不同 schema；后续变更一律新增版本；
- 前向安全分层：
  * 「仅建表」迁移：语句只允许 ``CREATE TABLE`` / ``CREATE INDEX`` /
    ``CREATE UNIQUE INDEX`` 开头，禁止 DROP/TRUNCATE/ALTER/RENAME/DELETE/
    UPDATE/INSERT；
  * 「受限非破坏性加列」迁移：只允许单一动作形态
    ``ALTER TABLE <表> ADD COLUMN <列> <定义>``（无逗号、无第二动作、禁词
    同上），其余任何 ALTER 形态一律拒绝；
- 不自动 drop/truncate/重建/回退任何表；不伪造迁移账目；
- 列已存在时的兼容 guard：迁移可声明「执行前若某列已存在则跳过语句、
  仍如实落账」（``_SKIP_IF_COLUMN_EXISTS``）——用于旧库经人工对齐补列的
  场景；此检查只确认列存在，列定义一致性须另行核对。查询以 ``DATABASE()``
  限定当前连接库，绝不跨库探测；
- 无跨库外键（镜像 InMemory 语义：所有权校验在 repository 层完成）。

JSON 列统一 ``json.dumps(..., ensure_ascii=False)`` 序列化（写侧由各 store
负责；本模块只含 DDL 与迁移执行）。
"""

from __future__ import annotations

import re

from .connection import PersistenceConnectionPool

__all__ = ["MIGRATIONS", "SchemaMigrator", "SchemaMigrationError"]


class SchemaMigrationError(Exception):
    """迁移语句不前向安全或执行失败。"""


# 每个迁移是一组前向安全的 DDL 语句（v1 类仅建表；后续版本允许受控
# 单一动作 ADD COLUMN，见 _assert_forward_safe 分层规则）。
# 版本号从 1 起单调递增；已应用版本的定义不可事后改写；语句按列表顺序执行。
MIGRATIONS: list[tuple[int, list[str]]] = [
    (
        1,
        [
            # 六类 owner 之 1：Thread metadata
            """
            CREATE TABLE threads (
                thread_id VARCHAR(64) NOT NULL,
                user_id VARCHAR(255) NOT NULL,
                created_at VARCHAR(64) NOT NULL,
                updated_at VARCHAR(64) NOT NULL,
                status VARCHAR(32) NOT NULL,
                deleted_at VARCHAR(64) NULL,
                display_metadata JSON NOT NULL,
                current_run_summary JSON NULL,
                PRIMARY KEY (thread_id),
                KEY idx_threads_user (user_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
            """,
            # 六类 owner 之 2：Full Transcript（append-only 审计真相）。
            # v1 原始语义（已应用版本定义不可事后改写）；created_at 补列
            # 由 v2 受限非破坏性迁移完成，见下方版本 2。
            """
            CREATE TABLE transcript_messages (
                thread_id VARCHAR(64) NOT NULL,
                sequence INT NOT NULL,
                message_id VARCHAR(64) NOT NULL,
                role VARCHAR(32) NOT NULL,
                content TEXT NULL,
                structured_content JSON NULL,
                run_id VARCHAR(64) NULL,
                provenance JSON NULL,
                PRIMARY KEY (thread_id, sequence),
                UNIQUE KEY uq_transcript_message (thread_id, message_id),
                KEY idx_transcript_message_id (message_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
            """,
            # 六类 owner 之 3：Recovery State（checkpointed continuation）
            """
            CREATE TABLE recovery_checkpoints (
                thread_id VARCHAR(64) NOT NULL,
                version_no INT NOT NULL,
                version VARCHAR(64) NOT NULL,
                state JSON NOT NULL,
                created_at VARCHAR(64) NOT NULL,
                PRIMARY KEY (thread_id, version_no)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
            """,
            # 六类 owner 之 4：Runtime Event（Run 内单调 event_id）
            """
            CREATE TABLE runtime_events (
                run_id VARCHAR(64) NOT NULL,
                event_id INT NOT NULL,
                thread_id VARCHAR(64) NOT NULL,
                type VARCHAR(32) NOT NULL,
                timestamp VARCHAR(64) NOT NULL,
                payload JSON NOT NULL,
                correlation_id VARCHAR(128) NULL,
                PRIMARY KEY (run_id, event_id),
                KEY idx_events_thread (thread_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
            """,
            # 六类 owner 之 5：Plan 聚合 + Revision 历史
            """
            CREATE TABLE plans (
                plan_id VARCHAR(64) NOT NULL,
                thread_id VARCHAR(64) NOT NULL,
                owner_user_id VARCHAR(255) NOT NULL,
                committed_revision_id VARCHAR(64) NULL,
                candidate_revision_id VARCHAR(64) NULL,
                PRIMARY KEY (plan_id),
                KEY idx_plans_thread (thread_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
            """,
            """
            CREATE TABLE plan_revisions (
                revision_id VARCHAR(64) NOT NULL,
                plan_id VARCHAR(64) NOT NULL,
                thread_id VARCHAR(64) NOT NULL,
                based_on_revision_id VARCHAR(64) NULL,
                payload JSON NOT NULL,
                status VARCHAR(32) NOT NULL,
                created_by_user_id VARCHAR(255) NOT NULL,
                created_at VARCHAR(64) NOT NULL,
                committed_at VARCHAR(64) NULL,
                PRIMARY KEY (revision_id),
                KEY idx_revisions_plan (plan_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
            """,
            # 六类 owner 之 6：Artifact（绑定不可变 Revision）
            """
            CREATE TABLE artifacts (
                artifact_id VARCHAR(64) NOT NULL,
                revision_id VARCHAR(64) NOT NULL,
                plan_id VARCHAR(64) NOT NULL,
                thread_id VARCHAR(64) NOT NULL,
                owner_user_id VARCHAR(255) NOT NULL,
                format VARCHAR(32) NOT NULL,
                status VARCHAR(32) NOT NULL,
                request_parameters JSON NOT NULL,
                metadata JSON NULL,
                error_summary TEXT NULL,
                created_at VARCHAR(64) NOT NULL,
                updated_at VARCHAR(64) NOT NULL,
                PRIMARY KEY (artifact_id),
                UNIQUE KEY uq_artifact_revision_format (revision_id, format)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
            """,
        ],
    ),
    (
        2,
        [
            # v2（受限非破坏性加列）：Transcript 是无损审计真相源，
            # TranscriptMessage.created_at（消息真实创建时间）必须持久化，
            # 否则读回时会被重建为回读时刻，违反 D-16 往返语义。
            # 仅追加可空列，不改写、不删除任何既有数据。
            """
            ALTER TABLE transcript_messages
                ADD COLUMN created_at VARCHAR(64) NULL AFTER provenance
            """,
        ],
    ),
    (
        3,
        [
            # v3（仅建表）：Run 生命周期持久化 owner（B07-C2 持久化 Harness）。
            # 只保存正式定义的 Run 元数据：canonical ID、状态（§5 状态机词表）、
            # 时间、关联 Thread/User、pending interaction（§6 正式可序列化
            # schema）与终态错误摘要；不保存完整 Transcript（Transcript 归
            # transcript_messages）、HTTP request、auth object、service client、
            # raw SSE、模型/工具对象——不产生第二真相源。
            # pending_interaction 为 NULL（无交互）/ §6 InteractionRequest 的
            # JSON 序列化（model_dump(mode="json")）；恢复按 interaction_id
            # 精确参数化查询。
            """
            CREATE TABLE runs (
                run_id VARCHAR(64) NOT NULL,
                thread_id VARCHAR(64) NOT NULL,
                user_id VARCHAR(255) NOT NULL,
                status VARCHAR(32) NOT NULL,
                created_at VARCHAR(64) NOT NULL,
                updated_at VARCHAR(64) NOT NULL,
                pending_interaction JSON NULL,
                error_code VARCHAR(64) NULL,
                error_message TEXT NULL,
                PRIMARY KEY (run_id),
                KEY idx_runs_thread_status (thread_id, status),
                KEY idx_runs_user (user_id),
                KEY idx_runs_thread_created (thread_id, created_at)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
            """,
        ],
    ),
    (
        4,
        [
            # v4（受限非破坏性加列）：执行租约令牌列，记录 Thread 的执行占用，
            # 与 status 业务状态是两个维度。Run 行落 terminal（含被另一实例
            # 取消）后业务状态不再占用，但持有执行租约的原执行 task 未收敛前，
            # 同 Thread 不得放行新 Run；否则跨实例取消会让两个执行同时进入
            # 同一 Thread。仅追加可空列，不改写、不删除任何既有数据（存量行
            # 租约为 NULL，语义与升级前等价）。
            """
            ALTER TABLE runs
                ADD COLUMN execution_token VARCHAR(64) NULL AFTER error_message
            """,
        ],
    ),
    (
        5,
        [
            # v5（仅建表）：知识语料版本管理元数据 owner（B07-C5.4）。
            # 真相源分工：本组表只存 corpus/revision **元数据与发布指针**
            # （ID、状态、清单 hash、chunk/doc 计数、collection 名、时间、
            # 失败摘要）；chunk 正文与 embedding 唯一存于独立知识索引
            # （AGENT_KB_PERSIST_DIR 下 per-revision collection）——本表
            # 不存任何正文副本，不构成与索引的第二真相源。
            # kb_revisions.collection_name 全库唯一：collection 与 revision
            # 一一对应，杜绝不同 corpus/revision 混写同一 collection。
            """
            CREATE TABLE kb_corpora (
                corpus_id VARCHAR(48) NOT NULL,
                title VARCHAR(255) NOT NULL,
                description TEXT NULL,
                created_at VARCHAR(64) NOT NULL,
                updated_at VARCHAR(64) NOT NULL,
                PRIMARY KEY (corpus_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
            """,
            """
            CREATE TABLE kb_revisions (
                revision_id VARCHAR(48) NOT NULL,
                corpus_id VARCHAR(48) NOT NULL,
                status VARCHAR(32) NOT NULL,
                source_manifest_hash CHAR(64) NOT NULL,
                document_count INT NULL,
                chunk_count INT NULL,
                collection_name VARCHAR(64) NOT NULL,
                error_summary TEXT NULL,
                created_at VARCHAR(64) NOT NULL,
                updated_at VARCHAR(64) NOT NULL,
                PRIMARY KEY (revision_id),
                KEY idx_kb_revisions_corpus_status (corpus_id, status),
                UNIQUE KEY uq_kb_revision_collection (collection_name)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
            """,
            """
            CREATE TABLE kb_publications (
                corpus_id VARCHAR(48) NOT NULL,
                active_revision_id VARCHAR(48) NOT NULL,
                published_at VARCHAR(64) NOT NULL,
                PRIMARY KEY (corpus_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
            """,
        ],
    ),
    (
        6,
        [
            # v6（仅建表）：交互式非遗旅行规划的 PlanningDraft owner
            # （B07-C10）。Plan/Revision 是不可变历史 + candidate 单活 +
            # Artifact 绑定语义，无法安全承载 COLLECTING→READY 的渐进
            # 对话草稿，故新增独立 owner 表；thread_id 全库唯一支撑
            # create-or-get 幂等（每 Thread 至多一份草稿）。requirements/
            # manual_heritage_ids/favorite_snapshot 均为 allow-list 投影
            # JSON：不含用户名、邮箱、Cookie、会话或完整收藏业务行。
            """
            CREATE TABLE planning_drafts (
                draft_id VARCHAR(64) NOT NULL,
                thread_id VARCHAR(64) NOT NULL,
                actor_user_id VARCHAR(255) NOT NULL,
                status VARCHAR(32) NOT NULL,
                requirements JSON NOT NULL,
                manual_preferences JSON NOT NULL,
                favorite_snapshot JSON NOT NULL,
                version BIGINT NOT NULL,
                created_at VARCHAR(64) NOT NULL,
                updated_at VARCHAR(64) NOT NULL,
                PRIMARY KEY (draft_id),
                UNIQUE KEY uq_planning_draft_thread (thread_id),
                KEY idx_planning_drafts_actor (actor_user_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
            """,
        ],
    ),
    (
        7,
        [
            # v7（受限非破坏性加列）：Run 种类列（B07-C11-E）。"开始生成
            # 路线"复用 canonical Run 生命周期（不另造脱离 Run 的后台任务
            # 系统）；``run_kind`` 区分生成 Run 与普通对话 Run（存量行
            # NULL = 对话语义，与升级前行为等价），支撑"最近一次生成
            # Run"的精确查询与刷新后状态恢复。仅追加可空列，不改写、
            # 不删除任何既有数据。
            """
            ALTER TABLE runs
                ADD COLUMN run_kind VARCHAR(32) NULL AFTER execution_token
            """,
        ],
    ),
    (
        8,
        [
            # v8（受限非破坏性加列）：Artifact 正文列（B07-C14）。HTML
            # 报告由最终确认动作在同一事务内渲染落库（渲染失败整体回滚）；
            # 正文唯一存于本列，不进入 plan_revisions.payload（payload 仍
            # 只承载结构化行程事实）。存量行 NULL = 无正文（与升级前等价：
            # 占位 artifact 读取正文统一 404）。renderer/template 版本记入
            # 既有 metadata JSON，不另立列。仅追加可空列，不改写、不删除
            # 任何既有数据。
            """
            ALTER TABLE artifacts
                ADD COLUMN content MEDIUMTEXT NULL AFTER metadata
            """,
        ],
    ),
    (
        9,
        [
            # v9（仅建表）：候选裁决审计 owner（B07-C16 D-5；C13 D-3 承接）。
            # accept/finalize/discard 三动作成功后的 append-only 审计索引
            # （失败动作零记录——不伪造审计事实）；裁决权威事实仍是
            # plan/revision 行，本表只回答"谁在何时对哪个候选做了什么
            # 裁决"。audit_id AUTO_INCREMENT 为插入序权威锚点；不含用户
            # 敏感字段与异常正文。
            """
            CREATE TABLE candidate_audit (
                audit_id BIGINT NOT NULL AUTO_INCREMENT,
                action VARCHAR(32) NOT NULL,
                actor_user_id VARCHAR(255) NOT NULL,
                draft_id VARCHAR(64) NOT NULL,
                revision_id VARCHAR(64) NOT NULL,
                plan_id VARCHAR(64) NOT NULL,
                draft_version BIGINT NOT NULL,
                result VARCHAR(32) NOT NULL,
                created_at VARCHAR(64) NOT NULL,
                PRIMARY KEY (audit_id),
                KEY idx_candidate_audit_draft (draft_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
            """,
        ],
    ),
    (
        10,
        [
            # C53：Thread/owner scoped actual read-tool results for on-demand
            # cross-Run research. This is private agent context, never Transcript.
            """
            CREATE TABLE thread_research_records (
                record_id VARCHAR(64) NOT NULL,
                thread_id VARCHAR(64) NOT NULL,
                owner_user_id VARCHAR(255) NOT NULL,
                run_id VARCHAR(64) NOT NULL,
                tool_name VARCHAR(128) NOT NULL,
                queried_at VARCHAR(64) NOT NULL,
                query JSON NOT NULL,
                result JSON NOT NULL,
                PRIMARY KEY (record_id),
                KEY idx_thread_research_thread_time (thread_id, owner_user_id, queried_at)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
            """,
        ],
    ),
    (11, ["ALTER TABLE plans ADD COLUMN working_revision_id VARCHAR(64) NULL"]),
    (12, ["ALTER TABLE plans ADD COLUMN latest_report_id VARCHAR(64) NULL"]),
    (13, ["""
        CREATE TABLE IF NOT EXISTS report_operations (
            operation_id VARCHAR(64) NOT NULL PRIMARY KEY,
            owner_user_id VARCHAR(255) NOT NULL,
            thread_id VARCHAR(64) NOT NULL,
            plan_id VARCHAR(64) NOT NULL,
            request_key VARCHAR(128) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
            source_revision_id VARCHAR(64) NOT NULL,
            requirements_version BIGINT NOT NULL,
            expected_latest_report_id VARCHAR(64) NULL,
            input_fingerprint CHAR(64) NOT NULL,
            goal JSON NOT NULL,
            run_id VARCHAR(64) NULL,
            execution_token VARCHAR(64) NULL,
            status VARCHAR(32) NOT NULL,
            assessment VARCHAR(32) NULL,
            result_artifact_id VARCHAR(64) NULL,
            reason_code VARCHAR(64) NULL,
            supersedes_operation_id VARCHAR(64) NULL,
            created_at VARCHAR(64) NOT NULL,
            updated_at VARCHAR(64) NOT NULL,
            UNIQUE KEY uq_report_request (owner_user_id, thread_id, request_key),
            KEY idx_report_thread (thread_id, owner_user_id, created_at),
            KEY idx_report_plan (plan_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
    """]),
    (14, ["ALTER TABLE artifacts ADD COLUMN operation_id VARCHAR(64) NULL"]),
    (15, ["ALTER TABLE artifacts ADD COLUMN report_version BIGINT NULL"]),
    (16, ["CREATE UNIQUE INDEX uq_artifact_operation_format ON artifacts (operation_id, format)"]),
    (17, ["CREATE UNIQUE INDEX uq_artifact_plan_report_version ON artifacts (plan_id, report_version, format)"]),
    (18, ["ALTER TABLE artifacts DROP INDEX uq_artifact_revision_format"]),
    (19, ["ALTER TABLE report_operations ADD COLUMN requirements_snapshot JSON NULL"]),
    # C71 §7 独立语义审阅：审阅冲突次数跨进程持久，保证"最多一次有界修正"
    # 在崩溃/恢复后仍成立（不靠内存计数）。
    (20, ["ALTER TABLE report_operations ADD COLUMN review_state JSON NULL"]),
    # C71 D2：UI 动作先建操作、后由模型声明目标。pending 表示"任务已激活、
    # 核心目标尚未形成"；formed 后冻结。历史操作按既有语义视为已形成。
    (21, ["ALTER TABLE report_operations ADD COLUMN goal_state VARCHAR(16) NOT NULL DEFAULT 'formed'"]),
    (22, ["""
        CREATE TABLE conversation_summaries (
            summary_id VARCHAR(64) NOT NULL PRIMARY KEY,
            thread_id VARCHAR(64) NOT NULL,
            owner_user_id VARCHAR(128) NOT NULL,
            through_sequence INT NOT NULL,
            payload JSON NOT NULL,
            created_at VARCHAR(64) NOT NULL,
            KEY idx_conversation_summary_thread (thread_id, through_sequence)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
        """, """
        CREATE TABLE conversation_summary_heads (
            thread_id VARCHAR(64) NOT NULL PRIMARY KEY,
            summary_id VARCHAR(64) NOT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
        """]),
    (23, ["ALTER TABLE transcript_messages MODIFY COLUMN content MEDIUMTEXT NULL"]),
    (24, ["ALTER TABLE runs ADD COLUMN completion_event TEXT NULL"]),
    (25, ["ALTER TABLE runtime_events ADD COLUMN completion_key TINYINT NULL"]),
    (26, ["CREATE UNIQUE INDEX uq_runtime_completion ON runtime_events (run_id, completion_key)"]),
    (27, ["""
        CREATE TABLE IF NOT EXISTS execution_archive_heads (
            run_id VARCHAR(64) NOT NULL PRIMARY KEY,
            thread_id VARCHAR(64) NOT NULL,
            actor_user_id VARCHAR(255) NOT NULL,
            entry_count INT NOT NULL,
            head_digest CHAR(64) NOT NULL,
            KEY idx_execution_archive_thread (thread_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
    """, """
        CREATE TABLE IF NOT EXISTS execution_archive_entries (
            run_id VARCHAR(64) NOT NULL,
            entry_index INT NOT NULL,
            body MEDIUMTEXT NOT NULL,
            entry_digest CHAR(64) NOT NULL,
            prefix_digest CHAR(64) NOT NULL,
            PRIMARY KEY (run_id,entry_index)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
    """]),
    (28, ["""
        CREATE TABLE IF NOT EXISTS run_retirements (
            run_id VARCHAR(64) NOT NULL PRIMARY KEY,
            retirement_id VARCHAR(64) NOT NULL,
            thread_id VARCHAR(64) NOT NULL,
            actor_user_id VARCHAR(255) NOT NULL,
            proof_digest CHAR(64) NOT NULL,
            binding_digest CHAR(64) NOT NULL,
            phase VARCHAR(16) NOT NULL,
            proof JSON NOT NULL,
            checkpoint_rows INT NULL,
            write_rows INT NULL,
            tool_receipts INT NULL,
            stage_receipts INT NULL,
            created_at VARCHAR(64) NOT NULL,
            completed_at VARCHAR(64) NULL,
            UNIQUE KEY uq_run_retirement_id (retirement_id),
            KEY idx_run_retirements_thread (thread_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
    """]),
    (29, ["""
        CREATE TABLE IF NOT EXISTS thread_deletions (
            thread_id VARCHAR(64) NOT NULL PRIMARY KEY,
            deletion_id VARCHAR(64) NOT NULL,
            user_id VARCHAR(255) NOT NULL,
            phase VARCHAR(16) NOT NULL,
            steps JSON NOT NULL,
            blocked_reason VARCHAR(64) NULL,
            created_at VARCHAR(64) NOT NULL,
            updated_at VARCHAR(64) NOT NULL,
            completed_at VARCHAR(64) NULL,
            KEY idx_thread_deletions_phase (phase)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
    """]),
    # D-38: current steps separated from cumulative counts and historical failures.
    (30, ["ALTER TABLE thread_deletions ADD COLUMN counts JSON NULL AFTER steps"]),
    (31, ["ALTER TABLE thread_deletions ADD COLUMN failures JSON NULL AFTER counts"]),
    (32, ["ALTER TABLE thread_deletions ADD COLUMN attempts INT NULL AFTER failures"]),
    # D-39: the durable work scope must outlive the Run rows it describes;
    # unknowable historical counts are listed instead of being written as 0.
    (33, ["ALTER TABLE thread_deletions ADD COLUMN manifest JSON NULL AFTER attempts"]),
    (34, ["ALTER TABLE thread_deletions ADD COLUMN unknown_counts JSON NULL AFTER manifest"]),
    # D-39 boundary closure: the manifest parser's 512-id bound is a page
    # bound, not a legal-Thread limit. New scopes live in a bounded per-Run
    # detail table; ``scope_kind='detail'`` marks that authority.
    (35, ["ALTER TABLE thread_deletions ADD COLUMN scope_kind VARCHAR(16) NULL AFTER unknown_counts"]),
    (36, ["""
        CREATE TABLE IF NOT EXISTS thread_deletion_runs (
            thread_id VARCHAR(64) NOT NULL,
            run_id VARCHAR(64) NOT NULL,
            ordinal INT NOT NULL,
            state VARCHAR(16) NOT NULL,
            site_rows INT NULL,
            retirement_markers INT NULL,
            stage_unknown INT NULL,
            tool_unknown INT NULL,
            counts_known TINYINT NULL,
            updated_at VARCHAR(64) NOT NULL,
            PRIMARY KEY (thread_id, run_id),
            KEY idx_thread_deletion_runs_scope (thread_id, ordinal, run_id),
            KEY idx_thread_deletion_runs_state (thread_id, state)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
    """]),
    # T2-9：跨 Thread 持久执行计数（任务卡）。四个计数四类上限（上限值为 0
    # 表示不启用，见 AGENT_THREAD_MAX_*）；计数随 Run 终态在 transition 的
    # 同一事务内累加（waiting 分支不结算——挂起→恢复不得重复累加）。
    # 无 TTL：上限即护栏，开新会话即重置。
    (37, ["""
        CREATE TABLE IF NOT EXISTS thread_execution_counters (
            thread_id VARCHAR(64) NOT NULL,
            model_steps BIGINT NOT NULL DEFAULT 0,
            tool_rounds BIGINT NOT NULL DEFAULT 0,
            interaction_rounds BIGINT NOT NULL DEFAULT 0,
            question_count BIGINT NOT NULL DEFAULT 0,
            updated_at VARCHAR(64) NOT NULL,
            PRIMARY KEY (thread_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
    """]),
]

# 列已存在兼容 guard：版本 → (表名, 列名)。
# 该版本执行前若此列已存在（如旧库经一次性人工对齐补列），跳过本版本
# 语句执行、仍如实落账——最终 schema 状态与正常执行等价；查询以
# DATABASE() 限定当前连接库。guard 只用于幂等兼容，不放宽前向安全断言。
_SKIP_IF_COLUMN_EXISTS: dict[int, tuple[str, str]] = {
    2: ("transcript_messages", "created_at"),
    4: ("runs", "execution_token"),
    7: ("runs", "run_kind"),
    8: ("artifacts", "content"),
    11: ("plans", "working_revision_id"),
    12: ("plans", "latest_report_id"),
    14: ("artifacts", "operation_id"),
    15: ("artifacts", "report_version"),
    19: ("report_operations", "requirements_snapshot"),
    20: ("report_operations", "review_state"),
    21: ("report_operations", "goal_state"),
    24: ("runs", "completion_event"),
    25: ("runtime_events", "completion_key"),
    30: ("thread_deletions", "counts"),
    31: ("thread_deletions", "failures"),
    32: ("thread_deletions", "attempts"),
    33: ("thread_deletions", "manifest"),
    34: ("thread_deletions", "unknown_counts"),
    35: ("thread_deletions", "scope_kind"),
}

_INDEX_GUARDS = {
    16: ("artifacts", "uq_artifact_operation_format", True),
    17: ("artifacts", "uq_artifact_plan_report_version", True),
    18: ("artifacts", "uq_artifact_revision_format", False),
    26: ("runtime_events", "uq_runtime_completion", True),
}
_C71_REPLACED_CONSTRAINT = "ALTER TABLE ARTIFACTS DROP INDEX UQ_ARTIFACT_REVISION_FORMAT"
_TRANSCRIPT_CAPACITY_WIDENING = "ALTER TABLE TRANSCRIPT_MESSAGES MODIFY COLUMN CONTENT MEDIUMTEXT NULL"

_ALLOWED_PREFIXES = ("CREATE TABLE", "CREATE INDEX", "CREATE UNIQUE INDEX")
# 禁词按独立词匹配（\b 词边界），避免误伤 DELETED_AT / UPDATED_AT 等列名。
# ALTER 不在通用禁词表：它由下方受控「单一动作加列」形态单独放行。
_FORBIDDEN_PATTERN = re.compile(
    r"\b(DROP|TRUNCATE|RENAME|DELETE|UPDATE|INSERT)\b"
)
# 受控加列形态：ALTER TABLE <表> ADD COLUMN <列> <定义>（表/列名限定字符）
_ADD_COLUMN_SHAPE = re.compile(
    r"^ALTER TABLE ([A-Z0-9_]+) ADD COLUMN ([A-Z0-9_]+) (.+)$"
)
# 受控加列语句中额外禁止的结构字符：逗号（多动作分隔）、分号（语句拼接）
_ADD_COLUMN_FORBIDDEN_CHARS = (",", ";")


def _assert_forward_safe(statements: list[str]) -> None:
    for stmt in statements:
        normalized = " ".join(stmt.split()).upper()
        if normalized in {_C71_REPLACED_CONSTRAINT, _TRANSCRIPT_CAPACITY_WIDENING}:
            continue  # C71 reviewed constraint replacement; no general DROP permission
        if normalized.startswith(_ALLOWED_PREFIXES):
            _assert_no_forbidden_tokens(normalized)
            continue
        if normalized.startswith("ALTER TABLE"):
            _assert_restricted_add_column(normalized)
            continue
        raise SchemaMigrationError(
            "迁移语句必须以 CREATE TABLE/INDEX 或受控 ADD COLUMN 开头"
            "（前向安全），"
            f"收到: {normalized[:40]}…"
        )


def _assert_no_forbidden_tokens(normalized: str) -> None:
    match = _FORBIDDEN_PATTERN.search(normalized)
    if match:
        raise SchemaMigrationError(
            f"迁移语句含禁止词 {match.group(0)}（前向安全边界）"
        )


def _assert_restricted_add_column(normalized: str) -> None:
    """只放行单一动作的 ADD COLUMN；其余任何 ALTER 形态一律拒绝。"""
    if not _ADD_COLUMN_SHAPE.match(normalized):
        raise SchemaMigrationError(
            "ALTER 仅允许单一动作形态 "
            "'ALTER TABLE <表> ADD COLUMN <列> <定义>'（前向安全），"
            f"收到: {normalized[:60]}…"
        )
    for char in _ADD_COLUMN_FORBIDDEN_CHARS:
        if char in normalized:
            raise SchemaMigrationError(
                f"受控加列语句不得含 {char!r}"
                "（禁止多动作/多语句；前向安全边界）"
            )
    _assert_no_forbidden_tokens(normalized)


class SchemaMigrator:
    """版本化 schema 迁移执行器（幂等、只进不退）。"""

    def __init__(self, pool: PersistenceConnectionPool) -> None:
        self._pool = pool

    def _ensure_history_table(self) -> None:
        with self._pool.transaction() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INT NOT NULL,
                    applied_at VARCHAR(64) NOT NULL,
                    PRIMARY KEY (version)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                COLLATE=utf8mb4_0900_ai_ci
                """
            )

    def applied_versions(self) -> list[int]:
        with self._pool.transaction() as cur:
            cur.execute("SELECT version FROM schema_migrations ORDER BY version")
            return [int(row[0]) for row in cur.fetchall()]

    def pending(self) -> list[int]:
        applied = set(self.applied_versions())
        return [v for v, _ in MIGRATIONS if v not in applied]

    def _column_exists(self, cur, table: str, column: str) -> bool:
        """只查当前连接库（DATABASE()），绝不跨库探测。"""
        cur.execute(
            "SELECT COUNT(*) FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s "
            "AND COLUMN_NAME = %s",
            (table, column),
        )
        row = cur.fetchone()
        return bool(row and int(row[0]) > 0)

    def apply_pending(self) -> list[int]:
        """应用全部未执行迁移（幂等；重复调用无副作用）。

        已应用版本幂等跳过；声明了列 guard 的版本，若目标列已存在
        （如旧库经一次性人工对齐补列）则跳过本版本语句、仍如实落账
        ——最终 schema 状态与正常执行等价，不伪造、不回退任何版本。
        """
        self._ensure_history_table()
        applied: list[int] = []
        for version, statements in MIGRATIONS:
            _assert_forward_safe(statements)
            with self._pool.transaction() as cur:
                cur.execute(
                    "SELECT version FROM schema_migrations WHERE version = %s",
                    (version,),
                )
                if cur.fetchone():
                    continue  # 已应用：幂等跳过
                skip_statements = False
                if version in _SKIP_IF_COLUMN_EXISTS:
                    table, column = _SKIP_IF_COLUMN_EXISTS[version]
                    skip_statements = self._column_exists(cur, table, column)
                if version in _INDEX_GUARDS:
                    table, index, skip_when_exists = _INDEX_GUARDS[version]
                    cur.execute("SELECT COUNT(*) FROM information_schema.STATISTICS "
                                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND INDEX_NAME=%s",
                                (table, index))
                    index_row = cur.fetchone()
                    exists = bool(index_row and index_row[0])
                    skip_statements = exists == skip_when_exists
                if not skip_statements:
                    for stmt in statements:
                        cur.execute(stmt)
                cur.execute(
                    "INSERT INTO schema_migrations (version, applied_at) "
                    "VALUES (%s, UTC_TIMESTAMP(6))",
                    (version,),
                )
            applied.append(version)
        return applied
