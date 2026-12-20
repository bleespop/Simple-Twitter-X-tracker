from __future__ import annotations

import html
import os
import re
import sqlite3
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv


ROOT_DIR = Path(__file__).resolve().parent
DATA_DIR = ROOT_DIR / "data"
REPORTS_DIR = ROOT_DIR / "reports"
DEFAULT_DB_PATH = DATA_DIR / "tracker.sqlite3"
DEFAULT_HANDLES_PATH = ROOT_DIR / "handles.txt"
DEFAULT_REPORT_PATH = REPORTS_DIR / "latest.html"

TWITTER_FOLLOWINGS_URL = "https://api.twitterapi.io/twitter/user/followings"
USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
VALID_PROVIDERS = {"gemini", "openai", "claude"}
DEFAULT_MODELS = {
    "gemini": "gemini-2.5-flash-lite",
    "openai": "gpt-5.4-mini",
    "claude": "claude-haiku-4-5-20251001",
}
CLASSIFICATIONS = ("Project", "Individual", "Unclear")


@dataclass(frozen=True)
class Settings:
    twitter_api_key: str
    ai_provider: str
    ai_api_key: str
    ai_model: str
    followings_limit: int = 20
    max_followers: int = 5000
    request_delay_seconds: float = 3.0
    db_path: Path = DEFAULT_DB_PATH
    handles_path: Path = DEFAULT_HANDLES_PATH
    report_path: Path = DEFAULT_REPORT_PATH
    blipbird_api_key: str = ""


def read_int_env(
    environ: Mapping[str, str],
    name: str,
    default: int,
    minimum: int = 1,
) -> int:
    raw_value = environ.get(name)
    if raw_value is None or raw_value.strip() == "":
        return default
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a number.") from exc
    if value < minimum:
        raise RuntimeError(f"{name} must be at least {minimum}.")
    return value


def read_float_env(
    environ: Mapping[str, str],
    name: str,
    default: float,
    minimum: float = 0.0,
) -> float:
    raw_value = environ.get(name)
    if raw_value is None or raw_value.strip() == "":
        return default
    try:
        value = float(raw_value)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a number.") from exc
    if value < minimum:
        raise RuntimeError(f"{name} must be at least {minimum}.")
    return value


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    env = os.environ if environ is None else environ
    provider = env.get("AI_PROVIDER", "gemini").strip().lower()
    if provider not in VALID_PROVIDERS:
        valid = ", ".join(sorted(VALID_PROVIDERS))
        raise RuntimeError(f"AI_PROVIDER must be one of: {valid}.")

    twitter_api_key = env.get("TWITTER_API_KEY", "").strip()
    blipbird_api_key = env.get("BLIPBIRD_API_KEY", "").strip()
    if not (twitter_api_key or blipbird_api_key):
        raise RuntimeError("Missing BLIPBIRD_API_KEY or TWITTER_API_KEY.")

    provider_key_names = {
        "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
        "openai": ("OPENAI_API_KEY",),
        "claude": ("ANTHROPIC_API_KEY",),
    }
    ai_api_key = ""
    for key_name in provider_key_names[provider]:
        ai_api_key = env.get(key_name, "").strip()
        if ai_api_key:
            break
    if not ai_api_key:
        names = " or ".join(provider_key_names[provider])
        raise RuntimeError(f"Missing {names} for AI_PROVIDER={provider}.")

    return Settings(
        twitter_api_key=twitter_api_key,
        blipbird_api_key=blipbird_api_key,
        ai_provider=provider,
        ai_api_key=ai_api_key,
        ai_model=env.get("AI_MODEL", DEFAULT_MODELS[provider]).strip()
        or DEFAULT_MODELS[provider],
        followings_limit=read_int_env(env, "FOLLOWINGS_LIMIT", 20),
        max_followers=read_int_env(env, "MAX_FOLLOWERS", 5000, minimum=0),
        request_delay_seconds=read_float_env(env, "REQUEST_DELAY_SECONDS", 3.0),
    )


def normalize_handle(raw_value: str) -> str | None:
    value = raw_value.split("#", 1)[0].strip().rstrip(",")
    if not value:
        return None

    if value.startswith("http://") or value.startswith("https://"):
        parsed = urlparse(value)
        value = parsed.path.strip("/").split("/", 1)[0]
    elif value.lower().startswith(("x.com/", "twitter.com/")):
        value = value.split("/", 1)[1].strip("/").split("/", 1)[0]

    value = value.strip().lstrip("@")
    if not USERNAME_RE.match(value):
        return None
    return value.lower()


def load_handles(path: Path = DEFAULT_HANDLES_PATH) -> list[str]:
    if not path.exists():
        raise RuntimeError(f"Missing handle list: {path}")

    handles: list[str] = []
    seen: set[str] = set()
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        handle = normalize_handle(raw_line)
        if handle and handle not in seen:
            handles.append(handle)
            seen.add(handle)
    return handles


def parse_int(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        cleaned = value.strip().replace(",", "")
        if not cleaned:
            return None
        try:
            return int(float(cleaned))
        except ValueError:
            return None
    return None


def normalize_twitter_user(user: Mapping[str, Any]) -> dict[str, Any] | None:
    username = user.get("userName") or user.get("username") or user.get("screen_name")
    if not username:
        return None

    return {
        "userName": str(username).lstrip("@"),
        "name": str(user.get("name") or ""),
        "description": str(user.get("description") or user.get("bio") or ""),
        "followers": parse_int(user.get("followers_count") or user.get("followers")),
        "following": parse_int(user.get("following_count") or user.get("following")),
    }


def filter_by_followers(
    users: Sequence[Mapping[str, Any]],
    max_followers: int,
) -> list[dict[str, Any]]:
    filtered: list[dict[str, Any]] = []
    for raw_user in users:
        user = normalize_twitter_user(raw_user)
        if user is None:
            continue
        followers = user["followers"]
        if followers is not None and followers > max_followers:
            continue
        filtered.append(user)
    return filtered


def fetch_twitter_followings(
    source_username: str,
    settings: Settings,
    max_retries: int = 4,
) -> list[dict[str, Any]]:
    url = TWITTER_FOLLOWINGS_URL
    params: dict[str, str | int] = {"userName": source_username}
    if settings.blipbird_api_key:
        url = "https://api.blipbird.com/twitter/user/followings"
        # One paid page. The endpoint ignores pageSize, so cap locally below.
        max_retries = 1
    else:
        params["pageSize"] = settings.followings_limit
    headers = {
        "X-API-Key": settings.blipbird_api_key or settings.twitter_api_key,
        "User-Agent": "simple-twitter-tracker/1.0",
        "Accept": "application/json",
    }

    for attempt in range(max_retries):
        try:
            response = requests.get(
                url,
                headers=headers,
                params=params,
                timeout=30,
                allow_redirects=False,
            )
            response.raise_for_status()
            if response.status_code != 200:
                raise RuntimeError(f"Twitter API returned HTTP {response.status_code}")
            payload = response.json()
            if not isinstance(payload, dict) or payload.get("status") == "error":
                raise RuntimeError(f"Twitter API error for @{source_username}")
            followings = payload.get("followings")
            if not isinstance(followings, list):
                raise RuntimeError(f"Missing Twitter followings for @{source_username}")
            if settings.blipbird_api_key:
                followings = followings[:settings.followings_limit]
            if not all(isinstance(user, Mapping) for user in followings):
                raise RuntimeError(f"Invalid Twitter followings for @{source_username}")
            return filter_by_followers(followings, settings.max_followers)
        except requests.exceptions.HTTPError as exc:
            status_code = exc.response.status_code if exc.response else None
            if status_code in {429, 500, 502, 503, 504} and attempt < max_retries - 1:
                time.sleep(10 * (attempt + 1))
                continue
            raise RuntimeError(f"Twitter API error for @{source_username}: {exc}") from exc
        except requests.exceptions.RequestException as exc:
            if attempt < max_retries - 1:
                time.sleep(5 * (attempt + 1))
                continue
            raise RuntimeError(f"Twitter request failed for @{source_username}: {exc}") from exc

    return []


def build_classification_prompt(user: Mapping[str, Any]) -> str:
    followers = user.get("followers") or 0
    following = user.get("following") or 0
    description = str(user.get("description") or "")[:500]

    ratio_hint = "Unknown follower/following ratio."
    if following:
        ratio = followers / following
        ratio_hint = f"Follower/following ratio: {ratio:.1f}."
    elif followers:
        ratio_hint = f"Follows 0 accounts and has {followers:,} followers."

    return (
        "Classify this X/Twitter account.\n\n"
        "Return exactly one word: Project, Individual, or Unclear.\n\n"
        "Use Project for companies, products, protocols, apps, DAOs, teams, "
        "communities, media brands, newsletters, funds, and other groups.\n"
        "Use Individual for one person's account.\n"
        "Use Unclear when the profile is too ambiguous.\n\n"
        f"Name: {user.get('name') or ''}\n"
        f"Username: @{user.get('userName') or ''}\n"
        f"Bio: {description}\n"
        f"Followers: {followers:,}\n"
        f"Following: {following:,}\n"
        f"{ratio_hint}\n"
    )


def normalize_classification(raw_text: str) -> str:
    text = raw_text.strip().lower()
    if not text:
        return "Unclear"

    first_line = text.splitlines()[0]
    first_token = re.sub(r"[^a-z/ ]", "", first_line).strip()
    if first_token in {"project", "organization", "organization/group", "group"}:
        return "Project"
    if first_token in {"individual", "person", "individual/person"}:
        return "Individual"
    if first_token in {"unclear", "unknown", "not sure"}:
        return "Unclear"

    if any(word in text for word in ("project", "organization", "company", "team", "group")):
        return "Project"
    if any(word in text for word in ("individual", "person", "founder", "developer")):
        return "Individual"
    return "Unclear"


class AIClassifier:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._client: Any = None

    def classify(self, user: Mapping[str, Any]) -> str:
        prompt = build_classification_prompt(user)
        raw_response = self._generate(prompt)
        return normalize_classification(raw_response)

    def _generate(self, prompt: str) -> str:
        if self.settings.ai_provider == "gemini":
            return self._generate_with_gemini(prompt)
        if self.settings.ai_provider == "openai":
            return self._generate_with_openai(prompt)
        if self.settings.ai_provider == "claude":
            return self._generate_with_claude(prompt)
        raise RuntimeError(f"Unsupported AI provider: {self.settings.ai_provider}")

    def _generate_with_gemini(self, prompt: str) -> str:
        if self._client is None:
            from google import genai

            self._client = genai.Client(api_key=self.settings.ai_api_key)
        response = self._client.models.generate_content(
            model=self.settings.ai_model,
            contents=prompt,
        )
        return str(getattr(response, "text", "") or "")

    def _generate_with_openai(self, prompt: str) -> str:
        if self._client is None:
            from openai import OpenAI

            self._client = OpenAI(api_key=self.settings.ai_api_key)
        response = self._client.responses.create(
            model=self.settings.ai_model,
            input=prompt,
        )
        return str(getattr(response, "output_text", "") or "")

    def _generate_with_claude(self, prompt: str) -> str:
        if self._client is None:
            import anthropic

            self._client = anthropic.Anthropic(api_key=self.settings.ai_api_key)
        message = self._client.messages.create(
            model=self.settings.ai_model,
            max_tokens=20,
            messages=[{"role": "user", "content": prompt}],
        )

        parts: list[str] = []
        for block in getattr(message, "content", []):
            if isinstance(block, Mapping):
                text = block.get("text")
            else:
                text = getattr(block, "text", None)
            if text:
                parts.append(str(text))
        return "\n".join(parts)


def ensure_runtime_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)


def get_db_connection(db_path: Path = DEFAULT_DB_PATH) -> sqlite3.Connection:
    ensure_runtime_dirs()
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at TEXT NOT NULL,
            ai_provider TEXT NOT NULL,
            ai_model TEXT NOT NULL,
            followings_limit INTEGER NOT NULL,
            max_followers INTEGER NOT NULL,
            source_count INTEGER NOT NULL,
            discovered_count INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS known_followings (
            source_username TEXT NOT NULL,
            followed_username TEXT NOT NULL,
            first_seen_run_id INTEGER NOT NULL,
            last_seen_run_id INTEGER NOT NULL,
            PRIMARY KEY (source_username, followed_username)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS discoveries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id INTEGER NOT NULL,
            source_username TEXT NOT NULL,
            username TEXT NOT NULL,
            name TEXT,
            description TEXT,
            followers INTEGER,
            following INTEGER,
            classification TEXT NOT NULL,
            twitter_url TEXT NOT NULL,
            discovered_at TEXT NOT NULL,
            UNIQUE (run_id, source_username, username)
        )
        """
    )
    conn.commit()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def create_run(conn: sqlite3.Connection, settings: Settings, source_count: int) -> int:
    cursor = conn.execute(
        """
        INSERT INTO runs (
            started_at, ai_provider, ai_model, followings_limit, max_followers, source_count
        )
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            utc_now(),
            settings.ai_provider,
            settings.ai_model,
            settings.followings_limit,
            settings.max_followers,
            source_count,
        ),
    )
    conn.commit()
    return int(cursor.lastrowid)


def get_new_followings(
    conn: sqlite3.Connection,
    run_id: int,
    source_username: str,
    followings: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    new_followings: list[dict[str, Any]] = []

    for following in followings:
        username = str(following.get("userName") or "").lstrip("@").lower()
        if not username:
            continue

        existing = conn.execute(
            """
            SELECT 1
            FROM known_followings
            WHERE source_username = ? AND followed_username = ?
            """,
            (source_username, username),
        ).fetchone()
        if existing is None:
            new_followings.append(dict(following))

        conn.execute(
            """
            INSERT INTO known_followings (
                source_username, followed_username, first_seen_run_id, last_seen_run_id
            )
            VALUES (?, ?, ?, ?)
            ON CONFLICT(source_username, followed_username) DO UPDATE SET
                last_seen_run_id = excluded.last_seen_run_id
            """,
            (source_username, username, run_id, run_id),
        )

    conn.commit()
    return new_followings


def save_discovery(
    conn: sqlite3.Connection,
    run_id: int,
    source_username: str,
    user: Mapping[str, Any],
    classification: str,
) -> None:
    username = str(user.get("userName") or "").lstrip("@")
    conn.execute(
        """
        INSERT OR IGNORE INTO discoveries (
            run_id, source_username, username, name, description, followers, following,
            classification, twitter_url, discovered_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id,
            source_username,
            username.lower(),
            user.get("name") or "",
            user.get("description") or "",
            user.get("followers"),
            user.get("following"),
            classification,
            f"https://twitter.com/{username}",
            utc_now(),
        ),
    )
    conn.commit()


def update_run_discovered_count(conn: sqlite3.Connection, run_id: int) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS count FROM discoveries WHERE run_id = ?",
        (run_id,),
    ).fetchone()
    discovered_count = int(row["count"])
    conn.execute(
        "UPDATE runs SET discovered_count = ? WHERE id = ?",
        (discovered_count, run_id),
    )
    conn.commit()
    return discovered_count


def load_discoveries_for_run(
    conn: sqlite3.Connection,
    run_id: int,
) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            """
            SELECT source_username, username, name, description, followers, following,
                   classification, twitter_url, discovered_at
            FROM discoveries
            WHERE run_id = ?
            ORDER BY
                CASE classification
                    WHEN 'Project' THEN 1
                    WHEN 'Individual' THEN 2
                    ELSE 3
                END,
                source_username,
                username
            """,
            (run_id,),
        ).fetchall()
    )


def render_account_card(row: Mapping[str, Any]) -> str:
    username = html.escape(str(row["username"]))
    name = html.escape(str(row["name"] or username))
    description = html.escape(str(row["description"] or "No bio available."))
    source = html.escape(str(row["source_username"]))
    twitter_url = html.escape(str(row["twitter_url"]))
    followers = html.escape(str(row["followers"] if row["followers"] is not None else "unknown"))
    following = html.escape(str(row["following"] if row["following"] is not None else "unknown"))

    return f"""
        <article class="account">
            <h3><a href="{twitter_url}" target="_blank" rel="noreferrer">@{username}</a></h3>
            <p class="name">{name}</p>
            <p>{description}</p>
            <p class="meta">Source: @{source} | Followers: {followers} | Following: {following}</p>
        </article>
    """


def render_section(title: str, rows: Sequence[Mapping[str, Any]]) -> str:
    if not rows:
        return f"""
        <section>
            <h2>{html.escape(title)} (0)</h2>
            <p>No accounts in this group.</p>
        </section>
        """

    cards = "\n".join(render_account_card(row) for row in rows)
    return f"""
        <section>
            <h2>{html.escape(title)} ({len(rows)})</h2>
            <div class="grid">
                {cards}
            </div>
        </section>
    """


def generate_html_report(
    conn: sqlite3.Connection,
    run_id: int,
    report_path: Path = DEFAULT_REPORT_PATH,
) -> None:
    rows = load_discoveries_for_run(conn, run_id)
    grouped = {label: [] for label in CLASSIFICATIONS}
    for row in rows:
        grouped.get(row["classification"], grouped["Unclear"]).append(row)

    total = len(rows)
    run = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    generated_at = html.escape(utc_now())
    model_name = html.escape(str(run["ai_model"] if run else "unknown"))
    provider = html.escape(str(run["ai_provider"] if run else "unknown"))

    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        f"""<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Twitter Tracker Results</title>
    <style>
        :root {{
            color-scheme: light;
            --ink: #1d2329;
            --muted: #5a6673;
            --line: #d8dee6;
            --panel: #ffffff;
            --page: #f3f6f8;
            --accent: #0f7b6c;
        }}
        * {{ box-sizing: border-box; }}
        body {{
            margin: 0;
            font-family: Arial, Helvetica, sans-serif;
            color: var(--ink);
            background: var(--page);
            line-height: 1.5;
        }}
        header, main {{
            width: min(1080px, calc(100% - 32px));
            margin: 0 auto;
        }}
        header {{
            padding: 32px 0 12px;
        }}
        h1 {{
            margin: 0 0 8px;
            font-size: 28px;
        }}
        h2 {{
            margin: 32px 0 12px;
            font-size: 22px;
        }}
        h3 {{
            margin: 0 0 6px;
            font-size: 17px;
        }}
        a {{
            color: var(--accent);
            text-decoration: none;
        }}
        a:hover {{ text-decoration: underline; }}
        .summary {{
            color: var(--muted);
            margin: 0;
        }}
        .grid {{
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
            gap: 12px;
        }}
        .account {{
            background: var(--panel);
            border: 1px solid var(--line);
            border-radius: 8px;
            padding: 14px;
        }}
        .account p {{
            margin: 8px 0 0;
        }}
        .name {{
            font-weight: 700;
        }}
        .meta {{
            color: var(--muted);
            font-size: 14px;
        }}
        footer {{
            width: min(1080px, calc(100% - 32px));
            margin: 32px auto;
            color: var(--muted);
            font-size: 14px;
        }}
    </style>
</head>
<body>
    <header>
        <h1>Twitter Tracker Results</h1>
        <p class="summary">Run {run_id} | New accounts: {total} | AI: {provider} / {model_name} | Generated: {generated_at}</p>
    </header>
    <main>
        {render_section("Projects", grouped["Project"])}
        {render_section("Individuals", grouped["Individual"])}
        {render_section("Unclear", grouped["Unclear"])}
    </main>
    <footer>
        Handles are tracked from the first {run["followings_limit"] if run else 20} followings returned by the Twitter API and filtered at {run["max_followers"] if run else 5000} followers or fewer.
    </footer>
</body>
</html>
""",
        encoding="utf-8",
    )


def run_tracker(settings: Settings) -> int:
    handles = load_handles(settings.handles_path)
    if not handles:
        raise RuntimeError("No handles found. Add one Twitter/X handle per line in handles.txt.")

    with get_db_connection(settings.db_path) as conn:
        init_db(conn)
        run_id = create_run(conn, settings, source_count=len(handles))
        classifier = AIClassifier(settings)

        print(f"Run {run_id}: tracking {len(handles)} source handle(s)")
        print(
            f"Fetching up to {settings.followings_limit} followings per handle, "
            f"keeping accounts with {settings.max_followers} followers or fewer."
        )

        for index, source_username in enumerate(handles, start=1):
            print(f"[{index}/{len(handles)}] @{source_username}: fetching followings")
            try:
                followings = fetch_twitter_followings(source_username, settings)
            except RuntimeError as exc:
                print(f"  skipped: {exc}")
                continue

            new_followings = get_new_followings(conn, run_id, source_username, followings)
            print(f"  {len(new_followings)} new matching following(s)")

            for user in new_followings:
                username = user.get("userName") or ""
                try:
                    classification = classifier.classify(user)
                except Exception as exc:
                    classification = "Unclear"
                    print(f"  @{username}: AI classification failed, saved as Unclear ({exc})")
                else:
                    print(f"  @{username}: {classification}")
                save_discovery(conn, run_id, source_username, user, classification)

            if index < len(handles) and settings.request_delay_seconds:
                time.sleep(settings.request_delay_seconds)

        discovered_count = update_run_discovered_count(conn, run_id)
        generate_html_report(conn, run_id, settings.report_path)

    print(f"Done. New accounts saved: {discovered_count}")
    print(f"Open the report: {settings.report_path}")
    return run_id


def main() -> None:
    load_dotenv(ROOT_DIR / ".env")
    settings = load_settings()
    run_tracker(settings)


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as exc:
        print(f"Error: {exc}")
        raise SystemExit(1)
