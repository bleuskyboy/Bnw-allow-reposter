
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

TRIGGER_EMOJIS = ("🤍🖤", "🖤🤍")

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
# GENERAL HELPERS
# ============================================================

def get_value(obj, key, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def get_type(obj):
    if obj is None:
        return ""

    value = get_value(obj, "$type", "")

    if value:
        return str(value)

    return type(obj).__name__


def get_created_at(post):
    record = get_value(post, "record")
    value = get_value(record, "created_at")

    if not value:
        value = get_value(post, "indexed_at")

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

    except (ValueError, TypeError):
        return None


def get_text(post):
    record = get_value(post, "record")
    return get_value(record, "text", "") or ""


def has_trigger(post):
    text = get_text(post)

    return any(
        trigger in text
        for trigger in TRIGGER_EMOJIS
    )


# ============================================================
# MEDIA DETECTION
# ============================================================

def is_direct_image_or_video(embed):
    """
    Accept direct image and video embeds only.

    Supports both record embed types and feed-view embed types.
    Explicitly rejects quote and quote-with-media embeds.
    """

    if embed is None:
        return False

    embed_type = get_type(embed)

    accepted = {
        "app.bsky.embed.images",
        "app.bsky.embed.images#view",
        "app.bsky.embed.video",
        "app.bsky.embed.video#view",
        "AppBskyEmbedImages",
        "AppBskyEmbedImagesView",
        "AppBskyEmbedVideo",
        "AppBskyEmbedVideoView",
    }

    return embed_type in accepted


def has_own_media(post):

    # Feed-view embed: normally available on post.embed.
    view_embed = get_value(post, "embed")

    if is_direct_image_or_video(view_embed):
        return True

    # Original record embed.
    record = get_value(post, "record")
    record_embed = get_value(record, "embed")

    if is_direct_image_or_video(record_embed):
        return True

    return False


# ============================================================
# REPOST AND REPLY FILTERS
# ============================================================

def is_repost(feed_item):
    return get_value(feed_item, "reason") is not None


def is_eligible(feed_item):

    post = get_value(feed_item, "post")

    if post is None:
        return False, "missing_post"

    if is_repost(feed_item):
        return False, "repost"

    if not has_own_media(post):
        return False, "no_direct_photo_or_video"

    if not has_trigger(post):
        return False, "missing_trigger"

    return True, "eligible"


# ============================================================
# STATE
# ============================================================

def load_state():

    if not STATE_FILE.exists():
        return {
            "pending": [],
            "seen_uris": [],
        }

    with STATE_FILE.open("r", encoding="utf-8") as file:
        state = json.load(file)

    state.setdefault("pending", [])
    state.setdefault("seen_uris", [])

    return state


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
# FETCH LIST FEED
# ============================================================

def fetch_recent_posts(client):

    cutoff = (
        datetime.now(timezone.utc)
        - timedelta(hours=LOOKBACK_HOURS)
    )

    logging.info("====================================")
    logging.info("LOOKBACK: %s UUR", LOOKBACK_HOURS)
    logging.info("Vanaf UTC: %s", cutoff.isoformat())
    logging.info("====================================")

    cursor = None
    recent_items = []
    total_scanned = 0

    for page in range(1, MAX_PAGES + 1):

        params = {
            "list": ALLOWLIST_URI,
            "limit": PAGE_SIZE,
        }

        if cursor:
            params["cursor"] = cursor

        response = client.app.bsky.feed.get_list_feed(params)

        feed = get_value(response, "feed", []) or []

        if not feed:
            break

        total_scanned += len(feed)

        oldest_date_on_page = None

        for item in feed:

            post = get_value(item, "post")
            created_at = get_created_at(post)

            if created_at is None:
                logging.warning(
                    "Bericht zonder herkenbare datum overgeslagen."
                )
                continue

            if (
                oldest_date_on_page is None
                or created_at < oldest_date_on_page
            ):
                oldest_date_on_page = created_at

            if created_at >= cutoff:
                recent_items.append(item)

        logging.info(
            "Pagina %s: %s opgehaald, totaal binnen lookback: %s",
            page,
            len(feed),
            len(recent_items),
        )

        # Feed is newest-first. Stop zodra we voorbij de grens zijn.
        if (
            oldest_date_on_page is not None
            and oldest_date_on_page < cutoff
        ):
            break

        cursor = get_value(response, "cursor")

        if not cursor:
            break

    logging.info("Totaal gescand: %s", total_scanned)
    logging.info("Binnen 2 uur: %s", len(recent_items))

    return recent_items


# ============================================================
# ADD CANDIDATES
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
        "no_media": 0,
        "no_trigger": 0,
        "invalid_date": 0,
    }

    candidates = []

    for feed_item in feed_items:

        post = get_value(feed_item, "post")
        uri = get_value(post, "uri")

        if not uri:
            continue

        if uri in pending_uris or uri in seen_uris:
            counters["already_seen"] += 1
            continue

        eligible, reason = is_eligible(feed_item)

        if not eligible:

            if reason == "repost":
                counters["repost"] += 1
            elif reason == "no_direct_photo_or_video":
                counters["no_media"] += 1
            else:
                counters["no_trigger"] += 1

            continue

        created_at = get_created_at(post)

        if created_at is None:
            counters["invalid_date"] += 1
            continue

        author = get_value(post, "author")
        handle = get_value(author, "handle", "unknown")

        candidates.append({
            "uri": uri,
            "cid": get_value(post, "cid"),
            "created_at": created_at.isoformat(),
            "author": handle,
            "text": get_text(post),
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
        "Nieuwe berichten in wachtrij: %s",
        len(candidates),
    )

    logging.info(
        "Totale wachtrij: %s",
        len(state["pending"]),
    )

    save_state(state)


# ============================================================
# REPOST
# ============================================================

def repost_pending(client, state):

    successful = 0

    while (
        state["pending"]
        and successful < MAX_REPOSTS_PER_RUN
    ):

        item = state["pending"][0]

        try:

            client.repost(
                item["uri"],
                item["cid"],
            )

            logging.info(
                "REPOST SUCCES | @%s | %s",
                item["author"],
                item["uri"],
            )

            state["seen_uris"].append(item["uri"])
            state["pending"].pop(0)

            successful += 1

            save_state(state)

            time.sleep(SLEEP_SECONDS)

        except Exception as error:

            logging.error(
                "REPOST FOUT | @%s | %s",
                item.get("author", "unknown"),
                error,
            )

            # Bewaar mislukte post voor volgende run.
            break

    return successful


# ============================================================
# MAIN
# ============================================================

def main():

    username = os.getenv("BSKY_USERNAME")
    password = os.getenv("BSKY_PASSWORD")

    if not username or not password:
        raise RuntimeError(
            "BSKY_USERNAME of BSKY_PASSWORD ontbreekt."
        )

    if username.lower() != TARGET_ACCOUNT.lower():
        raise RuntimeError(
            f"Verkeerd account. Verwacht {TARGET_ACCOUNT}"
        )

    logging.info("BlackAndWhites reposter gestart.")

    client = Client()
    client.login(username, password)

    logging.info("Ingelogd als %s", username)

    state = load_state()

    feed_items = fetch_recent_posts(client)

    add_candidates(feed_items, state)

    reposted = repost_pending(client, state)

    save_state(state)

    logging.info("====================================")
    logging.info("RUN VOLTOOID")
    logging.info("Lookback: %s uur", LOOKBACK_HOURS)
    logging.info("Reposts: %s", reposted)
    logging.info("Wachtrij: %s", len(state["pending"]))
    logging.info("====================================")


if __name__ == "__main__":
    main()
