from unittest.mock import Mock, patch

import pytest

import tracker


def settings(**env):
    return tracker.load_settings({"GOOGLE_API_KEY": "fake", **env})


@patch("tracker.requests.get")
def test_followings_limit_precedes_filter_and_no_cursor_fetch(get):
    get.return_value = Mock(status_code=200)
    get.return_value.json.return_value = {
        "followings": [
            {"screen_name": "large", "followers_count": 6000},
            {"screen_name": "small", "followers_count": 123},
            {"screen_name": "outside", "followers_count": 1},
        ],
        "has_next_page": True,
        "next_cursor": "second",
    }
    config = settings(BLIPBIRD_API_KEY="new", TWITTER_API_KEY="old", FOLLOWINGS_LIMIT="2")
    users = tracker.fetch_twitter_followings("source", config)
    assert [user["userName"] for user in users] == ["small"]
    get.assert_called_once()
    assert get.call_args.args == ("https://api.blipbird.com/twitter/user/followings",)
    assert get.call_args.kwargs["params"] == {"userName": "source"}
    assert get.call_args.kwargs["headers"]["X-API-Key"] == "new"
    assert get.call_args.kwargs["allow_redirects"] is False


@patch("tracker.requests.get")
def test_legacy_endpoint_keeps_page_size(get):
    get.return_value = Mock(status_code=200)
    get.return_value.json.return_value = {"followings": []}
    config = settings(TWITTER_API_KEY="old")
    assert tracker.fetch_twitter_followings("source", config) == []
    assert get.call_args.args == (tracker.TWITTER_FOLLOWINGS_URL,)
    assert get.call_args.kwargs["headers"]["X-API-Key"] == "old"
    assert get.call_args.kwargs["params"]["pageSize"] == 20


@pytest.mark.parametrize("status, payload", [(302, {}), (200, {"status": "error"}), (200, {})])
@patch("tracker.requests.get")
def test_no_fallback_or_false_empty_result(get, status, payload):
    get.return_value = Mock(status_code=status)
    get.return_value.json.return_value = payload
    with pytest.raises(RuntimeError, match="Twitter"):
        tracker.fetch_twitter_followings("source", settings(BLIPBIRD_API_KEY="new"))
    get.assert_called_once()
