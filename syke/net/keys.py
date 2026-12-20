"""Owner/device Nostr identity keys (stored under ~/.syke/network/keys/) and network config."""

from __future__ import annotations

import base64
import json
import os
import secrets
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from nostr_sdk import EventBuilder, Keys, Kind, Tag

DEFAULT_RELAY_URL = "https://relay.mysyke.com"
DEFAULT_VIEWER_URL = "https://view.mysyke.com"
DEFAULT_PUBLIC_URL = "https://p.mysyke.com"
SELF_HOST_RELAY_GUIDE_URL = "https://github.com/saxenauts/syke/tree/main/deploy/relay"
MAX_HTTP_AUTH_TTL_S = 300


@dataclass(frozen=True)
class NetworkConfig:
    relay_url: str = DEFAULT_RELAY_URL
    viewer_url: str = DEFAULT_VIEWER_URL
    public_url: str = DEFAULT_PUBLIC_URL
    backup_relays: tuple[str, ...] = ()
    lan_peers: tuple[str, ...] = ()

    @property
    def ws_relays(self) -> list[str]:
        urls = [self.relay_url, *self.backup_relays]
        out: list[str] = []
        for raw in urls:
            u = raw.strip().rstrip("/")
            if not u:
                continue
            if u.startswith("https://"):
                ws = "wss://" + u[len("https://") :]
            elif u.startswith("http://"):
                ws = "ws://" + u[len("http://") :]
            else:
                ws = u
            if ws not in out:
                out.append(ws)
        return out


@dataclass(frozen=True)
class SykeIdentity:
    pubkey_hex: str
    npub: str
    keys: Keys
    key_path: Path


def _keys_dir(*, home: Path | None = None) -> Path:
    base = (home or Path.home()).expanduser().resolve()
    d = base / ".syke" / "network" / "keys"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    if sys.platform != "win32":
        os.chmod(d, 0o700)
    return d


def _config_path(*, home: Path | None = None) -> Path:
    base = (home or Path.home()).expanduser().resolve()
    return base / ".syke" / "network" / "config.json"


def _atomic_write_text(path: Path, text: str, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        tmp.write_text(text, encoding="utf-8")
        if sys.platform != "win32":
            os.chmod(tmp, mode)
        tmp.replace(path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def load_network_config(*, home: Path | None = None) -> NetworkConfig:
    relay = os.getenv("SYKE_RELAY_URL", "").strip()
    viewer = os.getenv("SYKE_VIEWER_URL", "").strip()
    public = os.getenv("SYKE_PUBLIC_URL", "").strip()

    file_data: dict[str, object] = {}
    path = _config_path(home=home)
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                file_data = loaded
        except (OSError, json.JSONDecodeError):
            pass

    def _str_opt(key: str, default: str) -> str:
        val = file_data.get(key)
        return val.strip() if isinstance(val, str) and val.strip() else default

    def _tuple_opt(key: str) -> tuple[str, ...]:
        val = file_data.get(key)
        if isinstance(val, list):
            return tuple(str(x).strip() for x in val if isinstance(x, str) and str(x).strip())
        return ()

    return NetworkConfig(
        relay_url=(relay or _str_opt("relay_url", DEFAULT_RELAY_URL)).rstrip("/"),
        viewer_url=(viewer or _str_opt("viewer_url", DEFAULT_VIEWER_URL)).rstrip("/"),
        public_url=(public or _str_opt("public_url", DEFAULT_PUBLIC_URL)).rstrip("/"),
        backup_relays=_tuple_opt("backup_relays"),
        lan_peers=_tuple_opt("lan_peers"),
    )


def is_relay_configured(home: Path | None = None) -> bool:
    """True once this machine chose a relay or already belongs to a paired mesh.

    A fresh install only has the built-in default relay, which accepts its owner's devices and
    nobody else, so callers use this to stay local instead of failing against it.
    """
    if os.getenv("SYKE_RELAY_URL", "").strip():
        return True
    path = _config_path(home=home)
    if (path.parent / "devices.json").is_file():
        return True
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    relay = loaded.get("relay_url") if isinstance(loaded, dict) else None
    return isinstance(relay, str) and bool(relay.strip())


def default_public_url_for(relay_url: str) -> str:
    relay = relay_url.strip().rstrip("/")
    return DEFAULT_PUBLIC_URL if relay == DEFAULT_RELAY_URL else f"{relay}/public"


def public_url_after_relay_switch(*, old_relay: str, new_relay: str, current_public: str) -> str:
    """Move an auto-derived public URL along with the relay; keep a custom one."""
    current = current_public.strip().rstrip("/")
    if current in {DEFAULT_PUBLIC_URL, default_public_url_for(old_relay)}:
        return default_public_url_for(new_relay)
    return current


def save_network_config(cfg: NetworkConfig, *, home: Path | None = None) -> Path:
    path = _config_path(home=home)
    payload = (
        json.dumps(
            {
                "relay_url": cfg.relay_url.rstrip("/"),
                "viewer_url": cfg.viewer_url.rstrip("/"),
                "public_url": cfg.public_url.rstrip("/"),
                "backup_relays": list(cfg.backup_relays),
                "lan_peers": list(cfg.lan_peers),
            },
            indent=2,
        )
        + "\n"
    )
    _atomic_write_text(path, payload, mode=0o600)
    return path


def has_owner_identity(*, home: Path | None = None) -> bool:
    return (_keys_dir(home=home) / "owner.nsec").is_file()


def archive_orphan_owner_key(*, home: Path | None = None) -> Path | None:
    """Move an existing unused local owner.nsec aside when joining as a non-admin peer."""
    kdir = _keys_dir(home=home)
    owner_path = kdir / "owner.nsec"
    if not owner_path.is_file():
        return None
    archived = kdir / f"owner.nsec.orphan.{int(time.time())}"
    owner_path.replace(archived)
    if sys.platform != "win32":
        os.chmod(archived, 0o600)
    return archived


def install_coadmin_owner_key(
    owner_secret_hex: str,
    *,
    expected_owner_pubkey_hex: str,
    home: Path | None = None,
) -> SykeIdentity:
    """Install a SAS-verified co-admin owner key on a trusted peer Mac (never browsers/iPads)."""
    keys = Keys.parse(owner_secret_hex.strip())
    derived_pub = keys.public_key().to_hex()
    if derived_pub.lower() != expected_owner_pubkey_hex.lower():
        raise ValueError("Co-admin owner key does not match expected owner pubkey")
    kdir = _keys_dir(home=home)
    key_path = kdir / "owner.nsec"
    if key_path.is_file():
        try:
            existing = Keys.parse(key_path.read_text(encoding="utf-8").strip())
            if existing.public_key().to_hex().lower() != derived_pub.lower():
                archive_orphan_owner_key(home=home)
        except Exception:
            archive_orphan_owner_key(home=home)
    _atomic_write_text(key_path, keys.secret_key().to_hex() + "\n", mode=0o600)
    return SykeIdentity(
        pubkey_hex=derived_pub,
        npub=keys.public_key().to_bech32(),
        keys=keys,
        key_path=key_path,
    )


def load_owner_identity_if_present(*, home: Path | None = None) -> SykeIdentity | None:
    """Load owner.nsec if present, without creating a new orphan owner key."""
    key_path = _keys_dir(home=home) / "owner.nsec"
    if not key_path.is_file():
        return None
    raw = key_path.read_text(encoding="utf-8").strip()
    keys = Keys.parse(raw)
    if sys.platform != "win32":
        os.chmod(key_path, 0o600)
    return SykeIdentity(
        pubkey_hex=keys.public_key().to_hex(),
        npub=keys.public_key().to_bech32(),
        keys=keys,
        key_path=key_path,
    )


def load_or_create_owner_identity(*, home: Path | None = None) -> SykeIdentity:
    """Load or generate the local owner Nostr identity in 0700 ~/.syke/network/keys/owner.nsec."""
    kdir = _keys_dir(home=home)
    key_path = kdir / "owner.nsec"

    if key_path.is_file():
        raw = key_path.read_text(encoding="utf-8").strip()
        keys = Keys.parse(raw)
    else:
        keys = Keys.generate()
        secret_hex = keys.secret_key().to_hex()
        _atomic_write_text(key_path, secret_hex + "\n", mode=0o600)

    if sys.platform != "win32":
        os.chmod(key_path, 0o600)

    return SykeIdentity(
        pubkey_hex=keys.public_key().to_hex(),
        npub=keys.public_key().to_bech32(),
        keys=keys,
        key_path=key_path,
    )


def load_active_upload_identity(*, home: Path | None = None) -> SykeIdentity:
    """Return the key enrolled with the relay on this machine.

    - Co-admin / owner Mac with matching owner.nsec: uses `device.nsec` or `owner.nsec`.
    - Paired non-admin joiner: uses enrolled `device.nsec` even if an orphan `owner.nsec` exists.
    - Fresh single machine: creates and uses `owner.nsec`.
    """
    kdir = _keys_dir(home=home)
    owner_path = kdir / "owner.nsec"
    device_path = kdir / "device.nsec"
    devices_path = (
        (home or Path.home()).expanduser().resolve() / ".syke" / "network" / "devices.json"
    )
    is_paired_non_owner = False
    if devices_path.is_file():
        try:
            dev_state = json.loads(devices_path.read_text(encoding="utf-8"))
            if (
                isinstance(dev_state, dict)
                and dev_state.get("is_owner_host") is False
                and dev_state.get("this_device")
            ):
                is_paired_non_owner = True
        except (OSError, json.JSONDecodeError):
            pass
    if device_path.is_file() and (is_paired_non_owner or not owner_path.is_file()):
        raw = device_path.read_text(encoding="utf-8").strip()
        keys = Keys.parse(raw)
        if sys.platform != "win32":
            os.chmod(device_path, 0o600)
        return SykeIdentity(
            pubkey_hex=keys.public_key().to_hex(),
            npub=keys.public_key().to_bech32(),
            keys=keys,
            key_path=device_path,
        )
    return load_or_create_owner_identity(home=home)


def sign_nostr_http_auth(
    identity: SykeIdentity,
    *,
    action: str,
    sha256_hex: str | None = None,
    slug: str | None = None,
    ttl_seconds: int = MAX_HTTP_AUTH_TTL_S,
) -> str:
    """Sign a short-lived (<= 5 min) Blossom/Syke kind:24242 Nostr HTTP Authorization header."""
    bounded_ttl = max(60, min(MAX_HTTP_AUTH_TTL_S, int(ttl_seconds)))
    exp = str(int(time.time()) + bounded_ttl)
    tags: list[Tag] = [Tag.parse(["t", action]), Tag.parse(["expiration", exp])]
    if sha256_hex:
        tags.append(Tag.parse(["x", sha256_hex.lower()]))
    if slug:
        tags.append(Tag.parse(["slug", slug]))

    evt = EventBuilder(Kind(24242), f"Syke {action}").tags(tags).finalize(identity.keys)
    encoded = base64.b64encode(evt.as_json().encode("utf-8")).decode("ascii")
    return f"Nostr {encoded}"


def probe_relay_write_access(
    relay_url: str,
    identity: SykeIdentity,
    *,
    timeout_s: float = 8.0,
) -> tuple[str, str]:
    """Ask the relay whether it would accept a write signed by ``identity``, without writing.

    Uses Blossom's ``HEAD /upload`` check. Returns ``(status, detail)`` where status is
    ``authorized``, ``restricted``, ``unknown`` (the relay does not offer the check), or
    ``unreachable``.
    """
    import httpx

    auth = sign_nostr_http_auth(identity, action="upload")
    try:
        with httpx.Client(timeout=timeout_s) as client:
            resp = client.head(
                f"{relay_url.rstrip('/')}/upload",
                headers={"Authorization": auth, "X-Content-Length": "0"},
            )
    except httpx.HTTPError as exc:
        return "unreachable", str(exc) or type(exc).__name__
    reason = resp.headers.get("X-Reason", "").strip()
    if 200 <= resp.status_code < 300:
        return "authorized", reason
    if resp.status_code in {401, 403}:
        return "restricted", reason or f"HTTP {resp.status_code}"
    return "unknown", reason or f"HTTP {resp.status_code}"
