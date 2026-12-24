"""Turn verified identity claims into an ApproV account with the right roles."""

from __future__ import annotations

from approv.db import Tx

SYSTEM = 0  # a mapping or role that is not limited to one workflow


class Refused(ValueError):
    pass


def external_id(claims: dict) -> str:
    # Entra's "oid" is the same for a person in every app; "sub" is the standard fallback.
    return f"{claims['iss']}|{claims.get('oid') or claims['sub']}"


def mapped_roles(tx: Tx, values: list[str]) -> set[tuple[int, int]]:
    """(role_id, workflow id) pairs that the provider's role values grant.

    A value with an explicit mapping grants what the mapping says. One without
    grants the ApproV role of the same name, if there is one.
    """
    mappings = tx.read("SELECT value, role_id, wf_def_id FROM role_mappings")
    roles = {r["role_name"]: r["role_id"] for r in tx.read("SELECT role_id, role_name FROM roles")}
    granted: set[tuple[int, int]] = set()
    for value in values:
        explicit = {(m["role_id"], m["wf_def_id"]) for m in mappings if m["value"] == value}
        if explicit:
            granted |= explicit
        elif value in roles:
            granted.add((roles[value], SYSTEM))
    return granted


def sign_in(tx: Tx, claims: dict, values: list[str]) -> int:
    """Create or update the account for ``claims`` and return its user id.

    Accounts are matched only on the provider's identifier, never on a name or
    e-mail address, so nobody can take over a local account by sharing its name.
    """
    identity = external_id(claims)
    email = claims.get("email") or claims.get("preferred_username") or ""
    user = tx.read_one("SELECT user_id, is_active FROM users WHERE external_id = ?", (identity,))
    if user:
        if not user["is_active"]:
            raise Refused("This account is disabled")
        user_id = user["user_id"]
        tx.update("users", user_id, {"email": email})
    else:
        user_id = tx.insert("users", {
            "username": _free_username(tx, claims.get("preferred_username") or email or claims["sub"]),
            "email": email, "phone": "", "password_hash": "",
            "auth_source": "sso", "external_id": identity,
        })
    _sync_roles(tx, user_id, mapped_roles(tx, values))
    return user_id


def _free_username(tx: Tx, wanted: str) -> str:
    name, number = wanted, 1
    while tx.read_one("SELECT 1 FROM users WHERE username = ?", (name,)):
        number += 1
        name = f"{wanted} ({number})"
    return name


def _sync_roles(tx: Tx, user_id: int, granted: set[tuple[int, int]]) -> None:
    """Make the account's roles exactly what the provider says, adding and removing."""
    wanted = {role for role, workflow in granted if workflow == SYSTEM}
    held = {r["role_id"] for r in tx.read("SELECT role_id FROM user_roles WHERE user_id = ?", (user_id,))}
    for role_id in held - wanted:
        tx.delete("user_roles", [user_id, role_id])
    for role_id in wanted - held:
        tx.insert("user_roles", {"user_id": user_id, "role_id": role_id})
    set_scoped_roles(tx, user_id, {pair for pair in granted if pair[1] != SYSTEM})


def set_scoped_roles(tx: Tx, user_id: int, wanted: set[tuple[int, int]]) -> None:
    held = {
        (r["role_id"], r["wf_def_id"])
        for r in tx.read("SELECT role_id, wf_def_id FROM scoped_roles WHERE user_id = ?", (user_id,))
    }
    for role_id, wf_def_id in held - wanted:
        tx.delete("scoped_roles", [user_id, role_id, wf_def_id])
    for role_id, wf_def_id in wanted - held:
        tx.insert("scoped_roles", {"user_id": user_id, "role_id": role_id, "wf_def_id": wf_def_id})
