from __future__ import annotations

from typing import Literal, NotRequired, TypedDict

from .constants import JsonDict

# Contracts from config.schema.json; lang.jsonc has no schema.


class ProfileUser(TypedDict):
    id: str


class ProfileVNext(TypedDict):
    users: list[ProfileUser]
    address: str


class ProfileSettings(TypedDict):
    vnext: list[ProfileVNext]


class ProfileTLS(TypedDict):
    serverName: str
    fingerprint: str


class ProfileReality(TypedDict):
    fingerprint: str


class ProfileHost(TypedDict):
    host: NotRequired[str]


class ProfileGRPC(TypedDict):
    authority: str


class ProfileWS(ProfileHost):
    headers: NotRequired[dict[str, str]]


class ProfileStream(TypedDict, total=False):
    tlsSettings: ProfileTLS
    realitySettings: ProfileReality
    xhttpSettings: ProfileHost
    grpcSettings: ProfileGRPC
    wsSettings: ProfileWS
    httpupgradeSettings: ProfileHost


class ProfileOutbound(TypedDict):
    settings: ProfileSettings
    streamSettings: ProfileStream


class ProfileTemplate(TypedDict):
    remarks: str
    outbounds: list[ProfileOutbound]
    meta: NotRequired[dict[str, str]]
    dns: NotRequired[JsonDict]
    routing: NotRequired[JsonDict]
    inbounds: NotRequired[list[JsonDict]]


class BotConfig(TypedDict):
    token: str
    whitelist: list[int]


class PublicBotConfig(TypedDict):
    token: str


class RedisConfig(TypedDict):
    url: str
    socket_timeout: NotRequired[float]


class PanelConfig(TypedDict):
    name: str
    address: str
    port: str | int
    uri: str
    token: str
    https: bool
    whitelist: bool
    inbounds_list: list[int]
    mode: Literal["whitelist", "blacklist"]
    inject_headers: NotRequired[dict[str, str]]


class ProfileConfig(TypedDict):
    flag: str
    name: list[str]
    json: ProfileOutbound
    description: list[str]
    whitelist: bool
    xhttpExtra: JsonDict
    masterLink: str
    node: str
    shortProfileDescription: list[str]


class DiscordSection(TypedDict):
    token: str
    whitelist: list[int]


class SupportTextConfig(TypedDict, total=False):
    discord: list[str]
    telegram: list[str]


AppConfig = TypedDict(
    "AppConfig",
    {
        "uri": str,
        "anti_sharing": NotRequired[JsonDict],
        "api_token": str,
        "provider_id": str,
        "subscription_token_limit": NotRequired[int],
        "subscription_ip_limit": NotRequired[int],
        "salt": str,
        "domain": str,
        "ping_check_url": str,
        "sub_name": str,
        "api_admin_ui_auth": list[str],
        "fingerprints": list[str],
        "bypass_packages": list[str],
        "panel_alert_cooldown": int,
        "nodes": dict[str, str],
        "json_template": ProfileTemplate,
        "3xui": dict[str, PanelConfig],
        "profiles": dict[str, ProfileConfig],
        "redis": RedisConfig,
        "bot": NotRequired[BotConfig],
        "publicbot": NotRequired[PublicBotConfig],
        "discord": NotRequired[DiscordSection],
        "support_text": NotRequired[SupportTextConfig],
        "api_uri": NotRequired[str],
        "db_connections": NotRequired[int],
        "fallback_domain": NotRequired[str],
        "$schema": NotRequired[str],
        "funny_strings": NotRequired[list[str]],
    },
)


class LangConfig(TypedDict):
    description: dict[str, dict[str, str]]
    chart: dict[str, dict[str, str]]
    publicbot: dict[str, dict[str, str]]
    web: JsonDict
    discord: NotRequired[DiscordLangConfig]


class DiscordLangConfig(TypedDict):
    public: dict[str, dict[str, str]]
    chart: dict[str, dict[str, str]]
