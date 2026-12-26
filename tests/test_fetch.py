"""Downloader for the eval hook: what it refuses to fetch, and how it names what it keeps.  No network is used."""
from __future__ import annotations

import socket

import pytest
import requests

from copilot import fetch as F

PDF = b"%PDF-1.4 test"
PUBLIC = "93.184.216.34"


class Reply:
    def __init__(self, body: bytes = PDF, status: int = 200, location: str | None = None):
        self.body, self.status_code = body, status
        self.headers = {"Location": location} if location else {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))

    def iter_content(self, size):
        for i in range(0, len(self.body), size):
            yield self.body[i:i + size]


@pytest.fixture
def net(monkeypatch):
    """Fake DNS and HTTP: `hosts` maps a name to its address, `replies` a URL to a Reply or a list served in order."""
    class Net:
        hosts: dict = {}
        replies: dict = {}
        asked: list = []

    n = Net()
    n.hosts, n.replies, n.asked = {"files.example": PUBLIC}, {}, []

    def getaddrinfo(host, port, *a, **k):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (n.hosts.get(host, host), port))]

    def get(url, **k):
        assert k["allow_redirects"] is False       # each hop has to come back through the address check
        n.asked.append(url)
        r = n.replies[url]
        r = r.pop(0) if isinstance(r, list) else r
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.delenv("ALLOW_PRIVATE_URLS", raising=False)
    monkeypatch.setattr(F.socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(F.requests, "get", get)
    monkeypatch.setattr(F.time, "sleep", lambda s: None)
    return n


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.5", "172.16.3.4", "192.168.1.1", "169.254.169.254", "0.0.0.0", "::1", "fd00::1"])
def test_non_public_addresses_are_never_requested(net, ip):
    net.hosts["inside.example"] = ip
    with pytest.raises(F.FetchError, match="non-public"):
        F.fetch("http://inside.example/bill.pdf")
    assert net.asked == []


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://files.example/a.pdf", "bill.pdf"])
def test_only_http_urls(net, url):
    with pytest.raises(F.FetchError, match="scheme"):
        F.fetch(url)


def test_redirect_to_a_private_address_is_refused(net):
    net.hosts["meta.example"] = "169.254.169.254"
    net.replies["https://files.example/a.pdf"] = Reply(status=302, location="http://meta.example/latest")
    with pytest.raises(F.FetchError, match="non-public"):
        F.fetch("https://files.example/a.pdf")
    assert net.asked == ["https://files.example/a.pdf"]


def test_redirects_are_followed_but_not_forever(net):
    net.replies["https://files.example/a"] = Reply(status=302, location="/real/bill.pdf")
    net.replies["https://files.example/real/bill.pdf"] = Reply()
    assert F.fetch("https://files.example/a") == ("bill.pdf", PDF)

    net.replies["https://files.example/loop"] = Reply(status=302, location="/loop")
    with pytest.raises(F.FetchError, match="too many redirects"):
        F.fetch("https://files.example/loop")


def test_oversized_file_is_refused(net, monkeypatch):
    monkeypatch.setattr(F, "MAX_BYTES", 100)
    net.replies["https://files.example/big.pdf"] = Reply(PDF + b"x" * 200)
    with pytest.raises(F.FetchError, match="too large"):
        F.fetch("https://files.example/big.pdf")


def test_a_failed_download_is_retried_then_reported(net):
    url = "https://files.example/a.pdf"
    net.replies[url] = [requests.ConnectionError("reset"), Reply(status=503), Reply()]
    assert F.fetch(url) == ("a.pdf", PDF)
    assert len(net.asked) == 3

    net.replies[url] = [Reply(status=503) for _ in range(3)]
    with pytest.raises(F.FetchError, match="download failed"):
        F.fetch(url)


def test_name_and_extension_follow_the_content(net):
    jpg = b"\xff\xd8\xff\xe0 test"
    net.replies["https://files.example/scan%20one.pdf"] = Reply(jpg)
    net.replies["https://files.example/photo.JPEG"] = Reply(jpg)
    net.replies["https://files.example/page.html"] = Reply(b"<html>not found</html>")
    assert F.fetch("https://files.example/scan%20one.pdf")[0] == "scan_one.jpg"
    assert F.fetch("https://files.example/photo.JPEG")[0] == "photo.JPEG"
    with pytest.raises(F.FetchError, match="not a PDF or an image"):
        F.fetch("https://files.example/page.html")


def test_files_with_the_same_name_are_both_kept(net):
    a, b = "https://files.example/1/bill.pdf", "https://files.example/2/bill.pdf"
    net.replies[a], net.replies[b] = Reply(), Reply(PDF + b" second")
    files, src = F.fetch_all([a, b])
    assert files == [("bill.pdf", PDF), ("bill_2.pdf", PDF + b" second")]
    assert src == {"bill.pdf": a, "bill_2.pdf": b}
