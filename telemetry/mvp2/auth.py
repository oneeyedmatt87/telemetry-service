import argparse
import fcntl
import hashlib
import json
import os
import secrets
from getpass import getpass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from itsdangerous import BadData, URLSafeTimedSerializer
from pydantic import BaseModel, TypeAdapter

Role = Literal["viewer", "operator", "admin"]
COOKIE = "telemetry_session"
SESSION_SECONDS = 8 * 3600
HASHER = PasswordHasher()


class Account(BaseModel):
    password_hash: str
    role: Role


ACCOUNTS = TypeAdapter(dict[str, Account])


class LocalAuth:
    def __init__(self):
        directory = Path(os.getenv("TELEMETRY_AUTH_DIR", "/auth"))
        self.accounts_path = directory / "accounts.json"
        self.key_path = directory / "session.key"
        self.dummy_hash = HASHER.hash(secrets.token_urlsafe())

    def accounts(self):
        if not self.accounts_path.exists():
            return {}
        return ACCOUNTS.validate_json(self.accounts_path.read_bytes())

    def authenticate(self, username: str, password: str) -> Account | None:
        account = self.accounts().get(username)
        try:
            HASHER.verify(account.password_hash if account else self.dummy_hash, password)
        except VerificationError:
            return None
        return account

    def serializer(self):
        return URLSafeTimedSerializer(self.key_path.read_text().strip(), salt="telemetry-session")

    @staticmethod
    def fingerprint(account: Account) -> str:
        return hashlib.sha256(account.password_hash.encode()).hexdigest()

    def issue(self, username: str, account: Account) -> str:
        return self.serializer().dumps([username, self.fingerprint(account)])

    def resolve(self, token: str):
        try:
            username, fingerprint = self.serializer().loads(token, max_age=SESSION_SECONDS)
        except (BadData, FileNotFoundError, ValueError):
            return None
        account = self.accounts().get(username)
        if account and secrets.compare_digest(fingerprint, self.fingerprint(account)):
            return {"username": username, "role": account.role}
        return None


def main():
    parser = argparse.ArgumentParser(description="Create or update a local telemetry account.")
    parser.add_argument("username")
    parser.add_argument("--role", choices=["viewer", "operator", "admin"], default="viewer")
    args = parser.parse_args()
    if not args.username.strip() or len(args.username) > 64:
        parser.error("Username must contain 1–64 characters.")
    password = getpass("Password: ")
    if not 12 <= len(password) <= 256 or password != getpass("Repeat password: "):
        parser.error("Passwords must match and contain 12–256 characters.")

    auth = LocalAuth()
    auth.key_path.parent.mkdir(parents=True, exist_ok=True)
    account = Account(password_hash=HASHER.hash(password), role=args.role)
    with auth.key_path.with_name("accounts.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not auth.key_path.exists():
            write_private_file(auth.key_path, secrets.token_urlsafe(48).encode())
        accounts = auth.accounts()
        accounts[args.username] = account
        write_private_file(auth.accounts_path, ACCOUNTS.dump_json(accounts, indent=2))
    print(f"Saved local account {json.dumps(args.username)}.")


def write_private_file(path: Path, content: bytes):
    with NamedTemporaryFile(dir=path.parent, delete=False) as draft:
        draft.write(content)
    Path(draft.name).replace(path)


if __name__ == "__main__":
    main()
