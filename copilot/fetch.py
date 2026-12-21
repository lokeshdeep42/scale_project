"""Download claim files for the evaluation hook, with SSRF protection.

Only http(s) URLs that resolve to public addresses are fetched (no loopback / link-local / private ranges /
cloud-metadata), redirects are re-checked hop by hop, and size + time are bounded.
"""
from __future__ import annotations

import ipaddress
import os
import re
import socket
import time
from urllib.parse import unquote, urljoin, urlparse

import requests

MAX_BYTES = 40 * 1024 * 1024
MAX_REDIRECTS = 4


class FetchError(Exception):
    pass


def _check_host(url: str) -> None:
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise FetchError(f"unsupported URL scheme: {p.scheme!r}")
    if os.environ.get("ALLOW_PRIVATE_URLS") == "1":
        return
    try:
        infos = socket.getaddrinfo(p.hostname, p.port or (443 if p.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        raise FetchError(f"cannot resolve {p.hostname}: {e}") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            raise FetchError(f"refusing to fetch non-public address {ip} for {p.hostname}")


def sniff_ext(data: bytes) -> str:
    if data[:4] == b"%PDF":
        return ".pdf"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:4] in (b"II*\x00", b"MM\x00*"):
        return ".tif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    raise FetchError("downloaded file is not a PDF or an image")


def fetch(url: str, *, timeout: float = 30.0, retries: int = 3) -> tuple[str, bytes]:
    """Return (filename, bytes)."""
    last: Exception | None = None
    for attempt in range(retries):
        try:
            cur = url
            for _ in range(MAX_REDIRECTS + 1):
                _check_host(cur)
                r = requests.get(cur, timeout=timeout, stream=True, allow_redirects=False,
                                 headers={"User-Agent": "claims-copilot/1.0"})
                if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("Location"):
                    cur = urljoin(cur, r.headers["Location"])
                    continue
                r.raise_for_status()
                buf = bytearray()
                for chunk in r.iter_content(1 << 16):
                    buf += chunk
                    if len(buf) > MAX_BYTES:
                        raise FetchError("file too large")
                break
            else:
                raise FetchError("too many redirects")
            data = bytes(buf)
            ext = sniff_ext(data)
            name = unquote(urlparse(cur).path.rsplit("/", 1)[-1]) or "file"
            name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
            if not name.lower().endswith(ext) and not (ext == ".jpg" and name.lower().endswith(".jpeg")):
                name = re.sub(r"\.[A-Za-z0-9]{1,5}$", "", name) + ext
            return name, data
        except FetchError:
            raise
        except requests.RequestException as e:
            last = e
            time.sleep(0.5 * (2 ** attempt))
    raise FetchError(f"download failed: {last}")


def fetch_all(urls: list[str]) -> tuple[list[tuple[str, bytes]], dict[str, str]]:
    out: list[tuple[str, bytes]] = []
    src: dict[str, str] = {}
    used: set[str] = set()
    for u in urls:
        name, data = fetch(u)
        base, dot, ext = name.rpartition(".")
        n, i = name, 1
        while n in used:
            i += 1
            n = f"{base}_{i}.{ext}" if dot else f"{name}_{i}"
        used.add(n)
        out.append((n, data))
        src[n] = u
    return out, src
