"""Run Postgres scripts.sql; also ensure billing tables via SQLAlchemy (Postgres or SQLite)."""
import os
import sys

from dotenv import load_dotenv

load_dotenv()

project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if project_root not in sys.path:
    sys.path.insert(0, project_root)

db_url = os.getenv("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/postgres")

print(f"Connecting to PostgreSQL at {db_url}...")
try:
    import psycopg2
    conn = psycopg2.connect(db_url)
    conn.autocommit = True
    cursor = conn.cursor()

    migration_files = ["scripts.sql", "002_performance_indexes.sql"]
    for fname in migration_files:
        sql_file = os.path.join(os.path.dirname(__file__), fname)
        if os.path.exists(sql_file):
            with open(sql_file, "r", encoding="utf-8") as f:
                sql_script = f.read()
            print(f"Executing migration script: {fname} ...")
            # Run each statement separately in autocommit mode
            stmts = []
            curr = []
            for line in sql_script.splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("--"):
                    continue
                curr.append(line)
                if stripped.endswith(";"):
                    stmt_str = "\n".join(curr).strip()
                    if stmt_str:
                        stmts.append(stmt_str)
                    curr = []
            if curr:
                stmt_str = "\n".join(curr).strip()
                if stmt_str:
                    stmts.append(stmt_str)

            for idx, stmt in enumerate(stmts, 1):
                try:
                    cursor.execute(stmt)
                except Exception as stmt_err:
                    print(f"FATAL: Migration failed in {fname} statement {idx}:\n{stmt}\nError: {stmt_err}", file=sys.stderr)
                    cursor.close()
                    conn.close()
                    sys.exit(1)
            print(f"SUCCESS: {fname} ({len(stmts)} statements) executed successfully on PostgreSQL!")

    cursor.close()
    conn.close()
except Exception as e:
    print(f"PostgreSQL migration error: {e}", file=sys.stderr)
    sys.exit(1)

# Ensure billing tables on whichever engine the app uses (Postgres or SQLite fallback)
try:
    from app.database import engine
    from app.billing import ensure_billing_tables
    ensure_billing_tables(engine)
    print(f"SUCCESS: Billing tables ensured on engine dialect={engine.dialect.name}")
except Exception as e:
    print(f"SQLAlchemy billing ensure error: {e}")
