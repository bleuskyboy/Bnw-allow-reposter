
import os
import json
import time
import logging
from pathlib import Path
from datetime import datetime, timezone

from atproto import Client


# ============================================================
# BLACKANDWHITES ALLOWLIST REPOSTER
# ============================================================

TARGET_ACCOUNT = "blackandwhites.bsky.social"

ALLOWLIST_URI = (
    "at://did:plc:crcxbcn3sz46ikowj4oxloie/"
    "app.bsky.graph.list/3n574odupbz2w"
)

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
# STATE
# ============================================================

def load_state():
    if not STATE_FILE.exists():
        return {
            "initialized": False,
            "watermark": None,
            "pending": [],
            "seen_uris": [],
        }

    try:
        with STATE_FILE.open("r", encoding="utf-8") as file:
            state = json.load(file)

        state.setdefault("initialized", False)
        state.setdefault("watermark", None)
        state.setdefault("pending", [])
        state.setdefault("seen_uris", [])

        return state

    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(
            f"Statebestand kan niet worden gelezen: {error}"
        )


def save_state(state):
    temporary_file = STATE_FILE.with_suffix(".tmp")

    with temporary_file.open("w", encoding="utf-8") as file:
        json.dump(state, file, indent=2, ensure_ascii=False)

    temporary_file.replace(STATE_FILE)


# ============================================================
# POST HELPERS
# ============================================================

def get_record_text(record):
    return getattr(record, "text", "") or ""


def has_trigger(text):
    return any(emoji in text for emoji in TRIGGER_EMOJIS)


def get_embed_type(embed):
    if embed is None:
        return ""

    return type(embed).__name__


def has_own_media(post):
    """
    Alleen rechtstreekse afbeeldingen en video's.
    Quote-post embeds worden bewust uitgesloten.
    """

    embed = getattr(post.record, "embed", None)

    if embed is None:
        return False

    embed_type = get_embed_type(embed)

    accepted_types = {
        "AppBskyEmbedImages",
        "AppBskyEmbedVideo",
    }

    return embed_type in accepted_types


def is_repost(feed_item):
    return getattr(feed_item, "reason", None) is not None


def get_created_at(post):
    value = getattr(post.record, "created_at", None)

    if not value:
        return None

    try:
        parsed = datetime.fromisoformat(
            value.replace("Z", "+00:00")
        )

        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)

        return parsed

    except (ValueError, AttributeError):
        return None


def post_is_eligible(feed_item):
    post = feed_item.post

    if is_repost(feed_item):
        return False

    if not has_own_media(post):
        return False

    text = get_record_text(post.record)

    if not has_trigger(text):
        return False

    return True


# ============================================================
# LIST FEED
# ============================================================

def fetch_list_posts(client):
    cursor = None
    collected = []
    newest_timestamp = None

    for page_number in range(MAX_PAGES):

        params = {
            "list": ALLOWLIST_URI,
            "limit": PAGE_SIZE,
        }

        if cursor:
            params["cursor"] = cursor

        response = client.app.bsky.feed.get_list_feed(params)

        feed_items = getattr(response, "feed", []) or []

        if not feed_items:
            break

        for item in feed_items:
            post = item.post
            created_at = get_created_at(post)

            if created_at:
                if (
                    newest_timestamp is None
                    or created_at > newest_timestamp
                ):
                    newest_timestamp = created_at

            collected.append(item)

        cursor = getattr(response, "cursor", None)

        if not cursor:
            break

        logging.info(
            "Lijstpagina %s verwerkt: %s berichten",
            page_number + 1,
            len(feed_items),
        )

    return collected, newest_timestamp


# ============================================================
# INITIAL BASELINE
# ============================================================

def initialize_baseline(state, newest_timestamp):

    state["initialized"] = True

    if newest_timestamp:
        state["watermark"] = newest_timestamp.isoformat()

    save_state(state)

    logging.info(
        "Eerste uitvoering: baseline opgeslagen. "
        "Er worden nu geen oude berichten gerepost."
    )


# ============================================================
# ADD NEW POSTS TO PENDING QUEUE
# ============================================================

def add_new_candidates(feed_items, state):

    watermark_value = state.get("watermark")

    if not watermark_value:
        return None

    watermark = datetime.fromisoformat(watermark_value)

    pending_uris = {
        item["uri"]
        for item in state["pending"]
    }

    seen_uris = set(state["seen_uris"])

    newest_timestamp = watermark

    candidates = []

    for feed_item in feed_items:

        post = feed_item.post
        uri = post.uri

        created_at = get_created_at(post)

        if not created_at:
            continue

        if created_at > newest_timestamp:
            newest_timestamp = created_at

        if created_at <= watermark:
            continue

        if uri in pending_uris or uri in seen_uris:
            continue

        if not post_is_eligible(feed_item):
            continue

        candidates.append({
            "uri": uri,
            "cid": post.cid,
            "created_at": created_at.isoformat(),
            "author": getattr(post.author, "handle", ""),
            "text": get_record_text(post.record),
        })

        pending_uris.add(uri)

    candidates.sort(
        key=lambda item: item["created_at"]
    )

    state["pending"].extend(candidates)

    state["pending"].sort(
        key=lambda item: item["created_at"]
    )

    state["watermark"] = newest_timestamp.isoformat()

    save_state(state)

    logging.info(
        "%s nieuwe geschikte berichten toegevoegd aan wachtrij.",
        len(candidates),
    )

    return len(candidates)


# ============================================================
# REPOST QUEUE
# ============================================================

def repost_pending(client, state, max_count):

    successful = 0

    while state["pending"] and successful < max_count:

        item = state["pending"][0]

        uri = item["uri"]
        cid = item["cid"]

        try:

            client.repost(uri, cid)

            logging.info(
                "REPOST OK | @%s | %s",
                item.get("author", "unknown"),
                uri,
            )

            state["seen_uris"].append(uri)
            state["pending"].pop(0)

            successful += 1

            save_state(state)

            time.sleep(SLEEP_SECONDS)

        except Exception as error:

            logging.error(
                "Repost mislukt voor %s: %s",
                uri,
                error,
            )

            # Bewaar het bericht voor een volgende uitvoering.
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
            "GitHub Secrets ontbreken: "
            "BSKY_USERNAME en BSKY_PASSWORD"
        )

    logging.info("BlackAndWhites Allowlist Reposter gestart.")

    client = Client()
    client.login(username, password)

    logging.info("Ingelogd als %s", username)

    if username.lower() != TARGET_ACCOUNT.lower():
        logging.warning(
            "Ingelogd account is %s; verwacht werd %s.",
            username,
            TARGET_ACCOUNT,
        )

    state = load_state()

    feed_items, newest_timestamp = fetch_list_posts(client)

    logging.info(
        "Totaal opgehaalde lijstberichten: %s",
        len(feed_items),
    )

    # Eerste uitvoering: alleen baseline vastleggen.
    if not state["initialized"]:

        initialize_baseline(state, newest_timestamp)

        logging.info("Klaar: eerste uitvoering afgerond.")
        return

    # Nieuwe geschikte berichten verzamelen.
    add_new_candidates(feed_items, state)

    # Maximaal 50 reposts totaal per uitvoering.
    total_reposted = repost_pending(
        client,
        state,
        MAX_REPOSTS_PER_RUN,
    )

    logging.info("------------------------------------")
    logging.info("RUN VOLTOOID")
    logging.info("Aantal reposts: %s", total_reposted)
    logging.info(
        "Resterend in wachtrij: %s",
        len(state["pending"]),
    )
    logging.info("------------------------------------")

    save_state(state)


if __name__ == "__main__":
    main()
