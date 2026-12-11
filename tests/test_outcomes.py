"""evals.outcomes: rates by address source, lead source and greeting, read from the tracker's stages."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from evals.outcomes import _confidence, _reason, analyse, report
from seedreach.db import Database


def _db(tmp_path: Path, rows: list[tuple]) -> Path:
    path = tmp_path / "o.db"
    Database(path)  # real schema, all migrations
    conn = sqlite3.connect(path)
    with conn:
        conn.executemany(
            "INSERT INTO companies (domain, url, source, company_name, founder_name, email_source, status, reason,"
            " stage, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(d, f"https://{d}", src, d, founder, es, status, reason, stage, created, created)
             for d, src, founder, es, status, reason, stage, created in rows])
    conn.close()
    return path


def test_confidence_and_reason_labels():
    assert _confidence("heuristic (pattern from site)") == "pattern from site"
    assert _confidence("heuristic (guess (MX ok, mailbox unverified))") == "guess"
    assert _confidence("mailto (generic)") == "generic"
    assert _confidence(None) == "unknown"
    assert _reason("needs contact: guessed ada@x.dev, not verified") == "needs contact: guessed address"
    assert _reason("Acme is growth/large stage") == "large company"
    assert _reason("something new") == "other"


def test_rates_count_sent_and_delivered_mail_only(tmp_path: Path):
    db = _db(tmp_path, [
        ("a.dev", "hn", "Ada", "mailto (on site)", "drafted", None, "replied", "2026-11-02"),
        ("b.dev", "hn", "Bo", "mailto (on site)", "drafted", None, "sent", "2026-11-03"),
        ("c.dev", "yc", None, "heuristic (guess (MX ok, mailbox unverified))", "drafted", None, "bounced", "2026-11-04"),
        ("d.dev", "yc", None, "mailto (generic)", "drafted", None, "draft gone", "2026-12-01"),
        ("e.dev", "yc", None, "mailto (generic)", "drafted", None, None, "2026-12-02"),  # still a draft
        ("f.dev", "yc", None, None, "skipped", "needs contact: guessed x@f.dev, not verified", None, "2026-12-02"),
        ("g.dev", "yc", None, None, "skipped", "no founder email found", None, "2026-12-02"),
    ])
    a = analyse(db)
    assert a["funnel"] == {"drafted": 5, "sent": 1, "replied": 1, "bounced": 1, "draft gone": 1, "waiting": 1}
    assert a["overall"] == {"drafted": 5, "sent": 3, "bounced": 1, "replied": 1, "delivered": 2}
    on_site = a["by"]["address"]["on site"]
    assert (on_site["delivered"], on_site["replied"]) == (2, 1)
    assert a["by"]["address"]["guess"]["bounced"] == 1
    assert a["by"]["founder name known"]["yes"]["drafted"] == 2
    assert a["skip_reasons"] == {"needs contact: guessed address": 1, "no address found": 1}
    text = report(a)
    assert "bounce rate  33% (1/3)" in text and "(few)" in text and "Replied: a.dev (on site, hn)" in text


def test_reading_never_changes_the_database(tmp_path: Path):
    db = _db(tmp_path, [("a.dev", "hn", "Ada", "mailto (on site)", "drafted", None, "sent", "2026-11-02")])
    before = db.read_bytes()
    analyse(db)
    assert db.read_bytes() == before


def test_a_company_past_replied_still_counts_as_sent_and_replied(tmp_path: Path):
    db = _db(tmp_path, [("a.dev", "hn", "Ada", "mailto (on site)", "drafted", None, "interview", "2026-11-02"),
                        ("b.dev", "hn", "Bo", "mailto (on site)", "drafted", None, "sent", "2026-11-03")])
    conn = sqlite3.connect(db)
    with conn:
        conn.execute("UPDATE companies SET sent_at = '2026-11-02', replied_at = '2026-11-05' WHERE domain = 'a.dev'")
    conn.close()
    a = analyse(db)
    assert a["overall"] == {"drafted": 2, "sent": 2, "bounced": 0, "replied": 1, "delivered": 2}
    assert a["funnel"]["interview"] == 1 and a["replied"][0][0] == "a.dev"


def test_drafts_are_grouped_by_the_month_they_were_drafted(tmp_path: Path):
    db = _db(tmp_path, [("a.dev", "hn", "Ada", "mailto (on site)", "drafted", None, "sent", "2026-10-30")])
    conn = sqlite3.connect(db)
    with conn:  # queued in October, drafted in November
        conn.execute("UPDATE companies SET updated_at = '2026-11-02T10:00:00+00:00' WHERE domain = 'a.dev'")
    conn.close()
    assert list(analyse(db)["by"]["month drafted"]) == ["2026-11"]


def test_a_path_with_a_hash_is_still_opened_read_only(tmp_path: Path):
    folder = tmp_path / "data #1"
    folder.mkdir()
    db = _db(folder, [("a.dev", "hn", "Ada", "mailto (on site)", "drafted", None, "sent", "2026-11-02")])
    before = sorted(p.name for p in folder.iterdir())
    assert analyse(db)["overall"]["sent"] == 1
    assert sorted(p.name for p in folder.iterdir()) == before and not (tmp_path / "data ").exists()


def test_a_bounce_is_never_a_reply(tmp_path: Path):
    db = _db(tmp_path, [("a.dev", "hn", "Ada", "mailto (on site)", "drafted", None, "bounced", "2026-11-02")])
    conn = sqlite3.connect(db)
    with conn:  # marked replied first, then corrected to bounced
        conn.execute("UPDATE companies SET replied_at = '2026-11-05' WHERE domain = 'a.dev'")
    conn.close()
    a = analyse(db)
    assert a["overall"] == {"drafted": 1, "sent": 1, "bounced": 1, "replied": 0, "delivered": 0}
    assert a["replied"] == []


def test_a_stage_corrected_with_mark_wins_over_old_timestamps(tmp_path: Path):
    db = _db(tmp_path, [("a.dev", "hn", "Ada", "mailto (on site)", "drafted", None, "sent", "2026-11-02"),
                        ("b.dev", "hn", "Bo", "mailto (on site)", "drafted", None, "draft gone", "2026-11-02")])
    conn = sqlite3.connect(db)
    with conn:  # both had sent_at and replied_at before being corrected
        conn.execute("UPDATE companies SET sent_at = '2026-11-02', replied_at = '2026-11-05'")
    conn.close()
    a = analyse(db)
    assert a["overall"] == {"drafted": 2, "sent": 1, "bounced": 0, "replied": 0, "delivered": 1}


def test_a_database_from_before_the_tracker_gets_an_upgrade_hint(tmp_path: Path):
    import pytest

    old = tmp_path / "old.db"
    conn = sqlite3.connect(old)
    conn.execute("CREATE TABLE companies (domain TEXT, status TEXT, reason TEXT)")
    conn.execute("INSERT INTO companies VALUES ('a.dev', 'drafted', NULL)")
    conn.commit()
    conn.close()
    with pytest.raises(SystemExit, match="before the tracker"):
        analyse(old)
