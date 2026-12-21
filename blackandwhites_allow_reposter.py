
import os
import json
import time
import logging
from pathlib import Path
from datetime import datetime, timezone, timedelta

from atproto import Client


# ============================================================
# CONFIGURATION
# ============================================================

TARGET_ACCOUNT = "blackandwhites.bsky.social"

ALLOWLIST_URI = (
    "at://did:plc:crcxbcn3sz46ikowj4oxloie/"
    "app.bsky.graph.list/3n574odupbz2w"
)

LOOKBACK_HOURS = 2

TRIGGER_EMOJIS = (
    "🤍🖤",
    "🖤🤍",
)

MAX_REPOSTS_PER_RUN = 50
PAGE_SIZE = 100
MAX_PAGES = 30
SLEEP_SECONDS = 1.5

STATE_FILE = Path("blackandwhites_allow_state.json")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)


# ============================================================
# TIME
# ============================================================

def now_utc():
    return datetime.now(timezone.utc)


def parse_dt(value):
    if not value:
        return None

    try:
        if isinstance(value, datetime):
            result = value
        else:
            result = datetime.fromisoformat(
                str(value).replace("Z", "+00:00")
            )

        if result.tzinfo is None:
            result = result.replace(tzinfo=timezone.utc)

        return result.astimezone(timezone.utc)

    except Exception:
        return None


def get_attr(obj, path, default=None):
    current = obj

    for name in path.split("."):
        if current is None:
            return default

        current = getattr(current, name, None)

    return default if current is None else current


def post_datetime(post):
    return (
        parse_dt(get_attr(post, "record.created_at"))
        or parse_dt(get_attr(post, "indexed_at"))
    )


# ============================================================
# MEDIA DETECTION
# Based on existing working HotBleusky scripts
# ============================================================

def embed_type(post):

    for embed in (
        get_attr(post, "record.embed"),
        get_attr(post, "embed"),
    ):

        if embed is None:
            continue

        blob = " ".join((
            embed.__class__.__name__.lower(),
            str(getattr(embed, "py_type", "") or "").lower(),
            str(getattr(embed, "$type", "") or "").lower(),
        ))

        if (
            "record_with_media" in blob
            or "recordwithmedia" in blob
        ):
            return "quote_media"

        if "images" in blob:
            return "images"

        if "video" in blob:
            return "video"

        if "external" in blob:
            return "external"

        if "record" in blob:
            return "quote"

    return "none"


def has_media(post):
    return embed_type(post) in {
        "images",
        "video",
    }


def is_quote(post):
    return embed_type(post) in {
        "quote",
        "quote_media",
    }


# ============================================================
# POST FILTERS
# ============================================================

def get_text(post):
    return get_attr(post, "record.text", "") or ""


def has_trigger(post):

    text = get_text(post)

    return any(
        emoji in text
        for emoji in TRIGGER_EMOJIS
    )


def is_repost_feed_item(item):

    reason = getattr(item, "reason", None)

    return (
        reason is not None
        and "repost" in reason.__class__.__name__.lower()
    )


def is_reply(post):
    return get_attr(post, "record.reply") is not None


def suitable(feed_item):

    post = feed_item.post

    if is_repost_feed_item(feed_item):
        return False, "repost"

    if is_quote(post):
        return False, "quote"

    if not has_media(post):
        return False, "no_media"

    if not has_trigger(post):
        return False, "no_trigger"

    # Replies with their own direct media are allowed.
    return True, "eligible"


# ============================================================
# STATE
# ============================================================

def load_state():

    default = {
        "pending": [],
        "seen_uris": [],
        "liked_uris": [],
    }

    if not STATE_FILE.exists():
        return default

    try:
        with STATE_FILE.open("r", encoding="utf-8") as file:
            state = json.load(file)

        for key, value in default.items():
            state.setdefault(key, value)

        # Compatibility with existing pending queue.
        for item in state["pending"]:
            item.setdefault("reposted", False)

        return state

    except Exception as error:
        raise RuntimeError(
            f"Statebestand lezen mislukt: {error}"
        )


def save_state(state):

    temporary = STATE_FILE.with_suffix(".tmp")

    with temporary.open("w", encoding="utf-8") as file:
        json.dump(
            state,
            file,
            indent=2,
            ensure_ascii=False,
        )

    temporary.replace(STATE_FILE)


# ============================================================
# FETCH ALLOWLIST FEED
# ============================================================

def fetch_recent_posts(client):

    cutoff = now_utc() - timedelta(
        hours=LOOKBACK_HOURS
    )

    logging.info("====================================")
    logging.info("LOOKBACK: %s UUR", LOOKBACK_HOURS)
    logging.info("Vanaf UTC: %s", cutoff.isoformat())
    logging.info("====================================")

    cursor = None
    recent_posts = []
    total_scanned = 0

    for page in range(1, MAX_PAGES + 1):

        params = {
            "list": ALLOWLIST_URI,
            "limit": PAGE_SIZE,
        }

        if cursor:
            params["cursor"] = cursor

        response = client.app.bsky.feed.get_list_feed(
            params
        )

        feed = response.feed or []

        if not feed:
            break

        total_scanned += len(feed)

        dates = []

        for item in feed:

            created = post_datetime(item.post)

            if created is None:
                continue

            dates.append(created)

            if created >= cutoff:
                recent_posts.append(item)

        logging.info(
            "Pagina %s: %s berichten | "
            "%s binnen lookback",
            page,
            len(feed),
            len(recent_posts),
        )

        if dates and min(dates) < cutoff:
            break

        cursor = response.cursor

        if not cursor:
            break

    logging.info(
        "Totaal gescand: %s",
        total_scanned,
    )

    logging.info(
        "Berichten binnen %s uur: %s",
        LOOKBACK_HOURS,
        len(recent_posts),
    )

    return recent_posts


# ============================================================
# BUILD QUEUE
# ============================================================

def add_candidates(feed_items, state):

    pending_uris = {
        item["uri"]
        for item in state["pending"]
    }

    seen_uris = set(state["seen_uris"])

    counters = {
        "eligible": 0,
        "already_seen": 0,
        "repost": 0,
        "quote": 0,
        "no_media": 0,
        "no_trigger": 0,
    }

    candidates = []

    for feed_item in feed_items:

        post = feed_item.post
        uri = post.uri

        if uri in pending_uris or uri in seen_uris:
            counters["already_seen"] += 1
            continue

        valid, reason = suitable(feed_item)

        if not valid:
            counters[reason] += 1
            continue

        created = post_datetime(post)

        if not created:
            continue

        candidates.append({
            "uri": uri,
            "cid": post.cid,
            "created_at": created.isoformat(),
            "author": post.author.handle,
            "text": get_text(post),
            "reposted": False,
        })

        pending_uris.add(uri)
        counters["eligible"] += 1

    candidates.sort(
        key=lambda item: item["created_at"]
    )

    state["pending"].extend(candidates)

    state["pending"].sort(
        key=lambda item: item["created_at"]
    )

    logging.info("========== SELECTIE ==========")

    for name, count in counters.items():
        logging.info("%s: %s", name, count)

    logging.info(
        "Nieuwe kandidaten: %s",
        len(candidates),
    )

    logging.info(
        "Totaal in wachtrij: %s",
        len(state["pending"]),
    )

    save_state(state)


# ============================================================
# REPOST + LIKE QUEUE
# ============================================================

def repost_and_like_pending(client, state):

    reposted_count = 0
    liked_count = 0
    failed_likes = 0

    liked_uris = set(state["liked_uris"])

    while (
        state["pending"]
        and reposted_count < MAX_REPOSTS_PER_RUN
    ):

        item = state["pending"][0]

        uri = item["uri"]
        cid = item["cid"]
        author = item["author"]

        # ----------------------------------------------------
        # STEP 1: REPOST
        # ----------------------------------------------------

        if not item.get("reposted", False):

            try:

                client.repost(uri, cid)

                item["reposted"] = True
                reposted_count += 1

                # Save immediately after successful repost.
                save_state(state)

                logging.info(
                    "REPOST OK | @%s | %s",
                    author,
                    uri,
                )

                time.sleep(SLEEP_SECONDS)

            except Exception as error:

                logging.error(
                    "REPOST FOUT | @%s | %s | %s",
                    author,
                    uri,
                    error,
                )

                break

        # ----------------------------------------------------
        # STEP 2: LIKE
        # ----------------------------------------------------

        if uri not in liked_uris:

            try:

                client.like(uri, cid)

                liked_uris.add(uri)
                state["liked_uris"] = sorted(liked_uris)

                liked_count += 1

                logging.info(
                    "LIKE OK | @%s | %s",
                    author,
                    uri,
                )

                save_state(state)

                time.sleep(SLEEP_SECONDS)

            except Exception as error:

                error_text = str(error).lower()

                # An existing like is also considered completed.
                if (
                    "already exists" in error_text
                    or "duplicate" in error_text
                ):

                    liked_uris.add(uri)
                    state["liked_uris"] = sorted(liked_uris)

                    logging.info(
                        "LIKE BESTOND AL | @%s | %s",
                        author,
                        uri,
                    )

                    save_state(state)

                else:

                    failed_likes += 1

                    logging.error(
                        "LIKE FOUT | @%s | %s | %s",
                        author,
                        uri,
                        error,
                    )

                    # Keep item in queue.
                    # Next run retries the like without reposting.
                    break

        # ----------------------------------------------------
        # STEP 3: COMPLETE ITEM
        # ----------------------------------------------------

        state["seen_uris"].append(uri)
        state["seen_uris"] = list(
            dict.fromkeys(state["seen_uris"])
        )

        state["pending"].pop(0)

        save_state(state)

    return {
        "reposted": reposted_count,
        "liked": liked_count,
        "failed_likes": failed_likes,
    }


# ============================================================
# MAIN
# ============================================================

def main():

    username = os.getenv("BSKY_USERNAME")
    password = os.getenv("BSKY_PASSWORD")

    if not username or not password:
        raise RuntimeError(
            "BSKY_USERNAME / BSKY_PASSWORD ontbreken."
        )

    if username.lower() != TARGET_ACCOUNT.lower():
        raise RuntimeError(
            f"Verkeerd account. Verwacht: {TARGET_ACCOUNT}"
        )

    logging.info(
        "BlackAndWhites Allowlist Reposter gestart."
    )

    client = Client()
    client.login(username, password)

    logging.info(
        "Ingelogd als %s",
        username,
    )

    state = load_state()

    feed_items = fetch_recent_posts(client)

    add_candidates(feed_items, state)

    result = repost_and_like_pending(
        client,
        state,
    )

    save_state(state)

    logging.info("====================================")
    logging.info("RUN VOLTOOID")
    logging.info("Lookback: %s uur", LOOKBACK_HOURS)
    logging.info("Reposts: %s", result["reposted"])
    logging.info("Likes: %s", result["liked"])
    logging.info(
        "Mislukte likes: %s",
        result["failed_likes"],
    )
    logging.info(
        "Resterende wachtrij: %s",
        len(state["pending"]),
    )
    logging.info(
        "Totaal verwerkte URI's: %s",
        len(state["seen_uris"]),
    )
    logging.info("====================================")


if __name__ == "__main__":
    main()
