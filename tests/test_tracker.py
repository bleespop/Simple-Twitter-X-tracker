from pathlib import Path
import sqlite3
import sys

import pytest


ROOT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT_DIR))

import tracker  # noqa: E402


def test_load_handles_normalizes_common_inputs(tmp_path: Path) -> None:
    handles_path = tmp_path / "handles.txt"
    handles_path.write_text(
        """
        # comments are ignored
        @Alice
        https://twitter.com/Bob
        x.com/charlie
        Alice
        not a handle
        """,
        encoding="utf-8",
    )

    assert tracker.load_handles(handles_path) == ["alice", "bob", "charlie"]


def test_filter_by_followers_keeps_under_limit_and_unknown_counts() -> None:
    users = [
        {"userName": "small", "followers_count": 4999},
        {"userName": "at_limit", "followers_count": 5000},
        {"userName": "large", "followers_count": 5001},
        {"userName": "unknown"},
        {"name": "missing username"},
    ]

    filtered = tracker.filter_by_followers(users, max_followers=5000)

    assert [user["userName"] for user in filtered] == ["small", "at_limit", "unknown"]


def test_load_settings_selects_provider_and_default_model() -> None:
    settings = tracker.load_settings(
        {
            "TWITTER_API_KEY": "twitter-key",
            "AI_PROVIDER": "openai",
            "OPENAI_API_KEY": "openai-key",
        }
    )

    assert settings.ai_provider == "openai"
    assert settings.ai_api_key == "openai-key"
    assert settings.ai_model == tracker.DEFAULT_MODELS["openai"]
    assert settings.followings_limit == 20
    assert settings.max_followers == 5000


def test_load_settings_accepts_gemini_compatibility_key() -> None:
    settings = tracker.load_settings(
        {
            "TWITTER_API_KEY": "twitter-key",
            "AI_PROVIDER": "gemini",
            "GOOGLE_API_KEY": "google-key",
            "AI_MODEL": "custom-gemini-model",
            "FOLLOWINGS_LIMIT": "5",
            "MAX_FOLLOWERS": "1000",
        }
    )

    assert settings.ai_api_key == "google-key"
    assert settings.ai_model == "custom-gemini-model"
    assert settings.followings_limit == 5
    assert settings.max_followers == 1000


def test_load_settings_rejects_missing_provider_key() -> None:
    with pytest.raises(RuntimeError, match="Missing ANTHROPIC_API_KEY"):
        tracker.load_settings(
            {
                "TWITTER_API_KEY": "twitter-key",
                "AI_PROVIDER": "claude",
            }
        )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Project", "Project"),
        ("Organization/Group", "Project"),
        ("Individual/Person", "Individual"),
        ("Unclear", "Unclear"),
        ("I am not sure", "Unclear"),
    ],
)
def test_normalize_classification(raw: str, expected: str) -> None:
    assert tracker.normalize_classification(raw) == expected


def make_conn(tmp_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "tracker.sqlite3")
    conn.row_factory = sqlite3.Row
    tracker.init_db(conn)
    return conn


def test_database_new_following_detection(tmp_path: Path) -> None:
    with make_conn(tmp_path) as conn:
        settings = tracker.Settings(
            twitter_api_key="twitter-key",
            ai_provider="gemini",
            ai_api_key="gemini-key",
            ai_model="gemini-test",
            db_path=tmp_path / "tracker.sqlite3",
        )
        first_run = tracker.create_run(conn, settings, source_count=1)
        followings = [
            {"userName": "alpha", "followers": 10},
            {"userName": "beta", "followers": 20},
        ]

        assert [user["userName"] for user in tracker.get_new_followings(conn, first_run, "source", followings)] == [
            "alpha",
            "beta",
        ]

        second_run = tracker.create_run(conn, settings, source_count=1)
        assert tracker.get_new_followings(conn, second_run, "source", followings) == []


def test_generate_html_report_escapes_account_fields(tmp_path: Path) -> None:
    with make_conn(tmp_path) as conn:
        settings = tracker.Settings(
            twitter_api_key="twitter-key",
            ai_provider="gemini",
            ai_api_key="gemini-key",
            ai_model="gemini-test",
            db_path=tmp_path / "tracker.sqlite3",
        )
        run_id = tracker.create_run(conn, settings, source_count=1)
        tracker.save_discovery(
            conn,
            run_id,
            "source",
            {
                "userName": "project",
                "name": "<script>alert(1)</script>",
                "description": "builds <b>things</b>",
                "followers": 100,
                "following": 5,
            },
            "Project",
        )

        report_path = tmp_path / "latest.html"
        tracker.generate_html_report(conn, run_id, report_path)
        html = report_path.read_text(encoding="utf-8")

        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
        assert "builds &lt;b&gt;things&lt;/b&gt;" in html
        assert "<script>alert(1)</script>" not in html


def test_run_tracker_end_to_end_with_mocked_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handles_path = tmp_path / "handles.txt"
    db_path = tmp_path / "tracker.sqlite3"
    report_path = tmp_path / "latest.html"
    handles_path.write_text("source_one\n", encoding="utf-8")

    settings = tracker.Settings(
        twitter_api_key="fake-twitter-key",
        ai_provider="gemini",
        ai_api_key="fake-gemini-key",
        ai_model="fake-gemini-model",
        request_delay_seconds=0,
        db_path=db_path,
        handles_path=handles_path,
        report_path=report_path,
    )

    def fake_fetch_twitter_followings(
        source_username: str,
        settings: tracker.Settings,
    ) -> list[dict]:
        assert source_username == "source_one"
        assert settings.twitter_api_key == "fake-twitter-key"
        return [
            {
                "userName": "project_account",
                "name": "Project Account",
                "description": "A small project",
                "followers": 120,
                "following": 8,
            },
            {
                "userName": "person_account",
                "name": "Person Account",
                "description": "One person",
                "followers": 80,
                "following": 90,
            },
        ]

    class FakeClassifier:
        def __init__(self, settings: tracker.Settings):
            self.settings = settings

        def classify(self, user: dict) -> str:
            if user["userName"] == "project_account":
                return "Project"
            return "Individual"

    monkeypatch.setattr(tracker, "fetch_twitter_followings", fake_fetch_twitter_followings)
    monkeypatch.setattr(tracker, "AIClassifier", FakeClassifier)

    run_id = tracker.run_tracker(settings)

    assert run_id == 1
    assert db_path.exists()
    assert report_path.exists()

    with sqlite3.connect(db_path) as conn:
        discovery_count = conn.execute("SELECT COUNT(*) FROM discoveries").fetchone()[0]
        known_count = conn.execute("SELECT COUNT(*) FROM known_followings").fetchone()[0]

    report_html = report_path.read_text(encoding="utf-8")
    assert discovery_count == 2
    assert known_count == 2
    assert "Project Account" in report_html
    assert "Person Account" in report_html
