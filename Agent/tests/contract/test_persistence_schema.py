# -*- coding: utf-8 -*-
"""canonical 持久化 schema 治理契约测试。

覆盖：迁移版本化与幂等、前向安全分层静态断言（v1 类仅建表；后续版本只允许
受控单一动作 ADD COLUMN；禁止 DROP/TRUNCATE/多动作/多语句）、v1 原始语义
锁定（已应用版本定义不可事后改写）、迁移路径（空库全量 / 历史 v1 升级 /
已有 [1,2] 库升级 v3+v4+v5 / 已补列兼容 / 重复执行幂等）、表齐备、无跨库
外键声明、v4 执行租约加列（runs.execution_token）、v5 kb 语料三表。
使用 FakePool（记录执行语句，不连 MySQL）。
"""

import pytest

from Agent.infrastructure.persistence import (
    MIGRATIONS,
    SchemaMigrationError,
    SchemaMigrator,
)
from Agent.infrastructure.persistence.schema import (
    _RETIRED_SCHEMA_CLEANUPS,
    _assert_forward_safe,
    _assert_restricted_add_column,
)


class FakeCursor:
    def __init__(self, state):
        self._state = state
        self._result = []

    def execute(self, sql, params=None):
        self._state["statements"].append(" ".join(sql.split()))
        normalized = " ".join(sql.split()).upper()
        # 注意：normalized 已大写化，占位符匹配用 %S（v1 单版本时代
        # 精确分支从未命中、由泛化分支兜底的缺陷在多版本下会误跳过
        # 未应用版本——已修正为显式精确分支优先）
        if "FROM SCHEMA_MIGRATIONS WHERE VERSION = %S" in normalized:
            # 精确版本查询：仅当该版本已记录时返回一行
            requested = int(params[0])
            self._result = (
                [(requested,)] if requested in self._state["applied"] else []
            )
        elif "FROM SCHEMA_MIGRATIONS" in normalized:
            self._result = [(v,) for v in self._state["applied"]]
        elif "FROM INFORMATION_SCHEMA.STATISTICS" in normalized:
            self._result = [(int(tuple(params) in self._state["indexes"]),)]
        elif "FROM INFORMATION_SCHEMA.COLUMNS" in normalized:
            # 列 guard 查询：模拟当前连接库中 (table, column) 是否存在
            table, column = params
            exists = (str(table), str(column)) in self._state["columns"]
            self._result = [(1,)] if exists else [(0,)]
        else:
            self._result = []
            if normalized.startswith("CREATE TABLE ARTIFACTS"):
                self._state["indexes"].add(("artifacts", "uq_artifact_revision_format"))
            elif normalized.startswith("CREATE UNIQUE INDEX"):
                parts = sql.lower().split()
                self._state["indexes"].add((parts[5], parts[3]))
            elif normalized == "ALTER TABLE ARTIFACTS DROP INDEX UQ_ARTIFACT_REVISION_FORMAT":
                self._state["indexes"].discard(("artifacts", "uq_artifact_revision_format"))
            if normalized.startswith("INSERT INTO SCHEMA_MIGRATIONS"):
                self._state["applied"].append(int(params[0]))

    def fetchone(self):
        return self._result[0] if self._result else None

    def fetchall(self):
        return list(self._result)

    def close(self):
        pass


class FakePool:
    """最小连接池替身：记录语句、模拟已应用版本与已存在列。

 transaction()/connection() 上下文直接产出游标（schema 测试只需此形态）。
 ``columns`` 模拟列 guard 查询结果：元素为 (表名, 列名) 二元组。
 """

    def __init__(self, applied=None, columns=None):
        self._state = {"statements": [], "applied": list(applied or []),
                       "columns": set(columns or []), "indexes": {("artifacts", "uq_artifact_revision_format")} if applied else set(),
                       "commits": 0, "rollbacks": 0}

    def connection(self):
        return self

    def transaction(self):
        return self

    def transaction_conn(self):
        return self

    def __enter__(self):
        return FakeCursor(self._state)

    def __exit__(self, *exc):
        return False

    @property
    def statements(self):
        return self._state["statements"]


class TestForwardSafety:
    def test_all_statements_forward_safe(self):
        """全部迁移语句静态断言：CREATE 或受控单一动作 ADD COLUMN。"""
        for version, statements in MIGRATIONS:
            _assert_forward_safe(statements)  # 不抛即通过

    def test_no_uncontrolled_alter(self):
        """除受控单一动作 ADD COLUMN 外，任何 ALTER 形态都不得出现；
        退役清理 DROP 仅限 v38 已审阅白名单语句。"""
        for version, statements in MIGRATIONS:
            for stmt in statements:
                normalized = " ".join(stmt.split()).upper()
                if normalized.startswith("ALTER TABLE"):
                    if version == 18:
                        assert normalized == "ALTER TABLE ARTIFACTS DROP INDEX UQ_ARTIFACT_REVISION_FORMAT"
                        assert len(statements) == 1
                        _assert_forward_safe([stmt])
                        continue
                    if version == 23:
                        assert normalized == "ALTER TABLE TRANSCRIPT_MESSAGES MODIFY COLUMN CONTENT MEDIUMTEXT NULL"
                        assert len(statements) == 1
                        _assert_forward_safe([stmt])
                        continue
                    if version == 38:
                        # 退役列清理：逐字白名单，不得出现其他 DROP/ALTER 形态
                        assert normalized in _RETIRED_SCHEMA_CLEANUPS, normalized
                        assert normalized == " ".join(stmt.split()).upper()
                        _assert_forward_safe([stmt])
                        continue
                    # 必须精确匹配受控加列形态（内部再校验禁词/结构字符）
                    _assert_restricted_add_column(normalized)
                else:
                    # 非 ALTER 语句维持 v1 全禁词表（含 ALTER），
                    # 退役表清理的 DROP TABLE IF EXISTS 除外（v38 白名单）
                    if version == 38 and normalized in _RETIRED_SCHEMA_CLEANUPS:
                        _assert_forward_safe([stmt])
                        continue
                    for token in ("DROP", "TRUNCATE", "ALTER", "DELETE",
                                  "UPDATE", "INSERT"):
                        assert f" {token} " not in f" {normalized} ", (
                            version, token
                        )

    def test_rejects_non_create_statement(self):
        with pytest.raises(SchemaMigrationError):
            _assert_forward_safe(["DROP TABLE threads"])

    @pytest.mark.parametrize("sql", [
        "ALTER TABLE artifacts DROP INDEX PRIMARY",
        "ALTER TABLE plans DROP INDEX uq_artifact_revision_format",
        "ALTER TABLE artifacts DROP INDEX uq_artifact_revision_format; DROP TABLE plans",
        "DROP INDEX uq_artifact_revision_format ON artifacts",
    ])
    def test_c71_constraint_replacement_does_not_allow_any_other_drop(self, sql):
        with pytest.raises(SchemaMigrationError):
            _assert_forward_safe([sql])

    def test_rejects_forbidden_token_inside_create(self):
        with pytest.raises(SchemaMigrationError):
            _assert_forward_safe([
                "CREATE TABLE t (id INT) /* DELETE FROM x */"
            ])

    def test_rejects_alter_drop_column(self):
        with pytest.raises(SchemaMigrationError):
            _assert_forward_safe(["ALTER TABLE t DROP COLUMN c"])

    def test_rejects_alter_multi_action(self):
        with pytest.raises(SchemaMigrationError):
            _assert_forward_safe([
                "ALTER TABLE t ADD COLUMN c INT, DROP COLUMN d"
            ])

    def test_rejects_alter_modify_and_rename(self):
        with pytest.raises(SchemaMigrationError):
            _assert_forward_safe(["ALTER TABLE t MODIFY c TEXT"])
        with pytest.raises(SchemaMigrationError):
            _assert_forward_safe(["ALTER TABLE t RENAME TO t2"])

    def test_rejects_alter_statement_injection(self):
        with pytest.raises(SchemaMigrationError):
            _assert_forward_safe([
                "ALTER TABLE t ADD COLUMN c VARCHAR(64); DROP TABLE t2"
            ])

    def test_rejects_delete_update_insert_statements(self):
        for bad in ("DELETE FROM t", "UPDATE t SET a = 1",
                    "INSERT INTO t VALUES (1)"):
            with pytest.raises(SchemaMigrationError):
                _assert_forward_safe([bad])

    def test_versions_monotonic_unique(self):
        versions = [v for v, _ in MIGRATIONS]
        assert versions == sorted(set(versions))
        assert versions and versions[0] >= 1


class TestSchemaShape:
    def test_owner_tables_present(self):
        """迁移链建立八张表：六类 owner + revisions + runs（Run 生命周期）。"""
        all_sql = "\n".join(stmt for _, stmts in MIGRATIONS for stmt in stmts)
        for table in ("threads", "transcript_messages", "recovery_checkpoints",
                      "runtime_events", "plans", "plan_revisions", "artifacts",
                      "runs"):
            assert f"CREATE TABLE {table}" in " ".join(all_sql.split()), table

    def test_no_foreign_keys(self):
        """无跨库外键：全部 DDL 不含 FOREIGN KEY（所有权校验在 repository 层）。"""
        for _, statements in MIGRATIONS:
            for stmt in statements:
                assert "FOREIGN KEY" not in stmt.upper()

    def test_v1_transcript_ddl_has_no_created_at(self):
        """v1 原始语义锁定：已应用版本的定义不可事后改写。

 v1 的 transcript_messages 建表语句不得包含 created_at 列
 （该列由 v2 受限迁移补入，历史迁移链保持可追溯）。
 """
        v1_statements = next(stmts for v, stmts in MIGRATIONS if v == 1)
        all_sql = " ".join(
            " ".join(stmt.split()) for stmt in v1_statements
        )
        start = all_sql.index("CREATE TABLE transcript_messages")
        end = all_sql.index("ENGINE=InnoDB", start)
        transcript_ddl = all_sql[start:end]
        assert "CREATED_AT" not in transcript_ddl.upper()

    def test_v2_adds_created_at_to_transcript(self):
        """v2 受限加列：transcript_messages 补 created_at（审计无损往返）。"""
        v2_statements = next(stmts for v, stmts in MIGRATIONS if v == 2)
        assert len(v2_statements) == 1
        normalized = " ".join(v2_statements[0].split()).upper()
        assert normalized == (
            "ALTER TABLE TRANSCRIPT_MESSAGES ADD COLUMN CREATED_AT "
            "VARCHAR(64) NULL AFTER PROVENANCE"
        )

    def test_v3_creates_runs_table(self):
        """v3 仅建表：runs 表承载 Run 生命周期持久化 owner（不保存 Transcript/
 request/auth/client/SSE/模型/工具对象，无跨库外键）。"""
        v3_statements = next(stmts for v, stmts in MIGRATIONS if v == 3)
        assert len(v3_statements) == 1
        normalized = " ".join(v3_statements[0].split())
        for column in ("run_id", "thread_id", "user_id", "status",
                       "created_at", "updated_at", "pending_interaction",
                       "error_code", "error_message"):
            assert column in normalized, column
        for key in ("PRIMARY KEY (run_id)",
                    "KEY idx_runs_thread_status (thread_id, status)",
                    "KEY idx_runs_user (user_id)",
                    "KEY idx_runs_thread_created (thread_id, created_at)"):
            assert key in normalized, key
        upper = normalized.upper()
        # 不承载第二真相源：无消息正文列；无跨库外键
        assert "CONTENT" not in upper
        assert "FOREIGN KEY" not in upper

    def test_v4_adds_execution_token_to_runs(self):
        """v4 受限加列：runs 补 execution_token（执行租约，Thread 执行占用
 维度）；v1/v2/v3 定义不被改写，仅追加可空列。"""
        v4_statements = next(stmts for v, stmts in MIGRATIONS if v == 4)
        assert len(v4_statements) == 1
        normalized = " ".join(v4_statements[0].split()).upper()
        assert normalized == (
            "ALTER TABLE RUNS ADD COLUMN EXECUTION_TOKEN "
            "VARCHAR(64) NULL AFTER ERROR_MESSAGE"
        )

    def test_v7_adds_run_kind_to_runs(self):
        """v7 受限加列：runs 补 run_kind（Run 种类；NULL = 存量行/对话
        语义，与升级前行为等价）。仅追加可空列，不改写既有定义。"""
        v7_statements = next(stmts for v, stmts in MIGRATIONS if v == 7)
        assert len(v7_statements) == 1
        normalized = " ".join(v7_statements[0].split()).upper()
        assert normalized == (
            "ALTER TABLE RUNS ADD COLUMN RUN_KIND VARCHAR(32) NULL "
            "AFTER EXECUTION_TOKEN"
        )

    def test_v1_no_longer_creates_retired_schema(self):
        """v1 建表定义已随候选审批链退役收敛：plans 不再创建
        committed_revision_id/candidate_revision_id，plan_revisions 不再
        创建 committed_at；candidate_audit 旧表在任何版本都不再创建
        （存量库由 v38 清理）。"""
        v1_statements = next(stmts for v, stmts in MIGRATIONS if v == 1)
        plans_ddl = " ".join(
            " ".join(stmt.split()) for stmt in v1_statements
        )
        plans_start = plans_ddl.upper().index("CREATE TABLE PLANS ")
        plans_end = plans_ddl.upper().index("ENGINE=INNODB", plans_start)
        plans_section = plans_ddl[plans_start:plans_end].upper()
        assert "COMMITTED_REVISION_ID" not in plans_section
        assert "CANDIDATE_REVISION_ID" not in plans_section
        revisions_start = plans_ddl.upper().index("CREATE TABLE PLAN_REVISIONS ")
        revisions_end = plans_ddl.upper().index("ENGINE=INNODB", revisions_start)
        revisions_section = plans_ddl[revisions_start:revisions_end].upper()
        assert "COMMITTED_AT" not in revisions_section
        # 工作版本/最新报告指针等现行列仍在
        assert "WORKING_REVISION_ID" not in plans_section  # v11 受限加列补入
        assert "CREATED_BY_USER_ID" in revisions_section
        for _, statements in MIGRATIONS:
            for stmt in statements:
                assert "CREATE TABLE candidate_audit" not in stmt.lower()

    def test_v38_retired_cleanup_statements(self):
        """v38 退役清理：三列 DROP + 旧表 DROP IF EXISTS，逐字白名单登记。"""
        v38_statements = next(stmts for v, stmts in MIGRATIONS if v == 38)
        normalized = [" ".join(s.split()).upper() for s in v38_statements]
        assert normalized == [
            "ALTER TABLE PLANS DROP COLUMN COMMITTED_REVISION_ID",
            "ALTER TABLE PLANS DROP COLUMN CANDIDATE_REVISION_ID",
            "ALTER TABLE PLAN_REVISIONS DROP COLUMN COMMITTED_AT",
            "DROP TABLE IF EXISTS CANDIDATE_AUDIT",
        ]
        assert set(normalized) == set(_RETIRED_SCHEMA_CLEANUPS)

    def test_charset_utf8mb4(self):
        for _, statements in MIGRATIONS:
            for stmt in statements:
                if stmt.strip().upper().startswith("CREATE TABLE"):
                    assert "utf8mb4" in stmt


class TestIdempotency:
    def test_apply_pending_records_versions(self):
        pool = FakePool()
        migrator = SchemaMigrator(pool)  # type: ignore[arg-type]
        applied = migrator.apply_pending()
        assert applied == [v for v, _ in MIGRATIONS]

    def test_second_apply_skips_all(self):
        pool = FakePool(applied=[v for v, _ in MIGRATIONS])
        migrator = SchemaMigrator(pool)  # type: ignore[arg-type]
        assert migrator.apply_pending() == []

    def test_pending_reports_unapplied(self):
        pool = FakePool(applied=[])
        migrator = SchemaMigrator(pool)  # type: ignore[arg-type]
        assert migrator.pending() == [v for v, _ in MIGRATIONS]


class TestMigrationPaths:
    """四类迁移路径（新库 / 历史 v1 / 已补列旧库 / 幂等重跑）。"""

    def test_empty_database_full_migration(self):
        """新库：依次执行 v1（仅建表）、v2/v4/v7/v8（加列）、v3（runs 表）、
 v5（kb 语料三表）、v6（planning_drafts）与 v10（thread research）。"""
        pool = FakePool()
        migrator = SchemaMigrator(pool)  # type: ignore[arg-type]
        assert migrator.apply_pending() == [v for v, _ in MIGRATIONS]
        executed = [s for s in pool.statements if not s.startswith((
            "CREATE TABLE IF NOT EXISTS schema_migrations",
            "SELECT ", "INSERT INTO schema_migrations",
        ))]
        # v1 七张建表 + v3 runs 表 + v5 kb 三表 + v6 planning_drafts
        # + v10 research records + v13 report_operations
        # + v2/v4/v7/v8/v11/v12/v14/v15/v19/v20/v21 受控加列（ 报告版本、审阅计数与目标状态）
        create_count = sum(
            1 for s in executed if s.upper().startswith("CREATE TABLE")
            and "SCHEMA_MIGRATIONS" not in s.upper()
        )
        alter_count = sum(
            1 for s in executed if s.upper().startswith("ALTER TABLE")
        )
        assert create_count == 22  # v22 summaries + v27 archive + v28 retirement + v29 deletion + v36 scope detail + v37 thread counters
        assert alter_count == 21  # v23 widening + v24/v25 + v30-32 + v33/34/35 deletion ledger（v38 退役列 DROP 因列未创建被 guard 跳过）

    def test_historical_v1_upgrade_adds_column(self):
        """历史 v1 库（未补列）：升级执行 v2/v4/v7/v8 加列、v3/v5/v6 建表，
 v1 幂等跳过。"""
        pool = FakePool(applied=[1])
        migrator = SchemaMigrator(pool)  # type: ignore[arg-type]
        assert migrator.apply_pending() == [v for v, _ in MIGRATIONS if v >= 2]
        alters = [s for s in pool.statements
                  if s.upper().startswith("ALTER TABLE")]
        assert len(alters) == 21
        assert "ADD COLUMN CREATED_AT" in alters[0].upper()
        assert "ADD COLUMN EXECUTION_TOKEN" in alters[1].upper()
        assert "ADD COLUMN RUN_KIND" in alters[2].upper()
        assert "ADD COLUMN CONTENT" in alters[3].upper()

    def test_historical_v1_with_patched_column_skips_ddl_still_records_v2(
        self,
    ):
        """历史 v1 库已人工补列：guard 跳过 v2 加列语句、仍如实落账；
 v3/v5/v6 建表与 v4/v7/v8 加列照常执行。"""
        pool = FakePool(
            applied=[1], columns=[("transcript_messages", "created_at")]
        )
        migrator = SchemaMigrator(pool)  # type: ignore[arg-type]
        assert migrator.apply_pending() == [v for v, _ in MIGRATIONS if v >= 2]
        # 不执行 transcript_messages 的 ALTER（防重复加列失败）；
        # v4/v7/v8 runs/artifacts 加列照常执行；版本账目如实落 [1..10]
        alters = [s for s in pool.statements
                  if s.upper().startswith("ALTER TABLE")]
        assert len(alters) == 20
        assert "ADD COLUMN EXECUTION_TOKEN" in alters[0].upper()
        assert "ADD COLUMN RUN_KIND" in alters[1].upper()
        assert "ADD COLUMN CONTENT" in alters[2].upper()
        assert pool._state["applied"] == [v for v, _ in MIGRATIONS]

    def test_existing_1_2_database_upgrades_to_v3_v4_v5(self):
        """已有 [1,2] 库升级：仅执行 v3/v5/v6 建表、v4/v7/v8 加列并如实
 落账，不触碰 v1/v2。"""
        pool = FakePool(applied=[1, 2])
        migrator = SchemaMigrator(pool)  # type: ignore[arg-type]
        assert migrator.apply_pending() == [v for v, _ in MIGRATIONS if v >= 3]
        executed = [s for s in pool.statements if not s.startswith((
            "CREATE TABLE IF NOT EXISTS schema_migrations",
            "SELECT ", "INSERT INTO schema_migrations",
        ))]
        # v3 runs 建表 + v4/v7/v8 加列 + v5 kb 三表 + v6 planning_drafts
        # v38：新库（退役列从未创建）只执行 DROP TABLE IF EXISTS candidate_audit
        assert len(executed) == 39
        assert executed[-1].upper() == "DROP TABLE IF EXISTS CANDIDATE_AUDIT"
        assert executed[0].upper().startswith("CREATE TABLE RUNS")
        assert "ADD COLUMN EXECUTION_TOKEN" in executed[1].upper()
        assert any(stmt.upper().startswith("CREATE TABLE THREAD_RESEARCH_RECORDS") for stmt in executed)
        assert pool._state["applied"] == [v for v, _ in MIGRATIONS]

    def test_existing_1_2_3_database_upgrades_to_v4_and_v5(self):
        """已有 [1,2,3] 库升级：仅执行 v4/v7/v8 加列与 v5/v6/v9 建表并如实
 落账，不触碰 v1/v2/v3。"""
        pool = FakePool(applied=[1, 2, 3])
        migrator = SchemaMigrator(pool)  # type: ignore[arg-type]
        assert migrator.apply_pending() == [v for v, _ in MIGRATIONS if v >= 4]
        alters = [s for s in pool.statements
                  if s.upper().startswith("ALTER TABLE")]
        assert len(alters) == 20
        assert "ADD COLUMN EXECUTION_TOKEN" in alters[0].upper()
        assert "ADD COLUMN RUN_KIND" in alters[1].upper()
        assert "ADD COLUMN CONTENT" in alters[2].upper()
        assert pool._state["applied"] == [v for v, _ in MIGRATIONS]

    def test_rerun_after_full_migration_is_noop(self):
        """全量迁移后重复执行：幂等零语句、不重复落账。"""
        pool = FakePool(applied=[v for v, _ in MIGRATIONS])
        migrator = SchemaMigrator(pool)  # type: ignore[arg-type]
        assert migrator.apply_pending() == []
        alters = [s for s in pool.statements
                  if s.upper().startswith(("ALTER TABLE", "CREATE TABLE runs"))]
        assert alters == []

    def test_guard_query_scoped_to_current_database(self):
        """列 guard 查询以 DATABASE() 限定当前连接库，绝不跨库探测。"""
        pool = FakePool(applied=[1])
        migrator = SchemaMigrator(pool)  # type: ignore[arg-type]
        migrator.apply_pending()
        guard_sqls = [s for s in pool.statements
                      if "INFORMATION_SCHEMA.COLUMNS" in s.upper()]
        assert len(guard_sqls) == 22  # + v30-32, v33/34/35 deletion ledger columns; + v38 退役列 guard
        for guard_sql in guard_sqls:
            assert "TABLE_SCHEMA = DATABASE()" in guard_sql

    def test_historical_database_executes_retired_cleanup(self):
        """存量库（应用过旧版 v1，退役列/旧表仍在）：v38 逐语句执行
        DROP COLUMN/DROP TABLE 并如实落账。"""
        pool = FakePool(
            applied=[v for v, _ in MIGRATIONS if v < 38],
            columns=[
                ("plans", "committed_revision_id"),
                ("plans", "candidate_revision_id"),
                ("plan_revisions", "committed_at"),
            ],
        )
        migrator = SchemaMigrator(pool)  # type: ignore[arg-type]
        assert migrator.apply_pending() == [38]
        executed = [s for s in pool.statements
                    if not s.startswith(("CREATE TABLE IF NOT EXISTS schema_migrations",
                                         "SELECT ", "INSERT INTO schema_migrations"))]
        assert [" ".join(s.split()).upper() for s in executed] == [
            "ALTER TABLE PLANS DROP COLUMN COMMITTED_REVISION_ID",
            "ALTER TABLE PLANS DROP COLUMN CANDIDATE_REVISION_ID",
            "ALTER TABLE PLAN_REVISIONS DROP COLUMN COMMITTED_AT",
            "DROP TABLE IF EXISTS CANDIDATE_AUDIT",
        ]
        assert pool._state["applied"] == [v for v, _ in MIGRATIONS]

    def test_retired_cleanup_skips_missing_columns_still_records_version(self):
        """退役列已不存在（新库按收敛后定义建表，或已人工清理）：对应
        DROP 语句逐语句跳过、DROP TABLE IF EXISTS 照常执行、版本仍如实
        落账——双向幂等，不伪造账目。"""
        pool = FakePool(applied=[v for v, _ in MIGRATIONS if v < 38])
        migrator = SchemaMigrator(pool)  # type: ignore[arg-type]
        assert migrator.apply_pending() == [38]
        executed = [s for s in pool.statements
                    if not s.startswith(("CREATE TABLE IF NOT EXISTS schema_migrations",
                                         "SELECT ", "INSERT INTO schema_migrations"))]
        assert [" ".join(s.split()).upper() for s in executed] == [
            "DROP TABLE IF EXISTS CANDIDATE_AUDIT",
        ]
        assert pool._state["applied"] == [v for v, _ in MIGRATIONS]

    def test_retired_cleanup_partial_state_executes_remaining_drops(self):
        """部分列已被人工清理的库：仍存在的列照常 DROP，已不存在的列
        跳过——guard 按语句粒度生效，不做整版本跳过。"""
        pool = FakePool(
            applied=[v for v, _ in MIGRATIONS if v < 38],
            columns=[("plans", "candidate_revision_id")],
        )
        migrator = SchemaMigrator(pool)  # type: ignore[arg-type]
        migrator.apply_pending()
        drops = [s for s in pool.statements
                 if s.upper().startswith(("ALTER TABLE", "DROP TABLE"))]
        assert [" ".join(s.split()).upper() for s in drops] == [
            "ALTER TABLE PLANS DROP COLUMN CANDIDATE_REVISION_ID",
            "DROP TABLE IF EXISTS CANDIDATE_AUDIT",
        ]


@pytest.mark.parametrize("sql", [
    "ALTER TABLE transcript_messages MODIFY COLUMN content TEXT NULL",
    "ALTER TABLE transcript_messages MODIFY COLUMN content MEDIUMTEXT NOT NULL",
    "ALTER TABLE transcript_messages MODIFY COLUMN content MEDIUMTEXT NULL, DROP COLUMN role",
    "ALTER TABLE transcript_messages MODIFY COLUMN content MEDIUMTEXT NULL; DELETE FROM runs",
    "ALTER TABLE another_table MODIFY COLUMN content MEDIUMTEXT NULL",
])
def test_transcript_capacity_migration_does_not_allow_other_modification(sql):
    with pytest.raises(SchemaMigrationError):
        _assert_forward_safe([sql])
