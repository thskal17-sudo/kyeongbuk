"""HTTP 클라이언트: 재시도, 사이트별 요청 간격, 불완전한 인증서 체인 보완.

일부 공공기관 서버는 중간 인증서(intermediate CA)를 보내지 않아 브라우저에서는 열리지만
파이썬에서는 인증서 검증에 실패한다. 이 경우 서버 인증서의 AIA(Authority Information
Access) 항목에서 중간 인증서를 내려받아 신뢰 목록(certifi)에 덧붙인 뒤 다시 검증한다.
루트 인증서까지의 검증은 그대로 유지되므로 검증을 끄는 것과 달리 안전하다.

또 일부 새올(eminwon) 서버는 오래된 TLS 설정(짧은 DH 키, 구형 암호군)만 지원해서 최신 OpenSSL
기본값으로는 연결 자체가 안 된다. sources.yaml 에서 legacy_tls: true 로 지정한 호스트에 한해
암호 강도 하한만 낮춘 연결을 쓴다 (인증서 검증은 그대로).

일부 새올 서버(부산판에서 본 남구·사상구)는 요청 머리글이 길면 '400 Bad Request (missing ':' separator)' 를 돌려준다.
sources.yaml 에서 short_headers: true 로 지정한 호스트에는 Accept-Language 머리글을 빼고 보낸다.
경북 새올(문경·고령·영천·영덕)은 같은 요청에도 가끔만 이렇게 답한다 (머리글 한 줄이 'o;q=0.9' 처럼 잘려 들어감).
이 400 을 받으면 그 호스트를 short_headers 로 돌리고 그 자리에서 한 번 더 보낸다.

접속 자체가 안 되는 서버(해외 접속 차단·장애)는 기다리는 시간이 전체 실행 시간을 잡아먹는다.
연결 대기는 10초씩 두 번까지만 하고, 한 번 접속에 실패한 서버는 같은 실행 안에서 다시 기다리지
않고 바로 실패시킨다 (같은 서버의 다른 게시판들). 실행 끝의 재시도 전에 forget_unreachable() 로 잊는다.

국내 중계 서버(울산판과 같음): 환경변수 KR_PROXY_URL(http://아이디:비밀번호@IP:포트, 네이버 클라우드의 tinyproxy)이 있으면
한국 사이트(.kr)는 그 중계를 거쳐 접속한다. 해외(GitHub Actions) 접속을 막거나 끊는 사이트를 한국 IP 로 읽기 위함.
- 중계를 거쳐도 그 사이트에 닿지 않으면(Tunnel connection failed) 이번 실행에서는 그 사이트만 바로 접속한다.
- 중계 서버 자체에 닿지 않으면(Unable to connect to proxy) 이번 실행 동안 중계를 끄고 모두 바로 접속한다.
"""
from __future__ import annotations

import logging
import os
import re
import socket
import ssl
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import certifi
import requests
from requests.adapters import HTTPAdapter
from urllib3.exceptions import ConnectTimeoutError
from urllib3.util.retry import Retry

log = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0 Safari/537.36 GyeongbukInstructorJobs/1.0 "
    "(+https://github.com/thskal17-sudo/kyeongbuk)"
)


class HostUnreachable(requests.exceptions.ConnectionError):
    """이번 실행에서 이미 접속하지 못한 서버라 기다리지 않고 건너뜀."""


class FirewallBlocked(requests.exceptions.ConnectionError):
    """웹 방화벽이 차단 화면을 HTTP 200 으로 보냄 (해외 IP 차단). 0건이 아니라 접속불가로 본다."""


# 시·군 누리집 웹 방화벽 차단 화면 ('…contrary to the Web firewall security policies have been blocked.')
_WAF_BLOCK = b"contrary to the Web firewall security policies"
# 새올(Apache) 이 머리글 줄이 잘려 들어왔을 때 돌려주는 400 본문 ('Request header field is missing ':' separator.')
# 따옴표가 &#39; 로 바뀌어 오기도 해서 앞뒤 낱말만 본다
_HEADER_SPLIT = re.compile(rb"header field is missing .{0,12}separator")


class Http:
    def __init__(
        self,
        min_interval: float = 1.0,
        timeout: float = 20.0,
        retries: int = 2,
        max_seconds: float = 60.0,
        max_bytes: int = 10_000_000,
        connect_timeout: float = 10.0,
        connect_retries: int = 1,
        kr_proxy: str | None = None,
    ):
        self.min_interval = min_interval
        self.timeout = timeout
        self.connect_timeout = connect_timeout
        self.max_seconds = max_seconds  # 응답 하나를 받는 데 쓰는 최대 시간 (느리게 흘려보내는 서버 대비)
        self.max_bytes = max_bytes
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "ko-KR,ko;q=0.9"})
        retry = Retry(
            total=retries,
            connect=min(connect_retries, retries),
            backoff_factor=1.5,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=("GET", "POST"),
        )
        self._retry = retry
        adapter = HTTPAdapter(max_retries=retry)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)
        self._last_request: dict[str, float] = {}
        self._ca_bundles: dict[str, str] = {}
        self._unreachable: set[str] = set()
        self._short_headers: set[str] = set()
        self._lock = threading.Lock()
        self.kr_proxy = (kr_proxy if kr_proxy is not None else os.environ.get("KR_PROXY_URL", "")).strip() or None
        self._direct_hosts: set[str] = set()  # 중계로 닿지 않아 바로 접속하는 사이트
        self._relay_hosts: set[str] = set()  # .kr 이 아니어도 국내 중계를 거칠 사이트 (sources.yaml kr_relay)

    def allow_legacy_tls(self, host: str) -> None:
        """이 호스트에만 구형 TLS 설정(짧은 DH 키·구형 암호군·TLS 1.0/1.1)을 허용한다."""
        self.session.mount(f"https://{host}/", LegacyTLSAdapter(max_retries=self._retry))

    def setup_host(self, url: str, options: dict) -> None:
        """sources.yaml 의 호스트별 연결 옵션을 적용한다 (legacy_tls, short_headers, kr_relay)."""
        host = urlsplit(url).hostname or ""
        if options.get("legacy_tls"):
            self.allow_legacy_tls(host)
        if options.get("short_headers"):
            self._short_headers.add(host)
        if options.get("kr_relay"):
            self._relay_hosts.add(host)

    def forget_unreachable(self) -> None:
        """접속 실패로 기억해 둔 서버를 잊는다 (실행 끝에서 한 번 더 시도하기 전에)."""
        self._unreachable.clear()

    def get(self, url: str, **kwargs) -> requests.Response:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs) -> requests.Response:
        return self.request("POST", url, **kwargs)

    def request(self, method: str, url: str, _retried: bool = False, **kwargs) -> requests.Response:
        host = urlsplit(url).hostname or ""
        if host in self._unreachable:
            raise HostUnreachable(f"앞서 접속하지 못한 서버라 건너뜀: {host}")
        self._wait_turn(host)
        kwargs.setdefault("timeout", (self.connect_timeout, self.timeout))
        kwargs["stream"] = True
        if host in self._ca_bundles:
            kwargs.setdefault("verify", self._ca_bundles[host])
        if host in self._short_headers:
            kwargs["headers"] = {**(kwargs.get("headers") or {}), "Accept-Language": None}  # None = 세션 머리글에서 뺌
        try:
            resp = self._send(method, url, host, kwargs)
        except requests.exceptions.SSLError as exc:
            if host in self._ca_bundles or "verify" in kwargs or not _is_chain_error(exc):
                raise
            bundle = self._bundle_with_intermediates(host, urlsplit(url).port or 443)
            if not bundle:
                raise
            kwargs["verify"] = bundle
            resp = self._send(method, url, host, kwargs)
        except requests.exceptions.ConnectionError as exc:
            if is_connect_failure(exc):
                self._unreachable.add(host)
            raise
        self._read_body(resp)
        body = getattr(resp, "_content", b"") or b""
        if len(body) < 5000 and _WAF_BLOCK in body:
            self._unreachable.add(host)
            raise FirewallBlocked(f"웹 방화벽 차단 화면: {host}")
        if resp.status_code == 400 and _HEADER_SPLIT.search(body) and not _retried:
            log.info("머리글이 잘렸다는 400 (%s): 짧은 머리글로 바로 다시 요청", host)
            self._short_headers.add(host)
            return self.request(method, url, _retried=True, **kwargs)
        if resp.status_code == 400:  # 원인을 알 수 있게 짧은 400 응답 본문을 남긴다
            text = re.sub(rb"(?is)<(style|script)\b.*?</\1>|<[^>]+>", b" ", body[:5000])
            log.info("400 응답 본문 (%s): %s", host, " ".join(text.decode("utf-8", "replace").split())[:300])
            if not _retried and self._via_relay(host, kwargs):
                # 봉화군 새올처럼 중계 출구 주소를 웹 방화벽이 400 으로 막는 때가 있다: 바로 접속으로 한 번 더
                log.info("중계로 400 (%s): 바로 접속으로 다시 요청", host)
                self._direct_hosts.add(host)
                try:
                    retry = self.request(method, url, _retried=True, **kwargs)
                except requests.exceptions.RequestException as exc:
                    log.info("바로 접속도 실패 (%s): %s", host, type(exc).__name__)
                    self._direct_hosts.discard(host)  # 다음 요청은 다시 중계로
                    self._unreachable.discard(host)
                else:
                    log.info("바로 접속은 성공 (%s): 이번 실행은 이 사이트를 바로 접속", host)
                    return retry
        resp.raise_for_status()
        return resp

    def _korean(self, host: str) -> bool:
        return (host.endswith(".kr") or host in self._relay_hosts) and host not in self._direct_hosts

    def _via_relay(self, host: str, kwargs: dict) -> bool:
        return bool(self.kr_proxy) and self._korean(host) and "proxies" not in kwargs

    def _send(self, method: str, url: str, host: str, kwargs: dict) -> requests.Response:
        """한국 사이트는 국내 중계(KR_PROXY_URL)를 거쳐 보내고, 중계가 안 되면 바로 보낸다."""
        if not self._via_relay(host, kwargs):
            return self.session.request(method, url, **kwargs)
        try:
            return self.session.request(method, url, proxies={"http": self.kr_proxy, "https": self.kr_proxy}, **kwargs)
        except requests.exceptions.ProxyError as exc:
            # 오류 문구에는 중계 주소(아이디·비밀번호)가 들어갈 수 있어 종류만 남긴다
            # urllib3 는 중계가 그 사이트를 거절한 경우(Tunnel connection failed)도
            # 'Unable to connect to proxy' 로 감싸므로 Tunnel 문구를 먼저 본다
            msg = str(exc)
            if "Tunnel connection failed" in msg and " 407 " not in msg:
                log.warning("중계로 %s 에 닿지 않아 바로 접속", host)
                self._direct_hosts.add(host)
            else:  # 중계 서버 꺼짐·인증 실패(407)
                log.warning("국내 중계 서버에 닿지 않아 이번 실행은 중계 없이 접속")
                self.kr_proxy = None
            return self.session.request(method, url, **kwargs)

    def _read_body(self, resp: requests.Response) -> None:
        """본문을 시간·크기 제한 안에서 읽는다 (requests 의 timeout 은 바이트 사이 간격만 본다)."""
        started = time.monotonic()
        chunks: list[bytes] = []
        size = 0
        try:
            # 작게 받아야 글자를 아주 느리게 흘려보내는 서버도 max_seconds 에서 끊긴다
            for chunk in resp.iter_content(chunk_size=8192):
                chunks.append(chunk)
                size += len(chunk)
                if size > self.max_bytes:
                    raise requests.exceptions.ContentDecodingError(f"응답이 너무 큼 (>{self.max_bytes}B): {resp.url}")
                if time.monotonic() - started > self.max_seconds:
                    raise requests.exceptions.Timeout(f"응답 수신이 {self.max_seconds:.0f}초를 넘음: {resp.url}")
        finally:
            resp.close()
        resp._content = b"".join(chunks)  # noqa: SLF001 - stream 으로 읽은 본문을 일반 응답처럼 쓰기 위함

    def _wait_turn(self, host: str) -> None:
        with self._lock:
            last = self._last_request.get(host)
            now = time.monotonic()
            if last is not None and now - last < self.min_interval:
                time.sleep(self.min_interval - (now - last))
            self._last_request[host] = time.monotonic()

    def _bundle_with_intermediates(self, host: str, port: int) -> str | None:
        try:
            # 국내 중계를 쓰는 사이트는 인증서도 중계를 거쳐 받는다 (구미시립도서관처럼 해외에서 바로 붙으면 응답이 없는 곳)
            via = self.kr_proxy if self._korean(host) else None
            pems = fetch_intermediate_pems(host, port, self.session, proxy=via)
        except Exception as exc:  # noqa: BLE001 - 보완 실패 시 원래 SSL 오류를 그대로 올린다
            log.warning("중간 인증서 보완 실패 %s: %s", host, exc)
            return None
        if not pems:
            return None
        base = Path(certifi.where()).read_text(encoding="ascii")
        tmp = tempfile.NamedTemporaryFile("w", suffix=".pem", prefix=f"ca-{host}-", delete=False, encoding="ascii")
        with tmp:
            tmp.write(base)
            tmp.write("\n")
            tmp.write("\n".join(pems))
        log.info("중간 인증서 %d개 보완: %s", len(pems), host)
        self._ca_bundles[host] = tmp.name
        return tmp.name


class LegacyTLSAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        ctx = ssl.create_default_context(cafile=certifi.where())
        ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
        ctx.minimum_version = ssl.TLSVersion.TLSv1
        ctx.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4)
        kwargs["ssl_context"] = ctx
        return super().init_poolmanager(*args, **kwargs)


def is_connect_failure(exc: requests.exceptions.ConnectionError) -> bool:
    """연결 단계에서 실패했는가 (시간 초과·연결 거부·주소 찾기 실패). 응답 도중 끊긴 경우는 제외."""
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return True
    reason = getattr(exc.args[0], "reason", None) if exc.args else None
    return isinstance(reason, ConnectTimeoutError)  # urllib3 의 NewConnectionError 도 이 하위 클래스


def _is_chain_error(exc: Exception) -> bool:
    text = str(exc)
    return "CERTIFICATE_VERIFY_FAILED" in text and (
        "unable to get local issuer certificate" in text
        or "unable to verify the first certificate" in text
    )


def _open_socket(host: str, port: int, proxy: str | None, timeout: float = 15) -> socket.socket:
    """host:port 로 가는 TCP 연결. proxy(http://아이디:비밀번호@IP:포트)가 있으면 CONNECT 터널로 연다."""
    if not proxy:
        return socket.create_connection((host, port), timeout=timeout)
    import base64

    from urllib.parse import unquote

    p = urlsplit(proxy)
    sock = socket.create_connection((p.hostname, p.port or 8080), timeout=timeout)
    head = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n"
    if p.username:
        cred = base64.b64encode(f"{unquote(p.username)}:{unquote(p.password or '')}".encode()).decode()
        head += f"Proxy-Authorization: Basic {cred}\r\n"
    sock.sendall((head + "\r\n").encode())
    reply = b""
    while b"\r\n\r\n" not in reply and len(reply) < 8192:
        chunk = sock.recv(1024)
        if not chunk:
            break
        reply += chunk
    status = reply.split(b"\r\n", 1)[0]
    if b" 200" not in status:
        sock.close()
        raise OSError(f"중계 터널 실패: {status[:60]!r}")
    return sock


def fetch_intermediate_pems(host: str, port: int, session: requests.Session, proxy: str | None = None) -> list[str]:
    """서버 인증서의 AIA 'CA Issuers' 주소를 따라가며 중간 인증서를 PEM 목록으로 받는다.

    proxy 가 있으면 서버 인증서를 그 중계(CONNECT 터널)를 거쳐 받는다. CA 주소는 해외에서도 열리므로 바로 받는다."""
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import Encoding, pkcs7
    from cryptography.x509.oid import AuthorityInformationAccessOID, ExtensionOID

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with _open_socket(host, port, proxy) as sock:
        with ctx.wrap_socket(sock, server_hostname=host) as tls:
            der = tls.getpeercert(binary_form=True)
    cert = x509.load_der_x509_certificate(der)

    pems: list[str] = []
    for _ in range(4):
        try:
            aia = cert.extensions.get_extension_for_oid(ExtensionOID.AUTHORITY_INFORMATION_ACCESS).value
        except x509.ExtensionNotFound:
            break
        urls = [d.access_location.value for d in aia if d.access_method == AuthorityInformationAccessOID.CA_ISSUERS]
        if not urls:
            break
        data = session.get(urls[0], timeout=(10, 15)).content
        issuer = _load_any_cert(data, x509, pkcs7)
        if issuer is None:
            break
        pems.append(issuer.public_bytes(Encoding.PEM).decode("ascii"))
        if issuer.issuer == issuer.subject:
            break
        cert = issuer
    return pems


def _load_any_cert(data: bytes, x509, pkcs7):
    for loader in (x509.load_der_x509_certificate, x509.load_pem_x509_certificate):
        try:
            return loader(data)
        except ValueError:
            pass
    for loader in (pkcs7.load_der_pkcs7_certificates, pkcs7.load_pem_pkcs7_certificates):
        try:
            certs = loader(data)
            if certs:
                return certs[0]
        except ValueError:
            pass
    return None
