"""Conservative local generation of topics, genres, links and property values.

The generator is separate from the GUI so it can also run from a background job later:

    proposal = generate_topics.propose(nodes, relationships, ontology, settings,
                                       embedder, cache, progress)
    # show proposal.report to the user, then, if accepted:
    next_id = generate_topics.apply_proposal(nodes, relationships, next_id, proposal)

propose() never changes the graph data. It only reads the graph in memory and uses the
embedding cache table in the active database. apply_proposal() changes the Data tab's
in-memory lists; nothing is written to the graph tables until *Save to database*.

Design rules (see README, "Generating topics and genres"):
- Genre is for entertainment; topic is for informational content. A resource may get one,
  both or neither.
- Browser history is used for pages revisited or grouped by root domain (single-view pages
  count only inside a domain group) and for channel-grouped videos. Utility pages are
  ignored. Visit counts for a bookmarked URL are folded into the bookmark.
- News headlines are support only and can never create a topic. Search queries are votes,
  not topics.
- A new topic usually needs at least three evidence items from two different direct
  resource kinds, or one long note/PDF with a specific title. Behavioural depth can replace
  the second kind for videos, channels, bookmarks and grouped history. Notes-led clusters
  are capped in ranking and limited to a share of the new-topic slots.
- Genres are only created from a small controlled list of name cues on entertainment
  resources, or when an entertainment-only cluster is named after one of those genres.
- Existing topics and genres are reused. Every edge needs a confidence of at least 70%.
- Behaviour seeds (domain/folder/channel groups) support semantic clusters only when their
  members actually cluster together. Recency is weighted with a slow decay and a floor.
  Preview outcomes feed per-profile ranking adjustments.
- Output is capped (10 new topics, 5 new genres per run) and existing user-authored
  properties and links are never overwritten.
"""

from __future__ import annotations

import calendar
import hashlib
import math
import re
import sqlite3
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

import storage

try:  # numpy comes with fastembed; the pure-Python path keeps tests and small runs working
    import numpy as _np
except Exception:  # pragma: no cover - depends on the environment
    _np = None


MODEL_NAME = "BAAI/bge-small-en-v1.5"

EMBED_CHARS = 800
LONG_NOTE_CHARS = 1500
MAX_NEW_TOPICS = 10
MAX_NEW_GENRES = 5
MAX_KEYWORDS = 5
GENRE_MIN_EVIDENCE = 2
STRENGTH_FLOOR = 70
WEIGHT_FULL_CONFIDENCE = 2.0

# Behaviour and grouping (Phase 1): a single view/watch is weak on its own, so single
# history pages are only used when they belong to a root-domain group with at least this
# many pages. Repeated visits are always eligible. Videos and bookmarks need no second
# source kind once enough of them cluster together.
MIN_DOMAIN_HISTORY_ITEMS = 3
MAX_HISTORY_PER_DOMAIN = 40
MIN_HISTORY_ONLY_CLUSTER = 4
MIN_VIDEO_ONLY_CLUSTER = 3
MIN_BOOKMARK_ONLY_CLUSTER = 3
MIN_CHANNEL_ONLY_CLUSTER = 3
MIN_CHANNEL_GROUP_ITEMS = 3
MIN_FOLDER_BOOKMARK_ITEMS = 2
ARTICLE_SNIPPET_CHARS = 200
MAX_NOTES_LED_NEW_TOPICS = 6  # of 10: leaves room for non-notes-led clusters when available

# Phase 3: recency and feedback. Old evidence still counts (the factor never drops below
# RECENCY_FLOOR); removal feedback only adjusts ranking once enough suggestions of that
# evidence profile have been shown.
RECENCY_FLOOR = 0.75
RECENCY_DECAY_DAYS = 365.0
MIN_FEEDBACK_SHOWN = 5
FEEDBACK_BASE_REMOVAL_RATE = 0.35
FEEDBACK_MAX_PENALTY = 0.5

# Phase 4 scheduled auto-apply: only high-confidence suggestions whose evidence profile
# has a strong acceptance record are applied automatically.
HIGH_CONFIDENCE_STRENGTH = 85
AUTO_APPLY_MIN_DECISIONS = 5
AUTO_APPLY_ACCEPTANCE_RATE = 0.8

# Existing-topic co-occurrence links (Phase 1.1): two existing topics are RELATED_TO when
# they share enough linked resources (symmetric overlap) and are semantically similar.
TOPIC_RELATION_MIN_SHARED = 2
TOPIC_RELATION_MIN_OVERLAP = 0.35
TOPIC_RELATION_MIN_JACCARD = 0.20
TOPIC_RELATION_MIN_SCORE = 0.50
MAX_NEW_TOPIC_RELATIONS = 15
RELATION_SUGGESTION_PREFIX = "relation:"

# History cleanup: rejected filtered pages are proposed for deletion (unless linked).
# Single-view pages with no domain group, and homepages whose root domain has no active
# group, are only deleted once their last visit is older than this many calendar months.
STALE_HISTORY_MONTHS = 3
FILTERED_HISTORY_STATUSES = ("empty", "utility", "duplicate", "generic")
CLEANUP_KEY = "__cleanup__"

# Cosine-similarity thresholds. They are deliberately conservative: a miss only means a
# resource is left without a topic or genre, while a false link is visible noise.
ATTACH_TOPIC_SIM = 0.78
CLUSTER_JOIN_SIM = 0.76
QUERY_SEED_JOIN_SIM = 0.78
SINGLE_QUERY_JOIN_SIM = 0.80
ARTICLE_JOIN_SIM = 0.82
EXISTING_TOPIC_NAME_SIM = 0.84
GENRE_NAME_SIM = 0.86

DIRECT_TYPES = {
    "notes": ("notes", False),
    "pdf": ("pdf", False),
    "chat": ("chat", False),
    "book": ("book", True),
    "movie": ("movie", True),
    "bookmark": ("bookmark", False),
    "youTubeVideo": ("video", True),
    "video": ("video", True),
    "channel": ("channel", True),
}
TEXT_CONTENT_KINDS = ("notes", "pdf", "chat")
ENTERTAINMENT_KINDS = ("video", "channel", "movie", "book")
SUPPORT_ONLY_TYPES = ("article",)
QUERY_TYPE = "searchQuery"
HISTORY_TYPE = "browserHistory"
CONTENT_KINDS = ("notes", "pdf", "chat", "book", "movie")

KIND_NOUNS = {
    "notes": ("note", "notes"),
    "pdf": ("PDF", "PDFs"),
    "chat": ("chat response", "chat responses"),
    "book": ("book", "books"),
    "movie": ("movie", "movies"),
    "bookmark": ("bookmark", "bookmarks"),
    "video": ("YouTube video", "YouTube videos"),
    "channel": ("YouTube channel", "YouTube channels"),
    "history": ("visited page", "visited pages"),
    "search": ("search", "searches"),
}

# Tracking parameters stripped when matching history pages to bookmarks and aggregating
# visits. Other query parameters are kept because they identify the page (for example
# youtube.com/watch?v=...).
_TRACKING_PARAMS = {
    "fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid", "igshid", "yclid",
    "twclid", "ttclid", "wbraid", "gbraid", "_ga", "_gl", "ref", "ref_src", "ref_url",
}
_SECOND_LEVEL_SUFFIXES = {
    "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk", "net.uk", "com.au", "net.au",
    "org.au", "co.nz", "co.jp", "com.br", "com.cn", "co.in", "com.mx", "co.za",
    "com.sg", "co.kr", "com.tr", "com.ar", "co.il", "com.hk", "com.tw",
}

# Domains that are utilities rather than browsing interests: search engines, ad/analytics
# and AMP caches. History pages on them are ignored.
UTILITY_DOMAINS = {
    "google.com", "google.co.uk", "google.de", "google.fr", "googleapis.com",
    "googleusercontent.com", "gstatic.com", "googletagmanager.com", "googlesyndication.com",
    "bing.com", "duckduckgo.com", "yahoo.com", "yandex.com", "baidu.com", "startpage.com",
    "search.brave.com", "ecosia.org", "ask.com", "aol.com",
    "ampproject.org", "doubleclick.net", "cloudflareinsights.com",
    # survey, paid-task and panel platforms are work/admin pages, not interests
    "prolific.com", "prolific.co", "yougov.com", "yougov.co.uk", "norstatsurveys.com",
    "evalaudio.com", "qualtrics.com", "surveymonkey.com", "mturk.com", "toluna.com",
    "ipsos.com", "opinionoutpost.com", "swagbucks.com", "inboxpounds.co.uk",
    # payment and checkout pages
    "paypal.com", "paypal.me", "stripe.com", "checkout.com",
    # hosted research-task pages
    "herokuapp.com", "run.app", "pavlovia.org", "pythonanywhere.com",
}

# Platform domains where grouping single-view history pages by root domain would just
# group a whole platform (all of YouTube, all of Amazon) instead of a publisher or channel.
PLATFORM_DOMAINS = {
    "youtube.com", "youtu.be", "facebook.com", "fb.com", "instagram.com", "twitter.com",
    "x.com", "tiktok.com", "reddit.com", "linkedin.com", "pinterest.com", "snapchat.com",
    "whatsapp.com", "telegram.org", "discord.com", "twitch.tv",
    "amazon.com", "amazon.co.uk", "amazon.de", "amazon.fr", "amazon.com.au", "ebay.com",
    "ebay.co.uk", "google.com", "bing.com", "duckduckgo.com", "yahoo.com",
}
_UTILITY_HOST_PREFIXES = (
    "accounts.", "account.", "login.", "auth.", "signin.", "secure.", "checkout.",
    "cart.", "mail.", "webmail.", "pay.", "billing.",
)
_UTILITY_PATH_RE = re.compile(
    r"/(?:login|log-in|signin|sign-in|signup|sign-up|register|logout|oauth|checkout|cart|"
    r"basket|account|accounts|profile|password|forgot|reset|security|privacy|"
    r"subscriptions?|verify|2fa|two-factor|orders?|myorders|your-orders|order-confirmation|"
    r"confirmation|success-order|redeem|my-account|orderhistory|order-history|"
    r"grades|userprogress|d2l|mycourses|task|tasks|survey|surveys|questionnaire|"
    r"experiment|debrief|consent|completion)(?:/|$|\?|\.)",
    re.IGNORECASE,
)
# oTree/survey experiment pages often live on arbitrary academic hosts under /p/<session>/.
_EXPERIMENT_PATH_RE = re.compile(r"^/p/[A-Za-z0-9_-]{6,}(?:/|$)", re.IGNORECASE)
_UTILITY_TITLE_RE = re.compile(
    r"^(?:sign in|log ?in|login|create (?:an? )?account|just a moment|access denied|"
    r"page not found|404\b|verify (?:you are|your)|captcha|enable javascript|search results?\b|"
    r"change (?:your )?password|forgot(?:ten)? (?:your )?password|enter your password|"
    r"reset (?:your )?password|locate password|my account\b|microsoft account\b|"
    r"survey\b|\w+ survey\b|(?:your |my )?orders?\b|order (?:confirmation|success|history|"
    r"complete|no\.)|grades?\b|progress summary\b|homepage\s*[-–|]|course complete\b)",
    re.IGNORECASE,
)
_SEARCH_TITLE_RE = re.compile(r"(?:\s-\ssearch$|^search results?\b)", re.IGNORECASE)
_DUPLICATE_SUFFIX_RE = re.compile(r"\(\d{1,3}\)\s*$")
# Task, account and thank-you pages on arbitrary domains (survey platforms often host
# completion pages on university or Heroku subdomains, so a domain list is not enough).
_UTILITY_TITLE_WORDS_RE = re.compile(
    r"\b(?:survey|surveys|questionnaire|prolific|debrief|consent|thank|thanks|welcome|"
    r"password|my account|your account|create account|sign in|log in|login|checkout|"
    r"basket|submission|submit)\b",
    re.IGNORECASE,
)

# Controlled genre list for entertainment resources. Canonical names are the only genre
# names the generator may create. Cues are matched against titles of videos, channels,
# movies and books; ambiguous single words (drama, history, action, music, ...) are only
# used in explicit phrases such as "drama film".
GENRE_LEXICON = {
    "Action": ("action film", "action movie", "action thriller"),
    "Adventure": ("adventure film", "adventure movie"),
    "Animation": ("animated film", "animated movie", "animated series", "animation film"),
    "Anime": ("anime", "anime series"),
    "Biography": ("biopic", "biographical film"),
    "Comedy": (
        "comedy", "stand-up comedy", "stand up comedy", "sitcom",
        "romantic comedy", "rom-com",
    ),
    "Crime": ("crime drama", "crime film", "crime thriller", "true crime"),
    "Documentary": ("documentary", "documentaries"),
    "Drama": ("drama film", "drama movie", "drama series", "period drama"),
    "Fantasy": ("fantasy film", "fantasy movie", "fantasy novel", "fantasy series"),
    "Horror": ("horror", "horror film", "horror movie", "scary movie"),
    "Music": ("musical film", "musical", "concert film", "live concert"),
    "Mystery": ("mystery film", "mystery movie", "mystery series", "whodunit"),
    "Romance": ("romance film", "romance movie", "romance novel", "romantic comedy", "rom-com"),
    "Science Fiction": ("science fiction", "sci-fi", "scifi", "sci fi"),
    "Sport": ("sports film", "sports movie", "sports documentary"),
    "Thriller": ("thriller", "thriller film", "thriller movie", "psychological thriller"),
    "War": ("war film", "war movie"),
    "Western": ("western film", "western movie"),
}

# Netflix assigns catalogue-style labels such as "Sitcoms", "Sci-Fi Series",
# "Action & Adventure Series" and "Romantic Comedies". An imported Resource may
# carry those raw labels in its `genres` list. Each raw label is matched against
# this controlled alias vocabulary and then contributes evidence for only the
# canonical genre names above; unknown labels (for example "Surreal") remain stored
# on the resource but do not create new Genre nodes.
SOURCE_GENRE_CUES = {
    "Action": ("action",),
    "Adventure": ("adventure",),
    "Animation": ("animation", "animated", "cartoon", "cartoons"),
    "Anime": ("anime",),
    "Biography": ("biography", "biographical", "biopic", "biopics"),
    "Comedy": ("comedy", "comedies", "sitcom", "sitcoms", "stand-up", "stand up"),
    "Crime": ("crime", "crimes"),
    "Documentary": ("documentary", "documentaries", "docuseries"),
    "Drama": ("drama", "dramas"),
    "Fantasy": ("fantasy", "fantasies"),
    "Horror": ("horror",),
    "Music": ("music", "musical", "musicals", "concert", "concerts"),
    "Mystery": ("mystery", "mysteries"),
    "Romance": (
        "romance", "romantic", "romantic comedy", "romantic comedies", "rom-com", "rom com",
    ),
    "Science Fiction": ("science fiction", "sci-fi", "sci fi", "scifi"),
    "Sport": ("sport", "sports"),
    "Thriller": ("thriller", "thrillers", "suspense"),
    "War": ("war", "wars", "military"),
    "Western": ("western", "westerns"),
}

STOPWORDS = set("""
a an the and or but if then than so as at by for from in into of on onto to with within
without over under about above below between after before during while is are was were be
been being am do does did doing have has had having can could should would will shall may
might must not no nor this that these those it its it's you your yours we our ours they
them their he she his her him i me my mine what which who whom whose when where why how
all any both each few more most other some such only own same too very just also via vs
etc part episode full official using
""".split())

# Words that do not make a useful topic or keyword on their own.
GENERIC_TERMS = set("""
video videos youtube notes note document documents untitled file files pdf chat book books
search google channel channels episode episodes part full official trailer review reviews
tutorial tutorials guide guides course courses lesson lessons class classes introduction
explained tips best top new my random misc miscellaneous thoughts stuff things ad ads
advert advertisement commercial promo promotion teaser campaign mp4 mov jpg jpeg png gif
url http https www com org net html unit units assignment assignments discussion
discussions question questions chapter chapters license licenses readme index home login
sign account shop store site website page pages online free download app apps tool tools
article articles solution solutions start old revised backup draft copy final version edit
edited test exam quiz lecture lectures slides week module section txt docx outline watch
survey surveys questionnaire questionnaires help welcome thank thanks involved
participation submit submission completion debrief consent account password login signin
signup register membership basket checkout order orders open towards wave university
universities college colleges school schools people prepare faq faqs description
descriptions inc ltd llc corp frequently asked
""".split())

# Words like "home" are too generic alone but useful in a named phrase ("Home Assistant",
# "Home Automation"); they are allowed inside multi-word names that contain another word.
NAME_MODIFIERS = {"home", "work"}

# Short tokens that are kept even though they are short or have no vowel. Other tokens
# must be at least 3 characters and contain a vowel, which drops filename fragments such
# as "fnd", "zwp" or "ja".
USABLE_ACRONYMS = set("""
ai ml nlp sql llm api css html php xml json yaml gpt vr ar ux ui aws gpu cpu os js ts
btc nft dao crm erp saas seo ip vlan vpn dns tcp udp http https ssh ftp acl cdp lldp nat
lan wan bgp ospf dhcp ssl tls icmp smtp imap go r c cpp
""".split())

_MEDIA_EXT_RE = re.compile(r"\.(mp4|mov|avi|mkv|webm|m4v|wmv|mp3|wav|flac)$", re.IGNORECASE)
_URL_RE = re.compile(r"^(https?://|www\.)", re.IGNORECASE)

# Generic exception classes and helpers -----------------------------------------------------


class GenerationError(Exception):
    """Raised when generation cannot run (for example, no embedding model available)."""


def _notify(progress, message):
    if progress is not None:
        progress(message)


def _to_int(value):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


# Hyphens and apostrophes split words, so codes like "EN-US" become unusable short
# fragments instead of a single token that could end up in a generated name.
_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_NON_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_WS_RE = re.compile(r"\s+")
_EXT_RE = re.compile(r"\.(md|markdown|txt|pdf|docx|doc|rtf|html?|json)$", re.IGNORECASE)
_SEARCHED_RE = re.compile(r"searched\s+(\d+)\s+time", re.IGNORECASE)


def normalize_text(text):
    text = unicodedata.normalize("NFKC", str(text))
    return _WS_RE.sub(" ", text).strip()


def clean_title(text):
    text = normalize_text(text)
    return _EXT_RE.sub("", text).strip()


def _norm_key(text):
    """Lower-case key with punctuation and spacing removed, for name comparisons."""
    text = unicodedata.normalize("NFKC", str(text)).casefold()
    return " ".join(_NON_WORD.findall(text))


def suggestion_identity(kind, name):
    """Return a stable settings key for a rejected suggestion kind/name."""
    kind_text = str(kind or "").strip()
    name_text = str(name or "").strip()
    if kind_text == "Related Topic":
        parts = [part.strip() for part in name_text.split(" <-> ", 1)]
        if len(parts) == 2:
            left, right = sorted((_norm_key(parts[0]), _norm_key(parts[1])))
            return f"related:{left}|{right}"
        return f"related:{_norm_key(name_text)}"
    return f"{kind_text.casefold()}:{_norm_key(name_text)}"


def suggestion_identity_for_entry(entry):
    if not isinstance(entry, dict):
        return ""
    kind = entry.get("kind")
    if kind not in ("Topic", "Genre", "Related Topic"):
        return ""
    identity = entry.get("identity")
    if isinstance(identity, str) and identity.strip():
        return identity.strip()
    return suggestion_identity(kind, entry.get("name") or "")


def rejected_suggestion_keys(settings):
    raw = settings.get("rejected_suggestions") if isinstance(settings, dict) else None
    keys = set()
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                identity = item.get("key")
                if not isinstance(identity, str) or not identity.strip():
                    kind = item.get("kind")
                    name = item.get("name")
                    if kind in ("Topic", "Genre", "Related Topic") and isinstance(name, str) and name.strip():
                        identity = suggestion_identity(kind, name)
                    else:
                        identity = ""
                if identity and not identity.endswith(":"):
                    keys.add(identity.strip())
            elif isinstance(item, str) and item.strip():
                keys.add(item.strip())
    elif isinstance(raw, dict):
        for key, value in raw.items():
            if value and isinstance(key, str) and key.strip():
                keys.add(key.strip())
    return keys


def _cue_key(text):
    return " " + _norm_key(text) + " "


def _phrase_in(phrase_key, text_key):
    return bool(phrase_key) and f" {phrase_key} " in text_key


def tokens(text):
    raw = unicode_tokens(text)
    result = []
    for token in raw:
        token = token.casefold().replace("’", "'")
        if token.endswith("'s"):
            token = token[:-2]
        token = token.strip("'-")
        if len(token) < 2 or any(char.isdigit() for char in token) or token in STOPWORDS:
            continue
        if token not in USABLE_ACRONYMS:
            if len(token) < 3 or not any(char in "aeiouy" for char in token):
                continue
        result.append(token)
    return result


def _title_is_nameable(raw_title):
    """False for file/production-code titles such as '0507(1)_16_9.mp4' or 'FND_01382G01_...'."""
    text = normalize_text(str(raw_title))
    if not text or _MEDIA_EXT_RE.search(text) or _URL_RE.match(text):
        return False
    digits = sum(1 for char in text if char.isdigit())
    if digits >= 4:
        return False
    if "_" in text and digits >= 2:
        return False
    return True


def _root_domain(url):
    """Return the registrable root domain of a URL (for example bbc.co.uk, theguardian.com)."""
    text = normalize_text(str(url or ""))
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text
    try:
        host = (urlsplit(text).hostname or "").lower().strip(".")
    except ValueError:
        return ""
    if host.startswith("www."):
        host = host[4:]
    labels = [label for label in host.split(".") if label]
    if len(labels) < 2:
        return ""
    if len(labels) >= 3 and ".".join(labels[-2:]) in _SECOND_LEVEL_SUFFIXES:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _canonical_url(url):
    """Normalise a URL for joining history and bookmarks: no www, tracking params or fragment."""
    text = normalize_text(str(url or ""))
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    host = (parts.hostname or "").lower().strip(".")
    if host.startswith("www."):
        host = host[4:]
    path = parts.path.rstrip("/") or "/"
    try:
        pairs = parse_qsl(parts.query, keep_blank_values=False)
    except ValueError:
        pairs = []
    kept = []
    for key, value in pairs:
        low = key.lower()
        if low in _TRACKING_PARAMS or low.startswith("utm_"):
            continue
        kept.append((key, value))
    kept.sort()
    query = urlencode(kept)
    return host + path + ("?" + query if query else "")


def _url_parts(url):
    text = normalize_text(str(url or ""))
    if not text:
        return "", ""
    if "://" not in text:
        text = "https://" + text
    try:
        parts = urlsplit(text)
    except ValueError:
        return "", ""
    return (parts.hostname or "").lower(), parts.path or ""


def _history_is_utility(title, url):
    domain = _root_domain(url)
    if domain in UTILITY_DOMAINS:
        return True
    try:
        query = urlsplit(normalize_text(str(url or "")) if "://" in str(url or "") else "https://" + normalize_text(str(url or ""))).query.lower()
    except ValueError:
        query = ""
    if "prolific" in query or "study_id=" in query:
        return True
    host, path = _url_parts(url)
    if host.startswith("www."):
        host = host[4:]
    if any(host.startswith(prefix) for prefix in _UTILITY_HOST_PREFIXES):
        return True
    if path and _UTILITY_PATH_RE.search(path):
        return True
    if path and _EXPERIMENT_PATH_RE.match(path):
        return True
    title = normalize_text(title)
    if _UTILITY_TITLE_RE.match(title) or _SEARCH_TITLE_RE.search(title):
        return True
    return False


def _has_distinctive_title(title):
    toks = tokens(clean_title(title))
    return any(token not in GENERIC_TERMS for token in toks)


def _bookmark_folder_leaf(folder):
    """Return the last meaningful bookmark-folder name, or '' for generic folders."""
    parts = [part.strip() for part in str(folder or "").replace("\\", "/").split("/") if part.strip()]
    if not parts:
        return ""
    leaf = parts[-1]
    toks = tokens(leaf)
    if not toks or all(token in GENERIC_TERMS for token in toks):
        return ""
    return leaf


def auto_apply_keys(proposal, feedback):
    """Return suggestion keys safe to auto-apply in a scheduled background run.

    A suggestion qualifies only when its topic/genre links average at least
    HIGH_CONFIDENCE_STRENGTH and its evidence profile has at least
    AUTO_APPLY_MIN_DECISIONS decided previews with an acceptance rate of at least
    AUTO_APPLY_ACCEPTANCE_RATE. Cleanup and borderline suggestions are always left for
    the pending preview.
    """
    if not isinstance(feedback, dict):
        return set()
    keys = set()
    for entry in proposal.suggestions:
        key = entry["key"]
        if key == CLEANUP_KEY or entry.get("kind") not in ("Topic", "Genre"):
            continue
        profile = entry.get("profile") or proposal.feedback_profiles.get(key)
        if not profile:
            continue
        record = feedback.get(profile)
        if not isinstance(record, dict):
            continue
        applied = _to_int(record.get("applied"))
        removed = _to_int(record.get("removed"))
        decided = applied + removed
        if decided < AUTO_APPLY_MIN_DECISIONS:
            continue
        if applied / decided < AUTO_APPLY_ACCEPTANCE_RATE:
            continue
        strengths = []
        for rel in proposal.relationships:
            if rel.get("target") != key or rel.get("type") not in ("ABOUT", "BELONGS_TO"):
                continue
            strength = (rel.get("props") or {}).get("strength")
            if isinstance(strength, (int, float)):
                strengths.append(float(strength))
        if not strengths:
            continue
        if sum(strengths) / len(strengths) >= HIGH_CONFIDENCE_STRENGTH:
            keys.add(key)
    return keys


def _name_is_site_brand(name, items):
    """True when a name is just one website's brand token ("Vesternet", "Crestron").

    A word that also appears in titles from other domains ("Horoscope") is treated as a
    real topic even though a site is named after it.
    """
    name_tokens = set(tokens(name))
    if not name_tokens:
        return False
    brand_tokens = []
    for item in items:
        if not item.domain:
            continue
        label = item.domain.split(".")[0]
        if len(label) >= 3 and label in name_tokens and label not in brand_tokens:
            brand_tokens.append(label)
    for label in brand_tokens:
        title_domains = {
            item.domain for item in items
            if item.domain and label in set(tokens(item.title))
        }
        if len(title_domains) <= 1:
            return True
    return False


def _bookmark_weight(visits, days):
    weight = 1.0
    if visits > 1:
        weight += min(0.5, 0.15 * (visits - 1))
    if days > 1:
        weight += min(0.25, 0.08 * (days - 1))
    return round(min(1.75, weight), 3)


def _history_weight(visits, days, group_size):
    weight = 0.7 + 0.15 * min(max(visits - 1, 0), 3) + 0.10 * min(max(days - 1, 0), 3)
    weight += min(0.3, 0.05 * max(0, group_size - 2))
    return round(min(1.8, weight), 3)


def _months_before(day, months):
    month_index = day.month - months - 1
    year = day.year + month_index // 12
    month = month_index % 12 + 1
    day_number = min(day.day, calendar.monthrange(year, month)[1])
    return date(year, month, day_number)


def _plan_history_cleanup(history_profiles, relationships, desired, today=None):
    """Return (node_ids_to_delete, stats) for filtered and stale single-view history pages.

    Filtered pages (utility, generic, homepage, duplicate-title) are always proposed for
    deletion. Single-view pages are deleted only when their last visit is older than
    STALE_HISTORY_MONTHS and they have no topic or domain/channel association. Any history
    page involved in an existing non-INTERACTION relationship, or gaining a generated topic
    link in this proposal, is kept.
    """
    today = today or date.today()
    cutoff = _months_before(today, STALE_HISTORY_MONTHS)
    history_ids = set(history_profiles)
    protected = set()
    for rel in relationships:
        if rel["type"] == "INTERACTION":
            continue
        if rel["source"] in history_ids:
            protected.add(rel["source"])
        if rel["target"] in history_ids:
            protected.add(rel["target"])
    for source, rel_type, _target in desired:
        if source in history_ids and rel_type in ("ABOUT", "BELONGS_TO"):
            protected.add(source)

    deletions = []
    filtered_counts = Counter()
    stale_count = 0
    stale_homepages = 0
    for node_id, info in history_profiles.items():
        if node_id in protected:
            continue
        status = info.get("status")
        if status in FILTERED_HISTORY_STATUSES:
            deletions.append(node_id)
            filtered_counts[status] += 1
            continue
        if status in ("single_ungrouped", "homepage") and not info.get("has_group"):
            last = str(info.get("last") or "")[:10]
            if not last:
                continue
            try:
                last_date = date.fromisoformat(last)
            except ValueError:
                continue
            if last_date < cutoff:
                deletions.append(node_id)
                if status == "homepage":
                    stale_homepages += 1
                else:
                    stale_count += 1
    deletions.sort()
    stats = {
        "cutoff": cutoff.isoformat(),
        "filtered": sum(filtered_counts.values()),
        "filtered_reasons": dict(filtered_counts),
        "stale_single": stale_count,
        "stale_homepage": stale_homepages,
    }
    return deletions, stats


def unicode_tokens(text):
    text = unicodedata.normalize("NFKC", str(text))
    return [token for token in _TOKEN_RE.findall(text) if token.strip("'-")]


def text_hash(text):
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _normalize_vector(vector):
    norm = math.sqrt(sum(value * value for value in vector))
    if norm <= 0 or not math.isfinite(norm):
        raise GenerationError("The embedding model returned an empty or invalid vector.")
    return [value / norm for value in vector]


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def _strength(similarity, weight):
    """Confidence 0..100 from similarity and evidence weight (weight 2+ counts as full)."""
    similarity = max(0.0, min(1.0, similarity))
    confidence = min(1.0, max(0.0, weight) / WEIGHT_FULL_CONFIDENCE)
    return int(round(100.0 * (0.7 * similarity + 0.3 * confidence)))


# Enrichment cache ---------------------------------------------------------------------------


class NullCache:
    """Cache stand-in for tests or when no database file is available."""

    def get(self, key):
        return None

    def put(self, key, vector):
        pass

    def flush(self):
        pass


class EmbeddingCache:
    """Stores vectors in the active database's sidecar `embedding_cache` table."""

    def __init__(self, path=None, model=MODEL_NAME):
        self.model = model
        self.path = None
        self._entries = {}
        self._dirty = {}
        if path is not None:
            candidate = Path(path)
            if candidate.exists():
                try:
                    self._entries = storage.load_embedding_cache(candidate, model)
                    self.path = candidate
                except (sqlite3.Error, OSError):
                    self.path = None

    def get(self, key):
        return self._entries.get(key)

    def put(self, key, vector):
        self._entries[key] = vector
        self._dirty[key] = vector

    def flush(self):
        if not self._dirty or self.path is None:
            return
        entries = dict(self._dirty)
        self._dirty.clear()
        try:
            storage.save_embedding_cache(self.path, self.model, entries)
        except (sqlite3.Error, OSError):
            # The cache is an optimisation only; generation still works without it.
            pass


class LocalEmbedder:
    """Small local ONNX embedding model via fastembed (no PyTorch, no network at runtime)."""

    def __init__(self, model_name=MODEL_NAME):
        self.name = model_name
        try:
            from fastembed import TextEmbedding
        except Exception as error:
            raise GenerationError(
                "Local embeddings need the optional 'fastembed' package. "
                "Install it with: python -m pip install fastembed"
            ) from error
        try:
            self._model = TextEmbedding(model_name=model_name)
        except Exception as error:
            raise GenerationError(
                f"Could not load the local embedding model '{model_name}'. The first run "
                f"downloads the model once, so an internet connection is needed. ({error})"
            ) from error

    def embed(self, texts):
        try:
            return [list(vector) for vector in self._model.embed(list(texts))]
        except Exception as error:
            raise GenerationError(
                f"The local embedding model '{self.name}' failed while embedding text: {error}"
            ) from error


def embed_texts(texts, embedder, cache, progress=None, stats=None):
    """Embed unique normalised texts, reusing cached vectors. Returns {text: unit vector}."""
    texts = [text for text in dict.fromkeys(texts) if text]
    vectors = {}
    missing = []
    for text in texts:
        key = text_hash(text)
        cached = cache.get(key)
        if cached is not None:
            vectors[text] = cached
        else:
            missing.append((key, text))
    if stats is not None:
        stats["texts_total"] = len(texts)
        stats["texts_new"] = len(missing)
        stats["texts_cached"] = len(texts) - len(missing)
    if missing:
        _notify(
            progress,
            f"Embedding {len(missing)} new text(s) with {getattr(embedder, 'name', MODEL_NAME)} "
            f"({len(texts) - len(missing)} cached)...",
        )
        batch_size = 32
        for start in range(0, len(missing), batch_size):
            chunk = missing[start:start + batch_size]
            try:
                raw_vectors = embedder.embed([text for _, text in chunk])
                raw_vectors = list(raw_vectors)
            except GenerationError:
                raise
            except Exception as error:
                raise GenerationError(f"Embedding failed: {error}") from error
            if len(raw_vectors) != len(chunk):
                raise GenerationError("The embedding model returned the wrong number of vectors.")
            for (key, text), vector in zip(chunk, raw_vectors):
                normalised = _normalize_vector([float(value) for value in vector])
                cache.put(key, normalised)
                vectors[text] = normalised
            _notify(
                progress,
                f"Embedding texts {min(start + batch_size, len(missing))}/{len(missing)}...",
            )
    cache.flush()
    return vectors


# Evidence and clustering --------------------------------------------------------------------


@dataclass
class Item:
    node_id: str
    resource_type: str
    kind: str
    title: str
    text: str
    weight: float
    node_label: str = "Resource"
    source_topics: tuple[str, ...] = ()
    entertainment: bool = False
    description_chars: int = 0
    search_count: int = 0
    full_text: str = ""
    nameable: bool = True
    domain: str = ""
    channel: str = ""
    folder_leaf: str = ""
    search_context: str = ""
    source_genres: tuple[str, ...] = ()
    group_key: str = ""
    group_size: int = 0
    visits: int = 0
    days: int = 0
    single_view: bool = False
    likes: int = 0
    watch_count: int = 0
    channel_watches: int = 0
    last_date: str = ""
    vector: list | None = None


@dataclass
class Cluster:
    index: int
    centroid: list
    sum_vec: list
    evidence: list = field(default_factory=list)      # [(Item, similarity)]
    singles: list = field(default_factory=list)       # single-use search queries (votes)
    articles: list = field(default_factory=list)      # supporting news headlines
    seed_kinds: list = field(default_factory=list)    # behaviour seeds matched to this cluster
    seed_groups: list = field(default_factory=list)   # group keys backing the seed


class _ClusterIndex:
    """Centroid index; uses one matrix multiply per item when numpy is available."""

    def __init__(self):
        self.clusters = []
        self._dim = None
        self._mat = None

    def _prepare(self, vector):
        if _np is None:
            return
        if self._dim is None:
            self._dim = len(vector)
            self._mat = _np.zeros((256, self._dim), dtype=_np.float32)
        if len(self.clusters) >= len(self._mat):
            self._mat = _np.vstack([self._mat, _np.zeros_like(self._mat)])

    def add(self, vector):
        self._prepare(vector)
        cluster = Cluster(index=len(self.clusters), centroid=list(vector), sum_vec=list(vector))
        self.clusters.append(cluster)
        if _np is not None:
            self._mat[cluster.index] = cluster.centroid
        return cluster

    def update(self, cluster, vector):
        new_sum = [a + b for a, b in zip(cluster.sum_vec, vector)]
        cluster.sum_vec = new_sum
        cluster.centroid = _normalize_vector(new_sum)
        if _np is not None:
            self._mat[cluster.index] = cluster.centroid

    def best(self, vector):
        count = len(self.clusters)
        if count == 0:
            return -1, -1.0
        if _np is not None:
            sims = self._mat[:count] @ _np.asarray(vector, dtype=_np.float32)
            best_index = int(sims.argmax())
            return best_index, float(sims[best_index])
        best_index, best_sim = -1, -1.0
        for cluster in self.clusters:
            similarity = _dot(cluster.centroid, vector)
            if similarity > best_sim:
                best_index, best_sim = cluster.index, similarity
        return best_index, best_sim


def _title_is_specific(title):
    toks = tokens(clean_title(title))
    return len(toks) >= 2 and not all(token in GENERIC_TERMS for token in toks)


def _phrase_is_generic(phrase_tokens):
    # Any generic word spoils the phrase ("Youtube Com Watch", "Unit Assignment"), so
    # generated names stay specific rather than descriptive of file or site conventions.
    # NAME_MODIFIERS such as "home" are allowed in a multi-word name that has a specific word.
    has_specific = any(
        token not in GENERIC_TERMS and token not in NAME_MODIFIERS for token in phrase_tokens
    )
    if not has_specific:
        return True
    return any(
        token in GENERIC_TERMS and token not in NAME_MODIFIERS for token in phrase_tokens
    )


def _display_phrase(lower_phrase, raw_titles):
    lower_tokens = lower_phrase.split()
    forms = [Counter() for _ in lower_tokens]
    for title in raw_titles:
        raw_tokens = unicode_tokens(title)
        for start in range(0, len(raw_tokens) - len(lower_tokens) + 1):
            window = raw_tokens[start:start + len(lower_tokens)]
            cleaned = []
            for raw in window:
                key = raw.casefold().replace("’", "'")
                if key.endswith("'s"):
                    key = key[:-2]
                cleaned.append(key.strip("'-"))
            if cleaned == lower_tokens:
                for position, raw in enumerate(window):
                    forms[position][raw] += 1
    words = []
    for position, token in enumerate(lower_tokens):
        if forms[position]:
            best = max(forms[position].items(), key=lambda pair: (pair[1], pair[0]))[0]
        else:
            best = token
        if best.islower():
            best = best[:1].upper() + best[1:]
        words.append(best)
    return " ".join(words)


def _choose_cluster_name(direct_items, query_items):
    """Pick a short, repeated phrase for a cluster, or the title of a single long note."""
    nameable_direct = [item for item in direct_items if item.nameable]
    if not nameable_direct:
        return None
    nameable_queries = [item for item in query_items if item.nameable]
    # Resource titles and repeated search queries both vote on the name. Headlines never do.
    # Identical titles (for example a PDF imported twice) count once.
    raw_titles = list(dict.fromkeys(
        clean_title(item.title) for item in nameable_direct + nameable_queries
    ))
    folder_counts = Counter(item.folder_leaf for item in nameable_direct if item.folder_leaf)
    if folder_counts:
        folder, count = folder_counts.most_common(1)[0]
        if count >= 2 and count >= math.ceil(0.5 * len(nameable_direct)):
            folder_tokens = tokens(folder)
            if folder_tokens and not _phrase_is_generic(folder_tokens):
                return _display_phrase(" ".join(folder_tokens[:4]), [folder])
    if len(direct_items) == 1 and len(query_items) == 0:
        item = direct_items[0]
        if item.nameable and item.kind in ("notes", "pdf") and item.description_chars >= LONG_NOTE_CHARS:
            toks = tokens(clean_title(item.title))
            if len(toks) < 2 or _phrase_is_generic(toks):
                return None
            phrase = " ".join(toks[:6])
            return _display_phrase(phrase, [clean_title(item.title)])
        return None

    df = Counter()
    for title in raw_titles:
        toks = tokens(title)
        seen = set()
        for n in (1, 2, 3):
            for start in range(0, len(toks) - n + 1):
                phrase_tokens = toks[start:start + n]
                phrase = " ".join(phrase_tokens)
                if n == 1 and len(phrase) < 3 and phrase not in USABLE_ACRONYMS:
                    continue
                if _phrase_is_generic(phrase_tokens):
                    continue
                seen.add((phrase, n))
        for phrase, n in seen:
            df[(phrase, n)] += 1

    # A name must be shared by several titles and be backed by a fair share of the direct
    # resources (repeated queries can add to the count), so a word that only appears in two
    # student filenames cannot name a whole subject area.
    unique_direct_titles = {clean_title(item.title) for item in nameable_direct}
    min_df = max(2, math.ceil(0.25 * max(1, len(unique_direct_titles))))
    candidates = [
        (phrase, n, count)
        for (phrase, n), count in df.items()
        if count >= min_df
    ]
    if candidates:
        candidates.sort(key=lambda entry: (-(entry[2] * (1 + 0.5 * (entry[1] - 1))), -entry[1], entry[0]))
        phrase = candidates[0][0]
        return _display_phrase(phrase, raw_titles)

    # No phrase is shared widely enough (for example semantically similar paraphrases).
    # Fall back to the strongest usable direct title when it has two specific words.
    ordered = sorted(
        nameable_direct,
        key=lambda item: (-item.weight, len(tokens(item.title)), item.title),
    )
    for item in ordered:
        toks = [token for token in tokens(clean_title(item.title)) if token not in GENERIC_TERMS]
        if len(toks) >= 2:
            return _display_phrase(" ".join(toks[:5]), [clean_title(item.title)])
    return None


def _keyword_display(token, titles):
    for title in titles:
        for raw in unicode_tokens(title):
            key = raw.casefold().replace("’", "'")
            if key.endswith("'s"):
                key = key[:-2]
            if key.strip("'-") == token and len(raw) > 1 and raw.isupper():
                return raw
    return token


def _keywords_from_titles(titles, limit=MAX_KEYWORDS, exclude=(), require_repeat=False):
    titles = [title for title in titles if title]
    if not titles:
        return []
    doc_counts = Counter()
    frequencies = Counter()
    for title in titles:
        toks = tokens(title)
        for token in set(toks):
            doc_counts[token] += 1
        for token in toks:
            frequencies[token] += 1
    excluded = set(exclude)
    ranked = [
        token for token in frequencies
        if token not in excluded and token not in GENERIC_TERMS
    ]
    ranked.sort(key=lambda token: (-doc_counts[token], -frequencies[token], token))
    chosen = [token for token in ranked if doc_counts[token] >= 2][:limit]
    if not require_repeat and len(chosen) < min(3, limit):
        for token in ranked:
            if token not in chosen:
                chosen.append(token)
            if len(chosen) >= limit:
                break
    return [_keyword_display(token, titles) for token in chosen]


def _evidence_description(counts):
    parts = []
    for kind, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])):
        if count <= 0:
            continue
        singular, plural = KIND_NOUNS.get(kind, (kind, kind + "s"))
        parts.append(f"{count} {singular if count == 1 else plural}")
    if not parts:
        return "Inferred from related resources."
    if len(parts) == 1:
        joined = parts[0]
    elif len(parts) == 2:
        joined = f"{parts[0]} and {parts[1]}"
    else:
        joined = ", ".join(parts[:-1]) + " and " + parts[-1]
    return f"Inferred from {joined}."


def _evidence_breakdown(items, searches=0, articles=0, seed_kinds=()):
    """Readable evidence line with behaviour details, e.g. '4 YouTube videos (3 liked)'."""
    counts = Counter(item.kind for item in items if item.kind not in ("search", "article"))
    parts = []
    for kind, count in counts.items():
        kind_items = [item for item in items if item.kind == kind]
        if kind == "video" and kind_items and not all(
            item.resource_type == "youTubeVideo" for item in kind_items
        ):
            # Generic streaming/video Resources are not YouTube videos.
            singular, plural = ("video", "videos")
        else:
            singular, plural = KIND_NOUNS.get(kind, (kind, kind + "s"))
        phrase = f"{count} {singular if count == 1 else plural}"
        if kind == "video":
            liked = sum(1 for item in kind_items if item.likes > 0)
            watches = sum(item.watch_count for item in kind_items)
            details = []
            if liked:
                details.append(f"{liked} liked")
            if watches > count:
                details.append(f"{watches} watches")
            if details:
                phrase += " (" + ", ".join(details) + ")"
        elif kind == "channel":
            watches = sum(item.channel_watches for item in kind_items)
            if watches:
                phrase += f" ({watches} watches)"
        elif kind == "history":
            visits = sum(item.visits for item in kind_items)
            days = max((item.days for item in kind_items), default=1)
            domains = len({item.domain for item in kind_items if item.domain})
            details = []
            if visits > count:
                details.append(f"{visits} visits")
            if days > 1:
                details.append(f"across {days} days")
            if domains > 1:
                details.append(f"{domains} domains")
            if details:
                phrase += " (" + ", ".join(details) + ")"
        parts.append((count, phrase))
    if searches:
        parts.append((searches, f"{searches} search" + ("es" if searches != 1 else "")))
    if articles:
        parts.append((articles, f"{articles} related news headline" + ("s" if articles != 1 else "")))
    parts.sort(key=lambda pair: (-pair[0], pair[1]))
    texts = [text for _count, text in parts]
    if not texts:
        joined = "related resources"
    elif len(texts) == 1:
        joined = texts[0]
    elif len(texts) == 2:
        joined = f"{texts[0]} and {texts[1]}"
    else:
        joined = ", ".join(texts[:-1]) + " and " + texts[-1]
    if seed_kinds:
        joined += " (behaviour seed: " + ", ".join(sorted(set(seed_kinds))) + ")"
    return joined


def _recency_factor(last_date, today):
    text = str(last_date or "")[:10]
    if not text:
        return 1.0
    try:
        day = date.fromisoformat(text)
    except ValueError:
        return 1.0
    age = (today - day).days
    if age <= 0:
        return 1.0
    return RECENCY_FLOOR + (1.0 - RECENCY_FLOOR) * math.exp(-age / RECENCY_DECAY_DAYS)


def _profile_from_kind_weights(kind_weights):
    total = sum(kind_weights.values())
    if total <= 0:
        return "mixed"
    scores = {
        "notes": sum(kind_weights.get(kind, 0.0) for kind in ("notes", "pdf", "chat")),
        "video_channel": kind_weights.get("video", 0.0) + kind_weights.get("channel", 0.0),
        "history": kind_weights.get("history", 0.0),
        "bookmark": kind_weights.get("bookmark", 0.0),
    }
    best_name, best_value = max(scores.items(), key=lambda pair: pair[1])
    return best_name if best_value >= 0.6 * total else "mixed"


def _profile_from_items(items):
    kind_weights = Counter()
    for item in items:
        kind_weights[item.kind] += item.weight
    return _profile_from_kind_weights(kind_weights)


def feedback_multiplier(profile_name, feedback):
    """Ranking multiplier from recorded preview outcomes for one evidence profile."""
    if not isinstance(feedback, dict):
        return 1.0
    entry = feedback.get(profile_name)
    if not isinstance(entry, dict):
        return 1.0
    shown = _to_int(entry.get("shown"))
    if shown < MIN_FEEDBACK_SHOWN:
        return 1.0
    removed = _to_int(entry.get("removed"))
    removal_rate = max(0.0, min(1.0, removed / max(1, shown)))
    penalty = (removal_rate - FEEDBACK_BASE_REMOVAL_RATE) / (1.0 - FEEDBACK_BASE_REMOVAL_RATE)
    return max(FEEDBACK_MAX_PENALTY, 1.0 - FEEDBACK_MAX_PENALTY * max(0.0, penalty))


# Proposal and application ------------------------------------------------------------------


@dataclass
class Proposal:
    new_nodes: list = field(default_factory=list)       # [{ref, labels, props}]
    relationships: list = field(default_factory=list)   # [{source, type, target, props, status}]
    updates: list = field(default_factory=list)         # [{node_id, props}]
    deletions: list = field(default_factory=list)       # browserHistory node ids to delete
    deletion_stats: dict = field(default_factory=dict)
    skipped: dict = field(default_factory=dict)
    stats: dict = field(default_factory=dict)
    report: str = ""
    suggestions: list = field(default_factory=list)
    titles: dict = field(default_factory=dict, repr=False)
    labels: dict = field(default_factory=dict, repr=False)
    evidence: dict = field(default_factory=dict)          # key -> evidence breakdown
    feedback_profiles: dict = field(default_factory=dict)  # key -> evidence profile name

    def is_empty(self):
        return not (self.new_nodes or self.relationships or self.updates or self.deletions)


def _collect_suggestions(proposal):
    """One entry per topic/genre suggestion: new nodes and existing nodes gaining links."""
    entries = {}
    order = []
    titles = proposal.titles or {}
    labels = proposal.labels or {}

    def kind_of(target, rel_type=None):
        target_labels = labels.get(target, ())
        if "Genre" in target_labels:
            return "Genre"
        if "Topic" in target_labels:
            return "Topic"
        return "Genre" if rel_type == "BELONGS_TO" else "Topic"

    def add(key, kind, name, is_new):
        if key in entries:
            return
        entries[key] = {
            "key": key, "kind": kind, "name": name, "new": is_new, "links": 0,
            "identity": suggestion_identity(kind, name),
        }
        order.append(key)

    for spec in proposal.new_nodes:
        kind = "Genre" if "Genre" in spec["labels"] else "Topic"
        add(spec["ref"], kind, spec["props"].get("name", spec["ref"]), True)
    for rel in proposal.relationships:
        if rel["type"] not in ("ABOUT", "BELONGS_TO", "INTERESTED_IN"):
            continue
        target = rel["target"]
        if target not in entries:
            add(target, kind_of(target, rel["type"]), titles.get(target, target), False)
    for update in proposal.updates:
        candidates = [update.get("target"), update.get("node_id")]
        for candidate in candidates:
            if not candidate or candidate in entries:
                continue
            target_labels = labels.get(candidate, ())
            if "Topic" in target_labels or "Genre" in target_labels:
                add(candidate, kind_of(candidate), titles.get(candidate, candidate), False)
    for rel in proposal.relationships:
        key = rel.get("suggestion_key")
        if not key or key in entries:
            continue
        source_title = titles.get(rel["source"], rel["source"])
        target_title = titles.get(rel["target"], rel["target"])
        related_name = f"{source_title} <-> {target_title}"
        entries[key] = {
            "key": key, "kind": "Related Topic", "new": False, "links": 0,
            "name": related_name,
            "label": f"Related Topic: {related_name}",
            "identity": suggestion_identity("Related Topic", related_name),
        }
        order.append(key)
    if proposal.deletions:
        count = len(proposal.deletions)
        entries[CLEANUP_KEY] = {
            "key": CLEANUP_KEY, "kind": "Cleanup", "name": f"delete {count} history page(s)",
            "new": False, "links": 0,
            "label": f"Cleanup: delete {count} filtered or stale history page(s)",
        }
        order.append(CLEANUP_KEY)

    counts = Counter()
    for rel in proposal.relationships:
        if rel["type"] in ("ABOUT", "BELONGS_TO") and rel["target"] in entries:
            counts[rel["target"]] += 1
    result = []
    for key in order:
        entry = entries[key]
        entry["links"] = counts.get(key, 0)
        if key != CLEANUP_KEY:
            entry["evidence"] = proposal.evidence.get(key, "")
            entry["profile"] = proposal.feedback_profiles.get(key, "")
        result.append(entry)

    def sort_key(entry):
        if entry["kind"] == "Cleanup":
            return (5, 0, "")
        if entry["kind"] == "Related Topic":
            return (4, 0, entry["name"].casefold())
        group = 0 if entry["new"] else 2
        kind = 0 if entry["kind"] == "Topic" else 1
        return (group + kind, 0, entry["name"].casefold())

    result.sort(key=sort_key)
    return result


def remove_suggestion(proposal, key):
    """Remove one topic/genre suggestion and everything that depends on it.

    Works for new and existing topics and genres: the new node (if any), its resource
    links, its owner INTERESTED_IN edge, its keyword update and any Resource keyword
    updates that were derived from those links are removed, and the report is rebuilt so
    the preview always matches what Apply will do. Returns True when something was removed.
    """
    if not any(entry["key"] == key for entry in proposal.suggestions):
        return False
    if key == CLEANUP_KEY:
        proposal.deletions = []
        proposal.deletion_stats = {}
    elif key.startswith(RELATION_SUGGESTION_PREFIX):
        proposal.relationships = [
            rel for rel in proposal.relationships if rel.get("suggestion_key") != key
        ]
    else:
        proposal.new_nodes = [spec for spec in proposal.new_nodes if spec["ref"] != key]
        proposal.relationships = [rel for rel in proposal.relationships if rel["target"] != key]
        proposal.updates = [
            update for update in proposal.updates
            if update.get("node_id") != key and update.get("target") != key
        ]
    proposal.suggestions = _collect_suggestions(proposal)
    proposal.report = _render_report(proposal, proposal.titles)
    return True


def apply_proposal(nodes, relationships, next_id, proposal):
    """Apply a proposal to the Data tab's in-memory lists. Returns the new next_id."""
    if proposal.deletions:
        deleted = set(proposal.deletions)
        nodes[:] = [node for node in nodes if node["id"] not in deleted]
        relationships[:] = [
            rel for rel in relationships
            if rel["source"] not in deleted and rel["target"] not in deleted
        ]
    ref_map = {}
    for spec in proposal.new_nodes:
        identifier = f"n{next_id}"
        next_id += 1
        ref_map[spec["ref"]] = identifier
        nodes.append({
            "id": identifier,
            "labels": tuple(spec["labels"]),
            "props": {name: (list(value) if isinstance(value, list) else value) for name, value in spec["props"].items()},
        })
    nodes_by_id = {node["id"]: node for node in nodes}
    for update in proposal.updates:
        node = nodes_by_id.get(update["node_id"])
        if node is None:
            continue
        for name, value in update["props"].items():
            node["props"][name] = list(value) if isinstance(value, list) else value
    edge_index = {(rel["source"], rel["type"], rel["target"]): rel for rel in relationships}
    for spec in proposal.relationships:
        source = ref_map.get(spec["source"], spec["source"])
        target = ref_map.get(spec["target"], spec["target"])
        if source not in nodes_by_id or target not in nodes_by_id:
            continue
        key = (source, spec["type"], target)
        existing = edge_index.get(key)
        props = {name: (list(value) if isinstance(value, list) else value) for name, value in spec["props"].items()}
        if existing is not None:
            if existing.get("props", {}).get("origin") != "generated":
                continue
            existing["props"] = props
        else:
            rel = {"source": source, "type": spec["type"], "target": target, "props": props}
            relationships.append(rel)
            edge_index[key] = rel
    return next_id


# Ontology helpers ---------------------------------------------------------------------------


def _allowed_node_props(ontology, label):
    try:
        node_type = ontology.node_type(label)
    except Exception:
        return set()
    return {prop.name for prop in node_type.properties}


def _allowed_rel_props(ontology, rel_type, source_label, target_label):
    names = set()
    for rt in getattr(ontology, "relationship_types", ()):
        if rt.name == rel_type and rt.source == source_label and rt.target == target_label:
            names.update(prop.name for prop in rt.properties)
    return names


# Resource evidence --------------------------------------------------------------------------

BOOK_GENERIC_CATEGORY_KEYS = {
    "book", "books", "kindle", "kindle store", "kindle ebooks", "kindle books",
    "kindle edition", "audible", "audible books originals", "university textbooks",
    "textbooks", "english", "general", "other", "unknown", "new", "used",
    "print replica",
}


def _book_topic_labels(categories):
    """Return the deepest meaningful subject category for an Item book path."""
    label = ""
    for raw in categories if isinstance(categories, list) else ():
        if not isinstance(raw, str):
            continue
        cleaned = clean_title(raw)
        if not cleaned:
            continue
        if _norm_key(cleaned) in BOOK_GENERIC_CATEGORY_KEYS:
            continue
        toks = tokens(cleaned)
        if not toks or _phrase_is_generic(toks):
            continue
        label = cleaned
    return (label,) if label else ()


def _source_weight(kind, description, interaction_kinds, follows, watch_count=0):
    if kind in ("notes", "pdf"):
        return 1.0 + min(1.0, len(description) / 2000.0)
    if kind == "chat":
        return 1.0
    if kind == "book":
        return 1.2
    if kind == "movie":
        return 1.5
    if kind == "bookmark":
        return 1.0  # refined with folded history visits in _collect_items
    if kind == "video":
        weight = 1.0
        if "watched" in interaction_kinds:
            weight += 0.4
        if "liked" in interaction_kinds:
            weight += 0.5
        if watch_count > 0:
            weight += min(0.6, 0.3 * math.log10(1 + watch_count))
        return round(weight, 3)
    if kind == "channel":
        watch_count = max([_to_int(entry.get("watchCount")) for entry in follows] or [0])
        liked_count = max([_to_int(entry.get("likedCount")) for entry in follows] or [0])
        weight = 1.0 + min(1.0, 0.35 * math.log10(1 + max(0, watch_count)))
        if liked_count >= 1:
            weight += 0.15
        return round(weight, 3)
    return 1.0


def _collect_items(nodes, relationships, stats):
    interactions = defaultdict(lambda: defaultdict(list))
    follows = defaultdict(list)
    for rel in relationships:
        if rel["type"] == "INTERACTION":
            kind = str(rel["props"].get("kind") or "").strip()
            interactions[rel["target"]][kind].append(rel["props"])
        elif rel["type"] == "PURCHASED":
            interactions[rel["target"]]["purchased"].append(rel["props"])
        elif rel["type"] == "FOLLOWS":
            follows[rel["target"]].append(rel["props"])

    resource_type = {}
    book_item_ids = set()
    channel_name_by_id = {}
    for node in nodes:
        props = node["props"]
        labels = node.get("labels", ())
        if "Resource" in labels:
            rtype = str(props.get("type") or "").strip()
            resource_type[node["id"]] = rtype
            if rtype == "channel":
                channel_name_by_id[node["id"]] = clean_title(props.get("name") or "")
        elif "Item" in labels and str(props.get("type") or "").strip() == "book":
            resource_type[node["id"]] = "book"
            book_item_ids.add(node["id"])

    # A video belongs to a channel through a channel/video relationship or a channel property.
    channel_of = {}
    for rel in relationships:
        source, target = rel["source"], rel["target"]
        if source in channel_name_by_id and resource_type.get(target) == "youTubeVideo":
            channel_of.setdefault(target, channel_name_by_id[source])
        elif target in channel_name_by_id and resource_type.get(source) == "youTubeVideo":
            channel_of.setdefault(source, channel_name_by_id[target])

    def visit_stats(node_id, props):
        visit_props = interactions.get(node_id, {}).get("visit", [])
        count = len(visit_props)
        dates = set()
        for visit in visit_props:
            value = str(visit.get("date") or visit.get("dateTime") or "").strip()
            if value:
                dates.add(value[:10])
        if count == 0:
            count = 1
            last = str(props.get("lastVisited") or "")
            if last:
                dates.add(last[:10])
        days = len(dates) if dates else 1
        last_date = max(dates) if dates else str(props.get("lastVisited") or "")
        return count, days, last_date, dates

    def latest_interaction_date(node_id, kinds=None):
        values = []
        for kind, props_list in interactions.get(node_id, {}).items():
            if kinds is not None and kind not in kinds:
                continue
            for props_entry in props_list:
                value = str(props_entry.get("date") or props_entry.get("dateTime") or "").strip()
                if value:
                    values.append(value[:10])
        return max(values) if values else ""

    # Bookmarks by canonical URL: history visits for the same URL are folded into the
    # bookmark and the history resource is not used as a separate piece of evidence.
    bookmark_nodes = []
    bookmark_by_canon = {}
    for node in nodes:
        if "Resource" in node["labels"] and resource_type.get(node["id"]) == "bookmark":
            bookmark_nodes.append(node)
            canon = _canonical_url(node["props"].get("url"))
            if canon:
                bookmark_by_canon.setdefault(canon, node["id"])
    bookmark_visits = defaultdict(lambda: {"visits": 0, "dates": set()})
    bookmark_contexts = defaultdict(list)
    history_records = []
    history_profiles = {}
    for node in nodes:
        if "Resource" not in node["labels"] or resource_type.get(node["id"]) != HISTORY_TYPE:
            continue
        stats["history_considered"] += 1
        props = node["props"]
        raw_name = str(props.get("name") or "")
        name = clean_title(raw_name)
        url = str(props.get("url") or "")
        search_context = normalize_text(props.get("searchContext") or "").strip()
        canon = _canonical_url(url)
        visits, days, last, dates = visit_stats(node["id"], props)
        profile = {
            "status": "", "last": last, "visits": visits, "days": days, "has_group": False,
        }
        history_profiles[node["id"]] = profile
        if canon and canon in bookmark_by_canon:
            bookmark_id = bookmark_by_canon[canon]
            bookmark_visits[bookmark_id]["visits"] += visits
            bookmark_visits[bookmark_id]["dates"].update(dates)
            if search_context:
                bookmark_contexts[bookmark_id].append(search_context)
            profile["status"] = "folded_bookmark"
            stats["history_folded_into_bookmarks"] += 1
            continue
        if not name:
            profile["status"] = "empty"
            continue
        if _history_is_utility(name, url):
            profile["status"] = "utility"
            stats["excluded_history_utility"] += 1
            continue
        path = _url_parts(url)[1]
        if path in ("", "/"):
            profile["status"] = "homepage"
            profile["domain"] = _root_domain(url)
            stats["excluded_history_homepage"] += 1
            continue
        if _DUPLICATE_SUFFIX_RE.search(name):
            profile["status"] = "duplicate"
            stats["excluded_history_duplicate_title"] += 1
            continue
        if _UTILITY_TITLE_WORDS_RE.search(name):
            profile["status"] = "utility"
            stats["excluded_history_utility"] += 1
            continue
        if not _has_distinctive_title(name):
            profile["status"] = "generic"
            stats["excluded_history_generic"] += 1
            continue
        history_records.append({
            "node": node, "name": name, "raw_name": raw_name, "domain": _root_domain(url),
            "visits": visits, "days": days, "last": last, "search_context": search_context,
            "repeated": visits >= 2 or days >= 2, "profile": profile,
        })

    def groupable_domain(domain):
        return bool(domain) and domain not in PLATFORM_DOMAINS and domain not in UTILITY_DOMAINS

    # Root-domain groups count both history pages and bookmarks from that publisher.
    domain_counts = Counter()
    for record in history_records:
        if groupable_domain(record["domain"]):
            domain_counts[record["domain"]] += 1
    for node in bookmark_nodes:
        domain = _root_domain(node["props"].get("url"))
        if groupable_domain(domain):
            domain_counts[domain] += 1

    included_history = []
    by_domain = defaultdict(list)
    for record in history_records:
        domain = record["domain"]
        if groupable_domain(domain) and domain_counts[domain] >= MIN_DOMAIN_HISTORY_ITEMS:
            by_domain[domain].append(record)
        elif record["repeated"]:
            included_history.append(record)
        else:
            record["profile"]["status"] = "single_ungrouped"
            stats["excluded_history_single_ungrouped"] += 1
    for records in by_domain.values():
        repeated_records = sorted(
            [record for record in records if record["repeated"]],
            key=lambda record: (record["last"], record["visits"]), reverse=True,
        )
        single_records = sorted(
            [record for record in records if not record["repeated"]],
            key=lambda record: (record["last"], record["visits"]), reverse=True,
        )
        dropped_repeated = repeated_records[MAX_HISTORY_PER_DOMAIN:]
        for record in dropped_repeated:
            record["profile"]["status"] = "repeated_over_cap"
            record["profile"]["has_group"] = True
        repeated_records = repeated_records[:MAX_HISTORY_PER_DOMAIN]
        room = max(0, MAX_HISTORY_PER_DOMAIN - len(repeated_records))
        kept_single = single_records[:room]
        for record in single_records[room:]:
            record["profile"]["status"] = "single_over_cap"
            record["profile"]["has_group"] = True  # belongs to an eligible domain group
        stats["excluded_history_single_over_cap"] += max(0, len(single_records) - len(kept_single))
        included_history.extend(repeated_records)
        included_history.extend(kept_single)

    items = []
    for node in nodes:
        is_book_item = node["id"] in book_item_ids
        if "Resource" not in node["labels"] and not is_book_item:
            continue
        rtype = resource_type.get(node["id"])
        if rtype == HISTORY_TYPE:
            continue
        props = node["props"]
        raw_name = str(props.get("name") or "")
        name = clean_title(raw_name)
        if not name:
            continue
        nameable = _title_is_nameable(raw_name)
        if rtype == QUERY_TYPE:
            description = str(props.get("description") or "")
            match = _SEARCHED_RE.search(description)
            count = max(1, int(match.group(1))) if match else 1
            items.append(Item(
                node_id=node["id"], resource_type=rtype, kind="search", title=name,
                text=normalize_text(name), weight=0.25 * min(count, 4), search_count=count,
                nameable=nameable, last_date=str(props.get("lastVisited") or "")[:10],
            ))
            stats["search_items"] += 1
            continue
        if rtype in SUPPORT_ONLY_TYPES:
            snippet = normalize_text(str(props.get("description") or ""))[:ARTICLE_SNIPPET_CHARS]
            items.append(Item(
                node_id=node["id"], resource_type=rtype, kind="article", title=name,
                text=normalize_text(f"{name}. {snippet}" if snippet else name),
                weight=0.15, nameable=nameable,
                last_date=str(props.get("lastVisited") or "")[:10],
            ))
            stats["article_items"] += 1
            continue
        spec = DIRECT_TYPES.get(rtype)
        if spec is None:
            stats["excluded_other_type"] += 1
            continue
        kind, entertainment = spec
        description_raw = str(props.get("description") or "")
        description = normalize_text(description_raw)
        interaction_kinds = interactions.get(node["id"], {})
        watch_count = _to_int(props.get("watchCount"))
        weight = _source_weight(
            kind, description, interaction_kinds, follows.get(node["id"], []), watch_count
        )
        full_text = ""
        description_chars = 0
        domain = ""
        channel = ""
        folder_leaf = ""
        search_context = normalize_text(props.get("searchContext") or "").strip()
        raw_categories = props.get("categories")
        raw_genres = raw_categories if is_book_item else props.get("genres")
        source_genres = tuple(
            clean_title(genre)
            for genre in (raw_genres if isinstance(raw_genres, list) else ())
            if isinstance(genre, str) and genre.strip()
        )
        source_topics = _book_topic_labels(raw_categories) if is_book_item else ()
        group_key = ""
        visits = 0
        days = 0
        likes = 0
        watch_count = 0
        channel_watches = 0
        last_date = ""
        if kind in TEXT_CONTENT_KINDS:
            snippet = description[:EMBED_CHARS]
            embed_text = normalize_text(f"{name}. {snippet}" if snippet else name)
            full_text = normalize_text(f"{name} {description}").lower() if kind in ("notes", "pdf") else ""
            description_chars = len(description)
            last_date = (
                latest_interaction_date(node["id"], ("modified",))
                or str(props.get("lastVisited") or "")[:10]
                or str(props.get("savedDate") or "")[:10]
            )
        elif kind == "bookmark":
            domain = _root_domain(props.get("url") or "")
            folder_leaf = _bookmark_folder_leaf(props.get("folder") or "")
            folded = bookmark_visits.get(node["id"])
            bookmark_dates = set(folded["dates"]) if folded else set()
            if folded:
                visits = folded["visits"]
                days = len(folded["dates"]) if folded["dates"] else (1 if visits else 0)
                weight = _bookmark_weight(visits, days)
                if visits:
                    stats["bookmarks_with_history"] += 1
            bookmarked_date = latest_interaction_date(node["id"], ("bookmarked",))
            if bookmarked_date:
                bookmark_dates.add(bookmarked_date)
            last_date = max(bookmark_dates) if bookmark_dates else ""
            if not search_context and bookmark_contexts.get(node["id"]):
                search_context = bookmark_contexts[node["id"]][0]
            if folder_leaf:
                group_key = f"folder:{_norm_key(folder_leaf)}"
            elif groupable_domain(domain):
                group_key = f"domain:{domain}"
            context_text = " ".join(part for part in (folder_leaf, search_context) if part)
            embed_text = normalize_text(f"{name}. {context_text}" if context_text else name)
        elif kind == "video":
            channel = channel_of.get(node["id"]) or ""
            for key in ("channel", "channelName", "channel_name"):
                if not channel and isinstance(props.get(key), str) and props.get(key).strip():
                    channel = clean_title(props[key])
            if channel:
                group_key = f"channel:{_norm_key(channel)}"
                embed_text = normalize_text(f"{name}. {channel}")
            else:
                embed_text = normalize_text(name)
            likes = 1 if interaction_kinds.get("liked") else 0
            watch_count = _to_int(props.get("watchCount")) or (1 if "watched" in interaction_kinds else 0)
            last_date = (
                latest_interaction_date(node["id"], ("watched", "liked"))
                or str(props.get("lastVisited") or "")[:10]
            )
        elif kind == "channel":
            channel = name
            group_key = f"channel:{_norm_key(name)}" if name else ""
            embed_text = normalize_text(name)
            follow_props = follows.get(node["id"], [])
            channel_watches = max([_to_int(entry.get("watchCount")) for entry in follow_props] or [0])
            follow_dates = [str(entry.get("lastWatched") or "")[:10] for entry in follow_props if entry.get("lastWatched")]
            last_date = max(follow_dates) if follow_dates else ""
        elif kind == "book":
            embed_text = normalize_text(name)
            purchased_dates = []
            for purchase in interactions.get(node["id"], {}).get("purchased", []):
                for field in ("last", "first", "date"):
                    value = str(purchase.get(field) or "").strip()
                    if value:
                        purchased_dates.append(value[:10])
            last_date = (
                max(purchased_dates) if purchased_dates else ""
                or str(props.get("publishedDate") or "")[:10]
                or str(props.get("savedDate") or "")[:10]
                or str(props.get("lastVisited") or "")[:10]
            )
        else:
            embed_text = normalize_text(name)
            last_date = (
                str(props.get("publishedDate") or "")[:10]
                or str(props.get("savedDate") or "")[:10]
                or str(props.get("lastVisited") or "")[:10]
            )
        if source_genres and kind in ENTERTAINMENT_KINDS:
            embed_text = normalize_text(f"{embed_text}. Genres: {', '.join(source_genres)}")
        items.append(Item(
            node_id=node["id"], resource_type=rtype, kind=kind, title=name,
            text=embed_text, weight=weight,
            node_label="Item" if is_book_item else "Resource",
            source_topics=source_topics, entertainment=entertainment,
            description_chars=description_chars, full_text=full_text, nameable=nameable,
            domain=domain, channel=channel, folder_leaf=folder_leaf,
            search_context=search_context, source_genres=source_genres,
            group_key=group_key, visits=visits, days=days,
            likes=likes, watch_count=watch_count, channel_watches=channel_watches,
            last_date=last_date,
        ))
        stats["direct_items"] += 1

    for record in included_history:
        domain = record["domain"]
        group_key = ""
        if groupable_domain(domain) and domain_counts[domain] >= MIN_DOMAIN_HISTORY_ITEMS:
            group_key = f"domain:{domain}"
        weight = _history_weight(record["visits"], record["days"], domain_counts.get(domain, 0) if group_key else 0)
        record["profile"]["status"] = "included"
        search_context = record.get("search_context") or ""
        history_text = normalize_text(
            f"{record['name']}. {search_context}" if search_context else record["name"]
        )
        items.append(Item(
            node_id=record["node"]["id"], resource_type=HISTORY_TYPE, kind="history",
            title=record["name"], text=history_text, weight=weight,
            nameable=_title_is_nameable(record["raw_name"]), domain=domain,
            search_context=search_context, group_key=group_key,
            visits=record["visits"], days=record["days"],
            single_view=not record["repeated"], last_date=str(record["last"] or "")[:10],
        ))
        stats["history_items"] += 1
        if record["repeated"]:
            stats["history_repeated"] += 1
        else:
            stats["history_single_view"] += 1

    # Group sizes support single-view pages and videos: only groups of at least three
    # pages (domain) or a channel with its videos count as behavioural context.
    group_members = defaultdict(list)
    for item in items:
        if item.group_key:
            group_members[item.group_key].append(item)
    qualified_groups = {}
    for key, members in group_members.items():
        if key.startswith("channel:"):
            minimum = MIN_CHANNEL_GROUP_ITEMS
        elif key.startswith("folder:"):
            minimum = MIN_FOLDER_BOOKMARK_ITEMS
        else:
            minimum = MIN_DOMAIN_HISTORY_ITEMS
        if len(members) >= minimum:
            qualified_groups[key] = len(members)
            for item in members:
                item.group_size = len(members)
    for key, members in group_members.items():
        if key not in qualified_groups:
            for item in members:
                item.group_key = ""
                item.group_size = 0
    stats["domain_groups"] = sum(1 for key in qualified_groups if key.startswith("domain:"))
    stats["folder_groups"] = sum(1 for key in qualified_groups if key.startswith("folder:"))
    stats["channel_groups"] = sum(1 for key in qualified_groups if key.startswith("channel:"))
    stats["history_domain_groups"] = len({
        item.group_key for item in items
        if item.kind == "history" and item.group_key and item.group_key.startswith("domain:")
    })
    stats["videos_in_channel_groups"] = sum(
        1 for item in items if item.kind == "video" and item.group_key and item.group_size >= 3
    )
    for item in items:
        if item.kind == "history":
            profile = history_profiles.get(item.node_id)
            if profile is not None:
                profile["has_group"] = bool(item.group_key and item.group_size >= 3)
        if item.kind not in ("search", "article"):
            stats[f"kind_{item.kind}"] += 1
    # A homepage is never topic evidence, but it is kept while its root domain has an
    # active domain group (at least three non-homepage history/bookmark pages).
    for profile in history_profiles.values():
        if profile.get("status") == "homepage":
            domain = profile.get("domain") or ""
            if domain and f"domain:{domain}" in qualified_groups:
                profile["has_group"] = True
    return items, history_profiles


def _negative_phrases(settings):
    phrases = []
    for entry in settings.get("negative_preferences") or []:
        entity = entry.get("entity") if isinstance(entry, dict) else entry
        phrase = _norm_key(entity or "")
        if phrase:
            phrases.append(phrase)
    return phrases


def _is_negative(name, negatives):
    key = _norm_key(name)
    if not key or not negatives:
        return False
    padded = f" {key} "
    for negative in negatives:
        if key == negative or f" {negative} " in padded:
            return True
        if len(key) >= 4 and f" {key} " in f" {negative} ":
            return True
    return False


# Genre cues ---------------------------------------------------------------------------------


def _cue_matches(title):
    text = _cue_key(clean_title(title))
    matches = []
    for canonical, cues in GENRE_LEXICON.items():
        confidence = 0.0
        if _phrase_in(_norm_key(canonical), text):
            confidence = 1.0
        else:
            for cue in cues:
                if _phrase_in(_norm_key(cue), text):
                    confidence = 0.9
                    break
        if confidence:
            matches.append((canonical, confidence))
    matches.sort(key=lambda pair: (-pair[1], pair[0]))
    return matches[:2]


def _source_genre_matches(genres):
    """Map explicit source genre labels to canonical controlled genres."""
    matches = {}
    for raw_genre in genres or ():
        text = _cue_key(clean_title(str(raw_genre)))
        if not text.strip():
            continue
        for canonical, cues in SOURCE_GENRE_CUES.items():
            if _phrase_in(_norm_key(canonical), text) or any(
                _phrase_in(_norm_key(cue), text) for cue in cues
            ):
                matches[canonical] = 1.0
    return sorted(matches.items())


# Report -------------------------------------------------------------------------------------


def _render_report(proposal, titles):
    lines = ["Generation preview - nothing has been added to the Data tab yet."]
    stats = proposal.stats
    lines.append(f"Embedding model: {stats.get('model', '')}")
    lines.append(
        f"Evidence read: {stats.get('direct_items', 0)} direct resources, "
        f"{stats.get('history_items', 0)} history pages, "
        f"{stats.get('search_items', 0)} searches, {stats.get('article_items', 0)} news headlines."
    )
    if stats.get("history_considered"):
        lines.append(
            f"History grouping: {stats.get('history_single_view', 0)} single-view page(s) used from "
            f"{stats.get('history_domain_groups', 0)} domain group(s), {stats.get('history_repeated', 0)} "
            f"revisited page(s); {stats.get('history_folded_into_bookmarks', 0)} history row(s) folded "
            f"into bookmarks."
        )
        if stats.get("excluded_history_single_ungrouped") or stats.get("excluded_history_utility"):
            lines.append(
                f"History left out: {stats.get('excluded_history_single_ungrouped', 0)} single-view page(s) "
                f"without a domain group, {stats.get('excluded_history_utility', 0)} utility page(s), "
                f"{stats.get('excluded_history_generic', 0)} generic title(s), "
                f"{stats.get('excluded_history_homepage', 0)} homepage(s), "
                f"{stats.get('excluded_history_duplicate_title', 0)} duplicate-title page(s)."
            )
    if stats.get("domain_groups") or stats.get("channel_groups") or stats.get("folder_groups"):
        lines.append(
            f"Source groups: {stats.get('domain_groups', 0)} domain group(s), "
            f"{stats.get('folder_groups', 0)} bookmark folder group(s), "
            f"{stats.get('channel_groups', 0)} channel group(s) with videos."
        )
    lines.append(
        f"Texts embedded: {stats.get('texts_total', 0)} "
        f"({stats.get('texts_new', 0)} newly embedded, {stats.get('texts_cached', 0)} from cache)."
    )
    lines.append("")

    new_topics = [spec for spec in proposal.new_nodes if "Topic" in spec["labels"]]
    new_genres = [spec for spec in proposal.new_nodes if "Genre" in spec["labels"]]

    if new_topics:
        lines.append(f"New topics ({len(new_topics)}):")
        for spec in new_topics:
            props = spec["props"]
            lines.append(f"  + Topic '{props.get('name')}'")
            if props.get("description"):
                lines.append(f"      {props['description']}")
            if props.get("keywords"):
                lines.append("      keywords: " + ", ".join(props["keywords"]))
            rels = [
                rel for rel in proposal.relationships
                if rel["target"] == spec["ref"] and rel["type"] == "ABOUT"
            ]
            for rel in rels[:12]:
                strength = rel["props"].get("strength")
                extra = f", strength {strength}" if strength is not None else ""
                lines.append(f"      {titles.get(rel['source'], rel['source'])} (new{extra})")
            if len(rels) > 12:
                lines.append(f"      ... and {len(rels) - 12} more")
        lines.append("")
    else:
        lines.append("New topics: none")
        lines.append("")

    new_topic_refs = {spec["ref"] for spec in new_topics}
    existing_topic_links = defaultdict(list)
    for rel in proposal.relationships:
        if rel["type"] == "ABOUT" and rel["target"] not in new_topic_refs:
            existing_topic_links[rel["target"]].append(rel)
    if existing_topic_links:
        lines.append(f"Existing topics linked ({len(existing_topic_links)}):")
        for target, rels in existing_topic_links.items():
            lines.append(f"  Topic '{titles.get(target, target)}'")
            if proposal.evidence.get(target):
                lines.append(f"      Evidence: {proposal.evidence[target]}")
            _render_link_lines(lines, rels, titles)
        lines.append("")

    if new_genres:
        lines.append(f"New genres ({len(new_genres)}):")
        for spec in new_genres:
            lines.append(f"  + Genre '{spec['props'].get('name')}'")
            if proposal.evidence.get(spec["ref"]):
                lines.append(f"      Evidence: {proposal.evidence[spec['ref']]}")
            rels = [
                rel for rel in proposal.relationships
                if rel["target"] == spec["ref"] and rel["type"] == "BELONGS_TO"
            ]
            for rel in rels[:12]:
                strength = rel["props"].get("strength")
                extra = f", strength {strength}" if strength is not None else ""
                lines.append(f"      {titles.get(rel['source'], rel['source'])} (new{extra})")
            if len(rels) > 12:
                lines.append(f"      ... and {len(rels) - 12} more")
        lines.append("")
    else:
        lines.append("New genres: none")
        lines.append("")

    new_genre_refs = {spec["ref"] for spec in new_genres}
    existing_genre_links = defaultdict(list)
    for rel in proposal.relationships:
        if rel["type"] == "BELONGS_TO" and rel["target"] not in new_genre_refs:
            existing_genre_links[rel["target"]].append(rel)
    if existing_genre_links:
        lines.append(f"Existing genres linked ({len(existing_genre_links)}):")
        for target, rels in existing_genre_links.items():
            lines.append(f"  Genre '{titles.get(target, target)}'")
            if proposal.evidence.get(target):
                lines.append(f"      Evidence: {proposal.evidence[target]}")
            _render_link_lines(lines, rels, titles)
        lines.append("")

    related_rels = [rel for rel in proposal.relationships if rel["type"] == "RELATED_TO"]
    if related_rels:
        lines.append(f"Related topics ({len(related_rels)}):")
        for rel in related_rels:
            source_title = titles.get(rel["source"], rel["source"])
            target_title = titles.get(rel["target"], rel["target"])
            strength = rel["props"].get("strength")
            extra = f", strength {strength}" if strength is not None else ""
            status = "updated" if rel.get("status") == "update" else "new"
            lines.append(f"  {source_title} -[RELATED_TO]-> {target_title} ({status}{extra})")
            key = rel.get("suggestion_key")
            if key and proposal.evidence.get(key):
                lines.append(f"      Evidence: {proposal.evidence[key]}")
        lines.append("")

    interest = [rel for rel in proposal.relationships if rel["type"] == "INTERESTED_IN"]
    if interest:
        lines.append("Owner interests (Person -[INTERESTED_IN]-> Topic/Genre):")
        for rel in interest:
            strength = rel["props"].get("strength")
            extra = f", strength {strength}" if strength is not None else ""
            status = "updated" if rel.get("status") == "update" else "new"
            lines.append(
                f"  {titles.get(rel['source'], rel['source'])} -> "
                f"{titles.get(rel['target'], rel['target'])} ({status}{extra})"
            )
        lines.append("")

    if proposal.updates:
        lines.append(f"Keyword updates ({len(proposal.updates)}):")
        for update in proposal.updates:
            keywords = update["props"].get("keywords")
            shown = ", ".join(str(value) for value in keywords) if isinstance(keywords, list) else keywords
            lines.append(f"  {titles.get(update['node_id'], update['node_id'])}: keywords now {shown}")
        lines.append("")

    if proposal.deletions:
        info = proposal.deletion_stats or {}
        reasons = info.get("filtered_reasons") or {}
        reason_text = ", ".join(f"{name} {count}" for name, count in sorted(reasons.items()))
        lines.append(f"History cleanup: {len(proposal.deletions)} browser history page(s) to delete when applied:")
        if info.get("filtered"):
            lines.append(
                f"  {info['filtered']} filtered page(s)" + (f" ({reason_text})" if reason_text else "")
            )
        if info.get("stale_single"):
            lines.append(
                f"  {info['stale_single']} single-view page(s) last viewed before {info.get('cutoff', '')} "
                "with no topic or domain/channel association"
            )
        if info.get("stale_homepage"):
            lines.append(
                f"  {info['stale_homepage']} homepage(s) last viewed before {info.get('cutoff', '')} "
                "with no active domain group or topic link"
            )
        lines.append("  (Remove this suggestion in the list above to keep these pages.)")
        lines.append("")

    if proposal.is_empty():
        lines.append("Nothing met the evidence and confidence floors, so there is nothing to apply.")
        lines.append("")
    if proposal.skipped:
        lines.append("Not used (counts):")
        for reason, count in sorted(proposal.skipped.items(), key=lambda pair: (-pair[1], pair[0])):
            lines.append(f"  {count}: {reason}")
    return "\n".join(lines).rstrip() + "\n"


def _render_link_lines(lines, rels, titles, limit=12):
    for rel in rels[:limit]:
        strength = rel["props"].get("strength")
        status = "update" if rel.get("status") == "update" else "new"
        extra = f", strength {strength}" if strength is not None else ""
        lines.append(f"      {titles.get(rel['source'], rel['source'])} ({status}{extra})")
    if len(rels) > limit:
        lines.append(f"      ... and {len(rels) - limit} more")


# Main entry point ---------------------------------------------------------------------------


def propose(nodes, relationships, ontology, settings, embedder=None, cache=None, progress=None, today=None):
    """Return a Proposal without changing nodes or relationships.

    today (a date) is used to judge stale single-view history; defaults to date.today().
    """
    if embedder is None:
        embedder = LocalEmbedder()
    cache = cache or NullCache()
    settings = settings or {}
    today = today or date.today()
    feedback = settings.get("generation_feedback")
    nodes_by_id = {node["id"]: node for node in nodes}
    labels_by_id = {node["id"]: tuple(node["labels"]) for node in nodes}
    titles = {}

    def title_of(node):
        props = node.get("props", {})
        return str(props.get("name") or props.get("is") or node["id"])

    for node in nodes:
        titles[node["id"]] = title_of(node)

    stats = Counter()
    stats["model"] = getattr(embedder, "name", MODEL_NAME)

    _notify(progress, "Collecting resource evidence...")
    items, history_profiles = _collect_items(nodes, relationships, stats)
    for item in items:
        item.weight = round(item.weight * _recency_factor(item.last_date, today), 4)
    items_by_id = {item.node_id: item for item in items}
    negatives = _negative_phrases(settings)

    existing_topics = []
    existing_genres = []
    for node in nodes:
        name = title_of(node)
        if not name:
            continue
        if "Topic" in node["labels"]:
            existing_topics.append((node["id"], name, normalize_text(name)))
        if "Genre" in node["labels"]:
            existing_genres.append((node["id"], name, normalize_text(name)))
    existing_topic_norms = {_norm_key(name) for _, name, _ in existing_topics}
    existing_genre_norms = {_norm_key(name) for _, name, _ in existing_genres}

    owner_node = None
    owner = settings.get("owner") or {}
    if owner.get("type") == "person" and owner.get("name"):
        for node in nodes:
            if "Person" in node["labels"] and str(node["props"].get("name", "")) == str(owner["name"]):
                owner_node = node
                break

    topic_prop_names = _allowed_node_props(ontology, "Topic")
    genre_prop_names = _allowed_node_props(ontology, "Genre")
    resource_prop_names = _allowed_node_props(ontology, "Resource")

    # Every text that will be compared is embedded in batches through the cache.
    texts = [item.text for item in items]
    for item in items:
        for label in item.source_topics:
            normalised_label = normalize_text(label)
            if normalised_label and normalised_label not in texts:
                texts.append(normalised_label)
    texts += [normalised for _, _, normalised in existing_topics]
    texts += [normalised for _, _, normalised in existing_genres]
    texts += [normalize_text(canonical) for canonical in GENRE_LEXICON]
    vectors = embed_texts(texts, embedder, cache, progress, stats=stats)
    for item in items:
        item.vector = vectors[item.text]

    # -- 1. Attach direct resources to existing topics -------------------------------
    desired = {}  # (source_id, rel_type, target_id_or_ref) -> strength
    matched_existing = {}

    topic_vectors = [(tid, vectors[normalised]) for tid, _, normalised in existing_topics]
    for item in items:
        if item.kind in ("search", "article") or item.vector is None:
            continue
        best_id, best_sim = None, -1.0
        for tid, topic_vector in topic_vectors:
            similarity = _dot(item.vector, topic_vector)
            if similarity > best_sim:
                best_id, best_sim = tid, similarity
        if best_id is None or best_sim < ATTACH_TOPIC_SIM:
            continue
        strength = _strength(best_sim, item.weight)
        if strength < STRENGTH_FLOOR:
            continue
        matched_existing[item.node_id] = best_id
        _add_desired(desired, item.node_id, "ABOUT", best_id, strength)

    # -- 2. Genres from explicit cues on entertainment resources ---------------------
    new_nodes = []
    new_topic_count = 0
    new_genre_count = 0
    feedback_profiles = {}
    evidence_by_key = {}
    genre_nodes = {}
    canonical_vectors = {canonical: vectors[normalize_text(canonical)] for canonical in GENRE_LEXICON}
    canonical_by_norm = {_norm_key(canonical): canonical for canonical in GENRE_LEXICON}
    existing_genre_by_norm = {_norm_key(name): gid for gid, name, _ in existing_genres}
    genre_vectors = [(gid, _norm_key(name), vectors[normalised]) for gid, name, normalised in existing_genres]

    def existing_genre_for(canonical):
        norm = _norm_key(canonical)
        if norm in existing_genre_by_norm:
            return existing_genre_by_norm[norm]
        canonical_vector = canonical_vectors[canonical]
        best_id, best_sim = None, -1.0
        for gid, genre_norm, genre_vector in genre_vectors:
            similarity = _dot(canonical_vector, genre_vector)
            if similarity > best_sim:
                best_id, best_sim = gid, similarity
        return best_id if best_sim >= GENRE_NAME_SIM else None

    def create_ref(labels, props):
        ref = f"g{len(new_nodes) + 1}"
        new_nodes.append({"ref": ref, "labels": tuple(labels), "props": dict(props)})
        labels_by_id[ref] = tuple(labels)
        titles[ref] = str(props.get("name", ref))
        return ref

    def existing_topic_for(name):
        name_key = _norm_key(name)
        name_tokens = set(tokens(name))
        for tid, topic_name, _ in existing_topics:
            if _norm_key(topic_name) == name_key:
                return tid
        # A short subtopic or near-variant of an existing topic ("Graph" for "Graph
        # Knowledgebases", "Skeptical Spirituality" for "Spirituality") belongs to that
        # topic rather than becoming a near duplicate.
        if name_tokens and len(name_tokens) <= 3:
            for tid, topic_name, _ in existing_topics:
                topic_tokens = set(tokens(topic_name))
                if not topic_tokens:
                    continue
                if name_tokens < topic_tokens and len(name_tokens) <= 2:
                    return tid
                if topic_tokens < name_tokens and len(topic_tokens) <= 2:
                    return tid
        name_vector = vectors.get(normalize_text(name))
        if name_vector is None:
            return None
        best_id, best_sim = None, -1.0
        for tid, topic_name, normalised in existing_topics:
            similarity = _dot(name_vector, vectors[normalised])
            if similarity > best_sim:
                best_id, best_sim = tid, similarity
        return best_id if best_id is not None and best_sim >= EXISTING_TOPIC_NAME_SIM else None

    for canonical in GENRE_LEXICON:
        target = existing_genre_for(canonical)
        if target is not None:
            genre_nodes[canonical] = target

    genre_evidence = defaultdict(list)
    for item in items:
        if item.kind not in ENTERTAINMENT_KINDS:
            continue
        item_matches = {}
        for canonical, confidence in _cue_matches(item.title):
            item_matches[canonical] = max(item_matches.get(canonical, 0.0), confidence)
        for canonical, confidence in _source_genre_matches(item.source_genres):
            item_matches[canonical] = max(item_matches.get(canonical, 0.0), confidence)
        for canonical, confidence in sorted(item_matches.items(), key=lambda pair: (-pair[1], pair[0])):
            genre_evidence[canonical].append((item, confidence))

    def genre_link_strengths(evidence, use_similarity=False):
        linked = []
        for entry in evidence:
            item, confidence = entry[0], entry[1]
            similarity = entry[2] if use_similarity and len(entry) > 2 else confidence
            strength = _strength(similarity, item.weight)
            if strength >= STRENGTH_FLOOR:
                linked.append((item, strength))
        return linked

    ordered_genres = sorted(
        genre_evidence,
        key=lambda canonical: (-sum(item.weight for item, _ in genre_evidence[canonical]), canonical),
    )
    for canonical in ordered_genres:
        evidence = genre_evidence[canonical]
        if len(evidence) < GENRE_MIN_EVIDENCE:
            stats["skipped_genre_cue_evidence"] += 1
            continue
        if _is_negative(canonical, negatives):
            stats["skipped_negative_preference"] += 1
            continue
        linked = genre_link_strengths(evidence)
        if len(linked) < GENRE_MIN_EVIDENCE:
            stats["skipped_genre_low_confidence"] += 1
            continue
        target = genre_nodes.get(canonical)
        if target is None:
            if new_genre_count >= MAX_NEW_GENRES:
                stats["skipped_genre_cap"] += 1
                continue
            props = {"name": canonical}
            if "origin" in genre_prop_names:
                props["origin"] = "generated"
            target = create_ref(("Genre",), props)
            genre_nodes[canonical] = target
            new_genre_count += 1
        for item, strength in linked:
            _add_desired(desired, item.node_id, "BELONGS_TO", target, strength)

    # -- 2b. Book subject labels from Item categories ---------------------------------
    book_topic_targets = {}
    for item in items:
        if item.kind != "book" or not item.source_topics:
            continue
        for raw_label in item.source_topics:
            label = clean_title(raw_label)
            if not label:
                continue
            if _cue_matches(label) or _source_genre_matches([label]):
                continue
            if _is_negative(label, negatives):
                stats["skipped_negative_preference"] += 1
                continue
            norm = _norm_key(label)
            target = book_topic_targets.get(norm)
            if target is None:
                target = existing_topic_for(label)
                if target is None:
                    if new_topic_count >= MAX_NEW_TOPICS:
                        stats["skipped_topic_cap"] += 1
                        continue
                    props = {"name": label}
                    if "description" in topic_prop_names:
                        props["description"] = f"Inferred from a book category label ({label})."
                    if "origin" in topic_prop_names:
                        props["origin"] = "generated"
                    target = create_ref(("Topic",), props)
                    new_topic_count += 1
                    existing_topic_norms.add(norm)
                    evidence_by_key[target] = f"1 book category label ({label})"
                book_topic_targets[norm] = target
            strength = _strength(0.95, item.weight)
            if strength >= STRENGTH_FLOOR:
                _add_desired(desired, item.node_id, "ABOUT", target, strength)
                matched_existing[item.node_id] = target
                feedback_profiles.setdefault(target, _profile_from_items([item]))

    # -- 3. Cluster the unmatched direct resources, searches and headlines ----------
    _notify(progress, "Grouping resources by meaning...")
    index = _ClusterIndex()
    direct = [
        item for item in items
        if item.kind not in ("search", "article") and item.node_id not in matched_existing
    ]
    direct.sort(key=lambda item: (-item.weight, item.title))
    repeated = sorted(
        [item for item in items if item.kind == "search" and item.search_count >= 2],
        key=lambda item: (-item.weight, item.title),
    )
    singles = sorted(
        [item for item in items if item.kind == "search" and item.search_count < 2],
        key=lambda item: item.title,
    )
    articles = sorted([item for item in items if item.kind == "article"], key=lambda item: item.title)

    def assign(item, threshold, can_seed):
        best_index, best_sim = index.best(item.vector)
        if best_index >= 0 and best_sim >= threshold:
            cluster = index.clusters[best_index]
            cluster.evidence.append((item, best_sim))
            index.update(cluster, item.vector)
            return
        if can_seed:
            cluster = index.add(item.vector)
            cluster.evidence.append((item, 1.0))

    for item in direct:
        assign(item, CLUSTER_JOIN_SIM, True)
    for item in repeated:
        assign(item, QUERY_SEED_JOIN_SIM, True)
    for item in singles:
        best_index, best_sim = index.best(item.vector)
        if best_index >= 0 and best_sim >= SINGLE_QUERY_JOIN_SIM:
            index.clusters[best_index].singles.append(item)
    for item in articles:
        best_index, best_sim = index.best(item.vector)
        if best_index >= 0 and best_sim >= ARTICLE_JOIN_SIM:
            index.clusters[best_index].articles.append(item)

    # -- Behaviour seeds: root-domain groups, bookmark folders and channels ----------
    # A seed only becomes support when enough of its members already land in the same
    # semantic cluster; a site/channel/folder that is semantically scattered stays unused.
    item_cluster = {}
    for cluster in index.clusters:
        for item, _sim in cluster.evidence:
            item_cluster[item.node_id] = cluster.index
    seed_groups = defaultdict(list)
    for item in items:
        if item.group_key:
            seed_groups[item.group_key].append(item)
    seed_supported = set()
    for group_key, members in seed_groups.items():
        kind = group_key.split(":", 1)[0]
        if kind not in ("domain", "folder", "channel"):
            continue
        threshold = 3 if kind == "domain" else 2
        cluster_counts = Counter(
            item_cluster[item.node_id] for item in members if item.node_id in item_cluster
        )
        for cluster_index, count in cluster_counts.items():
            if count < threshold:
                continue
            cluster = index.clusters[cluster_index]
            if kind not in cluster.seed_kinds:
                cluster.seed_kinds.append(kind)
            if group_key not in cluster.seed_groups:
                cluster.seed_groups.append(group_key)
            seed_supported.add(cluster_index)
    stats["behaviour_seed_groups"] = len(seed_groups)
    stats["seed_supported_clusters"] = len(seed_supported)

    def qualifies(cluster):
        evidence = cluster.evidence
        if not evidence:
            return False
        direct_ev = [(item, sim) for item, sim in evidence if item.kind != "search"]
        direct_kinds = {item.kind for item, _ in direct_ev}
        if len(evidence) == 1:
            # A single long note or PDF may stand alone, but only on its own: one long
            # note inside a large cluster must not turn the whole cluster into a topic.
            item = evidence[0][0]
            return (
                item.kind in ("notes", "pdf")
                and item.description_chars >= LONG_NOTE_CHARS
                and _title_is_specific(item.title)
            )
        if cluster.seed_kinds and len(evidence) >= 2:
            return True
        if len(evidence) >= 3 and len(direct_kinds) >= 2:
            return True
        # Behavioural depth replaces the need for a second resource kind when there is
        # enough of one signal: videos watched once, bookmarks, or repeated/grouped
        # history pages. Notes alone never qualify this way.
        if len(direct_kinds) == 1:
            kind = next(iter(direct_kinds))
            items = [item for item, _ in direct_ev]
            if kind == "video":
                if len(items) >= MIN_VIDEO_ONLY_CLUSTER:
                    return True
                # Two single-watch videos from the same subscribed channel are grouped
                # by channel and can qualify together.
                group_keys = {item.group_key for item in items if item.group_key and item.group_size >= 3}
                return len(items) >= 2 and len(group_keys) == 1
            if kind == "channel":
                return len(items) >= MIN_CHANNEL_ONLY_CLUSTER
            if kind == "bookmark":
                if len(items) >= MIN_BOOKMARK_ONLY_CLUSTER:
                    return True
                folder_groups = {
                    item.group_key for item in items
                    if item.group_key.startswith("folder:")
                    and item.group_size >= MIN_FOLDER_BOOKMARK_ITEMS
                }
                return len(items) >= 2 and len(folder_groups) == 1
            if kind == "history":
                return (
                    len(items) >= MIN_HISTORY_ONLY_CLUSTER
                    and (
                        any(item.visits >= 2 for item in items)
                        or sum(1 for item in items if item.group_size >= 3) >= 3
                    )
                )
        return False

    def cluster_profile(cluster):
        direct_ev = [(item, sim) for item, sim in cluster.evidence if item.kind != "search"]
        direct_items = [item for item, _ in direct_ev]
        kind_weights = Counter()
        for item in direct_items:
            kind_weights[item.kind] += item.weight
        content_weight = sum(kind_weights.get(kind, 0.0) for kind in CONTENT_KINDS)
        direct_weight = sum(item.weight for item in direct_items)
        note_led = content_weight > 0 and content_weight >= 0.6 * max(direct_weight, 1e-9)
        domains = {item.domain for item in direct_items if item.domain}
        groups = {item.group_key for item in direct_items if item.group_key and item.group_size >= 3}
        repeat_history = sum(1 for item in direct_items if item.kind == "history" and item.visits >= 2)
        liked_videos = sum(1 for item in direct_items if item.kind == "video" and item.likes > 0)
        seed_bonus = min(
            1.0,
            sum({"channel": 0.6, "folder": 0.5, "domain": 0.4}.get(kind, 0.0) for kind in set(cluster.seed_kinds)),
        )
        score = (
            min(content_weight, 3.0)
            + min(kind_weights.get("video", 0.0), 3.0)
            + min(kind_weights.get("bookmark", 0.0), 3.0)
            + min(kind_weights.get("history", 0.0), 3.0)
            + min(kind_weights.get("channel", 0.0), 2.0)
            + 0.5 * max(0, len(kind_weights) - 1)
            + 0.35 * max(0, len(domains) - 1)
            + 0.25 * min(4, len(groups))
            + seed_bonus
            + min(0.8, 0.2 * repeat_history)
            + min(0.6, 0.2 * liked_videos)
            + min(1.0, sum(item.weight for item in cluster.singles))
            + min(0.75, 0.15 * len(cluster.articles))
        )
        return {
            "score": score,
            "note_led": note_led,
            "content_weight": content_weight,
            "kinds": len(kind_weights),
            "domains": len(domains),
            "history": kind_weights.get("history", 0.0),
            "video": kind_weights.get("video", 0.0),
            "profile": _profile_from_kind_weights(kind_weights),
            "seed_kinds": list(cluster.seed_kinds),
            "seed_groups": list(cluster.seed_groups),
        }

    candidates = []
    for cluster in index.clusters:
        if not qualifies(cluster):
            if cluster.evidence:
                stats["skipped_not_enough_evidence"] += 1
            continue
        direct_ev = [(item, sim) for item, sim in cluster.evidence if item.kind != "search"]
        query_ev = [item for item, _ in cluster.evidence if item.kind == "search"]
        name = _choose_cluster_name(
            [item for item, _ in direct_ev],
            query_ev,
        )
        if not name:
            stats["skipped_no_specific_name"] += 1
            continue
        if _is_negative(name, negatives):
            stats["skipped_negative_preference"] += 1
            continue
        if _name_is_site_brand(name, [item for item, _ in direct_ev]):
            stats["skipped_site_brand_name"] += 1
            continue
        profile = cluster_profile(cluster)
        multiplier = feedback_multiplier(profile["profile"], feedback)
        profile["feedback_multiplier"] = multiplier
        profile["score"] = profile["score"] * multiplier
        candidates.append({
            "cluster": cluster, "name": name, "direct": direct_ev, "queries": query_ev,
            "score": profile["score"], "profile": profile,
        })

    # Embed chosen names so they can be compared with existing topics and genre names.
    candidate_names = [normalize_text(candidate["name"]) for candidate in candidates]
    missing_names = [text for text in candidate_names if text not in vectors]
    if missing_names:
        vectors.update(embed_texts(missing_names, embedder, cache, progress))

    candidates.sort(key=lambda candidate: (-candidate["score"], candidate["cluster"].index))

    def cluster_genre_for(name):
        key = _norm_key(name)
        if key in canonical_by_norm:
            return canonical_by_norm[key]
        name_vector = vectors.get(normalize_text(name))
        if name_vector is None:
            return None
        best, best_sim = None, -1.0
        for canonical, canonical_vector in canonical_vectors.items():
            similarity = _dot(name_vector, canonical_vector)
            if similarity > best_sim:
                best, best_sim = canonical, similarity
        return best if best_sim >= GENRE_NAME_SIM else None

    def linked_for(direct_ev):
        linked = []
        for item, sim in direct_ev:
            strength = _strength(sim, item.weight)
            if strength >= STRENGTH_FLOOR:
                linked.append((item, strength))
        return linked

    seed_kinds_by_target = defaultdict(set)
    new_topic_candidates = []
    # 3a/3b. Genres from entertainment-only clusters and links to existing topics are
    # handled for every candidate; these do not consume the new-topic allowance.
    for candidate in candidates:
        cluster = candidate["cluster"]
        name = candidate["name"]
        direct_ev = candidate["direct"]
        if not direct_ev:
            continue

        all_entertainment = all(item.entertainment for item, _ in direct_ev)
        canonical = cluster_genre_for(name) if all_entertainment and len(direct_ev) >= 2 else None
        if canonical is not None:
            if _is_negative(canonical, negatives):
                stats["skipped_negative_preference"] += 1
                continue
            linked = [
                (item, _strength(sim, item.weight))
                for item, sim in direct_ev
                if _strength(sim, item.weight) >= STRENGTH_FLOOR
            ]
            target = genre_nodes.get(canonical)
            if target is None:
                if len(linked) < GENRE_MIN_EVIDENCE:
                    stats["skipped_genre_low_confidence"] += 1
                    continue
                if new_genre_count >= MAX_NEW_GENRES:
                    stats["skipped_genre_cap"] += 1
                    continue
                props = {"name": canonical}
                if "origin" in genre_prop_names:
                    props["origin"] = "generated"
                target = create_ref(("Genre",), props)
                genre_nodes[canonical] = target
                new_genre_count += 1
            elif len(linked) < 1:
                continue
            feedback_profiles.setdefault(target, candidate["profile"]["profile"])
            seed_kinds_by_target[target].update(candidate["profile"].get("seed_kinds", []))
            for item, strength in linked:
                _add_desired(desired, item.node_id, "BELONGS_TO", target, strength)
            continue

        existing_target = existing_topic_for(name)
        if existing_target is not None:
            topic_vector = next(vectors[normalised] for tid, _, normalised in existing_topics if tid == existing_target)
            added = 0
            for item, _ in direct_ev:
                similarity = _dot(item.vector, topic_vector)
                if similarity < ATTACH_TOPIC_SIM:
                    continue
                strength = _strength(similarity, item.weight)
                if strength < STRENGTH_FLOOR:
                    continue
                _add_desired(desired, item.node_id, "ABOUT", existing_target, strength)
                added += 1
            if added:
                feedback_profiles.setdefault(existing_target, candidate["profile"]["profile"])
                seed_kinds_by_target[existing_target].update(candidate["profile"].get("seed_kinds", []))
            else:
                stats["skipped_no_confident_link"] += 1
            continue

        new_topic_candidates.append(candidate)

    # 3c. New topics: score with per-kind caps, reserve a few slots for non-notes-led
    # clusters when such candidates exist, and only create topics with a confident link.
    selected = []
    selected_name_keys = set()
    note_led_skipped = []
    note_led_selected = 0

    def select_new_topic(candidate):
        nonlocal note_led_selected
        if len(selected) + new_topic_count >= MAX_NEW_TOPICS:
            stats["skipped_topic_cap"] += 1
            return False
        name_key = _norm_key(candidate["name"])
        if name_key in existing_topic_norms or name_key in selected_name_keys:
            stats["skipped_no_confident_link"] += 1
            return False
        linked = linked_for(candidate["direct"])
        if not linked:
            stats["skipped_no_confident_link"] += 1
            return False
        candidate["linked"] = linked
        selected.append(candidate)
        selected_name_keys.add(name_key)
        if candidate["profile"]["note_led"]:
            note_led_selected += 1
        return True

    for candidate in new_topic_candidates:
        if candidate["profile"]["note_led"] and note_led_selected >= MAX_NOTES_LED_NEW_TOPICS:
            note_led_skipped.append(candidate)
            stats["skipped_note_quota"] += 1
            continue
        select_new_topic(candidate)

    if len(selected) < MAX_NEW_TOPICS and note_led_skipped:
        for candidate in note_led_skipped:
            if len(selected) + new_topic_count >= MAX_NEW_TOPICS:
                stats["skipped_topic_cap"] += 1
                continue
            if select_new_topic(candidate):
                stats["skipped_note_quota"] = max(0, stats["skipped_note_quota"] - 1)

    for candidate in selected:
        cluster = candidate["cluster"]
        name = candidate["name"]
        queries = candidate["queries"]
        linked = candidate["linked"]
        name_key = _norm_key(name)
        linked_items = [item for item, _ in linked]
        searches = len(queries) + len(cluster.singles)
        breakdown = _evidence_breakdown(
            linked_items, searches=searches, articles=len(cluster.articles),
            seed_kinds=candidate["profile"].get("seed_kinds", []),
        )
        description = f"Inferred from {breakdown}."
        props = {"name": name}
        if "description" in topic_prop_names:
            props["description"] = description
        if "origin" in topic_prop_names:
            props["origin"] = "generated"
        ref = create_ref(("Topic",), props)
        existing_topic_norms.add(name_key)
        new_topic_count += 1
        evidence_by_key[ref] = breakdown
        feedback_profiles[ref] = candidate["profile"]["profile"]
        seed_kinds_by_target[ref].update(candidate["profile"].get("seed_kinds", []))
        for item, strength in linked:
            _add_desired(desired, item.node_id, "ABOUT", ref, strength)

    # -- 4. Keywords for topics (new and existing) and for linked notes/PDFs --------
    pending_updates = {}
    pending_update_targets = {}

    def add_update(node_id, props, target=None):
        existing_update = pending_updates.setdefault(node_id, {})
        existing_update.update(props)
        if target is not None:
            pending_update_targets[node_id] = target

    topic_link_items = defaultdict(list)
    for (source, rel_type, target), _strength_value in desired.items():
        if rel_type == "ABOUT":
            topic_link_items[target].append(items_by_id.get(source))

    topic_keywords = {}
    for target, linked_items in topic_link_items.items():
        linked_items = [item for item in linked_items if item is not None]
        target_title = titles.get(target, "")
        is_new_topic = any(spec["ref"] == target for spec in new_nodes)
        keywords = _keywords_from_titles(
            [item.title for item in linked_items],
            limit=MAX_KEYWORDS,
            exclude=set(tokens(target_title)),
            # Existing topics only gain terms shared by at least two new links, so a
            # single one-off title cannot add noise to a hand-made topic.
            require_repeat=(not is_new_topic) or len(linked_items) >= 2,
        )
        if not keywords:
            continue
        topic_keywords[target] = keywords
        if target in labels_by_id and "Topic" in labels_by_id[target] and target not in [spec["ref"] for spec in new_nodes]:
            node = nodes_by_id.get(target)
            if node is None:
                continue
            current = node["props"].get("keywords")
            if current is None:
                current = []
            if not isinstance(current, list):
                continue
            existing_keys = {str(value).casefold() for value in current}
            additions = [keyword for keyword in keywords if keyword.casefold() not in existing_keys]
            if additions:
                add_update(target, {"keywords": list(current) + additions})
        else:
            for spec in new_nodes:
                if spec["ref"] == target and "keywords" in topic_prop_names:
                    spec["props"]["keywords"] = keywords
                    break

    if "keywords" in resource_prop_names:
        for (source, rel_type, target), _strength_value in desired.items():
            if rel_type != "ABOUT":
                continue
            item = items_by_id.get(source)
            if item is None or item.kind not in ("notes", "pdf") or not item.full_text:
                continue
            keywords = topic_keywords.get(target)
            if not keywords:
                continue
            note_key = _cue_key(item.full_text)
            matched = [keyword for keyword in keywords if _phrase_in(_norm_key(keyword), note_key)]
            if len(matched) < 2:
                continue
            node = nodes_by_id.get(source)
            if node is None:
                continue
            current = node["props"].get("keywords")
            if current is None:
                current = []
            if not isinstance(current, list):
                continue
            existing_keys = {str(value).casefold() for value in current}
            new_terms = [keyword for keyword in matched if keyword.casefold() not in existing_keys]
            if len(new_terms) < 2:
                continue
            add_update(source, {"keywords": list(current) + new_terms[:3]}, target=target)

    # -- 5. Owner interest, aggregated from the resource links above ----------------
    final_desired = dict(desired)
    if owner_node is not None:
        by_target = defaultdict(list)
        for (source, rel_type, target), strength in desired.items():
            if rel_type in ("ABOUT", "BELONGS_TO"):
                by_target[target].append(strength)
        for target, strengths in by_target.items():
            if not strengths:
                continue
            mean_strength = sum(strengths) / len(strengths)
            volume = min(1.0, len(strengths) / 6.0)
            aggregate = round(0.7 * mean_strength + 30.0 * volume)
            aggregate = max(STRENGTH_FLOOR, min(100, aggregate))
            final_desired[(owner_node["id"], "INTERESTED_IN", target)] = aggregate

    # Evidence breakdown and feedback profile for every linked topic/genre suggestion.
    target_items = defaultdict(list)
    for (source, rel_type, target) in final_desired:
        if rel_type in ("ABOUT", "BELONGS_TO"):
            item = items_by_id.get(source)
            if item is not None:
                target_items[target].append(item)
    for target, linked_items in target_items.items():
        if target not in evidence_by_key:
            evidence_by_key[target] = _evidence_breakdown(
                linked_items, seed_kinds=seed_kinds_by_target.get(target, ())
            )
        if target not in feedback_profiles:
            feedback_profiles[target] = _profile_from_items(linked_items)

    # -- 6. Turn desired links into new/update relationship specs -------------------
    edge_index = {
        (rel["source"], rel["type"], rel["target"]): rel for rel in relationships
    }

    def edge_props(rel_type, source_label, target_label, strength):
        allowed = _allowed_rel_props(ontology, rel_type, source_label, target_label)
        props = {}
        if "strength" in allowed:
            props["strength"] = int(strength)
        if "origin" in allowed:
            props["origin"] = "generated"
        return props

    def props_match(existing_props, new_props):
        keys = set(existing_props) | set(new_props)
        for key in keys:
            old = existing_props.get(key)
            new = new_props.get(key)
            if isinstance(old, (int, float)) and isinstance(new, (int, float)):
                if abs(float(old) - float(new)) > 0.01:
                    return False
            elif old != new:
                return False
        return True

    # -- 5c. Related-topic links from resource co-occurrence between existing topics ----
    existing_topic_ids = {tid for tid, _, _ in existing_topics}
    topic_resources = defaultdict(set)
    for rel in relationships:
        if rel["type"] == "ABOUT" and rel["target"] in existing_topic_ids:
            if {"Resource", "Item"} & set(labels_by_id.get(rel["source"], ())):
                topic_resources[rel["target"]].add(rel["source"])
    for source, rel_type, target in final_desired:
        if rel_type == "ABOUT" and target in existing_topic_ids:
            topic_resources[target].add(source)
    topic_names = {tid: name for tid, name, _ in existing_topics}
    topic_vectors = {tid: vectors[normalised] for tid, _, normalised in existing_topics}
    ordered_topics = sorted(
        existing_topic_ids,
        key=lambda tid: (-len(topic_resources.get(tid, ())), topic_names[tid].casefold(), tid),
    )
    relation_candidates = []
    for index, first in enumerate(ordered_topics):
        first_set = topic_resources.get(first, set())
        if len(first_set) < TOPIC_RELATION_MIN_SHARED:
            continue
        for second in ordered_topics[index + 1:]:
            second_set = topic_resources.get(second, set())
            if len(second_set) < TOPIC_RELATION_MIN_SHARED:
                continue
            shared = len(first_set & second_set)
            if shared < TOPIC_RELATION_MIN_SHARED:
                continue
            union = len(first_set | second_set)
            overlap = shared / min(len(first_set), len(second_set))
            jaccard = shared / union if union else 0.0
            if overlap < TOPIC_RELATION_MIN_OVERLAP or jaccard < TOPIC_RELATION_MIN_JACCARD:
                continue
            semantic = max(0.0, min(1.0, _dot(topic_vectors[first], topic_vectors[second])))
            confidence = 0.40 * overlap + 0.30 * jaccard + 0.30 * semantic
            if confidence < TOPIC_RELATION_MIN_SCORE:
                continue
            relation_candidates.append({
                "source": first, "target": second, "shared": shared, "overlap": overlap,
                "jaccard": jaccard, "semantic": semantic,
                "strength": int(round(100 * confidence)),
            })
    relation_candidates.sort(key=lambda candidate: (
        -candidate["strength"], -candidate["shared"],
        topic_names[candidate["source"]].casefold(), topic_names[candidate["target"]].casefold(),
    ))
    relation_candidates = relation_candidates[:MAX_NEW_TOPIC_RELATIONS]
    stats["topic_relation_candidates"] = len(relation_candidates)

    deletions, deletion_stats = _plan_history_cleanup(
        history_profiles, relationships, final_desired, today
    )
    proposal = Proposal(stats=dict(stats), skipped={}, deletions=deletions, deletion_stats=deletion_stats)
    for (source, rel_type, target), strength in final_desired.items():
        target_labels = labels_by_id.get(target, ())
        source_labels = labels_by_id.get(source, ())
        if rel_type == "ABOUT":
            source_label = "Item" if "Item" in source_labels else "Resource"
            target_label = "Topic"
        elif rel_type == "BELONGS_TO":
            source_label = "Item" if "Item" in source_labels else "Resource"
            target_label = "Genre"
        else:
            source_label = "Person"
            target_label = "Genre" if "Genre" in target_labels else "Topic"
        props = edge_props(rel_type, source_label, target_label, strength)
        existing_rel = edge_index.get((source, rel_type, target))
        if existing_rel is not None:
            existing_props = existing_rel.get("props") or {}
            if existing_props.get("origin") != "generated":
                proposal.skipped["already linked (kept user link)"] = proposal.skipped.get("already linked (kept user link)", 0) + 1
                continue
            if props_match(existing_props, props):
                proposal.skipped["link already up to date"] = proposal.skipped.get("link already up to date", 0) + 1
                continue
            proposal.relationships.append({
                "source": source, "type": rel_type, "target": target,
                "props": props, "status": "update",
            })
        else:
            proposal.relationships.append({
                "source": source, "type": rel_type, "target": target,
                "props": props, "status": "new",
            })

    allowed_related_props = _allowed_rel_props(ontology, "RELATED_TO", "Topic", "Topic")
    for candidate in relation_candidates:
        source, target = candidate["source"], candidate["target"]
        existing_rel = (
            edge_index.get((source, "RELATED_TO", target))
            or edge_index.get((target, "RELATED_TO", source))
        )
        if existing_rel is not None:
            if (existing_rel.get("props") or {}).get("origin") != "generated":
                stats["topic_relations_kept_user"] += 1
                continue
            source, target = existing_rel["source"], existing_rel["target"]
        props = {}
        if "strength" in allowed_related_props:
            props["strength"] = int(candidate["strength"])
        if "origin" in allowed_related_props:
            props["origin"] = "generated"
        if existing_rel is not None and props_match(existing_rel.get("props") or {}, props):
            stats["topic_relations_up_to_date"] += 1
            continue
        suggestion_key = f"{RELATION_SUGGESTION_PREFIX}{source}:{target}"
        proposal.relationships.append({
            "source": source, "type": "RELATED_TO", "target": target, "props": props,
            "status": "update" if existing_rel is not None else "new",
            "suggestion_key": suggestion_key,
        })
        evidence_by_key[suggestion_key] = (
            f"{candidate['shared']} shared resource(s) (overlap {candidate['overlap']:.0%}, "
            f"name similarity {candidate['semantic']:.0%})"
        )
        stats["topic_relations_proposed"] += 1

    proposal.new_nodes = new_nodes
    for node_id, props in pending_updates.items():
        if node_id in nodes_by_id:
            entry = {"node_id": node_id, "props": props}
            if node_id in pending_update_targets:
                entry["target"] = pending_update_targets[node_id]
            proposal.updates.append(entry)
    reasons = {
        "skipped_genre_cue_evidence": "genre cue seen on fewer than 2 entertainment resources",
        "skipped_genre_low_confidence": "genre links below the strength floor",
        "skipped_genre_cap": "new-genre cap reached",
        "skipped_negative_preference": "name matches a negative preference",
        "skipped_not_enough_evidence": "clusters without enough evidence from two source kinds",
        "skipped_no_specific_name": "cluster had no specific name",
        "skipped_site_brand_name": "name was just a website brand",
        "skipped_no_confident_link": "cluster links below the strength floor",
        "skipped_topic_cap": "new-topic cap reached",
        "skipped_note_quota": "notes-led clusters held back for a broader mix (no other candidate took the slot)",
        "excluded_history_utility": "utility history pages ignored (search engines, login pages, AMP caches)",
        "excluded_history_generic": "history pages with generic titles ignored",
        "excluded_history_homepage": "history homepages ignored",
        "excluded_history_duplicate_title": "history pages with duplicate-title '(N)' suffixes ignored",
        "excluded_history_single_ungrouped": "single-visit history pages without a domain group ignored",
        "excluded_history_single_over_cap": "single-visit history pages beyond the per-domain cap ignored",
    }
    for key, label in reasons.items():
        if stats.get(key):
            proposal.skipped[label] = stats[key]
    proposal.titles = dict(titles)
    proposal.labels = dict(labels_by_id)
    proposal.evidence = dict(evidence_by_key)
    proposal.feedback_profiles = dict(feedback_profiles)
    proposal.suggestions = _collect_suggestions(proposal)
    proposal.report = _render_report(proposal, titles)

    rejected = rejected_suggestion_keys(settings)
    if rejected:
        rejected_entries = [
            entry for entry in proposal.suggestions
            if suggestion_identity_for_entry(entry) in rejected
        ]
        removed_rejected = 0
        for entry in rejected_entries:
            if remove_suggestion(proposal, entry["key"]):
                removed_rejected += 1
        if removed_rejected:
            proposal.stats["skipped_rejected_suggestion"] = removed_rejected
            proposal.skipped["suggestion was previously rejected"] = removed_rejected
            proposal.suggestions = _collect_suggestions(proposal)
            proposal.report = _render_report(proposal, titles)
    return proposal


def _add_desired(desired, source, rel_type, target, strength):
    key = (source, rel_type, target)
    if strength > desired.get(key, 0):
        desired[key] = strength


def generate(nodes, relationships, ontology, settings, embedder=None, cache=None, progress=None):
    """Convenience alias used by callers that only need the proposal."""
    return propose(nodes, relationships, ontology, settings, embedder, cache, progress)
