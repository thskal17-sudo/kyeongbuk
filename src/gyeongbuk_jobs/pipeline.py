"""하루 1회 실행 흐름: 수집 → 판별·분류 → 저장(신규 판정) → 엑셀 → 메일."""
from __future__ import annotations

import logging
import signal
import threading
import time
from contextlib import contextmanager
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

from .attachments import extract_text, find_attachments
from .body import body_text, notice_excerpt
from .classify import categorize, judge
from .collectors import COLLECTORS, NotConfigured
from .config import DEFAULT_CONFIG_DIR, Rules, Source, load_rules, load_settings, source_rules
from .dates import extract_deadline, first_period_end
from .detail import extends, full_title, looks_truncated, page_text
from .gangsaitda import TEMPLATE_NAME, build_gangsaitda
from .http import FirewallBlocked, HostUnreachable, Http, is_connect_failure
from .jobinfo import INFO_VERSION, extract_info
from .matching import finished_by
from .mailer import MailConfig, build_message, html_body, send, subject_line, text_body
from .models import PC_WAITING, Posting, SourceResult, now_kst
from .report_excel import build_report, sort_key
from .storage import Store

log = logging.getLogger(__name__)


@dataclass
class RunOutcome:
    today: date
    results: list[SourceResult]
    new: list[Posting]
    closing_soon: list[Posting]
    active: list[Posting]
    report_path: Path
    mailed: bool = False
    source_names: dict[str, str] = field(default_factory=dict)
    upload_path: Path | None = None  # 메일에 붙이는 강사잇다 양식 (마감 전 공고 전부)


def is_korea_only(src: Source) -> bool:
    """해외 접속을 막아 한국 PC(자체 실행기)에서만 읽는 소스 (sources.yaml 의 korea_only: true)."""
    return bool(src.options.get("korea_only"))


def is_korea_backup(src: Source) -> bool:
    """GitHub 서버가 국내 중계(KR_PROXY_URL)로 읽고, 한국 PC 도 매일 함께 읽어 두는 소스 (korea_backup: true).

    중계 서버가 꺼진 날 GitHub 서버가 접속하지 못하면 한국 PC 가 읽어 둔 결과로 바로 바꾼다.
    """
    return bool(src.options.get("korea_backup"))


def select_sources(
    sources: list[Source], only: list[str] | None, max_phase: int, korea: bool = False
) -> list[Source]:
    """수집할 소스. 기본(GitHub 서버)은 한국 PC 담당을 빼고, korea=True(한국 PC)면 그것과 예비(korea_backup)만."""
    if only:
        unknown = set(only) - {s.id for s in sources}
        if unknown:
            raise ValueError(f"알 수 없는 소스 id: {sorted(unknown)}")
        return [s for s in sources if s.id in only]
    picked = [s for s in sources if s.enabled and s.phase <= max_phase]
    if korea:
        return [s for s in picked if is_korea_only(s) or is_korea_backup(s)]
    return [s for s in picked if not is_korea_only(s)]


UNREACHABLE = "접속불가"


def blocked_on_github(github_db: Path | None, sources: list[Source], now: datetime, days: int = 2) -> list[Source]:
    """GitHub 서버에서 최근 서로 다른 날 days 번 연속 접속하지 못한 소스 (한국 PC 가 대신 읽어 볼 곳).

    시·군 누리집이 새로 해외 접속을 막기 시작하면(웹 방화벽 차단 화면·응답 없음) 사람이 sources.yaml 에
    korea_only 를 달기 전까지 그 게시판 공고가 빠진다. 그 사이를 한국 PC 가 자동으로 메운다.
    """
    if github_db is None or not github_db.exists():
        return []
    store = Store(github_db)
    try:
        picked = []
        for src in sources:
            if is_korea_only(src) or is_korea_backup(src) or not src.enabled:
                continue
            rows = store.conn.execute(
                "SELECT run_at, state FROM source_runs WHERE source_id = ? ORDER BY run_at DESC LIMIT 12", (src.id,)
            ).fetchall()
            by_day: dict[str, str] = {}
            for row in rows:  # 날마다 그날 마지막 기록 (보충 실행이 같은 날 다시 시도한 결과 포함)
                by_day.setdefault(row["run_at"][:10], row["state"])
            recent = list(by_day.values())[:days]
            if len(recent) == days and all(state == UNREACHABLE for state in recent):
                picked.append(src)
        return picked
    finally:
        store.close()


def import_korea(
    store: Store, korea_db: Path, sources: list[Source], now: datetime, max_age_hours: float = 36
) -> list[SourceResult]:
    """한국 PC 가 따로 수집해 둔 DB(korea_db)에서 공고와 수집 상태를 가져온다.

    한국 PC 가 같은 판별·상세·첨부 읽기를 다 해 두므로 여기서는 옮기기만 한다. 최근 max_age_hours 안의
    수집 기록이 없는 소스는 'PC미실행'으로 표시한다 (메일의 회색 상자, GitHub 서버에서 다시 수집하지 않음).
    """
    results = []
    korea = Store(korea_db) if korea_db.exists() else None
    try:
        runs = korea.latest_runs([s.id for s in sources]) if korea else {}
        by_source: dict[str, list[Posting]] = {}
        for p in korea.postings_of([s.id for s in sources]) if korea else []:
            by_source.setdefault(p.source_id, []).append(p)
    finally:
        if korea:
            korea.close()
    for src in sources:
        result = SourceResult(src.id, src.name, src.org_type, src.url or "", relayed=True)
        row = runs.get(src.id)
        ran_at = datetime.fromisoformat(row["run_at"]) if row else None
        if ran_at is None or (now - ran_at).total_seconds() > max_age_hours * 3600:
            result.state = PC_WAITING
            result.error = (
                f"한국 PC 의 마지막 수집이 {ran_at:%m/%d %H:%M} (PC가 꺼져 있었거나 실행기가 멈춤)"
                if ran_at else "한국 PC 수집 기록 없음 (실행기 설치 전이거나 PC가 꺼져 있음)"
            )
        else:
            result.state, result.fetched, result.matched, result.error = (
                row["state"], row["fetched"], row["matched"], row["error"] or "",
            )
        for p in by_source.get(src.id, []):
            if store.upsert(p, now):
                result.new += 1
            if p.info and store.detail_state(p.uid)[1] is None:
                store.set_info(p.uid, p.info)
        results.append(result)
    return results


class SourceTimeout(BaseException):
    """게시판 하나에서 너무 오래 멈춤 (서버가 글자를 아주 천천히 흘려보내거나 첨부 해석이 끝나지 않는 등).

    상세·첨부 읽기의 'except Exception' 에 삼켜지지 않도록 BaseException 으로 둔다."""


@contextmanager
def source_deadline(seconds: float):
    """게시판 하나를 seconds 초 안에 끝내게 한다. 넘기면 SourceTimeout.

    2026-12-10 경주시종합사회복지관에서 수집이 멈춰 30분 작업 제한에 걸려 세 번 다 메일이 나가지 않았다.
    요청마다 시간 제한이 있어도 막히는 곳이 있어 게시판 단위로 한 번 더 막는다.
    SIGALRM 이 있는 곳(GitHub 리눅스 서버)의 주 스레드에서만 걸고, 없으면(Windows 한국 PC) 그냥 돈다.
    """
    if seconds <= 0 or not hasattr(signal, "SIGALRM") or threading.current_thread() is not threading.main_thread():
        yield
        return

    def _expired(signum, frame):
        raise SourceTimeout(f"게시판 하나에서 {seconds / 60:.0f}분 넘게 멈춰 건너뜀")

    previous = signal.signal(signal.SIGALRM, _expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def collect_all(
    sources: list[Source],
    rules: Rules,
    store: Store,
    http: Http,
    now: datetime,
    detail_limit: int = 250,
    time_limit: float = 20 * 60,
    clock: Callable[[], float] = time.monotonic,
    source_limit: float = 4 * 60,
) -> list[SourceResult]:
    """모든 소스를 수집한다. 실패(오류·0건)한 소스는 끝에서 한 번 더 시도한다 (관공서 서버의 일시 장애 대비).

    접속이 안 되는 서버가 많은 날에도 메일은 나가야 하므로(작업 제한 30분), 수집이 time_limit 초를
    넘으면 남은 소스는 건너뛰고 재시도도 하지 않는다.
    """
    started = clock()
    budget = {"details": detail_limit}

    def out_of_time() -> bool:
        return clock() - started > time_limit

    results = []
    for src in sources:
        if out_of_time():
            result = SourceResult(src.id, src.name, src.org_type, src.url or "")
            result.state, result.error = "시간초과", f"수집 시간 {time_limit / 60:.0f}분을 넘겨 건너뜀"
            results.append(result)
        else:
            results.append(_collect_guarded(src, rules, store, http, now, budget, source_limit))

    retry = [i for i, r in enumerate(results) if r.state in ("오류", "0건", "접속불가")]
    if retry and not out_of_time():
        http.forget_unreachable()  # 앞에서 접속 실패한 서버도 한 번은 다시 기다려 본다
    for i in retry:
        if out_of_time():
            log.warning("수집 시간 %.0f분을 넘겨 나머지 재시도는 건너뜀", time_limit / 60)
            break
        log.info("다시 시도: %s (%s)", sources[i].name, results[i].error)
        results[i] = _collect_guarded(sources[i], rules, store, http, now, budget, source_limit)
    return results


def _collect_guarded(
    src: Source, rules: Rules, store: Store, http: Http, now: datetime, budget: dict[str, int], limit: float
) -> SourceResult:
    try:
        with source_deadline(limit):
            return _collect_source(src, rules, store, http, now, budget)
    except SourceTimeout as exc:
        log.warning("수집 멈춤 %s: %s", src.id, exc)
        result = SourceResult(src.id, src.name, src.org_type, src.url or "")
        result.state, result.error = "시간초과", str(exc)
        return result


def describe_failure(exc: Exception) -> tuple[str, str]:
    """수집 실패를 메일·엑셀에 보일 상태와 짧은 설명으로 바꾼다 (자세한 오류는 실행 로그에 남음)."""
    if isinstance(exc, HostUnreachable):
        return "접속불가", "같은 서버가 앞서 응답하지 않아 건너뜀"
    if isinstance(exc, FirewallBlocked):
        return "접속불가", "웹 방화벽 차단 화면 (해외 접속 차단)"
    if isinstance(exc, requests.exceptions.ConnectionError) and is_connect_failure(exc):
        return "접속불가", "서버가 응답하지 않음 (해외 접속 차단 또는 일시 장애)"
    if isinstance(exc, requests.exceptions.HTTPError) and exc.response is not None:
        return "오류", f"서버가 오류 응답을 보냄 (HTTP {exc.response.status_code})"
    if isinstance(exc, requests.exceptions.Timeout):
        return "오류", "서버 응답이 너무 느림"
    if isinstance(exc, requests.exceptions.SSLError):
        return "오류", "보안 연결(인증서) 실패"
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "오류", "연결이 도중에 끊김"
    return "오류", f"목록을 읽다가 오류 ({type(exc).__name__}: {exc})"[:200]


def _collect_source(
    src: Source, rules: Rules, store: Store, http: Http, now: datetime, budget: dict[str, int]
) -> SourceResult:
    today = now.date()
    rules = source_rules(rules, src)
    result = SourceResult(src.id, src.name, src.org_type, src.url or "")
    collector_cls = COLLECTORS.get(src.collector)
    if collector_cls is None:
        result.state, result.error = "미구현", f"수집기 '{src.collector}' 는 다음 단계에서 구현 예정"
        return result
    if not src.url and not src.collector.endswith("_api"):
        result.state, result.error = "설정필요", "url 없음"
        return result
    if src.url and any(src.options.get(k) for k in ("legacy_tls", "short_headers", "kr_relay")):
        http.setup_host(src.url, src.options)
    collector = collector_cls(src, http, today)
    log.info("수집: %s", src.name)
    try:
        items = collector.collect()
    except NotConfigured as exc:
        result.state, result.error = "설정필요", str(exc)
        return result
    except Exception as exc:  # noqa: BLE001 - 한 소스 실패가 전체를 멈추지 않게 한다
        log.warning("수집 실패 %s: %s", src.id, exc)
        log.debug("상세", exc_info=True)
        result.state, result.error = describe_failure(exc)
        return result

    result.fetched = len(items)
    result.samples = [p.title for p in items[:3]]
    if not items and src.collector.endswith("_api"):
        return result  # 공식 API 는 조건에 맞는 공고가 없으면 빈 목록을 준다 (고용24 공공기관 강사 공고 0건 등). 고장이 아님
    if not items:
        result.state, result.error = "0건", "목록에서 글을 하나도 읽지 못함 (서버 일시 장애 또는 사이트 구조 변경. 며칠 계속되면 확인 필요)"
        return result

    truncated_board = bool(src.options.get("truncated_titles"))
    result_notices: list[Posting] = []
    for p in items:
        soup, tried = None, False
        if p.detail_url and (truncated_board or looks_truncated(p.title)):
            known = store.title_of(p.uid)
            if known and extends(known, p.title):
                p.title = known  # 전에 상세 페이지에서 받아 둔 전체 제목
            elif (
                not known
                and judge(p.title, rules, src.keyword_filter, p.label) is not None
                and worth_detail(p, today, rules)
                and budget["details"] > 0
            ):
                budget["details"] -= 1
                soup, tried = _fetch_detail(collector, p), True
                if soup is not None:
                    p.title = full_title(soup, p.title) or p.title

        status = judge(p.title, rules, src.keyword_filter, p.label, keep_results=True)
        if status is None:
            if store.detail_state(p.uid)[2] == "모집중":
                store.mark_closed(p.uid)  # 걸러내는 말이 늘어 더는 강사 공고가 아닌 글 ('보강사업' 입찰 등)
                log.info("강사 공고 아님(규칙 변경) %s", p.title)
            continue
        if status == "결과공고":
            result_notices.append(p)
            if not rules.keep_result_notices:
                continue
        p.status = status
        p.category = categorize(f"{p.title} {p.label}", p.org_name, rules)
        result.matched += 1
        is_new = store.upsert(p, now)
        if is_new:
            result.new += 1
        if not (p.detail_url and worth_detail(p, today, rules)):
            continue
        deadline, info, stored_status = store.detail_state(p.uid)
        # 강사잇다 양식용: 마감 전 모집공고는 공고문을 한 번 읽어 수업 일정·대상 등을 찾아 둔다
        stale = info is None or info.get("v") != INFO_VERSION
        # 처음 본 글, 또는 (찾는 방법이 바뀌거나 전에 못 읽어) 공고문을 다시 읽는 글은 마감일도 다시 찾는다
        need_deadline = deadline is None and (is_new or stale)
        need_info = stored_status == "모집중" and stale and (deadline is None or deadline >= today)
        if not (need_deadline or need_info):
            continue
        if not tried and budget["details"] > 0:
            budget["details"] -= 1
            soup, tried = _fetch_detail(collector, p), True
        if soup is None:
            continue  # 못 읽었으면 정보는 비워 두고 다음 실행 때 다시
        notice: str | None = None
        notice_read = False
        if need_deadline:
            deadline = extract_deadline(page_text(soup), today, anywhere=False)
            if deadline is None:
                notice, notice_read = _attachment_text(collector, soup, p, budget), True
                deadline = _deadline_in_notice(notice, today, p)
            if deadline:
                store.set_deadline(p.uid, deadline)
        if need_info and (deadline is None or deadline >= today):
            if looks_truncated(p.title):  # 전에 잘린 채 저장된 제목도 이참에 전체로
                full = full_title(soup, p.title)
                if full:
                    p.title = full
                    store.set_title(p.uid, full)
            if not notice_read:
                notice = _attachment_text(collector, soup, p, budget)
            info = extract_info(notice, soup.get_text("\n"))
            # 강사잇다 '상세 내용': 상세 페이지 본문, 본문 없이 첨부만 올린 글이면 첨부 공고문 글 (body.py)
            body = body_text(soup, p.title) or notice_excerpt(notice)
            if body:
                info["body"] = body
            store.set_info(p.uid, {**info, "v": INFO_VERSION})
            log.info("공고문 정보 %s → %s", p.title, info or "못 찾음")

    if result_notices:
        close_finished(store, src.id, result_notices, today)
    revisit_missing_deadlines(collector, store, rules, today, {p.uid for p in items}, budget)
    return result


def revisit_missing_deadlines(collector, store: Store, rules: Rules, today: date, listed: set[str], budget: dict[str, int], limit: int = 20) -> None:
    """목록에서 밀려난 최근 공고 중 마감일을 아직 못 찾은 글을 상세 주소로 다시 찾아본다.

    처음 볼 때 첨부 공고문을 못 읽었거나(경북교육청), 서버가 잠시 안 됐던 글이 목록 2쪽으로 넘어가면
    다시 볼 기회가 없어 '보류'로 남는다. 글 수가 적고(마감일 없는 최근 글) 상세 읽기 한도 안에서만 돈다.
    """
    src = collector.source
    since = today - timedelta(days=rules.new_max_age_days)
    pending = [p for p in store.open_postings(src.id, since=since) if p.deadline is None and p.uid not in listed and p.url]
    for p in pending[:limit]:
        if judge(p.title, rules, src.keyword_filter, "") is None:
            store.mark_closed(p.uid)  # 걸러내는 말이 늘어 더는 강사 공고가 아닌 글 ('보강사업' 입찰 등)
            log.info("강사 공고 아님(규칙 변경) %s", p.title)
            continue
        if budget["details"] <= 0:
            return
        budget["details"] -= 1
        p.detail_url = p.url if src.options.get("detail_get", True) else None
        soup = _fetch_detail(collector, p)
        if soup is None:
            continue
        deadline = extract_deadline(page_text(soup), today, anywhere=False)
        if deadline is None:
            deadline = _deadline_in_notice(_attachment_text(collector, soup, p, budget), today, p)
        if deadline:
            store.set_deadline(p.uid, deadline)
            log.info("목록에서 밀려난 글 마감일 %s → %s", p.title, deadline)


def close_finished(store: Store, source_id: str, result_notices: list[Posting], today: date) -> list[Posting]:
    """같은 게시판에 나중에 결과공고가 올라온 모집공고를 '모집 끝'으로 닫는다."""
    closed = []
    for recruit in store.open_postings(source_id, since=today - timedelta(days=120)):
        res = finished_by(recruit, result_notices)
        if res is not None:
            store.mark_closed(recruit.uid)
            closed.append(recruit)
            log.info("모집 끝(결과공고): %s ← %s", recruit.title, res.title)
    return closed


def _fetch_detail(collector, p: Posting):
    try:
        return collector.fetch_detail(p)
    except Exception as exc:  # noqa: BLE001 - 상세는 보조 정보라 실패해도 진행
        log.info("상세 페이지 실패 %s: %s", p.detail_url, exc)
        return None


def _attachment_text(collector, soup, p: Posting, budget: dict[str, int]) -> str | None:
    """상세 페이지의 첨부 공고문(HWP/HWPX/PDF) 글자. 첨부가 없거나 읽지 못하면 None (내려받으면 budget 1 사용)."""
    found = find_attachments(soup, p.detail_url or "", collector.source.options.get("attachment_template"))
    if not found or budget["details"] <= 0:
        return None
    budget["details"] -= 1
    att = found[0]
    try:
        text = extract_text(collector.http.get(att.url).content)
    except Exception as exc:  # noqa: BLE001 - 첨부는 보조 정보라 실패해도 진행
        log.info("첨부 내려받기 실패 %s: %s", att.url, exc)
        return None
    log.info("첨부 %s → %s", att.name, f"글자 {len(text)}자" if text else "글자 없음")
    return text


def _deadline_in_notice(text: str | None, today: date, p: Posting) -> date | None:
    """본문에 마감일이 없을 때 첨부 공고문에서 찾는다 (표 모양 공고문은 첫 기간의 끝)."""
    if not text:
        return None
    deadline = extract_deadline(text, today, anywhere=False) or first_period_end(text, today, p.posted_date)
    log.info("첨부 공고문 마감일 %s → %s", p.title, deadline or "못 찾음")
    return deadline


def _template(config_dir: Path) -> Path:
    """강사잇다 양식 원본 (설정 폴더에 없으면 기본 설정 폴더의 것)."""
    path = config_dir / TEMPLATE_NAME
    return path if path.exists() else DEFAULT_CONFIG_DIR / TEMPLATE_NAME


def worth_detail(p: Posting, today: date, rules: Rules) -> bool:
    """상세 페이지를 열어 볼 만한가: 너무 오래돼서 어차피 신규로 안 보낼 글은 건너뛴다."""
    return p.posted_date is None or (today - p.posted_date).days <= rules.new_max_age_days


def is_fresh(p: Posting, today: date, rules: Rules) -> bool:
    """신규로 보낼 가치가 있는가: 마감 전이고 너무 오래된 글이 아님."""
    if p.deadline is not None and p.deadline < today:
        return False
    if p.posted_date is not None and (today - p.posted_date).days > rules.new_max_age_days:
        return False
    return True


def run(
    *,
    db_path: Path,
    out_dir: Path,
    send_mail: bool,
    config_dir: Path = DEFAULT_CONFIG_DIR,
    only: list[str] | None = None,
    max_phase: int | None = None,
    now: datetime | None = None,
    http: Http | None = None,
    catch_up: bool = False,
    korea: bool = False,
    korea_db: Path | None = None,
    github_db: Path | None = None,
) -> RunOutcome:
    """catch_up: 앞선 실행에서 접속 안 된 소스(only)를 다른 서버에서 다시 수집하는 보충 실행.
    새 공고가 있을 때만 '보충' 메일을 보낸다 (마감임박 목록은 앞선 메일에 이미 있음).
    korea: 한국 PC(자체 실행기)에서 해외 차단 소스(korea_only)만 수집해 db_path 에 저장한다 (메일 없음).
    korea_db: 한국 PC 가 저장해 둔 DB. 주면 그 소스들의 공고·상태를 가져와 함께 보낸다.
    github_db: (korea 일 때) GitHub 서버의 수집 기록. 거기서 이틀 넘게 접속 못 한 곳을 한국 PC 가 함께 읽는다."""
    settings = load_settings(config_dir)
    rules = load_rules(config_dir)
    now = now or now_kst()
    today = now.date()
    sources = select_sources(settings.sources, only, max_phase or settings.max_phase, korea=korea)
    if korea and not only:
        extra = blocked_on_github(github_db, settings.sources, now)
        if extra:
            log.info("GitHub 서버에서 이틀 넘게 접속하지 못해 함께 읽는 곳: %s", ", ".join(s.name for s in extra))
        sources += [s for s in extra if s.phase <= (max_phase or settings.max_phase)]
    source_names = {s.id: s.name for s in settings.sources}

    store = Store(db_path)
    try:
        results = collect_all(sources, rules, store, http or Http(), now)
        if korea_db is not None and not (korea or catch_up or only):
            relayed = [s for s in select_sources(settings.sources, None, max_phase or settings.max_phase, korea=True)
                       if is_korea_only(s)]
            results += import_korea(store, korea_db, relayed, now)
            # GitHub 서버에서 접속하지 못한 곳을 한국 PC 가 최근에 읽어 두었으면 그 결과로 바꾼다
            by_id = {s.id: s for s in sources}
            failed = [r.source_id for r in results if r.state == UNREACHABLE and not r.relayed and r.source_id in by_id]
            if failed:
                backups = import_korea(store, korea_db, [by_id[i] for i in failed], now)
                fresh = {b.source_id: b for b in backups if b.state not in (PC_WAITING, UNREACHABLE)}
                for b in fresh.values():
                    b.error = (b.error + " · " if b.error else "") + "GitHub 서버 접속 차단 → 한국 PC 가 대신 읽음"
                results = [fresh.get(r.source_id, r) if not r.relayed else r for r in results]
        store.log_runs(results, now)
        store.commit()

        pending = store.unreported()
        statuses = ("모집중", "결과공고") if rules.keep_result_notices else ("모집중",)
        new = sorted(
            (p for p in pending if p.status in statuses and is_fresh(p, today, rules)), key=lambda p: sort_key(p, today)
        )
        active = sorted(store.active(today, rules.active_max_age_days, statuses), key=lambda p: sort_key(p, today))
        closing_soon = [
            p for p in active if p.deadline is not None and 0 <= (p.deadline - today).days <= rules.closing_soon_days
        ]
        suffix = "_보충" if catch_up else ""
        # 수집현황까지 담은 보고서는 Actions 보관용, 메일에는 강사잇다 올리기 양식을 붙인다
        report_path = build_report(
            out_dir / f"경북_강사구인_{today.isoformat()}{suffix}.xlsx",
            today, new, closing_soon, active, results, source_names,
        )
        upload_path = build_gangsaitda(
            out_dir / f"강사잇다_경북_{today.isoformat()}{suffix}.xlsx", active, source_names, _template(config_dir)
        )
        outcome = RunOutcome(
            today, results, new, closing_soon, active, report_path, source_names=source_names, upload_path=upload_path
        )

        if send_mail and not korea and (new or not catch_up):
            held = sum(1 for p in active if p.deadline is None)
            note = f"첨부 파일은 강사잇다 올리기 양식입니다 (마감 전 공고 {len(active)}건" + (
                f", 그중 마감일을 찾지 못한 {held}건은 '보류' 표시)." if held else ")."
            )
            cfg = MailConfig.from_env()
            msg = build_message(
                cfg,
                subject_line(today, len(new), len(closing_soon), catch_up=catch_up),
                html_body(
                    today, new, [] if catch_up else closing_soon, len(active), results,
                    catch_up=catch_up, attachment_note=note, active=active, collected_at=now,
                ),
                text_body(today, new, note),
                upload_path,
            )
            send(cfg, msg)
            # 오래돼서 신규에서 뺀 글도 함께 '보냄' 처리해서 다음 날 다시 거르지 않게 한다
            store.mark_reported([p.uid for p in pending], now_kst())
            store.commit()
            outcome.mailed = True
        return outcome
    finally:
        store.close()
