"""Password-based encryption/decryption for cookies/ using Scrypt + Fernet."""

from __future__ import annotations

import base64
import io
import os
import tarfile
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

_MAGIC = b"SOSMED1\x00"
_SALT_LEN = 16


def _derive_fernet_key(password: str, salt: bytes) -> bytes:
    kdf = Scrypt(salt=salt, length=32, n=2**15, r=8, p=1)
    return base64.urlsafe_b64encode(kdf.derive(password.encode("utf-8")))


def _decrypt_payload(vault_path: Path, password: str) -> bytes:
    if not vault_path.is_file():
        raise FileNotFoundError(f"vault file not found: {vault_path}")
    raw = vault_path.read_bytes()
    header_len = len(_MAGIC) + _SALT_LEN
    if len(raw) <= header_len or not raw.startswith(_MAGIC):
        raise ValueError(f"invalid cookie vault format: {vault_path}")
    salt = raw[len(_MAGIC) : header_len]
    token = raw[header_len:]
    try:
        return Fernet(_derive_fernet_key(password, salt)).decrypt(token)
    except InvalidToken as exc:
        raise ValueError("wrong password or corrupted vault") from exc


def lock_cookies(cookie_dir: Path, vault_path: Path, password: str) -> int:
    """Pack cookie_dir/*.txt into an encrypted vault file using password."""
    if not cookie_dir.is_dir():
        raise FileNotFoundError(f"cookie directory not found: {cookie_dir}")
    files = sorted(p for p in cookie_dir.iterdir() if p.is_file() and not p.name.startswith("."))
    if not files:
        raise ValueError(f"no cookie files found in {cookie_dir}")

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path in files:
            tar.add(path, arcname=path.name)

    salt = os.urandom(_SALT_LEN)
    token = Fernet(_derive_fernet_key(password, salt)).encrypt(buf.getvalue())
    vault_path.parent.mkdir(parents=True, exist_ok=True)
    vault_path.write_bytes(_MAGIC + salt + token)
    return len(files)


def unlock_cookies_to_memory(vault_path: Path, password: str) -> dict[str, str]:
    """Decrypt vault_path purely in memory, returning {filename: text} without touching disk."""
    payload = _decrypt_payload(vault_path, password)
    result: dict[str, str] = {}
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tar:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            extracted = tar.extractfile(member)
            if extracted is not None:
                result[Path(member.name).name] = extracted.read().decode("utf-8", "replace")
    return result


def unlock_cookies(vault_path: Path, cookie_dir: Path, password: str) -> int:
    """Decrypt vault_path into cookie_dir on disk using password."""
    payload = _decrypt_payload(vault_path, password)
    cookie_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tar:
        members = [m for m in tar.getmembers() if m.isfile()]
        tar.extractall(path=cookie_dir, members=members, filter="data")
        return len(members)
