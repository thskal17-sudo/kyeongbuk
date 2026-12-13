import shutil
from datetime import date, datetime
from pathlib import Path

import pytest
from openpyxl import load_workbook

from gyeongbuk_jobs import pipeline
from gyeongbuk_jobs.collectors import COLLECTORS, Collector
from gyeongbuk_jobs.models import KST, Posting

ROOT = Path(__file__).resolve().parent.parent

SOURCES_YAML = """
max_phase: 1
sources:
  - id: fake
    name: 가짜 게시판
    org_type: 교육청·학교
    district: 경북전체
    collector: fake
    url: https://example.org/list
    keyword_filter: true
    phase: 1
    enabled: true
  - id: broken
    name: 고장난 게시판
    org_type: 지자체
    collector: fake_broken
    url: https://example.org/broken
    phase: 1
    enabled: true
  - id: later
    name: 다음 단계 게시판
    collector: fake
    url: https://example.org/later
    phase: 2
    enabled: true
"""

POSTS = [
    # 신규·마감 전
    Posting("fake", "방과후 독서논술 강사 모집", "https://example.org/1", "1", "척과초등학교", deadline=date(2026, 10, 1)),
    # 마감임박
    Posting("fake", "수영 강사 모집", "https://example.org/2", "2", "부산시설공단", deadline=date(2026, 9, 28)),
    # 이미 마감 → 신규 아님
    Posting("fake", "늘봄 강사 모집", "https://example.org/3", "3", "남목초등학교", deadline=date(2026, 9, 20)),
    # 강사 공고 아님
    Posting("fake", "기간제 교원 채용", "https://example.org/4", "4", "대현중학교"),
]


class FakeCollector(Collector):
    def collect(self):
        return [Posting(**{**p.__dict__}) for p in POSTS]


class BrokenCollector(Collector):
    def collect(self):
        raise ConnectionError("접속 실패")


@pytest.fixture
def env(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    (config / "sources.yaml").write_text(SOURCES_YAML, encoding="utf-8")
    shutil.copy(ROOT / "config" / "keywords.yaml", config / "keywords.yaml")
    monkeypatch.setitem(COLLECTORS, "fake", FakeCollector)
    monkeypatch.setitem(COLLECTORS, "fake_broken", BrokenCollector)
    sent = []
    monkeypatch.setattr(pipeline, "send", lambda cfg, msg: sent.append(msg))
    monkeypatch.setenv("SMTP_USER", "me@example.org")
    monkeypatch.setenv("SMTP_APP_PASSWORD", "abcd efgh")
    return tmp_path, config, sent


NOW = datetime(2026, 9, 26, 7, 0, tzinfo=KST)


def run(tmp_path, config, send_mail, now=NOW):
    return pipeline.run(
        db_path=tmp_path / "db.sqlite", out_dir=tmp_path / "out", send_mail=send_mail, config_dir=config, now=now
    )


def test_run_builds_report_and_mails(env):
    tmp_path, config, sent = env
    outcome = run(tmp_path, config, send_mail=True)

    states = {r.source_id: r.state for r in outcome.results}
    assert states == {"fake": "정상", "broken": "오류"}  # phase 2 소스는 수집하지 않음
    assert [p.title for p in outcome.new] == ["수영 강사 모집", "방과후 독서논술 강사 모집"]  # 마감 빠른 순
    assert [p.title for p in outcome.closing_soon] == ["수영 강사 모집"]
    assert outcome.mailed and len(sent) == 1

    msg = sent[0]
    assert "신규 2건" in msg["Subject"] and "마감임박 1건" in msg["Subject"]
    # 메일에는 강사잇다 올리기 양식만 붙는다 (마감 전 공고 전부)
    [attachment] = list(msg.iter_attachments())
    assert attachment.get_filename() == "강사잇다_경북_2026-09-26.xlsx"
    assert "강사잇다 올리기 양식입니다 (마감 전 공고 2건)" in msg.get_body(("html",)).get_content()
    upload = load_workbook(outcome.upload_path)["공고"]
    assert [upload.cell(row=r, column=1).value for r in (2, 3)] == ["수영 강사 모집", "방과후 독서논술 강사 모집"]
    assert upload["D2"].value == "2026-09-28"

    wb = load_workbook(outcome.report_path)
    assert wb.sheetnames == ["신규 (2)", "마감임박 (1)", "진행중 전체 (2)", "수집현황"]
    ws = wb["신규 (2)"]
    assert ws["F2"].value == "수영 강사 모집"
    assert ws["F2"].hyperlink.target == "https://example.org/2"
    assert ws["I2"].value == "D-2"
    status = wb["수집현황"]
    assert status["C3"].value == "오류"


def test_second_run_has_no_new_after_mail(env):
    tmp_path, config, sent = env
    run(tmp_path, config, send_mail=True)
    outcome = run(tmp_path, config, send_mail=True, now=datetime(2026, 9, 27, 7, 0, tzinfo=KST))
    assert outcome.new == []
    assert len(sent) == 2  # 신규가 없어도 확인용 메일은 보냄


def test_unsent_postings_stay_new(env):
    # 메일을 보내지 않은(또는 실패한) 실행 뒤에는 다음 실행에서 다시 신규로 잡혀야 한다
    tmp_path, config, sent = env
    run(tmp_path, config, send_mail=False)
    outcome = run(tmp_path, config, send_mail=True)
    assert len(outcome.new) == 2


def test_missing_mail_settings_fail_loudly(env, monkeypatch):
    tmp_path, config, _ = env
    monkeypatch.delenv("SMTP_APP_PASSWORD")
    with pytest.raises(RuntimeError, match="SMTP_APP_PASSWORD"):
        run(tmp_path, config, send_mail=True)


class FlakyCollector(Collector):
    calls = 0

    def collect(self):
        FlakyCollector.calls += 1
        if FlakyCollector.calls == 1:
            raise ConnectionError("일시 장애")
        return [Posting(**{**p.__dict__}) for p in POSTS]


def test_failed_source_is_retried_once(env, monkeypatch):
    # 관공서 서버의 일시 장애: 처음 실패한 소스는 끝에서 한 번 더 시도한다
    tmp_path, config, _ = env
    FlakyCollector.calls = 0
    monkeypatch.setitem(COLLECTORS, "fake", FlakyCollector)
    outcome = run(tmp_path, config, send_mail=False)
    states = {r.source_id: r.state for r in outcome.results}
    assert states == {"fake": "정상", "broken": "오류"}
    assert FlakyCollector.calls == 2
    assert len(outcome.new) == 2


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class _RecordingHttp:
    def __init__(self):
        self.forgets = 0

    def forget_unreachable(self):
        self.forgets += 1


def _collect(tmp_path, config, clock, http):
    from gyeongbuk_jobs.config import load_rules, load_settings
    from gyeongbuk_jobs.storage import Store

    sources = pipeline.select_sources(load_settings(config).sources, None, 1)  # fake, broken
    store = Store(tmp_path / "db.sqlite")
    try:
        return pipeline.collect_all(sources, load_rules(config), store, http, NOW, time_limit=20 * 60, clock=clock)
    finally:
        store.close()


def test_retry_pass_forgets_unreachable_hosts(env):
    # 끝의 재시도에서는 앞에서 접속 실패한 서버도 한 번 더 기다려 본다
    tmp_path, config, _ = env
    http = _RecordingHttp()
    results = _collect(tmp_path, config, _Clock(), http)
    assert [r.state for r in results] == ["정상", "오류"]
    assert http.forgets == 1


def test_time_limit_skips_remaining_sources_and_retries(env, monkeypatch):
    # 접속 안 되는 서버가 많아 수집이 오래 걸리면 남은 소스·재시도를 건너뛰고 메일을 보낼 수 있게 한다
    tmp_path, config, _ = env
    clock = _Clock()
    broken_calls = []

    class SlowCollector(FakeCollector):
        def collect(self):
            clock.now += 25 * 60
            return super().collect()

    class CountingBroken(BrokenCollector):
        def collect(self):
            broken_calls.append(1)
            return super().collect()

    monkeypatch.setitem(COLLECTORS, "fake", SlowCollector)
    monkeypatch.setitem(COLLECTORS, "fake_broken", CountingBroken)
    http = _RecordingHttp()
    fake, broken = _collect(tmp_path, config, clock, http)

    assert fake.state == "정상"
    assert broken.state == "시간초과" and "20분을 넘겨 건너뜀" in broken.error
    assert broken.needs_other_server  # 보충 수집 대상
    assert broken_calls == [] and http.forgets == 0


# ─────────────────────────────── 실패 설명 · 보충 수집


def test_failure_descriptions_are_plain():
    import requests
    from urllib3.exceptions import MaxRetryError, NewConnectionError

    from gyeongbuk_jobs.http import HostUnreachable

    def http_error(code):
        resp = requests.Response()
        resp.status_code = code
        return requests.exceptions.HTTPError(response=resp)

    refused = requests.exceptions.ConnectionError(MaxRetryError(None, "/", NewConnectionError(None, "refused")))
    cases = {
        requests.exceptions.ConnectTimeout("timed out"): "접속불가",
        refused: "접속불가",
        HostUnreachable("x"): "접속불가",
        http_error(500): "오류",
        requests.exceptions.ReadTimeout("slow"): "오류",
        ValueError("표 모양이 다름"): "오류",
    }
    for exc, state in cases.items():
        got_state, message = pipeline.describe_failure(exc)
        assert got_state == state, exc
        assert "HTTPSConnectionPool" not in message and "Traceback" not in message
    assert "HTTP 500" in pipeline.describe_failure(http_error(500))[1]
    assert "해외 접속 차단" in pipeline.describe_failure(requests.exceptions.ConnectTimeout("t"))[1]


class UnreachableCollector(Collector):
    calls = 0

    def collect(self):
        import requests

        UnreachableCollector.calls += 1
        raise requests.exceptions.ConnectTimeout("timed out")


def test_unreachable_source_is_retried_and_listed_for_other_server(env, monkeypatch, tmp_path):
    # 접속 안 되는 소스는 끝에서 한 번 더 시도하고, 그래도 안 되면 다른 서버에서 다시 수집할 목록에 오른다
    from gyeongbuk_jobs.__main__ import main

    _, config, _ = env
    UnreachableCollector.calls = 0
    monkeypatch.setitem(COLLECTORS, "fake_broken", UnreachableCollector)
    retry_file = tmp_path / "retry.txt"
    code = main([
        "--config", str(config), "run", "--no-mail",
        "--db", str(tmp_path / "db.sqlite"), "--out", str(tmp_path / "out"), "--retry-list", str(retry_file),
    ])
    assert code == 0
    assert UnreachableCollector.calls == 2
    assert retry_file.read_text(encoding="utf-8") == "broken"


def test_catch_up_mails_only_when_something_new(env):
    tmp_path, config, sent = env
    # 아침 실행: 'fake' 공고 2건을 메일로 보냄
    run(tmp_path, config, send_mail=True)
    assert len(sent) == 1

    # 보충 실행: 같은 소스를 다시 읽어도 새 공고가 없으면 메일을 보내지 않는다
    outcome = pipeline.run(
        db_path=tmp_path / "db.sqlite", out_dir=tmp_path / "out", send_mail=True, config_dir=config,
        now=NOW, only=["fake"], catch_up=True,
    )
    assert outcome.new == [] and not outcome.mailed and len(sent) == 1


def test_catch_up_mail_has_only_the_new_postings(env):
    tmp_path, config, sent = env
    # 아침에 'fake' 가 접속 안 됐다고 치고, 보충 실행에서 처음 읽음
    outcome = pipeline.run(
        db_path=tmp_path / "db.sqlite", out_dir=tmp_path / "out", send_mail=True, config_dir=config,
        now=NOW, only=["fake"], catch_up=True,
    )
    assert outcome.mailed and len(sent) == 1
    msg = sent[0]
    assert "보충 신규 2건" in msg["Subject"] and "마감임박" not in msg["Subject"]
    assert next(msg.iter_attachments()).get_filename() == "강사잇다_경북_2026-09-26_보충.xlsx"
    html = msg.get_body(("html",)).get_content()
    assert "다른 수집 서버에서 다시 읽어" in html and "<h3>마감임박" not in html


def test_mail_separates_unreachable_sites_from_real_problems():
    from gyeongbuk_jobs.mailer import html_body
    from gyeongbuk_jobs.models import SourceResult

    results = [
        SourceResult("gojobs", "나라일터 모집공고 (기관명에 '부산' 포함)", state="접속불가", error="서버가 응답하지 않음"),
        SourceResult("junggu", "중구청 채용공고(새올)", state="접속불가", error="서버가 응답하지 않음"),
        SourceResult("uic", "부산시설공단 - 강습위탁", state="0건", error="목록에서 글을 하나도 읽지 못함"),
        SourceResult("ok", "부산도서관 - 공지사항"),
    ]
    html = html_body(date(2026, 9, 26), [], [], 0, results)
    assert "확인이 필요한 사이트 1곳" in html and "부산시설공단 - 강습위탁: 목록에서 글을 하나도 읽지 못함" in html
    assert "접속 안 된 사이트 2곳" in html and "나라일터 모집공고 · 중구청 채용공고(새올)" in html
    assert "기관명에" not in html and "부산도서관" not in html


KOREA_YAML = SOURCES_YAML.replace(
    """  - id: broken
    name: 고장난 게시판""",
    """  - id: blocked
    name: 해외 차단 게시판
    org_type: 평생교육·도서관
    collector: fake_korea
    url: https://example.org/korea
    phase: 1
    enabled: true
    korea_only: true
  - id: broken
    name: 고장난 게시판""",
)


class KoreaCollector(Collector):
    def collect(self):
        return [Posting("blocked", "도서관 독서문화프로그램 강사 모집", "https://example.org/k1", "k1", "안동시립도서관",
                        deadline=date(2026, 10, 2))]


@pytest.fixture
def korea_env(env, monkeypatch):
    tmp_path, config, sent = env
    (config / "sources.yaml").write_text(KOREA_YAML, encoding="utf-8")
    monkeypatch.setitem(COLLECTORS, "fake_korea", KoreaCollector)
    return tmp_path, config, sent


def test_github_run_skips_korea_only_sources(korea_env):
    tmp_path, config, sent = korea_env
    outcome = run(tmp_path, config, send_mail=False)
    assert {r.source_id for r in outcome.results} == {"fake", "broken"}


def test_korea_pc_collects_only_korea_sources_without_mail(korea_env):
    tmp_path, config, sent = korea_env
    outcome = pipeline.run(
        db_path=tmp_path / "korea.db", out_dir=tmp_path / "out-korea", send_mail=True, config_dir=config,
        now=NOW, korea=True,
    )
    assert [r.source_id for r in outcome.results] == ["blocked"]
    assert not outcome.mailed and sent == []


def test_daily_run_merges_korea_pc_results_into_one_mail(korea_env):
    tmp_path, config, sent = korea_env
    pipeline.run(
        db_path=tmp_path / "korea.db", out_dir=tmp_path / "out-korea", send_mail=False, config_dir=config,
        now=datetime(2026, 9, 26, 5, 47, tzinfo=KST), korea=True,
    )
    outcome = pipeline.run(
        db_path=tmp_path / "db.sqlite", out_dir=tmp_path / "out", send_mail=True, config_dir=config, now=NOW,
        korea_db=tmp_path / "korea.db",
    )
    blocked = next(r for r in outcome.results if r.source_id == "blocked")
    assert (blocked.state, blocked.matched, blocked.new, blocked.relayed) == ("정상", 1, 1, True)
    assert not blocked.needs_other_server  # GitHub 서버에서 다시 수집하지 않음
    assert "도서관 독서문화프로그램 강사 모집" in [p.title for p in outcome.new]
    assert len(sent) == 1 and "신규 3건" in sent[0]["Subject"]

    # 다음 날 같은 한국 PC DB 를 다시 가져와도 이미 보낸 공고는 신규가 아님
    again = pipeline.run(
        db_path=tmp_path / "db.sqlite", out_dir=tmp_path / "out", send_mail=True, config_dir=config,
        now=datetime(2026, 9, 26, 20, 0, tzinfo=KST), korea_db=tmp_path / "korea.db",
    )
    assert "도서관 독서문화프로그램 강사 모집" not in [p.title for p in again.new]


def test_stale_or_missing_korea_db_is_flagged(korea_env):
    tmp_path, config, sent = korea_env
    outcome = pipeline.run(
        db_path=tmp_path / "db.sqlite", out_dir=tmp_path / "out", send_mail=True, config_dir=config, now=NOW,
        korea_db=tmp_path / "없음.db",
    )
    blocked = next(r for r in outcome.results if r.source_id == "blocked")
    assert blocked.state == "PC미실행" and "기록 없음" in blocked.error
    assert not blocked.needs_other_server
    html = sent[0].get_body(("html",)).get_content()
    assert "한국 PC 미실행 1곳" in html and "해외 차단 게시판" in html

    # 이틀 전 기록뿐이면 마지막 수집 시각을 알려 준다
    pipeline.run(
        db_path=tmp_path / "korea.db", out_dir=tmp_path / "out-korea", send_mail=False, config_dir=config,
        now=datetime(2026, 9, 24, 5, 47, tzinfo=KST), korea=True,
    )
    outcome = pipeline.run(
        db_path=tmp_path / "db2.sqlite", out_dir=tmp_path / "out", send_mail=False, config_dir=config, now=NOW,
        korea_db=tmp_path / "korea.db",
    )
    blocked = next(r for r in outcome.results if r.source_id == "blocked")
    assert blocked.state == "PC미실행" and "09/24 05:47" in blocked.error


def test_source_blocked_on_github_for_two_days_is_read_by_korea_pc(korea_env, monkeypatch):
    import requests

    from gyeongbuk_jobs.models import SourceResult
    from gyeongbuk_jobs.storage import Store

    tmp_path, config, sent = korea_env
    github_db = tmp_path / "db.sqlite"
    store = Store(github_db)
    for day in (24, 25):  # GitHub 서버에서 이틀 연속 웹 방화벽 차단
        r = SourceResult("fake", "가짜", "", "")
        r.state, r.error = "접속불가", "웹 방화벽 차단 화면 (해외 접속 차단)"
        store.log_runs([r], datetime(2026, 9, day, 7, 0, tzinfo=KST))
    store.commit()
    store.close()

    korea = pipeline.run(
        db_path=tmp_path / "korea.db", out_dir=tmp_path / "out-korea", send_mail=False, config_dir=config,
        now=datetime(2026, 9, 26, 5, 47, tzinfo=KST), korea=True, github_db=github_db,
    )
    assert {r.source_id for r in korea.results} == {"blocked", "fake"}  # korea_only + 이틀째 막힌 곳

    class Blocked(Collector):
        def collect(self):
            raise requests.exceptions.ConnectTimeout("timed out")

    monkeypatch.setitem(COLLECTORS, "fake", Blocked)
    outcome = pipeline.run(
        db_path=github_db, out_dir=tmp_path / "out", send_mail=False, config_dir=config, now=NOW,
        korea_db=tmp_path / "korea.db",
    )
    fake = next(r for r in outcome.results if r.source_id == "fake")
    assert fake.state == "정상" and fake.relayed and "한국 PC 가 대신 읽음" in fake.error
    assert not fake.needs_other_server
    assert fake.matched > 0


def test_one_day_block_is_not_relayed(korea_env):
    from gyeongbuk_jobs.models import SourceResult
    from gyeongbuk_jobs.storage import Store

    tmp_path, config, sent = korea_env
    store = Store(tmp_path / "db.sqlite")
    ok, bad = SourceResult("fake", "가짜", "", ""), SourceResult("fake", "가짜", "", "")
    bad.state = "접속불가"
    store.log_runs([ok], datetime(2026, 9, 24, 7, 0, tzinfo=KST))
    store.log_runs([bad], datetime(2026, 9, 25, 7, 0, tzinfo=KST))
    store.commit()
    store.close()
    korea = pipeline.run(
        db_path=tmp_path / "korea.db", out_dir=tmp_path / "out-korea", send_mail=False, config_dir=config,
        now=datetime(2026, 9, 26, 5, 47, tzinfo=KST), korea=True, github_db=tmp_path / "db.sqlite",
    )
    assert [r.source_id for r in korea.results] == ["blocked"]


def test_korea_backup_source_is_read_by_both_and_falls_back(korea_env, monkeypatch):
    """korea_backup: GitHub 서버(국내 중계)가 읽고, 한국 PC 도 매일 읽어 두었다가 GitHub 서버가 접속 못 한 날만 쓴다."""
    import requests

    tmp_path, config, sent = korea_env
    yaml_text = (config / "sources.yaml").read_text(encoding="utf-8")
    (config / "sources.yaml").write_text(yaml_text.replace("korea_only: true", "korea_backup: true"), encoding="utf-8")

    korea = pipeline.run(
        db_path=tmp_path / "korea.db", out_dir=tmp_path / "out-korea", send_mail=False, config_dir=config,
        now=datetime(2026, 9, 26, 5, 47, tzinfo=KST), korea=True,
    )
    assert [r.source_id for r in korea.results] == ["blocked"]

    # 중계가 되는 날: GitHub 서버가 직접 읽은 결과를 쓰고, 한국 PC 결과는 가져오지 않는다
    outcome = pipeline.run(
        db_path=tmp_path / "db.sqlite", out_dir=tmp_path / "out", send_mail=False, config_dir=config, now=NOW,
        korea_db=tmp_path / "korea.db",
    )
    blocked = [r for r in outcome.results if r.source_id == "blocked"]
    assert len(blocked) == 1 and blocked[0].state == "정상" and not blocked[0].relayed

    # 한국 PC 가 꺼져 있어도 GitHub 서버가 읽었으면 'PC미실행' 이 아니다
    outcome = pipeline.run(
        db_path=tmp_path / "db2.sqlite", out_dir=tmp_path / "out", send_mail=False, config_dir=config, now=NOW,
        korea_db=tmp_path / "없음.db",
    )
    assert next(r for r in outcome.results if r.source_id == "blocked").state == "정상"

    # 중계 서버가 꺼진 날: 접속하지 못하면 한국 PC 가 읽어 둔 결과로 바꾼다
    class Down(Collector):
        def collect(self):
            raise requests.exceptions.ConnectTimeout("timed out")

    monkeypatch.setitem(COLLECTORS, "fake_korea", Down)
    outcome = pipeline.run(
        db_path=tmp_path / "db3.sqlite", out_dir=tmp_path / "out", send_mail=False, config_dir=config, now=NOW,
        korea_db=tmp_path / "korea.db",
    )
    blocked = next(r for r in outcome.results if r.source_id == "blocked")
    assert blocked.state == "정상" and blocked.relayed and "한국 PC 가 대신 읽음" in blocked.error
    assert "도서관 독서문화프로그램 강사 모집" in [p.title for p in outcome.new]


def test_mail_daily_report_layout():
    from datetime import datetime

    from gyeongbuk_jobs.mailer import html_body
    from gyeongbuk_jobs.models import Posting, SourceResult

    today = date(2026, 12, 5)
    soon = Posting("s", "방과후 강사 모집", "https://e.org/1", org_name="가초", org_type="교육청·학교",
                   district="포항시", deadline=date(2026, 12, 6))
    later = Posting("s", "평생학습 강사 모집", "https://e.org/2", org_name="나관", org_type="평생교육·도서관",
                    district="경주시", deadline=date(2026, 12, 20))
    results = [SourceResult("s", "가 게시판", org_type="교육청·학교", new=1), SourceResult("t", "나 게시판", org_type="지자체")]
    html = html_body(today, [soon, later], [soon], 2, results, active=[soon, later],
                     collected_at=datetime(2026, 12, 5, 8, 30))
    assert "경북 강사 공고 데일리 리포트" in html and "2026년 12월 5일 (토) 오전 수집" in html
    assert "3일 안에 마감" in html and ">D-1<" in html and "평생학습 강사 모집" in html
    assert "모집 중 공고 2건 한눈에 보기" in html and "지역별" in html and "기관 유형별" in html
    assert "수집 현황" in html and "합계" in html and "유념해 주세요" in html


def test_stuck_source_is_cut_off_and_others_continue(monkeypatch):
    """게시판 하나가 멈춰도(12/10 경주시종합사회복지관) 시간 제한으로 끊고 다음 게시판을 수집한다."""
    import time as _time

    from gyeongbuk_jobs import pipeline
    from gyeongbuk_jobs.models import SourceResult

    calls = []

    def fake_collect(src, rules, store, http, now, budget):
        calls.append(src.id)
        if src.id == "stuck":
            try:
                _time.sleep(5)
            except Exception:  # 상세·첨부의 'except Exception' 에 삼켜지지 않아야 한다
                pass
            _time.sleep(5)
        return SourceResult(src.id, src.name)

    class _Src:
        def __init__(self, i):
            self.id, self.name, self.org_type, self.url = i, i, "", ""

    monkeypatch.setattr(pipeline, "_collect_source", fake_collect)
    started = _time.monotonic()
    results = pipeline.collect_all([_Src("stuck"), _Src("ok")], None, None, None, NOW, source_limit=0.3)
    assert _time.monotonic() - started < 3
    assert [r.state for r in results] == ["시간초과", "정상"] and calls == ["stuck", "ok"]
    assert "멈춰 건너뜀" in results[0].error


def test_list_date_without_year_is_never_in_the_future():
    from gyeongbuk_jobs.collectors.board import _list_date

    today = date(2026, 12, 13)
    assert _list_date("01.23", today) == date(2026, 1, 23)
    assert _list_date("12.09", today) == date(2026, 12, 9)
    assert _list_date("등록일 01.23", today) == date(2026, 1, 23)
    assert _list_date("12-20", today) == date(2025, 12, 20)
    assert _list_date("2026-11-27", today) == date(2026, 11, 27)


def test_browser_proxy_settings_split_credentials():
    from gyeongbuk_jobs.browser import proxy_settings

    assert proxy_settings("") is None
    assert proxy_settings("http://user:p%40ss@10.0.0.1:8888") == {
        "server": "http://10.0.0.1:8888", "username": "user", "password": "p@ss",
    }
    assert proxy_settings("http://10.0.0.1:3128") == {"server": "http://10.0.0.1:3128"}


def test_browser_board_without_playwright_is_not_configured(monkeypatch):
    from gyeongbuk_jobs import browser
    from gyeongbuk_jobs.collectors import COLLECTORS, NotConfigured
    from gyeongbuk_jobs.config import Source

    def boom(self, *a, **k):
        raise browser.BrowserUnavailable("없음")

    monkeypatch.setattr(browser.Browser, "render", boom)
    src = Source(id="x", name="x", org_type="복지관", district="경북전체", collector="browser_board", url="https://a.kr/")
    with pytest.raises(NotConfigured):
        COLLECTORS["browser_board"](src, None, date(2026, 12, 13)).collect()
