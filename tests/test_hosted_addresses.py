"""Hosted address rules for connectors and email (2.50.0, Task X2, docs/HOSTING-READINESS-SPEC.md design calls 1, 18, 19).

Which addresses a hosted register refuses, what outside hosted mode keeps, and where the checks sit: the base URL check,
the connect-time check of connectors, the connector HTTP client (proxies, redirects) and the mail server check. No test
reaches the network: name resolution and every connection are replaced.
"""
from __future__ import annotations

import ipaddress
import socket

import httpcore
import httpx
import pytest

from app.connectors import base
from app.connectors.base import (
    DISALLOWED_MARK,
    ConnectorError,
    GuardedBackend,
    HttpClient,
    address_problem,
    check_base_url,
)
from app.platform.services import mail
from app.platform.services.mail import DisallowedAddress, GuardedSMTP, GuardedSMTPSSL

ACTOR = "admin@example.test"
PASSWORD = "smtp-pass-0123456789-secret"

# Every address that is not globally routable (ipaddress is_global false), or wears one (::ffff: mapping).
REFUSED_HOSTED = [
    "10.1.2.3", "172.16.0.1", "172.31.255.255", "192.168.1.1", "100.64.0.1", "100.127.255.255", "127.0.0.1",
    "169.254.169.254", "0.0.0.0", "224.0.0.1", "192.0.2.1", "198.18.0.1", "::1", "fc00::1", "fd12::1", "fe80::1",
    "::ffff:10.0.0.1", "::ffff:127.0.0.1",
]
PUBLIC = ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"]
OUTSIDE_ACCEPTED = ["10.1.2.3", "192.168.1.1", "100.64.0.1"]
OUTSIDE_REFUSED = ["127.0.0.1", "::1", "169.254.169.254", "fe80::1", "0.0.0.0", "224.0.0.1"]
LITERAL_PRIVATE_URLS = ["https://10.0.0.5", "https://[fd00::1]", "https://167772165"]
SENTINEL = object()  # what a fake connection returns when a connection is allowed to proceed
HOSTED_MAIL_REFUSAL = "The mail server address is not one the register will connect to."
HOSTED_NO_ENCRYPTION = "Choose STARTTLS or TLS: a hosted register sends email only over an encrypted connection."


@pytest.fixture
def hosted(monkeypatch):
    monkeypatch.setenv("HOSTED_MODE", "on")


@pytest.fixture
def not_hosted(monkeypatch):
    monkeypatch.delenv("HOSTED_MODE", raising=False)


@pytest.fixture
def connects(monkeypatch):
    """Records each (host, port) the transport is asked to connect to. Nothing opens: the fake returns a sentinel."""
    calls: list[tuple[str, int]] = []

    def fake_connect(self, host, port, timeout=None, local_address=None, socket_options=None):
        calls.append((host, port))
        return SENTINEL

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", fake_connect)
    return calls


@pytest.fixture
def dial(monkeypatch):
    """Records each address an SMTP connection is asked to open, then refuses it so smtplib stops."""
    asked: list[tuple[str, int]] = []

    def create_connection(address, timeout=None, source_address=None):
        asked.append(address)
        raise ConnectionRefusedError("refused in test")

    monkeypatch.setattr(mail.socket, "create_connection", create_connection)
    return asked


def fake_getaddrinfo(answers):
    def getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (answer, port)) for answer in answers]

    return getaddrinfo


def smtp_form(**overrides) -> dict[str, str]:
    data = {"transport": "smtp", "from_address": "assets@example.org", "from_name": "Asset Register",
            "smtp_host": "mail.example.org", "smtp_port": "587", "smtp_security": "starttls",
            "smtp_username": "assets@example.org", "smtp_password": PASSWORD}
    data.update(overrides)
    return data


# ------------------------------------------------------------------ connectors: the address rule
@pytest.mark.parametrize("address", REFUSED_HOSTED)
def test_hosted_address_rule_refuses_every_address_that_is_not_global(hosted, address):
    assert address_problem(ipaddress.ip_address(address)) is True


@pytest.mark.parametrize("address", PUBLIC)
def test_hosted_address_rule_accepts_public_addresses(hosted, address):
    assert address_problem(ipaddress.ip_address(address)) is False


@pytest.mark.parametrize("address", OUTSIDE_ACCEPTED)
def test_outside_hosted_the_old_rule_accepts_private_and_shared_addresses(not_hosted, address):
    assert address_problem(ipaddress.ip_address(address)) is False


@pytest.mark.parametrize("address", OUTSIDE_REFUSED)
def test_outside_hosted_the_old_rule_refuses_loopback_link_local_unspecified_and_multicast(not_hosted, address):
    assert address_problem(ipaddress.ip_address(address)) is True


# ------------------------------------------------------------------ connectors: the base URL
def test_hosted_base_url_refuses_plain_http_whatever_is_allowed(hosted):
    with pytest.raises(ConnectorError) as exc:
        check_base_url("http://vcenter.example.org", allow_http=True)
    assert str(exc.value) == "Base URL must use https."


def test_outside_hosted_base_url_keeps_plain_http_when_allowed(not_hosted):
    assert check_base_url("http://vcenter.example.org", allow_http=True) == "http://vcenter.example.org"


@pytest.mark.parametrize("url", LITERAL_PRIVATE_URLS)
def test_hosted_base_url_refuses_private_literal_addresses(hosted, url):
    with pytest.raises(ConnectorError) as exc:
        check_base_url(url)
    assert str(exc.value) == "Base URL points at a disallowed address."


# ------------------------------------------------------------------ connectors: the connect-time check
@pytest.mark.parametrize("answers", [["10.0.0.5"], ["8.8.8.8", "10.0.0.5"]])
def test_hosted_connect_refuses_when_any_answer_is_disallowed(hosted, connects, monkeypatch, answers):
    monkeypatch.setattr(base, "_resolve", lambda host, port: answers)
    with pytest.raises(httpcore.ConnectError) as exc:
        GuardedBackend().connect_tcp("vcenter.example.org", 443)
    assert str(exc.value) == f"{DISALLOWED_MARK} (10.0.0.5)"
    assert connects == []  # no mixing: not even the public answer is opened


def test_outside_hosted_connect_goes_to_the_checked_address_not_the_name(not_hosted, connects, monkeypatch):
    monkeypatch.setattr(base, "_resolve", lambda host, port: ["10.0.0.5"])
    assert GuardedBackend().connect_tcp("vcenter.example.org", 443) is SENTINEL
    assert connects == [("10.0.0.5", 443)]


def test_hosted_client_refuses_a_name_that_resolves_to_a_metadata_address(hosted, connects, monkeypatch):
    client = HttpClient(max_retries=0)
    assert client.guarded is True
    assert isinstance(client._client._transport._pool._network_backend, GuardedBackend)
    monkeypatch.setattr(base, "_resolve", lambda host, port: ["169.254.169.254"])
    with pytest.raises(ConnectorError) as exc:
        client.get("https://metadata.example.org/x")
    assert str(exc.value) == (
        "metadata.example.org resolves to a disallowed address (169.254.169.254); connectors may not reach "
        "private, shared, loopback, link-local or other non-public addresses.")
    assert connects == []


# ------------------------------------------------------------------ connectors: the HTTP client
def test_client_hands_back_a_redirect_and_never_follows_it(hosted):
    client = HttpClient()
    assert client._client.follow_redirects is False
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://10.0.0.5/"})

    client._client._transport = httpx.MockTransport(handler)
    response = client.get("https://api.example.org/x")
    assert response.status_code == 302
    assert response.headers["location"] == "http://10.0.0.5/"
    assert seen == ["https://api.example.org/x"]


def test_client_ignores_proxy_and_certificate_settings_in_the_environment(hosted, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.internal:3128")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.internal:3128")
    monkeypatch.setenv("ALL_PROXY", "http://proxy.internal:3128")
    client = HttpClient()
    assert client._client.trust_env is False
    assert client._client._mounts == {}


# ------------------------------------------------------------------ email: the address rule
def test_hosted_mail_refuses_the_connector_list(hosted):
    refused = {address: mail.address_refused(ipaddress.ip_address(address)) for address in REFUSED_HOSTED}
    assert refused == {address: True for address in REFUSED_HOSTED}


@pytest.mark.parametrize("address", PUBLIC)
def test_hosted_mail_accepts_public_addresses(hosted, address):
    assert mail.address_refused(ipaddress.ip_address(address)) is False


@pytest.mark.parametrize("address", ["127.0.0.1", "10.1.2.3", "192.168.1.1"])
def test_outside_hosted_mail_accepts_loopback_and_private_relays(not_hosted, address):
    assert mail.address_refused(ipaddress.ip_address(address)) is False


@pytest.mark.parametrize("address", ["169.254.169.254", "224.0.0.1", "0.0.0.0", "240.0.0.1"])
def test_outside_hosted_mail_still_refuses_link_local_multicast_unspecified_and_reserved(not_hosted, address):
    assert mail.address_refused(ipaddress.ip_address(address)) is True


# ------------------------------------------------------------------ email: the host name check
@pytest.mark.parametrize("host", ["10.0.0.5", "127.0.0.1", "100.64.0.9", "169.254.169.254"])
def test_hosted_host_problem_refuses_internal_and_metadata_hosts(hosted, host):
    assert mail.host_problem(host) == HOSTED_MAIL_REFUSAL


@pytest.mark.parametrize("host", ["10.0.0.5", "127.0.0.1", "100.64.0.9"])
def test_outside_hosted_host_problem_allows_internal_relays(not_hosted, host):
    assert mail.host_problem(host) is None


# ------------------------------------------------------------------ email: the connect-time check
def test_pinned_address_refuses_a_name_that_resolves_to_a_private_address(hosted, monkeypatch):
    monkeypatch.setattr(mail.socket, "getaddrinfo", fake_getaddrinfo(["10.0.0.5"]))
    with pytest.raises(DisallowedAddress) as exc:
        mail.pinned_address("relay.example.org", 587)
    assert str(exc.value) == "resolves to a disallowed address (10.0.0.5)"


def test_pinned_address_refuses_a_name_with_one_private_answer_among_public_ones(hosted, monkeypatch):
    monkeypatch.setattr(mail.socket, "getaddrinfo", fake_getaddrinfo(["8.8.4.4", "10.0.0.5"]))
    with pytest.raises(mail.DisallowedAddress):
        mail.pinned_address("relay.example.org", 587)


def test_pinned_address_returns_the_checked_public_address(hosted, monkeypatch):
    monkeypatch.setattr(mail.socket, "getaddrinfo", fake_getaddrinfo(["8.8.4.4"]))
    assert mail.pinned_address("relay.example.org", 587) == "8.8.4.4"


@pytest.mark.parametrize("cls,port", [(GuardedSMTP, 587), (GuardedSMTPSSL, 465)])
def test_smtp_connects_to_the_checked_address_not_the_name(hosted, monkeypatch, dial, cls, port):
    monkeypatch.setattr(mail.socket, "getaddrinfo", fake_getaddrinfo(["8.8.4.4"]))
    with pytest.raises(ConnectionRefusedError):
        cls("relay.example.org", port)
    assert dial == [("8.8.4.4", port)]


@pytest.mark.parametrize("cls,port", [(GuardedSMTP, 587), (GuardedSMTPSSL, 465)])
def test_smtp_refuses_a_disallowed_answer_before_any_connection(hosted, monkeypatch, dial, cls, port):
    monkeypatch.setattr(mail.socket, "getaddrinfo", fake_getaddrinfo(["10.0.0.5"]))
    with pytest.raises(DisallowedAddress) as exc:
        cls("relay.example.org", port)
    assert str(exc.value) == "resolves to a disallowed address (10.0.0.5)"
    assert dial == []


def test_smtp_error_names_the_mail_server_for_a_disallowed_address():
    config = mail.MailConfig(smtp_host="relay.example.org", smtp_port=587)
    assert mail._smtp_error(DisallowedAddress("x"), config) == (
        "The mail server name relay.example.org resolves to an address the register will not connect to.")


# ------------------------------------------------------------------ email: settings and sending
def test_hosted_settings_refuse_smtp_without_encryption(db, settings, hosted):
    errors = mail.save(db, settings.encryption_key,
                       smtp_form(smtp_security="none", smtp_username="", smtp_password="", smtp_port="25"), ACTOR)
    assert errors == [HOSTED_NO_ENCRYPTION]


def test_hosted_settings_accept_smtp_with_starttls(db, settings, hosted):
    assert mail.save(db, settings.encryption_key, smtp_form(), ACTOR) == []


def test_outside_hosted_settings_still_accept_smtp_without_encryption(db, settings, not_hosted):
    errors = mail.save(db, settings.encryption_key,
                       smtp_form(smtp_security="none", smtp_username="", smtp_password="", smtp_port="25"), ACTOR)
    assert errors == []


def test_hosted_send_refuses_security_none_before_any_connection(hosted, monkeypatch):
    def factory(config, context):
        raise AssertionError("a connection was opened")

    monkeypatch.setattr(mail, "smtp_factory", factory)
    config = mail.MailConfig(transport=mail.TRANSPORT_SMTP, smtp_host="relay.example.org", smtp_port=25,
                             smtp_security=mail.SECURITY_NONE)
    message = mail.Message(to="ann@example.org", subject="Subject", text="Text", html="<p>Text</p>")
    with pytest.raises(mail.MailError) as exc:
        mail._send_smtp(config, message, "")
    assert str(exc.value) == "A hosted register sends email only over an encrypted connection (STARTTLS or TLS)."
