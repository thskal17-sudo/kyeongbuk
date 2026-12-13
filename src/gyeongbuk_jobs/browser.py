"""글 목록을 자바스크립트로 그리는 게시판을 실제 브라우저(Chromium, Playwright)로 열어 읽는다.

포항문화재단(목록을 암호화한 ajax 로 받아 옴), 영천·상주 종합사회복지관(화면 전체를 스크립트로 조립하는
홈페이지 제작 도구) 처럼 페이지를 받아 보면 글 목록이 비어 있는 곳에 쓴다 (sources.yaml collector: browser_board).

- 브라우저는 처음 쓸 때 한 번만 띄우고 실행이 끝날 때 닫는다.
- 국내 중계(KR_PROXY_URL)가 있으면 브라우저도 그 중계를 거친다 (해외 접속을 막는 사이트 대비).
- Playwright 나 Chromium 이 없는 곳(한국 PC 등)에서는 BrowserUnavailable 을 내서 '설정필요'로 표시한다.
"""
from __future__ import annotations

import atexit
import logging
import os
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

log = logging.getLogger(__name__)


class BrowserUnavailable(Exception):
    """Playwright·Chromium 이 설치되지 않음."""


@dataclass
class Rendered:
    """requests.Response 대신 쓰는 최소한의 응답 (BoardCollector·probe 가 쓰는 속성만)."""

    url: str
    content: bytes
    status_code: int = 200
    headers: dict = field(default_factory=dict)

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", "replace")


def proxy_settings(proxy_url: str | None) -> dict | None:
    """'http://아이디:비밀번호@IP:포트' → Playwright proxy 설정."""
    if not proxy_url:
        return None
    parts = urlsplit(proxy_url)
    if not parts.hostname:
        return None
    server = f"{parts.scheme or 'http'}://{parts.hostname}" + (f":{parts.port}" if parts.port else "")
    out = {"server": server}
    if parts.username:
        out["username"] = unquote(parts.username)
        out["password"] = unquote(parts.password or "")
    return out


class Browser:
    def __init__(self, proxy_url: str | None = None):
        self.proxy_url = proxy_url if proxy_url is not None else os.environ.get("KR_PROXY_URL", "").strip() or None
        self._pw = None
        self._browser = None
        self._context = None

    def _start(self):
        if self._context is not None:
            return
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise BrowserUnavailable("브라우저 수집기(playwright)가 설치되지 않음") from exc
        try:
            self._pw = sync_playwright().start()
        except Exception as exc:  # noqa: BLE001
            self.close()
            raise BrowserUnavailable(f"브라우저를 띄우지 못함 ({type(exc).__name__})") from exc
        # GitHub 러너·사무실 PC 에 이미 깔린 Chrome 을 먼저 쓰고, 없으면 Playwright 가 받은 Chromium
        errors = []
        for channel in ("chrome", None):
            try:
                kwargs = {"proxy": proxy_settings(self.proxy_url)}
                if channel:
                    kwargs["channel"] = channel
                self._browser = self._pw.chromium.launch(**kwargs)
                break
            except Exception as exc:  # noqa: BLE001 - 브라우저 파일이 없을 때 등
                errors.append(f"{channel or 'chromium'}: {type(exc).__name__}")
        if self._browser is None:
            self.close()
            raise BrowserUnavailable("브라우저를 띄우지 못함 (" + ", ".join(errors) + ")")
        self._context = self._browser.new_context(locale="ko-KR", ignore_https_errors=False)
        atexit.register(self.close)

    def render(self, url: str, wait_selector: str | None = None, wait_ms: int = 1500, timeout_ms: int = 45000) -> Rendered:
        """페이지를 열어 스크립트가 다 그린 뒤의 HTML 을 돌려준다."""
        self._start()
        page = self._context.new_page()
        try:
            resp = page.goto(url, wait_until="networkidle", timeout=timeout_ms)
            if wait_selector:
                try:
                    page.wait_for_selector(wait_selector, timeout=15000)
                except Exception:  # noqa: BLE001 - 못 찾아도 그린 만큼은 읽는다 (0건이면 그때 드러남)
                    log.info("브라우저: %s 에서 %s 를 못 찾음", url, wait_selector)
            page.wait_for_timeout(wait_ms)
            # 화면 안의 iframe(영천·상주 복지관 첫 화면) 내용도 함께 넣는다
            html = page.content()
            for frame in page.frames[1:]:
                try:
                    html += f"\n<!-- frame {frame.url} -->\n" + frame.content()
                except Exception:  # noqa: BLE001
                    pass
            return Rendered(page.url, html.encode("utf-8"), resp.status if resp else 200)
        finally:
            page.close()

    def close(self):
        for obj, method in ((self._context, "close"), (self._browser, "close"), (self._pw, "stop")):
            if obj is not None:
                try:
                    getattr(obj, method)()
                except Exception:  # noqa: BLE001
                    pass
        self._pw = self._browser = self._context = None


_shared: Browser | None = None


def shared_browser() -> Browser:
    global _shared
    if _shared is None:
        _shared = Browser()
    return _shared
