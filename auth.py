"""Users and sessions (SQLite). Roles: viewer (read-only), admin (+ DAH submission).

CLI (passwords are always prompted, never passed as arguments):
    python auth.py list
    python auth.py add-user <login> [--role viewer|admin]
    python auth.py passwd <login>
    python auth.py set-role <login> viewer|admin
    python auth.py disable <login> | enable <login>
"""
import getpass
import hashlib
import hmac
import secrets
import sys
import time

ROLES = ("viewer", "admin")
SESSION_DAYS = 30
_ITER = 300_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    login TEXT PRIMARY KEY, pw_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'viewer',
    disabled INTEGER NOT NULL DEFAULT 0, created INTEGER
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY, login TEXT NOT NULL, expires INTEGER NOT NULL
);
"""


def hash_password(pw, salt=None):
    salt = salt or secrets.token_bytes(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, _ITER)
    return f"pbkdf2_sha256${_ITER}${salt.hex()}${h.hex()}"


def check_password(pw, stored):
    try:
        _, it, salt, h = stored.split("$")
        calc = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), int(it))
        return hmac.compare_digest(calc.hex(), h)
    except (ValueError, AttributeError):
        return False


def _token_hash(token):
    # only a hash of the session token is stored, so a leaked DB doesn't leak live sessions
    return hashlib.sha256(token.encode()).hexdigest()


class Auth:
    def __init__(self, store):
        self.store = store
        store.execute_script(SCHEMA)

    def login(self, login, password):
        """New session token, or None. Constant-ish time for unknown users."""
        rows = self.store.query("SELECT pw_hash, disabled FROM users WHERE login = ?", (login,))
        stored = rows[0]["pw_hash"] if rows else hash_password("x")
        if not check_password(password, stored) or not rows or rows[0]["disabled"]:
            return None
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        self.store.execute("DELETE FROM sessions WHERE expires < ?", (now,))
        self.store.execute("INSERT INTO sessions VALUES (?,?,?)",
                           (_token_hash(token), login, now + SESSION_DAYS * 86400))
        return token

    def user(self, token):
        """{'login', 'role'} for a valid session token, else None."""
        if not token:
            return None
        rows = self.store.query(
            "SELECT u.login, u.role FROM sessions s JOIN users u ON u.login = s.login "
            "WHERE s.token_hash = ? AND s.expires > ? AND u.disabled = 0",
            (_token_hash(token), int(time.time())))
        return rows[0] if rows else None

    def logout(self, token):
        if token:
            self.store.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))

    # --- admin (CLI) ---
    def set_password(self, login, pw, role=None):
        if self.store.query("SELECT 1 FROM users WHERE login = ?", (login,)):
            self.store.execute("UPDATE users SET pw_hash = ? WHERE login = ?", (hash_password(pw), login))
            self.store.execute("DELETE FROM sessions WHERE login = ?", (login,))
        else:
            self.store.execute("INSERT INTO users VALUES (?,?,?,0,?)",
                               (login, hash_password(pw), role or "viewer", int(time.time())))


def _prompt_password():
    pw = getpass.getpass("Пароль: ")
    if len(pw) < 10:
        sys.exit("Пароль має бути щонайменше 10 символів")
    if pw != getpass.getpass("Ще раз: "):
        sys.exit("Паролі не збігаються")
    return pw


def main(argv):
    from store import Store
    a = Auth(Store(max_gap_s=900))
    cmd, args = (argv[0] if argv else "list"), argv[1:]
    if cmd == "list":
        for u in a.store.query("SELECT login, role, disabled FROM users ORDER BY login"):
            print(f"{u['login']:<20} {u['role']:<7} {'disabled' if u['disabled'] else ''}")
    elif cmd == "add-user":
        role = args[args.index("--role") + 1] if "--role" in args else "viewer"
        if role not in ROLES:
            sys.exit(f"Роль має бути одна з {ROLES}")
        if a.store.query("SELECT 1 FROM users WHERE login = ?", (args[0],)):
            sys.exit("Такий користувач уже є (для зміни пароля: passwd)")
        a.set_password(args[0], _prompt_password(), role)
        print(f"Створено {args[0]} ({role})")
    elif cmd == "passwd":
        if not a.store.query("SELECT 1 FROM users WHERE login = ?", (args[0],)):
            sys.exit("Немає такого користувача")
        a.set_password(args[0], _prompt_password())
        print("Пароль змінено, сесії користувача скинуто")
    elif cmd == "set-role" and args[1:] and args[1] in ROLES:
        a.store.execute("UPDATE users SET role = ? WHERE login = ?", (args[1], args[0]))
    elif cmd in ("disable", "enable"):
        a.store.execute("UPDATE users SET disabled = ? WHERE login = ?", (int(cmd == "disable"), args[0]))
        if cmd == "disable":
            a.store.execute("DELETE FROM sessions WHERE login = ?", (args[0],))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
