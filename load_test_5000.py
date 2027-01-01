#!/usr/bin/env python3
"""Non-destructive PostgreSQL load test for the MPSC Chaha Pani quiz bot.

This tests database session/answer writes only. It does NOT call Telegram and
cannot certify 5,000 real Telegram users. Requires DATABASE_URL and psycopg2.
A temporary schema is created and dropped at the end.
"""
import os
import sys
import time
import uuid
import statistics
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock

try:
    import psycopg2
    from psycopg2.pool import ThreadedConnectionPool
    from psycopg2 import sql
except ImportError:
    print('ERROR: psycopg2-binary install करा: pip install psycopg2-binary')
    sys.exit(2)

DATABASE_URL = os.getenv('DATABASE_URL')
if not DATABASE_URL:
    print('ERROR: DATABASE_URL environment variable सेट नाही.')
    sys.exit(2)

USERS = int(os.getenv('LOAD_USERS', '5000'))
QUESTIONS = int(os.getenv('LOAD_QUESTIONS', '20'))
WORKERS = int(os.getenv('LOAD_WORKERS', '50'))
DB_POOL_SIZE = int(os.getenv('LOAD_DB_POOL', '20'))
if min(USERS, QUESTIONS, WORKERS, DB_POOL_SIZE) < 1:
    raise SystemExit('सर्व LOAD_* values 1 किंवा त्यापेक्षा मोठ्या असाव्यात.')

schema = 'mcp_load_' + uuid.uuid4().hex[:12]
pool = None
latencies = []
lat_lock = Lock()
errors = []
err_lock = Lock()


def qualified(table):
    return sql.SQL('.').join([sql.Identifier(schema), sql.Identifier(table)])


def one_user(user_id):
    started = time.perf_counter()
    conn = pool.getconn()
    try:
        conn.autocommit = False
        with conn.cursor() as cur:
            cur.execute(sql.SQL('INSERT INTO {} (user_id, name, current_index, score, attempted) VALUES (%s,%s,0,0,0)').format(qualified('sessions')), (user_id, f'Load User {user_id}'))
            for qid in range(1, QUESTIONS + 1):
                selected = qid % 4
                correct = int(selected == (qid % 4))
                cur.execute(sql.SQL('INSERT INTO {} (user_id, question_id, selected, is_correct) VALUES (%s,%s,%s,%s)').format(qualified('answers')), (user_id, qid, selected, correct))
                cur.execute(sql.SQL('UPDATE {} SET current_index=%s, score=score+%s, attempted=attempted+1 WHERE user_id=%s').format(qualified('sessions')), (qid, 1 if correct else 0, user_id))
            conn.commit()
        elapsed = time.perf_counter() - started
        with lat_lock:
            latencies.append(elapsed)
        return elapsed
    except Exception as exc:
        conn.rollback()
        with err_lock:
            errors.append(f'user {user_id}: {type(exc).__name__}: {exc}')
        raise
    finally:
        pool.putconn(conn)


def percentile(values, p):
    ordered = sorted(values)
    if not ordered:
        return 0.0
    idx = min(len(ordered) - 1, max(0, int((p / 100) * len(ordered) + 0.999) - 1))
    return ordered[idx]


def main():
    global pool
    print(f'Preparing isolated schema: {schema}')
    admin = psycopg2.connect(DATABASE_URL, connect_timeout=15)
    admin.autocommit = True
    try:
        with admin.cursor() as cur:
            cur.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
            cur.execute(sql.SQL('CREATE TABLE {} (user_id BIGINT PRIMARY KEY, name TEXT NOT NULL, current_index INT NOT NULL, score INT NOT NULL, attempted INT NOT NULL)').format(qualified('sessions')))
            cur.execute(sql.SQL('CREATE TABLE {} (user_id BIGINT NOT NULL, question_id INT NOT NULL, selected INT NOT NULL, is_correct INT NOT NULL, PRIMARY KEY(user_id, question_id))').format(qualified('answers')))
        pool = ThreadedConnectionPool(1, DB_POOL_SIZE, dsn=DATABASE_URL, connect_timeout=15, application_name='mcp_load_test')
        print(f'Starting: {USERS} simulated users, {QUESTIONS} answers/user, {WORKERS} workers, DB pool {DB_POOL_SIZE}')
        wall_start = time.perf_counter()
        completed = 0
        with ThreadPoolExecutor(max_workers=WORKERS) as executor:
            futures = [executor.submit(one_user, uid) for uid in range(1, USERS + 1)]
            for future in as_completed(futures):
                try:
                    future.result()
                    completed += 1
                except Exception:
                    pass
                if completed and completed % 500 == 0:
                    print(f'Completed {completed}/{USERS}')
        wall = time.perf_counter() - wall_start
        check = pool.getconn()
        try:
            with check.cursor() as cur:
                cur.execute(sql.SQL('SELECT COUNT(*) FROM {}').format(qualified('sessions')))
                session_count = cur.fetchone()[0]
                cur.execute(sql.SQL('SELECT COUNT(*) FROM {}').format(qualified('answers')))
                answer_count = cur.fetchone()[0]
        finally:
            pool.putconn(check)
        print('\n=== DATABASE LOAD TEST RESULT ===')
        print(f'Users requested: {USERS}')
        print(f'Sessions written: {session_count}')
        print(f'Answers written: {answer_count} / expected {USERS * QUESTIONS}')
        print(f'Elapsed wall time: {wall:.2f} sec')
        print(f'Throughput: {completed / wall:.2f} users/sec' if wall else 'Throughput: n/a')
        if latencies:
            print(f'Per-user transaction p50: {percentile(latencies,50):.3f} sec')
            print(f'Per-user transaction p95: {percentile(latencies,95):.3f} sec')
            print(f'Per-user transaction max: {max(latencies):.3f} sec')
        print(f'Failed users: {len(errors)}')
        if errors:
            for item in errors[:10]:
                print('ERROR:', item)
        if session_count != USERS or answer_count != USERS * QUESTIONS or errors:
            print('\nRESULT: FAIL — database writes did not all complete.')
            return 1
        print('\nRESULT: PASS — database-only synthetic test completed.')
        print('NOTE: This is NOT a Telegram/API/end-to-end 5,000-user certification.')
        return 0
    finally:
        if pool is not None:
            pool.closeall()
            pool = None
        with admin.cursor() as cur:
            cur.execute(sql.SQL('DROP SCHEMA IF EXISTS {} CASCADE').format(sql.Identifier(schema)))
        admin.close()


if __name__ == '__main__':
    raise SystemExit(main())
