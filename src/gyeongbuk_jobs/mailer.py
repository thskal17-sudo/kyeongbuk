"""메일 발송 (Gmail SMTP + 앱 비밀번호 기본).

환경변수
    SMTP_USER          보내는 계정 (예: someone@gmail.com)
    SMTP_APP_PASSWORD  앱 비밀번호 (Gmail: 2단계 인증 후 발급)
    MAIL_TO            받는 주소, 여러 명이면 쉼표로 구분 (없으면 SMTP_USER)
    SMTP_HOST          기본 smtp.gmail.com
    SMTP_PORT          기본 465 (SSL). 587 이면 STARTTLS
"""
from __future__ import annotations

import os
import re
import smtplib
import ssl
from dataclasses import dataclass
from collections import Counter
from datetime import date, datetime
from email.message import EmailMessage
from html import escape
from pathlib import Path

from .dates import dday_label
from .models import PC_WAITING, Posting, SourceResult

WEEKDAYS = "월화수목금토일"
XLSX_MIME = ("application", "vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@dataclass
class MailConfig:
    user: str
    password: str
    to: list[str]
    host: str = "smtp.gmail.com"
    port: int = 465

    @classmethod
    def from_env(cls) -> "MailConfig":
        user = os.environ.get("SMTP_USER", "").strip()
        password = os.environ.get("SMTP_APP_PASSWORD", "").replace(" ", "")
        if not user or not password:
            raise RuntimeError("메일 설정이 없습니다: SMTP_USER, SMTP_APP_PASSWORD 환경변수(GitHub Secrets)를 등록하세요.")
        to = [a.strip() for a in os.environ.get("MAIL_TO", user).split(",") if a.strip()]
        return cls(
            user=user,
            password=password,
            to=to,
            host=os.environ.get("SMTP_HOST", "smtp.gmail.com"),
            port=int(os.environ.get("SMTP_PORT", "465")),
        )


def subject_line(today: date, new_count: int, soon_count: int, *, catch_up: bool = False) -> str:
    day = f"{today.month}/{today.day}({WEEKDAYS[today.weekday()]})"
    if catch_up:
        return f"[경북 강사구인] {day} 보충 신규 {new_count}건"
    return f"[경북 강사구인] {day} 신규 {new_count}건 · 마감임박 {soon_count}건"


def short_name(name: str) -> str:
    """'나라일터 모집공고 (기관명에 '경상북도' 포함)' → '나라일터 모집공고' (끝의 괄호 설명을 뺌)."""
    return re.sub(r"\s+\([^()]*\)$", "", name)


NAVY = "#1f3a5f"
ORANGE = "#f08a24"
LINE = "#e5e7eb"
MUTED = "#6b7280"
BG = "#f4f5f7"
DDAY_COLORS = {1: "#e03131", 2: "#f76707", 3: "#f59f00"}  # D-1 빨강 · D-2 주황 · D-3 노랑 (D-day 는 빨강)
FONT = "'Malgun Gothic','Apple SD Gothic Neo',sans-serif"


def html_body(
    today: date,
    new: list[Posting],
    closing_soon: list[Posting],
    active_count: int,
    results: list[SourceResult],
    limit: int = 30,
    *,
    catch_up: bool = False,
    attachment_note: str = "전체 목록은 첨부 엑셀을 확인하세요.",
    active: list[Posting] | None = None,
    collected_at: datetime | None = None,
) -> str:
    """데일리 리포트 형식의 메일 본문 (메일 프로그램에서 깨지지 않게 표 + 인라인 스타일만 쓴다)."""
    when = collected_at or datetime.combine(today, datetime.min.time())
    ampm = "오전" if when.hour < 12 else "오후"
    day = f"{today.year}년 {today.month}월 {today.day}일 ({WEEKDAYS[today.weekday()]})"
    title = "경북 강사 공고 데일리 리포트" + (" · 보충" if catch_up else "")
    soon3 = [p for p in closing_soon if p.deadline is not None and 0 <= (p.deadline - today).days <= 3]

    blocks = [_header(title, f"{day} {ampm} 수집" if collected_at else f"{day} 수집")]
    if catch_up:
        blocks.append(_cards([("신규 공고", len(new))]))
        blocks.append(_section("다시 읽은 사이트", _p(
            f"앞선 수집 때 접속되지 않은 사이트 {len(results)}곳을 다른 수집 서버에서 다시 읽어"
            f" 새로 찾은 공고 <b>{len(new)}</b>건입니다.")))
    else:
        blocks.append(_cards([("신규 공고", len(new)), ("모집 중 공고", active_count), ("3일 내 마감", len(soon3))]))
    blocks.append(_section("신규 공고", _new_table(new, today, limit), icon="★"))
    if not catch_up:
        blocks.append(_section("3일 안에 마감", _soon_list(soon3, today), icon="⏰"))
        if active:
            blocks.append(_section(f"모집 중 공고 {len(active)}건 한눈에 보기", _charts(active), icon="▮"))
        blocks.append(_section("수집 현황", _status_table(results), icon="▤"))
    blocks.append(_notes(results, attachment_note))
    blocks.append(
        f"<tr><td style='padding:16px;text-align:center;color:{MUTED};font-size:11px'>"
        "강사잇다 · 경북 강사 공고 데일리 리포트 · GitHub Actions 에서 매일 자동 발송</td></tr>"
    )
    return (
        f"<div style=\"background:{BG};padding:16px 0;font-family:{FONT};color:#222\">"
        "<table role='presentation' width='100%' cellspacing='0' cellpadding='0' "
        "style='max-width:640px;margin:0 auto;background:#fff;border-collapse:collapse'>"
        + "".join(blocks)
        + "</table></div>"
    )


def _p(html: str) -> str:
    return f"<p style='margin:0;font-size:13px;line-height:1.6'>{html}</p>"


def _header(title: str, sub: str) -> str:
    return (
        f"<tr><td style='background:#fff;padding:22px 16px 14px;text-align:center;border-top:4px solid {NAVY}'>"
        f"<div style='font-size:11px;color:{ORANGE};letter-spacing:1px'>강사잇다 · DAILY REPORT</div>"
        f"<div style='font-size:21px;font-weight:bold;color:{NAVY};margin-top:6px'>{escape(title)}</div>"
        f"<div style='font-size:12px;color:{MUTED};margin-top:4px'>{escape(sub)}</div></td></tr>"
    )


def _cards(cards: list[tuple[str, int]]) -> str:
    width = 100 // len(cards)
    cells = "".join(
        f"<td width='{width}%' style='padding:0 4px'>"
        f"<div style='border:1px solid {LINE};border-radius:6px;padding:10px 12px'>"
        f"<div style='font-size:11px;color:{MUTED}'>{escape(label)}</div>"
        f"<div style='font-size:22px;font-weight:bold;color:{ORANGE if i == 0 else NAVY}'>{n}"
        f"<span style='font-size:12px;font-weight:normal;color:{MUTED}'>건</span></div></div></td>"
        for i, (label, n) in enumerate(cards)
    )
    return (
        "<tr><td style='padding:4px 12px 8px'><table role='presentation' width='100%' cellspacing='0' "
        f"cellpadding='0'><tr>{cells}</tr></table></td></tr>"
    )


def _section(title: str, body: str, icon: str = "■") -> str:
    return (
        "<tr><td style='padding:10px 16px 4px'>"
        f"<div style='background:{NAVY};color:#fff;font-size:13px;font-weight:bold;padding:7px 10px;border-radius:4px'>"
        f"{escape(icon)} {escape(title)}</div>"
        f"<div style='padding:8px 2px 4px'>{body}</div></td></tr>"
    )


def _deadline_text(p: Posting, today: date) -> str:
    if p.deadline is None:
        return "원문 확인"
    return f"{p.deadline.month}/{p.deadline.day}"


def _new_table(postings: list[Posting], today: date, limit: int) -> str:
    if not postings:
        return _p(f"<span style='color:{MUTED}'>오늘 새로 올라온 강사 공고가 없습니다.</span>")
    th = f"style='text-align:left;font-size:11px;color:{MUTED};padding:5px 4px;border-bottom:2px solid {NAVY}'"
    td = f"style='font-size:12px;padding:6px 4px;border-bottom:1px solid {LINE};vertical-align:top'"
    rows = "".join(
        "<tr>"
        f"<td {td}>{escape(p.org_name or p.org_type)}</td>"
        f"<td {td}><a href='{escape(p.url, quote=True)}' style='color:#1d4ed8;text-decoration:none'>{escape(p.title)}</a></td>"
        f"<td {td} nowrap>{escape(p.district or '-')}</td>"
        f"<td {td} nowrap>{escape(_deadline_text(p, today))}</td>"
        "</tr>"
        for p in postings[:limit]
    )
    more = _p(f"<span style='color:{MUTED}'>…외 {len(postings) - limit}건 (첨부 엑셀 참고)</span>") if len(postings) > limit else ""
    return (
        "<table role='presentation' width='100%' cellspacing='0' cellpadding='0' style='border-collapse:collapse'>"
        f"<tr><th {th} width='26%'>기관</th><th {th}>공고명</th><th {th} width='13%'>지역</th><th {th} width='11%'>마감</th></tr>"
        + rows + "</table>" + more
    )


def _soon_list(postings: list[Posting], today: date, limit: int = 15) -> str:
    if not postings:
        return _p(f"<span style='color:{MUTED}'>3일 안에 마감되는 공고가 없습니다.</span>")
    rows = []
    for p in postings[:limit]:
        n = (p.deadline - today).days
        color = DDAY_COLORS.get(n, "#e03131")
        rows.append(
            "<tr>"
            f"<td width='44' style='padding:5px 4px;border-bottom:1px solid {LINE}'>"
            f"<span style='display:inline-block;background:{color};color:#fff;font-size:11px;font-weight:bold;"
            f"padding:2px 6px;border-radius:10px'>{escape(dday_label(p.deadline, today))}</span></td>"
            f"<td style='font-size:12px;padding:5px 4px;border-bottom:1px solid {LINE}'>"
            f"<span style='color:{MUTED}'>{escape(p.org_name or p.org_type)}</span> · "
            f"<a href='{escape(p.url, quote=True)}' style='color:#1d4ed8;text-decoration:none'>{escape(p.title)}</a></td>"
            f"<td width='40' nowrap style='font-size:12px;color:{MUTED};padding:5px 4px;border-bottom:1px solid {LINE};"
            f"text-align:right'>{p.deadline.month}/{p.deadline.day}</td></tr>"
        )
    more = _p(f"<span style='color:{MUTED}'>…외 {len(postings) - limit}건 (첨부 엑셀 참고)</span>") if len(postings) > limit else ""
    return (
        "<table role='presentation' width='100%' cellspacing='0' cellpadding='0' style='border-collapse:collapse'>"
        + "".join(rows) + "</table>" + more
    )


def _bars(title: str, counts: list[tuple[str, int]], color: str, top: int = 8) -> str:
    counts = counts[:top]
    peak = max((n for _, n in counts), default=1) or 1
    rows = "".join(
        "<tr>"
        f"<td width='34%' style='font-size:11px;padding:3px 4px;white-space:nowrap'>{escape(name)}</td>"
        "<td style='padding:3px 0'>"
        f"<div style='background:{color};height:10px;width:{max(4, round(n * 100 / peak))}%;border-radius:2px'></div></td>"
        f"<td width='24' style='font-size:11px;padding:3px 4px;text-align:right'>{n}</td></tr>"
        for name, n in counts
    )
    return (
        f"<div style='font-size:12px;font-weight:bold;color:{NAVY};margin-bottom:4px'>{escape(title)}</div>"
        f"<table role='presentation' width='100%' cellspacing='0' cellpadding='0'>{rows}</table>"
    )


def _charts(active: list[Posting]) -> str:
    regions = Counter(p.district or "기타" for p in active).most_common()
    kinds = Counter(p.org_type or "기타" for p in active).most_common()
    return (
        "<table role='presentation' width='100%' cellspacing='0' cellpadding='0'><tr>"
        f"<td width='50%' style='vertical-align:top;padding-right:8px'>{_bars('지역별', regions, NAVY)}</td>"
        f"<td width='50%' style='vertical-align:top;padding-left:8px'>{_bars('기관 유형별', kinds, ORANGE)}</td>"
        "</tr></table>"
    )


def _status_table(results: list[SourceResult]) -> str:
    groups: dict[str, list[SourceResult]] = {}
    for r in results:
        groups.setdefault(r.org_type or "기타", []).append(r)
    th = f"style='font-size:11px;color:{MUTED};padding:5px 4px;border-bottom:2px solid {NAVY}'"
    td = f"style='font-size:12px;padding:5px 4px;border-bottom:1px solid {LINE}'"
    num = f"style='font-size:12px;padding:5px 4px;border-bottom:1px solid {LINE};text-align:right'"
    rows = []
    for name, rs in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        ok = sum(1 for r in rs if r.state == "정상")
        fresh = sum(r.new for r in rs)
        fresh_html = f"<b style='color:{ORANGE}'>{fresh}</b>" if fresh else "0"
        rows.append(
            f"<tr><td {td}>{escape(name)}</td><td {num}>{len(rs)}</td><td {num}>{ok}</td>"
            f"<td {num}>{fresh_html}</td></tr>"
        )
    total_ok = sum(1 for r in results if r.state == "정상")
    rows.append(
        f"<tr style='background:{BG};font-weight:bold'><td {td}>합계</td><td {num}>{len(results)}</td>"
        f"<td {num}>{total_ok}</td><td {num}>{sum(r.new for r in results)}</td></tr>"
    )
    return (
        "<table role='presentation' width='100%' cellspacing='0' cellpadding='0' style='border-collapse:collapse'>"
        f"<tr><th {th} align='left'>구분</th><th {th} align='right'>수집처</th><th {th} align='right'>정상</th>"
        f"<th {th} align='right'>신규</th></tr>" + "".join(rows) + "</table>"
    )


def _notes(results: list[SourceResult], attachment_note: str) -> str:
    problems = [r for r in results if r.is_problem]
    pc_off = [r for r in results if r.state == PC_WAITING]
    unreachable = [r for r in results if r.is_unreachable and r.state != PC_WAITING]
    items = [escape(attachment_note)]
    if problems:
        detail = "".join(f"<br>· {escape(short_name(r.name))}: {escape(r.error[:200])}" for r in problems)
        items.append(
            f"<b style='color:#c92a2a'>⚠ 확인이 필요한 사이트 {len(problems)}곳</b>"
            f" (사이트 개편 등으로 공고를 놓쳤을 수 있음){detail}"
        )
    if unreachable:
        names = " · ".join(escape(short_name(r.name)) for r in unreachable)
        items.append(
            f"<b>접속 안 된 사이트 {len(unreachable)}곳</b> — 수집 서버(해외)의 접속을 막거나 일시 장애인 곳입니다."
            f" 다른 서버와 다음 실행에서 다시 수집하므로 따로 할 일은 없습니다.<br>{names}"
        )
    if pc_off:
        names = " · ".join(escape(short_name(r.name)) for r in pc_off)
        items.append(
            f"<b>한국 PC 미실행 {len(pc_off)}곳</b> — 해외 접속을 막아 한국 PC(자체 실행기)가 읽는 사이트인데,"
            f" 최근 수집 기록이 없습니다. PC와 실행기(actions-runner)가 켜져 있는지 확인하세요.<br>{names}"
        )
    lis = "".join(f"<li style='margin:3px 0'>{i}</li>" for i in items)
    return (
        "<tr><td style='padding:12px 16px'>"
        f"<div style='background:#fff7ed;border:1px solid #fed7aa;border-radius:6px;padding:10px 12px;font-size:12px;line-height:1.6'>"
        f"<b style='color:{ORANGE}'>유념해 주세요</b>"
        f"<ul style='margin:4px 0 0;padding-left:18px'>{lis}</ul></div></td></tr>"
    )


def text_body(today: date, new: list[Posting], attachment_note: str = "전체 목록은 첨부 엑셀을 확인하세요.") -> str:
    lines = [f"경북 강사 구인공고 {today.isoformat()} - 신규 {len(new)}건", ""]
    for p in new:
        lines.append(f"- [{dday_label(p.deadline, today)}] {p.org_name} | {p.title}\n  {p.url}")
    lines.append("\n" + attachment_note)
    return "\n".join(lines)


def build_message(cfg: MailConfig, subject: str, html: str, text: str, attachment: Path | None) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg.user
    msg["To"] = ", ".join(cfg.to)
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    if attachment is not None:
        msg.add_attachment(
            attachment.read_bytes(), maintype=XLSX_MIME[0], subtype=XLSX_MIME[1], filename=attachment.name
        )
    return msg


def send(cfg: MailConfig, msg: EmailMessage) -> None:
    context = ssl.create_default_context()
    if cfg.port == 465:
        with smtplib.SMTP_SSL(cfg.host, cfg.port, context=context, timeout=60) as smtp:
            smtp.login(cfg.user, cfg.password)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(cfg.host, cfg.port, timeout=60) as smtp:
            smtp.starttls(context=context)
            smtp.login(cfg.user, cfg.password)
            smtp.send_message(msg)
