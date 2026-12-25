import pytest

from db_mcp.errors import SqlNotAllowed
from db_mcp.guard import Mode, check_sql


def _ok(sql: str, *, allow: set[str], mode: Mode = "read", driver: str = "sqlite") -> str:
    return check_sql(sql, driver=driver, allow=allow, mode=mode).operation


def test_select_and_write_split() -> None:
    assert _ok("SELECT 1", allow={"select"}) == "select"
    assert _ok("INSERT INTO items (id) VALUES (1)", allow={"insert"}, mode="write") == "insert"
    with pytest.raises(SqlNotAllowed, match="db_execute"):
        _ok("INSERT INTO items (id) VALUES (1)", allow={"insert"})
    with pytest.raises(SqlNotAllowed, match="db_query"):
        _ok("SELECT 1", allow={"select"}, mode="write")


def test_second_statement_is_rejected_even_if_delete_allowed() -> None:
    with pytest.raises(SqlNotAllowed, match="один SQL"):
        _ok("SELECT 1; DELETE FROM items", allow={"select", "delete"})


def test_drop_needs_allow() -> None:
    with pytest.raises(SqlNotAllowed, match="drop"):
        _ok("DROP TABLE items", allow={"select"}, mode="write")
    assert _ok("DROP TABLE items", allow={"drop"}, mode="write") == "drop"


def test_with_select_and_delete() -> None:
    assert (
        _ok("WITH s AS (SELECT 1 AS id) SELECT * FROM s", allow={"select"}, driver="postgresql")
        == "select"
    )
    assert (
        _ok(
            "WITH d AS (SELECT 1 AS id) DELETE FROM items WHERE id IN (SELECT id FROM d)",
            allow={"delete"},
            mode="write",
            driver="postgresql",
        )
        == "delete"
    )


def test_string_semicolon_is_one_statement() -> None:
    assert _ok("SELECT ';'", allow={"select"}) == "select"


def test_show_is_read() -> None:
    assert _ok("SHOW TABLES", allow={"select"}, driver="mysql") == "select"


def test_attach_and_copy_and_file_functions() -> None:
    with pytest.raises(SqlNotAllowed):
        _ok(
            "ATTACH DATABASE 'other.db' AS other",
            allow={"select", "create"},
            mode="write",
        )
    with pytest.raises(SqlNotAllowed, match="pg_read_file"):
        _ok("SELECT pg_read_file('/etc/passwd')", allow={"select"}, driver="postgresql")
    with pytest.raises(SqlNotAllowed, match="load_extension"):
        _ok("SELECT load_extension('evil')", allow={"select"})
    with pytest.raises(SqlNotAllowed, match="COPY"):
        _ok("COPY items TO '/tmp/items.csv'", allow={"select"}, driver="postgresql", mode="write")


def test_select_into_outfile_and_create() -> None:
    with pytest.raises(SqlNotAllowed, match="OUTFILE"):
        _ok(
            "SELECT id FROM items INTO OUTFILE '/tmp/items.csv'",
            allow={"select", "create"},
            driver="mysql",
        )
    assert (
        _ok(
            "SELECT 1 INTO new_items",
            allow={"create"},
            mode="write",
            driver="postgresql",
        )
        == "create"
    )


def test_truncate_create_alter() -> None:
    assert (
        _ok("TRUNCATE TABLE items", allow={"truncate"}, mode="write", driver="postgresql")
        == "truncate"
    )
    assert _ok("CREATE TABLE items (id INTEGER)", allow={"create"}, mode="write") == "create"
    assert (
        _ok(
            "ALTER TABLE items ADD COLUMN name TEXT",
            allow={"alter"},
            mode="write",
        )
        == "alter"
    )


@pytest.mark.parametrize(
    ("sql", "missing"),
    [
        ("WITH d AS (DELETE FROM t RETURNING *) INSERT INTO log SELECT * FROM d", "delete"),
        ("WITH d AS (UPDATE t SET a = 1 RETURNING *) INSERT INTO log SELECT * FROM d", "update"),
        ("INSERT INTO t (id) VALUES (1) ON CONFLICT (id) DO UPDATE SET a = 2", "update"),
        (
            "MERGE INTO t USING s ON t.id = s.id WHEN MATCHED THEN DELETE "
            "WHEN NOT MATCHED THEN INSERT (id) VALUES (1)",
            "delete",
        ),
    ],
)
def test_nested_write_needs_its_own_allow(sql: str, missing: str) -> None:
    with pytest.raises(SqlNotAllowed, match=missing):
        _ok(sql, allow={"insert"}, mode="write", driver="postgresql")
    _ok(sql, allow={"insert", missing}, mode="write", driver="postgresql")


def test_upsert_in_other_dialects() -> None:
    with pytest.raises(SqlNotAllowed, match="update"):
        _ok(
            "INSERT INTO t VALUES (1) ON DUPLICATE KEY UPDATE a = 1",
            allow={"insert"},
            mode="write",
            driver="mysql",
        )
    with pytest.raises(SqlNotAllowed, match="delete"):
        _ok("INSERT OR REPLACE INTO t VALUES (1)", allow={"insert"}, mode="write")
    skip = "INSERT INTO t VALUES (1) ON CONFLICT DO NOTHING"
    assert _ok(skip, allow={"insert"}, mode="write") == "insert"


def test_drop_column_is_only_alter() -> None:
    assert _ok("ALTER TABLE a DROP COLUMN b", allow={"alter"}, mode="write") == "alter"


@pytest.mark.parametrize(
    "sql",
    [
        "WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d",
        "EXPLAIN ANALYZE DELETE FROM t",
        "EXPLAIN (VERBOSE, ANALYZE) DELETE FROM t",
        "EXPLAIN ANALYZE VERBOSE DELETE FROM t",
        "EXPLAIN /* x */ ANALYZE DELETE FROM t",
    ],
)
def test_read_rejects_hidden_write(sql: str) -> None:
    with pytest.raises(SqlNotAllowed, match="delete|не разобран|запрещена"):
        _ok(sql, allow={"select", "delete"}, driver="postgresql")


@pytest.mark.parametrize(
    ("driver", "sql"),
    [
        ("postgresql", "EXPLAIN ANALYZE SELECT pg_read_file('/etc/passwd')"),
        ("postgresql", "EXPLAIN (ANALYZE) SELECT pg_read_file('/etc/passwd')"),
        ("postgresql", "SELECT \"pg_read_file\"('/etc/passwd')"),
        ("postgresql", "SELECT pg_catalog.pg_read_binary_file('/etc/passwd')"),
        ("postgresql", "SELECT query_to_xml('select 1', true, true, '')"),
        ("postgresql", "SELECT pg_ls_logdir()"),
        ("postgresql", "SELECT dblink_send_query('c', 'x')"),
        ("postgresql", "SELECT pg_terminate_backend(1)"),
        ("postgresql", "SELECT set_config('statement_timeout', '0', false)"),
        ("mysql", "SELECT LOAD_FILE('/etc/passwd')"),
        ("mysql", "EXPLAIN FORMAT=JSON SELECT LOAD_FILE('/etc/passwd')"),
        ("mysql", "SELECT 1 /*!50000 , LOAD_FILE('/etc/passwd') */"),
        ("mariadb", "SELECT 1 /*M! , LOAD_FILE('/etc/passwd') */"),
    ],
)
def test_dangerous_functions(driver: str, sql: str) -> None:
    with pytest.raises(SqlNotAllowed, match="запрещен"):
        _ok(sql, allow={"select"}, driver=driver)


@pytest.mark.parametrize(
    "sql",
    [
        r"SELECT '\'; DELETE FROM t; COMMIT; --'",
        "SELECT 1 AS a$b$; DELETE FROM t; COMMIT; SELECT 1 AS a$b$",
        "SELECT 1 /* /* */ */; DELETE FROM t; COMMIT; -- */",
        "EXPLAIN SELECT 1; DELETE FROM t; COMMIT",
        "SHOW x; DELETE FROM t; COMMIT",
    ],
)
def test_statement_smuggling(sql: str) -> None:
    with pytest.raises(SqlNotAllowed, match="один SQL"):
        _ok(sql, allow={"select", "delete"}, driver="postgresql")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 'into outfile load data' AS x",
        "(SELECT 1)",
        "TABLE users",
        "EXPLAIN DELETE FROM t",
        "EXPLAIN (FORMAT JSON) SELECT 1",
        "EXPLAIN (SELECT 1)",
        "SELECT * FROM t FOR UPDATE",
    ],
)
def test_harmless_reads_pass(sql: str) -> None:
    assert _ok(sql, allow={"select"}, driver="postgresql") == "select"


def test_tokenizer_error_is_user_facing() -> None:
    with pytest.raises(SqlNotAllowed, match="не разобран"):
        _ok("SELECT 'незакрытая", allow={"select"})


def test_explain_select() -> None:
    assert _ok("EXPLAIN SELECT 1", allow={"select"}, driver="postgresql") == "select"
