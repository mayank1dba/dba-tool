"""
Smoke tests for the skeleton build.

These intentionally stay shallow (HTTP status codes + basic DB state)
since the goal at this stage is to prove the architecture wires together
correctly, not to exhaustively test business logic that doesn't exist yet.
"""

from app.models.project import Project
from app.models.server import DatabaseType, Environment, Server, ServerRole


def test_dashboard_loads(authed_client):
    response = authed_client.get("/")
    assert response.status_code == 200
    assert b"DBA Admin" in response.data


def test_create_project_via_form(authed_client, db):
    response = authed_client.post(
        "/projects/new",
        data={"name": "Project A", "description": "Test project", "owner": "DBA Team"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    project = Project.query.filter_by(name="Project A").first()
    assert project is not None
    assert project.owner == "DBA Team"


def test_duplicate_project_name_rejected(authed_client, db):
    authed_client.post("/projects/new", data={"name": "Dup", "description": "", "owner": ""})
    response = authed_client.post(
        "/projects/new", data={"name": "Dup", "description": "", "owner": ""}, follow_redirects=True
    )
    assert b"already exists" in response.data
    assert Project.query.filter_by(name="Dup").count() == 1


def test_create_server_encrypts_password(app, authed_client, db):
    project = Project(name="Project B")
    db.session.add(project)
    db.session.commit()

    response = authed_client.post(
        "/servers/new",
        data={
            "project_id": str(project.id),
            "name": "mysql-prod-01",
            "db_type": DatabaseType.MYSQL.value,
            "role": ServerRole.PRIMARY.value,
            "environment": Environment.PRODUCTION.value,
            "hostname": "db1.internal",
            "ip_address": "",
            "port": "3306",
            "username": "monitor_user",
            "password": "super-secret",
            "location": "",
            "tags": "",
            "owner": "",
            "notes": "",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200

    server = Server.query.filter_by(name="mysql-prod-01").first()
    assert server is not None
    # The plaintext password must never be stored as-is in the DB column.
    assert server._encrypted_password != "super-secret"
    # But the model must transparently decrypt it back for actual use.
    with app.app_context():
        assert server.password == "super-secret"


def test_server_requires_hostname_or_ip(authed_client, db):
    project = Project(name="Project C")
    db.session.add(project)
    db.session.commit()

    response = authed_client.post(
        "/servers/new",
        data={
            "project_id": str(project.id),
            "name": "bad-server",
            "db_type": DatabaseType.MYSQL.value,
            "role": ServerRole.PRIMARY.value,
            "environment": Environment.PRODUCTION.value,
            "hostname": "",
            "ip_address": "",
            "port": "3306",
            "username": "user",
            "password": "x",
        },
        follow_redirects=True,
    )
    assert b"hostname or IP address is required" in response.data
    assert Server.query.filter_by(name="bad-server").count() == 0
