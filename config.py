from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass, field
from pathlib import Path


# 页面显示的版本号，须与发布标签一致，由 CI 校验。
APP_VERSION = "1.0.5"


def _path_from_env(name: str) -> Path | None:
    value = os.environ.get(name, "").strip()
    return Path(value).expanduser().resolve() if value else None


def _int_from_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc


def _bool_from_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw not in {"0", "false", "no", "off", "1", "true", "yes", "on"}:
        raise ValueError(f"{name} must be a boolean")
    return raw in {"1", "true", "yes", "on"}


def _csv_list_from_env(name: str) -> tuple[str, ...]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return ()
    parts = [item.strip() for chunk in raw.split(",") for item in chunk.split()]
    return tuple(dict.fromkeys(part for part in parts if part))


@dataclass
class AppConfig:
    base_dir: Path = field(default_factory=lambda: Path(__file__).resolve().parent)
    data_dir: Path | None = None
    db_path: Path | None = None
    session_secret: str = ""
    cookie_secure: bool = False
    trust_proxy: bool = True
    trusted_proxies: tuple[str, ...] = ()
    client_ip_header: str = "x-forwarded-for"
    primary_rate_limit: int = 6
    auth_rate_limit: int = 10
    rate_window_seconds: int = 60
    admin_username: str = "admin"
    admin_password: str = ""

    def __post_init__(self) -> None:
        if self.admin_password and (
            self.admin_password.strip() == "replace-with-a-long-random-password"
            or len(self.admin_password.strip()) < 8
        ):
            raise ValueError("请更换示例管理员密码并使用至少 8 位密码")
        if self.session_secret and len(self.session_secret.strip().encode()) < 32:
            raise ValueError("LUCKY_RANDOM_SESSION_SECRET 至少需要 32 字节")
        if min(self.primary_rate_limit, self.auth_rate_limit, self.rate_window_seconds) < 1:
            raise ValueError("限流次数和时间窗口必须为正整数")
        self.client_ip_header = self.client_ip_header.strip().lower()
        if self.client_ip_header not in {"x-forwarded-for", "x-real-ip", "cf-connecting-ip"}:
            raise ValueError("无效的 LUCKY_RANDOM_CLIENT_IP_HEADER")
        for entry in self.trusted_proxies:
            if ipaddress.ip_network(entry).prefixlen == 0:
                raise ValueError("禁止信任全部代理来源")
        self.base_dir = Path(self.base_dir).expanduser().resolve()
        self.data_dir = Path(self.data_dir or self.base_dir / "data").expanduser().resolve()
        self.db_path = Path(self.db_path or self.data_dir / "lucky-random.sqlite3").expanduser().resolve()

    @classmethod
    def from_env(cls) -> "AppConfig":
        base_dir = Path(__file__).resolve().parent
        data_dir = _path_from_env("LUCKY_RANDOM_DATA_DIR") or base_dir / "data"
        return cls(
            base_dir=base_dir,
            data_dir=data_dir,
            db_path=_path_from_env("LUCKY_RANDOM_DB_PATH"),
            session_secret=os.environ.get("LUCKY_RANDOM_SESSION_SECRET", ""),
            cookie_secure=_bool_from_env("LUCKY_RANDOM_COOKIE_SECURE", False),
            trust_proxy=_bool_from_env("LUCKY_RANDOM_TRUST_PROXY", True),
            trusted_proxies=_csv_list_from_env("LUCKY_RANDOM_TRUSTED_PROXIES"),
            client_ip_header=os.environ.get("LUCKY_RANDOM_CLIENT_IP_HEADER", "x-forwarded-for"),
            primary_rate_limit=_int_from_env("LUCKY_RANDOM_PRIMARY_RATE_LIMIT", 6),
            auth_rate_limit=_int_from_env("LUCKY_RANDOM_AUTH_RATE_LIMIT", 10),
            rate_window_seconds=_int_from_env("LUCKY_RANDOM_RATE_WINDOW_SECONDS", 60),
            admin_username=os.environ.get("LUCKY_RANDOM_ADMIN_USERNAME", "admin").strip() or "admin",
            admin_password=os.environ.get("LUCKY_RANDOM_ADMIN_PASSWORD", ""),
        )
