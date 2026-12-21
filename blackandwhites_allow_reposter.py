
import os
import json
import time
import logging
from pathlib import Path
from datetime import datetime, timezone, timedelta

from atproto import Client


# ============================================================
# SETTINGS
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
# STATE
# ============================================================

def load_state():
    if not STATE_FILE.exists():
        return {
            "pending": [],
            "seen_uris": [],
        }

    try:
        with STATE_FILE.open("r", encoding="utf-8") as file:
            state = json.load(file)

        state.setdefault("pending", [])
        state.setdefault("seen_uris", [])

        return state

    except Exception as error:
        raise RuntimeError(
            f"Kan statebestand niet lezen: {error}"
        )


def save_state(state):
    temporary_file = STATE_FILE.with_suffix(".tmp")

    with temporary_file.open("w", encoding="utf-8") as file:
        json.dump(
            state,
            file,
            indent=2,
            ensure_ascii=False,
        )

    temporary_file.replace(STATE_FILE)


# ============================================================
# POST HELPERS
# ============================================================

def get_created_at(post):
    value = getattr(post.record, "created_at", None)

    if not value:
        return None

    try:
        result = datetime.fromisoformat(
            value.replace("Z", "+00:00")
        )

        if result.tzinfo is None:
            result = result.replace(tzinfo=timezone.utc)

        return result.astimezone(timezone.utc)

    except (ValueError, AttributeError):
        return None


def get_post_text(post):
    return getattr(post.record, "text", "") or ""


def has_trigger(post):
    text = get_post_text(post)

    return any(
        trigger in text
        for trigger in TRIGGER_EMOJIS
    )


def has_own_media(post):
    """
    Alleen eigen afbeeldingen en video's.
    Quote-posts en quote-with-media worden uitgesloten.
    """

    embed = getattr(post.record, "embed", None)

    if embed is None:
        embed = getattr(post, "embed", None)

    if embed is None:
        return False

    class_name = type(embed).__name__

    # Atproto model classes
    if class_name == "AppBskyEmbedImages":
        return True

    if class_name == "AppBskyEmbedVideo":
        return True

    # Fallback voor modellen die als dictionary binnenkomen
    if isinstance(embed, dict):
        embed_type = embed.get("$type", "")

        if embed_type == "app.bsky.embed.images":
            return True

        if embed_type == "app.bsky.embed.video":
            return True

    return False


def is_repost(feed_item):
    return getattr(feed_item, "reason", None) is not None


def is_eligible(feed_item):
    post = feed_item.post

    if is_repost(feed_item):
        return False

    if not has_own_media(post):
        return False

    if not has_trigger(post):
        return False

    return True


# ============================================================
# FETCH LIST FEED - LOOKBACK
# ============================================================

def fetch_recent_posts(client):

    cutoff = (
        datetime.now(timezone.utc)
        - timedelta(hours=LOOKBACK_HOURS)
    )

    logging.info(
        "Lookback actief: laatste %s uur.",
        LOOKBACK_HOURS,
    )

    logging.info(
        "Berichten vanaf: %s",
        cutoff.isoformat(),
    )

    cursor = None
    recent_items = []
    reached_cutoff = False

    for page_number in range(1, MAX_PAGES + 1):

        params = {
            "list": ALLOWLIST_URI,
            "limit": PAGE_SIZE,
        }

        if cursor:
            params["cursor"] = cursor

        response = client.app.bsky.feed.get_list_feed(
            params
        )

        feed_items = getattr(response, "feed", []) or []

        if not feed_items:
            break

        page_dates = []

        for item in feed_items:

            created_at = get_created_at(item.post)

            if not created_at:
                continue

            page_dates.append(created_at)

            if created_at >= cutoff:
                recent_items.append(item)

        logging.info(
            "Pagina %s: %s berichten opgehaald, "
            "%s binnen lookback.",
            page_number,
            len(feed_items),
            sum(
                1 for item in feed_items
                if (
                    get_created_at(item.post)
                    and get_created_at(item.post) >= cutoff
                )
            ),
        )

        # Feed is normaal nieuwste eerst.
        if page_dates and min(page_dates) < cutoff:
            reached_cutoff = True
            break

        cursor = getattr(response, "cursor", None)

        if not cursor:
            break

    if not reached_cutoff:
        logging.warning(
            "Lookback-grens niet bereikt binnen %s pagina's. "
            "Controleer of de lijst zeer actief is.",
            MAX_PAGES,
        )

    logging.info(
        "Totaal berichten binnen lookback: %s",
        len(recent_items),
    )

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

    added = 0
    rejected_repost = 0
    rejected_media = 0
    rejected_trigger = 0

    candidates = []

    for feed_item in feed_items:

        post = feed_item.post
        uri = post.uri

        if uri in pending_uris or uri in seen_uris:
            continue

        if is_repost(feed_item):
            rejected_repost += 1
            continue

        if not has_own_media(post):
            rejected_media += 1
            continue

        if not has_trigger(post):
            rejected_trigger += 1
            continue

        created_at = get_created_at(post)

        if not created_at:
            continue

        candidates.append({
            "uri": uri,
            "cid": post.cid,
            "created_at": created_at.isoformat(),
            "author": getattr(
                post.author,
                "handle",
                "unknown",
            ),
            "text": get_post_text(post),
        })

        pending_uris.add(uri)
        added += 1

    candidates.sort(
        key=lambda item: item["created_at"]
    )

    state["pending"].extend(candidates)

    state["pending"].sort(
        key=lambda item: item["created_at"]
    )

    logging.info(
        "Nieuwe geschikte berichten: %s",
        added,
    )

    logging.info(
        "Uitgesloten reposts: %s",
        rejected_repost,
    )

    logging.info(
        "Uitgesloten zonder eigen media: %s",
        rejected_media,
    )

    logging.info(
        "Uitgesloten zonder emoji-trigger: %s",
        rejected_trigger,
    )

    save_state(state)

    return added


# ============================================================
# REPOST QUEUE
# ============================================================

def repost_pending(client, state):

    successful = 0

    while (
        state["pending"]
        and successful < MAX_REPOSTS_PER_RUN
    ):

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
                "REPOST MISLUKT | %s | %s",
                uri,
                error,
            )

            # Bewaar het bericht voor de volgende run.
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
            "Secrets ontbreken: BSKY_USERNAME / BSKY_PASSWORD"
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

    if username.lower() != TARGET_ACCOUNT.lower():
        raise RuntimeError(
            f"Verkeerd account! Verwacht: {TARGET_ACCOUNT}"
        )

    state = load_state()

    feed_items = fetch_recent_posts(client)

    add_candidates(feed_items, state)

    total_reposted = repost_pending(
        client,
        state,
    )

    save_state(state)

    logging.info("------------------------------------")
    logging.info("RUN VOLTOOID")
    logging.info("Lookback: %s uur", LOOKBACK_HOURS)
    logging.info("Reposts deze run: %s", total_reposted)
    logging.info(
        "Resterend in wachtrij: %s",
        len(state["pending"]),
    )
    logging.info(
        "Totaal bekende reposts: %s",
        len(state["seen_uris"]),
    )
    logging.info("------------------------------------")


if __name__ == "__main__":
    main()
