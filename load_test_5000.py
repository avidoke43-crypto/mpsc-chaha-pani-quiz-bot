
#!/usr/bin/env python3

import os
import sys
import time
import uuid
import statistics
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock

import psycopg2
from psycopg2.pool import ThreadedConnectionPool
from psycopg2.extras import execute_values
from psycopg2 import sql

DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    print("ERROR: DATABASE_URL missing")
    sys.exit(2)

USERS = int(os.getenv("LOAD_USERS", "5000"))
QUESTIONS = int(os.getenv("LOAD_QUESTIONS", "100"))
WORKERS = int(os.getenv("LOAD_WORKERS", "20"))
DB_POOL_SIZE = int(os.getenv("LOAD_DB_POOL", "20"))

if min(USERS, QUESTIONS, WORKERS, DB_POOL_SIZE) < 1:
    raise SystemExit("Invalid LOAD settings")

schema = "mcp_load_" + uuid.uuid4().hex[:12]
pool = None
latencies = []
errors = []
lock = Lock()


def table(name):
    return sql.SQL(".").join([
        sql.Identifier(schema),
        sql.Identifier(name)
    ])


def one_user(user_id):
    started = time.perf_counter()
    conn = pool.getconn()

    try:
        conn.autocommit = False

        with conn.cursor() as cur:
            cur.execute(
                sql.SQL("""
                    INSERT INTO {} 
                    (user_id, name, current_index, score, attempted)
                    VALUES (%s, %s, %s, %s, %s)
                """).format(table("sessions")),
                (user_id, f"Load User {user_id}", 0, 0, 0)
            )

            answers = []
            score = 0

            for qid in range(1, QUESTIONS + 1):
                selected = qid % 4
                correct = int(selected == qid % 4)
                score += correct

                answers.append(
                    (user_id, qid, selected, correct)
                )

            execute_values(
                cur,
                sql.SQL("""
                    INSERT INTO {} 
                    (user_id, question_id, selected, is_correct)
                    VALUES %s
                """).format(table("answers")).as_string(conn),
                answers,
                page_size=1000
            )

            cur.execute(
                sql.SQL("""
                    UPDATE {}
                    SET current_index=%s, score=%s, attempted=%s
                    WHERE user_id=%s
                """).format(table("sessions")),
                (QUESTIONS, score, QUESTIONS, user_id)
            )

        conn.commit()

        elapsed = time.perf_counter() - started
        with lock:
            latencies.append(elapsed)

        return True

    except Exception as exc:
        conn.rollback()
        with lock:
            errors.append(
                f"User {user_id}: {type(exc).__name__}: {exc}"
            )
        return False

    finally:
        pool.putconn(conn)


def main():
    global pool

    admin = psycopg2.connect(
        DATABASE_URL,
        connect_timeout=15,
        application_name="mpsc_load_setup"
    )
    admin.autocommit = True

    try:
        with admin.cursor() as cur:
            cur.execute(
                sql.SQL("CREATE SCHEMA {}").format(
                    sql.Identifier(schema)
                )
            )

            cur.execute(
                sql.SQL("""
                    CREATE TABLE {} (
                        user_id BIGINT PRIMARY KEY,
                        name TEXT NOT NULL,
                        current_index INT NOT NULL,
                        score INT NOT NULL,
                        attempted INT NOT NULL
                    )
                """).format(table("sessions"))
            )

            cur.execute(
                sql.SQL("""
                    CREATE TABLE {} (
                        user_id BIGINT NOT NULL,
                        question_id INT NOT NULL,
                        selected INT NOT NULL,
                        is_correct INT NOT NULL,
                        PRIMARY KEY (user_id, question_id)
                    )
                """).format(table("answers"))
            )

        pool = ThreadedConnectionPool(
            1,
            DB_POOL_SIZE,
            dsn=DATABASE_URL,
            connect_timeout=15,
            application_name="mpsc_load_test"
        )

        print(
            f"Starting: {USERS} users, {QUESTIONS} questions, "
            f"{WORKERS} workers, pool {DB_POOL_SIZE}",
            flush=True
        )

        started = time.perf_counter()
        completed = 0

        with ThreadPoolExecutor(max_workers=WORKERS) as executor:
            futures = [
                executor.submit(one_user, uid)
                for uid in range(1, USERS + 1)
            ]

            for future in as_completed(futures):
                if future.result():
                    completed += 1

                if completed and completed % 100 == 0:
                    print(
                        f"Completed {completed}/{USERS}",
                        flush=True
                    )

        elapsed = time.perf_counter() - started

        check = pool.getconn()
        try:
            with check.cursor() as cur:
                cur.execute(
                    sql.SQL("SELECT COUNT(*) FROM {}").format(
                        table("sessions")
                    )
                )
                session_count = cur.fetchone()[0]

                cur.execute(
                    sql.SQL("SELECT COUNT(*) FROM {}").format(
                        table("answers")
                    )
                )
                answer_count = cur.fetchone()[0]
        finally:
            pool.putconn(check)

        print("\n=== LOAD TEST RESULT ===")
        print(f"Users requested: {USERS}")
        print(f"Sessions written: {session_count}")
        print(f"Answers written: {answer_count}")
        print(f"Expected answers: {USERS * QUESTIONS}")
        print(f"Elapsed seconds: {elapsed:.2f}")
        print(
            f"Throughput: {completed / elapsed:.2f} users/sec"
            if elapsed else "Throughput: N/A"
        )

        if latencies:
            print(
                f"User transaction p50: "
                f"{statistics.median(latencies):.3f} sec"
            )
            print(
                f"User transaction max: {max(latencies):.3f} sec"
            )

        print(f"Failed users: {len(errors)}")

        for error in errors[:10]:
            print("ERROR:", error)

        if (
            completed != USERS
            or session_count != USERS
            or answer_count != USERS * QUESTIONS
            or errors
        ):
            print("RESULT: FAIL")
            return 1

        print("RESULT: PASS")
        print("Database-only test; not a Telegram end-to-end test.")
        return 0

    finally:
        if pool is not None:
            pool.closeall()

        with admin.cursor() as cur:
            cur.execute(
                sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(
                    sql.Identifier(schema)
                )
            )

        admin.close()


if __name__ == "__main__":
    raise SystemExit(main())
