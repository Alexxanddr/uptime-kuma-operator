"""Configuration parsing without remote side effects."""

import ipaddress
import json
import os
import math
from dataclasses import dataclass, field
from urllib.parse import urlsplit

PREFIX = os.getenv("KUMA_ANNOTATION_PREFIX", "uptime-kuma.io")


class InvalidConfig(ValueError):
    """Desired configuration is invalid; never treat it as disabled."""


@dataclass(frozen=True)
class StatusPageSettings:
    slug: str
    id: int
    groups: dict[int, int]
    monitors: frozenset[int] = frozenset()

    @classmethod
    def from_env(cls):
        keys = ("KUMA_STATUS_PAGE_SLUG", "KUMA_STATUS_PAGE_ID", "KUMA_STATUS_PAGE_GROUPS")
        values = [os.getenv(key, "") for key in keys]
        if not any(values):
            if os.getenv("KUMA_STATUS_PAGE_MONITORS"):
                raise InvalidConfig("Status page monitor allowlist requires page configuration")
            return None
        try:
            slug, page_id, raw = values
            groups = json.loads(raw)
            if (
                not slug
                or not all(c.isalnum() or c == "-" for c in slug)
                or slug != slug.lower()
                or int(page_id) <= 0
                or not isinstance(groups, dict)
                or not groups
                or any(not k.isdecimal() or type(v) is not int or v <= 0 for k, v in groups.items())
            ):
                raise ValueError
            groups = {int(k): v for k, v in groups.items()}
            if len(groups) != len(json.loads(raw)) or len(set(groups.values())) != len(groups):
                raise ValueError
            monitor_ids = json.loads(os.getenv("KUMA_STATUS_PAGE_MONITORS", "[]"))
            if not isinstance(monitor_ids, list) or any(type(v) is not int or v <= 0 for v in monitor_ids):
                raise ValueError
            return cls(slug, int(page_id), groups, frozenset(monitor_ids))
        except (ValueError, TypeError, AttributeError):
            raise InvalidConfig(
                "Status page requires a slug, positive ID and unique group ID mapping"
            ) from None


@dataclass(frozen=True)
class Settings:
    url: str
    username: str | None = None
    password: str | None = field(default=None, repr=False)
    timeout: float = 10
    status_page: StatusPageSettings | None = None

    @classmethod
    def from_env(cls):
        url = os.getenv("KUMA_URL")
        if not url:
            raise InvalidConfig("KUMA_URL is required")
        if urlsplit(url).scheme not in ("http", "https"):
            raise InvalidConfig("KUMA_URL requires http or https")
        username = os.getenv("KUMA_USER") or None
        password = os.getenv("KUMA_PASS") or None
        if (username is None) != (password is None):
            raise InvalidConfig("Set both KUMA_USER and KUMA_PASS or omit both for Kuma auto-login")
        try:
            timeout = float(os.getenv("KUMA_TIMEOUT", "10"))
            if not 0 < timeout <= 300:
                raise ValueError
        except ValueError:
            raise InvalidConfig("KUMA_TIMEOUT must be in (0, 300]") from None
        return cls(url, username, password, timeout=timeout, status_page=StatusPageSettings.from_env())


def resync_interval():
    try:
        value = float(os.getenv("KUMA_RESYNC_INTERVAL", "300"))
        if not math.isfinite(value) or not 1 <= value <= 86400:
            raise ValueError
        return value
    except ValueError:
        raise InvalidConfig("KUMA_RESYNC_INTERVAL must be in [1, 86400]") from None


def effective_annotations(body):
    template = body.get("spec", {}).get("template", {}).get("metadata", {})
    return {**template.get("annotations", {}), **body.get("metadata", {}).get("annotations", {})}


def status_codes(value):
    if value is None:
        return ["200-299"]
    try:
        tokens = json.loads(value) if value.strip().startswith("[") else value.split(",")
        if not isinstance(tokens, list) or not tokens:
            raise ValueError
        result = []
        for item in tokens:
            token = str(item).strip().strip("'\"")
            parts = token.split("-")
            if len(parts) not in (1, 2):
                raise ValueError
            start, end = int(parts[0]), int(parts[-1])
            if not 100 <= start <= end <= 999:
                raise ValueError
            # Exact ranges, never round to a wider hundred.
            codes = (
                [token]
                if len(parts) == 1 or (start % 100 == 0 and end == start + 99)
                else [str(c) for c in range(start, end + 1)]
            )
            result.extend(c for c in codes if c not in result)
        return result
    except (ValueError, TypeError, AttributeError):
        raise InvalidConfig("Invalid accepted HTTP status codes") from None


def parse(body):
    annotations = effective_annotations(body)

    def get(key, default=None):
        return annotations.get(f"{PREFIX}/{key}", default)

    enabled = get("enabled", "false").strip().lower()
    if enabled not in ("true", "false"):
        raise InvalidConfig("enabled must be true or false")
    if enabled == "false":
        return None
    publish = get("status-page")
    publish = publish.strip().lower() if publish is not None else None
    if publish not in (None, "true", "false"):
        raise InvalidConfig("status-page must be true or false")
    kind = get("type", "http").strip().lower()
    kind = {"port": "tcp", "tcp-port": "tcp", "tcpport": "tcp", "icmp": "ping"}.get(kind, kind)
    if kind not in ("http", "tcp", "ping", "dns"):
        raise InvalidConfig("type must be http, tcp/port, ping or dns")

    def number(key, default, minimum, maximum):
        try:
            value = int(get(key, str(default)))
            if not minimum <= value <= maximum:
                raise ValueError
            return value
        except ValueError:
            raise InvalidConfig(f"{key} must be in [{minimum}, {maximum}]") from None

    meta = body["metadata"]
    config = dict(
        name=get("name", "").strip() or f"k8s-{meta['namespace']}-{meta['name']}",
        type={"tcp": "port"}.get(kind, kind),
        interval=number("interval", 60, 20, 86400),
        maxretries=number("retries", 3, 0, 1000),
        notifications=[n.strip() for n in get("notifications", "").split(",") if n.strip()],
        group=get("group", "").strip(),
        publish=None if publish is None else publish == "true",
    )
    default_host = f"{meta['name']}.{meta['namespace']}.svc.cluster.local"
    url = get("url", "").strip()
    if kind == "http":
        if not url:
            target = get("hostname") or get("host") or default_host
            url = target if "://" in target else f"http://{target}"
        try:
            parsed = urlsplit(url)
            # Accessing port also validates numeric/range syntax.
            parsed.port
        except ValueError:
            raise InvalidConfig("Invalid HTTP URL") from None
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise InvalidConfig("HTTP monitor requires an http(s) URL")
        raw = next(
            (
                get(key)
                for key in ("status-codes", "accepted-statuscodes", "accepted-status-codes", "statuscodes")
                if get(key) is not None
            ),
            None,
        )
        config.update(url=url, accepted_statuscodes=status_codes(raw))
    else:
        target = (get("hostname") or get("host") or url or default_host).strip()
        legacy_port = None
        try:
            # A bare IPv6 address is a hostname, not a host:port pair.
            host = str(ipaddress.ip_address(target))
        except ValueError:
            try:
                parsed = urlsplit(target if "://" in target else f"//{target}")
                host, legacy_port = parsed.hostname, parsed.port
            except ValueError:
                raise InvalidConfig("Invalid hostname/port target") from None
        if not host or any(c.isspace() for c in host) or "/" in host:
            raise InvalidConfig("Non-HTTP monitor requires a hostname")
        config["hostname"] = host
        if kind == "tcp":
            config["port"] = number("port", annotations.get("port") or legacy_port or 80, 1, 65535)
        elif kind == "dns":
            config["port"] = number("port", 53, 1, 65535)
            resolver = (get("dns-server") or get("dns-resolve-server") or "1.1.1.1").strip()
            if not resolver or any(c.isspace() for c in resolver):
                raise InvalidConfig("Invalid DNS resolver")
            config.update(dns_resolve_server=resolver, dns_resolve_type="A")
    return config
