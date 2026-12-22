"""
A database built the way a first install builds it. create_admin writes its audit row there.

infra/scripts/deploy.sh makes a new database in two steps: the schema job's create_all (the tables the models define),
then every file in backend/migrations in order (infra/scripts/migrate.sh). The audit_log table comes only from the
migrations (001_initial_schema.sql). No model defines it, so a database made by create_all alone, which is what the API
does when it starts in development, has no audit_log: every audit write there fails and audit_service prints
"failed to write audit log: ProgrammingError". conftest.py adds its own copy of the table for the rest of the suite.
Here the real files are applied instead, in a schema of their own in the test database that is dropped afterwards.

The files are read as psql reads them: a statement ends at a semicolon or at \\gexec, whose query runs first and whose
answers then run as statements. Each statement commits on its own, as with psql. CONCURRENTLY is left out of the index
builds and drops: it changes how a build locks its table and never what it makes. Here it would wait on every open
transaction in the database. What psql refuses about it is checked before it is left out: a CONCURRENTLY build or drop
inside BEGIN and COMMIT or inside a DO block fails there, so it fails here too.

migrate.sh sends each file and then its own record INSERT in the same psql session, so a file whose last statement has
no semicolon would swallow that INSERT and fail at deploy. The reader refuses such a file.
"""

import os
import re
import secrets
from pathlib import Path

import psycopg2
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.db import Base
from app.scripts.create_admin import create_admin

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"
SCHEMA = "first_install_check"
_DOLLAR_TAG = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")
_CONCURRENTLY = re.compile(r"\bCONCURRENTLY\b", re.IGNORECASE)
_GEXEC = "\\gexec"
_OPENS_BLOCK = re.compile(r"(BEGIN|START\s+TRANSACTION)\b", re.IGNORECASE)
_CLOSES_BLOCK = re.compile(r"(COMMIT|END|ROLLBACK|ABORT)\b", re.IGNORECASE)
_DO_BLOCK = re.compile(r"DO\b", re.IGNORECASE)


class NotAsPsql(ValueError):
    """A script that this reader would run but psql, as migrate.sh calls it, would not."""


def psql_statements(source: str) -> list[tuple[str, bool]]:
    """
    The statements of a psql script, each with True when it ends in \\gexec.

    Quoted text, quoted names and dollar-quoted bodies are kept whole, so a semicolon inside them ends nothing. Comments
    are left out. A last statement with no semicolon raises NotAsPsql.
    """
    statements, current, i = [], [], 0

    def finish(gexec: bool) -> None:
        statement = "".join(current).strip()
        if statement:
            statements.append((statement, gexec))
        current.clear()

    while i < len(source):
        if source.startswith("--", i):
            end = source.find("\n", i)
            i = len(source) if end == -1 else end
        elif source[i] in "'\"":
            quote, end = source[i], i + 1
            while True:
                end = source.find(quote, end)
                if end == -1 or not source.startswith(quote * 2, end):
                    break
                end += 2
            end = len(source) if end == -1 else end + 1
            current.append(source[i:end])
            i = end
        elif source[i] == "$" and (tag := _DOLLAR_TAG.match(source, i)):
            end = source.find(tag.group(0), tag.end())
            end = len(source) if end == -1 else end + len(tag.group(0))
            current.append(source[i:end])
            i = end
        elif source[i] == ";":
            finish(False)
            i += 1
        elif source.startswith(_GEXEC, i):
            finish(True)
            i += len(_GEXEC)
        else:
            current.append(source[i])
            i += 1
    if "".join(current).strip():
        raise NotAsPsql("the last statement has no semicolon, so psql would join it to the record INSERT after it")
    return statements


def _without_concurrently(statement: str, in_block: bool) -> str:
    # psql refuses a concurrent build or drop inside a transaction block or a function body, so that is refused before
    # the word is taken out
    if _CONCURRENTLY.search(statement) and (in_block or _DO_BLOCK.match(statement)):
        raise NotAsPsql(f"CONCURRENTLY inside a transaction or DO block fails under psql: {statement[:80]}")
    return _CONCURRENTLY.sub("", statement)


def _apply(cursor, source: str) -> None:
    in_block = False
    for statement, gexec in psql_statements(source):
        cursor.execute(_without_concurrently(statement, in_block))
        if _OPENS_BLOCK.match(statement):
            in_block = True
        elif _CLOSES_BLOCK.match(statement):
            in_block = False
        if gexec:
            # psql runs every answer of the query as a statement of its own, left to right and row by row
            for row in cursor.fetchall():
                for generated in row:
                    if generated is not None:
                        cursor.execute(_without_concurrently(generated, in_block))


@pytest.fixture(scope="module")
def first_install(setup_database):
    owner = create_engine(os.environ["DATABASE_URL"], isolation_level="AUTOCOMMIT", poolclass=NullPool)
    with owner.connect() as conn:
        conn.exec_driver_sql(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        conn.exec_driver_sql(f"CREATE SCHEMA {SCHEMA}")
    # made once the schema exists, so its first connection already sees the schema as its own. No pool: every file
    # gets a new session, as each psql run does, so a SET in one file cannot reach the next
    engine = create_engine(os.environ["DATABASE_URL"], isolation_level="AUTOCOMMIT", poolclass=NullPool,
                           connect_args={"options": f"-csearch_path={SCHEMA}"})
    try:
        # first the schema job (infra/docker-compose.prod.yml): the tables the models define
        Base.metadata.create_all(bind=engine)
        # then migrate.sh: every file once, in order, stopping at the first error
        for path in sorted(MIGRATIONS.glob("*.sql")):
            with engine.connect() as conn:
                try:
                    _apply(conn.connection.driver_connection.cursor(), path.read_text())
                except psycopg2.Error as exc:
                    pytest.fail(f"{path.name} does not apply to a first-install database: {exc.pgerror or exc}")
                except NotAsPsql as exc:
                    pytest.fail(f"{path.name} would not apply through migrate.sh: {exc}")
        yield engine
    finally:
        engine.dispose()
        with owner.connect() as conn:
            conn.exec_driver_sql(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        owner.dispose()


def test_the_reader_splits_as_psql_does():
    source = (
        "-- a comment; with \\gexec in it\n"
        "SELECT 'a;b', \"odd;name\" FROM t;\n"
        "DO $$ BEGIN PERFORM 1; END $$;\n"
        "SELECT $q$ALTER TABLE t ADD c int$q$ WHERE true \\gexec\n"
        "SELECT 'it''s; fine';"
    )
    assert psql_statements(source) == [
        ("SELECT 'a;b', \"odd;name\" FROM t", False),
        ("DO $$ BEGIN PERFORM 1; END $$", False),
        ("SELECT $q$ALTER TABLE t ADD c int$q$ WHERE true", True),
        ("SELECT 'it''s; fine'", False),
    ]


@pytest.mark.parametrize("source", ["SELECT 1;\nSELECT 2", "SELECT 1", "SELECT 1;\nSELECT 2 -- no end\n"])
def test_a_last_statement_without_a_semicolon_is_refused(source):
    with pytest.raises(NotAsPsql):
        psql_statements(source)


def test_a_file_ending_in_a_comment_or_gexec_is_whole():
    assert psql_statements("SELECT 1;\n-- the end\n") == [("SELECT 1", False)]
    assert psql_statements("SELECT 'x' \\gexec\n") == [("SELECT 'x'", True)]


class _Recorder:
    def __init__(self, answers=()):
        self.ran, self._answers = [], list(answers)

    def execute(self, statement):
        self.ran.append(statement)

    def fetchall(self):
        return self._answers


@pytest.mark.parametrize(
    "source",
    [
        "BEGIN;\nCREATE INDEX CONCURRENTLY ix ON t (c);\nCOMMIT;",
        "start transaction;\ndrop index concurrently if exists ix;\ncommit;",
        "DO $$ BEGIN EXECUTE 'CREATE INDEX CONCURRENTLY ix ON t (c)'; END $$;",
    ],
    ids=["begin-commit", "start-transaction", "do-block"],
)
def test_concurrently_inside_a_block_is_refused_as_psql_refuses_it(source):
    with pytest.raises(NotAsPsql):
        _apply(_Recorder(), source)


def test_concurrently_from_gexec_inside_a_block_is_refused():
    with pytest.raises(NotAsPsql):
        _apply(_Recorder([("CREATE INDEX CONCURRENTLY ix ON t (c)",)]), "BEGIN;\nSELECT 'x' \\gexec\nCOMMIT;")


def test_concurrently_outside_a_block_runs_without_the_word():
    cursor = _Recorder()
    _apply(cursor, "BEGIN;\nCREATE TABLE t (c int);\nCOMMIT;\nCREATE INDEX CONCURRENTLY ix ON t (c);")
    assert cursor.ran == ["BEGIN", "CREATE TABLE t (c int)", "COMMIT", "CREATE INDEX  ix ON t (c)"]


def test_the_answers_of_a_gexec_query_run_as_statements():
    class Cursor:
        def __init__(self):
            self.ran = []

        def execute(self, statement):
            self.ran.append(statement)

        def fetchall(self):
            return [("CREATE INDEX CONCURRENTLY ix ON t (c)", None), ("DROP INDEX CONCURRENTLY IF EXISTS old",)]

    cursor = Cursor()
    _apply(cursor, "SELECT 'x' \\gexec\nSELECT 1;")
    assert cursor.ran == ["SELECT 'x'", "CREATE INDEX  ix ON t (c)", "DROP INDEX  IF EXISTS old", "SELECT 1"]


def test_the_audit_log_table_comes_only_from_the_migrations(first_install):
    # why a database made by create_all alone has nowhere to keep an audit row
    assert "audit_log" not in Base.metadata.tables
    with first_install.connect() as conn:
        columns = set(conn.execute(text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = :schema AND table_name = 'audit_log'"
        ), {"schema": SCHEMA}).scalars())
    assert columns == {"id", "user_id", "action", "resource", "resource_id", "detail", "created_at"}


def test_create_admin_writes_its_audit_row_on_a_first_install_database(first_install, capsys):
    session = sessionmaker(bind=first_install.execution_options(isolation_level="READ COMMITTED"))()
    try:
        user = create_admin(session, "first.admin@example.com", "Aa1!" + secrets.token_urlsafe(12))
        user_id = str(user.id)
        rows = session.execute(text("SELECT user_id, action, resource, resource_id, detail FROM audit_log")).all()
    finally:
        session.close()
    assert "failed to write audit log" not in capsys.readouterr().err
    assert [tuple(row) for row in rows] == [
        ("system", "admin_created", "user", user_id, "created with app.scripts.create_admin"),
    ]
