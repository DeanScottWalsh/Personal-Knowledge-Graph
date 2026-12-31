"""Google Takeout preview/import helpers.

Phase 0 is a read-only dry-run preview: these functions read the Takeout ZIP
archive and report candidate nodes/relationships, duplicates already in the
graph and the ontology additions that would be needed. Nothing in this module
writes to the database or ontology.
"""

import bisect
import csv
import html
import io
import json
import re
import zipfile
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote

# (key, label, phase)
CATEGORY_SPECS = (
    ("notebooklm", "NotebookLM notebooks, sources and artifacts", 1),
    ("keep", "Keep notes", 1),
    ("saved", "Saved lists and Discover likes/dislikes", 1),
    ("books", "Google Play Books", 1),
    ("youtube", "YouTube channels and top/liked videos", 2),
    ("news", "Google News read stories (Resources linked to Topic News)", 2),
    ("search", "Search queries saved as Resources", 3),
    ("chrome", "Chrome bookmarks and history visits", 3),
    ("maps", "Saved, labelled and favourite places", 4),
)
CATEGORY_LABELS = {key: label for key, label, _phase in CATEGORY_SPECS}
CATEGORY_PHASES = {key: phase for key, _label, phase in CATEGORY_SPECS}
DEFAULT_CATEGORIES = tuple(key for key, _label, phase in CATEGORY_SPECS if phase == 1)

DEFAULT_OPTIONS = {
    "youtube_channels": 100,
    "youtube_videos": 1000,
}
OPTION_LABELS = {
    "youtube_channels": "YouTube top channels",
    "youtube_videos": "YouTube top/liked videos",
}
IMPORTABLE_CATEGORIES = tuple(key for key, _label, phase in CATEGORY_SPECS if phase in (1, 2, 3, 4))

EXCLUDED_NOTE = (
    "Not selected (skipped by your choices): Fit health summary, Play Games, Contacts, "
    "Calendar, Tasks, Play Store app usage/installs."
)

# Bookmark folders that are structural containers rather than meaningful categories.
GENERIC_BOOKMARK_FOLDERS = {
    "bookmarks", "bookmarks bar", "bookmarks toolbar", "bookmarks menu",
    "other bookmarks", "mobile bookmarks", "favorites", "favorites bar",
    "imported", "imported from firefox", "imported from chrome", "unsorted",
    "saved", "bookmark bar", "bookmarks folder",
}


def clean_bookmark_folder(folder):
    """Return a bookmark folder path without generic root containers."""
    parts = [part.strip() for part in str(folder or "").replace("\\", "/").split("/") if part.strip()]
    kept = [part for part in parts if part.casefold() not in GENERIC_BOOKMARK_FOLDERS]
    return "/".join(kept)


# A Chrome history visit is annotated with a search query when it happened within this
# many seconds after that query.
SEARCH_VISIT_WINDOW_SECONDS = 600

# Ontology additions the chosen import plan needs (applied only in later phases,
# never by Phase 0 preview).
PROPOSED_ONTOLOGY_CHANGES = (
    {
        "kind": "node",
        "name": "Place",
        "phase": 4,
        "description": "node label Place: name* (str), address (str), category (str), url (str), lastVisited (date), visitCount (int)",
    },
    {
        "kind": "relationship",
        "name": "FOLLOWS",
        "source": "Person",
        "target": "Resource",
        "phase": 2,
        "description": "Person -[FOLLOWS]-> Resource: watchCount (int), lastWatched (date), likedCount (int)",
    },
    {
        "kind": "relationship",
        "name": "VISITED",
        "source": "Person",
        "target": "Place",
        "phase": 4,
        "description": "Person -[VISITED]-> Place: count (int), first (date), last (date)",
    },
    {
        "kind": "relationship",
        "name": "SAVED",
        "source": "Person",
        "target": "Place",
        "phase": 4,
        "description": "Person -[SAVED]-> Place (no properties)",
    },
    {
        "kind": "resource_type_choice",
        "value": "channel",
        "phase": 2,
        "description": "Resource.type choice: add 'channel' (for YouTube channel resources)",
    },
    {
        "kind": "resource_type_choice",
        "value": "book",
        "phase": 1,
        "description": "Resource.type choice: add 'book' (for Google Play Books)",
    },
    {
        "kind": "resource_type_choice",
        "value": "chat",
        "phase": 1,
        "description": "Resource.type choice: add 'chat' (for NotebookLM chat responses)",
    },
    {
        "kind": "node_property_choice",
        "node": "Question",
        "property": "promptType",
        "choices": ("prompt", "system", "user"),
        "phase": 1,
        "description": "Question.promptType choice: prompt, system, user (question provenance; NotebookLM USER chat prompts get 'user')",
    },
    {
        "kind": "resource_type_choice",
        "value": "searchQuery",
        "phase": 3,
        "description": "Resource.type choice: add 'searchQuery' (for saved Google Search queries; topic/genre generation paused)",
    },
    {
        "kind": "interaction_kind_choice",
        "values": ("watched", "liked"),
        "phase": 2,
        "description": "Person -[INTERACTION]-> Resource kind choices: add 'watched' and 'liked' (for YouTube videos)",
    },
)

_MY_ACTIVITY_BODY = '<div class="content-cell mdl-cell mdl-cell--6-col mdl-typography--body-1">'
_ACTIVITY_DATE_RE = re.compile(r"(\d{1,2} [A-Za-z]{3,4} \d{4}, \d{2}:\d{2}:\d{2} GMT)")
_ACTIVITY_DATE_FMT = "%d %b %Y, %H:%M:%S GMT"

STOPWORDS = {
    "a", "about", "above", "after", "again", "against", "all", "am", "an", "and", "any", "are",
    "as", "at", "be", "because", "been", "before", "being", "below", "between", "both", "but",
    "by", "can", "could", "did", "do", "does", "doing", "down", "during", "each", "few", "for",
    "from", "further", "had", "has", "have", "having", "he", "her", "here", "hers", "herself",
    "him", "himself", "his", "how", "i", "if", "in", "into", "is", "it", "its", "itself", "just",
    "me", "more", "most", "my", "myself", "no", "nor", "not", "now", "of", "off", "on", "once",
    "only", "or", "other", "our", "ours", "ourselves", "out", "over", "own", "same", "she",
    "should", "so", "some", "such", "than", "that", "the", "their", "theirs", "them", "themselves",
    "then", "there", "these", "they", "this", "those", "through", "to", "too", "under", "until",
    "up", "very", "was", "we", "were", "what", "when", "where", "which", "while", "who", "whom",
    "why", "will", "with", "would", "you", "your", "yours", "yourself", "yourselves", "www",
    "com", "http", "https", "co", "uk", "google", "search", "searched", "near", "nearby", "best",
    "top", "new", "best", "get", "use", "using", "vs", "review", "reviews", "price", "buy",
    "online", "site", "website", "reddit", "youtube", "wikipedia", "wiki", "map", "maps",
    "official", "video", "videos", "channel", "channels", "watch", "watched", "short", "shorts",
    "episode", "episodes", "full", "live", "news", "latest", "update", "updates", "breaking",
    "today", "said", "says", "report", "reports", "world", "one", "two", "first", "last", "make",
    "made", "like", "just", "also", "really", "actually", "everything", "anything", "something",
    "nothing", "will", "can", "may", "might", "must", "should", "could", "would", "part",
}


def normalize_options(options=None):
    options = options or {}
    result = {}
    for key, default in DEFAULT_OPTIONS.items():
        label = OPTION_LABELS[key]
        value = options.get(key, default)
        if isinstance(value, str):
            text = value.strip()
            if not text.isdigit() or int(text) < 1:
                raise ValueError(f"{label} must be a positive whole number, got '{value}'")
            value = int(text)
        elif isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"{label} must be a positive whole number, got '{value}'")
        result[key] = min(value, 100000)
    return result


def _norm_url(url):
    return str(url or "").strip().rstrip("/").lower()


def _clip(text, limit=90):
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(text) > limit:
        return text[: limit - 3] + "..."
    return text


def _existing_index(existing_nodes):
    urls = set()
    names = set()
    names_by_label = defaultdict(set)
    urls_by_type = defaultdict(set)
    names_by_type = defaultdict(set)
    for node in existing_nodes or ():
        props = node.get("props") or {}
        labels = node.get("labels", ()) or ()
        url = props.get("url")
        url_key = _norm_url(url) if isinstance(url, str) and url.strip() else ""
        if url_key:
            urls.add(url_key)
        name = props.get("name")
        name_key = name.strip().lower() if isinstance(name, str) and name.strip() else ""
        if name_key:
            names.add(name_key)
            for label in labels:
                names_by_label[label].add(name_key)
        if "Resource" in labels:
            resource_type = props.get("type")
            if isinstance(resource_type, str) and resource_type.strip():
                resource_type = resource_type.strip()
                if url_key:
                    urls_by_type[resource_type].add(url_key)
                if name_key:
                    names_by_type[resource_type].add(name_key)
    return {
        "urls": urls,
        "names": names,
        "names_by_label": names_by_label,
        "urls_by_type": urls_by_type,
        "names_by_type": names_by_type,
    }


def _category_result(key):
    return {
        "key": key,
        "label": CATEGORY_LABELS.get(key, key),
        "phase": CATEGORY_PHASES.get(key, 0),
        "summary": [],
        "nodes": {},
        "relationships": {},
        "duplicates": 0,
        "duplicate_examples": [],
        "samples": [],
        "warnings": [],
        "items": {},
    }


def _read_text(zf, name):
    try:
        return zf.read(name).decode("utf-8", errors="replace")
    except KeyError:
        return ""


def _activity_bodies(zf, category):
    data = _read_text(zf, f"Takeout/My Activity/{category}/My Activity.html")
    if not data:
        return []
    return [part.split("</div>", 1)[0] for part in data.split(_MY_ACTIVITY_BODY)[1:]]


def _clean_fragment(fragment):
    text = re.sub(r"<br\s*/?>", "\n", fragment, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).replace("\xa0", " ").strip()


def _activity_action(body):
    first = body.split("<br", 1)[0]
    first = first.split("<a", 1)[0]
    return re.sub(r"\s+", " ", _clean_fragment(first)).strip()


def _parse_activity_date(body):
    match = _ACTIVITY_DATE_RE.search(html.unescape(body))
    if not match:
        return None
    date_text = re.sub(r"\bSept\b", "Sep", match.group(1))
    try:
        return datetime.strptime(date_text, _ACTIVITY_DATE_FMT)
    except ValueError:
        return None


def _activity_datetime_parts(value):
    if value is None:
        return "", ""
    return value.date().isoformat(), value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_chat_session(chat_text):
    """Return (user prompt, model response) from a NotebookLM chat HTML/text."""
    cleaned = _html_to_text(chat_text, 200000)
    markers = list(re.finditer(r"\b(MODEL|USER):\s*", cleaned))
    segments = []
    for index, marker in enumerate(markers):
        end = markers[index + 1].start() if index + 1 < len(markers) else len(cleaned)
        segments.append((marker.group(1), cleaned[marker.end():end].strip()))
    user_positions = [i for i, (role, text) in enumerate(segments) if role == "USER" and text]
    prompt = ""
    response = ""
    if user_positions:
        last_user = user_positions[-1]
        prompt = segments[last_user][1]
        for i in range(last_user - 1, -1, -1):
            if segments[i][0] == "MODEL" and segments[i][1]:
                response = segments[i][1]
                break
        if not response:
            for i in range(last_user + 1, len(segments)):
                if segments[i][0] == "MODEL" and segments[i][1]:
                    response = segments[i][1]
                    break
    else:
        models = [text for role, text in segments if role == "MODEL" and text]
        response = models[-1] if models else ""
        if not response:
            response = cleaned
    return prompt, response


def _preview_notebooklm(zf, names, existing, options):
    result = _category_result("notebooklm")
    prefix_root = "Takeout/NotebookLM/"
    entries = [n for n in names if n.startswith(prefix_root)]
    dirs = sorted({n[len(prefix_root):].split("/")[0] for n in entries if "/" in n[len(prefix_root):]})
    notebooks = []
    source_types = Counter()
    duplicate_examples = []
    duplicate_notebooks = 0
    duplicate_resources = 0
    total_sources = total_artifacts = total_chats = total_chat_responses = 0
    for directory in dirs:
        prefix = f"{prefix_root}{directory}/"
        sub = [n[len(prefix):] for n in entries if n.startswith(prefix)]
        title = directory
        created = ""
        root_meta = next((e for e in sub if e.endswith(" metadata.json") and "/" not in e), None)
        if root_meta:
            try:
                meta = json.loads(_read_text(zf, prefix + root_meta))
                title = str(meta.get("title") or directory)
                created = str((meta.get("metadata") or {}).get("createTime") or "")
            except (ValueError, TypeError):
                pass
        sources = [e for e in sub if e.startswith("Sources/") and e.endswith(" metadata.json")]
        artifacts = [e for e in sub if e.startswith("Artifacts/") and e.endswith(" metadata.json")]
        chats = [e for e in sub if e.startswith("Chat History/") and not e.endswith("/")]
        source_titles = []
        for source_entry in sources:
            try:
                smeta = json.loads(_read_text(zf, prefix + source_entry))
                content_type = str((smeta.get("metadata") or {}).get("originalSourceContentType") or "UNKNOWN")
                source_title = str(smeta.get("title") or Path(source_entry).stem.replace(" metadata", ""))
            except (ValueError, TypeError):
                content_type = "UNKNOWN"
                source_title = Path(source_entry).stem
            source_types[content_type.replace("SOURCE_CONTENT_TYPE_", "")] += 1
            source_titles.append(source_title)
        artifact_titles = []
        for artifact_entry in artifacts:
            try:
                ameta = json.loads(_read_text(zf, prefix + artifact_entry))
                artifact_title = str(ameta.get("title") or artifact_entry)
            except (ValueError, TypeError):
                artifact_title = artifact_entry
            artifact_titles.append(artifact_title)
        chat_responses = 0
        for chat_entry in chats:
            chat_text = _read_text(zf, prefix + chat_entry)
            _prompt, response = _parse_chat_session(chat_text)
            if response:
                chat_responses += 1
                chat_url = _synthetic_url("notebooklm", f"{directory}/Chat History/{Path(chat_entry).stem}")
                if _norm_url(chat_url) in existing["urls"]:
                    duplicate_resources += 1
                    if len(duplicate_examples) < 5:
                        duplicate_examples.append(f"Chat response: {directory}")
        total_sources += len(sources)
        total_artifacts += len(artifacts)
        total_chats += len(chats)
        total_chat_responses += chat_responses
        if title.strip().lower() in existing["names_by_label"].get("Project", set()):
            duplicate_notebooks += 1
            if len(duplicate_examples) < 5:
                duplicate_examples.append(title)
        notebooks.append({
            "title": title, "directory": directory, "created": created,
            "sources": source_titles, "artifacts": artifact_titles, "chat_sessions": len(chats),
            "chat_responses": chat_responses,
        })
    raw_project = len(notebooks)
    raw_resources = total_sources + total_artifacts + total_chat_responses
    raw_questions = total_chats
    new_project = max(0, raw_project - duplicate_notebooks)
    new_resources = max(0, raw_resources - duplicate_resources)
    new_questions = raw_questions
    new_chat_responses = max(0, total_chat_responses - duplicate_resources)
    result["nodes"] = {"Project": new_project, "Resource": new_resources, "Question": new_questions}
    # Relationships: Project -[HAS]-> Resource, Question -[ABOUT]-> Project, Resource -[ANSWERS]-> Question
    result["relationships"] = {
        "Project -[HAS]-> Resource": new_resources - new_chat_responses,
        "Question -[ABOUT]-> Project": new_questions,
        "Resource -[ANSWERS]-> Question": new_chat_responses,
    }
    result["duplicates"] = duplicate_notebooks + duplicate_resources
    result["duplicate_examples"] = duplicate_examples[:5]
    type_text = ", ".join(f"{k.title()} {v}" for k, v in sorted(source_types.items()))
    result["summary"] = [
        f"Notebooks: {len(notebooks)}; sources: {total_sources}; artifacts: {total_artifacts}; "
        f"chat sessions: {total_chats} (responses: {total_chat_responses})",
        f"Source types: {type_text or 'none'}",
        "Mapping: notebooks -> Project; sources/artifacts -> Resource; chat prompts -> Question {promptType='user'}; "
        "responses -> Resource (type='chat'); Project -[HAS]-> Resource, Question -[ABOUT]-> Project, "
        "Resource -[ANSWERS]-> Question",
    ]
    result["samples"] = [
        f"Notebook '{nb['title']}': {len(nb['sources'])} sources, {len(nb['artifacts'])} artifacts, "
        f"{nb['chat_sessions']} chat ({nb.get('chat_responses', 0)} responses)"
        for nb in notebooks[:5]
    ]
    result["items"] = {"notebooks": notebooks}
    return result


def _preview_keep(zf, names, existing, options):
    result = _category_result("keep")
    entries = [n for n in names if n.startswith("Takeout/Keep/") and n.endswith(".json")]
    notes = []
    trashed = 0
    archived = 0
    duplicates = 0
    duplicate_examples = []
    for name in entries:
        try:
            data = json.loads(_read_text(zf, name))
        except (ValueError, TypeError):
            continue
        if data.get("isTrashed"):
            trashed += 1
            continue
        title = str(data.get("title") or "").strip()
        text = str(data.get("textContent") or "").strip()
        if not title:
            title = next((line.strip() for line in text.splitlines() if line.strip()), "(untitled)")
        if data.get("isArchived"):
            archived += 1
        note_url = _synthetic_url("keep", Path(name).stem)
        is_dup = _norm_url(note_url) in existing["urls"]
        if is_dup:
            duplicates += 1
            if len(duplicate_examples) < 5:
                duplicate_examples.append(title)
        notes.append({
            "title": title,
            "text": text,
            "created": data.get("createdTimestampUsec"),
            "archived": bool(data.get("isArchived")),
        })
    new_notes = max(0, len(notes) - duplicates)
    result["nodes"] = {"Resource": new_notes}
    result["relationships"] = {"Person -[CREATED]-> Resource": new_notes}
    result["duplicates"] = duplicates
    result["duplicate_examples"] = duplicate_examples
    result["summary"] = [
        f"Keep notes: {len(entries)} JSON notes; candidates: {len(notes)} (trashed skipped: {trashed}; archived: {archived})",
        "Mapping: Resource (type='notes', full text in description) + Person -[CREATED]-> Resource",
    ]
    result["samples"] = [f"{_clip(n['title'], 70)} ({len(n['text'])} chars{', archived' if n['archived'] else ''})" for n in notes[:6]]
    result["items"] = {"notes": notes}
    return result


def _discover_liked_and_negative(zf, existing):
    liked = []
    negative = []
    liked_text = _read_text(zf, "Takeout/Discover/Your liked content.csv")
    lines = liked_text.splitlines()
    for line in lines[1:] if lines and lines[0].lstrip().lower().startswith("content url") else lines:
        parts = line.split("\t")
        url = parts[0].strip() if parts else ""
        if not url:
            continue
        liked.append({"url": url, "liked_date": parts[1].strip() if len(parts) > 1 else ""})
    negative_text = _read_text(zf, "Takeout/Discover/Not interested setting.csv")
    lines = negative_text.splitlines()
    for line in lines[1:] if lines and lines[0].lstrip().lower().startswith("entity name") else lines:
        parts = line.split("\t")
        entity = parts[0].strip() if parts else ""
        if not entity:
            continue
        negative.append({"entity": entity, "setting": parts[1].strip() if len(parts) > 1 else ""})
    return liked, negative


def _preview_saved(zf, names, existing, options):
    result = _category_result("saved")
    saved_files = sorted(
        n for n in names
        if n.startswith("Takeout/Saved/") and n.endswith(".csv") and not n.endswith("Favourite places.csv")
    )
    saved_items = []
    by_list = Counter()
    for filename in saved_files:
        list_name = Path(filename).stem
        text = _read_text(zf, filename)
        for row in csv.DictReader(io.StringIO(text)):
            title = (row.get("Title") or "").strip()
            url = (row.get("URL") or "").strip()
            if not title and not url:
                continue
            by_list[list_name] += 1
            saved_items.append({
                "list": list_name,
                "title": title,
                "url": url,
                "note": (row.get("Note") or "").strip(),
                "tags": (row.get("Tags") or "").strip(),
            })
    liked, negative = _discover_liked_and_negative(zf, existing)
    candidate_urls = []
    candidates = []
    for item in saved_items:
        key = _norm_url(item["url"]) or item["title"].strip().lower()
        if not key:
            continue
        candidates.append(("saved", item, key))
        candidate_urls.append(key)
    for item in liked:
        key = _norm_url(item["url"])
        if not key:
            continue
        candidates.append(("liked", item, key))
        candidate_urls.append(key)
    # Deduplicate within the archive first
    seen = set()
    unique_candidates = []
    internal_duplicates = 0
    for kind, item, key in candidates:
        if key in seen:
            internal_duplicates += 1
            continue
        seen.add(key)
        unique_candidates.append((kind, item, key))
    duplicates = 0
    duplicate_examples = []
    new_candidates = []
    for kind, item, key in unique_candidates:
        if key in existing["urls"] or (kind == "saved" and not item.get("url") and key in existing["names"]):
            duplicates += 1
            if len(duplicate_examples) < 5:
                duplicate_examples.append(item.get("title") or item.get("url") or key)
            continue
        new_candidates.append((kind, item))
    result["nodes"] = {"Resource": len(new_candidates)}
    result["relationships"] = {"Person -[INTERACTION]-> Resource": len(new_candidates)}
    result["duplicates"] = duplicates
    result["duplicate_examples"] = duplicate_examples
    list_text = ", ".join(f"{name}: {count}" for name, count in sorted(by_list.items()))
    result["summary"] = [
        f"Saved list items: {len(saved_items)} ({list_text}); Discover liked URLs: {len(liked)}; "
        f"not-interested/blocked entities: {len(negative)}",
        f"Archive duplicates skipped: {internal_duplicates}",
        "Mapping: saved/liked URLs -> Resource (bookmark/article/website) + Person -[INTERACTION]-> Resource {kind='bookmarked'}; "
        "negative preferences kept as a filter list (no nodes by default)",
    ]
    samples = []
    for list_name in sorted(by_list):
        first = next((i for i in saved_items if i["list"] == list_name), None)
        if first:
            samples.append(f"Saved '{list_name}': {by_list[list_name]} item(s), e.g. {_clip(first['title'] or first['url'], 70)}")
    for item in liked[:2]:
        samples.append(f"Discover liked: {_clip(item['url'], 80)}")
    if negative:
        samples.append(f"Not interested/blocked: {len(negative)} entities (e.g. {_clip(negative[0]['entity'], 50)})")
    result["samples"] = samples[:8]
    result["items"] = {
        "saved": saved_items,
        "liked": liked,
        "negative": negative,
        "new_candidates": [{"kind": kind, **item} for kind, item in new_candidates],
    }
    return result


def _preview_books(zf, names, existing, options):
    result = _category_result("books")
    entries = sorted(
        n for n in names
        if n.startswith("Takeout/Google Play Books/") and n.endswith(".html")
    )
    books = []
    duplicates = 0
    duplicate_examples = []
    for name in entries:
        relative = name[len("Takeout/Google Play Books/"):]
        title = Path(relative).stem.replace("_", "'", 1) if "_s " in Path(relative).stem else Path(relative).stem.replace("_", " ")
        html_text = _read_text(zf, name)
        match = re.search(r"<title>(.*?)</title>", html_text, re.I | re.S)
        if match:
            title = html.unescape(match.group(1)).strip() or title
        book_url = _synthetic_url("playbooks", title)
        if _norm_url(book_url) in existing["urls"]:
            duplicates += 1
            if len(duplicate_examples) < 5:
                duplicate_examples.append(title)
        books.append({"title": title, "path": name})
    new_books = max(0, len(books) - duplicates)
    result["nodes"] = {"Resource": new_books}
    result["relationships"] = {}
    result["duplicates"] = duplicates
    result["duplicate_examples"] = duplicate_examples
    result["summary"] = [
        f"Play Books: {len(books)} book(s); candidates: {new_books}",
        "Mapping: Resource (type='book' — requires adding 'book' to Resource.type choices in a later phase)",
    ]
    result["samples"] = [_clip(book["title"], 80) for book in books[:5]]
    result["items"] = {"books": books}
    return result


def _parse_youtube(zf, names):
    data = _read_text(zf, "Takeout/My Activity/YouTube/My Activity.html")
    bodies = [part.split("</div>", 1)[0] for part in data.split(_MY_ACTIVITY_BODY)[1:]]
    anchor_re = re.compile(r'<a\b[^>]*href="([^"]*)"[^>]*>(.*?)</a>', re.I | re.S)
    video_re = re.compile(r"(?:youtube\.com/watch\?v=|youtu\.be/)([\w-]+)")
    channel_re = re.compile(r"youtube\.com/(?:channel/([\w-]+)|@([\w.-]+))")
    actions = Counter()
    channels = {}
    videos = {}
    max_dt = None
    for body in bodies:
        action = _activity_action(body)
        actions[action] += 1
        video_id = video_title = channel_id = channel_name = None
        for match in anchor_re.finditer(body):
            href = html.unescape(match.group(1))
            label = html.unescape(re.sub(r"<[^>]+>", "", match.group(2))).replace("\xa0", " ").strip()
            if video_id is None:
                vm = video_re.search(href)
                if vm:
                    video_id = vm.group(1)
                    video_title = label or video_id
                    continue
            if channel_id is None:
                cm = channel_re.search(href)
                if cm:
                    channel_id = cm.group(1) or ("@" + cm.group(2))
                    channel_name = label or channel_id
        dt = _parse_activity_date(body)
        if dt is not None and (max_dt is None or dt > max_dt):
            max_dt = dt
        watched = action.lower().startswith("watched")
        liked = action.lower().startswith("liked")
        if channel_id:
            channel = channels.setdefault(channel_id, {
                "id": channel_id,
                "name": channel_name or channel_id,
                "url": f"https://www.youtube.com/channel/{channel_id}" if not channel_id.startswith("@") else f"https://www.youtube.com/{channel_id}",
                "likes": 0,
                "like_times": [],
                "watch_times": [],
                "last": None,
            })
            if channel_name and (not channel["name"] or channel["name"] == channel["id"]):
                channel["name"] = channel_name
            if watched:
                channel["watch_times"].append(dt)
            if liked:
                channel["likes"] += 1
                channel["like_times"].append(dt)
            if dt is not None and (channel["last"] is None or dt > channel["last"]):
                channel["last"] = dt
        if video_id:
            video = videos.setdefault(video_id, {
                "id": video_id,
                "title": video_title or video_id,
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "channel_id": channel_id or "",
                "channel_name": channel_name or "",
                "likes": 0,
                "like_times": [],
                "watch_times": [],
                "last": None,
            })
            if video_title and (not video["title"] or video["title"] == video_id):
                video["title"] = video_title
            if channel_name and not video.get("channel_name"):
                video["channel_name"] = channel_name
            if channel_id and not video.get("channel_id"):
                video["channel_id"] = channel_id
            if watched:
                video["watch_times"].append(dt)
            if liked:
                video["likes"] += 1
                video["like_times"].append(dt)
            if dt is not None and (video["last"] is None or dt > video["last"]):
                video["last"] = dt
    return bodies, actions, channels, videos, max_dt


def _yt_weight(ts, max_dt):
    if ts is None or max_dt is None:
        return 1.0
    return 1.0 if (max_dt - ts).days <= 365 else 0.25


def _youtube_selection(channels, videos, max_dt, options):
    channel_list = []
    for channel in channels.values():
        times = [ts for ts in channel["watch_times"] + channel.get("like_times", []) if ts is not None]
        score = sum(_yt_weight(ts, max_dt) for ts in channel["watch_times"]) + 3.0 * channel["likes"]
        channel_list.append({
            "id": channel["id"], "name": channel["name"], "url": channel["url"],
            "platform": "YouTube",
            "description": (
                f"YouTube channel imported from Google Takeout activity "
                f"({len(channel['watch_times'])} watches, {channel['likes']} likes)."
            ),
            "watches": len(channel["watch_times"]), "likes": channel["likes"],
            "score": round(score, 2),
            "last": channel["last"].isoformat() if channel["last"] else "",
            "last_date": max(times).date().isoformat() if times else "",
        })
    channel_list.sort(key=lambda c: (-c["score"], -c["watches"], c["name"].lower()))
    video_list = []
    for video in videos.values():
        watch_times = video["watch_times"]
        like_times = video.get("like_times", [])
        times = [ts for ts in watch_times + like_times if ts is not None]
        score = sum(_yt_weight(ts, max_dt) for ts in watch_times) + 3.0 * video["likes"]
        last_watch = max([ts for ts in watch_times if ts is not None], default=None)
        last_like = max([ts for ts in like_times if ts is not None], default=None)
        first_date = min(times).date().isoformat() if times else ""
        last_date = max(times).date().isoformat() if times else ""
        video_list.append({
            "id": video["id"], "title": video["title"], "url": video["url"],
            "channel_id": video.get("channel_id", ""),
            "channel_name": video.get("channel_name", ""),
            "watches": len(watch_times), "likes": video["likes"],
            "watch_days": len({ts.date() for ts in watch_times if ts is not None}),
            "score": round(score, 2),
            "last": video["last"].isoformat() if video["last"] else "",
            "first_date": first_date,
            "last_date": last_date,
            "last_watch_date": last_watch.date().isoformat() if last_watch else "",
            "last_watch_datetime": last_watch.strftime("%Y-%m-%dT%H:%M:%S") if last_watch else "",
            "last_like_date": last_like.date().isoformat() if last_like else "",
            "last_like_datetime": last_like.strftime("%Y-%m-%dT%H:%M:%S") if last_like else "",
        })
    video_list.sort(key=lambda v: (-v["score"], -v["watches"], v["title"].lower()))
    # Exclude likely ads: videos watched more than 10 times with no likes.
    eligible_videos = [v for v in video_list if not (v["watches"] > 10 and v["likes"] == 0)]
    excluded_videos = [v for v in video_list if v["watches"] > 10 and v["likes"] == 0]
    selected_channels = channel_list[: min(options["youtube_channels"], len(channel_list))]
    video_limit = min(options["youtube_videos"], len(eligible_videos))
    # All liked videos are kept first; then videos watched repeatedly or from a followed
    # channel; then the remaining highest-scoring eligible videos up to the limit.
    followed_ids = {channel["id"] for channel in selected_channels}
    followed_names = {channel["name"].strip().lower() for channel in selected_channels if channel["name"]}
    liked_videos = [v for v in eligible_videos if v["likes"] > 0]

    def is_priority(video):
        return (
            video["watches"] >= 2
            or video.get("channel_id") in followed_ids
            or (video.get("channel_name") or "").strip().lower() in followed_names
        )

    selected_videos = liked_videos[:video_limit]
    chosen = {id(video) for video in selected_videos}
    for video in eligible_videos:
        if len(selected_videos) >= video_limit:
            break
        if id(video) not in chosen and video["likes"] == 0 and is_priority(video):
            selected_videos.append(video)
            chosen.add(id(video))
    for video in eligible_videos:
        if len(selected_videos) >= video_limit:
            break
        if id(video) not in chosen:
            selected_videos.append(video)
            chosen.add(id(video))
    selected_videos.sort(key=lambda v: (-v["score"], -v["watches"], v["title"].lower()))
    return channel_list, video_list, selected_channels, selected_videos, excluded_videos


def _preview_youtube(zf, names, existing, options):
    result = _category_result("youtube")
    bodies, actions, channels, videos, max_dt = _parse_youtube(zf, names)
    if not bodies:
        result["warnings"].append("No YouTube activity file found")
        return result
    channel_list, video_list, selected_channels, selected_videos, excluded_videos = _youtube_selection(
        channels, videos, max_dt, options
    )
    duplicate_examples = []
    existing_channel_names = existing["names_by_type"].get("channel", set())
    existing_channel_urls = existing["urls_by_type"].get("channel", set())
    new_channels = []
    dup_channels = 0
    for channel in selected_channels:
        if _norm_url(channel["url"]) in existing_channel_urls or channel["name"].strip().lower() in existing_channel_names:
            dup_channels += 1
            if len(duplicate_examples) < 5:
                duplicate_examples.append(channel["name"])
        else:
            new_channels.append(channel)
    new_videos = []
    dup_videos = 0
    for video in selected_videos:
        if _norm_url(video["url"]) in existing["urls"]:
            dup_videos += 1
            if len(duplicate_examples) < 5:
                duplicate_examples.append(video["title"])
        else:
            new_videos.append(video)
    interaction_count = sum(
        (1 if video["watches"] else 0) + (1 if video["likes"] else 0) for video in new_videos
    )
    watched_records = sum(count for action, count in actions.items() if action.lower().startswith("watched"))
    liked_records = sum(count for action, count in actions.items() if action.lower().startswith("liked"))
    result["nodes"] = {"Resource": len(new_channels) + len(new_videos)}
    result["relationships"] = {
        "Person -[FOLLOWS]-> Resource": len(new_channels),
        "Person -[INTERACTION]-> Resource": interaction_count,
    }
    result["duplicates"] = dup_channels + dup_videos
    result["duplicate_examples"] = duplicate_examples[:5]
    result["summary"] = [
        f"Activity records: {len(bodies)} (watched: {watched_records}; liked: {liked_records}; other: {len(bodies) - watched_records - liked_records})",
        f"Unique channels: {len(channel_list)}; unique videos: {len(video_list)} "
        f"(excluded {len(excluded_videos)} likely ads with >10 watches and 0 likes; {len(video_list) - len(excluded_videos)} eligible)",
        f"Selected: top {len(selected_channels)} channels, top/liked {len(selected_videos)} eligible videos "
        f"(ranking: recency-weighted watches over last 365 days + 3 x likes)",
        "Mapping: Resource (channel) + Person -[FOLLOWS]-> Resource; Resource (youTubeVideo) + "
        "Person -[INTERACTION]-> Resource {kind='watched' and/or 'liked'}",
    ]
    result["samples"] = [
        f"Channel {c['name']} ({c['watches']} watches, {c['likes']} likes, score {c['score']})"
        for c in selected_channels[:4]
    ] + [
        f"Video {_clip(v['title'], 60)} ({v['watches']} watches, {v['likes']} likes)"
        for v in selected_videos[:4]
    ]
    result["items"] = {
        "selected_channels": selected_channels,
        "selected_videos": selected_videos,
        "excluded_videos": excluded_videos[:10],
        "counts": {
            "records": len(bodies), "channels": len(channel_list), "videos": len(video_list),
            "watched_records": watched_records, "liked_records": liked_records,
            "excluded_ads": len(excluded_videos),
        },
    }
    return result


def _parse_news_articles(zf):
    bodies = _activity_bodies(zf, "Google News")
    actions = Counter()
    articles = {}
    for body in bodies:
        action = _activity_action(body)
        actions[action] += 1
        if not action.lower().startswith("read"):
            continue
        anchor = re.search(r'<a\b[^>]*href="([^"]*)"[^>]*>(.*?)</a>', body, re.I | re.S)
        if not anchor:
            continue
        href = html.unescape(anchor.group(1))
        title = html.unescape(re.sub(r"<[^>]+>", "", anchor.group(2))).replace("\xa0", " ").strip()
        match = re.match(r"https?://(?:www\.)?google\.com/url\?(?:[^#]*&)?q=([^&]+)", href)
        if match:
            href = unquote(match.group(1))
        key = _norm_url(href) or title.lower()
        if not key:
            continue
        dt = _parse_activity_date(body)
        article = articles.setdefault(key, {
            "url": href, "title": title, "reads": 0, "first_dt": None, "last_dt": None,
        })
        article["reads"] += 1
        if dt is not None:
            if article["first_dt"] is None or dt < article["first_dt"]:
                article["first_dt"] = dt
            if article["last_dt"] is None or dt > article["last_dt"]:
                article["last_dt"] = dt
    ordered = []
    for article in articles.values():
        domain_match = re.match(r"https?://([^/]+)", article["url"])
        domain = domain_match.group(1).lstrip("www.").lower() if domain_match else ""
        ordered.append({
            "url": article["url"],
            "title": article["title"] or article["url"],
            "reads": article["reads"],
            "first_date": article["first_dt"].date().isoformat() if article["first_dt"] else "",
            "last_date": article["last_dt"].date().isoformat() if article["last_dt"] else "",
            "domain": domain,
        })
    ordered.sort(key=lambda a: (-a["reads"], a["title"].lower(), a["url"]))
    return bodies, actions, ordered


def _preview_news(zf, names, existing, options):
    result = _category_result("news")
    bodies, actions, articles = _parse_news_articles(zf)
    domains = Counter(a["domain"] for a in articles if a["domain"])
    followed = {}
    for name in ("followed_topics.txt", "followed_sources.txt", "followed_locations.txt", "magazines.txt", "articles.txt"):
        text = _read_text(zf, f"Takeout/News/{name}")
        followed[name] = len([line for line in text.splitlines() if line.strip()])
    new_articles = []
    duplicate_examples = []
    duplicate_articles = 0
    for article in articles:
        key = _norm_url(article["url"])
        if key in existing["urls"]:
            duplicate_articles += 1
            if len(duplicate_examples) < 5:
                duplicate_examples.append(article["title"])
        else:
            new_articles.append(article)
    news_topic_exists = "news" in existing["names_by_label"].get("Topic", set())
    new_topic = 0 if news_topic_exists else 1
    if news_topic_exists:
        duplicate_examples.append("Topic News")
    result["nodes"] = {"Resource": len(new_articles), "Topic": new_topic}
    result["relationships"] = {"Resource -[ABOUT]-> Topic": len(new_articles)}
    result["duplicates"] = duplicate_articles + (1 if news_topic_exists else 0)
    result["duplicate_examples"] = duplicate_examples[:5]
    read_records = sum(count for action, count in actions.items() if action.lower().startswith("read"))
    result["summary"] = [
        f"Activity records: {len(bodies)} (read: {read_records}); unique read stories: {len(articles)}",
        f"Top sources: " + (", ".join(f"{d} ({n})" for d, n in domains.most_common(5)) or "none"),
        "News follow lists: " + ", ".join(f"{k.replace('.txt', '')} {v}" for k, v in followed.items()),
        "Mapping: each read story -> Resource (type='article', title/url/dates); linked Resource -[ABOUT]-> Topic 'News' {strength=100}; no derived keyword topics",
    ]
    result["samples"] = [
        f"{_clip(a['title'], 65)} ({a['domain']}; {a['reads']} read(s))" for a in new_articles[:6]
    ] or [f"Top source: {d} ({n} stories)" for d, n in domains.most_common(5)]
    result["items"] = {
        "articles": articles,
        "new_articles": new_articles,
        "top_domains": domains.most_common(10),
        "counts": {"records": len(bodies), "read_records": read_records, "unique_articles": len(articles)},
    }
    return result


def _search_query_records(zf):
    bodies = _activity_bodies(zf, "Search")
    action_counts = Counter()
    by_query = {}
    order = []
    for body in bodies:
        action = _activity_action(body)
        action_counts[action] += 1
        if not action.lower().startswith("searched for"):
            continue
        first = body.split("<br", 1)[0]
        first = re.sub(r"^.*?Searched for\s*", "", first, flags=re.I | re.S)
        anchor = re.search(r'<a\b([^>]*)>(.*?)</a>', first, re.I | re.S)
        if anchor:
            query = _clean_fragment(anchor.group(2))
            href = re.search(r'href=["\']([^"\']+)["\']', anchor.group(1), re.I)
            url = html.unescape(href.group(1)).strip() if href else ""
        else:
            query = _clean_fragment(first)
            url = ""
        query = re.sub(r"^[\u00a0\s]+|[\u00a0\s]+$", "", query).strip()
        if not query:
            continue
        if not url.lower().startswith(("http://", "https://")):
            url = "https://www.google.com/search?q=" + quote(query, safe="")
        record = by_query.get(query)
        if record is None:
            record = {
                "query": query,
                "url": url,
                "count": 0,
                "first_dt": None,
                "last_dt": None,
                "events": [],
            }
            by_query[query] = record
            order.append(query)
        record["count"] += 1
        if not record.get("url"):
            record["url"] = url
        dt = _parse_activity_date(body)
        if dt is not None:
            record["events"].append(dt)
            if record["first_dt"] is None or dt < record["first_dt"]:
                record["first_dt"] = dt
            if record["last_dt"] is None or dt > record["last_dt"]:
                record["last_dt"] = dt
    records = []
    for query in order:
        record = by_query[query]
        first_date, first_datetime = _activity_datetime_parts(record["first_dt"])
        last_date, last_datetime = _activity_datetime_parts(record["last_dt"])
        records.append({
            "query": query,
            "url": record["url"],
            "count": record["count"],
            "first_date": first_date,
            "first_datetime": first_datetime,
            "last_date": last_date,
            "last_datetime": last_datetime,
            "event_times": [dt.strftime("%Y-%m-%dT%H:%M:%SZ") for dt in record["events"]],
        })
    return bodies, action_counts, records


def _preview_search(zf, names, existing, options):
    result = _category_result("search")
    bodies, action_counts, records = _search_query_records(zf)
    existing_names = existing["names_by_type"].get("searchQuery", set())
    existing_urls = existing["urls_by_type"].get("searchQuery", set())
    new_queries = []
    duplicates = 0
    duplicate_examples = []
    for record in records:
        key = _norm_url(record["url"])
        if record["query"].strip().lower() in existing_names or key in existing_urls:
            duplicates += 1
            if len(duplicate_examples) < 5:
                duplicate_examples.append(record["query"])
            continue
        new_queries.append(record)
    total_queries = sum(record["count"] for record in records)
    result["nodes"] = {"Resource": len(new_queries)}
    result["relationships"] = {}
    result["duplicates"] = duplicates
    result["duplicate_examples"] = duplicate_examples
    result["summary"] = [
        f"Activity records: {len(bodies)}; saved search queries: {total_queries} "
        f"(unique: {len(records)}; new: {len(new_queries)}; duplicates in graph: {duplicates})",
        "Mapping: each unique search query -> Resource (type='searchQuery', name=query, url=Google search URL, "
        "savedDate=first search, lastVisited=last search; count and first/last timestamps in description). "
        "Topic/Genre generation is paused for later across all resources.",
    ]
    result["samples"] = [
        f"{_clip(record['query'], 65)} ({record['count']}x; last {record['last_date'] or 'unknown'})"
        for record in (new_queries or records)[:10]
    ]
    result["items"] = {
        "queries": records,
        "new_queries": new_queries,
        "counts": {
            "records": len(bodies),
            "queries": total_queries,
            "unique_queries": len(records),
            "new_queries": len(new_queries),
        },
    }
    return result


def _parse_chrome(zf):
    bookmarks = []
    bm_text = _read_text(zf, "Takeout/Chrome/Bookmarks.html")
    # Chrome's export nests bookmarks in <DL> lists under <H3> folder headings.
    # Walk the tags in order so each bookmark keeps its folder path.
    token_re = re.compile(
        r"<DL[^>]*>|</DL>|<H3[^>]*>(.*?)</H3>|<A\s+([^>]*)>(.*?)</A>",
        re.IGNORECASE | re.DOTALL,
    )
    folder_stack = []
    pending_folder = None
    for match in token_re.finditer(bm_text):
        token = match.group(0)
        upper = token[:4].upper()
        if upper == "<DL>":
            folder_stack.append(pending_folder)
            pending_folder = None
            continue
        if upper == "</DL":
            if folder_stack:
                folder_stack.pop()
            pending_folder = None
            continue
        if match.group(1) is not None:
            text = html.unescape(re.sub(r"<[^>]+>", "", match.group(1))).strip()
            pending_folder = text or None
            continue
        if match.group(2) is None:
            continue
        attrs, label = match.group(2), match.group(3)
        href = re.search(r'HREF\s*=\s*["\']([^"\']*)["\']', attrs, re.I)
        add_date = re.search(r'ADD_DATE\s*=\s*["\']?(\d+)', attrs, re.I)
        url = html.unescape(href.group(1)).strip() if href else ""
        if not url or url.lower().startswith(("javascript:", "place:", "chrome:", "about:", "data:")):
            continue
        folder_parts = [part for part in folder_stack if part]
        bookmarks.append({
            "url": url,
            "title": html.unescape(re.sub(r"<[^>]+>", "", label)).strip(),
            "added": int(add_date.group(1)) if add_date else None,
            "folder": clean_bookmark_folder("/".join(folder_parts)),
        })
    history = []
    try:
        data = json.loads(_read_text(zf, "Takeout/Chrome/History.json"))
        history = data.get("Browser History", []) if isinstance(data, dict) else []
    except (ValueError, TypeError):
        history = []
    return bookmarks, history


def _chrome_datetime(value, divisor):
    try:
        stamp = int(value) / divisor
        dt = datetime.fromtimestamp(stamp, timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return dt


def _chrome_datetime_parts(dt):
    if dt is None:
        return "", ""
    return dt.date().isoformat(), dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def _chrome_bookmark_records(bookmarks):
    by_key = {}
    order = []
    for bookmark in bookmarks:
        key = _norm_url(bookmark.get("url"))
        if not key:
            continue
        added = bookmark.get("added")
        date_str, datetime_str = _chrome_datetime_parts(_chrome_datetime(added, 1))
        title = str(bookmark.get("title") or "").strip() or str(bookmark.get("url") or "").strip()
        record = by_key.get(key)
        if record is None:
            record = {
                "url": str(bookmark.get("url") or "").strip(),
                "title": title,
                "added": added,
                "date": date_str,
                "dateTime": datetime_str,
                "folder": clean_bookmark_folder(bookmark.get("folder")),
            }
            by_key[key] = record
            order.append(key)
            continue
        try:
            previous_added = int(record["added"]) if record["added"] is not None else None
            incoming_added = int(added) if added is not None else None
        except (TypeError, ValueError):
            previous_added = incoming_added = None
        if not record.get("folder") and bookmark.get("folder"):
            record["folder"] = clean_bookmark_folder(bookmark.get("folder"))
        if not record["title"]:
            record["title"] = title
        if incoming_added is not None and (previous_added is None or incoming_added > previous_added):
            record["added"] = added
            record["date"] = date_str
            record["dateTime"] = datetime_str
            if title:
                record["title"] = title
    return [by_key[key] for key in order]


def _chrome_history_records(history):
    by_key = {}
    order = []
    for entry in history:
        if not isinstance(entry, dict):
            continue
        url = str(entry.get("url") or "").strip()
        if not url:
            continue
        key = _norm_url(url)
        if not key:
            continue
        record = by_key.get(key)
        if record is None:
            record = {
                "url": url,
                "title": str(entry.get("title") or "").strip(),
                "visits": 0,
                "last_time_usec": 0,
                "last_date": "",
                "occurrences": [],
            }
            by_key[key] = record
            order.append(key)
        record["visits"] += 1
        title = str(entry.get("title") or "").strip()
        try:
            visit_usec = int(entry.get("time_usec") or 0)
        except (TypeError, ValueError):
            visit_usec = 0
        dt = _chrome_datetime(visit_usec, 1_000_000) if visit_usec else None
        date_str, datetime_str = _chrome_datetime_parts(dt)
        record["occurrences"].append({"date": date_str, "dateTime": datetime_str})
        if visit_usec >= record["last_time_usec"]:
            record["last_time_usec"] = visit_usec
            if title:
                record["title"] = title
            if date_str:
                record["last_date"] = date_str
    for key in order:
        by_key[key]["occurrences"].sort(key=lambda item: item["dateTime"], reverse=True)
    return [by_key[key] for key in order]


def _parse_iso_utc(value):
    text = str(value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _annotate_search_context(search_records, history_records, window_seconds=SEARCH_VISIT_WINDOW_SECONDS):
    """Annotate Chrome history visits with the search query that preceded them.

    Each history record gets a search_context string when a visit falls within
    window_seconds after a search event. Returns the number of records annotated.
    """
    events = []
    for record in search_records or []:
        query = str(record.get("query") or "").strip()
        if not query:
            continue
        times = record.get("event_times") or []
        if not times and record.get("first_datetime"):
            times = [record["first_datetime"]]
        for text in times:
            dt = _parse_iso_utc(text)
            if dt is not None:
                events.append((dt, query))
    if not events:
        return 0
    events.sort(key=lambda pair: pair[0])
    event_times = [dt for dt, _query in events]
    annotated = 0
    for record in history_records or []:
        contexts = []
        for occurrence in record.get("occurrences") or []:
            visit = _parse_iso_utc(occurrence.get("dateTime") or "")
            if visit is None:
                continue
            index = bisect.bisect_right(event_times, visit) - 1
            if index < 0:
                continue
            query_time, query = events[index]
            delta = (visit - query_time).total_seconds()
            if 0 <= delta <= window_seconds and query not in contexts:
                contexts.append(query)
        if contexts:
            record["search_context"] = "; ".join(contexts[:3])
            annotated += 1
    return annotated


def _preview_chrome(zf, names, existing, options):
    result = _category_result("chrome")
    raw_bookmarks, raw_history = _parse_chrome(zf)
    bookmarks = _chrome_bookmark_records(raw_bookmarks)
    history = _chrome_history_records(raw_history)
    existing_bookmark_urls = existing["urls_by_type"].get("bookmark", set())
    existing_history_urls = existing["urls_by_type"].get("browserHistory", set())
    bookmark_new = []
    bookmark_duplicates = 0
    duplicate_examples = []
    for bookmark in bookmarks:
        key = _norm_url(bookmark["url"])
        if key in existing_bookmark_urls:
            bookmark_duplicates += 1
            if len(duplicate_examples) < 5:
                duplicate_examples.append(bookmark["title"] or bookmark["url"])
            continue
        bookmark_new.append(bookmark)
    new_history = []
    history_duplicates = 0
    duplicate_visit_count = 0
    for record in history:
        key = _norm_url(record["url"])
        if key in existing_history_urls:
            history_duplicates += 1
            duplicate_visit_count += record["visits"]
            if len(duplicate_examples) < 5:
                duplicate_examples.append(record["title"] or record["url"])
            continue
        new_history.append(record)
    domains = Counter()
    for record in history:
        match = re.match(r"https?://([^/]+)", record["url"])
        if match:
            domains[match.group(1).lstrip("www.").lower()] += len(record["occurrences"])
    total_visits = sum(record["visits"] for record in history)
    new_visits = sum(record["visits"] for record in new_history)
    result["nodes"] = {"Resource": len(bookmark_new) + len(new_history)}
    result["relationships"] = {
        "Person -[INTERACTION]-> Resource": len(bookmark_new) + new_visits,
    }
    result["duplicates"] = bookmark_duplicates + history_duplicates
    result["duplicate_examples"] = duplicate_examples
    result["summary"] = [
        f"Chrome bookmarks: {len(raw_bookmarks)} entries, {len(bookmarks)} unique URLs "
        f"(new: {len(bookmark_new)}; duplicates against existing bookmarks: {bookmark_duplicates})",
        f"Chrome history: {total_visits} visits across {len(history)} unique URLs; new URLs: {len(new_history)}; "
        f"visits to new URLs: {new_visits}; duplicate URLs against existing browser history skipped: "
        f"{history_duplicates} ({duplicate_visit_count} visits)",
        "Top domains in history: " + (", ".join(f"{d} ({n} visits)" for d, n in domains.most_common(5)) or "none"),
        "Mapping: bookmarks -> Resource (type='bookmark') + Person -[INTERACTION]-> Resource {kind='bookmarked'}; "
        "history URLs -> Resource (type='browserHistory') + Person -[INTERACTION]-> Resource {kind='visit'} per visit. "
        "Deduplication is by URL against existing Firefox bookmarks / Edge history (and re-imports).",
    ]
    result["samples"] = [
        f"Bookmark {_clip(b['title'], 65)}" for b in bookmark_new[:4]
    ] + [
        f"History {_clip(r['title'] or r['url'], 70)} ({r['visits']} visits)" for r in new_history[:4]
    ] + [f"Top domain: {d} ({n} visits)" for d, n in domains.most_common(3)]
    result["items"] = {
        "bookmarks": bookmark_new,
        "history": new_history,
        "top_domains": domains.most_common(15),
        "counts": {
            "bookmarks": len(bookmarks),
            "bookmark_entries": len(raw_bookmarks),
            "history_visits": total_visits,
            "history_unique_urls": len(history),
            "new_history_urls": len(new_history),
            "new_history_visits": new_visits,
            "duplicate_bookmarks": bookmark_duplicates,
            "duplicate_history_urls": history_duplicates,
            "duplicate_history_visits": duplicate_visit_count,
        },
    }
    return result


def _maps_place_records(zf):
    places = []
    labelled = 0
    favourite = 0
    followed = 0
    warnings = []
    geo_text = _read_text(zf, "Takeout/Maps/My labelled places/Labelled places.json")
    if geo_text:
        try:
            geo = json.loads(geo_text)
            for feature in geo.get("features", []) if isinstance(geo, dict) else []:
                props = feature.get("properties") or {}
                name = str(props.get("name") or "").strip()
                address = str(props.get("address") or "").strip()
                if not (name or address):
                    continue
                coords = (feature.get("geometry") or {}).get("coordinates") or []
                labelled += 1
                places.append({
                    "name": name or address,
                    "address": address,
                    "category": "",
                    "source": "Maps labelled place",
                    "longitude": coords[0] if len(coords) > 0 else None,
                    "latitude": coords[1] if len(coords) > 1 else None,
                })
        except (ValueError, TypeError):
            warnings.append("Could not read Maps labelled places JSON")
    favourite_text = _read_text(zf, "Takeout/Saved/Favourite places.csv")
    if favourite_text:
        for row in csv.DictReader(io.StringIO(favourite_text)):
            title = (row.get("Title") or "").strip()
            url = (row.get("URL") or "").strip()
            if not title and not url:
                continue
            name = title or re.sub(r"^https?://[^/]+", "", url).strip("/").split("+")[0]
            favourite += 1
            places.append({
                "name": name,
                "address": "",
                "category": "",
                "source": "Favourite place",
                "url": url,
            })
    followed_text = _read_text(zf, "Takeout/Maps/Your local followed places/Your local followed places.csv")
    if followed_text:
        for row in csv.DictReader(io.StringIO(followed_text)):
            name = (row.get("Place") or "").strip()
            if not name:
                continue
            followed += 1
            places.append({
                "name": name,
                "address": (row.get("Address") or "").strip(),
                "category": "",
                "source": "Local followed place",
                "url": (row.get("URL") or "").strip(),
            })
    # Deduplicate places within the archive by normalised name/address.
    unique_places = []
    seen = set()
    internal_duplicates = 0
    for place in places:
        key = (place["name"].strip().lower(), place.get("address", "").strip().lower())
        if key in seen:
            internal_duplicates += 1
            continue
        seen.add(key)
        unique_places.append(place)
    counts = {
        "labelled": labelled, "favourite": favourite, "followed": followed,
        "total": len(places), "unique": len(unique_places),
    }
    return unique_places, counts, internal_duplicates, warnings


def _preview_maps(zf, names, existing, options):
    result = _category_result("maps")
    unique_places, counts, internal_duplicates, warnings = _maps_place_records(zf)
    result["warnings"].extend(warnings)
    existing_place_names = existing["names_by_label"].get("Place", set())
    new_places = []
    duplicates = 0
    duplicate_examples = []
    for place in unique_places:
        key = place["name"].strip().lower()
        if key in existing_place_names:
            duplicates += 1
            if len(duplicate_examples) < 5:
                duplicate_examples.append(place["name"])
            continue
        new_places.append(place)
    result["nodes"] = {"Place": len(new_places)}
    result["relationships"] = {"Person -[SAVED]-> Place": len(new_places)}
    result["duplicates"] = duplicates
    result["duplicate_examples"] = duplicate_examples
    result["summary"] = [
        f"Explicit places: {counts['labelled']} labelled, {counts['favourite']} favourite, "
        f"{counts['followed']} local followed (total {counts['total']}; archive duplicates {internal_duplicates})",
        "Mapping: Place nodes via Person -[SAVED]-> Place; Maps My Activity (visited places) is not imported by your choice 5B",
    ]
    result["samples"] = [
        f"{_clip(p['name'], 60)} [{p['source']}{', ' + _clip(p['address'], 40) if p.get('address') else ''}]"
        for p in unique_places[:8]
    ]
    result["items"] = {
        "places": new_places,
        "counts": counts,
    }
    return result


_PARSERS = {
    "notebooklm": _preview_notebooklm,
    "keep": _preview_keep,
    "saved": _preview_saved,
    "books": _preview_books,
    "youtube": _preview_youtube,
    "news": _preview_news,
    "search": _preview_search,
    "chrome": _preview_chrome,
    "maps": _preview_maps,
}


def ontology_changes_status(changes, ontology=None):
    out = []
    for change in changes:
        status = "to add"
        if ontology is not None:
            present = False
            kind = change["kind"]
            if kind == "node":
                present = any(nt.name == change["name"] for nt in ontology.node_types)
            elif kind == "relationship":
                present = any(
                    rt.name == change["name"] and rt.source == change["source"] and rt.target == change["target"]
                    for rt in ontology.relationship_types
                )
            elif kind == "resource_type_choice":
                try:
                    node_type = ontology.node_type("Resource")
                    prop = next(p for p in node_type.properties if p.name == "type")
                    present = change["value"] in prop.choices
                except (KeyError, StopIteration):
                    present = False
            elif kind == "node_property_choice":
                try:
                    node_type = ontology.node_type(change["node"])
                    prop = next(p for p in node_type.properties if p.name == change["property"])
                    present = all(value in prop.choices for value in change["choices"])
                except (KeyError, StopIteration):
                    present = False
            elif kind == "interaction_kind_choice":
                for rt in ontology.relationship_types:
                    if rt.name == "INTERACTION" and rt.source == "Person" and rt.target == "Resource":
                        prop = next((p for p in rt.properties if p.name == "kind"), None)
                        if prop is not None and all(v in prop.choices for v in change["values"]):
                            present = True
            status = "already present" if present else "to add"
        item = dict(change)
        item["status"] = status
        out.append(item)
    return out


def preview_archive(zip_path, categories=None, options=None, existing_nodes=None, existing_ontology=None):
    """Read a Google Takeout ZIP and return a dry-run preview report.

    Nothing is written to disk, the database or the ontology.
    """
    zip_path = Path(zip_path)
    if not zip_path.exists():
        raise FileNotFoundError(f"Archive not found: {zip_path}")
    if not zipfile.is_zipfile(zip_path):
        raise ValueError(f"{zip_path.name} is not a ZIP archive")
    if categories is None:
        categories = list(DEFAULT_CATEGORIES)
    categories = list(categories)
    unknown = [key for key in categories if key not in CATEGORY_LABELS]
    if unknown:
        raise ValueError(f"Unknown Takeout categories: {', '.join(unknown)}")
    opts = normalize_options(options)
    existing = _existing_index(existing_nodes)
    results = []
    try:
        with zipfile.ZipFile(zip_path) as zf:
            names = [info.filename for info in zf.infolist() if not info.is_dir()]
            if not any(name.startswith("Takeout/") for name in names):
                raise ValueError(f"{zip_path.name} does not look like a Google Takeout archive (no Takeout/ folder)")
            for key in categories:
                parser = _PARSERS[key]
                try:
                    results.append(parser(zf, names, existing, opts))
                except Exception as error:  # keep preview usable on partial/broken archives
                    result = _category_result(key)
                    result["warnings"].append(f"Could not read {key}: {error}")
                    results.append(result)
    except zipfile.BadZipFile as error:
        raise ValueError(f"{zip_path.name} is not a valid ZIP archive: {error}") from None
    totals = {"nodes": 0, "relationships": 0, "duplicates": 0}
    for result in results:
        totals["nodes"] += sum(result["nodes"].values())
        totals["relationships"] += sum(result["relationships"].values())
        totals["duplicates"] += result["duplicates"]
    return {
        "archive": str(zip_path),
        "archive_name": zip_path.name,
        "size_bytes": zip_path.stat().st_size,
        "categories": results,
        "options": opts,
        "totals": totals,
        "ontology_changes": ontology_changes_status(PROPOSED_ONTOLOGY_CHANGES, existing_ontology),
        "excluded_note": EXCLUDED_NOTE,
    }


def _strip_heavy_html(html_text):
    html_text = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", html_text, flags=re.I | re.S)
    html_text = re.sub(r"<img\b[^>]*>", " ", html_text, flags=re.I)
    return html_text


def _html_to_text(html_text, limit=4000):
    text = _strip_heavy_html(html_text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def _guess_html_url(html_text, title):
    cleaned = _strip_heavy_html(html_text)
    words = {
        word for word in re.findall(r"[a-z0-9]+", str(title or "").lower())
        if len(word) >= 4 and word not in STOPWORDS
    }
    if not words:
        return ""
    best_url = ""
    best_score = 0
    for match in re.finditer(r'<a\b[^>]*href="(https?://[^"]+)"', cleaned, re.I):
        url = html.unescape(match.group(1))
        url_words = set(re.findall(r"[a-z0-9]+", url.lower()))
        score = len(words & url_words)
        if score > best_score:
            best_score = score
            best_url = url
    return best_url if best_score >= 2 else ""


def _iso_date_prefix(text):
    text = str(text or "").strip()
    if len(text) >= 10 and re.match(r"^\d{4}-\d{2}-\d{2}", text):
        return text[:10]
    return ""


def _parse_short_date(text):
    text = str(text or "").strip()
    for fmt in ("%d %b %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            pass
    return ""


def _usec_date(usec):
    try:
        return datetime.fromtimestamp(int(usec) / 1_000_000, timezone.utc).date().isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _synthetic_url(scheme, relative):
    return scheme + "://" + quote(str(relative).replace("\\", "/"), safe="/")


def _notebooklm_payload(zf, names):
    names_set = set(names)
    prefix_root = "Takeout/NotebookLM/"
    entries = [n for n in names if n.startswith(prefix_root)]
    directories = sorted({n[len(prefix_root):].split("/")[0] for n in entries if "/" in n[len(prefix_root):]})
    notebooks = []
    for directory in directories:
        prefix = f"{prefix_root}{directory}/"
        sub = [n[len(prefix):] for n in entries if n.startswith(prefix)]
        title = directory
        created = ""
        root_meta = next((e for e in sub if e.endswith(" metadata.json") and "/" not in e), None)
        if root_meta:
            try:
                meta = json.loads(_read_text(zf, prefix + root_meta))
                title = str(meta.get("title") or directory)
                created = _iso_date_prefix((meta.get("metadata") or {}).get("createTime"))
            except (ValueError, TypeError):
                pass
        source_entries = [e for e in sub if e.startswith("Sources/") and e.endswith(" metadata.json")]
        artifact_entries = [e for e in sub if e.startswith("Artifacts/") and e.endswith(" metadata.json")]
        chat_entries = [e for e in sub if e.startswith("Chat History/") and not e.endswith("/")]
        sources = []
        for source_entry in source_entries:
            metadata_path = prefix + source_entry
            base_path = metadata_path[: -len(" metadata.json")]
            try:
                smeta = json.loads(_read_text(zf, metadata_path))
                source_title = str(smeta.get("title") or Path(base_path).name)
                source_metadata = smeta.get("metadata") or {}
                content_type = str(source_metadata.get("originalSourceContentType") or "")
            except (ValueError, TypeError):
                source_title = Path(base_path).name
                content_type = ""
                source_metadata = {}
            saved_date = (
                _iso_date_prefix(source_metadata.get("sourceAddedTimestamp"))
                or _iso_date_prefix((source_metadata.get("revisionData") or {}).get("dateAdded"))
                or created
            )
            if content_type == "SOURCE_CONTENT_TYPE_PDF" or base_path.lower().endswith(".pdf"):
                resource_type = "pdf"
            else:
                resource_type = "article"
            html_path = base_path + ".html"
            html_text = _read_text(zf, html_path) if html_path in names_set else ""
            if html_text:
                description = _html_to_text(html_text, 4000)
                url = _guess_html_url(html_text, source_title) if content_type == "SOURCE_CONTENT_TYPE_URL" else ""
            else:
                description = f"NotebookLM source ({content_type.replace('SOURCE_CONTENT_TYPE_', '').title() or 'unknown type'})"
                url = ""
            if not url:
                url = _synthetic_url("notebooklm", f"{directory}/Sources/{Path(base_path).name}")
            sources.append({
                "title": source_title,
                "type": resource_type,
                "url": url,
                "description": description,
                "savedDate": saved_date,
                "content_type": content_type,
            })
        artifacts = []
        for artifact_entry in artifact_entries:
            metadata_path = prefix + artifact_entry
            base_path = metadata_path[: -len(" metadata.json")]
            try:
                ameta = json.loads(_read_text(zf, metadata_path))
                artifact_title = str(ameta.get("title") or Path(base_path).name)
                artifact_type = str(ameta.get("type") or "ARTIFACT").replace("ARTIFACT_TYPE_", "").title()
                source_count = len(ameta.get("sources") or [])
            except (ValueError, TypeError):
                artifact_title = Path(base_path).name
                artifact_type = "Artifact"
                source_count = 0
            description = f"NotebookLM {artifact_type} artifact from notebook '{title}'"
            if source_count:
                description += f" ({source_count} source(s))"
            artifacts.append({
                "title": artifact_title,
                "type": "article",
                "url": _synthetic_url("notebooklm", f"{directory}/Artifacts/{Path(base_path).name}"),
                "description": description,
                "savedDate": created,
            })
        questions = []
        for chat_entry in chat_entries:
            chat_text = _read_text(zf, prefix + chat_entry)
            prompt, response = _parse_chat_session(chat_text)
            if not prompt:
                prompt = f"NotebookLM chat about {title}"
            prompt = prompt[:1000]
            questions.append({
                "prompt": prompt,
                "promptType": "user",
                "response": response[:20000],
                "chat_url": _synthetic_url("notebooklm", f"{directory}/Chat History/{Path(chat_entry).stem}"),
                "chat_title": f"NotebookLM chat: {prompt[:70]}",
                "savedDate": created,
            })
        description = (
            f"NotebookLM notebook imported from Google Takeout "
            f"({len(sources)} sources, {len(artifacts)} artifacts, {len(questions)} chat sessions)."
        )
        notebooks.append({
            "title": title,
            "description": description,
            "savedDate": created,
            "sources": sources,
            "artifacts": artifacts,
            "questions": questions,
        })
    return {"notebooks": notebooks}


def _keep_payload(zf, names):
    notes = []
    for name in [n for n in names if n.startswith("Takeout/Keep/") and n.endswith(".json")]:
        try:
            data = json.loads(_read_text(zf, name))
        except (ValueError, TypeError):
            continue
        if data.get("isTrashed"):
            continue
        title = str(data.get("title") or "").strip()
        text = str(data.get("textContent") or "").strip()
        if not title:
            title = next((line.strip() for line in text.splitlines() if line.strip()), "(untitled)")
        stem = Path(name).stem
        notes.append({
            "title": title,
            "text": text[:20000],
            "url": _synthetic_url("keep", stem),
            "savedDate": _usec_date(data.get("createdTimestampUsec")),
            "archived": bool(data.get("isArchived")),
        })
    return notes


def _saved_payload(zf, names, existing):
    saved_files = sorted(
        n for n in names
        if n.startswith("Takeout/Saved/") and n.endswith(".csv") and not n.endswith("Favourite places.csv")
    )
    saved_items = []
    for filename in saved_files:
        list_name = Path(filename).stem
        for row in csv.DictReader(io.StringIO(_read_text(zf, filename))):
            title = (row.get("Title") or "").strip()
            url = (row.get("URL") or "").strip()
            if not title and not url:
                continue
            saved_items.append({
                "list": list_name,
                "title": title,
                "url": url,
                "note": (row.get("Note") or "").strip(),
                "tags": (row.get("Tags") or "").strip(),
            })
    liked, negative = _discover_liked_and_negative(zf, existing)
    links = []
    seen = set()
    for item in saved_items:
        key = _norm_url(item["url"]) or item["title"].strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        description = item["note"]
        if not description:
            description = f"Saved from Google Takeout list '{item['list']}'"
        if item["tags"]:
            description += f" (tags: {item['tags']})"
        links.append({
            "kind": "saved",
            "list": item["list"],
            "title": item["title"] or item["url"],
            "url": item["url"],
            "type": "bookmark",
            "description": description,
            "date": "",
        })
    for item in liked:
        url = item["url"]
        key = _norm_url(url)
        if not key or key in seen:
            continue
        seen.add(key)
        liked_date = _parse_short_date(item.get("liked_date"))
        description = "Liked from Google Discover"
        if item.get("liked_date"):
            description += f" ({item['liked_date']})"
        links.append({
            "kind": "liked",
            "list": "Discover",
            "title": url,
            "url": url,
            "type": "article",
            "description": description,
            "date": liked_date,
        })
    return {"links": links, "negatives": negative}


def _books_payload(zf, names):
    books = []
    for name in sorted(n for n in names if n.startswith("Takeout/Google Play Books/") and n.endswith(".html")):
        relative = name[len("Takeout/Google Play Books/"):]
        stem = Path(relative).stem
        title = stem.replace("_", "'", 1) if "_s" in stem else stem.replace("_", " ")
        html_text = _read_text(zf, name)
        match = re.search(r"<title>(.*?)</title>", html_text, re.I | re.S)
        if match:
            title = html.unescape(match.group(1)).strip() or title
        books.append({
            "title": title,
            "url": _synthetic_url("playbooks", title),
            "description": "Google Play Book in Takeout library",
        })
    return books


def phase1_payload(zip_path, categories=None):
    """Return structured Phase 1 candidates from a Takeout archive (read-only)."""
    zip_path = Path(zip_path)
    if not zip_path.exists():
        raise FileNotFoundError(f"Archive not found: {zip_path}")
    if not zipfile.is_zipfile(zip_path):
        raise ValueError(f"{zip_path.name} is not a ZIP archive")
    phase1_keys = [key for key, _label, phase in CATEGORY_SPECS if phase == 1]
    selected = list(phase1_keys) if categories is None else [k for k in categories if k in phase1_keys]
    result = {
        "categories": selected,
        "notebooklm": {"notebooks": []},
        "keep": [],
        "saved": {"links": [], "negatives": []},
        "books": [],
    }
    existing = _existing_index([])
    try:
        with zipfile.ZipFile(zip_path) as zf:
            names = [info.filename for info in zf.infolist() if not info.is_dir()]
            if not any(name.startswith("Takeout/") for name in names):
                raise ValueError(f"{zip_path.name} does not look like a Google Takeout archive (no Takeout/ folder)")
            if "notebooklm" in selected:
                result["notebooklm"] = _notebooklm_payload(zf, names)
            if "keep" in selected:
                result["keep"] = _keep_payload(zf, names)
            if "saved" in selected:
                result["saved"] = _saved_payload(zf, names, existing)
            if "books" in selected:
                result["books"] = _books_payload(zf, names)
    except zipfile.BadZipFile as error:
        raise ValueError(f"{zip_path.name} is not a valid ZIP archive: {error}") from None
    return result


def phase2_payload(zip_path, categories=None, options=None):
    """Return structured Phase 2 candidates (YouTube + Google News) from Takeout (read-only)."""
    zip_path = Path(zip_path)
    if not zip_path.exists():
        raise FileNotFoundError(f"Archive not found: {zip_path}")
    if not zipfile.is_zipfile(zip_path):
        raise ValueError(f"{zip_path.name} is not a ZIP archive")
    phase2_keys = [key for key, _label, phase in CATEGORY_SPECS if phase == 2]
    selected = list(phase2_keys) if categories is None else [k for k in categories if k in phase2_keys]
    opts = normalize_options(options)
    result = {
        "categories": selected,
        "options": opts,
        "youtube": {"channels": [], "videos": [], "excluded_ads": 0},
        "news": {"articles": []},
    }
    try:
        with zipfile.ZipFile(zip_path) as zf:
            names = [info.filename for info in zf.infolist() if not info.is_dir()]
            if not any(name.startswith("Takeout/") for name in names):
                raise ValueError(f"{zip_path.name} does not look like a Google Takeout archive (no Takeout/ folder)")
            if "youtube" in selected:
                _bodies, _actions, channels, videos, max_dt = _parse_youtube(zf, names)
                _channel_list, _video_list, selected_channels, selected_videos, excluded_videos = _youtube_selection(
                    channels, videos, max_dt, opts
                )
                result["youtube"] = {
                    "channels": selected_channels,
                    "videos": selected_videos,
                    "excluded_ads": len(excluded_videos),
                }
            if "news" in selected:
                _bodies, _actions, articles = _parse_news_articles(zf)
                result["news"] = {"articles": articles}
    except zipfile.BadZipFile as error:
        raise ValueError(f"{zip_path.name} is not a valid ZIP archive: {error}") from None
    return result


def phase3_payload(zip_path, categories=None):
    """Return structured Phase 3 candidates (Search queries + Chrome) from Takeout (read-only)."""
    zip_path = Path(zip_path)
    if not zip_path.exists():
        raise FileNotFoundError(f"Archive not found: {zip_path}")
    if not zipfile.is_zipfile(zip_path):
        raise ValueError(f"{zip_path.name} is not a ZIP archive")
    phase3_keys = [key for key, _label, phase in CATEGORY_SPECS if phase == 3]
    selected = list(phase3_keys) if categories is None else [k for k in categories if k in phase3_keys]
    result = {
        "categories": selected,
        "search": {"queries": []},
        "chrome": {"bookmarks": [], "history": []},
    }
    try:
        with zipfile.ZipFile(zip_path) as zf:
            names = [info.filename for info in zf.infolist() if not info.is_dir()]
            if not any(name.startswith("Takeout/") for name in names):
                raise ValueError(f"{zip_path.name} does not look like a Google Takeout archive (no Takeout/ folder)")
            if "search" in selected:
                _bodies, _actions, records = _search_query_records(zf)
                result["search"] = {"queries": records}
            if "chrome" in selected:
                raw_bookmarks, raw_history = _parse_chrome(zf)
                chrome_history = _chrome_history_records(raw_history)
                search_records = result["search"]["queries"] if "search" in selected else []
                if not search_records:
                    _bodies, _actions, search_records = _search_query_records(zf)
                annotated = _annotate_search_context(search_records, chrome_history)
                result["chrome"] = {
                    "bookmarks": _chrome_bookmark_records(raw_bookmarks),
                    "history": chrome_history,
                    "search_context_linked": annotated,
                }
    except zipfile.BadZipFile as error:
        raise ValueError(f"{zip_path.name} is not a valid ZIP archive: {error}") from None
    return result


def phase4_payload(zip_path, categories=None):
    """Return structured Phase 4 candidates (Maps explicit places) from Takeout (read-only)."""
    zip_path = Path(zip_path)
    if not zip_path.exists():
        raise FileNotFoundError(f"Archive not found: {zip_path}")
    if not zipfile.is_zipfile(zip_path):
        raise ValueError(f"{zip_path.name} is not a ZIP archive")
    phase4_keys = [key for key, _label, phase in CATEGORY_SPECS if phase == 4]
    selected = list(phase4_keys) if categories is None else [k for k in categories if k in phase4_keys]
    result = {
        "categories": selected,
        "maps": {"places": [], "counts": {}, "warnings": []},
    }
    try:
        with zipfile.ZipFile(zip_path) as zf:
            names = [info.filename for info in zf.infolist() if not info.is_dir()]
            if not any(name.startswith("Takeout/") for name in names):
                raise ValueError(f"{zip_path.name} does not look like a Google Takeout archive (no Takeout/ folder)")
            if "maps" in selected:
                places, counts, _internal_duplicates, warnings = _maps_place_records(zf)
                result["maps"] = {"places": places, "counts": counts, "warnings": warnings}
    except zipfile.BadZipFile as error:
        raise ValueError(f"{zip_path.name} is not a valid ZIP archive: {error}") from None
    return result


def format_preview(report):
    """Format a preview report as plain text for the preview dialog."""
    lines = [
        "GOOGLE TAKEOUT DRY RUN PREVIEW (PHASE 0 - NOTHING IS SAVED)",
        f"Archive: {report['archive']}",
        f"Size: {report['size_bytes'] / 1_000_000:.2f} MB",
        f"Selected categories: {len(report['categories'])}",
        "Options: " + ", ".join(
            f"{OPTION_LABELS[key]}={value}" for key, value in report["options"].items()
        ),
        "",
        "PLANNED ONTOLOGY CHANGES (not applied by this preview):",
    ]
    for change in report["ontology_changes"]:
        lines.append(f"  [{change['status']}] Phase {change['phase']}: {change['description']}")
    lines.append("")
    lines.append("CATEGORY PREVIEWS:")
    for result in report["categories"]:
        lines.append("")
        lines.append(f"--- {result['label']} (Phase {result['phase']}) ---")
        for warning in result.get("warnings", []):
            lines.append(f"  WARNING: {warning}")
        for line in result.get("summary", []):
            lines.append(f"  {line}")
        nodes = ", ".join(f"{label}: {count}" for label, count in sorted(result["nodes"].items())) or "none"
        relationships = ", ".join(
            f"{label}: {count}" for label, count in sorted(result["relationships"].items())
        ) or "none"
        lines.append(f"  Candidate new nodes: {nodes}")
        lines.append(f"  Candidate new relationships: {relationships}")
        lines.append(f"  Duplicates skipped: {result['duplicates']}")
        if result.get("duplicate_examples"):
            lines.append("    e.g. " + "; ".join(_clip(x, 60) for x in result["duplicate_examples"]))
        if result.get("samples"):
            lines.append("  Samples:")
            for sample in result["samples"]:
                lines.append(f"    - {sample}")
    lines.append("")
    lines.append(
        f"TOTALS: {report['totals']['nodes']} candidate new nodes, "
        f"{report['totals']['relationships']} candidate new relationships, "
        f"{report['totals']['duplicates']} duplicates skipped"
    )
    lines.append("")
    lines.append("DRY RUN ONLY: no database records, settings or ontology changes have been made.")
    lines.append(report.get("excluded_note", EXCLUDED_NOTE))
    return "\n".join(lines)
