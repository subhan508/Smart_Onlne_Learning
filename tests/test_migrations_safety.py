"""
Migration Safety & Hardening Tests (SQLite real + PostgreSQL simulated).

NOTE: No live PostgreSQL server (psql/postgres/docker) is installed in this environment.
PostgreSQL tests below use stateful Python simulations verifying exact SQL text,
ordering, advisory lock acquisition/release, no silent rollback, and fail-fast behavior.
They MUST NOT be conflated with live PostgreSQL integration tests.
"""

import sqlite3
import threading
import time
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch
import pytest
from werkzeug.security import generate_password_hash

from app import create_app
from database.database import (
    POSTGRES_INDEXES,
    PG_MIGRATION_ADVISORY_LOCK_ID,
    PostgresDBWrapper,
    init_db,
    query_db,
    execute_db,
    _migrate_existing_columns,
)
from database.seed import seed_all


class TestSQLiteLegacyMigrationPreservation:
    def test_preserves_existing_users_and_otp_records_and_foreign_keys_on(self, tmp_path):
        db_path = str(tmp_path / 'legacy_with_otps.db')
        conn = sqlite3.connect(db_path)
        conn.executescript('''
            CREATE TABLE users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'approved',
                rejection_reason TEXT DEFAULT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                profile_image TEXT DEFAULT NULL,
                streak_days INTEGER NOT NULL DEFAULT 0,
                last_active_date DATE DEFAULT NULL,
                last_login TIMESTAMP DEFAULT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE email_otps (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                email TEXT NOT NULL,
                otp_code_hash TEXT NOT NULL,
                otp_type TEXT NOT NULL CHECK (otp_type IN ('registration', 'password_reset')),
                expires_at TIMESTAMP NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 5,
                is_used INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );
        ''')
        pwd_hash = generate_password_hash('StrongP@ss123!')
        conn.execute(
            "INSERT INTO users (id, name, email, password_hash, role, status, is_active) VALUES (7, 'Keep User', 'keep@test.com', ?, 'student', 'approved', 1)",
            (pwd_hash,),
        )
        exp = (datetime.utcnow() + timedelta(minutes=5)).strftime('%Y-%m-%d %H:%M:%S')
        conn.execute(
            "INSERT INTO email_otps (id, user_id, email, otp_code_hash, otp_type, expires_at, attempts, max_attempts, is_used) VALUES (42, 7, 'keep@test.com', 'hash_abc', 'registration', ?, 2, 5, 0)",
            (exp,),
        )
        conn.commit()
        conn.close()

        app = create_app()
        app.config['TESTING'] = True
        app.config['DATABASE'] = db_path
        app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{db_path}'

        with app.app_context():
            init_db(app)
            init_db(app)  # second run must be idempotent

            # User preserved with safe defaults
            u = query_db("SELECT * FROM users WHERE id = 7", one=True)
            assert u is not None
            assert u['email'] == 'keep@test.com'
            assert u['email_verified'] == 1
            assert u['session_version'] == 0
            assert u['email_notifications_enabled'] == 1

            # Existing OTP row preserved verbatim (ID, user_id, hash, attempts, is_used)
            otp = query_db("SELECT * FROM email_otps WHERE id = 42", one=True)
            assert otp is not None
            assert otp['user_id'] == 7
            assert otp['otp_code_hash'] == 'hash_abc'
            assert otp['attempts'] == 2
            assert otp['max_attempts'] == 5
            assert otp['is_used'] == 0

            # Upgraded CHECK constraint accepts 'email_change'
            execute_db(
                "INSERT INTO email_otps (user_id, email, otp_code_hash, otp_type, expires_at, attempts, max_attempts, is_used) VALUES (7, 'new@test.com', 'h2', 'email_change', ?, 0, 5, 0)",
                [exp],
            )

            # Foreign keys remain enabled after rebuild
            fk = query_db("PRAGMA foreign_keys", one=True)
            assert fk[0] == 1

            # Redundant token_hash index is NOT created
            idx_rows = query_db("PRAGMA index_list(password_reset_tokens)")
            idx_names = {r['name'] for r in idx_rows}
            assert 'idx_password_reset_tokens_hash' not in idx_names
            assert 'idx_password_reset_tokens_user' in idx_names


class TestPostgresDBWrapperFixes:
    def test_system_settings_insert_does_not_append_returning_id(self):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_conn.cursor.return_value = mock_cur
        wrapper = PostgresDBWrapper(mock_conn, driver='psycopg2')

        wrapper.execute(
            "INSERT INTO system_settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO NOTHING",
            ('otp_expiry_minutes', '5'),
        )
        sql = mock_cur.execute.call_args[0][0]
        assert 'RETURNING' not in sql.upper()
        mock_conn.rollback.assert_not_called()

    def test_system_settings_plain_insert_does_not_append_returning_id(self):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_conn.cursor.return_value = mock_cur
        wrapper = PostgresDBWrapper(mock_conn, driver='psycopg2')

        wrapper.execute(
            "INSERT INTO system_settings (key, value, updated_at, updated_by) VALUES (?, ?, ?, ?)",
            ('registration_enabled', '1', None, None),
        )
        sql = mock_cur.execute.call_args[0][0]
        assert 'RETURNING' not in sql.upper()
        mock_conn.rollback.assert_not_called()

    def test_on_conflict_insert_skips_returning_id(self):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_conn.cursor.return_value = mock_cur
        wrapper = PostgresDBWrapper(mock_conn, driver='psycopg2')

        wrapper.execute(
            "INSERT INTO users (name, email) VALUES (?, ?) ON CONFLICT (email) DO NOTHING",
            ('A', 'a@b.com'),
        )
        sql = mock_cur.execute.call_args[0][0]
        assert 'RETURNING' not in sql.upper()
        mock_conn.rollback.assert_not_called()

    def test_execute_error_does_not_silently_rollback_transaction(self):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_cur.execute.side_effect = RuntimeError('Simulated DB error')
        mock_conn.cursor.return_value = mock_cur
        wrapper = PostgresDBWrapper(mock_conn, driver='psycopg2')

        with pytest.raises(RuntimeError, match='Simulated DB error'):
            wrapper.execute("INSERT INTO users (name, email) VALUES (?, ?)", ('X', 'x@y.com'))
        mock_conn.rollback.assert_not_called()


class FakePostgresDB:
    """Minimal stateful simulator for verifying PostgreSQL migration SQL order, locking, and fail-fast behavior."""

    def __init__(self, users_cols=None, otp_constraint_def=None, fail_on_substring=None, advisory_mutex=None):
        self.users_cols = set(users_cols or ['id', 'name', 'email', 'password_hash', 'role', 'status', 'is_active'])
        self.otp_constraint_def = otp_constraint_def
        self.fail_on_substring = fail_on_substring
        self.advisory_mutex = advisory_mutex
        self.executed = []
        self.commits = 0
        self.rollbacks = 0
        self.in_failed_tx = False
        self.lock_events = []

    def execute(self, sql, args=()):
        self.executed.append((sql, args))

        if 'pg_advisory_lock(' in sql:
            if self.advisory_mutex:
                self.advisory_mutex.acquire()
            self.lock_events.append('acquire')
            return _FakeCursor([])

        if 'pg_advisory_unlock(' in sql:
            self.lock_events.append('release')
            if self.advisory_mutex:
                self.advisory_mutex.release()
            return _FakeCursor([])

        if self.in_failed_tx:
            raise RuntimeError('InFailedSqlTransaction')

        if self.fail_on_substring and self.fail_on_substring in sql:
            self.in_failed_tx = True
            raise RuntimeError(f'Simulated failure on: {self.fail_on_substring}')

        if 'information_schema.columns' in sql:
            assert 'table_schema = current_schema()' in sql, f'Missing schema filter in: {sql}'
            tbl = args[0] if args else None
            if tbl == 'users':
                return _FakeCursor([{'column_name': c} for c in self.users_cols])
            if tbl == 'email_otps':
                return _FakeCursor([{'column_name': c} for c in ('id', 'user_id', 'email', 'otp_code_hash', 'otp_type', 'attempts', 'max_attempts', 'is_used')])
            return _FakeCursor([])

        if 'pg_constraint' in sql:
            if self.otp_constraint_def is None:
                return _FakeCursor([])
            return _FakeCursor([{'conname': 'email_otps_otp_type_check', 'condef': self.otp_constraint_def}])

        if 'ALTER TABLE users ADD COLUMN email_verified ' in sql:
            self.users_cols.add('email_verified')

        if 'ADD CONSTRAINT email_otps_otp_type_check' in sql:
            self.otp_constraint_def = "CHECK (otp_type IN ('registration', 'password_reset', 'email_change'))"

        if 'CREATE INDEX IF NOT EXISTS idx_users_email_verified' in sql:
            if 'email_verified' not in self.users_cols:
                self.in_failed_tx = True
                raise RuntimeError('UndefinedColumn: column "email_verified" does not exist')

        if sql.strip().upper().startswith('INSERT INTO SYSTEM_SETTINGS'):
            assert 'RETURNING' not in sql.upper()

        return _FakeCursor([])

    def commit(self):
        if self.in_failed_tx:
            raise RuntimeError('Cannot commit aborted transaction')
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1
        self.in_failed_tx = False

    def close(self):
        pass


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def close(self):
        pass


class TestSimulatedPostgresMigration:
    def test_order_schema_filter_lock_and_idempotency(self, tmp_path):
        app = create_app()
        app.config['TESTING'] = True
        app.config['SQLALCHEMY_DATABASE_URI'] = 'postgresql+psycopg2://u:p@localhost:5432/db'

        fake_db = FakePostgresDB(otp_constraint_def="CHECK (otp_type IN ('registration', 'password_reset'))")

        with patch('database.database.get_db', return_value=fake_db), \
             patch('database.database.close_db'), \
             patch('database.models.db.create_all'):
            init_db(app)

        sqls = [s for s, _ in fake_db.executed]
        lock_idx = next(i for i, s in enumerate(sqls) if 'pg_advisory_lock' in s)
        add_ev_idx = next(i for i, s in enumerate(sqls) if 'ADD COLUMN email_verified ' in s)
        idx_ev_idx = next(i for i, s in enumerate(sqls) if 'idx_users_email_verified' in s)
        unlock_idx = next(i for i, s in enumerate(sqls) if 'pg_advisory_unlock' in s)

        assert lock_idx < add_ev_idx < idx_ev_idx < unlock_idx
        assert fake_db.lock_events == ['acquire', 'release']
        assert 'idx_password_reset_tokens_hash' not in ' '.join(POSTGRES_INDEXES)

        # Second run should NOT drop/re-add the constraint because it already includes 'email_change'
        fake_db.executed.clear()
        with patch('database.database.get_db', return_value=fake_db), \
             patch('database.database.close_db'), \
             patch('database.models.db.create_all'):
            init_db(app)
        second_sqls = [s for s, _ in fake_db.executed]
        assert not any('DROP CONSTRAINT' in s for s in second_sqls)
        assert not any('ADD CONSTRAINT' in s for s in second_sqls)

    def test_migration_failure_rolls_back_propagates_and_releases_lock(self):
        app = create_app()
        app.config['TESTING'] = True
        app.config['SQLALCHEMY_DATABASE_URI'] = 'postgresql+psycopg2://u:p@localhost:5432/db'

        fake_db = FakePostgresDB(fail_on_substring='ADD COLUMN session_version')

        with patch('database.database.get_db', return_value=fake_db), \
             patch('database.database.close_db'), \
             patch('database.models.db.create_all'):
            with pytest.raises(RuntimeError, match='session_version'):
                init_db(app)

        assert fake_db.rollbacks >= 1
        assert fake_db.lock_events == ['acquire', 'release']

    def test_concurrent_workers_serialized_by_advisory_lock(self):
        mutex = threading.Lock()
        active_inside = {'count': 0, 'max': 0}
        state_lock = threading.Lock()
        errors = []
        shared_cols = ['id', 'name', 'email', 'password_hash', 'role', 'status', 'is_active']
        local_dbs = threading.local()

        def get_thread_db():
            if not hasattr(local_dbs, 'db'):
                local_dbs.db = FakePostgresDB(users_cols=shared_cols, advisory_mutex=mutex)
            return local_dbs.db

        def slow_create_all():
            with state_lock:
                active_inside['count'] += 1
                active_inside['max'] = max(active_inside['max'], active_inside['count'])
            time.sleep(0.05)
            with state_lock:
                active_inside['count'] -= 1

        def run_worker():
            try:
                from config import Config

                class PgTestConfig(Config):
                    TESTING = True
                    SQLALCHEMY_DATABASE_URI = 'postgresql+psycopg2://u:p@localhost:5432/db'

                app = create_app(PgTestConfig)
                init_db(app)
            except Exception as err:
                errors.append(err)

        with patch('database.database.get_db', side_effect=get_thread_db), \
             patch('database.database.close_db'), \
             patch('database.models.db.create_all', side_effect=slow_create_all):
            t1 = threading.Thread(target=run_worker)
            t2 = threading.Thread(target=run_worker)
            t1.start()
            t2.start()
            t1.join()
            t2.join()

        assert not errors, f"Worker errors: {errors}"
        assert active_inside['max'] == 1


class TestProductionSeedSafety:
    def test_seed_does_not_overwrite_admin_course_changes_or_recreate_demo_users_in_prod(self, tmp_path):
        db_path = str(tmp_path / 'prod_seed.db')
        app = create_app()
        app.config['TESTING'] = True
        app.config['DATABASE'] = db_path
        app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{db_path}'
        app.config['FLASK_ENV'] = 'production'

        with app.app_context():
            init_db(app)
            # First seed on empty DB populates core accounts & courses
            seed_all(app)
            # Simulate admin unpublishing a core course and deleting the weak demo admin user
            execute_db(
                "UPDATE courses SET is_published = 0, approval_status = 'draft' WHERE title = 'Introduction to Python Programming'"
            )
            demo_row = query_db("SELECT id FROM users WHERE email = 'demo@smartlearn.com'", one=True)
            execute_db("DELETE FROM enrollments WHERE student_id = ?", [demo_row['id']])
            execute_db("DELETE FROM users WHERE id = ?", [demo_row['id']])

            # Re-run seed in production mode
            seed_all(app)

            course = query_db(
                "SELECT is_published, approval_status FROM courses WHERE title = 'Introduction to Python Programming'",
                one=True,
            )
            assert course['is_published'] == 0
            assert course['approval_status'] == 'draft'

            demo_user = query_db("SELECT id FROM users WHERE email = 'demo@smartlearn.com'", one=True)
            assert demo_user is None
