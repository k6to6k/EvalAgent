"""服务端认证与授权。只保存令牌摘要，不接收调用者声明的身份。"""

import hashlib
import re
from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class Actor:
    id: str
    name: str
    role: str

    def allows(self, action: str) -> bool:
        return (
            action == "read"
            or self.role == "admin"
            or self.role == action
            or (action == "reviewer" and self.role == "security_reviewer")
        )

    def public(self) -> dict[str, str]:
        return asdict(self)


class Accounts:
    def __init__(self, records: list[dict[str, Any]]) -> None:
        self.users: dict[str, Actor] = {}
        ids = set()
        for record in records:
            digest = record["sha256"]
            actor = Actor(record["id"], record["name"], record["role"])
            if (
                not re.fullmatch("[0-9a-f]{64}", digest)
                or digest in self.users
                or actor.id in ids
                or actor.role
                not in {"viewer", "operator", "reviewer", "security_reviewer", "admin"}
                or not all(
                    isinstance(v, str) and v.strip() and v == v.strip()
                    for v in (actor.id, actor.name)
                )
            ):
                raise ValueError("账号、角色或令牌摘要配置错误")
            self.users[digest] = actor
            ids.add(actor.id)
        if not self.users:
            raise ValueError("须配置服务端账户")

    def identify(self, header: str) -> Actor | None:
        kind, _, token = header.partition(" ")
        if kind.lower() != "bearer" or len(token) < 32 or any(c.isspace() for c in token):
            return None
        return self.users.get(hashlib.sha256(token.encode()).hexdigest())
