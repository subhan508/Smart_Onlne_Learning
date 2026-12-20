"""
Database helper module for Smart Online Learning System.
Provides functions to connect, query, initialise, and migrate SQLite / PostgreSQL databases.
Seamlessly supports SQLite (local development and pytest) and PostgreSQL (Render cloud production).
"""

import os
import re
import sqlite3
from flask import g, current_app


PG_MIGRATION_ADVISORY_LOCK_ID = 7391845201

# Tables whose primary key is not an integer `id` column (skip automatic `RETURNING id`)
TABLES_WITHOUT_ID = frozenset({'system_settings'})

POSTGRES_INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_users_email ON users(email)",
    "CREATE INDEX IF NOT EXISTS idx_users_status ON users(status)",
    "CREATE INDEX IF NOT EXISTS idx_users_email_verified ON users(email_verified)",
    "CREATE INDEX IF NOT EXISTS idx_email_otps_email ON email_otps(email)",
    "CREATE INDEX IF NOT EXISTS idx_password_reset_tokens_user ON password_reset_tokens(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_emotion_logs_student ON emotion_logs(student_id)",
    "CREATE INDEX IF NOT EXISTS idx_emotion_logs_timestamp ON emotion_logs(timestamp)",
    "CREATE INDEX IF NOT EXISTS idx_quiz_attempts_student ON quiz_attempts(student_id)",
    "CREATE INDEX IF NOT EXISTS idx_enrollments_student ON enrollments(student_id)",
    "CREATE INDEX IF NOT EXISTS idx_enrollments_course ON enrollments(course_id)",
    "CREATE INDEX IF NOT EXISTS idx_lessons_course ON lessons(course_id)",
    "CREATE INDEX IF NOT EXISTS idx_learning_progress_student ON learning_progress(student_id)",
    "CREATE INDEX IF NOT EXISTS idx_notifications_user ON notifications(user_id, is_read)",
    "CREATE INDEX IF NOT EXISTS idx_audit_logs_action ON audit_logs(action, created_at)"
]


def is_postgres():
    """Check if the current application is configured to use PostgreSQL."""
    uri = current_app.config.get('SQLALCHEMY_DATABASE_URI', '') or ''
    return uri.startswith(('postgresql://', 'postgres://', 'postgresql+'))


class DBRow(dict):
    """
    Row object supporting both dictionary key access and integer index access,
    mirroring the behavior of sqlite3.Row for PostgreSQL queries.
    """
    def __init__(self, mapping, values=None):
        super().__init__(mapping)
        self._values = tuple(values) if values is not None else tuple(mapping.values())

    def __getitem__(self, key):
        if isinstance(key, int):
            return self._values[key]
        return super().__getitem__(key)


class PostgresCursorWrapper:
    """
    Wraps a database cursor to provide a sqlite3-compatible interface:
    - Dict-like and index-based row access (via DBRow or DictRow)
    - lastrowid property populated on INSERT statements
    - rowcount property
    - Standard fetchone(), fetchall(), close(), iteration
    """
    def __init__(self, cursor, lastrowid=None):
        self._cursor = cursor
        self.lastrowid = lastrowid

    def _wrap(self, row):
        if row is None:
            return None
        if isinstance(row, DBRow):
            return row
        # If it's a psycopg2 DictRow, it already supports row['id'] and row[0]
        if hasattr(row, 'keys') and hasattr(row, '__getitem__'):
            try:
                _ = row[0]
                return row
            except (KeyError, TypeError):
                return DBRow(row)
        if hasattr(self._cursor, 'description') and self._cursor.description:
            cols = [col[0] if isinstance(col, tuple) else col.name for col in self._cursor.description]
            return DBRow(dict(zip(cols, row)), row)
        return row

    def fetchone(self):
        return self._wrap(self._cursor.fetchone())

    def fetchall(self):
        rows = self._cursor.fetchall()
        return [self._wrap(r) for r in rows] if rows else []

    def close(self):
        self._cursor.close()

    @property
    def rowcount(self):
        return self._cursor.rowcount

    def __iter__(self):
        for row in self._cursor:
            yield self._wrap(row)


class PostgresDBWrapper:
    """
    Wraps a PostgreSQL connection (psycopg2 or psycopg) to provide a sqlite3.Connection-compatible interface:
    - Automatic translation of '?' parameter placeholders to '%s'
    - Automatic RETURNING id capture for INSERT statements so cursor.lastrowid works
    - commit(), rollback(), close()
    - executescript() for running multiple SQL statements
    """
    def __init__(self, conn, driver='psycopg2'):
        self._conn = conn
        self.driver = driver

    def execute(self, query, args=()):
        # Convert SQLite '?' placeholders to PostgreSQL '%s'
        pg_query = query.replace('?', '%s')
        args_tuple = tuple(args) if args is not None else ()

        if self.driver == 'psycopg2':
            import psycopg2.extras
            cur = self._conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
        else:
            cur = self._conn.cursor()

        # Check if INSERT statement without RETURNING clause
        insert_match = re.search(r'^\s*INSERT\s+INTO\s+["\']?([a-zA-Z0-9_]+)["\']?', pg_query, re.IGNORECASE)
        is_insert = bool(insert_match)
        target_table = insert_match.group(1).lower() if insert_match else None
        has_returning = 'RETURNING' in pg_query.upper()
        has_on_conflict = 'ON CONFLICT' in pg_query.upper()
        should_return_id = (
            is_insert
            and not has_returning
            and not has_on_conflict
            and target_table not in TABLES_WITHOUT_ID
        )

        if should_return_id:
            pg_query_with_returning = pg_query.rstrip().rstrip(';') + ' RETURNING id'
            cur.execute(pg_query_with_returning, args_tuple)
            row = cur.fetchone()
            lastrowid = None
            if row is not None:
                if hasattr(row, 'keys') and 'id' in row.keys():
                    lastrowid = row['id']
                elif isinstance(row, dict):
                    lastrowid = row.get('id')
                elif isinstance(row, (tuple, list)):
                    lastrowid = row[0]
                else:
                    try:
                        lastrowid = row[0]
                    except Exception:
                        lastrowid = None
            return PostgresCursorWrapper(cur, lastrowid=lastrowid)
        else:
            cur.execute(pg_query, args_tuple)
            return PostgresCursorWrapper(cur)

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()

    def executescript(self, script):
        cur = self._conn.cursor()
        cur.execute(script)
        self._conn.commit()
        cur.close()


def get_db():
    """
    Get a database connection for the current request.
    Stores the connection in Flask's 'g' object so it is reused
    within the same request and properly closed afterwards.
    Supports both SQLite and PostgreSQL automatically.
    """
    if 'db' not in g:
        if is_postgres():
            raw_url = current_app.config['SQLALCHEMY_DATABASE_URI']
            # Convert SQLAlchemy dialect format (postgresql+psycopg2://) to libpq format (postgresql://)
            conn_url = re.sub(r'^postgresql\+[a-zA-Z0-9_]+://', 'postgresql://', raw_url)
            # Try psycopg2 first (standard production driver), fallback to psycopg (v3)
            try:
                import psycopg2
                import psycopg2.extras
                conn = psycopg2.connect(conn_url)
                g.db = PostgresDBWrapper(conn, driver='psycopg2')
            except ImportError:
                import psycopg
                conn = psycopg.connect(conn_url)
                g.db = PostgresDBWrapper(conn, driver='psycopg')
        else:
            g.db = sqlite3.connect(
                current_app.config['DATABASE'],
                detect_types=sqlite3.PARSE_DECLTYPES
            )
            # Return rows as sqlite3.Row objects (dict-like access)
            g.db.row_factory = sqlite3.Row
            # Enable foreign key support
            g.db.execute('PRAGMA foreign_keys = ON')
    return g.db


def close_db(e=None):
    """Close the database connection at the end of a request."""
    db = g.pop('db', None)
    if db is not None:
        db.close()


def _pg_exec_savepoint(db, sp_name, sql, args=()):
    """
    Execute an optional/recoverable PostgreSQL statement inside a SAVEPOINT so any
    error rolls back ONLY that statement instead of poisoning the whole transaction.
    Returns True if executed cleanly, False if rolled back to savepoint.
    """
    db.execute(f"SAVEPOINT {sp_name}")
    try:
        db.execute(sql, args)
        db.execute(f"RELEASE SAVEPOINT {sp_name}")
        return True
    except Exception:
        db.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
        db.execute(f"RELEASE SAVEPOINT {sp_name}")
        return False


def _pg_get_columns(db, table_name):
    cur = db.execute(
        """
        SELECT column_name FROM information_schema.columns
        WHERE table_schema = current_schema() AND table_name = ?
        """,
        (table_name,),
    )
    return {row['column_name'] for row in cur.fetchall()}


def _pg_ensure_email_otp_check_constraint(db):
    """
    Update email_otps CHECK constraint to allow ('registration', 'password_reset', 'email_change')
    ONLY when missing or outdated — avoids unnecessary ACCESS EXCLUSIVE locks on repeat startups.
    """
    row = db.execute(
        """
        SELECT c.conname, pg_get_constraintdef(c.oid) AS condef
        FROM pg_constraint c
        JOIN pg_class t ON c.conrelid = t.oid
        JOIN pg_namespace n ON t.relnamespace = n.oid
        WHERE n.nspname = current_schema()
          AND t.relname = 'email_otps'
          AND c.contype = 'c'
          AND pg_get_constraintdef(c.oid) LIKE ?
        LIMIT 1
        """,
        ('%otp_type%',),
    ).fetchone()

    if row and row['condef'] and 'email_change' in row['condef']:
        return

    if row and row['conname']:
        conname = row['conname'].replace('"', '""')
        db.execute(f'ALTER TABLE email_otps DROP CONSTRAINT IF EXISTS "{conname}"')
    else:
        db.execute("ALTER TABLE email_otps DROP CONSTRAINT IF EXISTS email_otps_otp_type_check")

    db.execute(
        "ALTER TABLE email_otps ADD CONSTRAINT email_otps_otp_type_check "
        "CHECK (otp_type IN ('registration', 'password_reset', 'email_change'))"
    )


def _migrate_existing_columns(db):
    """
    Add new columns/tables/constraints to existing schemas safely and idempotently.
    Fail-fast on required migration failures: rolls back and re-raises so startup
    never reports healthy initialization with an incomplete schema.
    """
    try:
        if is_postgres():
            user_cols = _pg_get_columns(db, 'users')
            if user_cols:
                if 'status' not in user_cols:
                    db.execute("ALTER TABLE users ADD COLUMN status VARCHAR(20) NOT NULL DEFAULT 'approved'")
                if 'rejection_reason' not in user_cols:
                    db.execute("ALTER TABLE users ADD COLUMN rejection_reason TEXT DEFAULT NULL")
                if 'streak_days' not in user_cols:
                    db.execute("ALTER TABLE users ADD COLUMN streak_days INTEGER NOT NULL DEFAULT 0")
                else:
                    db.execute("ALTER TABLE users ALTER COLUMN streak_days SET DEFAULT 0")
                    db.execute("UPDATE users SET streak_days = 0 WHERE streak_days IS NULL")
                if 'last_active_date' not in user_cols:
                    db.execute("ALTER TABLE users ADD COLUMN last_active_date DATE DEFAULT NULL")
                if 'last_login' not in user_cols:
                    db.execute("ALTER TABLE users ADD COLUMN last_login TIMESTAMP DEFAULT NULL")
                if 'is_active' not in user_cols:
                    db.execute("ALTER TABLE users ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1")
                else:
                    db.execute("ALTER TABLE users ALTER COLUMN is_active SET DEFAULT 1")
                    db.execute("UPDATE users SET is_active = 1 WHERE is_active IS NULL")
                if 'email_verified' not in user_cols:
                    db.execute("ALTER TABLE users ADD COLUMN email_verified INTEGER NOT NULL DEFAULT 1")
                else:
                    db.execute("ALTER TABLE users ALTER COLUMN email_verified SET DEFAULT 1")
                    db.execute("UPDATE users SET email_verified = 1 WHERE email_verified IS NULL")
                if 'email_verified_at' not in user_cols:
                    db.execute("ALTER TABLE users ADD COLUMN email_verified_at TIMESTAMP DEFAULT NULL")
                if 'session_version' not in user_cols:
                    db.execute("ALTER TABLE users ADD COLUMN session_version INTEGER NOT NULL DEFAULT 0")
                else:
                    db.execute("ALTER TABLE users ALTER COLUMN session_version SET DEFAULT 0")
                    db.execute("UPDATE users SET session_version = 0 WHERE session_version IS NULL")
                if 'pending_email' not in user_cols:
                    db.execute("ALTER TABLE users ADD COLUMN pending_email VARCHAR(150) DEFAULT NULL")
                if 'email_notifications_enabled' not in user_cols:
                    db.execute("ALTER TABLE users ADD COLUMN email_notifications_enabled INTEGER NOT NULL DEFAULT 1")
                else:
                    db.execute("ALTER TABLE users ALTER COLUMN email_notifications_enabled SET DEFAULT 1")
                    db.execute("UPDATE users SET email_notifications_enabled = 1 WHERE email_notifications_enabled IS NULL")

            course_cols = _pg_get_columns(db, 'courses')
            if course_cols:
                if 'approval_status' not in course_cols:
                    db.execute("ALTER TABLE courses ADD COLUMN approval_status VARCHAR(20) NOT NULL DEFAULT 'approved'")
                else:
                    db.execute("ALTER TABLE courses ALTER COLUMN approval_status SET DEFAULT 'approved'")
                    db.execute("UPDATE courses SET approval_status = 'approved' WHERE approval_status IS NULL")
                if 'is_published' in course_cols:
                    db.execute("ALTER TABLE courses ALTER COLUMN is_published SET DEFAULT 0")
                if 'rejection_reason' not in course_cols:
                    db.execute("ALTER TABLE courses ADD COLUMN rejection_reason TEXT DEFAULT NULL")

            lp_cols = _pg_get_columns(db, 'learning_progress')
            if lp_cols and 'is_completed' in lp_cols:
                db.execute("ALTER TABLE learning_progress ALTER COLUMN is_completed SET DEFAULT 0")
                db.execute("UPDATE learning_progress SET is_completed = 0 WHERE is_completed IS NULL")

            rec_cols = _pg_get_columns(db, 'recommendations')
            if rec_cols and 'is_dismissed' in rec_cols:
                db.execute("ALTER TABLE recommendations ALTER COLUMN is_dismissed SET DEFAULT 0")
                db.execute("UPDATE recommendations SET is_dismissed = 0 WHERE is_dismissed IS NULL")

            otp_cols = _pg_get_columns(db, 'email_otps')
            if otp_cols:
                if 'attempts' in otp_cols:
                    db.execute("ALTER TABLE email_otps ALTER COLUMN attempts SET DEFAULT 0")
                    db.execute("UPDATE email_otps SET attempts = 0 WHERE attempts IS NULL")
                if 'max_attempts' in otp_cols:
                    db.execute("ALTER TABLE email_otps ALTER COLUMN max_attempts SET DEFAULT 5")
                    db.execute("UPDATE email_otps SET max_attempts = 5 WHERE max_attempts IS NULL")
                if 'is_used' in otp_cols:
                    db.execute("ALTER TABLE email_otps ALTER COLUMN is_used SET DEFAULT 0")
                    db.execute("UPDATE email_otps SET is_used = 0 WHERE is_used IS NULL")
                if 'otp_type' in otp_cols:
                    db.execute("ALTER TABLE email_otps ALTER COLUMN otp_type SET DEFAULT 'registration'")
                    _pg_ensure_email_otp_check_constraint(db)

            # Ensure password_reset_tokens and system_settings exist with safe defaults
            db.execute("""
                CREATE TABLE IF NOT EXISTS password_reset_tokens (
                    id SERIAL PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    token_hash VARCHAR(128) NOT NULL UNIQUE,
                    expires_at TIMESTAMP NOT NULL,
                    is_used INTEGER NOT NULL DEFAULT 0,
                    ip_address VARCHAR(45) DEFAULT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    used_at TIMESTAMP DEFAULT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS system_settings (
                    key VARCHAR(100) PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_by INTEGER REFERENCES users(id) ON DELETE SET NULL
                )
            """)

            # Seed default system settings non-destructively (no RETURNING id; table PK is `key`)
            for k, v in (
                ('registration_enabled', '1'),
                ('otp_expiry_minutes', '5'),
                ('otp_cooldown_seconds', '60'),
            ):
                db.execute(
                    "INSERT INTO system_settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO NOTHING",
                    (k, v)
                )

            db.commit()
        else:
            # SQLite migration check
            cur = db.execute("PRAGMA table_info(users)")
            user_cols = {row['name'] for row in cur.fetchall()}
            if user_cols:
                if 'status' not in user_cols:
                    db.execute("ALTER TABLE users ADD COLUMN status TEXT NOT NULL DEFAULT 'approved'")
                if 'rejection_reason' not in user_cols:
                    db.execute("ALTER TABLE users ADD COLUMN rejection_reason TEXT DEFAULT NULL")
                if 'streak_days' not in user_cols:
                    db.execute("ALTER TABLE users ADD COLUMN streak_days INTEGER NOT NULL DEFAULT 0")
                if 'last_active_date' not in user_cols:
                    db.execute("ALTER TABLE users ADD COLUMN last_active_date DATE DEFAULT NULL")
                if 'last_login' not in user_cols:
                    db.execute("ALTER TABLE users ADD COLUMN last_login TIMESTAMP DEFAULT NULL")
                if 'is_active' not in user_cols:
                    db.execute("ALTER TABLE users ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1")
                if 'email_verified' not in user_cols:
                    db.execute("ALTER TABLE users ADD COLUMN email_verified INTEGER NOT NULL DEFAULT 1")
                if 'email_verified_at' not in user_cols:
                    db.execute("ALTER TABLE users ADD COLUMN email_verified_at TIMESTAMP DEFAULT NULL")
                if 'session_version' not in user_cols:
                    db.execute("ALTER TABLE users ADD COLUMN session_version INTEGER NOT NULL DEFAULT 0")
                if 'pending_email' not in user_cols:
                    db.execute("ALTER TABLE users ADD COLUMN pending_email TEXT DEFAULT NULL")
                if 'email_notifications_enabled' not in user_cols:
                    db.execute("ALTER TABLE users ADD COLUMN email_notifications_enabled INTEGER NOT NULL DEFAULT 1")

            cur = db.execute("PRAGMA table_info(courses)")
            course_cols = {row['name'] for row in cur.fetchall()}
            if course_cols:
                if 'approval_status' not in course_cols:
                    db.execute("ALTER TABLE courses ADD COLUMN approval_status TEXT NOT NULL DEFAULT 'approved'")
                if 'rejection_reason' not in course_cols:
                    db.execute("ALTER TABLE courses ADD COLUMN rejection_reason TEXT DEFAULT NULL")

            cur = db.execute("PRAGMA table_info(email_otps)")
            otp_cols = {row['name'] for row in cur.fetchall()}
            if otp_cols:
                if 'attempts' not in otp_cols:
                    db.execute("ALTER TABLE email_otps ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
                if 'max_attempts' not in otp_cols:
                    db.execute("ALTER TABLE email_otps ADD COLUMN max_attempts INTEGER NOT NULL DEFAULT 5")
                if 'is_used' not in otp_cols:
                    db.execute("ALTER TABLE email_otps ADD COLUMN is_used INTEGER NOT NULL DEFAULT 0")

            # Commit pending ALTER TABLE statements BEFORE toggling PRAGMA foreign_keys
            db.commit()

            # Upgrade SQLite CHECK constraint on email_otps.otp_type if needed to allow 'email_change'
            if otp_cols:
                tbl_row = db.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='email_otps'"
                ).fetchone()
                if tbl_row and tbl_row['sql'] and 'email_change' not in tbl_row['sql']:
                    # Ensure no active transaction before changing PRAGMA foreign_keys
                    db.commit()
                    db.execute("PRAGMA foreign_keys = OFF")
                    try:
                        db.execute("BEGIN")
                        db.execute("""
                            CREATE TABLE email_otps_new (
                                id INTEGER PRIMARY KEY AUTOINCREMENT,
                                user_id INTEGER,
                                email TEXT NOT NULL,
                                otp_code_hash TEXT NOT NULL,
                                otp_type TEXT NOT NULL CHECK (otp_type IN ('registration', 'password_reset', 'email_change')),
                                expires_at TIMESTAMP NOT NULL,
                                attempts INTEGER NOT NULL DEFAULT 0,
                                max_attempts INTEGER NOT NULL DEFAULT 5,
                                is_used INTEGER NOT NULL DEFAULT 0,
                                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                            )
                        """)
                        db.execute("""
                            INSERT INTO email_otps_new (id, user_id, email, otp_code_hash, otp_type, expires_at, attempts, max_attempts, is_used, created_at)
                            SELECT id, user_id, email, otp_code_hash, otp_type, expires_at, attempts, max_attempts, is_used, created_at
                            FROM email_otps
                        """)
                        db.execute("DROP TABLE email_otps")
                        db.execute("ALTER TABLE email_otps_new RENAME TO email_otps")
                        db.execute("CREATE INDEX IF NOT EXISTS idx_email_otps_email ON email_otps(email)")
                        db.commit()
                    except Exception:
                        db.rollback()
                        raise
                    finally:
                        db.execute("PRAGMA foreign_keys = ON")

            # Ensure password_reset_tokens and system_settings tables exist (SQLite)
            if user_cols:
                db.execute("""
                    CREATE TABLE IF NOT EXISTS password_reset_tokens (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER NOT NULL,
                        token_hash TEXT NOT NULL UNIQUE,
                        expires_at TIMESTAMP NOT NULL,
                        is_used INTEGER NOT NULL DEFAULT 0,
                        ip_address TEXT DEFAULT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        used_at TIMESTAMP DEFAULT NULL,
                        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                    )
                """)
                db.execute("CREATE INDEX IF NOT EXISTS idx_password_reset_tokens_user ON password_reset_tokens(user_id)")
                db.execute("""
                    CREATE TABLE IF NOT EXISTS system_settings (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_by INTEGER DEFAULT NULL,
                        FOREIGN KEY (updated_by) REFERENCES users(id) ON DELETE SET NULL
                    )
                """)
                for k, v in (
                    ('registration_enabled', '1'),
                    ('otp_expiry_minutes', '5'),
                    ('otp_cooldown_seconds', '60'),
                ):
                    db.execute(
                        "INSERT OR IGNORE INTO system_settings (key, value) VALUES (?, ?)",
                        (k, v)
                    )

            db.commit()
    except Exception as err:
        try:
            db.rollback()
        except Exception:
            pass
        print(f"[DB Migration Error] {err}")
        raise


def init_db(app=None):
    """
    Initialise the database by creating all tables, migrating existing columns,
    and creating indexes in the correct order.
    For PostgreSQL: serialized with a session-level pg_advisory_lock across
    concurrent Gunicorn workers; index creation runs AFTER column migrations.
    For SQLite: migrates existing tables first, executes schema.sql, then commits.
    """
    if app is None:
        app = current_app._get_current_object()

    with app.app_context():
        if is_postgres():
            from database.models import db as sa_db
            db = get_db()
            lock_acquired = False
            try:
                db.execute("SELECT pg_advisory_lock(?)", (PG_MIGRATION_ADVISORY_LOCK_ID,))
                lock_acquired = True
                # Commit so lock acquisition sits cleanly outside DDL transaction
                db.commit()

                # 1. Create any completely missing tables via SQLAlchemy ORM
                sa_db.create_all()

                # 2. Add missing columns, constraints, and non-destructive defaults BEFORE indexes
                _migrate_existing_columns(db)

                # 3. Create indexes strictly after required columns exist
                for idx_sql in POSTGRES_INDEXES:
                    db.execute(idx_sql)
                db.commit()
            except Exception:
                try:
                    db.rollback()
                except Exception:
                    pass
                raise
            finally:
                if lock_acquired:
                    try:
                        db.rollback()
                    except Exception:
                        pass
                    try:
                        db.execute("SELECT pg_advisory_unlock(?)", (PG_MIGRATION_ADVISORY_LOCK_ID,))
                        db.commit()
                    except Exception:
                        pass
                close_db()
        else:
            schema_path = os.path.join(os.path.dirname(__file__), 'schema.sql')
            db = get_db()
            try:
                existing_users = db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='users'"
                ).fetchone()
                if existing_users:
                    _migrate_existing_columns(db)
                with open(schema_path, 'r') as f:
                    db.executescript(f.read())
                if not existing_users:
                    _migrate_existing_columns(db)
                db.commit()
            finally:
                close_db()


def ensure_database_initialized(app):
    """
    Ensure all database tables exist and are properly migrated on startup.
    Safe, idempotent, non-destructive, and fail-fast on migration errors.
    Only seeds initial data automatically when the database is empty (or missing courses).
    """
    if app.config.get('TESTING'):
        return

    with app.app_context():
        try:
            init_db(app)

            course_check = query_db("SELECT COUNT(*) as cnt FROM courses", one=True)
            user_check = query_db("SELECT COUNT(*) as cnt FROM users", one=True)
            needs_seed = (
                not course_check
                or course_check['cnt'] == 0
                or not user_check
                or user_check['cnt'] == 0
            )
            if needs_seed:
                print("[INFO] Database empty — seeding initial courses and curriculum...")
                from database.seed import seed_all
                seed_all(app)
                print("[INFO] Initial courses and curriculum seeded successfully.")

            print("[INFO] Database initialization and schema verification complete.")
        except Exception as err:
            print(f"[DB Error] Failed to initialize database on startup: {err}")
            raise


def query_db(query, args=(), one=False):
    """
    Execute a SELECT query and return results.
    Works seamlessly on both SQLite and PostgreSQL.

    Args:
        query: SQL query string with ? placeholders.
        args: Tuple/list of arguments to bind.
        one: If True, return only the first row (or None).

    Returns:
        A list of row objects, or a single row if one=True.
    """
    db = get_db()
    cur = db.execute(query, args)
    rv = cur.fetchall()
    cur.close()
    return (rv[0] if rv else None) if one else rv


def execute_db(query, args=()):
    """
    Execute an INSERT / UPDATE / DELETE query and commit.
    Works seamlessly on both SQLite and PostgreSQL.

    Args:
        query: SQL statement with ? placeholders.
        args: Tuple/list of arguments to bind.

    Returns:
        The lastrowid of the cursor (for INSERT) or rowcount.
    """
    db = get_db()
    cur = db.execute(query, args)
    db.commit()
    lastrowid = getattr(cur, 'lastrowid', None)
    cur.close()
    return lastrowid
