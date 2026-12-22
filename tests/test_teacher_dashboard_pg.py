"""
Regression tests for the PostgreSQL `at_risk_students` alias fix in routes/teacher.py.

NOTE: No live PostgreSQL server is installed locally. These tests verify:
1. Full SQLite execution of the corrected query and /teacher/dashboard route.
2. Static PostgreSQL SQL checks confirming no SELECT alias is referenced in HAVING
   or inside an ORDER BY expression (and GROUP BY explicitly includes all non-aggregates).
"""

import inspect
import re
from unittest.mock import patch
import pytest
from werkzeug.security import generate_password_hash

from app import create_app
from config import Config
from database.database import init_db, execute_db
import routes.teacher as teacher_module


@pytest.fixture
def teacher_app(tmp_path):
    db_path = str(tmp_path / 'teacher_pg_fix.db')

    class TestCfg(Config):
        TESTING = True
        DATABASE = db_path
        SQLALCHEMY_DATABASE_URI = f'sqlite:///{db_path}'
        WTF_CSRF_ENABLED = False
        RATE_LIMIT_ENABLED = False

    app = create_app(TestCfg)
    with app.app_context():
        init_db(app)
    return app


def test_at_risk_students_query_has_no_pg_incompatible_alias_references():
    src = inspect.getsource(teacher_module.dashboard)
    match = re.search(r"at_risk_students\s*=\s*query_db\(\s*'''(.*?)'''", src, re.DOTALL)
    assert match, "Could not locate at_risk_students query in routes/teacher.py"
    sql = match.group(1)

    assert not re.search(r'\bHAVING\b[^;\n]*\bneg_count\b', sql, re.IGNORECASE)
    assert re.search(r'GROUP\s+BY\s+u\.id,\s*u\.name,\s*u\.email', sql, re.IGNORECASE)
    assert re.search(r'FROM\s*\(\s*SELECT', sql, re.IGNORECASE | re.DOTALL)
    assert re.search(r'WHERE\s+neg_count\s*>\s*0', sql, re.IGNORECASE)
    assert re.search(r'ORDER\s+BY\s*\(\s*neg_count\s*\*\s*1\.0\s*/\s*total_count\s*\)\s*DESC', sql, re.IGNORECASE)


def test_teacher_dashboard_at_risk_students_calculation_and_ordering(teacher_app):
    with teacher_app.app_context():
        pw = generate_password_hash('StrongP@ss1!')
        t1 = execute_db(
            "INSERT INTO users (name, email, password_hash, role, status, is_active, email_verified) VALUES ('Teach One', 't1@test.com', ?, 'teacher', 'approved', 1, 1)",
            [pw],
        )
        t2 = execute_db(
            "INSERT INTO users (name, email, password_hash, role, status, is_active, email_verified) VALUES ('Teach Two', 't2@test.com', ?, 'teacher', 'approved', 1, 1)",
            [pw],
        )
        s_high = execute_db(
            "INSERT INTO users (name, email, password_hash, role, status, is_active, email_verified) VALUES ('High Risk', 'high@test.com', ?, 'student', 'approved', 1, 1)",
            [pw],
        )
        s_low = execute_db(
            "INSERT INTO users (name, email, password_hash, role, status, is_active, email_verified) VALUES ('Low Risk', 'low@test.com', ?, 'student', 'approved', 1, 1)",
            [pw],
        )
        s_zero = execute_db(
            "INSERT INTO users (name, email, password_hash, role, status, is_active, email_verified) VALUES ('No Risk', 'zero@test.com', ?, 'student', 'approved', 1, 1)",
            [pw],
        )
        c1 = execute_db(
            "INSERT INTO courses (title, teacher_id, is_published, approval_status) VALUES ('Course One', ?, 1, 'approved')",
            [t1],
        )
        c2 = execute_db(
            "INSERT INTO courses (title, teacher_id, is_published, approval_status) VALUES ('Course Two', ?, 1, 'approved')",
            [t2],
        )
        # s_high: 3/4 = 0.75 negative rate
        for emo in ('Confused', 'Bored', 'Sad', 'Happy'):
            execute_db("INSERT INTO emotion_logs (student_id, course_id, emotion, confidence) VALUES (?, ?, ?, 0.8)", [s_high, c1, emo])
        # s_low: 1/4 = 0.25 negative rate
        for emo in ('Confused', 'Focused', 'Happy', 'Neutral'):
            execute_db("INSERT INTO emotion_logs (student_id, course_id, emotion, confidence) VALUES (?, ?, ?, 0.8)", [s_low, c1, emo])
        # s_zero: 0 negative emotions (must be excluded)
        for emo in ('Happy', 'Focused'):
            execute_db("INSERT INTO emotion_logs (student_id, course_id, emotion, confidence) VALUES (?, ?, ?, 0.8)", [s_zero, c1, emo])
        # Another teacher's course negative emotion (must be excluded)
        execute_db("INSERT INTO emotion_logs (student_id, course_id, emotion, confidence) VALUES (?, ?, 'Bored', 0.9)", [s_zero, c2])

    client = teacher_app.test_client()
    login_resp = client.post('/login', data={'email': 't1@test.com', 'password': 'StrongP@ss1!'}, follow_redirects=False)
    assert login_resp.status_code == 302

    resp = client.get('/teacher/dashboard')
    assert resp.status_code == 200
    html = resp.data.decode('utf-8')
    assert 'High Risk' in html
    assert 'Low Risk' in html

    # Also verify exact returned rows, column names, counts, filtering, and ordering directly
    from database.database import query_db
    with teacher_app.app_context():
        rows = query_db('''
            SELECT id, name, email, neg_count, total_count
            FROM (
                SELECT u.id, u.name, u.email,
                       COUNT(CASE WHEN el.emotion IN ('Confused', 'Bored', 'Sad') THEN 1 END) AS neg_count,
                       COUNT(*) AS total_count
                FROM emotion_logs el
                JOIN users u ON el.student_id = u.id
                JOIN courses c ON el.course_id = c.id
                WHERE c.teacher_id = ?
                GROUP BY u.id, u.name, u.email
            ) AS student_emotions
            WHERE neg_count > 0
            ORDER BY (neg_count * 1.0 / total_count) DESC
            LIMIT 10
        ''', [t1])
        assert len(rows) == 2
        assert dict(rows[0]) == {'id': s_high, 'name': 'High Risk', 'email': 'high@test.com', 'neg_count': 3, 'total_count': 4}
        assert dict(rows[1]) == {'id': s_low, 'name': 'Low Risk', 'email': 'low@test.com', 'neg_count': 1, 'total_count': 4}


def test_enrolled_and_all_students_aggregation_isolation_and_empty_sqlite(teacher_app):
    """Verify SQLite execution of enrolled_students and all_students: aggregation, empty, and teacher isolation."""
    with teacher_app.app_context():
        pw = generate_password_hash('StrongP@ss1!')
        t1 = execute_db(
            "INSERT INTO users (name, email, password_hash, role, status, is_active, email_verified) VALUES ('T1', 't1agg@test.com', ?, 'teacher', 'approved', 1, 1)",
            [pw],
        )
        t2 = execute_db(
            "INSERT INTO users (name, email, password_hash, role, status, is_active, email_verified) VALUES ('T2', 't2agg@test.com', ?, 'teacher', 'approved', 1, 1)",
            [pw],
        )
        s_multi = execute_db(
            "INSERT INTO users (name, email, password_hash, role, status, is_active, email_verified) VALUES ('Alice Multi', 'alice@test.com', ?, 'student', 'approved', 1, 1)",
            [pw],
        )
        s_empty = execute_db(
            "INSERT INTO users (name, email, password_hash, role, status, is_active, email_verified) VALUES ('Bob Empty', 'bob@test.com', ?, 'student', 'approved', 1, 1)",
            [pw],
        )
        c1a = execute_db("INSERT INTO courses (title, teacher_id, is_published, approval_status) VALUES ('Alpha 101', ?, 1, 'approved')", [t1])
        c1b = execute_db("INSERT INTO courses (title, teacher_id, is_published, approval_status) VALUES ('Beta 202', ?, 1, 'approved')", [t1])
        c2 = execute_db("INSERT INTO courses (title, teacher_id, is_published, approval_status) VALUES ('Other Teacher Course', ?, 1, 'approved')", [t2])

        execute_db("INSERT INTO enrollments (student_id, course_id) VALUES (?, ?)", [s_multi, c1a])
        execute_db("INSERT INTO enrollments (student_id, course_id) VALUES (?, ?)", [s_multi, c1b])
        execute_db("INSERT INTO enrollments (student_id, course_id) VALUES (?, ?)", [s_multi, c2])
        execute_db("INSERT INTO enrollments (student_id, course_id) VALUES (?, ?)", [s_empty, c2])

        # Emotion log to confirm coexistence with at_risk_students
        execute_db("INSERT INTO emotion_logs (student_id, course_id, emotion, confidence) VALUES (?, ?, 'Confused', 0.9)", [s_multi, c1a])

    client = teacher_app.test_client()
    client.post('/login', data={'email': 't1agg@test.com', 'password': 'StrongP@ss1!'})

    captured_ctx = {}
    orig_render = teacher_module.render_template

    def capture_render(tpl, **ctx):
        captured_ctx.update(ctx)
        return orig_render(tpl, **ctx)

    with patch('routes.teacher.render_template', side_effect=capture_render):
        resp = client.get('/teacher/dashboard')

    assert resp.status_code == 200
    enrolled = {r['email']: dict(r) for r in captured_ctx['enrolled_students']}
    all_stu = {r['email']: dict(r) for r in captured_ctx['all_students']}
    at_risk = [dict(r) for r in captured_ctx['at_risk_students']]

    # enrolled_students: only Alice, aggregated strictly over T1's courses
    assert list(enrolled.keys()) == ['alice@test.com']
    assert enrolled['alice@test.com']['course_count'] == 2
    titles = {t.strip() for t in enrolled['alice@test.com']['course_names'].split(',')}
    assert titles == {'Alpha 101', 'Beta 202'}
    assert 'Other Teacher Course' not in enrolled['alice@test.com']['course_names']
    assert enrolled['alice@test.com']['emotion_count'] == 1

    # all_students: Bob has zero T1 enrollments (empty handling + isolation from T2)
    assert all_stu['bob@test.com']['my_course_count'] == 0
    assert all_stu['bob@test.com']['my_course_names'] is None
    assert all_stu['alice@test.com']['my_course_count'] == 2
    assert 'Other Teacher Course' not in (all_stu['alice@test.com']['my_course_names'] or '')

    # at_risk_students works cleanly alongside both queries
    assert len(at_risk) == 1
    assert at_risk[0]['email'] == 'alice@test.com'
    assert at_risk[0]['neg_count'] == 1


def test_teacher_dashboard_generates_postgresql_compatible_sql(teacher_app):
    """
    Simulated PostgreSQL SQL generation check (NOT a live PostgreSQL server test).
    Verifies STRING_AGG replaces GROUP_CONCAT, explicit GROUP BY lists all non-aggregates,
    and at_risk_students has no HAVING alias reference when is_postgres() is True.
    """
    with teacher_app.app_context():
        pw = generate_password_hash('StrongP@ss1!')
        execute_db(
            "INSERT INTO users (name, email, password_hash, role, status, is_active, email_verified) VALUES ('PG Teach', 'pgteach@test.com', ?, 'teacher', 'approved', 1, 1)",
            [pw],
        )

    client = teacher_app.test_client()
    client.post('/login', data={'email': 'pgteach@test.com', 'password': 'StrongP@ss1!'})

    executed_sqls = []

    def fake_query_db(sql, args=(), one=False):
        executed_sqls.append(sql)
        if one:
            return {'cnt': 0}
        return []

    with patch('routes.teacher.is_postgres', return_value=True), \
         patch('routes.teacher.query_db', side_effect=fake_query_db):
        resp = client.get('/teacher/dashboard')

    assert resp.status_code == 200
    combined = "\n".join(executed_sqls)
    assert 'GROUP_CONCAT' not in combined.upper()
    assert combined.count("STRING_AGG(c.title, ', ')") == 2
    assert 'GROUP BY u.id, u.name, u.email, u.created_at' in combined
    assert 'GROUP BY u.id, u.name, u.email' in combined
    assert 'HAVING neg_count' not in combined
