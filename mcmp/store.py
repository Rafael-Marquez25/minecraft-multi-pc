import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from pydantic import ValidationError

from .protocol import (
    COMMAND_LIFETIME, CONSOLE_PAGE, OFFLINE_AFTER, VERSION, AgentReport, GlobalSettings,
    Settings, WorldOptions,
    sync_directory, token, token_digest,
)

SESSION_AGE = 12 * 60 * 60
BROWSER_AGE = 365 * 24 * 60 * 60
CODE_AGE = 10 * 60
AUTOMATIC_ENROLLMENT = "enroll-auto"

ACCOUNT_COLUMNS = """(
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL, password TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'admin' CHECK (role IN ('admin', 'user'))
)"""

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS accounts {ACCOUNT_COLUMNS};
CREATE TABLE IF NOT EXISTS sessions (
    digest TEXT PRIMARY KEY, account INTEGER NOT NULL REFERENCES accounts(id),
    csrf TEXT NOT NULL, expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS agents (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, digest TEXT UNIQUE NOT NULL,
    address TEXT, seen REAL, world_options INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS browsers (
    digest TEXT PRIMARY KEY, account INTEGER NOT NULL REFERENCES accounts(id),
    agent TEXT NOT NULL REFERENCES agents(id), expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS host_memory (
    account INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    agent TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    memory_mib INTEGER NOT NULL, PRIMARY KEY (account, agent)
);
CREATE TABLE IF NOT EXISTS codes (
    digest TEXT PRIMARY KEY, kind TEXT NOT NULL,
    agent TEXT REFERENCES agents(id), expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS coordinator_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1), settings TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS worlds (
    id TEXT PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE, options TEXT NOT NULL,
    snapshot TEXT, saved_at REAL, archived INTEGER NOT NULL DEFAULT 0,
    generation_locked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY, agent TEXT NOT NULL REFERENCES agents(id),
    world TEXT NOT NULL REFERENCES worlds(id), requires_world_options INTEGER NOT NULL DEFAULT 1,
    address TEXT NOT NULL, settings TEXT NOT NULL, base TEXT,
    state TEXT NOT NULL, claimed INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1, reason TEXT, result TEXT,
    created REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_run ON runs(active) WHERE active = 1;
CREATE TABLE IF NOT EXISTS run_activity (
    run TEXT PRIMARY KEY REFERENCES runs(id), progress TEXT
);
CREATE TABLE IF NOT EXISTS console_commands (
    id TEXT PRIMARY KEY, run TEXT NOT NULL REFERENCES runs(id), command TEXT NOT NULL,
    created REAL NOT NULL, handed REAL, written INTEGER NOT NULL DEFAULT 0
);
"""


class Problem(Exception):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def password_hash(password: str, salt: str) -> str:
    return hashlib.scrypt(
        password.encode(), salt=bytes.fromhex(salt), n=2**15, r=8, p=1,
        maxmem=64 * 1024**2, dklen=32,
    ).hex()


class Store:
    def __init__(self, directory: Path, network: ipaddress.IPv4Network):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.database = directory / "coordinator.sqlite3"
        self.snapshots = directory / "snapshots"
        self.snapshots.mkdir(exist_ok=True, mode=0o700)
        self.consoles = directory / "consoles"
        self.consoles.mkdir(exist_ok=True, mode=0o700)
        self.network = network
        with closing(sqlite3.connect(self.database, timeout=10, isolation_level=None)) as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(SCHEMA)
            # Rebuild the parent table without changing the IDs used by sessions and browsers.
            db.execute("PRAGMA foreign_keys = OFF")
            with db:
                db.execute("BEGIN IMMEDIATE")
                self.migrate_accounts(db)
                db.execute(
                    "INSERT OR IGNORE INTO coordinator_settings (id, settings) VALUES (1, ?)",
                    (GlobalSettings().model_dump_json(),),
                )
                self.migrate_worlds(db)
                if db.execute("PRAGMA foreign_key_check").fetchone():
                    raise sqlite3.IntegrityError("La migración no conserva las referencias de la base de datos.")

    @staticmethod
    def migrate_accounts(db: sqlite3.Connection) -> None:
        schema, = db.execute("SELECT sql FROM sqlite_schema WHERE name = 'accounts'").fetchone()
        has_role = db.execute("SELECT 1 FROM pragma_table_info('accounts') WHERE name = 'role'").fetchone()
        if "AUTOINCREMENT" in schema.upper() and has_role:
            return
        db.execute(f"CREATE TABLE accounts_new {ACCOUNT_COLUMNS}")
        role = "role" if has_role else "'admin'"
        db.execute(f"INSERT INTO accounts_new (id, name, password, role) SELECT id, name, password, {role} FROM accounts")
        db.execute("DROP TABLE accounts")
        db.execute("ALTER TABLE accounts_new RENAME TO accounts")

    @staticmethod
    def migrate_worlds(db: sqlite3.Connection) -> None:
        if not db.execute("SELECT 1 FROM pragma_table_info('agents') WHERE name = 'world_options'").fetchone():
            db.execute("ALTER TABLE agents ADD COLUMN world_options INTEGER NOT NULL DEFAULT 0")
        if not db.execute("SELECT 1 FROM pragma_table_info('runs') WHERE name = 'world'").fetchone():
            db.execute("ALTER TABLE runs ADD COLUMN world TEXT REFERENCES worlds(id)")
            db.execute("ALTER TABLE runs ADD COLUMN requires_world_options INTEGER NOT NULL DEFAULT 0")
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'instance'").fetchone():
            return
        instance = db.execute("SELECT settings, snapshot, saved_at FROM instance WHERE id = 1").fetchone()
        if instance:
            legacy_settings, snapshot, saved_at = instance
            settings = json.loads(legacy_settings)
            global_settings = GlobalSettings.model_validate({
                name: settings[name] for name in GlobalSettings.model_fields if name in settings
            })
            options = WorldOptions.model_validate(settings)
            world = str(uuid.uuid4())
            locked = bool(snapshot or db.execute("SELECT 1 FROM runs LIMIT 1").fetchone())
            db.execute("UPDATE coordinator_settings SET settings = ? WHERE id = 1", (global_settings.model_dump_json(),))
            db.execute(
                "INSERT INTO worlds (id, name, options, snapshot, saved_at, generation_locked) VALUES (?, ?, ?, ?, ?, ?)",
                (world, "Mundo actual", options.model_dump_json(), snapshot, saved_at, locked),
            )
            db.execute("UPDATE runs SET world = ? WHERE world IS NULL", (world,))
        db.execute("DROP TABLE instance")

    @contextmanager
    def connection(self, *, write: bool = False):
        db = sqlite3.connect(self.database, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def add_account(self, name: str, password: str) -> None:
        if name == "user":
            raise Problem("Crea la cuenta user desde el panel de administración.", 400)
        self.insert_account(name, password, "admin")

    def create_user(self, name: str, password: str) -> dict:
        return self.insert_account(name.strip(), password, "user")

    def insert_account(self, name: str, password: str, role: str) -> dict:
        if not 1 <= len(name) <= 64:
            raise Problem("Usa un nombre de 1 a 64 caracteres.", 400)
        hashed = self.hash_new_password(password)
        with self.connection(write=True) as db:
            account = db.execute(
                "INSERT INTO accounts (name, password, role) VALUES (?, ?, ?) "
                "ON CONFLICT(name) DO NOTHING RETURNING id, name",
                (name, hashed, role),
            ).fetchone()
            if account is None:
                raise Problem("Ya existe una cuenta con ese nombre.")
            return dict(account)

    @staticmethod
    def hash_new_password(password: str) -> str:
        if not 12 <= len(password) <= 256:
            raise Problem("Usa una contraseña de 12 a 256 caracteres.", 400)
        salt = secrets.token_hex(16)
        return f"{salt}:{password_hash(password, salt)}"

    def set_user_password(self, password: str) -> None:
        hashed = self.hash_new_password(password)
        with self.connection(write=True) as db:
            account = db.execute(
                "INSERT INTO accounts (name, password, role) VALUES ('user', ?, 'user') "
                "ON CONFLICT(name) DO UPDATE SET password = excluded.password "
                "WHERE accounts.role = 'user' RETURNING id",
                (hashed,),
            ).fetchone()
            if account is None:
                raise Problem("Ya existe una cuenta de administración llamada user.")
            db.execute("DELETE FROM sessions WHERE account = ?", (account["id"],))

    def reset_user_password(self, account: int, password: str) -> None:
        hashed = self.hash_new_password(password)
        with self.connection(write=True) as db:
            updated = db.execute(
                "UPDATE accounts SET password = ? WHERE id = ? AND role = 'user'", (hashed, account),
            )
            if not updated.rowcount:
                raise Problem("No se encontró la cuenta de usuario.", 404)
            db.execute("DELETE FROM sessions WHERE account = ?", (account,))

    def delete_user(self, account: int) -> None:
        with self.connection(write=True) as db:
            if not db.execute("SELECT 1 FROM accounts WHERE id = ? AND role = 'user'", (account,)).fetchone():
                raise Problem("No se encontró la cuenta de usuario.", 404)
            db.execute("DELETE FROM sessions WHERE account = ?", (account,))
            db.execute("DELETE FROM browsers WHERE account = ?", (account,))
            db.execute("DELETE FROM accounts WHERE id = ?", (account,))

    def login(self, name: str, password: str) -> str:
        with self.connection() as db:
            account = db.execute("SELECT * FROM accounts WHERE name = ?", (name,)).fetchone()
        salt, stored = account["password"].split(":") if account else ("0" * 32, "0" * 64)
        matches = hmac.compare_digest(stored, password_hash(password, salt))
        if not account or not matches:
            raise Problem("Usuario o contraseña incorrectos.", 401)
        session, csrf = token(), token()
        now = time.time()
        with self.connection(write=True) as db:
            db.execute("DELETE FROM sessions WHERE expires < ?", (now,))
            inserted = db.execute(
                "INSERT INTO sessions SELECT ?, id, ?, ? FROM accounts WHERE id = ? AND password = ?",
                (token_digest(session), csrf, now + SESSION_AGE, account["id"], account["password"]),
            )
            if not inserted.rowcount:
                raise Problem("Usuario o contraseña incorrectos.", 401)
        return session

    def session(self, key: str) -> sqlite3.Row | None:
        with self.connection() as db:
            return db.execute(
                "SELECT s.*, a.name, a.role FROM sessions s JOIN accounts a ON a.id = s.account "
                "WHERE s.digest = ? AND s.expires > ?",
                (token_digest(key), time.time()),
            ).fetchone()

    def logout(self, key: str) -> None:
        with self.connection(write=True) as db:
            db.execute("DELETE FROM sessions WHERE digest = ?", (token_digest(key),))

    def create_code(self, kind: str, agent: str | None = None) -> str:
        code = secrets.token_urlsafe(18)
        now = time.time()
        with self.connection(write=True) as db:
            db.execute("DELETE FROM codes WHERE expires < ?", (now,))
            db.execute(
                "INSERT INTO codes VALUES (?, ?, ?, ?)",
                (token_digest(code), kind, agent, now + CODE_AGE),
            )
        return code

    @staticmethod
    def consume_code(
        db: sqlite3.Connection, kind: str, code: str, *, alternative_kind: str | None = None,
    ) -> sqlite3.Row:
        row = db.execute(
            "DELETE FROM codes WHERE digest = ? AND kind IN (?, ?) AND expires > ? RETURNING *",
            (token_digest(code), kind, alternative_kind, time.time()),
        ).fetchone()
        if not row:
            raise Problem("El código caducó, ya se usó o es incorrecto.", 400)
        return row

    def enrollment_address(self, peer: str | None) -> str:
        try:
            address = ipaddress.IPv4Address(peer or "")
        except ValueError:
            address = None
        if (
            address is None or address not in self.network or address.is_unspecified or address.is_multicast
            or (self.network.prefixlen < 31 and address in (self.network.network_address, self.network.broadcast_address))
        ):
            raise Problem("Conecta el PC a la VPN y usa la URL HTTPS directa del coordinador para registrarlo.", 400)
        return str(address)

    def enroll(self, code: str, name: str, *, peer: str | None = None) -> dict:
        agent, key = str(uuid.uuid4()), token()
        with self.connection(write=True) as db:
            row = self.consume_code(db, "enroll", code, alternative_kind=AUTOMATIC_ENROLLMENT)
            address = self.enrollment_address(peer) if row["kind"] == AUTOMATIC_ENROLLMENT else None
            db.execute(
                "INSERT INTO agents (id, name, digest, address) VALUES (?, ?, ?, ?)",
                (agent, name, token_digest(key), address),
            )
        return {"id": agent, "token": key}

    def authenticate_agent(self, key: str) -> str:
        with self.connection() as db:
            row = db.execute("SELECT id FROM agents WHERE digest = ?", (token_digest(key),)).fetchone()
        if not row:
            raise Problem("Credencial de agente incorrecta.", 401)
        return row["id"]

    def pair(
        self, account: int, old_key: str, code: str, *, session_digest: str, require_configured: bool,
    ) -> str:
        key = token()
        now = time.time()
        with self.connection(write=True) as db:
            valid_session = db.execute(
                "SELECT 1 FROM sessions WHERE digest = ? AND account = ? AND expires > ?",
                (session_digest, account, now),
            ).fetchone()
            if valid_session is None:
                raise Problem("Inicia sesión en el panel.", 401)
            row = self.consume_code(db, "pair", code)
            if require_configured:
                host = db.execute("SELECT address FROM agents WHERE id = ?", (row["agent"],)).fetchone()
                if not host["address"] or ipaddress.IPv4Address(host["address"]) not in self.network:
                    raise Problem("Pide al admin que configure la dirección del PC antes de vincularlo.")
            db.execute("DELETE FROM browsers WHERE expires < ?", (now,))
            db.execute("DELETE FROM browsers WHERE account = ? AND digest = ?", (account, token_digest(old_key)))
            db.execute(
                "INSERT INTO browsers VALUES (?, ?, ?, ?)",
                (token_digest(key), account, row["agent"], now + BROWSER_AGE),
            )
        return key

    @staticmethod
    def browser_agent(db: sqlite3.Connection, account: int, key: str) -> str | None:
        row = db.execute(
            "SELECT agent FROM browsers WHERE account = ? AND digest = ? AND expires > ?",
            (account, token_digest(key), time.time()),
        ).fetchone()
        return row["agent"] if row else None

    @staticmethod
    def host_memory_override(db: sqlite3.Connection, account: int, agent: str) -> int | None:
        row = db.execute(
            "SELECT memory_mib FROM host_memory WHERE account = ? AND agent = ?", (account, agent),
        ).fetchone()
        return row["memory_mib"] if row else None

    def set_host_memory(self, account: int, browser: str, agent: str, memory_mib: int | None) -> None:
        with self.connection(write=True) as db:
            if self.browser_agent(db, account, browser) != agent:
                raise Problem("Solo puedes ajustar la RAM del PC vinculado a este navegador.", 403)
            if memory_mib is None:
                db.execute("DELETE FROM host_memory WHERE account = ? AND agent = ?", (account, agent))
            else:
                db.execute(
                    "INSERT INTO host_memory (account, agent, memory_mib) VALUES (?, ?, ?) "
                    "ON CONFLICT(account, agent) DO UPDATE SET memory_mib = excluded.memory_mib",
                    (account, agent, memory_mib),
                )

    @staticmethod
    def active(db: sqlite3.Connection) -> sqlite3.Row | None:
        return db.execute("SELECT * FROM runs WHERE active = 1").fetchone()

    @staticmethod
    def latest(db: sqlite3.Connection) -> sqlite3.Row | None:
        return db.execute("SELECT * FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()

    @staticmethod
    def online(seen: float | None) -> bool:
        return seen is not None and time.time() - seen < OFFLINE_AFTER

    @staticmethod
    def worlds_for_account(db: sqlite3.Connection, account: int, world_id: str | None = None) -> sqlite3.Cursor:
        return db.execute(
            "SELECT worlds.* FROM worlds JOIN accounts ON accounts.id = ? "
            "WHERE (accounts.role = 'admin' OR worlds.archived = 0) AND (? IS NULL OR worlds.id = ?) "
            "ORDER BY worlds.archived, worlds.name, worlds.id",
            (account, world_id, world_id),
        )

    @classmethod
    def require_world(cls, db: sqlite3.Connection, account: int, world_id: str) -> sqlite3.Row:
        world = cls.worlds_for_account(db, account, world_id).fetchone()
        if world is None:
            raise Problem("El mundo no está disponible.", 404)
        return world

    @staticmethod
    def world_summary(world: sqlite3.Row) -> dict:
        return {"id": world["id"], "name": world["name"], "saved_at": world["saved_at"]}

    @classmethod
    def world_details(cls, world: sqlite3.Row) -> dict:
        return {
            **cls.world_summary(world),
            "archived": bool(world["archived"]),
            "generation_locked": bool(world["generation_locked"]),
            "options": WorldOptions.model_validate_json(world["options"]).model_dump(),
        }

    def create_world(self, account: int, name: str, options: WorldOptions) -> dict:
        with self.connection(write=True) as db:
            world_id = str(uuid.uuid4())
            self.write_world(db, "INSERT INTO worlds (name, options, id) VALUES (?, ?, ?)", name, options, world_id)
            return self.world_details(self.require_world(db, account, world_id))

    @staticmethod
    def write_world(db: sqlite3.Connection, statement: str, name: str, options: WorldOptions, world_id: str) -> None:
        try:
            db.execute(statement, (name, options.model_dump_json(), world_id))
        except sqlite3.IntegrityError as error:
            if error.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                raise
            raise Problem("Ya hay un mundo con ese nombre.") from error

    def update_world(
        self, account: int, world_id: str, *, name: str | None, changes: dict, archived: bool | None,
    ) -> dict:
        with self.connection(write=True) as db:
            world = self.require_world(db, account, world_id)
            run = self.active(db)
            if run and run["world"] == world_id:
                raise Problem("Detén este mundo y espera a que termine el guardado.")
            if archived is not None:
                db.execute("UPDATE worlds SET archived = ? WHERE id = ?", (archived, world_id))
            else:
                previous = WorldOptions.model_validate_json(world["options"])
                structures = changes.get("generate_structures", previous.generate_structures)
                if world["generation_locked"] and structures != previous.generate_structures:
                    raise Problem("La generación de estructuras queda fijada desde el primer arranque.")
                try:
                    options = WorldOptions.model_validate({**previous.model_dump(), **changes})
                except ValidationError as error:
                    raise Problem("Hardcore requiere supervivencia y dificultad difícil.", 422) from error
                updated_name = name if name is not None else world["name"]
                self.write_world(db, "UPDATE worlds SET name = ?, options = ? WHERE id = ?",
                                 updated_name, options, world_id)
            return self.world_details(self.require_world(db, account, world_id))

    def overview(self, account: int, browser: str, *, admin: bool) -> dict:
        with self.connection() as db:
            paired = self.browser_agent(db, account, browser)
            worlds = {row["id"]: row for row in self.worlds_for_account(db, account)}
            agents = [
                {"id": row["id"], "name": row["name"], "address": row["address"],
                 "online": self.online(row["seen"]), "world_options": bool(row["world_options"])}
                for row in db.execute("SELECT * FROM agents ORDER BY name, id")
            ]
            run = self.active(db)
            latest = self.latest(db)
            if latest and latest["world"] not in worlds:
                latest = None
            activity = db.execute("SELECT progress FROM run_activity WHERE run = ?", (latest["id"],)).fetchone() if latest else None
            visible = run or (latest if latest and latest["state"] == "failed" else None)
            state = "idle"
            current = None
            if visible and visible["world"] in worlds:
                host = next(agent for agent in agents if agent["id"] == visible["agent"])
                state = visible["state"] if not run or host["online"] else "offline"
                config = Settings.model_validate_json(visible["settings"])
                current = {
                    "id": visible["id"], "host": host["name"], "agent": host["id"],
                    "state": visible["state"], "reason": visible["reason"],
                    "endpoint": f'{visible["address"]}:{config.port}' if state == "running" else None,
                    "world": self.world_summary(worlds[visible["world"]]),
                }
            settings = self.global_settings(db)
            describe_world = self.world_details if admin else self.world_summary
            overview = {
                "state": state, "run": current, "paired": paired,
                "agents": agents if admin else [host for host in agents if host["id"] == paired],
                "settings": settings.model_dump() if admin else {"version": settings.version, "eula": settings.eula},
                "worlds": [describe_world(world) for world in worlds.values()],
                "busy": run is not None,
                "progress": json.loads(activity["progress"]) if state == "starting" and activity and activity["progress"] else None,
                "console": {
                    "run": latest["id"], "world": worlds[latest["world"]]["name"],
                    "commands": admin and state == "running" and activity is not None,
                } if latest else None,
            }
            if admin:
                overview["network"] = str(self.network)
                overview["users"] = [dict(row) for row in db.execute(
                    "SELECT id, name FROM accounts WHERE role = 'user' ORDER BY name"
                )]
                overview["user_configured"] = any(user["name"] == "user" for user in overview["users"])
            elif paired is not None:
                overview["host_memory"] = {
                    "memory_mib": self.host_memory_override(db, account, paired),
                    "default_mib": settings.memory_mib,
                }
            return overview

    @staticmethod
    def global_settings(db: sqlite3.Connection) -> GlobalSettings:
        row = db.execute("SELECT settings FROM coordinator_settings WHERE id = 1").fetchone()
        return GlobalSettings.model_validate_json(row["settings"])

    def update_settings(self, settings: GlobalSettings) -> None:
        if settings.version != VERSION:
            raise Problem("Solo está disponible Minecraft Java 26.3.", 400)
        with self.connection(write=True) as db:
            if self.active(db):
                raise Problem("Detén el servidor y espera a que termine el guardado.")
            db.execute("UPDATE coordinator_settings SET settings = ? WHERE id = 1", (settings.model_dump_json(),))

    def set_address(self, agent: str, address: str) -> None:
        ip = ipaddress.ip_address(address)
        if ip not in self.network or ip.is_unspecified or ip.is_multicast:
            raise Problem(f"Introduce una IPv4 de la red {self.network}.", 400)
        with self.connection(write=True) as db:
            run = self.active(db)
            if run and run["agent"] == agent:
                raise Problem("La dirección de un anfitrión activo queda fijada hasta que termine.")
            updated = db.execute("UPDATE agents SET address = ? WHERE id = ?", (str(ip), agent))
            if not updated.rowcount:
                raise Problem("No se encontró el agente.", 404)

    def start(self, account: int, browser: str, world_id: str) -> tuple[str, bool]:
        with self.connection(write=True) as db:
            world = self.require_world(db, account, world_id)
            if world["archived"]:
                raise Problem("Restaura este mundo antes de iniciarlo.")
            run = self.active(db)
            if run:
                if run["world"] == world_id:
                    return run["id"], False
                raise Problem("Ya hay otro mundo en uso. Espera a que termine el guardado.")
            agent = self.browser_agent(db, account, browser)
            if not agent:
                raise Problem("Vincula este navegador con el agente de tu PC.")
            host = db.execute("SELECT * FROM agents WHERE id = ?", (agent,)).fetchone()
            if not self.online(host["seen"]):
                raise Problem("El agente vinculado está sin conexión.")
            if not host["address"] or ipaddress.IPv4Address(host["address"]) not in self.network:
                raise Problem(f"Guarda una dirección del agente en la red {self.network} antes de iniciar.")
            if not host["world_options"]:
                raise Problem("Actualiza el agente de este PC para iniciar mundos.")
            global_settings = self.global_settings(db)
            if not global_settings.eula:
                raise Problem("Acepta la EULA en los ajustes antes de iniciar.")
            settings = Settings.model_validate({**global_settings.model_dump(), **json.loads(world["options"])})
            memory_mib = self.host_memory_override(db, account, agent)
            if memory_mib is not None:
                settings.memory_mib = memory_mib
            previous = self.latest(db)
            run_id = str(uuid.uuid4())
            db.execute(
                "INSERT INTO runs (id, agent, world, requires_world_options, address, settings, base, state, created) "
                "VALUES (?, ?, ?, 1, ?, ?, ?, 'starting', ?)",
                (run_id, agent, world_id, host["address"], settings.model_dump_json(), world["snapshot"], time.time()),
            )
            db.execute("UPDATE worlds SET generation_locked = 1 WHERE id = ?", (world_id,))
            db.execute("DELETE FROM run_activity")
            db.execute("DELETE FROM console_commands")
        if previous:
            try:
                (self.consoles / previous["id"]).unlink(missing_ok=True)
            except OSError:
                # The previous log is already inaccessible through the API.
                pass
        return run_id, True

    def stop(self, run_id: str, account: int) -> None:
        with self.connection(write=True) as db:
            run = self.require_run(db, run_id)
            self.require_world(db, account, run["world"])
            self.request_stop(db, run)

    @staticmethod
    def request_stop(db: sqlite3.Connection, run: sqlite3.Row) -> None:
        if run["state"] in {"stopping", "saving"}:
            return
        if run["state"] != "running":
            raise Problem("La ejecución todavía no se puede detener.")
        db.execute("UPDATE runs SET state = 'stopping' WHERE id = ?", (run["id"],))

    def recover(self, run_id: str) -> None:
        with self.connection(write=True) as db:
            run = self.require_run(db, run_id)
            host = db.execute("SELECT seen FROM agents WHERE id = ?", (run["agent"],)).fetchone()
            if self.online(host["seen"]) and run["state"] != "interrupted":
                raise Problem("El anfitrión ha vuelto. Comprueba el estado antes de recuperarlo.")
            db.execute("UPDATE runs SET state = 'revoked', active = 0 WHERE id = ?", (run_id,))

    def poll(self, agent: str, report: AgentReport | None) -> dict:
        with self.connection(write=True) as db:
            now = time.time()
            world_options = bool(report and report.world_options)
            db.execute("UPDATE agents SET seen = ?, world_options = ? WHERE id = ?", (now, world_options, agent))
            latest = self.latest(db)
            run = self.active(db)
            result = {"job": None, "latest": latest["id"] if latest else None, "console": None, "command": None}
            if run and run["agent"] == agent and run["requires_world_options"] and not world_options:
                db.execute(
                    "UPDATE runs SET state = ?, active = ?, reason = ? WHERE id = ?",
                    ("interrupted" if run["claimed"] else "failed", run["claimed"],
                     "Actualiza el agente de este PC para iniciar mundos.", run["id"]),
                )
                return result
            if latest and latest["agent"] == agent and report is not None:
                result["console"] = latest["id"]
                if report.written:
                    db.execute(
                        "UPDATE console_commands SET written = 1 WHERE run = ? AND id = ? AND handed IS NOT NULL",
                        (latest["id"], str(report.written)),
                    )
            if run and run["agent"] == agent:
                state = run["state"]
                if report is None:
                    db.execute("DELETE FROM run_activity WHERE run = ?", (run["id"],))
                else:
                    db.execute("INSERT OR IGNORE INTO run_activity (run) VALUES (?)", (run["id"],))
                    if state == "starting" and str(report.run) == run["id"] and report.progress:
                        progress = report.progress.model_dump_json()
                        db.execute("UPDATE run_activity SET progress = ? WHERE run = ? AND progress IS NOT ?", (progress, run["id"], progress))
                    if state == "running":
                        command = self.take_command(db, run["id"], now)
                        if command and command["command"] in {"stop", "minecraft:stop"}:
                            self.request_stop(db, run)
                            state = "stopping"
                            db.execute("UPDATE console_commands SET written = 1 WHERE id = ?", (command["id"],))
                        else:
                            result["command"] = command
                result["job"] = {
                    "id": run["id"], "state": state, "address": run["address"],
                    "settings": Settings.model_validate_json(run["settings"]).model_dump(),
                    "snapshot": run["base"],
                }
            return result

    def read_console(self, run_id: str, before: int | None, after: int | None, account: int) -> tuple[bytes, int, int]:
        with self.connection() as db:
            latest = self.latest(db)
            if not latest or latest["id"] != run_id:
                raise Problem("La consola de esa ejecución ya no está disponible.", 410)
            self.require_world(db, account, latest["world"])
        try:
            with (self.consoles / run_id).open("rb") as log:
                size = os.fstat(log.fileno()).st_size
                end = min(size, before) if before is not None else size
                start = max(0, end - CONSOLE_PAGE)
                if after is not None:
                    start = min(after, size)
                    end = min(size, start + CONSOLE_PAGE)
                log.seek(start)
                data = log.read(end - start)
                if after is None and start:
                    # Keep the preceding UTF-8 character on the preceding page.
                    skip = 0
                    while skip < len(data) and (data[skip] & 0xc0) == 0x80:
                        skip += 1
                    start += skip
                    data = data[skip:]
                return data, start, start + len(data)
        except FileNotFoundError:
            return b"", 0, 0

    def append_console(self, run_id: str, agent: str, offset: int, data: bytes) -> int:
        with self.connection(write=True) as db:
            latest = self.latest(db)
            if not latest or latest["id"] != run_id or latest["agent"] != agent:
                raise Problem("La consola de esa ejecución ya no está asignada.", 410)
            with (self.consoles / run_id).open("ab") as log:
                size = log.tell()
                if size == offset and data:
                    log.write(data)
                    size += len(data)
                return size

    def queue_command(self, run_id: str, command: str) -> str:
        with self.connection(write=True) as db:
            run = self.require_run(db, run_id)
            host = db.execute("SELECT seen FROM agents WHERE id = ?", (run["agent"],)).fetchone()
            supported = db.execute("SELECT 1 FROM run_activity WHERE run = ?", (run_id,)).fetchone()
            if run["state"] != "running" or not self.online(host["seen"]) or not supported:
                raise Problem("La consola acepta comandos cuando Minecraft y su agente están conectados.")
            now = time.time()
            db.execute("DELETE FROM console_commands WHERE created < ?", (now - 3600,))
            pending = db.execute(
                "SELECT count(*) FROM console_commands WHERE run = ? AND handed IS NULL AND created >= ?",
                (run_id, now - COMMAND_LIFETIME),
            ).fetchone()[0]
            if pending >= 32:
                raise Problem("La cola de comandos está llena. Espera a que el agente la procese.", 429)
            command_id = str(uuid.uuid4())
            db.execute("INSERT INTO console_commands (id, run, command, created) VALUES (?, ?, ?, ?)", (command_id, run_id, command, now))
            return command_id

    @staticmethod
    def take_command(db: sqlite3.Connection, run_id: str, now: float) -> dict | None:
        if db.execute(
            "SELECT 1 FROM console_commands WHERE run = ? AND handed >= ? AND written = 0",
            (run_id, now - COMMAND_LIFETIME),
        ).fetchone():
            return None
        row = db.execute(
            "SELECT id, command FROM console_commands WHERE run = ? AND handed IS NULL AND created >= ? ORDER BY rowid LIMIT 1",
            (run_id, now - COMMAND_LIFETIME),
        ).fetchone()
        if row:
            db.execute("UPDATE console_commands SET handed = ? WHERE id = ?", (now, row["id"]))
            return dict(row)
        return None

    def command_status(self, run_id: str, command_id: str) -> str:
        with self.connection() as db:
            row = db.execute(
                "SELECT command.created, command.handed, command.written, runs.state FROM console_commands command "
                "JOIN runs ON runs.id = command.run WHERE command.run = ? AND command.id = ?",
                (run_id, command_id),
            ).fetchone()
            if not row:
                raise Problem("El comando ya no está disponible.", 404)
            if row["written"]:
                return "written"
            if time.time() >= (row["handed"] or row["created"]) + COMMAND_LIFETIME or (row["state"] != "running" and not row["handed"]):
                return "unknown"
            return "pending"

    @staticmethod
    def require_run(db: sqlite3.Connection, run_id: str, agent: str | None = None) -> sqlite3.Row:
        run = db.execute("SELECT * FROM runs WHERE id = ? AND active = 1", (run_id,)).fetchone()
        if not run or (agent and run["agent"] != agent):
            raise Problem("La ejecución ya no está asignada.", 410)
        return run

    def event(self, run_id: str, agent: str, event: str, reason: str | None) -> None:
        with self.connection(write=True) as db:
            run = self.require_run(db, run_id, agent)
            state = run["state"]
            if event == "claim" and state == "starting":
                db.execute("UPDATE runs SET claimed = 1 WHERE id = ?", (run_id,))
                return
            if event == "ready" and state in {"running", "stopping", "saving"}:
                return
            if event == "ready" and state == "starting" and run["claimed"]:
                next_state = "running"
            elif event == "saving" and state in {"starting", "running", "stopping", "saving"} and run["claimed"]:
                next_state = "saving"
            elif event == "failed" and state == "starting":
                next_state = "failed"
            elif event == "interrupted" and state in {"starting", "running", "stopping", "saving", "interrupted"}:
                next_state = "interrupted"
            else:
                raise Problem("La ejecución cambió de estado.")
            db.execute(
                "UPDATE runs SET state = ?, active = ?, reason = ? WHERE id = ?",
                (next_state, int(next_state != "failed"), reason, run_id),
            )

    def snapshot_to_download(self, run_id: str, agent: str) -> Path:
        with self.connection() as db:
            run = self.require_run(db, run_id, agent)
            if not run["base"]:
                raise Problem("Esta ejecución empieza con un mundo nuevo.", 404)
            target = self.snapshots / f'{run["base"]}.tar.gz'
            if not target.is_file():
                raise Problem("La copia guardada no está disponible.", 404)
            return target

    @staticmethod
    def check_publication(db: sqlite3.Connection, run_id: str, agent: str, digest: str) -> bool:
        row = db.execute("SELECT * FROM runs WHERE id = ? AND agent = ?", (run_id, agent)).fetchone()
        if row and row["state"] == "done" and row["result"] == digest:
            return True
        if not row or not row["active"]:
            raise Problem("La ejecución ya no está asignada.", 410)
        if row["state"] != "saving":
            raise Problem("La ejecución no está en fase de guardado.")
        return False

    def already_published(self, run_id: str, agent: str, digest: str) -> bool:
        with self.connection() as db:
            return self.check_publication(db, run_id, agent, digest)

    def publish(self, run_id: str, agent: str, digest: str, archive: Path) -> None:
        with self.connection(write=True) as db:
            if self.check_publication(db, run_id, agent, digest):
                return
            target = self.snapshots / f"{digest}.tar.gz"
            archive.replace(target)
            sync_directory(self.snapshots)
            db.execute(
                "UPDATE worlds SET snapshot = ?, saved_at = ? WHERE id = (SELECT world FROM runs WHERE id = ?)",
                (digest, time.time(), run_id),
            )
            db.execute(
                "UPDATE runs SET state = 'done', active = 0, result = ? WHERE id = ?",
                (digest, run_id),
            )
