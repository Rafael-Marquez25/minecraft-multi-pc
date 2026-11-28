import gzip
import hashlib
import io
import json
import socket
import sqlite3
import subprocess
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from mcmp.level import InvalidLevel, set_saved_hardcore
from mcmp.minecraft import Minecraft, MinecraftError
from mcmp.protocol import CONSOLE_PAGE, OFFLINE_AFTER, Job, token_digest
from mcmp.snapshots import InvalidSnapshot, create_archive, inspect_archive
from mcmp.store import Problem
from mcmp.web import SESSION_COOKIE, create_app

NETWORK = IPv4Network("127.0.0.0/8")
API = "/api/v1"
PASSWORD = "a long test password"
USER_PASSWORD = "a different test password"


@pytest.fixture
def panel(tmp_path):
    app = create_app(tmp_path / "coordinator", NETWORK)
    app.state.store.add_account("admin", PASSWORD)
    with TestClient(app, base_url="https://testserver") as client:
        sign_in(client)
        yield app, client


def sign_in(client, name="admin", password=PASSWORD):
    assert client.post(f"{API}/login", json={"name": name, "password": password}).status_code == 200
    client.headers["X-CSRF-Token"] = client.get(f"{API}/status").json()["csrf"]


def configure(client):
    settings = client.get(f"{API}/status").json()["settings"]
    settings.update(eula=True, memory_mib=1024)
    assert client.put(f"{API}/settings", json=settings).status_code == 200
    create_world(client, "Mundo de prueba", seed="semilla de prueba")
    return settings


def create_world(client, name, **options):
    response = client.post(f"{API}/worlds", json={"name": name, **options})
    assert response.status_code == 201, response.text
    return response.json()


def start(client, world_id=None, **kwargs):
    if world_id is None:
        world, = client.get(f"{API}/status").json()["worlds"]
        world_id = world["id"]
    return client.post(f"{API}/start", json={"world_id": world_id}, **kwargs)


def agent_poll(client, auth, **report):
    return client.post(f"{API}/agents/poll", headers=auth, json={"world_options": True, **report})


def enroll(client, name, address):
    code = client.post(f"{API}/enrollment-code").json()["code"]
    response = client.post(f"{API}/agents/enroll", json={"name": name, "code": code})
    assert response.status_code == 201
    assert client.post(f"{API}/agents/enroll", json={"name": name, "code": code}).status_code == 400
    agent = response.json()
    auth = {"Authorization": f'Bearer {agent["token"]}'}
    assert agent_poll(client, auth).status_code == 200
    assert client.put(f'{API}/agents/{agent["id"]}/address', json={"address": address}).status_code == 200
    pairing = client.post(f"{API}/agents/pairing-code", headers=auth).json()
    assert client.post(f"{API}/pair", json=pairing).status_code == 200
    assert client.post(f"{API}/pair", json=pairing).status_code == 400
    return agent["id"], auth


def event(client, run, auth, name):
    return client.post(f"{API}/runs/{run}/events", json={"event": name}, headers=auth)


def make_world(tmp_path, name="minecraft"):
    folder = tmp_path / name
    (folder / "world").mkdir(parents=True)
    (folder / "world" / "level.dat").write_bytes(name.encode())
    (folder / "world" / "session.lock").touch()
    archive = tmp_path / "world.tar.gz"
    create_archive(folder, archive)
    return archive.read_bytes()


def upload_headers(content, auth):
    return {**auth, "X-World-SHA256": hashlib.sha256(content).hexdigest()}


def test_dashboard_login_cookies_and_csrf(panel):
    app, client = panel
    assert "Servidor de Minecraft" in client.get("/").text
    assert client.get("/static/panel.js").status_code == 200
    assert client.get("/static/panel.css").status_code == 200
    with TestClient(app, base_url="https://testserver") as anonymous:
        assert anonymous.get(f"{API}/status").status_code == 401
        bad = anonymous.post(
            f"{API}/login", headers={"Origin": "https://other.example"},
            json={"name": "admin", "password": PASSWORD},
        )
        assert bad.status_code == 403
        sign_in(anonymous)
        anonymous.headers.pop("X-CSRF-Token")
        assert anonymous.post(f"{API}/enrollment-code").status_code == 403


@pytest.fixture(scope="module")
def certificates(tmp_path_factory):
    directory = tmp_path_factory.mktemp("certificates")
    for name, is_ca in (("ca", "TRUE"), ("site", "FALSE")):
        subprocess.run(
            [
                "openssl", "req", "-new", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                "-noenc", "-config", "/dev/null", "-days", "1", "-subj", f"/CN={name}",
                "-addext", f"basicConstraints=critical,CA:{is_ca}",
                "-out", f"{name}.pem", "-keyout", f"{name}-key.pem",
            ],
            cwd=directory, check=True, capture_output=True,
        )
    return directory


def test_admin_and_user_can_download_ca_before_pairing(tmp_path, certificates):
    ca_path = certificates / "ca.pem"
    app = create_app(tmp_path / "coordinator", NETWORK, ca_path=ca_path)
    app.state.store.add_account("admin", PASSWORD)
    download = f"{API}/ca-certificate"
    with TestClient(app, base_url="https://testserver") as admin, TestClient(
        app, base_url="https://testserver",
    ) as user:
        assert user.get(download).status_code == 401
        sign_in(admin)
        assert admin.put(f"{API}/accounts/user", json={"password": USER_PASSWORD}).status_code == 200
        sign_in(user, "user", USER_PASSWORD)
        for client in (admin, user):
            assert client.get(f"{API}/status").json()["paired"] is None
            assert "Descargar CA del panel" in client.get("/").text
            response = client.get(download)
            assert response.status_code == 200
            assert response.headers["Content-Disposition"] == 'attachment; filename="minecraft-ca.pem"'
            assert response.headers["Cache-Control"] == "no-store"
            assert response.content == ca_path.read_bytes()


def test_local_panel_shows_local_scripts_and_versions_javascript(tmp_path, certificates):
    app = create_app(
        tmp_path / "coordinator", IPv4Network("127.0.0.1/32"),
        ca_path=certificates / "ca.pem", bind=IPv4Address("127.0.0.1"),
    )
    with TestClient(app, base_url="https://127.0.0.1:8443") as client:
        html = client.get("/").raise_for_status().text
        javascript = client.get("/static/panel.js").raise_for_status().content
        version = hashlib.sha256(javascript).hexdigest()[:16]
        assert f'/static/panel.js?v={version}"' in html
        assert "./scripts/deploy-local.sh pair" in html
        assert "./scripts/deploy-agent.sh" not in html


def test_renew_panel_certificate_preserves_the_existing_ca_and_key(tmp_path):
    deploy = Path(__file__).resolve().parents[1] / "scripts/lib/deploy.sh"
    subprocess.run(
        [
            "bash", "-eu", "-o", "pipefail", "-c",
            '''
source "$1"
base=$2
tls=$base/tls
bind=127.0.0.1
create_tls Test
cp "$tls/ca.pem" "$base/original-ca.pem"
cp "$tls/ca-key.pem" "$base/original-ca-key.pem"
cp "$tls/panel-key.pem" "$base/original-panel-key.pem"
openssl req -new -x509 -days 1 -key "$tls/panel-key.pem" -CA "$tls/ca.pem" \
    -CAkey "$tls/ca-key.pem" -subj "/CN=$bind" -config /dev/null \
    -addext "subjectAltName=IP:$bind" -out "$tls/panel.pem"
renew_panel_certificate
openssl x509 -in "$tls/panel.pem" -noout -checkend 2592000
verify_panel_certificate "$tls/panel.pem"
cmp "$tls/ca.pem" "$base/original-ca.pem"
cmp "$tls/ca-key.pem" "$base/original-ca-key.pem"
cmp "$tls/panel-key.pem" "$base/original-panel-key.pem"
cp "$tls/panel.pem" "$base/renewed.pem"
renew_panel_certificate
cmp "$tls/panel.pem" "$base/renewed.pem"
''',
            "test-renewal", str(deploy), str(tmp_path),
        ],
        check=True, capture_output=True, text=True,
    )


@pytest.mark.parametrize("role", ("admin", "user"))
def test_vpn_self_service_enrollment(tmp_path, certificates, role):
    vpn = IPv4Network("10.42.0.0/24")
    app = create_app(
        tmp_path / "coordinator", vpn, ca_path=certificates / "ca.pem",
        bind=IPv4Address("10.42.0.1"), port=8444,
    )
    app.state.store.add_account("admin", PASSWORD)
    with TestClient(app, base_url="https://mc.home.arpa") as browser, TestClient(
        app, base_url="https://10.42.0.1:8444", client=("10.42.0.18", 50000),
    ) as agent:
        sign_in(browser)
        configure(browser)
        if role == "user":
            assert browser.put(f"{API}/accounts/user", json={"password": USER_PASSWORD}).status_code == 200
            sign_in(browser, "user", USER_PASSWORD)
        assert 'id="device-enrollment"' in browser.get("/").text
        assert "./scripts/deploy-agent.sh --url https://10.42.0.1:8444" in browser.get("/").text
        assert browser.get(f"{API}/ca-certificate").status_code == 200

        registration = f"{API}/enrollment-code"
        options = {"automatic_address": True}
        assert agent.post(registration, json=options).status_code == 401
        assert browser.post(registration, json=options, headers={"X-CSRF-Token": ""}).status_code == 403
        assert browser.post(registration, json=options, headers={"Origin": "https://otro.example"}).status_code == 403
        if role == "user":
            assert browser.post(registration, json={"automatic_address": False}).status_code == 403
        code = browser.post(registration, json=options).raise_for_status().json()["code"]

        payload = {"code": code, "name": "PC por VPN", "address": "10.42.0.70"}
        response = agent.post(f"{API}/agents/enroll", json=payload, headers={"X-Forwarded-For": "10.42.0.80"})
        assert response.status_code == 201
        identity = response.json()
        assert agent.post(f"{API}/agents/enroll", json=payload).status_code == 400

        auth = {"Authorization": f'Bearer {identity["token"]}'}
        pairing = agent.post(f"{API}/agents/pairing-code", headers=auth).raise_for_status().json()
        assert browser.post(f"{API}/pair", json=pairing).status_code == 200
        assert browser.post(f"{API}/pair", json=pairing).status_code == 400
        assert agent_poll(agent, auth).status_code == 200
        started = start(browser)
        assert started.status_code == 202
        run = started.json()
        assert run["paired"] == identity["id"]
        assert run["agents"][0]["address"] == "10.42.0.18"
        assert event(agent, run["run_id"], auth, "claim").status_code == 200
        assert event(agent, run["run_id"], auth, "ready").status_code == 200
        assert browser.get(f"{API}/status").json()["run"]["endpoint"] == "10.42.0.18:25565"


def test_vpn_enrollment_rejects_proxy_and_outside_peer_without_consuming_code(tmp_path):
    vpn = IPv4Network("10.42.0.0/24")
    app = create_app(tmp_path / "coordinator", vpn, bind=IPv4Address("10.42.0.1"))
    store = app.state.store
    store.add_account("admin", PASSWORD)
    with TestClient(app, base_url="https://mc.home.arpa") as browser:
        sign_in(browser)
        registration = f"{API}/enrollment-code"
        options = {"automatic_address": True}
        expired = browser.post(registration, json=options).raise_for_status().json()
        code = browser.post(registration, json=options).raise_for_status().json()
        with store.connection(write=True) as db:
            db.execute("UPDATE codes SET expires = 0 WHERE digest = ?", (token_digest(expired["code"]),))
        body = {**code, "name": "PC por VPN"}
        for source in ("192.0.2.4", "10.42.0.1"):
            with TestClient(app, base_url="https://10.42.0.1:8443", client=(source, 50000)) as agent:
                response = agent.post(
                    f"{API}/agents/enroll", json=body, headers={"X-Forwarded-For": "10.42.0.5"},
                )
                assert response.status_code == 400
                assert "URL HTTPS directa" in response.json()["detail"]
        assert browser.get(f"{API}/status").json()["agents"] == []
        with TestClient(app, base_url="https://10.42.0.1:8443", client=("10.42.0.5", 50000)) as agent:
            assert agent.post(f"{API}/agents/enroll", json={**expired, "name": body["name"]}).status_code == 400
            assert agent.post(f"{API}/agents/enroll", json=body).status_code == 201


@pytest.mark.parametrize("kind", ("missing", "invalid", "site", "private-key", "multiple"))
def test_unavailable_ca_hides_download(tmp_path, certificates, kind):
    ca_path = tmp_path / "ca.pem"
    valid_ca = (certificates / "ca.pem").read_bytes()
    contents = {
        "invalid": b"-----BEGIN CERTIFICATE-----\ninvalid\n-----END CERTIFICATE-----\n",
        "site": (certificates / "site.pem").read_bytes(),
        "private-key": valid_ca + (certificates / "ca-key.pem").read_bytes(),
        "multiple": valid_ca * 2,
    }
    if kind != "missing":
        ca_path.write_bytes(contents[kind])
    app = create_app(tmp_path / "coordinator", NETWORK, ca_path=ca_path)
    app.state.store.add_account("admin", PASSWORD)
    with TestClient(app, base_url="https://testserver") as client:
        sign_in(client)
        assert "Descargar CA del panel" not in client.get("/").text
        assert client.get(f"{API}/ca-certificate").status_code == 404


def test_user_can_play_and_read_console_but_cannot_manage_the_server(panel, tmp_path):
    app, admin = panel
    settings = configure(admin)
    admin_host, admin_auth = enroll(admin, "PC del admin", "127.0.0.2")
    code = admin.post(f"{API}/enrollment-code").json()["code"]
    agent = admin.post(f"{API}/agents/enroll", json={"code": code, "name": "PC de user"}).json()
    auth = {"Authorization": f'Bearer {agent["token"]}'}
    pairing = admin.post(f"{API}/agents/pairing-code", headers=auth).json()
    path = f"{API}/accounts"
    created = admin.post(path, json={"name": "alex", "password": USER_PASSWORD})
    assert created.status_code == 201
    account = created.json()
    assert admin.get(f"{API}/status").json()["users"] == [account]

    with TestClient(app, base_url="https://testserver") as user:
        sign_in(user, "alex", USER_PASSWORD)
        state = user.get(f"{API}/status").json()
        assert state["role"] == "user"
        assert state["agents"] == []
        assert state["settings"] == {"version": settings["version"], "eula": True}
        assert "network" not in state and "user_configured" not in state and "users" not in state
        assert start(user).status_code == 409
        assert user.post(f"{API}/pair", json=pairing).status_code == 409
        address = f'{API}/agents/{agent["id"]}/address'
        assert admin.put(address, json={"address": "127.0.0.3"}).status_code == 200
        assert user.post(f"{API}/pair", json=pairing).status_code == 200
        assert start(user).status_code == 409
        assert agent_poll(admin, auth).status_code == 200
        assert start(user, headers={"X-CSRF-Token": ""}).status_code == 403
        started = start(user)
        assert started.status_code == 202
        assert [host["id"] for host in started.json()["agents"]] == [agent["id"]]
        run = f'{API}/runs/{started.json()["run_id"]}'
        assert event(admin, started.json()["run_id"], auth, "claim").status_code == 200
        assert event(admin, started.json()["run_id"], auth, "ready").status_code == 200
        assert agent_poll(admin, auth).status_code == 200
        assert admin.put(f"{run}/console?offset=0", headers=auth, content=b"Done!").status_code == 200
        state = user.get(f"{API}/status").json()
        assert state["run"]["endpoint"] == "127.0.0.3:25565"
        assert state["console"]["commands"] is False
        assert user.get(f"{run}/console").content == b"Done!"

        command = admin.post(f"{run}/commands", json={"command": "list"})
        assert command.status_code == 202
        for method, route, body in [
            ("POST", path, {"name": "nueva", "password": PASSWORD}),
            ("PUT", f'{path}/{account["id"]}/password', {"password": PASSWORD}),
            ("DELETE", f'{path}/{account["id"]}', None),
            ("PUT", f"{path}/user", {"password": PASSWORD}),
            ("PUT", f"{API}/settings", settings),
            ("PUT", address, {"address": "127.0.0.4"}),
            ("POST", f"{API}/enrollment-code", None),
            ("POST", f"{run}/recover", {"confirmed": True}),
            ("POST", f"{run}/commands", {"command": "stop"}),
            ("GET", f'{run}/commands/{command.json()["id"]}', None),
        ]:
            assert user.request(method, route, json=body).status_code == 403, route

        assert user.post(f"{run}/stop").status_code == 202
        assert event(admin, started.json()["run_id"], auth, "saving").status_code == 200
        content = make_world(tmp_path)
        assert admin.put(f"{run}/snapshot", content=content, headers=upload_headers(content, auth)).status_code == 200
        assert user.get(f"{API}/status").json()["worlds"][0]["saved_at"] is not None
        assert user.get(f"{run}/console").content == b"Done!"

        admin_started = start(admin).json()
        assert admin_started["run"]["agent"] == admin_host
        second = admin_started["run_id"]
        assert event(admin, second, admin_auth, "claim").status_code == 200
        assert event(admin, second, admin_auth, "ready").status_code == 200
        assert user.post(f"{API}/runs/{second}/stop").status_code == 202


def test_user_password_reset_keeps_pairings_separate_and_revokes_old_sessions(panel):
    app, admin = panel
    host, auth = enroll(admin, "PC compartido", "127.0.0.2")
    path = f"{API}/accounts/user"
    assert admin.get(f"{API}/status").json()["user_configured"] is False
    assert admin.put(path, json={"password": "short"}).status_code == 422
    assert admin.put(path, json={"password": USER_PASSWORD}, headers={"X-CSRF-Token": ""}).status_code == 403
    assert admin.put(path, json={"password": USER_PASSWORD}).status_code == 200
    pairing = admin.post(f"{API}/agents/pairing-code", headers=auth).json()
    with TestClient(app, base_url="https://testserver") as other_admin:
        sign_in(other_admin)
        sign_in(admin, "user", USER_PASSWORD)
        assert admin.get(f"{API}/status").json()["paired"] is None
        assert admin.post(f"{API}/pair", json=pairing).status_code == 200
        assert admin.get(f"{API}/status").json()["paired"] == host
        with TestClient(app, base_url="https://testserver") as second_session:
            sign_in(second_session, "user", USER_PASSWORD)
            assert other_admin.put(path, json={"password": PASSWORD}).status_code == 200
            assert second_session.get(f"{API}/status").status_code == 401
        assert admin.get(f"{API}/status").status_code == 401
        assert admin.post(f"{API}/login", json={"name": "user", "password": USER_PASSWORD}).status_code == 401
        sign_in(admin)
        assert admin.get(f"{API}/status").json()["paired"] == host
        sign_in(admin, "user", PASSWORD)
        assert admin.get(f"{API}/status").json()["paired"] == host


def test_named_users_keep_separate_pairings_in_the_same_browser(panel):
    app, admin = panel
    path = f"{API}/accounts"
    names = ("Alex", "María")
    hosts = [enroll(admin, name, f"127.0.0.{number}") for number, name in enumerate(names, start=2)]
    for name in names:
        created = admin.post(path, json={"name": name, "password": USER_PASSWORD, "role": "admin"})
        assert created.status_code == 201
        assert set(created.json()) == {"id", "name"}
    status = admin.get(f"{API}/status").json()
    assert [account["name"] for account in status["users"]] == list(names)

    for name in ("admin", " Alex "):
        assert admin.post(path, json={"name": name, "password": PASSWORD}).status_code == 409
    for name in ("", "Alex\n", "A" * 65):
        assert admin.post(path, json={"name": name, "password": USER_PASSWORD}).status_code == 422
    assert admin.post(path, json={"name": "Clara", "password": "short"}).status_code == 422

    with TestClient(app, base_url="https://testserver") as browser:
        assert browser.post(path, json={"name": "Clara", "password": PASSWORD}).status_code == 401
        for name, (_, auth) in zip(names, hosts):
            sign_in(browser, name, USER_PASSWORD)
            state = browser.get(f"{API}/status").json()
            assert state["role"] == "user" and state["paired"] is None
            pairing = admin.post(f"{API}/agents/pairing-code", headers=auth).json()
            assert browser.post(f"{API}/pair", json=pairing).status_code == 200
        for name, (host, _) in zip(names, hosts):
            sign_in(browser, name, USER_PASSWORD)
            state = browser.get(f"{API}/status").json()
            assert state["paired"] == host
            assert [agent["id"] for agent in state["agents"]] == [host]


def test_reset_and_delete_only_affect_the_selected_user(panel):
    app, admin = panel
    store = app.state.store
    configure(admin)
    host, auth = enroll(admin, "PC compartido", "127.0.0.2")
    path = f"{API}/accounts"
    other_id = admin.post(path, json={"name": "Clara", "password": USER_PASSWORD}).json()["id"]
    account_id = admin.post(path, json={"name": "Dani", "password": USER_PASSWORD}).json()["id"]
    target = f"{path}/{account_id}"
    admin_id = store.session(admin.cookies[SESSION_COOKIE])["account"]
    assert admin.put(f"{path}/{admin_id}/password", json={"password": USER_PASSWORD}).status_code == 404
    assert admin.delete(f"{path}/{admin_id}").status_code == 404
    assert admin.put(f"{target}/password", json={"password": "short"}).status_code == 422
    assert admin.put(f"{target}/password", json={"password": PASSWORD}, headers={"X-CSRF-Token": ""}).status_code == 403
    assert admin.delete(target, headers={"X-CSRF-Token": ""}).status_code == 403

    with TestClient(app, base_url="https://testserver") as other, TestClient(app, base_url="https://testserver") as user:
        sign_in(other, "Clara", USER_PASSWORD)
        sign_in(user, "Dani", USER_PASSWORD)
        pairing = admin.post(f"{API}/agents/pairing-code", headers=auth).json()
        assert user.post(f"{API}/pair", json=pairing).status_code == 200
        run = start(user).json()["run_id"]
        assert event(admin, run, auth, "claim").status_code == 200
        assert event(admin, run, auth, "ready").status_code == 200

        assert admin.put(f"{target}/password", json={"password": PASSWORD}).status_code == 200
        assert user.get(f"{API}/status").status_code == 401
        assert other.get(f"{API}/status").status_code == 200
        assert user.post(f"{API}/login", json={"name": "Dani", "password": USER_PASSWORD}).status_code == 401
        sign_in(user, "Dani", PASSWORD)
        assert user.get(f"{API}/status").json()["paired"] == host

        session = store.session(user.cookies[SESSION_COOKIE])
        assert admin.delete(target).status_code == 200
        assert admin.delete(target).status_code == 404
        assert user.get(f"{API}/status").status_code == 401
        assert user.post(f"{API}/login", json={"name": "Dani", "password": PASSWORD}).status_code == 401
        assert other.get(f"{API}/status").json()["run"]["id"] == run
        assert admin.get(f"{API}/status").json()["users"] == [{"id": other_id, "name": "Clara"}]
        with store.connection() as db:
            assert not db.execute("SELECT 1 FROM browsers WHERE account = ?", (account_id,)).fetchone()

        recreated = admin.post(path, json={"name": "Dani", "password": PASSWORD})
        assert recreated.status_code == 201 and recreated.json()["id"] != account_id
        assert admin.put(f"{target}/password", json={"password": USER_PASSWORD}).status_code == 404
        pairing = admin.post(f"{API}/agents/pairing-code", headers=auth).json()
        with pytest.raises(Problem) as error:
            store.pair(account_id, "", pairing["code"], session_digest=session["digest"], require_configured=True)
        assert error.value.status == 401
        sign_in(user, "Dani", PASSWORD)
        assert user.get(f"{API}/status").json()["paired"] is None
        assert user.post(f"{API}/pair", json=pairing).status_code == 200
        assert other.post(f"{API}/runs/{run}/stop").status_code == 202


def test_migrates_existing_user_with_sessions_and_browser_pairings(panel):
    app, admin = panel
    store = app.state.store
    host, auth = enroll(admin, "PC existente", "127.0.0.2")
    assert admin.put(f"{API}/accounts/user", json={"password": USER_PASSWORD}).status_code == 200
    account = admin.get(f"{API}/status").json()["users"][0]

    with TestClient(app, base_url="https://testserver") as user:
        sign_in(user, "user", USER_PASSWORD)
        pairing = admin.post(f"{API}/agents/pairing-code", headers=auth).json()
        assert user.post(f"{API}/pair", json=pairing).status_code == 200
        assert "__Host-mcmp-user-browser" in user.cookies

        with closing(sqlite3.connect(store.database)) as db:
            db.executescript("""
                PRAGMA foreign_keys = OFF;
                BEGIN IMMEDIATE;
                DROP TABLE host_memory;
                CREATE TABLE legacy_accounts (
                    id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, password TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'admin' CHECK (role IN ('admin', 'user'))
                );
                INSERT INTO legacy_accounts SELECT id, name, password, role FROM accounts;
                DROP TABLE accounts;
                ALTER TABLE legacy_accounts RENAME TO accounts;
                COMMIT;
            """)
        restarted = create_app(store.database.parent, NETWORK)
        with TestClient(restarted, base_url="https://testserver") as browser:
            browser.cookies.update(admin.cookies)
            state = browser.get(f"{API}/status").json()
            assert state["role"] == "admin" and state["users"] == [account] and state["paired"] == host
        with TestClient(restarted, base_url="https://testserver") as browser:
            browser.cookies.update(user.cookies)
            state = browser.get(f"{API}/status").json()
            assert state["role"] == "user" and state["paired"] == host
            assert state["host_memory"] == {"memory_mib": None, "default_mib": 2048}
            sign_in(browser, "user", USER_PASSWORD)
            assert browser.get(f"{API}/status").json()["paired"] == host


def test_migrates_single_world_database_without_losing_active_run(panel, tmp_path):
    app, client = panel
    settings = configure(client)
    host, auth = enroll(client, "PC existente", "127.0.0.2")
    saved = start(client).json()["run_id"]
    assert event(client, saved, auth, "claim").status_code == 200
    assert event(client, saved, auth, "saving").status_code == 200
    content = make_world(tmp_path)
    assert client.put(
        f"{API}/runs/{saved}/snapshot", content=content, headers=upload_headers(content, auth),
    ).status_code == 200
    active = start(client).json()["run_id"]
    assert event(client, active, auth, "claim").status_code == 200
    assert event(client, active, auth, "saving").status_code == 200

    with app.state.store.connection(write=True) as db:
        # Reproduce the single-world schema and job payload while keeping the real archive.
        db.execute("CREATE TABLE instance (id INTEGER PRIMARY KEY, settings TEXT NOT NULL, snapshot TEXT, saved_at REAL)")
        instance = db.execute("SELECT snapshot, saved_at FROM worlds").fetchone()
        legacy = {**settings, "seed": "semilla de prueba", "difficulty": "easy", "max_players": 8}
        db.execute("INSERT INTO instance VALUES (1, ?, ?, ?)", (json.dumps(legacy), *instance))
        db.execute("UPDATE runs SET settings = ?", (json.dumps(legacy),))
        db.execute("ALTER TABLE runs DROP COLUMN world")
        db.execute("ALTER TABLE runs DROP COLUMN requires_world_options")
        db.execute("ALTER TABLE agents DROP COLUMN world_options")
        db.execute("DROP TABLE worlds")
        db.execute("DROP TABLE coordinator_settings")
        db.execute("ALTER TABLE accounts DROP COLUMN role")
        db.execute("INSERT INTO accounts (name, password) SELECT 'user', password FROM accounts WHERE name = 'admin'")

    restarted = create_app(tmp_path / "coordinator", NETWORK)
    with TestClient(restarted, base_url="https://testserver") as browser:
        browser.cookies.update(client.cookies)
        browser.headers["X-CSRF-Token"] = client.headers["X-CSRF-Token"]
        state = browser.get(f"{API}/status").json()
        assert state["role"] == "admin"
        assert state["settings"] == settings
        assert state["paired"] == host
        world, = state["worlds"]
        assert world["name"] == "Mundo actual" and world["saved_at"] == instance["saved_at"]
        assert world["generation_locked"] and world["options"]["pvp"] is None
        assert all(world["options"][key] == legacy[key] for key in ("seed", "difficulty", "max_players"))
        assert state["run"]["id"] == active and state["run"]["world"]["id"] == world["id"]
        assert browser.post(f"{API}/agents/poll", headers=auth).json()["job"]["id"] == active
        assert browser.get(f"{API}/runs/{active}/snapshot", headers=auth).content == content
        latest = make_world(tmp_path, "ultimo progreso")
        assert browser.put(
            f"{API}/runs/{active}/snapshot", content=latest, headers=upload_headers(latest, auth),
        ).status_code == 200
        assert browser.put(f"{API}/accounts/user", json={"password": USER_PASSWORD}).status_code == 409
        assert start(browser).status_code == 409
        assert agent_poll(browser, auth).status_code == 200
        run = start(browser).json()["run_id"]
        assert browser.get(f"{API}/runs/{run}/snapshot", headers=auth).content == latest
        sign_in(browser, "user")
        assert browser.get(f"{API}/status").json()["worlds"][0]["id"] == world["id"]
    with create_app(tmp_path / "coordinator", NETWORK).state.store.connection() as db:
        assert [row["id"] for row in db.execute("SELECT id FROM worlds")] == [world["id"]]


def test_world_catalog_requires_admin_and_keeps_generation_options(panel):
    app, admin = panel
    status = f"{API}/status"
    worlds = f"{API}/worlds"
    assert admin.get(status).json()["worlds"] == []
    assert admin.post(f"{API}/start").status_code == 422
    assert start(admin, str(uuid4())).status_code == 404
    assert admin.post(worlds, json={"name": "  "}).status_code == 422
    assert admin.post(worlds, json={"name": "Duro", "hardcore": True}).status_code == 422
    assert admin.post(worlds, json={"name": "Primero"}, headers={"X-CSRF-Token": ""}).status_code == 403
    assert admin.put(f"{API}/settings", json={"eula": True}).status_code == 200
    created = create_world(admin, " Aventura ", seed="Semilla original", pvp=False, max_players=7, gamemode="adventure")
    world_id = created["id"]
    endpoint = f"{worlds}/{world_id}"
    assert created["name"] == "Aventura"
    assert admin.post(worlds, json={"name": "aventura"}).status_code == 409
    assert admin.patch(endpoint, json={"seed": "Otra"}).status_code == 422
    assert admin.patch(endpoint, json={"max_players": 101}).status_code == 422
    assert admin.patch(endpoint, json={"hardcore": True}).status_code == 422
    assert admin.patch(endpoint, json={"generate_structures": False}).status_code == 200
    _, auth = enroll(admin, "PC", "127.0.0.2")
    assert admin.post(f"{API}/accounts", json={"name": "Alex", "password": USER_PASSWORD}).status_code == 201

    with TestClient(app, base_url="https://testserver") as user:
        sign_in(user, "Alex", USER_PASSWORD)
        assert user.get(status).json()["worlds"] == [{"id": world_id, "name": "Aventura", "saved_at": None}]
        assert user.post(worlds, json={"name": "Solo admin"}).status_code == 403
        assert user.patch(endpoint, json={"archived": True}).status_code == 403
        assert admin.patch(endpoint, json={"archived": True}).json()["archived"] is True
        assert user.get(status).json()["worlds"] == []
        assert start(user, world_id).status_code == 404
        assert start(admin, world_id).status_code == 409
        assert admin.patch(endpoint, json={"archived": False}).json()["id"] == world_id

    run = start(admin, world_id).raise_for_status().json()["run_id"]
    job = Job.model_validate(agent_poll(admin, auth).json()["job"])
    assert job.settings.seed == "Semilla original" and job.settings.max_players == 7
    assert job.settings.gamemode == "adventure" and job.settings.pvp is False
    assert job.settings.generate_structures is False
    assert admin.patch(endpoint, json={"name": "Aventura editada"}).status_code == 409
    assert admin.patch(endpoint, json={"archived": True}).status_code == 409
    assert event(admin, run, auth, "failed").status_code == 200
    assert admin.patch(endpoint, json={"generate_structures": True}).status_code == 409
    revised = admin.patch(endpoint, json={
        "name": "Supervivencia", "hardcore": True, "gamemode": "survival", "difficulty": "hard", "pvp": True,
    }).raise_for_status().json()
    assert revised["generation_locked"] and revised["name"] == "Supervivencia"
    assert start(admin, world_id).status_code == 202
    new_settings = Job.model_validate(agent_poll(admin, auth).json()["job"]).settings
    assert new_settings.hardcore and new_settings.pvp and new_settings.difficulty == "hard"


def test_worlds_have_independent_snapshots_and_only_one_reservation(panel, tmp_path):
    app, one = panel
    assert one.put(f"{API}/settings", json={"eula": True}).status_code == 200
    worlds = [create_world(one, name) for name in ("Bosque", "Isla")]
    _, auth_a = enroll(one, "PC A", "127.0.0.2")
    with TestClient(app, base_url="https://testserver") as two:
        sign_in(two)
        _, auth_b = enroll(two, "PC B", "127.0.0.3")
        competitors = list(zip((one, two), (auth_a, auth_b), worlds))
        with ThreadPoolExecutor(max_workers=2) as pool:
            starts = list(pool.map(lambda entry: start(entry[0], entry[2]["id"]), competitors))
        assert sorted(response.status_code for response in starts) == [202, 409]
        winner = next(index for index, response in enumerate(starts) if response.status_code == 202)
        client, auth, first = competitors[winner]
        other, other_auth, second = competitors[1 - winner]

        def finish(run, identity, content):
            assert event(one, run, identity, "claim").status_code == 200
            assert event(one, run, identity, "saving").status_code == 200
            return one.put(f"{API}/runs/{run}/snapshot", content=content, headers=upload_headers(content, identity))

        first_run = starts[winner].json()["run_id"]
        assert start(client, first["id"]).json()["run_id"] == first_run
        first_copy = make_world(tmp_path, first["name"])
        assert finish(first_run, auth, first_copy).status_code == 200
        second_run = start(other, second["id"]).raise_for_status().json()["run_id"]
        assert agent_poll(other, other_auth).json()["job"]["snapshot"] is None
        second_copy = make_world(tmp_path, second["name"])
        assert finish(second_run, other_auth, second_copy).status_code == 200

        path = f'{API}/worlds/{second["id"]}'
        saved = one.patch(path, json={"archived": True}).json()["saved_at"]
        assert saved and one.patch(path, json={"archived": False}).json()["saved_at"] == saved
        run = start(other, first["id"]).raise_for_status().json()["run_id"]
        assert other.get(f"{API}/runs/{run}/snapshot", headers=other_auth).content == first_copy
        assert event(other, run, other_auth, "claim").status_code == 200
        assert event(other, run, other_auth, "interrupted").status_code == 200
        assert start(client, second["id"]).status_code == 409
        assert one.post(f"{API}/runs/{run}/recover", json={"confirmed": True}).status_code == 200
        assert one.put(
            f"{API}/runs/{run}/snapshot", content=second_copy, headers=upload_headers(second_copy, other_auth),
        ).status_code == 410
        # Retrying a completed upload must not overwrite either world's latest save.
        assert one.put(
            f"{API}/runs/{first_run}/snapshot", content=first_copy, headers=upload_headers(first_copy, auth),
        ).status_code == 200
        resumed = start(client, second["id"]).raise_for_status().json()
        assert resumed["run"]["world"]["id"] == second["id"]
        assert client.get(f'{API}/runs/{resumed["run_id"]}/snapshot', headers=auth).content == second_copy


def test_new_jobs_are_never_sent_to_an_agent_without_world_options(panel):
    _, client = panel
    configure(client)
    _, auth = enroll(client, "PC anterior", "127.0.0.2")
    path = f"{API}/agents/poll"
    assert client.post(path, headers=auth, json={}).json()["job"] is None
    assert start(client).status_code == 409
    assert agent_poll(client, auth).status_code == 200
    assert start(client).status_code == 202
    assert client.post(path, headers=auth, json={}).json()["job"] is None
    assert client.get(f"{API}/status").json()["state"] == "failed"
    assert agent_poll(client, auth).status_code == 200
    claimed = start(client).json()["run_id"]
    assert event(client, claimed, auth, "claim").status_code == 200
    assert client.post(path, headers=auth, json={}).json()["job"] is None
    state = client.get(f"{API}/status").json()
    assert state["state"] == "interrupted" and state["busy"]


def test_host_memory_is_private_to_the_user_and_linked_pc(panel):
    app, admin = panel
    configure(admin)
    host_a, auth_a = enroll(admin, "PC A", "127.0.0.2")
    host_b, auth_b = enroll(admin, "PC B", "127.0.0.3")
    path_a, path_b = (f"{API}/agents/{host}/memory" for host in (host_a, host_b))
    accounts = {
        name: admin.post(f"{API}/accounts", json={"name": name, "password": USER_PASSWORD}).json()["id"]
        for name in ("Alex", "Clara")
    }
    assert admin.put(path_b, json={"memory_mib": 4096}).status_code == 403

    def pair(client, auth):
        code = admin.post(f"{API}/agents/pairing-code", headers=auth).json()
        assert client.post(f"{API}/pair", json=code).status_code == 200

    def memory(client):
        return client.get(f"{API}/status").json()["host_memory"]

    with TestClient(app, base_url="https://testserver") as alex, TestClient(app, base_url="https://testserver") as clara:
        sign_in(alex, "Alex", USER_PASSWORD)
        assert alex.put(path_a, json={"memory_mib": 4096}).status_code == 403
        pair(alex, auth_a)
        assert memory(alex) == {"memory_mib": None, "default_mib": 1024}
        for invalid in (1023, 65537, 2048.5):
            assert alex.put(path_a, json={"memory_mib": invalid}).status_code == 422
        assert alex.put(path_a, json={}).status_code == 422
        assert alex.put(path_a, json={"memory_mib": 4096}, headers={"X-CSRF-Token": ""}).status_code == 403
        assert alex.put(path_a, json={"memory_mib": 4096}).status_code == 200

        pair(alex, auth_b)
        assert memory(alex)["memory_mib"] is None
        assert alex.put(path_b, json={"memory_mib": 6144}).status_code == 200
        assert alex.put(path_a, json={"memory_mib": 2048}).status_code == 403

        sign_in(clara, "Clara", USER_PASSWORD)
        pair(clara, auth_a)
        assert memory(clara)["memory_mib"] is None
        assert clara.put(path_a, json={"memory_mib": 8192}).status_code == 200
        pair(alex, auth_a)
        assert memory(alex)["memory_mib"] == 4096
        assert memory(clara)["memory_mib"] == 8192

        store = app.state.store
        restarted = create_app(store.database.parent, NETWORK)
        with TestClient(restarted, base_url="https://testserver") as browser:
            browser.cookies.update(alex.cookies)
            assert memory(browser)["memory_mib"] == 4096
        pair(alex, auth_b)
        assert memory(alex)["memory_mib"] == 6144

        assert admin.delete(f"{API}/accounts/{accounts['Alex']}").status_code == 200
        with store.connection() as db:
            rows = db.execute("SELECT account, memory_mib FROM host_memory").fetchall()
            assert [tuple(row) for row in rows] == [(accounts["Clara"], 8192)]


def test_host_memory_changes_only_apply_to_new_runs(panel, tmp_path):
    app, admin = panel
    settings = configure(admin)
    host, auth = enroll(admin, "PC de Alex", "127.0.0.2")
    assert admin.post(f"{API}/accounts", json={"name": "Alex", "password": USER_PASSWORD}).status_code == 201
    memory_path = f"{API}/agents/{host}/memory"
    java = tmp_path / "java"
    java.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    java.chmod(0o700)
    minecraft = Minecraft(str(java), tmp_path)

    def job():
        return Job.model_validate(agent_poll(admin, auth).json()["job"])

    with TestClient(app, base_url="https://testserver") as user:
        sign_in(user, "Alex", USER_PASSWORD)
        pairing = admin.post(f"{API}/agents/pairing-code", headers=auth).json()
        assert user.post(f"{API}/pair", json=pairing).status_code == 200

        assert start(user).status_code == 202
        initial = job()
        assert initial.settings.memory_mib == settings["memory_mib"]
        with minecraft.launch(initial, tmp_path) as process:
            assert process.wait(timeout=5) == 0
        assert "-Xmx1024M" in (tmp_path / "server.log").read_text().splitlines()
        assert event(admin, initial.id, auth, "claim").status_code == 200
        assert event(admin, initial.id, auth, "ready").status_code == 200

        assert user.put(memory_path, json={"memory_mib": 4096}).status_code == 200
        active = start(user)
        assert active.status_code == 200 and active.json()["run_id"] == initial.id
        assert job().settings.memory_mib == initial.settings.memory_mib
        assert user.post(f"{API}/runs/{initial.id}/stop").status_code == 202
        assert event(admin, initial.id, auth, "saving").status_code == 200
        world = make_world(tmp_path)
        assert admin.put(
            f"{API}/runs/{initial.id}/snapshot", content=world, headers=upload_headers(world, auth),
        ).status_code == 200

        assert start(user).status_code == 202
        updated = job()
        assert updated.settings.model_dump() == {**initial.settings.model_dump(), "memory_mib": 4096}
        assert updated.snapshot == hashlib.sha256(world).hexdigest()
        with minecraft.launch(updated, tmp_path) as process:
            assert process.wait(timeout=5) == 0
        assert "-Xmx4096M" in (tmp_path / "server.log").read_text().splitlines()
        assert event(admin, updated.id, auth, "failed").status_code == 200

        assert user.put(memory_path, json={"memory_mib": None}).status_code == 200
        assert admin.put(f"{API}/settings", json={**settings, "memory_mib": 3072}).status_code == 200
        assert user.get(f"{API}/status").json()["host_memory"] == {"memory_mib": None, "default_mib": 3072}
        assert start(user).status_code == 202
        assert job().settings.memory_mib == 3072


def test_two_browsers_concurrent_start_stop_and_restore(panel, tmp_path):
    app, one = panel
    configure(one)
    host_a, auth_a = enroll(one, "PC A", "127.0.0.2")
    with TestClient(app, base_url="https://testserver") as two:
        sign_in(two)
        host_b, auth_b = enroll(two, "PC B", "127.0.0.3")
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(start, client) for client in (one, two)]
        starts = [future.result() for future in futures]
        assert sorted(item.status_code for item in starts) == [200, 202]
        assert starts[0].json()["run_id"] == starts[1].json()["run_id"]
        run = starts[0].json()["run_id"]
        winner = starts[0].json()["run"]["agent"]
        winner_auth, next_client, next_auth = (
            (auth_a, two, auth_b) if winner == host_a else (auth_b, one, auth_a)
        )
        assert winner in {host_a, host_b}
        assert event(one, run, next_auth, "claim").status_code == 410
        assert event(one, run, winner_auth, "claim").status_code == 200
        assert event(one, run, winner_auth, "ready").status_code == 200
        addresses = [client.get(f"{API}/status").json()["run"]["endpoint"] for client in (one, two)]
        assert addresses[0] == addresses[1]
        assert addresses[0] in {"127.0.0.2:25565", "127.0.0.3:25565"}
        assert one.post(f"{API}/runs/{run}/stop").status_code == 202
        assert event(one, run, winner_auth, "saving").status_code == 200

        content = make_world(tmp_path)
        endpoint = f"{API}/runs/{run}/snapshot"
        bad = one.put(endpoint, content=content[:20], headers=upload_headers(content, winner_auth))
        assert bad.status_code == 400
        assert one.get(f"{API}/status").json()["state"] == "saving"
        assert one.get(f"{API}/status").json()["worlds"][0]["saved_at"] is None
        headers = upload_headers(content, winner_auth)
        assert one.put(endpoint, content=content, headers=headers).status_code == 200
        assert one.put(endpoint, content=content, headers=headers).status_code == 200
        assert one.get(f"{API}/status").json()["state"] == "idle"

        next_run = start(next_client).json()["run_id"]
        assert next_run != run
        followup = next_client.get(f"{API}/runs/{next_run}/snapshot", headers=next_auth)
        assert followup.content == content


def test_restarted_coordinator_keeps_run_until_recovery(panel, tmp_path):
    app, one = panel
    configure(one)
    host, auth = enroll(one, "PC A", "127.0.0.2")
    previous = make_world(tmp_path)
    first = start(one).json()["run_id"]
    assert event(one, first, auth, "claim").status_code == 200
    assert event(one, first, auth, "saving").status_code == 200
    assert one.put(
        f"{API}/runs/{first}/snapshot", content=previous, headers=upload_headers(previous, auth)
    ).status_code == 200
    run = start(one).json()["run_id"]
    assert event(one, run, auth, "claim").status_code == 200
    assert event(one, run, auth, "ready").status_code == 200
    assert one.post(f"{API}/runs/{run}/stop").status_code == 202
    assert event(one, run, auth, "saving").status_code == 200
    corrupted = b"no world"
    assert one.put(
        f"{API}/runs/{run}/snapshot", content=corrupted, headers=upload_headers(corrupted, auth)
    ).status_code == 400
    with app.state.store.connection(write=True) as db:
        db.execute("UPDATE agents SET seen = ? WHERE id = ?", (time.time() - OFFLINE_AFTER - 1, host))

    restarted = create_app(tmp_path / "coordinator", NETWORK)
    with TestClient(restarted, base_url="https://testserver") as two:
        sign_in(two)
        _, next_auth = enroll(two, "PC B", "127.0.0.3")
        assert two.get(f"{API}/status").json()["state"] == "offline"
        assert start(two).json()["run_id"] == run
        path = f"{API}/runs/{run}/recover"
        assert two.post(path, json={"confirmed": False}).status_code == 422
        assert two.post(path, json={"confirmed": True}).status_code == 200
        upload = two.put(f"{API}/runs/{run}/snapshot", content=previous, headers=upload_headers(previous, auth))
        assert upload.status_code == 410
        started = start(two)
        assert started.status_code == 202
        run_id = started.json()["run_id"]
        assert two.get(f"{API}/runs/{run_id}/snapshot", headers=next_auth).content == previous


def test_console_resumes_and_keeps_only_the_latest_execution(panel):
    app, client = panel
    configure(client)
    _, auth = enroll(client, "Anfitrión", "127.0.0.2")
    with TestClient(app, base_url="https://testserver") as outsider:
        sign_in(outsider)
        _, other_auth = enroll(outsider, "Otro PC", "127.0.0.3")
    run = start(client).json()["run_id"]
    endpoint = f"{API}/runs/{run}/console"
    progress = {"phase": "jar", "bytes": 512, "total": 2048}
    agent_poll(client, other_auth, run=run, progress=progress)
    assert client.get(f"{API}/status").json()["progress"] is None
    agent_poll(client, auth, run=run, progress=progress)
    assert client.get(f"{API}/status").json()["progress"] == progress

    prefix = "Arranque 💎".encode()
    suffix = b"a" * (CONSOLE_PAGE - 2)
    first, second = (prefix + suffix)[:CONSOLE_PAGE], (prefix + suffix)[CONSOLE_PAGE:]
    assert client.put(endpoint, params={"offset": 0}, headers=other_auth, content=first).status_code == 410
    assert client.put(endpoint, params={"offset": 0}, headers=auth, content=first).json()["offset"] == len(first)
    assert client.put(endpoint, params={"offset": 0}, headers=auth, content=first).json()["offset"] == len(first)
    assert client.put(endpoint, params={"offset": len(first)}, headers=auth, content=second).json()["offset"] == len(prefix + suffix)
    tail = client.get(endpoint)
    assert tail.content == suffix
    assert client.get(endpoint, params={"before": tail.headers["X-Log-Start"]}).content == prefix
    assert event(client, run, auth, "failed").status_code == 200
    assert client.get(endpoint).content == suffix
    assert start(client).status_code == 202
    assert client.get(endpoint).status_code == 410
    assert not (app.state.store.consoles / run).exists()


def test_console_commands_use_session_and_go_to_the_host_once(panel):
    app, client = panel
    configure(client)
    _, auth = enroll(client, "Anfitrión", "127.0.0.2")
    with TestClient(app, base_url="https://testserver") as other:
        sign_in(other)
        _, other_auth = enroll(other, "Otro PC", "127.0.0.3")
    run = start(client).json()["run_id"]
    commands = f"{API}/runs/{run}/commands"
    assert client.post(commands, json={"command": "list"}).status_code == 409
    assert event(client, run, auth, "claim").status_code == 200
    assert event(client, run, auth, "ready").status_code == 200
    assert client.post(commands, json={"command": "list"}).status_code == 409
    agent_poll(client, auth)

    with TestClient(app, base_url="https://testserver") as browser:
        assert browser.get(f"{API}/runs/{run}/console").status_code == 401
        assert browser.post(commands, json={"command": "list"}).status_code == 401
        sign_in(browser)
        assert browser.post(commands, headers={"X-CSRF-Token": ""}, json={"command": "list"}).status_code == 403
        assert browser.post(commands, json={"command": "list\nstop"}).status_code == 422

    first = client.post(commands, json={"command": " /list "}).json()["id"]
    stop = client.post(commands, json={"command": "/minecraft:stop"}).json()["id"]
    assert agent_poll(client, other_auth).json()["command"] is None
    assert agent_poll(client, auth).json()["command"] == {"id": first, "command": "list"}
    assert agent_poll(client, auth).json()["command"] is None
    assert client.get(f"{commands}/{first}").json()["status"] == "pending"
    reply = agent_poll(client, auth, written=first).json()
    assert reply["job"]["state"] == "stopping"
    assert reply["command"] is None
    assert client.get(f"{commands}/{first}").json()["status"] == "written"
    assert client.get(f"{commands}/{stop}").json()["status"] == "written"
    assert client.post(commands, json={"command": "list"}).status_code == 409
    assert event(client, run, auth, "interrupted").status_code == 200
    assert client.post(f"{API}/runs/{run}/recover", json={"confirmed": True}).status_code == 200
    assert client.post(commands, json={"command": "list"}).status_code == 410


def test_archive_blocks_unsafe_path_and_checks_gzip_footer(tmp_path):
    malicious = tmp_path / "malicious.tar.gz"
    with tarfile.open(malicious, "w:gz") as archive:
        member = tarfile.TarInfo("world/../../escaped")
        member.size = 3
        archive.addfile(member, io.BytesIO(b"bad"))
    with pytest.raises(InvalidSnapshot):
        inspect_archive(malicious)

    content = make_world(tmp_path)
    archive = tmp_path / "broken.tar.gz"
    archive.write_bytes(content[:-5])
    with pytest.raises(InvalidSnapshot):
        inspect_archive(archive)


def test_saved_hardcore_changes_only_the_world_difficulty_flag(tmp_path):
    def tag(kind, name, value):
        return bytes([kind]) + len(name).to_bytes(2, "big") + name + value

    # Preserve unrelated strings in Java's modified UTF-8 encoding byte for byte.
    field = tag(1, b"hardcore", b"\0")
    difficulty = tag(10, b"difficulty_settings", field + b"\0")
    unrelated = tag(8, b"LevelName", b"\0\2\xc0\x80") + field
    root = tag(10, b"", tag(10, b"Data", unrelated + difficulty + b"\0") + b"\0")
    level = tmp_path / "level.dat"
    level.write_bytes(gzip.compress(root))
    set_saved_hardcore(level, True)
    enabled_difficulty = difficulty.replace(field, field[:-1] + b"\1")
    assert gzip.decompress(level.read_bytes()) == root.replace(difficulty, enabled_difficulty)
    set_saved_hardcore(level, False)
    assert gzip.decompress(level.read_bytes()) == root
    invalid = gzip.compress(root[:root.index(difficulty)])
    level.write_bytes(invalid)
    with pytest.raises(InvalidLevel, match="hardcore"):
        set_saved_hardcore(level, True)
    assert level.read_bytes() == invalid


@pytest.mark.parametrize("reply", ["now", "already"])
@pytest.mark.parametrize("pvp", [True, False])
def test_agent_accepts_pvp_confirmation_if_value_is_already_set(tmp_path, monkeypatch, reply, pvp):
    minecraft = Minecraft("java", tmp_path)
    log = tmp_path / "server.log"
    log.touch()
    value = str(pvp).lower()
    job = Job(id=str(uuid4()), state="starting", address="127.0.0.1", settings={"pvp": pvp}, snapshot=None)
    exit_codes = iter((None, 0))
    process = SimpleNamespace(poll=lambda: next(exit_codes))

    def confirm(current, command):
        assert current is process
        assert command == f"gamerule minecraft:pvp {value}"
        with log.open("a") as output:
            output.write(f"[12:34:56] [Server thread/INFO]: System chat: Game rule pvp is {reply} set to {value}\n")

    monkeypatch.setattr(minecraft, "send_command", confirm)
    minecraft.apply_pvp(job, process, log)


@pytest.mark.parametrize("total", [5, None])
def test_jar_progress_reports_streamed_bytes(tmp_path, monkeypatch, total):
    class Chunks(httpx.SyncByteStream):
        def __iter__(self):
            yield b"ab"
            yield b"cde"

    @contextmanager
    def stream(method, url, **kwargs):
        headers = {"Content-Length": str(total)} if total else {}
        yield httpx.Response(200, request=httpx.Request(method, url), headers=headers, stream=Chunks())

    monkeypatch.setattr("mcmp.minecraft.httpx.stream", stream)
    monkeypatch.setattr("mcmp.minecraft.SERVER_SHA1", hashlib.sha1(b"abcde").hexdigest())
    minecraft = Minecraft("java", tmp_path)
    updates = []
    minecraft.prepare_jar(lambda size, length: updates.append((size, length)))
    assert updates == [(0, None), (0, total), (2, total), (5, total)]
    assert minecraft.jar.read_bytes() == b"abcde"


def test_agent_rejects_incompatible_java(tmp_path):
    old_java = tmp_path / "old-java"
    old_java.write_text('#!/bin/sh\nprintf \'openjdk version "21.0.1"\\n\' >&2\n')
    old_java.chmod(0o700)
    job = Job(
        id="00000000-0000-0000-0000-000000000001", state="starting", address="127.0.0.1",
        settings={"eula": True}, snapshot=None,
    )
    with pytest.raises(MinecraftError, match="requiere Java 25"):
        Minecraft(str(old_java), tmp_path).preflight(job)



def test_agent_rejects_occupied_port(tmp_path):
    java = tmp_path / "java"
    java.write_text('#!/bin/sh\nprintf \'openjdk version "25.0.1"\\n\' >&2\n')
    java.chmod(0o700)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        job = Job(
            id="00000000-0000-0000-0000-000000000001", state="starting", address="127.0.0.1",
            settings={"eula": True, "port": listener.getsockname()[1]}, snapshot=None,
        )
        with pytest.raises(MinecraftError, match="puerto está ocupado"):
            Minecraft(str(java), tmp_path).preflight(job)
