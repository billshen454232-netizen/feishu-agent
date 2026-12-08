"""Windows AD (LDAPS) authentication, user/group resolution, and signed session cookies for Team KB."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import socket
import ssl
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger("team-kb")

COOKIE_NAME = "kb_session"
SESSION_TTL_SECONDS = 30 * 86400
CLEAN_NAME = re.compile(r"^[0-9A-Za-z_·一-龥]{1,20}$")
USERNAME_CHARS = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

DEFAULT_DEPARTMENT_MAP = {
    "系统": "系统组",
    "赛季": "赛季组",
    "战斗": "战斗组",
    "SDK": "SDK组",
    "sdk": "SDK组",
    "国服": "国服",
}


class AuthError(ValueError):
    """Authentication failure or invalid credentials."""


def _escape_ldap_filter(value: str) -> str:
    out = []
    for ch in value:
        if ch == "\\":
            out.append(r"\5c")
        elif ch == "*":
            out.append(r"\2a")
        elif ch == "(":
            out.append(r"\28")
        elif ch == ")":
            out.append(r"\29")
        elif ch == "\x00":
            out.append(r"\00")
        else:
            out.append(ch)
    return "".join(out)


def _ber_len(n: int) -> bytes:
    if n < 0x80:
        return bytes([n])
    chunks = []
    while n > 0:
        chunks.append(n & 0xFF)
        n >>= 8
    chunks.reverse()
    return bytes([0x80 | len(chunks), *chunks])


def _tlv(tag: int, val: bytes) -> bytes:
    return bytes([tag]) + _ber_len(len(val)) + val


def _ber_int(value: int) -> bytes:
    if value == 0:
        return _tlv(0x02, b"\x00")
    out = []
    v = value
    while v > 0:
        out.append(v & 0xFF)
        v >>= 8
    out.reverse()
    if out[0] & 0x80:
        out.insert(0, 0x00)
    return _tlv(0x02, bytes(out))


def _ber_enum(value: int) -> bytes:
    return _tlv(0x0A, bytes([value & 0xFF]))


def _ber_str(text: str) -> bytes:
    return _tlv(0x04, text.encode("utf-8"))


def _read_exact(sock: Any, n: int) -> bytes:
    chunks: List[bytes] = []
    rem = n
    while rem > 0:
        data = sock.recv(rem)
        if not data:
            raise AuthError("域控连接意外断开")
        chunks.append(data)
        rem -= len(data)
    return b"".join(chunks)


def _read_ber_packet(sock: Any) -> Tuple[int, bytes]:
    first = _read_exact(sock, 2)
    tag = first[0]
    length_byte = first[1]
    if length_byte < 0x80:
        length = length_byte
    else:
        num_bytes = length_byte & 0x7F
        if num_bytes == 0 or num_bytes > 4:
            raise AuthError("域控响应格式异常")
        length = int.from_bytes(_read_exact(sock, num_bytes), "big")
    if length > 2 * 1024 * 1024:
        raise AuthError("域控响应过大")
    return tag, _read_exact(sock, length)


def _decode_tlv(buf: bytes, offset: int = 0) -> Tuple[int, bytes, int]:
    if offset + 2 > len(buf):
        raise ValueError("truncated BER")
    tag = buf[offset]
    length_byte = buf[offset + 1]
    idx = offset + 2
    if length_byte < 0x80:
        length = length_byte
    else:
        num = length_byte & 0x7F
        if idx + num > len(buf):
            raise ValueError("truncated BER length")
        length = int.from_bytes(buf[idx:idx + num], "big")
        idx += num
    if idx + length > len(buf):
        raise ValueError("truncated BER value")
    return tag, buf[idx:idx + length], idx + length


def _decode_all(buf: bytes) -> List[Tuple[int, bytes]]:
    items: List[Tuple[int, bytes]] = []
    offset = 0
    while offset < len(buf):
        tag, val, offset = _decode_tlv(buf, offset)
        items.append((tag, val))
    return items


def _ldap_message(msg_id: int, op_tag: int, op_body: bytes) -> bytes:
    return _tlv(0x30, _ber_int(msg_id) + _tlv(op_tag, op_body))


def _encode_eq_filter(attr: str, val: str) -> bytes:
    # Context-specific constructed [3] equalityMatch: AttributeValueAssertion
    return _tlv(0xA3, _ber_str(attr) + _ber_str(val))


def _parse_bind_result(payload: bytes) -> Tuple[int, str]:
    items = _decode_all(payload)
    if not items or items[0][0] != 0x0A:
        raise AuthError("域控认证响应无法解析")
    code = int.from_bytes(items[0][1], "big")
    diag = items[2][1].decode("utf-8", errors="replace") if len(items) > 2 else ""
    return code, diag


def _parse_search_entry(payload: bytes) -> Dict[str, List[str]]:
    items = _decode_all(payload)
    if len(items) < 2 or items[1][0] != 0x30:
        return {}
    attrs: Dict[str, List[str]] = {}
    for attr_tag, attr_val in _decode_all(items[1][1]):
        if attr_tag != 0x30:
            continue
        parts = _decode_all(attr_val)
        if len(parts) < 2 or parts[0][0] != 0x04 or parts[1][0] != 0x31:
            continue
        name = parts[0][1].decode("utf-8", errors="replace")
        values = [v.decode("utf-8", errors="replace") for t, v in _decode_all(parts[1][1]) if t == 0x04]
        attrs[name] = values
    return attrs


def ldap_authenticate_and_lookup(
    *,
    hosts: Sequence[str],
    port: int = 636,
    use_tls: bool = True,
    verify_tls: bool = False,
    domain: str = "bilibili.local",
    netbios: str = "BILIBILI",
    base_dn: str = "DC=bilibili,DC=local",
    username: str,
    password: str,
    timeout: float = 5.0,
) -> Dict[str, str]:
    """Verify domain username + password via LDAPS Simple Bind and query displayName / department."""
    sam = normalize_username(username)
    if not password:
        raise AuthError("请输入域账号密码")
    bind_candidates = [f"{sam}@{domain}"] if domain else []
    if netbios:
        bind_candidates.append(f"{netbios}\\{sam}")
    if not bind_candidates:
        bind_candidates.append(sam)

    last_conn_err: Optional[Exception] = None
    for host in hosts:
        host = str(host or "").strip()
        if not host:
            continue
        try:
            raw_sock = socket.create_connection((host, port), timeout=timeout)
            try:
                if use_tls:
                    ctx = ssl.create_default_context()
                    if not verify_tls:
                        ctx.check_hostname = False
                        ctx.verify_mode = ssl.CERT_NONE
                    conn: Any = ctx.wrap_socket(raw_sock, server_hostname=host)
                else:
                    conn = raw_sock
                with conn:
                    conn.settimeout(timeout)
                    msg_id = 1
                    bound = False
                    for principal in bind_candidates:
                        bind_body = _ber_int(3) + _ber_str(principal) + _tlv(0x80, password.encode("utf-8"))
                        conn.sendall(_ldap_message(msg_id, 0x60, bind_body))
                        while True:
                            tag, body = _read_ber_packet(conn)
                            if tag != 0x30:
                                continue
                            children = _decode_all(body)
                            if len(children) >= 2 and children[1][0] == 0x61:
                                code, _diag = _parse_bind_result(children[1][1])
                                bound = (code == 0)
                                break
                        msg_id += 1
                        if bound:
                            break
                    if not bound:
                        raise AuthError("域账号或密码错误")

                    # Query user profile attributes while authenticated
                    attrs_req = b"".join(
                        _ber_str(a) for a in ("displayName", "cn", "department", "title", "mail", "sAMAccountName")
                    )
                    search_body = (
                        _ber_str(base_dn)
                        + _ber_enum(2)  # wholeSubtree
                        + _ber_enum(0)  # neverDerefAliases
                        + _ber_int(5)   # sizeLimit
                        + _ber_int(5)   # timeLimit
                        + _tlv(0x01, b"\x00")  # typesOnly False
                        + _encode_eq_filter("sAMAccountName", sam)
                        + _tlv(0x30, attrs_req)
                    )
                    conn.sendall(_ldap_message(msg_id, 0x63, search_body))
                    profile: Dict[str, List[str]] = {}
                    while True:
                        tag, body = _read_ber_packet(conn)
                        if tag != 0x30:
                            continue
                        children = _decode_all(body)
                        if len(children) < 2:
                            continue
                        op_tag, op_val = children[1]
                        if op_tag == 0x64 and not profile:
                            profile = _parse_search_entry(op_val)
                        elif op_tag == 0x65:
                            break
                    try:
                        conn.sendall(_ldap_message(msg_id + 1, 0x42, b""))  # unbind
                    except OSError:
                        pass
                    return {
                        "username": sam,
                        "display_name": (profile.get("displayName") or [""])[0],
                        "cn": (profile.get("cn") or [""])[0],
                        "department": (profile.get("department") or [""])[0],
                        "title": (profile.get("title") or [""])[0],
                        "mail": (profile.get("mail") or [""])[0],
                    }
            finally:
                try:
                    raw_sock.close()
                except OSError:
                    pass
        except AuthError:
            raise
        except (OSError, ssl.SSLError, ValueError) as exc:
            last_conn_err = exc
            logger.warning("AD auth connection to %s:%s failed: %s", host, port, exc)
            continue
    raise AuthError(f"无法连接公司域控验证登录（{last_conn_err or '无可用域控'}）")


def normalize_username(raw: str) -> str:
    text = str(raw or "").strip()
    if "\\" in text:
        text = text.split("\\", 1)[1]
    if "@" in text:
        text = text.split("@", 1)[0]
    text = text.strip().lower()
    if not USERNAME_CHARS.fullmatch(text):
        raise AuthError("域账号格式不正确（请填写如 b_shentao 或邮箱前缀）")
    return text


def clean_display_name(raw_name: str, fallback: str) -> str:
    text = str(raw_name or "").strip()
    # Strip trailing parenthetical English/account suffix like "沈涛(b_shentao)" or "沈涛（b_shentao）"
    text = re.sub(r"[（(][^()（）]{1,40}[)）]\s*$", "", text).strip()
    text = re.sub(r"\s+", "", text)
    if CLEAN_NAME.fullmatch(text):
        return text
    safe = re.sub(r"[^0-9A-Za-z_·一-龥]", "", text or fallback)[:20]
    return safe or fallback[:20]


class AuthManager:
    """Authenticate uploaders via AD LDAPS + users.json mapping and issue HMAC cookies."""

    def __init__(
        self,
        kb_root: Path,
        *,
        config_path: Optional[Path] = None,
        groups_fn: Optional[Callable[[], Tuple[str, ...]]] = None,
        ldap_fn: Optional[Callable[..., Dict[str, str]]] = None,
    ) -> None:
        self.kb_root = Path(kb_root)
        self.config_path = Path(config_path) if config_path else self.kb_root / "users.json"
        self._groups_fn = groups_fn
        self._ldap_fn = ldap_fn or ldap_authenticate_and_lookup
        self._lock = threading.Lock()
        self._secret = self._load_or_create_secret()

    def _load_or_create_secret(self) -> bytes:
        secret_path = self.kb_root / "registry" / "auth-secret.key"
        secret_path.parent.mkdir(parents=True, exist_ok=True)
        if secret_path.is_file():
            raw = secret_path.read_text(encoding="utf-8").strip()
            if len(raw) >= 32:
                return raw.encode("utf-8")
        generated = secrets.token_hex(32)
        secret_path.write_text(generated, encoding="utf-8")
        try:
            secret_path.chmod(0o600)
        except OSError:
            pass
        return generated.encode("utf-8")

    def _load_config(self) -> Dict[str, Any]:
        default_cfg: Dict[str, Any] = {
            "ad_hosts": ["sh-dc01.bilibili.local", "shdc01.bilibili.local", "sh-dc02.bilibili.local"],
            "ad_port": 636,
            "ad_use_tls": True,
            "ad_verify_tls": False,
            "ad_domain": "bilibili.local",
            "ad_netbios": "BILIBILI",
            "base_dn": "DC=bilibili,DC=local",
            "department_map": dict(DEFAULT_DEPARTMENT_MAP),
            "users": {},
        }
        if not self.config_path.is_file():
            return default_cfg
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                default_cfg.update({k: v for k, v in data.items() if v is not None})
        except (OSError, ValueError) as exc:
            logger.warning("failed reading %s: %s", self.config_path, exc)
        return default_cfg

    def _save_user_binding(self, username: str, name: str, group: str) -> None:
        with self._lock:
            data: Dict[str, Any] = {}
            if self.config_path.is_file():
                try:
                    loaded = json.loads(self.config_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        data = loaded
                except (OSError, ValueError):
                    data = {}
            users = data.setdefault("users", {})
            if not isinstance(users, dict):
                users = {}
                data["users"] = users
            if username not in users:
                users[username] = {"name": name, "group": group}
                self.config_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.config_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                tmp.replace(self.config_path)

    def _infer_group_from_cases(self, name: str, valid_groups: Tuple[str, ...]) -> str:
        cases_dir = self.kb_root / "cases"
        if not cases_dir.is_dir() or not name:
            return ""
        matches = []
        for group in valid_groups:
            if (cases_dir / group / name).is_dir():
                matches.append(group)
        return matches[0] if len(matches) == 1 else ""

    def _infer_group(self, username: str, name: str, department: str, cfg: Dict[str, Any]) -> str:
        valid_groups = self._groups_fn() if self._groups_fn else ()
        mapped_users = cfg.get("users") if isinstance(cfg.get("users"), dict) else {}
        entry = mapped_users.get(username)
        if isinstance(entry, dict):
            g = str(entry.get("group") or "").strip()
            if not valid_groups or g in valid_groups:
                return g
        by_owner = self._infer_group_from_cases(name, valid_groups)
        if by_owner:
            return by_owner
        dept = str(department or "").strip()
        dept_map = cfg.get("department_map") if isinstance(cfg.get("department_map"), dict) else DEFAULT_DEPARTMENT_MAP
        if dept:
            for needle, target in dept_map.items():
                if str(needle).lower() in dept.lower() and (not valid_groups or target in valid_groups):
                    return str(target)
            for group in valid_groups:
                if group in dept:
                    return group
        return ""

    def authenticate(self, username: str, password: str, chosen_group: str = "") -> Dict[str, Any]:
        sam = normalize_username(username)
        cfg = self._load_config()
        profile = self._ldap_fn(
            hosts=cfg.get("ad_hosts") or [],
            port=int(cfg.get("ad_port") or 636),
            use_tls=bool(cfg.get("ad_use_tls", True)),
            verify_tls=bool(cfg.get("ad_verify_tls", False)),
            domain=str(cfg.get("ad_domain") or "bilibili.local"),
            netbios=str(cfg.get("ad_netbios") or "BILIBILI"),
            base_dn=str(cfg.get("base_dn") or "DC=bilibili,DC=local"),
            username=sam,
            password=password,
        )
        mapped_users = cfg.get("users") if isinstance(cfg.get("users"), dict) else {}
        user_entry = mapped_users.get(sam) if isinstance(mapped_users.get(sam), dict) else {}
        name = str(user_entry.get("name") or "").strip() or clean_display_name(
            profile.get("display_name") or profile.get("cn") or "",
            sam,
        )
        group = self._infer_group(sam, name, profile.get("department", ""), cfg)
        valid_groups = self._groups_fn() if self._groups_fn else ()
        chosen = str(chosen_group or "").strip()
        if not group and chosen:
            if valid_groups and chosen not in valid_groups:
                raise AuthError("选择的组别不合法")
            group = chosen
            self._save_user_binding(sam, name, group)
        user = {
            "username": sam,
            "name": name,
            "group": group,
            "department": str(profile.get("department") or ""),
        }
        if not group:
            return {"ok": True, "needs_group": True, "user": user, "groups": list(valid_groups)}
        return {"ok": True, "needs_group": False, "user": user, "groups": list(valid_groups)}

    def issue_token(self, user: Dict[str, Any], *, now: Optional[int] = None) -> str:
        ts = int(time.time()) if now is None else int(now)
        payload = {
            "u": str(user.get("username") or ""),
            "n": str(user.get("name") or ""),
            "g": str(user.get("group") or ""),
            "exp": ts + SESSION_TTL_SECONDS,
        }
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        body = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        sig = hmac.new(self._secret, body.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{body}.{sig}"

    def verify_token(self, token: str, *, now: Optional[int] = None) -> Optional[Dict[str, str]]:
        if not token or "." not in token:
            return None
        body, sig = token.split(".", 1)
        expected = hmac.new(self._secret, body.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        padded = body + "=" * (-len(body) % 4)
        try:
            payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        ts = int(time.time()) if now is None else int(now)
        if not isinstance(payload, dict) or int(payload.get("exp") or 0) <= ts:
            return None
        username = str(payload.get("u") or "")
        name = str(payload.get("n") or "")
        group = str(payload.get("g") or "")
        if not username or not name or not CLEAN_NAME.fullmatch(name):
            return None
        return {"username": username, "name": name, "group": group}

    def session_from_headers(self, cookie_header: str, *, now: Optional[int] = None) -> Optional[Dict[str, str]]:
        for part in str(cookie_header or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k.strip() == COOKIE_NAME:
                return self.verify_token(v.strip(), now=now)
        return None
